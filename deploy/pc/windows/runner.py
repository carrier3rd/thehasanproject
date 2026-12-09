"""GPU transcription runner for Windows (replaces the WSL bash scripts, 2026-11-14).

Setup on a new Windows PC: deploy/pc/windows/setup.ps1, then copy .env (HF_TOKEN) and private/config.yaml next to
pipeline/, and run prefetch.py once. The archive itself is the hub folder (HUB below). Scheduled tasks: see README.md here.

  runner.py run [--until HH:MM]   backfill the hub's pending VODs, then the large-v3 clip check (clipcheck_pc.py),
                                  then the older YouTube queue; stop at --until
  runner.py after                 after-stream check (task "VOD after-stream", every 15 min): if the hub has a finished
                                  stream with no transcript, transcribe it now and ask the hub to publish; else exit
  runner.py status                print one status line now
  runner.py stop                  ask a running `run` to stop (it kills the current transcription and exits)

What the old scripts did, and where it is now:
  pc_backfill2.sh      -> backfill()         VODs with no transcript in the hub, newest first, results copied back
  older_transcribe.sh  -> older()            newest N no-caption YouTube uploads: audio only, transcripts stay in older/
  gpu_thermostat.sh    -> thermostat()       safety net: suspend transcription at HOT C, resume at COOL C
  live.sh              -> status_loop()      one line every ~2 min in logs/live-status.log
  night_runner/run_now -> main()             the stop time; the Windows scheduled tasks start this script
Everything is resumable: a VOD cut off part-way starts again from its beginning next run.

Priority 4 (owner, 2026-12-07, "yeah they are prio 4 also"): like the live draft, these runs yield to a heavy job
(a live marker in the heavy_jobs folder in the user's home, see heavy_job()). The job in progress is never cut off;
the check comes before each VOD, the clip check and each older video. `after`: it exits and the next 15-min check
catches up. `run` (night / run now): it waits, checking every minute, until the heavy job ends or the stop time.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import msvcrt
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil

# the project folder: the nearest parent holding pipeline/process.py (deploy/pc/windows/ in the repo, win/ in the old copy)
ROOT = next(p for p in Path(__file__).resolve().parents if (p / "pipeline" / "process.py").exists())
LOGS = ROOT / "logs"
DATA = ROOT / "data"
OLDER = ROOT / "older"
PY = ROOT / ".venv" / "Scripts" / "python.exe"
YTDLP = ROOT / ".venv" / "Scripts" / "yt-dlp.exe"
STOP_FILE = LOGS / "STOP"
# Where the archive's main copy lives (the hub: win/hub.py there). Since Nov 27 2026 that is the server laptop, reached
# over ssh (alias "server" in ~/.ssh/config, Tailscale). VOD_HUB_HOST="" means the hub folder is on this machine.
HUB_HOST = os.environ.get("VOD_HUB_HOST", "server")
HUB_REL = os.environ.get("VOD_HUB_REL", "projects/hasan-hub")   # the hub folder, relative to the hub user's home
HUB = Path.home() / HUB_REL                                     # local mode only
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4", HUB_HOST]
OLDER_N = 181  # owner approved the newest 181 no-caption videos (2026-11-12); more need a new OK
AHEAD = 30  # the downloader keeps at most this many audio files waiting
HOT = int(os.environ.get("HOT", 85))
COOL = int(os.environ.get("COOL", 78))
NOWIN = subprocess.CREATE_NO_WINDOW

# ffmpeg/ffprobe and deno (yt-dlp's JavaScript runtime) were installed per-user by winget; a process started before
# that install, or by a scheduled task, may not have them on PATH, so add their folders ourselves.
_pkgs = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
_extra = [str(p.parent) for pat in ("Gyan.FFmpeg*/*/bin/ffmpeg.exe", "DenoLand.Deno*/deno.exe") for p in _pkgs.glob(pat)]
os.environ["PATH"] = os.pathsep.join(_extra + [os.environ.get("PATH", "")])

stop = threading.Event()
state = {"job": "idle", "vod": "", "started": 0.0, "est_min": 0, "paused": False, "proc": None}


# ---------------------------------------------------------------- priority 4: yield to heavy jobs (owner 2026-12-07)
HEAVY_JOBS = Path.home() / "heavy_jobs"   # markers {"pid", "job", "started", "project"}; README.md in that folder


MY_PRIORITY = 4   # all vod-archive transcription (live draft, after-stream, night): "always yields"


def heavy_job(folder: Path | None = None) -> str | None:
    """The name of a heavy job that is running now, from the *.json markers in `folder` (default HEAVY_JOBS), or None.

    Priority field (agreed with socialscope 2026-12-07, heavy_jobs/README.md): 1 scoring, 2 development, 3 extras,
    4 always yields. We wait only for markers of a strictly higher priority (smaller number) than MY_PRIORITY; a
    marker without "priority" counts as 2. So our own priority-4 markers never block each other.

    Owner, 2026-12-07: the live draft is "a priority 4 task" ("turn it off when other things are running"), and the
    after-stream and night runs too ("yeah they are prio 4 also"). A marker whose pid is dead, or whose pid now
    belongs to a process started more than 2 min after the marker (pid reuse), is stale and ignored. Unreadable
    markers are ignored too: a broken marker must not stop transcription for good."""
    folder = HEAVY_JOBS if folder is None else folder
    for m in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        try:
            j = json.loads(m.read_text(encoding="utf-8-sig"))   # utf-8-sig: PowerShell 5 writes a BOM (2026-12-08 miss)
            if float(j.get("priority", 2)) >= MY_PRIORITY:
                continue
            proc = psutil.Process(int(j["pid"]))
            started = dt.datetime.fromisoformat(j["started"]).timestamp() if j.get("started") else None
            if started is not None and proc.create_time() > started + 120:
                continue
            return str(j.get("job") or m.stem)
        except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError, KeyError, TypeError, OSError):
            continue
    return None


def write_marker(name: str, job: str, peak_gb: float, expected_end: str, note: str | None = None) -> Path | None:
    """Our own priority-4 marker in HEAVY_JOBS (README there), so other sessions see our load. Remove with
    drop_marker(). Never fails the job: a marker that can't be written is only skipped."""
    m = HEAVY_JOBS / f"{name}.json"
    rec = {"pid": os.getpid(), "job": job, "project": "vod-archive", "session": "vod-archive",
           "started": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
           "expected_peak_gb": peak_gb, "expected_end": expected_end, "priority": MY_PRIORITY}
    if note:
        rec["note"] = note
    try:
        HEAVY_JOBS.mkdir(exist_ok=True)
        tmp = m.with_suffix(".tmp")
        tmp.write_text(json.dumps(rec), encoding="utf-8")
        tmp.replace(m)
        return m
    except OSError:
        return None


