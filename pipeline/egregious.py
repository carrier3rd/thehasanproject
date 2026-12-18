"""Egregious: false claims where the record shows he knew better when he said them (owner, 2026-12-17).

A fact-check says a claim is false; it cannot say he knew. "Egregious" is a separate, stricter label, given only when
the archive itself shows knowledge, by one of three tests:

  said_correct_before        he stated the accurate version himself, earlier (an earlier stream, or earlier the same day)
  corrected_on_stream        a guest, someone he was talking to, or chat that he read out or answered told him it was
                             wrong (or he read a source saying so), and he said it anyway (before or after the correction)
  repeated_after_correction  he had been corrected on this claim on an earlier stream and repeated it

For each false fact-check (importance 3+, newest first) Claude gets the claim and its correction, the transcript 15
minutes either side, the chat around it, his earlier transcript lines on the same subject (full-text search) and
earlier fact-checks of the same claim, and answers with a verdict and the evidence as exact quotes with timestamps.
Nothing is published on Claude's word alone: every evidence quote is matched word for word against the transcript
or chat near its timestamp, and a claim with no verified evidence is not egregious. Answers are cached
(archive/reel/egregious/), so a claim is asked once per rubric version; the cap per run keeps the hourly job light.

  egregious.py run [--max N]     ask the next uncached false claims (newest first), then write reels/egregious.json
  egregious.py write             rebuild reels/egregious.json from the cache only (no Claude)
  egregious.py status            how many false claims are checked, how many egregious

reels/egregious.json is read by the site (webcore load_reel), which marks a fact-check egregious only while its
verdict is still false.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import re
import sys
from pathlib import Path

import reel
from common import P, get_logger, load_config

log = get_logger("egregious")

VERSION = 3                                   # 2: earlier-lines search rewritten (stems, rarity, 2+ terms)
                                              # 3: stricter (owner, 2026-12-18): chat he argues with, hedged earlier lines don't count
TESTS = ["said_correct_before", "corrected_on_stream", "repeated_after_correction"]
DEFAULTS = {"egregious_effort": "high", "egregious_max_requests": 10, "egregious_min_importance": 3,
            "egregious_window_s": 900, "egregious_chat_max": 80, "egregious_earlier_lines": 16,
            "egregious_terms": 10, "egregious_subject": 3, "egregious_semantic": 6, "egregious_candidates": 800, "egregious_max_df": 0.05, "egregious_anchor_df": 0.005,
            "egregious_rare_df": 0.00005,
            "egregious_earlier_checks": 6, "egregious_match_s": 120}

RUBRIC = """You review fact-checks of HasanAbi's (Hasan Piker's) Twitch streams for a public archive read by people on
all sides. Each claim below was already checked and found FALSE. Your only question: does the archive itself show
that he knew better when he said it?

Answer egregious = true only if one of these tests is clearly met by evidence in the material given:
- said_correct_before: he himself stated the accurate version (the substance of the correction) before saying the
  false claim: on an earlier stream, or earlier in the same stream. The earlier statement must be plain and assertive;
  a hedged or tentative earlier line ("I think", "I believe", "maybe", "probably", "I'm not sure", a guess or a
  question) does not count.
- corrected_on_stream: on this stream someone told him the claim was wrong - a guest, a person he was speaking with,
  a source he read aloud, or a chat message that he visibly read out or answered in the transcript - and he still made
  the claim (after the correction, or kept repeating it after). Chat he never acknowledges does not count: he cannot
  be shown to have seen it. Chat (or anyone) he disagrees with or argues back at does not count either: a dispute he
  rejects is a disagreement, not proof he knew. It counts only if he accepted the correction (agreed, conceded, or
  repeated the accurate version) and later said the false claim anyway.
- repeated_after_correction: on an earlier stream he was corrected on this same claim (as above), and he said it again.

Be strict. Evidence must be about the same specific fact, not the general topic. Him changing his mind honestly,
hedging ("I think", "I might be wrong"), joking, reading someone else's words, or getting a number slightly off are not
knowledge. A machine transcript can mishear, and speaker labels can be wrong: if the evidence depends on a doubtful
line or label, answer false. When in doubt, egregious = false. This label says publicly that he knew; it must hold up.

