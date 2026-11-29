"""Send the older YouTube re-uploads transcribed on this PC to the hub (owner OK, 2026-11-29).

The older queue (runner.py older()) leaves its transcripts in older/transcripts/yt_<id>.json. For each finished one
this builds the hub's inputs under older/handoff/<id>/ and copies that folder into the hub's data/incoming/, where
pipeline/older_intake.py checks every file's sha256, refuses streams the archive already has from Twitch, and moves the
files into place without ever replacing one. The hourly build then puts the stream on the site.

Files per video (the video id is the plain YouTube id, as for the older streams loaded on 2026-11-12):
  <id>.info.json    title, the stream's own date (from the title, older/sync.jsonl), duration
  <id>.meta.json    platform/embed youtube (YouTube player, timestamps), source label "YouTube re-upload", the sync
                    record; with chat also stream_start_unix + chat_anchors (deploy/pc/older_export.py)
  <id>.jsonl.gz     chat, only for sync status "ok" without trim_suspect_hours: the day's public log (older/chat/) put on
                    the video's clock with the caption-vote anchors; "aligned from public logs (approximate)"
  <id>.emb.npz      speaker embeddings, as for livestreams
  <id>.json         the transcript (video_id set to <id>), copied last
Skipped, and remembered in older/handoff.json: "NO STREAM TODAY" placeholders and near-empty transcripts. Videos
synced "no_captions" (the whole approved queue so far) or "weak" get no chat.

  python older_handoff.py run [--only YTID] [--dry-run]     everything finished and not sent yet
  python older_handoff.py status
runner.py calls send() after each older transcript and run_all() when it starts, so new ones flow on their own.
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = next(p for p in Path(__file__).resolve().parents if (p / "pipeline" / "process.py").exists())
OLDER = ROOT / "older"
OUT = OLDER / "handoff"
STATE = OLDER / "handoff.json"
LOG = ROOT / "logs" / "older-handoff.log"
HUB_HOST = os.environ.get("VOD_HUB_HOST", "server")
HUB_REL = os.environ.get("VOD_HUB_REL", "projects/hasan-hub")
HUB = Path.home() / HUB_REL
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", HUB_HOST]
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)

SOURCE_LABEL = "YouTube re-upload"
CHAT_NOTE = "aligned from public logs (approximate)"
MIN_WORDS = 500                 # less than this is a "no stream today" screen or a broken file, not a stream
PLACEHOLDER = re.compile(r"\bno stream today\b", re.I)


def log(msg: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def load_json(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save_json(p: Path, value) -> None:
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def sync_records(path: Path | None = None) -> dict[str, dict]:
    path = path or OLDER / "sync.jsonl"
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            r = json.loads(line)
            out[r["yt"]] = r
    return out


# ---------------------------------------------------------------- the records (pure: tested in tests/test_older.py)
def spoken_words(doc: dict) -> int:
    return sum(len((s.get("text") or "").split()) for s in doc.get("segments") or [])


def skip_reason(rec: dict, doc: dict) -> str | None:
    if PLACEHOLDER.search(rec.get("title") or ""):
        return "placeholder upload (no stream that day)"
    n = spoken_words(doc)
    if n < MIN_WORDS:
        return f"only {n} words transcribed"
    return None


def chat_plan(rec: dict) -> tuple[bool, str]:
    """(build chat?, why). Chat only when the caption vote found a clear start and no hour looked trimmed."""
    status = rec.get("status")
    if status != "ok":
        return False, f"sync status {status}: no reliable start time, so no chat"
    if rec.get("trim_suspect_hours"):
        return False, f"upload looks trimmed (hours {rec['trim_suspect_hours']}): no chat"
    return True, CHAT_NOTE


def video_records(yt: str, rec: dict, doc: dict, chat: dict | None = None) -> tuple[dict, dict, dict]:
    """-> (info, meta, transcript) for the hub. `chat`: {"stream_start_unix", "chat_anchors"} when chat is sent."""
    day = dt.date.fromisoformat(rec["date"])
    url = f"https://www.youtube.com/watch?v={yt}"
    segs = doc.get("segments") or []
    dur = int(float(rec.get("duration") or 0) or (segs[-1]["end"] if segs else 0))
    info = {"title": rec.get("title") or yt, "upload_date": day.strftime("%Y%m%d"), "duration": dur, "webpage_url": url}
    meta = {"platform": "youtube", "source_url": url, "embed_type": "youtube", "embed_id": yt,
            "source_label": SOURCE_LABEL, "stream_date": rec["date"],
            "sync": {k: rec.get(k) for k in ("status", "strength", "start_utc", "trim_suspect_hours") if k in rec}}
    if chat:
        meta.update(stream_start_unix=int(chat["stream_start_unix"]), stream_start_source="caption_sync",
                    chat_anchors=chat["chat_anchors"], chat_source_note=CHAT_NOTE)
    transcript = {**doc, "video_id": yt}
    return info, meta, transcript


def aligned_chat(yt: str, rec: dict) -> tuple[dict, list[dict]] | None:
    """Anchors and stream-clock chat rows from the cached captions and day logs (never downloads anything)."""
    day = dt.date.fromisoformat(rec["date"])
    need = [OLDER / "captions" / f"{yt}.json3.gz"] + [OLDER / "chat" / f"{d}.txt.gz" for d in (day, day + dt.timedelta(days=1))]
    if not need[0].exists() or not need[1].exists():
        return None
    for d in (Path(__file__).resolve().parents[1], OLDER):       # deploy/pc/ in the repo, older/ on the PC
        if (d / "older_export.py").exists() and str(d) not in sys.path:
            sys.path.insert(0, str(d))
    import older_export as ox
    import older_sync as osy
    import math
    words = osy.captions(yt)
    d0, d1 = osy.chat_day(day), (osy.chat_day(day + dt.timedelta(days=1)) if need[2].exists() else None)
    chat = [(t, w) for t, txt in (d0 or []) + (d1 or []) for w in set(osy.tok(txt))]
    dur = float(rec["duration"])
    anchors, _ = ox.anchors_for(words, chat, rec["offset_raw"], dur)
    start = rec["start_unix"]
    s_int = math.floor(start)
    anchors = [[t, round(o + start - s_int, 2), c] for t, o, c in anchors]
    offs = [o for _, o, _ in anchors]
    rows = ox.chat_rows(day, s_int + min(offs) - 60, s_int + max(offs) + dur + 60, s_int)
    return {"stream_start_unix": s_int, "chat_anchors": anchors}, rows


def write(p: Path, obj, gz: bool = False) -> None:
    tmp = p.with_name(p.name + ".part")
    with (gzip.open(tmp, "wt", encoding="utf-8") if gz else open(tmp, "w", encoding="utf-8")) as f:
        if isinstance(obj, list):
            f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in obj)
        else:
            json.dump(obj, f, ensure_ascii=False)
    tmp.replace(p)


def prepare(yt: str, rec: dict, doc: dict) -> tuple[Path, str]:
    """Writes older/handoff/<id>/ with manifest.json. -> (folder, chat note)."""
    folder = OUT / yt
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True)
    ok, why = chat_plan(rec)
    chat = rows = None
    if ok:
        got = aligned_chat(yt, rec)
        if got:
            chat, rows = got
        else:
            why = "captions or chat log not cached here: no chat"
    info, meta, transcript = video_records(yt, rec, doc, chat)
    write(folder / f"{yt}.info.json", info)
    write(folder / f"{yt}.meta.json", meta)
    if rows:
        write(folder / f"{yt}.jsonl.gz", rows, gz=True)
    emb = OLDER / "transcripts" / f"yt_{yt}.emb.npz"
    if emb.exists():
        shutil.copyfile(emb, folder / f"{yt}.emb.npz")
    write(folder / f"{yt}.json", transcript)
    files = {p.name: sha256(p) for p in sorted(folder.iterdir())}
    write(folder / "manifest.json", {"id": yt, "upload_date": info["upload_date"], "files": files,
                                     "made": dt.datetime.now().isoformat(timespec="seconds")})
    return folder, (f"chat: {len(rows)} messages, {CHAT_NOTE}" if rows else why)


# ---------------------------------------------------------------- the copy
def _run(cmd: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                          creationflags=NOWIN)


def hub_intake(yt: str) -> dict:
    cmd = rf".venv\Scripts\python.exe pipeline\older_intake.py --only={yt}"
    if HUB_HOST:
        r = _run(SSH + [f"cd /d %USERPROFILE%\\{HUB_REL.replace('/', chr(92))} && set PYTHONUTF8=1&& {cmd}"])
    else:
        r = _run([str(HUB / ".venv" / "Scripts" / "python.exe"), "pipeline/older_intake.py", f"--only={yt}"], timeout=600)
    for line in r.stdout.splitlines():
        try:
            got = json.loads(line)
        except ValueError:
            continue
        if got.get("id") == yt:
            return got
    return {"id": yt, "status": "error", "why": (r.stderr or r.stdout).strip()[-300:] or f"exit {r.returncode}"}


def copy_folder(folder: Path) -> bool:
    """Into the hub's data/incoming/<id>/ (scp -r of the folder; intake checks the hashes)."""
    if HUB_HOST:
        _run(SSH + [f"if not exist %USERPROFILE%\\{HUB_REL.replace('/', chr(92))}\\data\\incoming "
                    f"mkdir %USERPROFILE%\\{HUB_REL.replace('/', chr(92))}\\data\\incoming"], timeout=120)
        return _run(["scp", "-q", "-r", "-o", "BatchMode=yes", str(folder), f"{HUB_HOST}:{HUB_REL}/data/incoming/"],
                    timeout=3600).returncode == 0
    dest = HUB / "data" / "incoming" / folder.name
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(folder, dest, dirs_exist_ok=True)
    return True