def drop_marker(m: Path | None) -> None:
    """Delete our marker, only if it is still ours (same pid)."""
    try:
        if m and m.exists() and json.loads(m.read_text(encoding="utf-8-sig")).get("pid") == os.getpid():
            m.unlink()
    except (OSError, ValueError):
        pass


YIELD_POLL = 60   # seconds between checks while a night/run-now runner waits for a heavy job
mode = {"after": False}   # set by main(): the after-stream check exits instead of waiting


def clear_to_go(logname: str, status: str | None = None) -> bool:
    """Before each unit of GPU work: True to go on. While a heavy job runs, the after-stream check returns False (it
    exits; the next 15-min check catches up) and the night/run-now runner waits until the job ends (True) or the
    stop time / a stop request comes first (False)."""
    job = heavy_job()
    if not job:
        return not stop.is_set()
    if mode["after"]:
        log(logname, f"yielding to {job} (heavy job running; transcription is priority 4); the next check catches up", status)
        return False
    log(logname, f"waiting for {job} to finish (heavy job running; transcription is priority 4)", status)
    state.update(job=f"waiting for {job}", vod="", proc=None)
    waited = time.time()
    while job:
        if stop.wait(YIELD_POLL):
            return False
        job = heavy_job()
    log(logname, f"heavy job done after {int((time.time() - waited) / 60)} min wait; going on", status)
    return not stop.is_set()


def now() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(name: str, msg: str, status: str | None = None) -> None:
    with open(LOGS / name, "a", encoding="utf-8") as f:
        f.write(f"{now()} {msg}\n")
    if status:
        (LOGS / status).write_text(msg + "\n", encoding="utf-8")


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    # stdin closed unless input is given: under Task Scheduler (conhost --headless) an ssh with an open stdin can
    # finish its command and then never exit (Nov 30 2026: a 300 s hang that crashed the run at 04:29)
    if kw.get("input") is None:
        kw.pop("input", None)
        kw.setdefault("stdin", subprocess.DEVNULL)
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=NOWIN, **kw)


def env() -> dict:
    e = dict(os.environ)
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        line = re.sub(r"^export\s+", "", line.strip())
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            e[k.strip()] = v.strip().strip("'\"")
    e["VOD_ARCHIVE_PRIVATE_DIR"] = "private"
    e["PYTHONUTF8"] = "1"
    return e


