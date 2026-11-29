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
synced "no_captions" (the whole approved queue so far) or "weak" get no chat in this first bundle.

Chat later (owner OK 2026-11-29): older_chat.py lines the no-caption videos up with their Whisper words
(older/sync_whisper.jsonl) and then calls run_chat_all(): a stream already in the hub whose Whisper fit is "ok", with no
trim_suspect_hours and its day logs here, gets a chat bundle in older/handoff/<id>/ (manifest "kind": "chat"):
  <id>.sync.json    stream_start_unix, stream_start_source "whisper_sync", chat_anchors, the note and the fit
  <id>.jsonl.gz     the chat on the video's clock, as above
The hub puts both in data/chat/ (never replacing a file); align_chat.py reads the start and anchors from the .sync.json
because the stream's meta.json is not changed. The outcome is kept in handoff.json under the video's "chat" key.

Trimmed uploads (owner OK 2026-11-29): a Whisper fit that is "ok" but has trim_suspect_hours is lined up piecewise
(older_export.piecewise: one offset per stretch between cuts, each stretch's own fit at least as strong as a whole
video's must be, chat only where an offset is supported; validated in deploy/pc/sync_validate_piecewise.py). Its
.sync.json also carries chat_mode "piecewise", chat_coverage (video seconds with chat), chat_hours and the stretches
and cuts found; the rows are only those that land in a covered stretch through the anchors, as the hub maps them.
Streams rejected as trimmed before this existed are tried once more (handoff.json chat "mode" says it was).

  python older_handoff.py run [--only YTID] [--dry-run]     everything finished and not sent yet
  python older_handoff.py chat [--only YTID] [--dry-run]    chat bundles for streams already in the hub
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
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4",
       HUB_HOST]
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)

SOURCE_LABEL = "YouTube re-upload"
CHAT_NOTE = "aligned from public logs (approximate)"
WHISPER_SOURCE = "whisper_sync"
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


def _older_modules():
    for d in (Path(__file__).resolve().parents[1], OLDER):       # deploy/pc/ in the repo, older/ on the PC
        if (d / "older_export.py").exists() and str(d) not in sys.path:
            sys.path.insert(0, str(d))
    import older_export as ox
    import older_sync as osy
    return ox, osy


def piecewise_chat(yt: str, rec: dict, words, chat, index) -> tuple[dict, list[dict]] | str:
    """A trimmed upload's anchors and rows (older_export.piecewise) -> (chat info, rows) or why it gets no chat."""
    ox, osy = _older_modules()
    day = dt.date.fromisoformat(rec["date"])
    dur = float(rec["duration"])
    pw = ox.piecewise(words, chat, rec["offset_raw"], dur, index)
    if pw["problem"]:
        return f"piecewise: {pw['problem']}"
    got = ox.piece_anchors(pw, ox.PIECE_LAG)
    if not got:
        return "piecewise: no stretch has an offset its own fit supports"
    start, anchors, cov = got
    covered = sum(b - a for a, b in cov)
    if covered < ox.MIN_COVER:
        return f"piecewise: only {covered / 60:.0f} min of the video could be lined up"
    lo = start + min(a + o for (a, _), (_, o, _) in zip(cov, anchors)) - 60
    hi = start + max(b + o for (_, b), (_, o, _) in zip(cov, anchors)) + 60
    rows = [r for r in ox.chat_rows(day, lo, hi, start) if ox.covered(ox.to_transcript(anchors, r["t"]), cov)]
    segs = [{"lo": s["lo"], "hi": s["hi"], "offset_raw": s["offset_raw"], "strength": s["strength"], "ok": s["ok"]}
            for s in pw["segments"]]
    return {"stream_start_unix": start, "chat_anchors": anchors, "windows": len(pw["windows"]), "mode": "piecewise",
            "coverage": cov, "hours": ox.coverage_hours(cov), "covered_seconds": round(covered),
            "segments": segs, "cuts": pw["cuts"], "lag_assumed": ox.PIECE_LAG}, rows


