"""Spelling fixes for transcripts (step 4, applying them, is spellings.py). Step 1: find the words Whisper most likely got wrong. Read-only, no LLM.

Whisper misspells names and niche words ("Hassan" for Hasan). The plan (owner, Dec 10 2026):
  1. `candidates` (this file, now): list suspect words cheaply from the transcripts already made.
  2. An LLM reviews only that list (not whole transcripts) and proposes `wrong -> right` fixes.
  3. The owner approves the fix list.
  4. The approved list is applied the same way every time; the original text is kept so any fix can be undone.
The LLM never rewrites transcript text.

What `candidates` writes (folder `spellfix_dir`, default data/spellfix/):
  names.tsv     every capitalised word or run of words seen mid-sentence (likely names), with counts, how many
                VODs, the mean alignment score of its words (low = the aligner was unsure), and two examples.
  variants.tsv  pairs of names that look or sound alike, e.g. Hassan / Hasan, with both counts: the likeliest
                misspellings. `in_glossary` says which side a glossary file spells that way.
Alignment score is wav2vec2's confidence that the word sits where it says, not Whisper's confidence in the
word itself: a weak hint only.

Step 2, `review`: Claude (on the subscription, `claude -p`, no tools) judges the look-alike pairs in batches:
misspelling (and which side is right), two different words, or unsure. Each batch's answer is cached in
review/, so a rerun skips done batches; `--max-batches` caps one run. It writes proposals.tsv: only the
misspellings, with an empty `approve` column for the owner (y / n). Nothing is applied to transcripts here, and
an owner's y/n already in proposals.tsv is kept on rerun. Claude being unavailable (claude_gate) stops the run
quietly; done batches stay.

Usage: python pipeline/spellfix.py candidates [--dir DIR ...] [--glossary FILE ...] [--min-count 2]
       python pipeline/spellfix.py review [--max-batches N] [--batch N] [--model ID]
"""
from __future__ import annotations

import argparse
import csv
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

from common import P, get_logger, load_config, spoken

sys.path.insert(0, str(Path(__file__).resolve().parent))
import claude_gate  # noqa: E402
import spellings  # noqa: E402

TOKEN = re.compile(r"[A-Za-z][A-Za-z'\-]*")
SENT_END = re.compile(r"[.!?]['\"]?$")
# Capitalised words that are not names (sentence starts are skipped separately).
STOP = {"I", "I'm", "I'll", "I've", "I'd", "OK", "Okay", "Oh", "Yeah", "Yes", "No", "Mr", "Mrs", "Ms", "Dr"}


def phonetic(word: str) -> str:
    """Rough sound key: lowercase, letters that often swap merged, vowels after the first letter dropped,
    doubled letters collapsed. Hassan / Hasan / Hasaan -> 'hsn'."""
    w = word.lower().replace("'", "").replace("-", "")
    if not w:
        return ""
    for a, b in (("ph", "f"), ("ck", "k"), ("q", "k"), ("z", "s"), ("c", "k"), ("y", "i"), ("w", "v")):
        w = w.replace(a, b)
    head, tail = w[0], re.sub(r"[aeiouh]", "", w[1:])
    out = head + tail
    return re.sub(r"(.)\1+", r"\1", out)


def names_in(segment: dict) -> list[tuple[str, list[float]]]:
    """Capitalised words or runs of them not at a sentence start. Returns (name, alignment scores)."""
    words = segment.get("words") or []
    if not words:  # no word timings: fall back to the text, no scores
        words = [{"word": w} for w in (segment.get("text") or "").split()]
    out, run, scores, prev_end = [], [], [], True
    for w in words:
        raw = (w.get("word") or "").strip()
        tok = TOKEN.search(raw)
        word = tok.group(0).strip("'-") if tok else ""
        is_name = bool(word) and word[0].isupper() and not prev_end and word not in STOP and len(word) > 1
        if is_name:
            run.append(word)
            if isinstance(w.get("score"), (int, float)):
                scores.append(float(w["score"]))
        if (not is_name or SENT_END.search(raw) or raw.endswith(",")) and run:
            out.append((" ".join(run), scores))
            run, scores = [], []
        prev_end = bool(SENT_END.search(raw)) if raw else prev_end
    if run:
        out.append((" ".join(run), scores))
    return out


