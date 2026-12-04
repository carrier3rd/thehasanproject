"""Move the audio of finished VODs to Google Drive to free disk (owner, 2026-11-29).

  offload_audio.py plan            what would move and what stays, with the reason (changes nothing)
  offload_audio.py run [--limit N] upload, verify, record, then delete the local file, one VOD at a time
  offload_audio.py restore ID...   bring audio back from Drive (re-transcribing, voice clips, qa.py --label)
  offload_audio.py status          how much is on Drive

The rule. A VOD's audio leaves this disk only when all of this holds:
  - its transcript is final: data/transcripts/<id>.json reads as JSON, was made by whisper_model or a final_models entry, has
    segments, and build_db has loaded it (videos.transcript_hash);
  - no job will read the audio again: the muted-span file exists (muted.py), chat anchors exist (align_chat.py), and
    no yt-dlp leftover sits next to it (download.py would fetch it again);
  - the stream ended more than `keep_days` (7) ago. A VOD with no known end time stays.
Anything pending, in progress or recent therefore stays, and so does everything the rule cannot prove.

A local file is deleted only after (1) its size and MD5 on Drive equal the local ones, (2) `rclone check` agrees,
and (3) the manifest line is on disk. Manifest: logs/drive-moved.jsonl, one JSON line per move or restore (id, file,
size, md5, sha256, Drive path, time). logs/ is in the restic backup. The .info.json and .meta.json files stay here.

Twitch deletes VODs after about 60 days, so for older streams the Drive copy is the only audio left: never delete
from Drive on the strength of "it can be downloaded again".

download.py counts moved ids as held (common.offloaded_audio), so nothing is downloaded twice. pending.py, muted.py
and process.py only look at audio that is here, and these VODs are finished for all three.

Settings (config `offload`): remote (default gdrive:audio), keep_days (7). rclone: backup.rclone_bin, else PATH.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from common import P, drive_manifest, get_logger, load_config, lock, offloaded_audio

log = get_logger("offload_audio")
DEFAULTS = {"remote": "gdrive:audio", "keep_days": 7}
LEFTOVER_OK = (".info.json", ".meta.json")


def settings(cfg: dict) -> dict:
    return {**DEFAULTS, **(cfg.get("offload") or {})}


def rclone_bin(cfg: dict) -> str:
    for c in ((cfg.get("backup") or {}).get("rclone_bin"), shutil.which("rclone")):
        if c and os.path.exists(c):
            return c
    raise RuntimeError("rclone not found (set backup.rclone_bin)")


def rclone(cfg: dict, *args, timeout: int = 6 * 3600) -> subprocess.CompletedProcess:
    return subprocess.run([rclone_bin(cfg), *args], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout)


def hashes(path: Path) -> tuple[str, str]:
    md5, sha = hashlib.md5(), hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            md5.update(block)
            sha.update(block)
    return md5.hexdigest(), sha.hexdigest()


def remote_file(cfg: dict, remote: str, name: str) -> dict | None:
    """{"Size", "Hashes": {"md5"}} of one file on Drive, or None when it is not there."""
    r = rclone(cfg, "lsjson", "--hash", "--files-only", f"{remote}/{name}", timeout=600)
    if r.returncode != 0:
        return None
    try:
        rows = json.loads(r.stdout or "[]")
    except ValueError:
        return None
    return rows[0] if len(rows) == 1 and rows[0].get("Name") == name else None


def verified_on_drive(cfg: dict, remote: str, path: Path, md5: str) -> str | None:
    """None when Drive holds this exact file; otherwise what is wrong."""
    rf = remote_file(cfg, remote, path.name)
    if not rf:
        return "not on Drive"
    if rf.get("Size") != path.stat().st_size:
        return f"size on Drive {rf.get('Size')} != local {path.stat().st_size}"
    got = ((rf.get("Hashes") or {}).get("md5") or "").lower()
    if got != md5:
        return f"MD5 on Drive {got or 'missing'} != local {md5}"
    r = rclone(cfg, "check", str(path.parent), remote, "--include", path.name, "--one-way")
    if r.returncode != 0:
        return f"rclone check failed: {(r.stderr or r.stdout).strip()[-200:]}"
    return None


def append_manifest(cfg: dict, row: dict) -> None:
    p = drive_manifest(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


def why_keep(cfg: dict, audio: Path, con, now: float, keep_days: float) -> str | None:
    """Why this audio file must stay here, or None when the rule lets it go."""
    vid, adir = audio.stem, audio.parent
    left = [f.name for f in adir.glob(f"{vid}.*") if f != audio and not f.name.endswith(LEFTOVER_OK)]
    if left:
        return "download or conversion not finished (" + ", ".join(left) + ")"
    try:
        info = json.loads((adir / f"{vid}.info.json").read_text(encoding="utf-8"))
        end = float(info["timestamp"]) + float(info.get("duration") or 0)
    except (OSError, ValueError, KeyError, TypeError):
        return "stream time unknown (no usable info.json)"
    if now - end < keep_days * 86400:
        return f"stream ended {(now - end) / 86400:.1f} days ago (kept for {keep_days:g})"
    tp = P(cfg, "transcripts") / f"{vid}.json"
    if not tp.exists():
        return "no transcript yet (pending)"
    try:
        doc = json.loads(tp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "transcript does not read as JSON"
    final = {cfg.get("whisper_model"), *(cfg.get("final_models") or [])}   # large-v3 and turbo both count (2026-12-03)
    if doc.get("model") not in final or not doc.get("segments"):
        return f"transcript is not final (model {doc.get('model')!r}, {len(doc.get('segments') or [])} segments)"
    if not (P(cfg, "muted") / f"{vid}.json").exists():
        return "muted spans not detected yet"
    row = con.execute("SELECT transcript_hash FROM videos WHERE id=?", (vid,)).fetchone() if con else None
    if not row or not row[0]:
        return "transcript not loaded into the archive yet"
    if not con.execute("SELECT 1 FROM chat_anchors WHERE video_id=? LIMIT 1", (vid,)).fetchone():
        return "chat not aligned yet"
    return None


def survey(cfg: dict, now: float | None = None) -> tuple[list[Path], list[tuple[Path, str]]]:
    now = now or time.time()
    st = settings(cfg)
    db = P(cfg, "archive_db")
    con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=60) if db.exists() else None
    go, stay = [], []
    try:
        for audio in sorted(P(cfg, "audio").glob(f"*.{cfg['audio_format']}")):
            why = why_keep(cfg, audio, con, now, float(st["keep_days"]))
            (stay.append((audio, why)) if why else go.append(audio))
    finally:
        if con:
            con.close()
    return go, stay


def move_one(cfg: dict, audio: Path, remote: str) -> str | None:
    """Upload, verify, record, delete. Returns None when the local file is gone and safe on Drive, else the problem."""
    size = audio.stat().st_size
    md5, sha = hashes(audio)
    if verified_on_drive(cfg, remote, audio, md5):          # not there yet (or not identical): upload
        r = rclone(cfg, "copyto", str(audio), f"{remote}/{audio.name}", "--drive-chunk-size=64M", "--retries=5")
        if r.returncode != 0:
            return f"upload failed: {(r.stderr or r.stdout).strip()[-200:]}"
    problem = verified_on_drive(cfg, remote, audio, md5)
    if problem:
        return problem
    if audio.stat().st_size != size:
        return "the local file changed during the upload"
    if audio.stem not in offloaded_audio(cfg):
        append_manifest(cfg, {"action": "moved", "id": audio.stem, "file": audio.name, "size": size, "md5": md5,
                              "sha256": sha, "drive": f"{remote}/{audio.name}",
                              "local": str(audio), "t": time.strftime("%Y-%m-%dT%H:%M:%S%z")})
    audio.unlink()
    return None


def restore_one(cfg: dict, vid: str, remote: str) -> str | None:
    rows = [r for r in read_manifest(cfg) if r.get("id") == vid and r.get("action") == "moved"]
    if not rows:
        return "not in the manifest"
    row = rows[-1]
    dest = P(cfg, "audio") / row["file"]
    if dest.exists():
        return "already here"
    part = dest.with_name(dest.name + ".restoring")
    r = rclone(cfg, "copyto", row["drive"], str(part), "--retries=5")
    if r.returncode != 0 or not part.exists():
        return f"download failed: {(r.stderr or r.stdout).strip()[-200:]}"
    if hashes(part)[1] != row["sha256"]:
        part.unlink()
        return "sha256 of the downloaded file does not match the manifest"
    part.replace(dest)                                   # file first: a stop here leaves it both here and "moved"
    append_manifest(cfg, {"action": "restored", "id": vid, "file": row["file"], "drive": row["drive"],
                          "t": time.strftime("%Y-%m-%dT%H:%M:%S%z")})
    return None


def read_manifest(cfg: dict) -> list[dict]:
    try:
        return [json.loads(x) for x in drive_manifest(cfg).read_text(encoding="utf-8").splitlines() if x.strip()]
    except OSError:
        return []


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["plan", "run", "restore", "status"])
    ap.add_argument("ids", nargs="*")
    ap.add_argument("--limit", type=int)
    a = ap.parse_args()
    cfg = load_config()
    st = settings(cfg)
    remote = st["remote"].rstrip("/")
    if a.cmd == "status":
        held = offloaded_audio(cfg)
        size = sum(r.get("size", 0) for r in read_manifest(cfg) if r.get("action") == "moved" and r.get("id") in held)
        print(f"{len(held)} audio file(s) on Drive ({remote}), {size / 1e9:.2f} GB; manifest {drive_manifest(cfg)}")
        return 0
    if a.cmd == "restore":
        bad = 0
        with lock(cfg, "offload_audio"):
            for vid in a.ids:
                problem = restore_one(cfg, vid, remote)
                print(f"{vid}: {problem or 'restored'}")
                bad += bool(problem and problem != "already here")
        return 1 if bad else 0
    go, stay = survey(cfg)
    if a.cmd == "plan":
        for audio, why in stay:
            print(f"stay  {audio.stem}  {why}")
        for audio in go:
            print(f"move  {audio.stem}  {audio.stat().st_size / 1e6:.0f} MB")
        print(f"{len(go)} to move ({sum(p.stat().st_size for p in go) / 1e9:.2f} GB), {len(stay)} stay "
              f"({sum(p.stat().st_size for p, _ in stay) / 1e9:.2f} GB); destination {remote}")
        return 0
    moved = failed = freed = 0
    with lock(cfg, "offload_audio"):
        for audio in go[:a.limit] if a.limit else go:
            size = audio.stat().st_size
            try:
                problem = move_one(cfg, audio, remote)
            except Exception as e:                      # one bad file never stops the rest, and is never deleted
                problem = repr(e)
            if problem:
                failed += 1
                log.error("%s: kept here: %s", audio.stem, problem)
            else:
                moved += 1
                freed += size
                log.info("%s: on Drive, verified (size + MD5), local copy deleted (%.0f MB)", audio.stem, size / 1e6)
    log.info("offload: moved %d (%.2f GB), failed %d, stayed %d", moved, freed / 1e9, failed, len(stay))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
