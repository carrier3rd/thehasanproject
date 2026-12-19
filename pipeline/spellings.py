"""Spelling fixes, step 4: apply the owner-approved `wrong -> right` list (owner, 2026-12-18).

The transcript files are never changed: the original Whisper text stays in data/transcripts/*.json. The fixes are
applied when build_db loads a transcript into archive.db (so search, the watch page and everything built from the
database see the fixed spelling), the same way every time, new streams included. Removing a row from the list and
rebuilding undoes that fix; the list's contents are part of build_db's per-VOD hash, so any change reloads every VOD.

The list is `spellfix_fixes` (default: <private_dir>/spellfix/fixes.tsv), written by `spellfix.py export` from the
approved (`approve` = y) rows of proposals.tsv. Columns:
  wrong, right   whole word, case-sensitive unless any_case ("Hassan" -> "Hasan"; "Hassan's" becomes "Hasan's" too)
  keep_prev      words (comma-separated, any case) that, as the word right before, keep the original
                 (Kiev after "chicken" stays Kiev)
  keep_next      the same for the word right after (Hassan before "Nasrallah" stays Hassan)
  any_case       y: also match the wrong form in any capitalisation ("hassan", "HASSAN"), still writing `right`
                 as given. Only for rows whose lowercase form is never a real word here (Regent ruling 2026-12-18:
                 "walls", "mars", "cedar" stay case-sensitive).

Quotes saved before a fix (fact-checks, egregious evidence) still match: reel.quoted also tries the quote with the
fixes applied.
"""
from __future__ import annotations

import csv
import hashlib
import json
import re
from pathlib import Path

FIELDS = ["wrong", "right", "keep_prev", "keep_next", "any_case", "note"]
_ACTIVE: dict | None = None


def path_of(cfg: dict) -> Path | None:
    p = cfg.get("spellfix_fixes")
    if p:
        p = Path(p)
        if not p.is_absolute():
            p = Path(cfg.get("_private") or cfg.get("_root") or ".") / p
        return p
    if cfg.get("_private"):
        return Path(cfg["_private"]) / "spellfix" / "fixes.tsv"
    return None


def read(path: Path | None) -> list[dict]:
    if not path or not path.is_file():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f, delimiter="\t"))
    return [r for r in rows if (r.get("wrong") or "").strip() and (r.get("right") or "").strip()
            and r["wrong"].strip() != r["right"].strip()]


def compile_fixes(rows: list[dict]) -> dict:
    """{"map": wrong -> (right, keep_prev set, keep_next set), "re": one alternation, longest first, "sig": hash}."""
    m, ci = {}, {}
    for r in rows:
        w = r["wrong"].strip()
        split = lambda s: {x.strip().lower() for x in (s or "").split(",") if x.strip()}
        m[w] = (r["right"].strip(), split(r.get("keep_prev")), split(r.get("keep_next")))
        if (r.get("any_case") or "").strip().lower() == "y":
            ci.setdefault(w.lower(), m[w])
    anycase = {w for w in m if w.lower() in ci and ci[w.lower()] is m[w]}
    sig = hashlib.sha1(json.dumps(sorted((k, v[0], sorted(v[1]), sorted(v[2]), k in anycase) for k, v in m.items()))
                       .encode()).hexdigest()[:12] if m else ""
    rx = None
    if m:
        alt = "|".join(f"(?i:{re.escape(w)})" if w in anycase else re.escape(w)
                       for w in sorted(m, key=len, reverse=True))
        rx = re.compile(rf"(?<![\w])({alt})(?![\w])")
    ci_key = {w.lower(): w for w in anycase}
    return {"map": m, "ci": ci, "ci_key": ci_key, "anycase": anycase, "re": rx, "sig": sig}


def vod_sig(texts, fx: dict | None) -> str:
    """Fingerprint of only the fixes whose wrong form occurs in these texts (a VOD's segments).
    build_db hashes this per VOD, so adding or changing a fix reloads just the VODs it can touch.
    Over-counts on purpose (a match kept by keep_prev/keep_next still counts); never under-counts."""
    if not fx or not fx.get("re"):
        return ""
    m, hit = fx["map"], set()
    for t in texts:
        for mo in fx["re"].finditer(t or ""):
            w = mo.group(1)
            hit.add(w if w in m else fx["ci_key"][w.lower()])
    if not hit:
        return ""
    ent = sorted((k, m[k][0], sorted(m[k][1]), sorted(m[k][2]), k in fx["anycase"]) for k in hit)
    return hashlib.sha1(json.dumps(ent).encode()).hexdigest()[:12]


def load(cfg: dict) -> dict:
    return compile_fixes(read(path_of(cfg)))


_PREV = re.compile(r"([\w']+)\W*$")
_NEXT = re.compile(r"^\W*([\w']+)")


def fix_text(text: str, fx: dict | None) -> str:
    if not text or not fx or not fx.get("re"):
        return text

    def sub(mo):
        w = mo.group(1)
        right, kp, kn = fx["map"].get(w) or fx["ci"][w.lower()]
        if kp:
            p = _PREV.search(text[:mo.start()])
            if p and p.group(1).lower() in kp:
                return mo.group(0)
        if kn:
            n = _NEXT.search(text[mo.end():])
            if n and n.group(1).lower() in kn:
                return mo.group(0)
        return right

    return fx["re"].sub(sub, text)


def active() -> dict:
    """The fixes of this install's config, loaded once per process (for quote matching)."""
    global _ACTIVE
    if _ACTIVE is None:
        try:
            from common import load_config
            _ACTIVE = load(load_config())
        except Exception:
            _ACTIVE = compile_fixes([])
    return _ACTIVE


def set_active(fx: dict | None) -> None:
    """Tests: use these fixes instead of the config's."""
    global _ACTIVE
    _ACTIVE = fx