def write_tsv(path: Path, rows: list[dict], fields: list[str]) -> None:
    """UTF-8 always (names have accents; common.write_tsv uses the machine's default encoding)."""
    tmp = Path(str(path) + ".tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, delimiter="\t", extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    tmp.replace(path)


def load_glossary(paths: list[str]) -> set[str]:
    terms = set()
    for p in paths:
        for line in Path(p).read_text(encoding="utf-8").splitlines():
            line = line.split("#", 1)[0].strip().split("\t", 1)[0].strip()
            if line:
                terms.add(line)
    return terms


def scan(dirs: list[Path], cfg: dict, min_count: int = 2) -> tuple[list[dict], list[dict]]:
    count, vods, scores = Counter(), defaultdict(set), defaultdict(list)
    examples = defaultdict(list)
    for d in dirs:
        for path in sorted(d.glob("*.json")):  # top level only: subfolders hold other models' copies
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(doc, dict) or "segments" not in doc:
                continue
            vid = doc.get("video_id") or path.stem
            for s in spoken(doc["segments"], cfg):
                for name, sc in names_in(s):
                    count[name] += 1
                    vods[name].add(vid)
                    scores[name] += sc
                    if len(examples[name]) < 2 and vid not in {e.split("@")[0] for e in examples[name]}:
                        text = " ".join((s.get("text") or "").split())[:140]
                        examples[name].append(f"{vid}@{int(s.get('start', 0))}s: {text}")
    names = []
    for n, c in count.items():
        if c < min_count:
            continue
        sc = scores[n]
        names.append({"name": n, "count": c, "vods": len(vods[n]),
                      "mean_score": f"{sum(sc) / len(sc):.3f}" if sc else "",
                      "low_share": f"{sum(x < 0.4 for x in sc) / len(sc):.2f}" if sc else "",
                      "examples": " | ".join(examples[n])})
    names.sort(key=lambda r: -r["count"])
    return names, variants(names)


ENDINGS = ("'s", "s", "es", "n", "an", "ian", "i", "is", "ic", "ism", "ist", "ists", "ese", "ish", "ans", "ians")


def stem(word: str) -> str:
    w = word.lower().replace("’", "'")
    for e in sorted(ENDINGS, key=len, reverse=True):
        if w.endswith(e) and len(w) - len(e) >= 3:
            return w[: -len(e)]
    return w


def same_word(a: str, b: str) -> bool:
    """Case, plural, possessive or demonym forms of one word (Democrat/Democrats, Israel/Israeli/Israel's,
    Iran/Iranian, America/American): not misspellings of each other."""
    x, y = a.lower(), b.lower()
    if x == y:
        return True
    if stem(x) == stem(y):
        return True
    short, long_ = sorted((x, y), key=len)
    return long_.startswith(short) and long_[len(short):] in ENDINGS


def variants(names: list[dict], min_ratio: float = 0.75) -> list[dict]:
    """Pairs of single-word names with the same sound key, or one letter apart and similar overall."""
    single = [r for r in names if " " not in r["name"]]
    by_key = defaultdict(list)
    for r in single:
        by_key[phonetic(r["name"])].append(r)
    by_len = defaultdict(list)
    for r in single:
        by_len[(r["name"][0].lower(), len(r["name"]))].append(r)
    pairs = {}

    def add(a, b, why):
        if same_word(a["name"], b["name"]):
            return
        if why == "sounds alike" and difflib.SequenceMatcher(None, a["name"].lower(), b["name"].lower()).ratio() < 0.6:
            return  # the sound key is loose (Jewish / Jews): also ask for similar letters
        a, b = sorted((a, b), key=lambda r: (-r["count"], r["name"]))
        pairs.setdefault((a["name"], b["name"]), (a, b, why))

    for group in by_key.values():
        if len(group) > 1 and len(phonetic(group[0]["name"])) >= 3:
            for i, a in enumerate(group):
                for b in group[i + 1:]:
                    add(a, b, "sounds alike")
    for (ch, ln), group in by_len.items():  # same first letter, same length or one longer: one-letter slips
        if ln < 4:
            continue
        longer = by_len.get((ch, ln + 1), [])
        for i, a in enumerate(group):
            for b in group[i + 1:] + longer:
                if difflib.SequenceMatcher(None, a["name"].lower(), b["name"].lower()).ratio() >= max(min_ratio, 1 - 1.5 / ln):
                    add(a, b, "one letter apart")
    out = []
    for a, b, why in pairs.values():
        out.append({"common": a["name"], "common_count": a["count"], "rare": b["name"], "rare_count": b["count"],
                    "why": why, "rare_examples": b["examples"]})
    out.sort(key=lambda r: -(r["rare_count"] + r["common_count"]))
    return out


# ---------------------------------------------------------------- step 2: Claude reviews the pairs

REVIEW_DEFAULTS = {"model": "claude-sonnet-5-5", "effort": "medium", "batch": 100, "max_batches": 10,
                   "timeout_s": 900, "claude_bin": "claude"}

SYSTEM = """You check spellings in automatic (Whisper) transcripts of HasanAbi's Twitch streams. Hasan Piker
(spelled Hasan, one s) is a left-wing political streamer; streams cover US and world politics, Israel/Palestine,
other streamers and online drama, games and pop culture. You get pairs of capitalised words that look or sound
alike, with counts across about 225 streams and example lines.

For each pair decide:
- "misspelling": one side is Whisper getting the other wrong (or both are wrong spellings of one name). Give
  `wrong` (exactly as written in the pair) and `right` (the correct spelling, which may be neither side).
- "different": two real, different words or names (Iran / Iraq, Africa / America). Most pairs are this.
- "unsure": you can't tell from what is given.
Be strict: only call a misspelling when you are confident from your knowledge and the examples. These transcripts
are quoted, so a wrong "fix" is worse than a missed one.
`scope`: "everywhere" if the wrong form is never correct in these streams, else "some contexts", and say in
`keep_when` when the wrong form is actually right (e.g. Hassan in "Hassan Nasrallah"). `note`: one short reason.
Answer every pair id given, once."""

SCHEMA = {"type": "object", "required": ["answers"], "additionalProperties": False, "properties": {"answers": {
    "type": "array", "items": {"type": "object", "additionalProperties": False,
                               "required": ["id", "verdict", "wrong", "right", "confidence", "scope", "keep_when", "note"],
                               "properties": {
                                   "id": {"type": "integer"},
                                   "verdict": {"type": "string", "enum": ["misspelling", "different", "unsure"]},
                                   "wrong": {"type": "string"}, "right": {"type": "string"},
                                   "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                                   "scope": {"type": "string", "enum": ["everywhere", "some contexts", ""]},
                                   "keep_when": {"type": "string"}, "note": {"type": "string"}}}}}}

PROPOSAL_FIELDS = ["approve", "wrong", "right", "confidence", "scope", "keep_when", "wrong_count", "right_count",
                   "note", "wrong_examples"]


def read_tsv_utf8(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f, delimiter="\t"))


