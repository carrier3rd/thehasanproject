"""Large-v3 check of every clip on the site (owner, 2026-12-03).

Since 2026-12-04 the transcripts are made with large-v3-turbo (2x faster; 97.4% of large-v3's words agree). The owner
kept large-v3 as a check on what the site actually shows: every weekly-reel clip and every "Wrong on camera" clip is
heard again by large-v3 on the PC (deploy/pc/windows/clipcheck_pc.py), from the VOD's audio on Google Drive. This
module runs on the hub: it lists the clips still to check, judges each result, and holds a clip whose quote large-v3
hears differently.

Filler words, contractions and names spelled another way never count against a clip (loosened 2026-12-03).
A held clip is left out of the served reel (feedback.apply_corrections) and filed as an open report, reason
"misheard", in the admin review list (flags.html), with both versions in the note. Resolving that report releases it:
dismiss or note = the clip goes back up; withdraw = it stays down for good. Until a clip is checked it is shown as
before; the PC checks new clips the night after the reel is built.

  clipcheck.py todo [--limit N]   JSON list of clips not checked yet, newest week first, grouped by stream
  clipcheck.py record             one result as JSON on stdin: {"key", "model", "text"} or {"key", "error"}
  clipcheck.py status             how many clips are checked, passed, held, waiting
  clipcheck.py rejudge            judge held clips again with the current rule; release those that now pass

Results: reels/clipcheck.json (one entry per clip key). A clip's key covers its stream, times and quote, so a clip
rebuilt unchanged is not checked twice and a changed one is checked again.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

VERSION = 1
MIN_QUOTE_MATCH = 0.95   # share of the quote's words large-v3 must hear, in order (a 1-word slip in 20 words passes)
MIN_LINES_MATCH = 0.85   # same, for a clip with no quote: the transcript lines inside the clip
PAD_S = 3                # the PC cuts this much extra audio on each side of the clip


def norm_words(s: str) -> list[str]:
    import reel
    return reel.norm(s).split()


def results_path(cfg: dict) -> Path:
    from common import P
    return P(cfg, "reels") / "clipcheck.json"


def load_results(cfg: dict) -> dict:
    try:
        return json.loads(results_path(cfg).read_text(encoding="utf-8")).get("items", {})
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def save_results(cfg: dict, items: dict) -> None:
    p = results_path(cfg)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps({"version": VERSION, "items": items}, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def clip_key(kind: str, item: str, x: dict) -> str:
    raw = "|".join([kind, item, x["video_id"], f"{float(x['start']):.1f}", f"{float(x['end']):.1f}",
                    " ".join(norm_words(x.get("quote") or ""))])
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def reel_items(cfg: dict, week: str, r: dict) -> list[dict]:
    """The clips of one reel as served: ids assigned the way feedback.apply_corrections assigns them."""
    import feedback
    out = []
    clips = [dict(c) for c in r.get("clips") or []]
    for c in clips:
        c["id"] = feedback.item_id("clip", c)
    for c in feedback.unique_ids(clips, "clip"):
        out.append({"kind": "clip", "item": c["id"], "flag_kind": "clip", "flag_item": c["id"], "x": c})
    for w in r.get("wrong") or []:
        # a report on a Wrong-on-camera clip goes on its fact-check, so withdrawing it drops both (reel.html)
        out.append({"kind": "wrong", "item": w["id"], "flag_kind": "fact", "flag_item": w.get("fact_id") or w["id"], "x": w})
    for it in out:
        x = it["x"]
        it.update(week=week, key=clip_key(it["kind"], it["item"], x), video_id=x["video_id"],
                  start=float(x["start"]), end=float(x["end"]), quote=x.get("quote") or "",
                  lines=" ".join(l["text"] for l in x.get("lines") or [] if x["start"] - 1 <= l["t"] <= x["end"]))
        del it["x"]
    return out


def all_items(cfg: dict) -> list[dict]:
    from common import P
    out = []
    d = P(cfg, "reels")
    for p in sorted(d.glob("????-??-??.json"), reverse=True) if d.is_dir() else []:
        try:
            r = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        out += reel_items(cfg, r.get("week") or p.stem, r)
    return out


# Loosened 2026-12-03 (owner) after the first 84 clips: 7 of 10 holds were filler words, contractions or a name
# spelled another way. These never count against a clip; negations are never matched loosely.
FILLERS = {"um", "uh", "uhm", "umm", "uhh", "er", "ah", "oh", "hmm", "mm", "a", "an", "the", "its", "so", "like",
           "yeah", "okay", "ok"}
NEGATIONS = {"no", "not", "never", "nor", "none", "nothing", "nobody", "nowhere", "neither"}
CONTRACTIONS = {"dont": "do not", "doesnt": "does not", "didnt": "did not", "cant": "can not", "cannot": "can not",
                "wont": "will not", "isnt": "is not", "arent": "are not", "wasnt": "was not", "werent": "were not",
                "couldnt": "could not", "wouldnt": "would not", "shouldnt": "should not", "havent": "have not",
                "hasnt": "has not", "hadnt": "had not", "aint": "is not",
                "theres": "there is", "therell": "there will", "thats": "that is", "thatll": "that will",
                "whats": "what is", "itll": "it will", "hes": "he is", "shes": "she is", "theyre": "they are",
                "youre": "you are", "im": "i am", "ive": "i have", "weve": "we have", "theyve": "they have",
                "youve": "you have", "youll": "you will", "theyll": "they will", "gonna": "going to",
                "wanna": "want to", "gotta": "got to", "lets": "let us"}
NAME_SIMILARITY = 0.84   # "fouad"/"fuad", "anna"/"ana", "melenchon"/"melanchon" match; "would"/"could" (0.80) do not


def plain_words(s: str) -> list[str]:
    """Words for comparing: contractions spelled out, filler and short function words dropped."""
    import unicodedata
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()   # "Mélenchon" -> "Melenchon"
    words, run = [], []
    for w in norm_words(s) + [""]:                     # "J.D." -> "j d" -> "jd", as large-v3 writes "JD"
        if len(w) == 1 and w not in ("a", "i"):
            run.append(w)
            continue
        if run:
            words.append("".join(run))
            run = []
        if w:
            words.append(w)
    out = []
    for w in words:
        out += CONTRACTIONS.get(w, w).split()
    return [w for w in out if w not in FILLERS]


def _same(a: str, b: str) -> bool:
    if a == b:
        return True
    # a name spelled another way, not a different word: same first letter ("rationalize" is not "nationalize")
    if a in NEGATIONS or b in NEGATIONS or min(len(a), len(b)) < 3 or a[0] != b[0]:
        return False
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio() >= NAME_SIMILARITY


def judge(quote: str, lines: str, heard: str) -> dict:
    """Does large-v3's text hold the clip's quote (or, with no quote, the clip's transcript lines)?"""
    basis = "quote" if plain_words(quote) else "lines"
    want = plain_words(quote) or plain_words(lines)
    got = plain_words(heard)
    if not want:
        return {"status": "ok", "match": 1.0, "missed": [], "basis": "nothing to compare"}
    vocab = set(want)
    got = [w if w in vocab else next((v for v in vocab if _same(w, v)), w) for w in got]   # near-spellings -> quote's
    sm = difflib.SequenceMatcher(None, want, got, autojunk=False)
    hit = set()
    for b in sm.get_matching_blocks():
        hit.update(range(b.a, b.a + b.size))
    match = len(hit) / len(want)
    need = MIN_QUOTE_MATCH if basis == "quote" else MIN_LINES_MATCH
    return {"status": "ok" if match >= need else "mismatch", "match": round(match, 3),
            "missed": [w for i, w in enumerate(want) if i not in hit][:30], "basis": basis}


def rejudge(cfg: dict) -> list[dict]:
    """Judge every held clip again with the current rule; release (dismiss the report of) those that now pass."""
    import feedback
    items = load_results(cfg)
    by_key = {i["key"]: i for i in all_items(cfg)}
    out = []
    for key, row in items.items():
        it = by_key.get(key)
        if row.get("status") != "mismatch" or it is None:
            continue
        v = judge(it["quote"], it["lines"], row.get("heard") or "")
        if v["status"] == "ok":
            row.update(status="ok", match=v["match"], missed=v["missed"], released="rule loosened 2026-12-03")
            if row.get("flag_id"):
                try:
                    feedback.resolve(cfg, row["flag_id"], "dismiss",
                                     "Released automatically: the large-v3 check's rule was loosened (filler words, "
                                     "contractions and name spellings no longer count).")
                except KeyError:
                    pass
            out.append({"item": row["item"], "match": v["match"]})
    save_results(cfg, items)
    return out


def flag_note(it: dict, verdict: dict, heard: str) -> str:
    said = it["quote"] or it["lines"]
    return (f"Automatic check: large-v3 heard this clip differently from the transcript (large-v3-turbo); the clip is "
            f"held off the site until this report is resolved (dismiss or note = put it back, withdraw = keep it down). "
            f"Matched {verdict['match']:.0%} of the {verdict['basis']}. Transcript: \"{said[:300]}\" "
            f"large-v3 heard: \"{heard[:400]}\" Missed words: {' '.join(verdict['missed'])}")[:1000]


def record(cfg: dict, res: dict) -> dict:
    import feedback
    key = res["key"]
    it = next((i for i in all_items(cfg) if i["key"] == key), None)
    items = load_results(cfg)
    if it is None:
        return {"key": key, "status": "gone"}       # the reel changed since the PC asked; the new clip is listed again
    row = {"week": it["week"], "kind": it["kind"], "item": it["item"], "video_id": it["video_id"],
           "start": it["start"], "end": it["end"], "checked": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
           "model": res.get("model", "")}
    if res.get("error"):
        row.update(status="error", error=str(res["error"])[:300])
    else:
        heard = res.get("text") or ""
        v = judge(it["quote"], it["lines"], heard)
        row.update(status=v["status"], match=v["match"], missed=v["missed"], basis=v["basis"], heard=heard[:60000])   # whole clip text, so rejudge sees what record saw
        if v["status"] == "mismatch":
            row["flag_id"] = feedback.add_flag(cfg, it["week"], it["flag_item"], it["flag_kind"], "misheard",
                                               flag_note(it, v, heard))
    items[key] = row
    save_results(cfg, items)
    return {"key": key, **{k: row.get(k) for k in ("status", "match", "item", "week", "flag_id")}}


def held(cfg: dict, week: str) -> set[str]:
    """Item ids of this week held off the site: large-v3 disagreed and the owner has not resolved the report yet."""
    try:
        if "reels" not in cfg.get("paths", {}):
            return set()
        mism = {r["flag_id"]: r["item"] for r in load_results(cfg).values()
                if r.get("week") == week and r.get("status") == "mismatch" and r.get("flag_id")}
        if not mism:
            return set()
        import feedback
        con = feedback.connect(cfg, write=False)
        if con is None:
            return set(mism.values())
        try:
            q = ",".join("?" * len(mism))
            open_ = {row[0] for row in con.execute(f"SELECT id FROM flags WHERE status='open' AND id IN ({q})", list(mism))}
        finally:
            con.close()
        return {item for fid, item in mism.items() if fid in open_}
    except Exception:   # noqa: BLE001 - a broken check file must never take the reel down
        return set()


def todo(cfg: dict, limit: int | None = None) -> list[dict]:
    done = load_results(cfg)
    out, seen = [], set()
    for it in all_items(cfg):
        if it["key"] in done or it["key"] in seen:
            continue
        seen.add(it["key"])
        out.append({k: it[k] for k in ("key", "week", "kind", "item", "video_id", "start", "end")} | {"pad": PAD_S})
    # newest week first (all_items order), and each stream's clips together so its audio is fetched once
    first = {}
    for i, x in enumerate(out):
        first.setdefault(x["video_id"], i)
    out.sort(key=lambda x: (first[x["video_id"]], x["start"]))
    return out[:limit] if limit else out


def status(cfg: dict) -> dict:
    items = all_items(cfg)
    res = load_results(cfg)
    counts = {"clips on the site": len(items), "checked": 0, "ok": 0, "held now": 0, "mismatch (resolved)": 0,
              "error": 0, "waiting": 0}
    for it in items:
        r = res.get(it["key"])
        if not r:
            counts["waiting"] += 1
            continue
        counts["checked"] += 1
        if r["status"] == "mismatch":
            counts["held now" if it["item"] in held(cfg, it["week"]) else "mismatch (resolved)"] += 1
        else:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
    return counts


def main() -> int:
    from common import load_config
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("todo")
    t.add_argument("--limit", type=int)
    sub.add_parser("record")
    sub.add_parser("status")
    sub.add_parser("rejudge")
    a = ap.parse_args()
    cfg = load_config()
    if a.cmd == "todo":
        print(json.dumps(todo(cfg, a.limit)))
    elif a.cmd == "rejudge":
        rel = rejudge(cfg)
        print(f"released {len(rel)} clip(s): " + " ".join(r["item"] for r in rel))
    elif a.cmd == "record":
        print(json.dumps(record(cfg, json.loads(sys.stdin.read()))))
    else:
        for k, v in status(cfg).items():
            print(f"{k}: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