Evidence: copy each quote exactly, word for word, from ONE transcript line or chat message given below, with that
line's video_id and its seconds value, and say whether it is from the transcript or chat. Give the evidence that meets
the test (his earlier correct statement, the correction he received, his acknowledgement of it). Do not quote the
false claim itself as evidence.

Answer with one JSON object."""

SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["egregious", "test", "why", "evidence"],
    "properties": {
        "egregious": {"type": "boolean"},
        "test": {"type": "string", "enum": TESTS + ["none"]},
        "why": {"type": "string", "description": "one or two plain sentences a reader can check against the evidence; "
                                                 "empty when egregious is false is fine"},
        "evidence": {"type": "array", "maxItems": 4, "items": {
            "type": "object", "additionalProperties": False, "required": ["video_id", "t", "source", "quote", "note"],
            "properties": {
                "video_id": {"type": "string"},
                "t": {"type": "number", "description": "the seconds value of the line"},
                "source": {"type": "string", "enum": ["transcript", "chat"]},
                "quote": {"type": "string", "description": "copied exactly from that one line or message"},
                "note": {"type": "string", "description": "who said it and what it shows, a few words"}}}}}}

STOP = set(reel.STOP) | set("""for and the his her him its was are has had did not who how why out off per all any
one two his hers own get got put way yes lot let say see too use new old took take taken almost nearly around roughly
three four five six seven eight nine ten hundred thousand dozen course whole entire every never always
said says say that this they them their there what which when where while with would
should could have has had into than then very much many more most some such just only also like really people thing
things percent million billion year years number numbers half""".split())


def settings(cfg: dict) -> dict:
    return {**reel.settings(cfg), **DEFAULTS, **(cfg.get("egregious") or {})}


def out_path(cfg: dict) -> Path:
    return reel.reels_dir(cfg) / "egregious.json"


SUFFIXES = ("ations", "ation", "ings", "ing", "ions", "ion", "ized", "ised", "izes", "ises", "ize", "ise", "ments",
            "ment", "ness", "ally", "ies", "ied", "ers", "ed", "es", "ly", "er", "s", "e", "y")


def stem(w: str) -> str:
    """A crude stem used as an FTS prefix (the index has no stemmer): occupied/occupation/occupy -> occup*,
    apologized/apology -> apolog*. Never shorter than 5 letters; a shorter word is matched whole (see is_prefix)."""
    for suf in SUFFIXES:
        if w.endswith(suf) and len(w) - len(suf) >= 5:
            return w[: -len(suf)]
    return w


def collapse(ts: list[str]) -> list[str]:
    """Drop a term another term already covers as a prefix (militar covers militari), so one word is not counted
    twice."""
    return [t for t in ts if not any(o != t and is_prefix(o) and t.startswith(o) for o in ts)]


def is_prefix(t: str) -> bool:
    """Words of 5+ letters match as prefixes (stems); shorter words and numbers match whole."""
    return not t.isdigit() and len(t) >= 5


def specific(t: str) -> bool:
    """Can this term anchor a match? Not a number under 100 (28, 30: too common to pin a fact)."""
    return not (t.isdigit() and int(t) < 100)


def terms(*texts: str) -> list[str]:
    """Search terms from the claim: stems of words of 3+ letters that are not stop words, and numbers of 2+ digits
    (years, counts, percentages - often the very thing that is wrong). No duplicates, in order of appearance."""
    out = []
    for w in re.findall(r"[a-z][a-z'-]{2,}|\d{2,}", " ".join(texts).lower().replace(",", "").replace("’", "'")):
        w = re.sub(r"'s$", "", w).strip("'-")
        if not w or w in STOP or "'" in w or (not w.isdigit() and len(w) < 3):
            continue
        t = w if w.isdigit() else stem(w)
        if t not in out:
            out.append(t)
    return out


def doc_freq(con, ts: list[str]) -> dict[str, int]:
    """How many transcript lines contain each term (as a prefix for words, exactly for numbers), from the index's
    own vocabulary; one temp table per connection."""
    try:
        con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS temp.turns_vocab USING fts5vocab(main, 'turns_fts', 'row')")
    except Exception as e:
        log.warning("vocab: %s", e)
        return {}
    out = {}
    for t in ts:
        if not is_prefix(t):
            r = con.execute("SELECT doc FROM temp.turns_vocab WHERE term = ?", (t,)).fetchone()
        else:
            r = con.execute("SELECT max(doc), sum(doc) FROM temp.turns_vocab WHERE term >= ? AND term < ?",
                            (t, t + "\uffff")).fetchone()
            r = r and (r[1],)
        out[t] = int(r[0] or 0) if r else 0
    return out


def hits(text: str, ts: list[str]) -> set[str]:
    """Which terms a line contains (word-start prefix match for words, whole number for numbers)."""
    low = text.lower().replace(",", "")
    return {t for t in ts if re.search(rf"\b{re.escape(t)}" + ("" if is_prefix(t) else r"\b"), low)}


def overlap(a: str, b: str) -> float:
    x, y = set(terms(a)), set(terms(b))
    return len(x & y) / len(x | y) if x and y else 0.0


def all_checks(cfg) -> list[dict]:
    """Every published fact-check of every week (with its week), from reels/<week>.json."""
    out = []
    for p in sorted(reel.reels_dir(cfg).glob("????-??-??.json")):
        try:
            r = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for f in r.get("fact_checks", []):
            out.append({**f, "week": r.get("week")})
    return out


def targets(st: dict, checks: list[dict]) -> list[dict]:
    """The false claims of some importance, newest stream first (latest moment in the stream first)."""
    fs = [f for f in checks if f.get("verdict") == "false" and (f.get("importance") or 0) >= st["egregious_min_importance"]]
    return sorted(fs, key=lambda f: (f["date"], f["t"]), reverse=True)


def line(t: dict, vid: str) -> str:
    return f"[{vid} {t['start']:.0f}s {reel.fmt(t['start'])}] {t['speaker']}: {t['text']}"


def earlier_lines(con, st, f: dict) -> list[str]:
    """His earlier lines on the same specific fact, before the claim (earlier streams, or earlier than the 15-minute
    window in the same stream), each with the line before and after it.

    Version 2 (owner, 2026-12-17: "fix the keyword search"). Version 1 OR-ed the six longest words, exact forms only,
    so one long generic word filled every slot and "occupied" never found "occupation". Now: stems as prefixes plus
    numbers, the rarest terms in the archive first (common words dropped), a wide candidate pull, and each candidate
    scored by the rarity of the distinct terms it and its neighbour lines (within 20 s) share with the claim. To count,
    the excerpt must name the claim's subject (one of the 3 rarest words of the claim and his words, not the correction)
    and hold two specific terms (each in at most 0.5% of all lines: names, places, numbers of 100+), one
    of them in the line itself; or the line holds one very rare term (a surname like Takaichi). Prefixes only for
    stems of 5+ letters; contractions dropped."""
    core = terms(f.get("claim", ""), f.get("quote", ""))
    ts = collapse(core + [t for t in terms(f.get("correction", "")) if t not in core])
    if not ts:
        return []
    df = doc_freq(con, ts)
    total = (con.execute("SELECT count(*) FROM turns").fetchone() or [1])[0] or 1
    cap = max(total * st["egregious_max_df"], 50)  # a floor, so a small archive keeps its words
    ok = [t for t in ts if 0 < df.get(t, 0) <= cap]
    subject = set(sorted((t for t in ok if t in core and specific(t)), key=lambda t: df[t])[: st["egregious_subject"]])
    ts = sorted(subject) + sorted((t for t in ok if t not in subject), key=lambda t: df[t])[: st["egregious_terms"]]
    if not subject:
        return []
    idf = {t: math.log(total / df[t]) for t in ts}
    q = " OR ".join(f'"{t}"*' if is_prefix(t) else f'"{t}"' for t in ts)
    try:
        rows = con.execute(
            "SELECT t.id, t.video_id, t.start, v.upload_date, t.text FROM turns_fts JOIN turns t ON t.id = turns_fts.rowid "
            "JOIN videos v ON v.id = t.video_id WHERE turns_fts MATCH ? AND t.speaker = 'Hasan' "
            "AND (v.upload_date < ? OR (t.video_id = ? AND t.start < ?)) ORDER BY bm25(turns_fts) LIMIT ?",
            (q, f["date"], f["video_id"], f["t"] - st["egregious_window_s"], st["egregious_candidates"])).fetchall()
    except Exception as e:                    # no search index (a fresh database): go without
        log.warning("earlier lines: %s", e)
        return []
    rare = max(total * st["egregious_rare_df"], 1)
    anchor = max(total * st["egregious_anchor_df"], 50)  # same floor as cap
    scored = []
    for r in rows:
        ctx = con.execute("SELECT start, speaker, text FROM turns WHERE video_id=? AND id BETWEEN ? AND ? "
                          "AND abs(start - ?) <= 20 ORDER BY start", (r[1], r[0] - 1, r[0] + 1, r[2])).fetchall()
        got = hits(" ".join(c[2] for c in ctx), ts)
        own = hits(r[4], ts)
        anchors = {t for t in got if df[t] <= anchor and specific(t)}
        if not (got & subject):
            continue                          # must be about the claim's own subject, not just the correction's words
        if (len(anchors) >= 2 and anchors & own) or any(df[t] <= rare and specific(t) for t in own):
            scored.append((sum(idf[t] for t in got), r, ctx))
    out, taken = [], []
    for score, r, ctx in sorted(scored, key=lambda x: -x[0]):
        if any(v == r[1] and abs(i - r[0]) <= 2 for v, i in taken):
            continue                          # one excerpt per moment
        taken.append((r[1], r[0]))
        out.append((r[3], r[2], f"-- {r[1]} ({r[3]})\n" + "\n".join(
            line(dict(start=c[0], speaker=c[1], text=c[2]), r[1]) for c in ctx)))
        if len(out) >= st["egregious_earlier_lines"]:
            break
    return [x[2] for x in sorted(out)]


_SEM: dict = {}


def semantic(cfg):
    """The site's meaning-search index (index/vecs.npy, bge-small) and its embedder, loaded once per process; None when
    there is no index (tests, a fresh machine)."""
    try:
        key = str(P(cfg, "index"))
    except (KeyError, TypeError):
        return None
    if key not in _SEM:
        try:
            import search
            idx = search.Index(P(cfg, "index"))
            _SEM[key] = (idx, search.Embedder(cfg)) if len(idx) else None
        except Exception as e:                # no index or no sentence-transformers: word search only
            log.warning("meaning search off: %s", e)
            _SEM[key] = None
    return _SEM[key]


def semantic_moments(con, st, f: dict) -> list[str]:
    """Earlier ~60 s stretches closest in meaning to the claim and to the accurate version (two searches), before the
    claim like earlier_lines; only stretches where Hasan speaks; up to egregious_semantic of them. Added in version 2
    because word search cannot find the same fact said in other words."""
    sem = st.get("_semantic")
    if not sem or not st["egregious_semantic"]:
        return []
    idx, emb = sem
    seen, picks = set(), []
    queries = [f"{f.get('claim', '')} {f.get('quote', '')}".strip(), (f.get("correction") or "").strip()]
    for q in [q for q in queries if q]:
        n = 0
        for i, score in idx.semantic(emb.query(q), 300):
            if n >= (st["egregious_semantic"] + 1) // 2:
                break
            vid, start, end = idx.windows[i]
            if (vid, start) in seen:
                continue
            row = con.execute("SELECT upload_date FROM videos WHERE id=?", (vid,)).fetchone()
            if not row or not (row[0] < f["date"] or (vid == f["video_id"] and end < f["t"] - st["egregious_window_s"])):
                continue
            ts = con.execute("SELECT start, speaker, text FROM turns WHERE video_id=? AND start >= ? AND start < ? "
                             "ORDER BY start", (vid, start, end)).fetchall()
            if not any(t[1] == "Hasan" for t in ts):
                continue
            seen.add((vid, start))
            n += 1
            picks.append((row[0], start, f"-- {vid} ({row[0]}, meaning match {score:.2f})\n" + "\n".join(
                line(dict(start=t[0], speaker=t[1], text=t[2]), vid) for t in ts)))
    return [p[2] for p in sorted(picks)]


def earlier_checks(st, f: dict, checks: list[dict]) -> list[dict]:
    """Earlier fact-checks (any verdict) of what looks like the same claim."""
    def ok(g):
        return g["id"] != f["id"] and (g["date"], g["t"]) < (f["date"], f["t"])
    scored = sorted(((overlap(f.get("claim", ""), g.get("claim", "")), g) for g in checks if ok(g)), key=lambda x: -x[0])
    return [g for s, g in scored if s >= 0.3][: st["egregious_earlier_checks"]]


def request(st, con, f: dict, checks: list[dict]) -> tuple[str, str, str, dict]:
    w = st["egregious_window_s"]
    turns = [t for t in reel.turns_of(con, f["video_id"]) if f["t"] - w <= t["start"] <= f["t"] + w]
    chat = reel.chat_window(con, f["video_id"], f["t"] - 120, f["t"] + 300, st["egregious_chat_max"])
    prior = earlier_checks(st, f, checks)
    parts = [
        f"THE FALSE CLAIM (stream {f['video_id']}, {f['date']}, at {f['t']:.0f}s)",
        f"Claim: {f.get('claim', '')}", f"His words: \"{f.get('quote', '')}\"",
        f"What is accurate: {f.get('correction', '')}", f"How it was checked: {f.get('explanation', '')}", "",
        f"TRANSCRIPT, 15 minutes either side ({f['video_id']})",
        "\n".join(line(t, f["video_id"]) for t in turns) or "(none)", "",
        f"CHAT around the claim ({f['video_id']}; he may not have seen any of it)",
        "\n".join(f"[{f['video_id']} {m['t']:.0f}s chat] {m['text']}" for m in chat) or "(none)", "",
        "EARLIER MOMENTS ON THE SAME SUBJECT (his lines found by word search, then stretches found by meaning search;"
        " either can be off-topic)",
        "\n\n".join(earlier_lines(con, st, f) + semantic_moments(con, st, f)) or "(none found)", "",
        "EARLIER FACT-CHECKS OF WHAT LOOKS LIKE THE SAME CLAIM",
        "\n".join(f"- {g['date']} {g['video_id']} at {g['t']:.0f}s, {g['verdict']}: {g.get('claim', '')} "
                  f"(his words: \"{g.get('quote', '')}\")" for g in prior) or "(none)"]
    return key_of(st, f), RUBRIC, "\n".join(parts), SCHEMA


def key_of(st, f: dict) -> str:
    """One answer per claim and rubric: keyed on the claim, not on the material around it, so a later backfill of older
    fact-checks (which changes that material) never pays to ask the same claim again."""
    return reel.h("egregious", VERSION, st["model"], RUBRIC, f["id"], f.get("claim", ""), f.get("quote", ""))


def verify(con, st, f: dict, answer: dict) -> dict:
    """Keep only evidence that is really there: the quote word for word in a transcript line or chat message within
    egregious_match_s of its timestamp, in a stream that is not later than the claim, and not the claim itself."""
    good = []
    for e in answer.get("evidence") or []:
        vid, t, q = str(e.get("video_id", "")), float(e.get("t") or 0), e.get("quote", "")
        if not q.strip() or reel.norm(q).strip() == "":
            continue
        row = con.execute("SELECT upload_date FROM videos WHERE id=?", (vid,)).fetchone()
        if not row or row[0] > f["date"]:
            continue
        lo, hi = t - st["egregious_match_s"], t + st["egregious_match_s"]
        if e.get("source") == "chat":
            texts = [r[0] for r in con.execute("SELECT text FROM chat WHERE video_id=? AND t BETWEEN ? AND ? "
                                                "AND kind='msg'", (vid, lo, hi))]
        else:
            texts = [r[0] for r in con.execute("SELECT text FROM turns WHERE video_id=? AND start BETWEEN ? AND ?",
                                                (vid, lo, hi))]
        if not any(reel.quoted(q, reel.norm(x)) for x in texts):
            continue
        if vid == f["video_id"] and abs(t - f["t"]) < 15 and reel.quoted(q, reel.norm(f.get("quote", ""))):
            continue                          # the false claim itself is not evidence
        good.append({"video_id": vid, "t": round(t), "source": e.get("source"), "quote": q.strip(),
                     "note": (e.get("note") or "").strip(), "date": row[0]})
    ok = bool(answer.get("egregious")) and answer.get("test") in TESTS and bool(good)
    return {"egregious": ok, "test": answer.get("test") if ok else "none", "why": (answer.get("why") or "").strip() if ok else "",
            "evidence": good if ok else [], "claimed": bool(answer.get("egregious")), "dropped": len(answer.get("evidence") or []) - len(good)}


def write(cfg, st, con, checks: list[dict]) -> dict:
    """reels/egregious.json from the cache: every false claim that has an answer."""
    out = {}
    for f in targets(st, checks):
        got = reel.cache_get(cfg, "egregious", key_of(st, f))
        if not (got and got.get("status") == "succeeded" and isinstance(got.get("result"), dict)):
            continue
        out[f["id"]] = {**verify(con, st, f, got["result"]), "version": VERSION}
    data = {"updated": dt.datetime.now().isoformat(timespec="seconds"), "version": VERSION,
            "method": "Each false claim was checked against the archive for evidence that he knew better when he said "
                      "it: he had said the accurate version before, he was corrected on stream (by a guest, a source "
                      "he read, or chat he answered) and said it anyway, or he repeated it after an earlier "
                      "correction. Claude read the transcript around the claim, the chat, his earlier lines on the "
                      "subject and earlier checks of the same claim; every quote shown as evidence was matched word "
                      "for word against the transcript or chat.",
            "checks": out}
    p = out_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)
    return data


def attach(r: dict, checks: dict) -> dict:
    """The site's side (webcore load_reel): mark a week's fact-checks egregious from reels/egregious.json, only while
    the check's verdict is still false (a correction or withdrawal drops it) and only with verified evidence."""
    for f in r.get("fact_checks", []):
        e = (checks or {}).get(f.get("id"))
        if e and e.get("egregious") and e.get("evidence") and f.get("verdict") == "false":
            f["egregious"] = {"test": e.get("test"), "why": e.get("why", ""), "evidence": e["evidence"]}
    return r