def send(yt: str, recs: dict | None = None, state: dict | None = None, dry_run: bool = False) -> str:
    """One finished transcript -> the hub. Returns its status; never raises for an ordinary failure."""
    own_state = state is None
    state = load_json(STATE, {}) if own_state else state
    recs = recs or sync_records()
    src = OLDER / "transcripts" / f"yt_{yt}.json"
    rec = recs.get(yt)
    if rec is None or not src.exists():
        return "not ready"
    doc = json.loads(src.read_text(encoding="utf-8"))
    why = skip_reason(rec, doc)
    if why:
        status = "skipped"
    else:
        folder, why = prepare(yt, rec, doc)
        if dry_run:
            return f"ready ({why})"
        if not copy_folder(folder):
            log(f"{yt}: copy to the hub failed; will retry")
            return "copy failed"
        got = hub_intake(yt)
        status = got["status"]
        why = got.get("why") or why
        if status in ("bad_copy", "error", "incomplete"):
            log(f"{yt}: hub intake {status}: {why}; will retry")
            return status
        shutil.rmtree(folder, ignore_errors=True)
    if dry_run:
        return f"{status} ({why})"
    state[yt] = {"status": status, "why": why, "date": rec["date"], "at": dt.datetime.now().isoformat(timespec="seconds")}
    if own_state:
        save_json(STATE, state)
    log(f"{yt} {rec['date']}: {status} ({why})")
    return status