def duration_min(path: Path) -> int:
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)]).stdout.strip()
    try:
        return int(float(out)) // 60
    except ValueError:
        return 0


def kill_tree(proc: subprocess.Popen) -> None:
    try:
        parent = psutil.Process(proc.pid)
        for p in parent.children(recursive=True) + [parent]:
            try:
                p.resume()
                p.kill()
            except psutil.Error:
                pass
    except psutil.Error:
        pass


def transcribe(vid: str, logname: str) -> bool:
    """Run process.py on one VOD. False if it failed or we were told to stop."""
    with open(LOGS / logname, "a", encoding="utf-8") as out:
        proc = subprocess.Popen([str(PY), "pipeline/process.py", "--only", vid], cwd=ROOT, env=env(),
                                stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=NOWIN)
        state["proc"] = proc
        try:
            while proc.poll() is None:
                if stop.wait(2):
                    kill_tree(proc)
                    proc.wait()
                    return False
        finally:
            state["proc"] = None
            state["paused"] = False
    return proc.returncode == 0 and (DATA / "transcripts" / f"{vid}.json").exists()


# ---------------------------------------------------------------- backfill (the hub's pending VODs)
# History: until Nov 26 2026 the hub was the old Ubuntu laptop (ssh); Nov 26-27 it was a folder on this PC; since
# Nov 27 it is the Windows server laptop, again over ssh (HUB_HOST). All paths below are relative to the hub folder,
# with forward slashes. With VOD_HUB_HOST="" the same steps work on a local hub folder (HUB).
def _win(rel: str) -> str:
    return rel.replace("/", "\\")


def hub_cmd(cmd: str, stdin: str | None = None, timeout: int = 300) -> subprocess.CompletedProcess:
    """Run a cmd.exe command inside the hub folder on the hub machine. A hang returns rc 124 (callers re-check)."""
    full = SSH + [f"cd /d %USERPROFILE%\\{_win(HUB_REL)} && {cmd}"]
    try:
        return run(full, input=stdin, timeout=timeout)
    except subprocess.TimeoutExpired:
        log("pc-backfill.log", f"hub command timed out after {timeout} s (treated as failed): {cmd[:120]}")
        return subprocess.CompletedProcess(full, 124, "", "timed out")


def hub_exists(rel: str) -> bool:
    if not HUB_HOST:
        return (HUB / rel).exists()
    return "yes" in hub_cmd(f'if exist "{_win(rel)}" (echo yes) else (echo no)').stdout