def ask_claude(text: str, st: dict) -> dict:
    """One `claude -p` call on the subscription, structured answer (same pattern as latest.py)."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_BEDROCK",
                        "CLAUDE_CODE_USE_VERTEX", "ANTHROPIC_MODEL")}
    env["PATH"] = str(Path.home() / ".local" / "bin") + os.pathsep + env.get("PATH", "")
    claude_gate.login_env(env)
    exe = shutil.which(st["claude_bin"], path=env["PATH"]) or st["claude_bin"]
    args = [exe, "-p", "--model", st["model"], "--effort", st["effort"], "--output-format", "json",
            "--no-session-persistence", "--strict-mcp-config", "--disable-slash-commands", "--setting-sources", "",
            "--tools", "", "--system-prompt", SYSTEM, "--json-schema", json.dumps(SCHEMA)]
    try:
        p = subprocess.run(args, input=text, capture_output=True, text=True, encoding="utf-8", env=env,
                           cwd=tempfile.gettempdir(), timeout=st["timeout_s"])
    except OSError as e:
        claude_gate.unavailable("missing", f"claude could not start: {e}", "spellfix.py")
        raise claude_gate.Unavailable(f"claude could not start: {e}")
    try:
        out = json.loads(p.stdout)
    except json.JSONDecodeError:
        why = claude_gate.classify(p.stderr or p.stdout)
        if why in ("usage limit", "logged out", "outage"):
            claude_gate.unavailable(why, (p.stderr or p.stdout)[:300], "spellfix.py")
            raise claude_gate.Unavailable(f"{why}: {(p.stderr or p.stdout).strip()[:200]}")
        raise RuntimeError(f"claude exited {p.returncode}: {(p.stderr or p.stdout)[:300]}")
    if out.get("is_error") or not isinstance(out.get("structured_output"), dict):
        why = claude_gate.classify(out.get("result"), out.get("api_error_status")) if out.get("is_error") else None
        if why in ("usage limit", "logged out", "outage"):
            claude_gate.unavailable(why, str(out.get("result")), "spellfix.py")
            raise claude_gate.Unavailable(f"{why}: {str(out.get('result'))[:200]}")
        raise RuntimeError(f"claude returned no answer: {str(out.get('result'))[:300]}")
    claude_gate.available("spellfix.py")
    return out["structured_output"]


def batch_text(batch: list[dict], examples: dict) -> str:
    lines = []
    for i, r in enumerate(batch):
        lines.append(f"[{i}] {r['common']} ({r['common_count']}x)  vs  {r['rare']} ({r['rare_count']}x)")
        for side in (r["common"], r["rare"]):
            for ex in (examples.get(side) or "").split(" | ")[:2]:
                if ex:
                    lines.append(f"     {side}: {ex.split(': ', 1)[-1][:140]}")
    return "\n".join(lines)


def review(out: Path, st: dict, ask=ask_claude, log=None) -> dict:
    pairs = read_tsv_utf8(out / "variants.tsv")
    names = {r["name"]: r for r in read_tsv_utf8(out / "names.tsv")}
    examples = {n: r.get("examples", "") for n, r in names.items()}
    cache = out / "review"
    cache.mkdir(exist_ok=True)
    stats = {"batches": 0, "asked": 0, "cached": 0, "stopped": None}
    answers = []
    for b in range(0, len(pairs), st["batch"]):
        batch = pairs[b:b + st["batch"]]
        key = hashlib.sha1(json.dumps([(r["common"], r["rare"]) for r in batch]).encode()).hexdigest()[:12]
        f = cache / f"batch_{b // st['batch']:04d}_{key}.json"
        stats["batches"] += 1
        if f.exists():
            got = json.loads(f.read_text(encoding="utf-8")); stats["cached"] += 1
        elif stats["asked"] >= st["max_batches"] or stats["stopped"]:
            continue
        else:
            if claude_gate.blocked("spellfix.py"):
                stats["stopped"] = claude_gate.summary(); continue
            try:
                got = ask(batch_text(batch, examples), st)
            except claude_gate.Unavailable as e:
                stats["stopped"] = str(e); continue
            got = {"pairs": [(r["common"], r["rare"]) for r in batch], "answers": got.get("answers", [])}
            tmp = f.with_suffix(".tmp"); tmp.write_text(json.dumps(got, indent=1), encoding="utf-8"); tmp.replace(f)
            stats["asked"] += 1
            if log:
                log.info("spellfix review: batch %d done (%d asked this run)", b // st["batch"], stats["asked"])
        for a in got["answers"]:
            i = a.get("id")
            if not isinstance(i, int) or not 0 <= i < len(got["pairs"]):
                continue
            pair = got["pairs"][i]
            if a.get("verdict") == "misspelling" and a.get("wrong") in pair and a.get("right") and a["wrong"] != a["right"]:
                answers.append(a)
    write_proposals(out, answers, names)
    stats["proposals"] = len(answers)
    return stats


def write_proposals(out: Path, answers: list[dict], names: dict) -> None:
    """Merge into proposals.tsv, keeping the owner's approve column for (wrong, right) already there."""
    path = out / "proposals.tsv"
    old = {(r["wrong"], r["right"]): r.get("approve", "") for r in read_tsv_utf8(path)}
    rank = {"high": 0, "medium": 1, "low": 2}
    rows, seen = [], set()
    for a in sorted(answers, key=lambda a: (rank.get(a["confidence"], 3), -int(names.get(a["wrong"], {}).get("count") or 0))):
        k = (a["wrong"], a["right"])
        if k in seen:
            continue
        seen.add(k)
        rows.append({"approve": old.get(k, ""), "wrong": a["wrong"], "right": a["right"],
                     "confidence": a["confidence"], "scope": a.get("scope", ""), "keep_when": a.get("keep_when", ""),
                     "wrong_count": names.get(a["wrong"], {}).get("count", ""),
                     "right_count": names.get(a["right"], {}).get("count", ""), "note": a.get("note", ""),
                     "wrong_examples": names.get(a["wrong"], {}).get("examples", "")})
    write_tsv(path, rows, PROPOSAL_FIELDS)


