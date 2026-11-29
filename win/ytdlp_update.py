"""Weekly safe update of yt-dlp, with a rollback if the new version fails a smoke test (2026-11-28).

YouTube and Twitch change their sites every few weeks and an old yt-dlp then stops downloading. Nothing else in the
venvs is upgraded automatically: only yt-dlp (and yt-dlp-ejs, YouTube's JavaScript solver, at the exact version the
new yt-dlp asks for, if it is installed), with --no-deps.

  python win/ytdlp_update.py [--venv DIR] [--url URL ...] [--every-days 7] [--force]

1. Not due (updated less than --every-days ago): nothing happens.
2. The current versions are noted, then `pip install -U --no-deps yt-dlp`.
3. If the version changed, the smoke test runs with the new version, for each --url:
   a channel or playlist URL is listed (--flat-playlist, first entry); a video URL is read (-J --skip-download).
   YouTube's "confirm you're not a bot" counts as inconclusive, not as a failure (the version is not to blame).
4. If the test fails, the old versions are installed again (pinned) and the test is repeated with them.
The result goes to <status dir>/ytdlp-update.json (one entry per venv), which the watchdog shows in NOW.md and turns
into a warning when an update was rolled back. Exit code 0 unless pip itself is broken.

Where it runs: on the server, `win/hub.py run` calls it before the hourly downloads when it is due (so it never
replaces yt-dlp while a download is running); on the GPU PC, the "VOD yt-dlp update" task (daily 18:30, only when
transcription is not running, so in effect weekly).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import runlog  # noqa: E402

BOT = re.compile(r"confirm you.?re not a bot|sign in to confirm|HTTP Error 429", re.I)


def state_path() -> Path:
    return Path(runlog.status_dir()) / "ytdlp-update.json"


def load() -> dict:
    try:
        return json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save(venv: Path, rec: dict) -> None:
    d = load()
    d[str(venv)] = rec
    p = state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def due(venv: Path, every_days: float = 7, now: float | None = None) -> bool:
    rec = load().get(str(venv)) or {}
    try:
        last = dt.datetime.fromisoformat(rec.get("tried", "")).timestamp()
    except ValueError:
        last = 0
    return (now or time.time()) - last >= every_days * 86400 * 0.95


def py(venv: Path) -> str:
    return str(venv / ("Scripts" if os.name == "nt" else "bin") / ("python.exe" if os.name == "nt" else "python"))


def exe(venv: Path) -> str:
    return str(venv / ("Scripts" if os.name == "nt" else "bin") / ("yt-dlp.exe" if os.name == "nt" else "yt-dlp"))


def versions(venv: Path, run=subprocess.run) -> dict:
    code = ("import importlib.metadata as m, json\nout = {}\nfor p in ('yt-dlp', 'yt-dlp-ejs'):\n    try:\n"
            "        out[p] = m.version(p)\n    except Exception:\n        pass\n"
            "req = [r for r in (m.requires('yt-dlp') or []) if r.startswith('yt-dlp-ejs==') and \"'default'\" in r]\n"
            "out['ejs_wanted'] = req[0].split(';')[0].split('==')[1].strip() if req else None\nprint(json.dumps(out))")
    r = run([py(venv), "-c", code], capture_output=True, text=True, timeout=120)
    return json.loads(r.stdout.strip().splitlines()[-1]) if r.returncode == 0 and r.stdout.strip() else {}


def pip(venv: Path, *args, run=subprocess.run) -> subprocess.CompletedProcess:
    return run([py(venv), "-m", "pip", "install", "--disable-pip-version-check", "--no-input", "-q", "--no-deps",
                *args], capture_output=True, text=True, timeout=600)


def smoke(venv: Path, urls: list[str], run=subprocess.run) -> tuple[bool, str]:
    """(passed, what happened). Passes when every URL works or is only blocked by a bot check."""
    r = run([exe(venv), "--version"], capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        return False, f"yt-dlp --version failed: {(r.stderr or r.stdout).strip()[-200:]}"
    notes = [f"version {r.stdout.strip()}"]
    todo = list(urls)
    while todo:
        url = todo.pop(0)
        video = re.search(r"watch\?v=|youtu\.be/|/videos/\d+", url)
        args = ["-J", "--skip-download", "--no-playlist", url] if video else \
               ["--flat-playlist", "--dump-json", "-I", "1:1", url]
        r = run([exe(venv), "--no-warnings", *args], capture_output=True, text=True, timeout=300)
        ok = r.returncode == 0 and '"id"' in r.stdout
        if not ok and BOT.search(r.stderr or ""):
            notes.append(f"{url}: bot check (inconclusive)")
            continue
        if not ok:
            return False, f"{url}: {(r.stderr or r.stdout).strip()[-300:]}"
        notes.append(f"{url}: ok")
        if not video:                     # a listing: also read its newest video (where site changes break things)
            try:
                first = json.loads(r.stdout.strip().splitlines()[0])
                if first.get("webpage_url") or first.get("url"):
                    todo.insert(0, first.get("webpage_url") or first["url"])
            except (ValueError, IndexError):
                pass
    return True, "; ".join(notes)


def update(venv: Path, urls: list[str], run=subprocess.run, now: float | None = None) -> dict:
    t = runlog.iso(now)
    old = versions(venv, run)
    if not old.get("yt-dlp"):
        rec = {"tried": t, "t": t, "version": None, "result": "not installed", "detail": f"no yt-dlp in {venv}"}
        save(venv, rec)
        return rec
    r = pip(venv, "-U", "yt-dlp", run=run)
    if r.returncode != 0:
        rec = {"tried": t, "t": t, "version": old["yt-dlp"], "result": "pip failed",
               "detail": (r.stderr or r.stdout).strip()[-300:]}
        save(venv, rec)
        return rec
    new = versions(venv, run)
    if old.get("yt-dlp-ejs") and new.get("ejs_wanted") and new["ejs_wanted"] != old.get("yt-dlp-ejs"):
        pip(venv, f"yt-dlp-ejs=={new['ejs_wanted']}", run=run)
        new = versions(venv, run)
    if new.get("yt-dlp") == old["yt-dlp"]:
        rec = {"tried": t, "t": t, "version": old["yt-dlp"], "result": "up to date", "detail": ""}
        save(venv, rec)
        return rec
    passed, detail = smoke(venv, urls, run)
    if passed:
        rec = {"tried": t, "t": t, "version": new["yt-dlp"], "previous": old["yt-dlp"], "result": "updated",
               "detail": detail}
        save(venv, rec)
        return rec
    pins = [f"yt-dlp=={old['yt-dlp']}"] + ([f"yt-dlp-ejs=={old['yt-dlp-ejs']}"] if old.get("yt-dlp-ejs") else [])
    pip(venv, *pins, run=run)
    back = versions(venv, run)
    ok_old, detail_old = smoke(venv, urls, run)
    rec = {"tried": t, "t": t, "version": back.get("yt-dlp"), "rejected": new.get("yt-dlp"), "result": "rolled back",
           "detail": f"{new.get('yt-dlp')} failed the test ({detail}); back on {back.get('yt-dlp')}, which "
                     f"{'passes' if ok_old else 'fails too (so the site, not the version, is the problem)'}"}
    save(venv, rec)
    return rec


def transcription_running(venv: Path) -> bool:
    """The PC's runner holds logs/runner.lock while it works (same check as win/hub.py)."""
    lockf = venv.parent / "logs" / "runner.lock"
    if not lockf.exists() or os.name != "nt":
        return False
    import msvcrt
    with open(lockf, "a") as f:
        f.seek(0)
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return True
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    return False


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--venv", default=str(HERE.parent / ".venv"))
    ap.add_argument("--url", action="append", default=[], help="smoke-test URL (repeatable)")
    ap.add_argument("--every-days", type=float, default=7)
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    venv = Path(a.venv)
    if not a.force and not due(venv, a.every_days):
        print(f"yt-dlp update: not due ({venv})")
        return 0
    if transcription_running(venv):
        print("yt-dlp update: transcription is running; tried again at the next run")
        return 0
    rec = update(venv, a.url)
    print(f"yt-dlp update ({venv}): {rec['result']}: {rec.get('version')} {rec.get('detail', '')}".strip())
    return 1 if rec["result"] == "pip failed" else 0


if __name__ == "__main__":
    sys.exit(main())
