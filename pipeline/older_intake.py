"""Take in the older YouTube re-uploads the GPU PC sends (deploy/pc/windows/older_handoff.py), on the hub.

The PC copies one folder per video into data/incoming/<id>/: manifest.json plus the files it lists
(<id>.meta.json and <id>.info.json for data/audio, <id>.jsonl.gz for data/chat when the stream's chat could be
aligned, <id>.emb.npz and last <id>.json for data/transcripts). For each folder this script
  - checks every file's sha256 against the manifest (a mismatch leaves the folder for the PC to send again),
  - refuses a video whose stream the archive already has from Twitch (same stream date), so nothing is doubled,
  - moves the files into place, the transcript last, and never replaces a file that is already there: an existing
    file with the same content counts as done; one with different content is a conflict, left as it is and reported.
The next hourly build (win/hub.py run) then loads them like any other VOD. Prints one JSON line per folder.

A chat bundle (manifest "kind": "chat", 2026-11-29) adds chat to a stream already here: <id>.sync.json (start time and
chat anchors from the PC's Whisper-word alignment; align_chat.py reads it because the stream's meta.json is left as it
is) and <id>.jsonl.gz, both into data/chat/, the .sync.json first. Same checks and the same never-replace rule; a
bundle for a stream whose transcript is not here is refused ("not_loaded") and left for the PC to send again.

  older_intake.py [--only ID]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
from pathlib import Path

from common import P, get_logger, load_config, make_dirs

log = get_logger("older_intake")
DEST = {".meta.json": "audio", ".info.json": "audio", ".sync.json": "chat", ".jsonl.gz": "chat", ".emb.npz": "transcripts",
        ".json": "transcripts"}


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def dest_dir(cfg: dict, name: str) -> Path:
    for suffix, key in DEST.items():          # longest suffixes first: .meta.json before .json
        if name.endswith(suffix):
            return P(cfg, key)
    raise ValueError(f"unexpected file {name}")


def twitch_twin(cfg: dict, upload_date: str) -> str | None:
    """A non-YouTube video in the archive with the same stream date (the archive already has this stream)."""
    db = P(cfg, "archive_db")
    if not db.exists() or not upload_date:
        return None
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        row = con.execute("SELECT id FROM videos WHERE upload_date=? AND COALESCE(platform,'') != 'youtube' LIMIT 1",
                          (upload_date,)).fetchone()
    finally:
        con.close()
    return row[0] if row else None


def intake_one(cfg: dict, folder: Path) -> dict:
    vid = folder.name
    out = {"id": vid, "status": "", "files": {}}
    try:
        man = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {**out, "status": "incomplete", "why": "no manifest yet"}
    files = man.get("files") or {}
    for name, digest in files.items():
        p = folder / name
        if not p.exists() or sha256(p) != digest:
            return {**out, "status": "bad_copy", "why": f"{name}: missing or sha256 mismatch"}
    chat_only = man.get("kind") == "chat"
    if chat_only:
        if set(files) - {f"{vid}.sync.json", f"{vid}.jsonl.gz"}:
            return {**out, "status": "error", "why": "a chat bundle may only carry <id>.sync.json and <id>.jsonl.gz"}
        if not (P(cfg, "transcripts") / f"{vid}.json").exists():
            return {**out, "status": "not_loaded", "why": "the stream is not in the hub yet"}
    twin = None if chat_only else twitch_twin(cfg, man.get("upload_date", ""))
    if twin:
        shutil.rmtree(folder, ignore_errors=True)
        return {**out, "status": "duplicate", "why": f"the archive has this stream from Twitch ({twin})"}
    last = f"{vid}.jsonl.gz" if chat_only else f"{vid}.json"
    order = sorted(files, key=lambda n: n == last)        # the transcript (chat: the chat) last: a build in between
                                                          # sees all or nothing
    conflicts = []
    for name in order:
        target = dest_dir(cfg, name) / name
        if target.exists():
            same = sha256(target) == files[name]
            out["files"][name] = "already there" if same else "conflict (kept the hub's file)"
            if not same:
                conflicts.append(name)
            continue
        part = target.with_name(f".{name}.part")
        shutil.copyfile(folder / name, part)
        if sha256(part) != files[name]:
            part.unlink(missing_ok=True)
            return {**out, "status": "bad_copy", "why": f"{name}: changed while copying"}
        part.replace(target)
        out["files"][name] = "copied"
    shutil.rmtree(folder, ignore_errors=True)
    out["status"] = "conflict" if conflicts else "in_hub"
    if conflicts:
        out["why"] = "kept the hub's own " + ", ".join(conflicts)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only")
    a = ap.parse_args()
    cfg = load_config()
    make_dirs(cfg)
    inbox = P(cfg, "audio").parent / "incoming"
    if not inbox.is_dir():
        return 0
    for folder in sorted(p for p in inbox.iterdir() if p.is_dir() and not p.name.startswith(".")):
        if a.only and folder.name != a.only:
            continue
        try:
            r = intake_one(cfg, folder)
        except Exception as e:  # noqa: BLE001
            r = {"id": folder.name, "status": "error", "why": repr(e)[:300]}
        if r["status"] not in ("incomplete",):
            log.info("%s: %s %s", r["id"], r["status"], r.get("why", ""))
        print(json.dumps(r))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