# Words that keep the original spelling next to them, for the approved "some contexts" fixes whose exception is a
# fixed phrase (owner's rulings 2026-12-18 accepted the y/n marks; these are the exceptions the review named).
KEEP = {"Hassan": ("mehdi", "nasrallah,rouhani,nasrallah's"), "Hassan's": ("mehdi", ""),
        "Kiev": ("chicken", ""), "Boras": ("scott", "")}


def export(proposals: Path, dest: Path) -> dict:
    """fixes.tsv (spellings.py's list) from the approved rows of proposals.tsv. keep_prev/keep_next/any_case already in dest
    are kept; new rows get KEEP's. Several approved targets for one wrong form: the first (highest confidence) wins."""
    old = {r["wrong"]: r for r in spellings.read(dest)}
    rows, seen, skipped = [], set(), []
    for r in read_tsv_utf8(proposals):
        if (r.get("approve") or "").strip().lower() != "y":
            continue
        w, right = r["wrong"].strip(), r["right"].strip()
        if w in seen:
            skipped.append(f"{w} -> {right}")
            continue
        seen.add(w)
        kp, kn = KEEP.get(w, ("", ""))
        ac = ""
        if w in old:
            kp, kn, ac = old[w].get("keep_prev", ""), old[w].get("keep_next", ""), old[w].get("any_case", "")
        rows.append({"wrong": w, "right": right, "keep_prev": kp, "keep_next": kn, "any_case": ac,
                     "note": f"{r.get('scope', '')}; {r.get('keep_when', '')}".strip("; ")})
    dest.parent.mkdir(parents=True, exist_ok=True)
    write_tsv(dest, rows, spellings.FIELDS)
    return {"fixes": len(rows), "duplicates_skipped": skipped, "to": str(dest)}


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("candidates", help="list suspect words (read-only)")
    c.add_argument("--dir", action="append", default=[], help="transcript folder (default: paths.transcripts)")
    c.add_argument("--glossary", action="append", default=[], help="file with one correct spelling per line")
    c.add_argument("--min-count", type=int, default=2)
    c.add_argument("--out", default=None, help="output folder (default: spellfix_dir or data/spellfix)")
    r = sub.add_parser("review", help="Claude judges variants.tsv in batches -> proposals.tsv (nothing applied)")
    r.add_argument("--out", default=None, help="spellfix folder (default: spellfix_dir or data/spellfix)")
    r.add_argument("--max-batches", type=int, default=None)
    r.add_argument("--batch", type=int, default=None)
    r.add_argument("--model", default=None)
    e = sub.add_parser("export", help="approved rows of proposals.tsv -> the fixes list build_db applies")
    e.add_argument("--out", default=None, help="spellfix folder holding proposals.tsv")
    e.add_argument("--to", default=None, help="fixes file (default: spellfix_fixes or <private_dir>/spellfix/fixes.tsv)")
    a = ap.parse_args(argv)
    cfg = load_config()
    log = get_logger("spellfix", cfg)
    if a.cmd == "export":
        out = Path(a.out or cfg.get("spellfix_dir") or P(cfg, "transcripts").parent / "spellfix")
        stats = export(out / "proposals.tsv", Path(a.to) if a.to else spellings.path_of(cfg))
        log.info("spellfix export: %s", stats)
        print(json.dumps(stats))
        return
    if a.cmd == "review":
        out = Path(a.out or cfg.get("spellfix_dir") or P(cfg, "transcripts").parent / "spellfix")
        st = {**REVIEW_DEFAULTS, **(cfg.get("spellfix") or {})}
        for k in ("max_batches", "batch", "model"):
            if getattr(a, k) is not None:
                st[k] = getattr(a, k)
        stats = review(out, st, log=log)
        log.info("spellfix review: %s", stats)
        print(json.dumps(stats))
        return
    dirs = [Path(d) for d in a.dir] or [P(cfg, "transcripts")]
    out = Path(a.out or cfg.get("spellfix_dir") or P(cfg, "transcripts").parent / "spellfix")
    out.mkdir(parents=True, exist_ok=True)
    names, pairs = scan(dirs, cfg, a.min_count)
    gloss = load_glossary(a.glossary)
    for r in pairs:
        r["in_glossary"] = ",".join(x for x in (r["common"], r["rare"]) if x in gloss)
    write_tsv(out / "names.tsv", names, ["name", "count", "vods", "mean_score", "low_share", "examples"])
    write_tsv(out / "variants.tsv", pairs,
              ["common", "common_count", "rare", "rare_count", "why", "in_glossary", "rare_examples"])
    log.info("spellfix candidates: %d names, %d look-alike pairs -> %s", len(names), len(pairs), out)
    print(f"{len(names)} names, {len(pairs)} look-alike pairs -> {out}")


if __name__ == "__main__":
    main()