def copy_down(rel: str, local: Path) -> bool:
    """Copy a hub file here (to a .part name first)."""
    part = local.with_name(local.name + ".part")
    if HUB_HOST:
        ok = run(["scp", "-q", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=15", f"{HUB_HOST}:{HUB_REL}/{rel}", str(part)], timeout=3600).returncode == 0
    else:
        try:
            shutil.copyfile(HUB / rel, part)
            ok = True
        except OSError:
            ok = False
    if ok:
        part.replace(local)
    else:
        part.unlink(missing_ok=True)
    return ok


AUDIO_DRIVE = os.environ.get("VOD_AUDIO_DRIVE", "gdrive:audio")   # where every VOD's audio is kept (owner, 2026-12-03)


def keep_audio(audio: Path) -> bool:
    """Copy a transcribed VOD's audio to Google Drive and confirm it arrived whole (same size), so published quotes can
    be checked against the real audio later. True when it is safely there; the caller deletes the local copy only then.
    (Owner, 2026-12-03: keep every VOD's audio, on Drive.)"""
    say = lambda m: log("pc-backfill.log", m)   # 2026-12-03 fix: the first run crashed here on an undefined say()
    rclone = shutil.which("rclone")
    if not rclone or not audio.exists():
        say(f"{audio.name}: not copied to Drive ({'rclone not found' if not rclone else 'no audio file'}); kept here")
        return False
    try:
        subprocess.run([rclone, "copyto", str(audio), f"{AUDIO_DRIVE}/{audio.name}"], check=True,
                       capture_output=True, timeout=3600)
        out = subprocess.run([rclone, "lsjson", f"{AUDIO_DRIVE}/{audio.name}"], check=True, capture_output=True,
                             text=True, timeout=300).stdout
        size = (json.loads(out) or [{}])[0].get("Size")
    except (subprocess.SubprocessError, OSError, ValueError, IndexError) as e:
        say(f"{audio.name}: copy to Drive failed ({type(e).__name__}); kept here")
        return False
    if size != audio.stat().st_size:
        say(f"{audio.name}: Drive copy is {size} bytes, local is {audio.stat().st_size}; kept here")
        return False
    say(f"{audio.name}: audio kept on Drive ({size // 1_000_000} MB)")
    return True


def copy_up_new(local: Path, rel_dir: str) -> bool:
    """Copy into the hub unless a file of that name is already there (never overwrite: it may have been re-labelled)."""
    rel = f"{rel_dir}/{local.name}"
    if hub_exists(rel):
        return True
    tmp = f"{rel_dir}/.{local.name}.part"
    if HUB_HOST:
        if run(["scp", "-q", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=15", str(local), f"{HUB_HOST}:{HUB_REL}/{tmp}"], timeout=3600).returncode != 0:
            return False
        hub_cmd(f'if exist "{_win(rel)}" (del "{_win(tmp)}") else (move /Y "{_win(tmp)}" "{_win(rel)}" >nul)')
        return hub_exists(rel)
    try:
        shutil.copyfile(local, HUB / tmp)
        if (HUB / rel).exists():                # appeared meanwhile: keep that one
            (HUB / tmp).unlink()
        else:
            (HUB / tmp).replace(HUB / rel)
    except OSError:
        (HUB / tmp).unlink(missing_ok=True)
        return False
    return True


def hub_append_line(rel: str, line: str) -> None:
    """Append one line to a hub text file unless it is already there (process_times.tsv)."""
    if HUB_HOST:
        # no double quotes inside: the whole thing is one double-quoted cmd.exe argument
        ps = ("$l = [Console]::In.ReadToEnd().Trim(); $f = '" + _win(rel) + "'; "
              "if (-not ((Test-Path $f) -and (Select-String -Path $f -SimpleMatch $l -Quiet))) { Add-Content -Path $f -Value $l }")
        hub_cmd(f'powershell -NoProfile -Command "{ps}"', stdin=line)
        return
    f = HUB / rel
    have = f.read_text(encoding="utf-8").splitlines() if f.exists() else []
    if line not in have:
        with open(f, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(line + "\n")


def hub_pending() -> list[str] | None:
    """Livestream VODs in the hub with audio but no transcript yet, newest first (None if pending.py failed)."""
    if HUB_HOST:
        r = hub_cmd(r".venv\Scripts\python.exe pipeline\pending.py")
    else:
        r = run([str(HUB / ".venv" / "Scripts" / "python.exe"), "pipeline/pending.py"], cwd=HUB, timeout=300)
    if r.returncode != 0:
        return None
    return sorted({m[:-5] for m in re.findall(r"v[0-9]+\.opus", r.stdout)}, reverse=True)


def new_streams() -> list[str]:
    return hub_pending() or []


def backfill(skip: set[str] = frozenset()) -> tuple[list[str], str | None]:
    """Transcribe the hub's pending VODs. Returns (the ones done and copied into the hub, the one that failed or None).
    `skip`: ids not to try (the after-stream check skips a stream that already failed today)."""
    say = lambda m: log("pc-backfill.log", m, "pc-status.txt")
    done: list[str] = []
    for d in ("audio", "muted", "transcripts"):
        (DATA / d).mkdir(parents=True, exist_ok=True)
    ids = hub_pending()
    if ids is None:
        say(f"pending.py failed on the hub ({HUB_HOST or HUB}); skipping backfill")
        return done, None
    ids = [i for i in ids if i not in skip]
    if not ids:
        say("nothing pending")
        return done, None
    say(f"windows backfill: {len(ids)} VOD(s) pending: {' '.join(ids)}")
    for vid in ids:
        if stop.is_set() or not clear_to_go("pc-backfill.log", "pc-status.txt"):
            return done, None
        if hub_exists(f"data/transcripts/{vid}.json"):
            say(f"{vid} already in the hub, skipping")
            continue
        audio = DATA / "audio" / f"{vid}.opus"
        if not audio.exists() and not copy_down(f"data/audio/{vid}.opus", audio):
            say(f"could not copy {vid} audio")
            return done, vid
        muted = DATA / "muted" / f"{vid}.json"
        if not muted.exists() and hub_exists(f"data/muted/{vid}.json"):
            copy_down(f"data/muted/{vid}.json", muted)
        mins = duration_min(audio)
        est = mins * 10 // 125
        state.update(job="backfill", vod=vid, started=time.time(), est_min=est)
        say(f"transcribing {vid} ({mins} min audio, ~{est}m)")
        if not transcribe(vid, "pc-process.log"):
            say(f"{vid} stopped by the runner" if stop.is_set() else f"{vid} FAILED (see logs/pc-process.log); stopping")
            return done, None if stop.is_set() else vid
        emb = DATA / "transcripts" / f"{vid}.emb.npz"
        if emb.exists():
            copy_up_new(emb, "data/transcripts")
        if not copy_up_new(DATA / "transcripts" / f"{vid}.json", "data/transcripts"):
            say(f"{vid} transcribed but could not be copied into the hub; stopping")
            return done, vid
        times = LOGS / "process_times.tsv"
        if times.exists():
            lines = [l for l in times.read_text(encoding="utf-8").splitlines() if l.startswith(vid + "\t")]
            if lines:
                hub_append_line("logs/process_times.tsv", lines[-1])
        say(f"{vid} done and in the hub")
        done.append(vid)
        if keep_audio(audio):
            audio.unlink(missing_ok=True)
    say("backfill finished")
    return done, None


# ---------------------------------------------------------------- after-stream check (owner 2026-12-04)
# Before: a finished stream waited for the 00:00 night run and reached the site the next day. Now the task
# "VOD after-stream" runs `runner.py after` every 15 min: one ~2 s ssh call to the hub's pending.py; nothing pending
# = exit (only logs/after-status.txt is touched). A pending stream = transcribe it now (turbo: ~35 min for an 8 h
# stream) and start the hub's "VOD hub publish" task, so it is on the site without waiting for the hourly :45 run.
# A stream that fails here is not retried by this check the same day (it would retry every 15 min); the night run
# still tries it. If a night/run-now runner holds the lock, this exits: that runner does the backfill itself.
HUB_PUBLISH_TASK = "VOD hub publish"
AFTER_FAILED = LOGS / "after-failed.txt"


def hub_publish_now() -> None:
    say = lambda m: log("pc-backfill.log", m, "pc-status.txt")
    if not HUB_HOST:
        return
    r = hub_cmd(f'schtasks /run /tn "{HUB_PUBLISH_TASK}"', timeout=60)
    say("asked the hub to publish now" if r.returncode == 0 else
        f"could not start the hub's publish task (rc {r.returncode}: {(r.stderr or r.stdout).strip()[:200]}); "
        "the hourly :45 run will publish it")


def failed_today() -> set[str]:
    today = dt.date.today().isoformat()
    if not AFTER_FAILED.exists():
        return set()
    return {l.split()[1] for l in AFTER_FAILED.read_text(encoding="utf-8").splitlines()
            if len(l.split()) == 2 and l.split()[0] == today}


# ---------------------------------------------------------------- large-v3 check of the site's clips
CLIPCHECK_MIN = float(os.environ.get("CLIPCHECK_MINUTES", 60))


def clipcheck(until: dt.datetime | None) -> None:
    """Re-hear new site clips with large-v3 (clipcheck_pc.py; owner 2026-12-03). After the backfill, before older."""
    say = lambda m: log("pc-backfill.log", m, "pc-status.txt")
    if not clear_to_go("pc-backfill.log", "pc-status.txt"):
        return
    say(f"clip check: up to {CLIPCHECK_MIN:g} min")
    args = [str(PY), str(Path(__file__).resolve().parent / "clipcheck_pc.py"), "run", "--minutes", f"{CLIPCHECK_MIN:g}"]
    if until:
        args += ["--deadline", f"{until.timestamp():.0f}"]
    state.update(job="clipcheck", vod="", started=time.time(), est_min=int(CLIPCHECK_MIN))
    with open(LOGS / "clipcheck-process.log", "a", encoding="utf-8") as out:
        proc = subprocess.Popen(args, cwd=ROOT, env=env(), stdout=out, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, creationflags=NOWIN)
        state["proc"] = proc
        try:
            while proc.poll() is None:
                if stop.wait(2):
                    kill_tree(proc)
                    proc.wait()
                    break
        finally:
            state["proc"] = None
            state["paused"] = False
    say(f"clip check ended (exit {proc.returncode}); see logs/clipcheck.log")


# ---------------------------------------------------------------- older YouTube uploads
def older_queue() -> list[str]:
    rows = [json.loads(l) for l in (OLDER / "sync.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    nc = sorted((r for r in rows if r["status"] == "no_captions"), key=lambda r: r["date"], reverse=True)
    return [r["yt"] for r in nc[:OLDER_N]]


BLOCK_AFTER = 3  # this many failed downloads in a row means YouTube is blocking us ("confirm you're not a bot")
BACKOFF_H = 3  # then wait this long before trying again
GAP = (30, 90)  # seconds between downloads normally; (120, 300) after a block


def download_one(y: str) -> bool:
    adir = OLDER / "audio"
    with open(LOGS / "older-dl.log", "a", encoding="utf-8") as out:
        proc = subprocess.Popen(
            [str(YTDLP), "-q", "--no-warnings", "-x", "--audio-format", "opus", "--audio-quality", "64K",
             "-f", "bestaudio/best", "--no-playlist", "--concurrent-fragments", "4",
             "-o", str(adir / f"yt_{y}.part.%(ext)s"), f"https://www.youtube.com/watch?v={y}"],
            stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            creationflags=NOWIN | subprocess.BELOW_NORMAL_PRIORITY_CLASS)
        while proc.poll() is None:
            if stop.wait(2):
                kill_tree(proc)
                proc.wait()
    part = adir / f"yt_{y}.part.opus"
    ok = part.exists() and not stop.is_set()
    if ok:
        part.replace(adir / f"yt_{y}.opus")
        log("older-transcribe.log", f"downloaded {y}")
    elif not stop.is_set():
        log("older-transcribe.log", f"download FAILED {y}")
    for leftover in adir.glob(f"yt_{y}.part.*"):
        leftover.unlink(missing_ok=True)
    return ok


def downloader(ids: list[str]) -> None:
    """Two passes over the queue: everything once, then one retry of what failed. Backs off when blocked."""
    adir = OLDER / "audio"
    have = lambda y: any(p.exists() for p in (OLDER / "transcripts" / f"yt_{y}.json", adir / f"yt_{y}.opus",
                                                DATA / "audio" / f"yt_{y}.opus"))
    gap = GAP
    todo = list(ids)
    for attempt in (1, 2):
        failed, streak = [], 0
        for y in todo:
            if stop.is_set():
                return
            if have(y):
                continue
            while len(list(adir.glob("*.opus"))) >= AHEAD:
                if stop.wait(120):
                    return
            if download_one(y):
                streak = 0
            else:
                failed.append(y)
                streak += 1
                if streak >= BLOCK_AFTER and not stop.is_set():
                    log("older-transcribe.log", f"{streak} downloads failed in a row: YouTube is blocking; "
                                                f"backing off {BACKOFF_H}h (failed ones are retried later)")
                    gap, streak = (120, 300), 0
                    if stop.wait(BACKOFF_H * 3600):
                        return
            if stop.wait(random.randint(*gap)):
                return
        if not failed:
            break
        todo = failed
        if attempt == 1:
            log("older-transcribe.log", f"first pass done; retrying {len(failed)} failed download(s)")
    log("older-transcribe.log", "downloader finished" + (f"; {len(failed)} could not be downloaded" if failed else ""))


def handoff(y: str | None = None) -> None:
    """Finished older transcripts -> the hub (older_handoff.py: sha256-checked, never overwrites, skips placeholders
    and streams the hub has from Twitch). CPU and network only; a failure is logged and retried on the next call."""
    try:
        import older_handoff
        r = older_handoff.run_all(only=y, stop=stop)
        log("older-transcribe.log", f"hub handoff {y or 'catch-up'}: {r}")
    except Exception as e:  # noqa: BLE001
        log("older-transcribe.log", f"hub handoff {y or 'catch-up'} failed: {e!r}")


def older() -> None:
    say = lambda m: log("older-transcribe.log", m, "older-status.txt")
    if not (OLDER / "sync.jsonl").exists():
        say("no older/sync.jsonl here; skipping the older queue")
        return
    for d in (OLDER / "audio", OLDER / "transcripts", DATA / "audio", DATA / "transcripts"):
        d.mkdir(parents=True, exist_ok=True)
    ids = older_queue()
    n = len(ids)
    say(f"queue: {n} videos")
    handoff()                               # anything finished earlier that has not reached the hub yet
    dl = threading.Thread(target=downloader, args=(ids,), daemon=True)
    dl.start()
    done = lambda y: (OLDER / "transcripts" / f"yt_{y}.json").exists()
    ready = lambda y: (OLDER / "audio" / f"yt_{y}.opus").exists() or (DATA / "audio" / f"yt_{y}.opus").exists()
    tried: set[str] = set()
    while not stop.is_set():
        if not clear_to_go("older-transcribe.log", "older-status.txt"):   # priority 4: the downloads go on meanwhile
            return
        # new livestreams always come first (owner, 2026-11-20): before every older video, ask the hub whether a
        # new stream is waiting and transcribe it first. A stream that backfill could not finish is not retried in
        # this run, so a broken copy can't stall the older queue.
        fresh = [v for v in new_streams() if v not in tried]
        if fresh:
            say(f"new livestream(s) waiting in the hub: {' '.join(fresh)}; doing them first")
            tried.update(fresh)
            backfill()
            if stop.is_set():
                return
            continue
        # the next video, in queue order, that has audio; a failed download no longer holds up the ones after it
        y = next((y for y in ids if not done(y) and ready(y)), None)
        if y is None:
            if not dl.is_alive():
                break
            state.update(job="older: waiting for downloads", proc=None)
            if stop.wait(60):
                return
            continue
        k = sum(map(done, ids)) + 1
        vid = f"yt_{y}"
        waiting = OLDER / "audio" / f"{vid}.opus"
        audio = DATA / "audio" / f"{vid}.opus"
        if waiting.exists():
            shutil.move(waiting, audio)
        mins = duration_min(audio)
        state.update(job=f"older {k}/{n}", vod=vid, started=time.time(), est_min=mins * 10 // 125)
        say(f"[{k}/{n}] transcribing {vid} ({mins} min audio)")
        if transcribe(vid, "older-process.log"):
            for suffix in (".json", ".emb.npz"):
                src = DATA / "transcripts" / f"{vid}{suffix}"
                if src.exists():
                    shutil.move(src, OLDER / "transcripts" / src.name)
            if keep_audio(audio):
                audio.unlink(missing_ok=True)
            say(f"[{k}/{n}] {vid} done")
            handoff(y)
        else:
            shutil.move(audio, waiting)
            if not stop.is_set():
                say(f"[{k}/{n}] {vid} FAILED (see logs/older-process.log); stopping")
                stop.set()
            return
    left = [y for y in ids if not done(y)]
    say(f"older queue finished: {n - len(left)} of {n} transcribed" + (f"; {len(left)} had no audio" if left else ""))


# ---------------------------------------------------------------- thermostat and status
def gpu() -> dict | None:
    r = run(["nvidia-smi", "--query-gpu=utilization.gpu,temperature.gpu,memory.used,power.draw", "--format=csv,noheader,nounits"])
    try:
        u, t, m, p = [x.strip() for x in r.stdout.strip().splitlines()[0].split(",")]
        return {"util": int(u), "temp": int(t), "vram": int(m), "watts": int(float(p))}
    except (IndexError, ValueError):
        return None


def set_paused(paused: bool) -> None:
    proc = state["proc"]
    if proc is None:
        return
    try:
        parent = psutil.Process(proc.pid)
        for p in [parent] + parent.children(recursive=True):
            p.suspend() if paused else p.resume()
        state["paused"] = paused
    except psutil.Error:
        pass


def thermostat() -> None:
    log("gpu-thermostat.log", f"thermostat on: pause at {HOT}C, resume at {COOL}C")
    while not stop.wait(10):
        g = gpu()
        if not g:
            continue
        if not state["paused"] and g["temp"] >= HOT and state["proc"] is not None:
            set_paused(True)
            log("gpu-thermostat.log", f"{g['temp']}C: paused transcription")
        elif state["paused"] and g["temp"] <= COOL:
            set_paused(False)
            log("gpu-thermostat.log", f"{g['temp']}C: resumed")


def status_line() -> str:
    g = gpu() or {"util": "?", "temp": "?", "vram": "?", "watts": "?"}
    cpu = round(psutil.cpu_percent(interval=3))
    vm = psutil.virtual_memory()
    job = state["job"]
    if state["proc"] is not None:
        job += f" {state['vod']} {int((time.time() - state['started']) / 60)}/{state['est_min'] or '?'}m"
    hot = " PAUSED(hot)" if state["paused"] else ""
    return (f"{dt.datetime.now():%H:%M} GPU {g['util']}% {g['temp']}C {g['watts']}W vram {g['vram']}M{hot} | CPU {cpu}% | "
            f"RAM {(vm.total - vm.available) / 2**30:.1f}/{vm.total / 2**30:.1f}G | {job}")


def status_loop() -> None:
    while True:
        with open(LOGS / "live-status.log", "a", encoding="utf-8") as f:
            f.write(status_line() + "\n")
        if stop.wait(117):
            return


# ---------------------------------------------------------------- main
def deadline(hhmm: str) -> dt.datetime:
    h, m = map(int, hhmm.split(":"))
    d = dt.datetime.now().replace(hour=h, minute=m, second=0, microsecond=0)
    return d if d > dt.datetime.now() else d + dt.timedelta(days=1)


def watchdog(until: dt.datetime | None) -> None:
    while not stop.wait(5):
        if STOP_FILE.exists():
            log("night-runner.log", "stop requested (runner.py stop)")
            stop.set()
        elif until and dt.datetime.now() >= until:
            log("night-runner.log", f"stop time {until:%H:%M} reached")
            stop.set()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "after", "status", "stop"])
    ap.add_argument("--until", help="HH:MM local time to stop at (next occurrence)")
    ap.add_argument("--only", choices=["backfill", "clipcheck", "older"], help="run just one of the queues")
    a = ap.parse_args()
    LOGS.mkdir(exist_ok=True)

    if a.cmd == "status":
        last = (LOGS / "live-status.log").read_text(encoding="utf-8").splitlines()[-1:] if (LOGS / "live-status.log").exists() else []
        print("last logged:", *last)
        print("now:        ", status_line().rsplit(" | ", 1)[0])
        for f in ("pc-status.txt", "older-status.txt"):
            if (LOGS / f).exists():
                print(f"{f}: {(LOGS / f).read_text(encoding='utf-8').strip()}")
        return
    if a.cmd == "stop":
        STOP_FILE.write_text(now(), encoding="utf-8")
        print("stop requested; the runner exits within a few seconds")
        return

    after_mode = mode["after"] = a.cmd == "after"
    until = deadline(a.until) if a.until else None
    if after_mode:
        skip = failed_today()
        ids = hub_pending()
        todo = [i for i in ids or [] if i not in skip]
        job = heavy_job() if todo else None
        (LOGS / "after-status.txt").write_text(
            f"{now()} after-stream check: " + ("hub's pending.py failed" if ids is None else
            f"{len(todo)} stream(s) to transcribe" + (f" ({len(skip)} skipped: failed today)" if skip else "")
            + (f"; yielding to {job} (priority 4)" if job else "")) + "\n",
            encoding="utf-8")
        if not todo or job:
            return

    lock = open(LOGS / "runner.lock", "w")
    while True:
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            break
        except OSError:
            # the night/run-now runner waits for a running after-stream check (it may take ~40 min) instead of
            # skipping the night; the after-stream check itself never waits
            if after_mode or not until or dt.datetime.now() >= until:
                print("another runner is already going; exiting", file=sys.stderr)
                return
            time.sleep(30)
    STOP_FILE.unlink(missing_ok=True)
    marker = (write_marker("vod_after_stream", f"vod-archive after-stream transcript {' '.join(todo)}", 6,
                           "~40 min per stream (turbo)") if after_mode else
              write_marker("vod_night_run", "vod-archive night transcription", 6,
                           until.isoformat(timespec="minutes") if until else "when the queues finish"))
    log("night-runner.log", f"after-stream run start (pid {os.getpid()}): {' '.join(todo)}" if after_mode else
        f"windows runner start (pid {os.getpid()}), until {until:%F %H:%M}" if until
        else f"windows runner start (pid {os.getpid()}), no stop time")
    for target, args in ((watchdog, (until,)), (thermostat, ()), (status_loop, ())):
        threading.Thread(target=target, args=args, daemon=True).start()
    crashed = None
    try:
        if after_mode:
            done, failed = backfill(skip)
            if failed:
                with open(AFTER_FAILED, "a", encoding="utf-8") as fh:
                    fh.write(f"{dt.date.today().isoformat()} {failed}\n")
            if done:
                hub_publish_now()
            return
        if a.only in (None, "backfill") and not stop.is_set():
            backfill()
        if a.only in (None, "clipcheck") and not stop.is_set():
            clipcheck(until)
        if a.only in (None, "older") and not stop.is_set():
            older()
    except Exception as e:   # noqa: BLE001 - a crash must be logged, not end the run as "all queues finished"
        import traceback
        crashed = f"{type(e).__name__}: {e}"
        for f in ("pc-backfill.log", "night-runner.log"):
            log(f, "CRASHED: " + crashed)
        with open(LOGS / "night-runner.log", "a", encoding="utf-8") as fh:
            fh.write(traceback.format_exc())
        raise   # nonzero exit, so Task Scheduler and the watchdog see a failed run
    finally:
        stopped = stop.is_set()
        stop.set()
        for leftover in (OLDER / "audio").glob("*.part.*") if (OLDER / "audio").exists() else []:
            leftover.unlink(missing_ok=True)
        state.update(job="idle")
        msg = (f"crashed ({crashed}); see logs/night-runner.log" if crashed
               else "stopped: transcription is off until the next run" if stopped
               else "after-stream run finished" if after_mode else "all queues finished")
        for f in ("pc-status.txt", "older-status.txt"):
            (LOGS / f).write_text(msg + "\n", encoding="utf-8")
        STOP_FILE.unlink(missing_ok=True)
        drop_marker(marker)
        log("night-runner.log", f"{'after-stream run' if after_mode else 'windows runner'} end ({msg})")


if __name__ == "__main__":
    main()