def aligned_chat(yt: str, rec: dict) -> tuple[dict, list[dict]] | str | None:
    """Anchors and stream-clock chat rows from the cached captions (or, for a Whisper-mode record, the Whisper
    transcript) and day logs (never downloads anything). None when an input is not here or no 10-minute windows
    agree on an offset (a Whisper record then gets no chat; a caption record keeps the old single low-confidence
    anchor). A Whisper record with trim_suspect_hours goes piecewise (piecewise_chat): a str is why it gets none."""
    day = dt.date.fromisoformat(rec["date"])
    whisper = rec.get("source") == "whisper"
    words_file = OLDER / "transcripts" / f"yt_{yt}.json" if whisper else OLDER / "captions" / f"{yt}.json3.gz"
    need = [words_file] + [OLDER / "chat" / f"{d}.txt.gz" for d in (day, day + dt.timedelta(days=1))]
    if not need[0].exists() or not need[1].exists():
        return None
    ox, osy = _older_modules()
    import math
    words = osy.whisper_words(yt) if whisper else osy.captions(yt)
    d0, d1 = osy.chat_day(day, fetch=False), osy.chat_day(day + dt.timedelta(days=1), fetch=False)
    chat = [(t, w) for t, txt in (d0 or []) + (d1 or []) for w in set(osy.tok(txt))]
    dur = float(rec["duration"])
    index = osy.chat_index(chat)
    if whisper and rec.get("trim_suspect_hours"):
        return piecewise_chat(yt, rec, words, chat, index)
    anchors, nwin = ox.anchors_for(words, chat, rec["offset_raw"], dur, index)
    if whisper and anchors == [(0.0, 0.0, 0.3)]:
        return None
    start = rec["start_unix"]
    s_int = math.floor(start)
    anchors = [[t, round(o + start - s_int, 2), c] for t, o, c in anchors]
    offs = [o for _, o, _ in anchors]
    rows = ox.chat_rows(day, s_int + min(offs) - 60, s_int + max(offs) + dur + 60, s_int)
    return {"stream_start_unix": s_int, "chat_anchors": anchors, "windows": nwin}, rows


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
        if got and not isinstance(got, str):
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


def whisper_chat_plan(wrec: dict | None) -> tuple[bool, str]:
    """(send chat?, why) for a Whisper-mode sync record: status ok (a trimmed upload is lined up piecewise), and every
    UTC day the video spans must have its log here."""
    if not wrec:
        return False, "no Whisper sync yet"
    status = wrec.get("status")
    if status != "ok":
        why = {"weak": f"weak fit (strength {wrec.get('strength')}, needs 20)", "no_fit": "no fit",
               "no_chat_log": "no public chat log for the day", "no_transcript": "no transcript"}.get(status, status)
        return False, f"Whisper sync: {why}: no chat"
    missing = set(wrec.get("chat_days_missing") or [])
    if missing:
        a = float(wrec["start_unix"])
        spans = {str(dt.datetime.fromtimestamp(t, dt.timezone.utc).date())
                 for t in (a, a + float(wrec.get("duration") or 0))}
        if spans & missing:
            return False, f"public chat log missing for {', '.join(sorted(spans & missing))}: no chat"
    if wrec.get("trim_suspect_hours"):
        return True, f"upload looks trimmed (hours {wrec['trim_suspect_hours']}): lined up piecewise"
    return True, CHAT_NOTE


def sync_sidecar(wrec: dict, chat: dict) -> dict:
    """data/chat/<id>.sync.json on the hub: what align_chat.py would otherwise read from the meta.json. A piecewise
    one also says which stretches of the video have chat (chat_coverage, in video seconds; chat_hours)."""
    side = {"stream_start_unix": int(chat["stream_start_unix"]), "stream_start_source": WHISPER_SOURCE,
            "chat_anchors": chat["chat_anchors"], "chat_source_note": CHAT_NOTE,
            "sync": {"source": "whisper", **{k: wrec.get(k) for k in ("status", "strength", "start_utc", "offset_raw",
                                                                     "trim_suspect_hours", "lag_assumed")},
                     "windows": chat.get("windows")}}
    if chat.get("mode") == "piecewise":
        side.update(chat_mode="piecewise", chat_coverage=chat["coverage"], chat_hours=chat["hours"])
        side["sync"].update(lag_assumed=chat["lag_assumed"], segments=chat["segments"], cuts=chat["cuts"])
    return side


def prepare_chat(yt: str, wrec: dict) -> tuple[Path | None, str, int]:
    """older/handoff/<id>/ with the chat bundle. -> (folder or None, why, messages)."""
    ok, why = whisper_chat_plan(wrec)
    if not ok:
        return None, why, 0
    got = aligned_chat(yt, wrec)
    if isinstance(got, str):
        return None, got + ": no chat", 0
    if not got:
        return None, "no 10-minute windows agree on an offset, or an input is missing here: no chat", 0
    chat, rows = got
    if not rows:
        return None, "no chat messages in the video's time span: no chat", 0
    folder = OUT / yt
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True)
    write(folder / f"{yt}.sync.json", sync_sidecar(wrec, chat))
    write(folder / f"{yt}.jsonl.gz", rows, gz=True)
    files = {p.name: sha256(p) for p in sorted(folder.iterdir())}
    write(folder / "manifest.json", {"id": yt, "kind": "chat", "upload_date": dt.date.fromisoformat(wrec["date"]).strftime("%Y%m%d"),
                                     "files": files, "made": dt.datetime.now().isoformat(timespec="seconds")})
    why = f"{len(rows)} messages, {len(chat['chat_anchors'])} anchor(s)"
    if chat.get("mode") == "piecewise":
        why += f", piecewise: chat for {fmt_spans(chat['coverage'])}"
    return folder, why, len(rows)


def fmt_spans(cov) -> str:
    """[[lo, hi], ...] video seconds -> '0:00-4:20, 4:31-8:09'."""
    hm = lambda t: f"{int(t // 3600)}:{int(t % 3600 // 60):02d}"  # noqa: E731
    return ", ".join(f"{hm(a)}-{hm(b)}" for a, b in cov)