class Busy(Exception):
    pass


class lock:
    """One handoff at a time on this PC (the runner's catch-up and a run by hand would otherwise share folders)."""
    def __enter__(self):
        OLDER.mkdir(parents=True, exist_ok=True)
        self.f = open(OLDER / "handoff.lock", "a")
        try:
            if os.name == "nt":
                import msvcrt
                self.f.seek(0)
                msvcrt.locking(self.f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.f.close()
            raise Busy("another older handoff is running")
        return self

    def __exit__(self, *exc):
        self.f.close()          # closing the file releases the lock
        return False


def finished() -> list[str]:
    return sorted((p.name[3:-5] for p in (OLDER / "transcripts").glob("yt_*.json")), reverse=False)


def run_all(only: str | None = None, dry_run: bool = False, stop=None) -> dict:
    try:
        with lock():
            return _run_all(only, dry_run, stop)
    except Busy as e:
        return {"busy": str(e)}


def _run_all(only: str | None, dry_run: bool, stop) -> dict:
    state = load_json(STATE, {})
    recs = sync_records()
    todo = [y for y in finished() if (not only or y == only) and (y not in state or only)]
    todo.sort(key=lambda y: (recs.get(y) or {}).get("date", ""), reverse=True)     # newest stream first
    counts: dict[str, int] = {}
    for y in todo:
        if stop is not None and stop.is_set():
            break
        try:
            st = send(y, recs, state, dry_run)
        except Exception as e:  # noqa: BLE001
            st = "error"
            log(f"{y}: {e!r}")
        if not dry_run:
            save_json(STATE, state)
        counts[st.split(" ")[0]] = counts.get(st.split(" ")[0], 0) + 1
        if st in ("copy failed", "error"):
            break                       # the hub is unreachable or broken: try again next time
    return counts


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["run", "status"])
    ap.add_argument("--only")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if a.cmd == "status":
        state = load_json(STATE, {})
        c: dict[str, int] = {}
        for v in state.values():
            c[v["status"]] = c.get(v["status"], 0) + 1
        waiting = [y for y in finished() if y not in state]
        print(json.dumps({"sent_or_skipped": c, "waiting": len(waiting)}))
        return 0
    print(json.dumps(run_all(a.only, a.dry_run)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