def run(cfg, max_requests: int | None = None) -> dict:
    st = settings(cfg)
    cap = st["egregious_max_requests"] if max_requests is None else max_requests
    checks = all_checks(cfg)
    fs = targets(st, checks)
    con = reel.public_db(cfg)
    try:
        todo = [f for f in fs if not reel.usable(reel.cache_get(cfg, "egregious", key_of(st, f)))]
        st["_semantic"] = semantic(cfg) if todo[:cap] else None    # 170 MB of vectors: only when asking
        need = [request(st, con, f, checks) for f in todo[:cap]]
        print(f"egregious: {len(fs)} false claims of importance {st['egregious_min_importance']}+, "
              f"{len(fs) - len(todo)} answered, {len(todo)} to go; asking {len(need)} now", flush=True)
        stopped = None
        if need:
            try:
                reel.run_cli(cfg, st, "egregious", need)
            except reel.UsageLimit as e:
                stopped = "usage limit"
                log.warning("egregious: Claude unavailable (%s); the rest waits for the next run", e)
        data = write(cfg, st, con, checks)
    finally:
        con.close()
    n = sum(1 for v in data["checks"].values() if v["egregious"])
    print(f"egregious: {len(data['checks'])} answered, {n} egregious -> {out_path(cfg)}"
          + (f" (stopped: {stopped})" if stopped else ""), flush=True)
    return {"answered": len(data["checks"]), "egregious": n, "left": max(0, len(todo) - len(need)), "stopped": stopped}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", choices=["run", "write", "status"])
    ap.add_argument("--max", type=int, default=None, help="Claude requests this run (default egregious_max_requests)")
    a = ap.parse_args()
    cfg = load_config()
    if a.cmd == "run":
        run(cfg, a.max)
    elif a.cmd == "write":
        st = settings(cfg)
        con = reel.public_db(cfg)
        try:
            d = write(cfg, st, con, all_checks(cfg))
        finally:
            con.close()
        print(f"{len(d['checks'])} answered, {sum(1 for v in d['checks'].values() if v['egregious'])} egregious")
    else:
        st = settings(cfg)
        fs = targets(st, all_checks(cfg))
        try:
            d = json.loads(out_path(cfg).read_text(encoding="utf-8"))["checks"]
        except (OSError, ValueError, KeyError):
            d = {}
        print(f"false claims (importance {st['egregious_min_importance']}+): {len(fs)}; answered {len(d)}; "
              f"egregious {sum(1 for v in d.values() if v['egregious'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