def send_chat(yt: str, wrec: dict | None, state: dict, dry_run: bool = False) -> str:
    """Chat for a stream the hub already has. Records the outcome in state[yt]["chat"]; never raises for an
    ordinary failure. -> "in_hub", "rejected", "not in hub", or a retry status ("copy failed", "bad_copy", ...)."""
    ent = state.get(yt) or {}
    if ent.get("status") != "in_hub":
        return "not in hub"
    t0 = dt.datetime.now()
    folder, why, n = prepare_chat(yt, wrec)
    mode = {"mode": "piecewise"} if (wrec or {}).get("trim_suspect_hours") else {}
    if dry_run:
        if folder:
            shutil.rmtree(folder, ignore_errors=True)
        return f"{'ready' if folder else 'rejected'} ({why})"
    if folder is None:
        ent["chat"] = {"status": "rejected", "why": why, "at": t0.isoformat(timespec="seconds"), **mode}
        log(f"{yt} {ent.get('date')}: chat rejected ({why})")
        return "rejected"
    size = sum(p.stat().st_size for p in folder.iterdir() if p.name != "manifest.json")
    if not copy_folder(folder):
        log(f"{yt}: chat copy to the hub failed; will retry")
        return "copy failed"
    got = hub_intake(yt)
    status = got["status"]
    if status in ("bad_copy", "error", "incomplete", "not_loaded"):
        log(f"{yt}: hub chat intake {status}: {got.get('why')}; will retry")
        return status
    side = json.loads((folder / f"{yt}.sync.json").read_text(encoding="utf-8"))
    shutil.rmtree(folder, ignore_errors=True)
    ent["chat"] = {"status": status, "why": got.get("why") or why, "messages": n, "bytes": size,
                   "strength": wrec.get("strength"), "seconds": round((dt.datetime.now() - t0).total_seconds(), 1),
                   "at": t0.isoformat(timespec="seconds"), **mode}
    if side.get("chat_coverage"):
        ent["chat"].update(coverage=side["chat_coverage"], hours=side["chat_hours"])
    log(f"{yt} {ent.get('date')}: chat {status} ({ent['chat']['why']})")
    return status


def retry_piecewise(ent: dict) -> bool:
    """Rejected as trimmed before piecewise alignment existed (2026-11-29): worth one more try."""
    c = ent.get("chat") or {}
    return c.get("status") == "rejected" and "trimmed" in (c.get("why") or "") and c.get("mode") != "piecewise"


def run_chat_all(only: str | None = None, dry_run: bool = False, stop=None) -> dict:
    """Chat bundles for every stream in the hub that has a Whisper sync record and no chat outcome yet (or was
    rejected as trimmed before the piecewise mode: retry_piecewise)."""
    try:
        with lock():
            _, osy = _older_modules()
            wrecs = osy.whisper_records(str(OLDER / "sync_whisper.jsonl"))
            state = load_json(STATE, {})
            todo = [y for y, e in state.items() if e.get("status") == "in_hub" and y in wrecs
                    and (not only or y == only) and (only or not e.get("chat") or retry_piecewise(e))]
            todo.sort(key=lambda y: state[y].get("date", ""), reverse=True)
            counts: dict[str, int] = {}
            for y in todo:
                if stop is not None and (stop() if callable(stop) else stop.is_set()):
                    break
                try:
                    st = send_chat(y, wrecs[y], state, dry_run)
                except Exception as e:  # noqa: BLE001
                    st = "error"
                    log(f"{y}: chat {e!r}")
                if not dry_run:
                    save_json(STATE, state)
                counts[st.split(" ")[0]] = counts.get(st.split(" ")[0], 0) + 1
                if st in ("copy failed", "error"):
                    break                   # the hub is unreachable or broken: try again next time
            return counts
    except Busy as e:
        return {"busy": str(e)}


# ---------------------------------------------------------------- the copy
def _run(cmd: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
    # stdin closed: under Task Scheduler (conhost --headless) ssh could otherwise sit waiting on it (Nov 29 2026)
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                          creationflags=NOWIN, stdin=subprocess.DEVNULL)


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
        return _run(["scp", "-q", "-r", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=15", str(folder), f"{HUB_HOST}:{HUB_REL}/data/incoming/"],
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
    ap.add_argument("cmd", choices=["run", "chat", "status"])
    ap.add_argument("--only")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if a.cmd == "status":
        state = load_json(STATE, {})
        c: dict[str, int] = {}
        for v in state.values():
            c[v["status"]] = c.get(v["status"], 0) + 1
        waiting = [y for y in finished() if y not in state]
        chat: dict[str, int] = {}
        for v in state.values():
            if v.get("chat"):
                chat[v["chat"]["status"]] = chat.get(v["chat"]["status"], 0) + 1
        print(json.dumps({"sent_or_skipped": c, "waiting": len(waiting), "chat": chat}))
        return 0
    if a.cmd == "chat":
        print(json.dumps(run_chat_all(a.only, a.dry_run)))
        return 0
    print(json.dumps(run_all(a.only, a.dry_run)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
