"""Watchdog for the long scheduled jobs: finds half runs, documents them, resumes the resumable ones.

Written 2026-11-28 (owner: "set a check on any long running task ... so we dont have partial runs that shut down
abruptly"), after a one-off Reddit pull was ended by its 8-hour Task Scheduler time limit part-way through a file and
nobody noticed for a day. How it works, which jobs it covers and how to resume by hand: win/half-runs.md.

  python win/runguard.py watch                one pass (the "Job watchdog" task: every 15 minutes and at boot)
  python win/runguard.py status               print NOW.md (what is running, how far it got) and the open half runs
  python win/runguard.py notice --reason "..." [--hold 120] [--wait 300]
                                              before a planned shutdown or restart: ask the jobs to stop at a safe
                                              point, snapshot every running job's progress, print a summary
  python win/runguard.py notice --cancel      the restart is off: jobs may start again
  python win/runguard.py notice --from-event  what the "Job shutdown snapshot" task runs (Windows Event 1074; started
                                              by hand, with no such event in the last 10 minutes, it is a dry run)
  python win/runguard.py notice --dry-run     print the snapshot only: no request, nothing logged
  python win/runguard.py record --job KEY --started "YYYY-MM-DD HH:MM" --reason "..." [--note "..."]
                                              add a half run found by hand to the log

Everything is in the status folder (runlog.status_dir(): %RUNGUARD_DIR% or job-status in the home folder):
  HALF-RUNS.md   the log the owner reads: every half run, how far it got, why it stopped, what was done, the outcome
  NOW.md         rewritten every pass: running jobs with their progress, always-on programs, open half runs
  runs.jsonl     the run ledger written by the wrappers (win/runlog.py); heartbeats.jsonl: progress every pass
  halfruns.json  the log's data; state.json: the watchdog's memory (tasks seen, restarts per day)

What counts as a half run:
  (a) a ledger run that started and never ended, whose process is gone;
  (b) a Task Scheduler result that means killed or failed (267014 = ended by its time limit or by hand, any other
      nonzero code), or a task seen running that ended without a result;
  (c) runs cut by a shutdown or restart (Event Log 41/6008 unexpected, 1074 planned), found at the first pass after boot;
  (d) not a half run yet, but a warning: a run within 30 minutes (or 10%) of its time limit.
Then, for each: an entry in HALF-RUNS.md, and if the job is resumable and nothing will run it soon anyway, it is
started again with its own scheduled task (at most 3 times per job per day, 0 / 30 / 120 minutes apart). Restarts only
continue work: every job below either appends to what it has or redoes only what is missing.
"""
import argparse
import ctypes
import datetime as dt
import glob
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import runlog  # noqa: E402
import upkeep  # noqa: E402  disk space, backups, Claude, Tailscale, yt-dlp, log size (win/upkeep.py)

HUB = Path(__file__).resolve().parent.parent
CAP = 3                                    # restarts per job per day
BACKOFF_MIN = (0, 30, 120)                 # wait before restart 1, 2, 3 (minutes after the previous restart)
SAME_RUN_S = 180                           # a ledger start and a task start this close are the same run
ROTATE_BYTES = 20e6                        # runs.jsonl and heartbeats.jsonl move to *.1.jsonl past this size
CUT = "cut by the shutdown/restart"        # replaced at the first pass after the boot by what the System log says
WARN_MIN, WARN_FRAC = 30, 0.10             # near-limit warning: this many minutes, or this share of the limit, left
PREFIXES = ("VOD ", "socialscope ")        # tasks watched even when they are not in JOBS (flag only)
DAEMON_MARK = "keep_running.py"            # tasks whose action runs keep_running are always-on programs
KEEP_RUNNING = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "keep_running"
RUNNING, NOT_A_RUN = 267009, {267008, 267010, 267011, 267012, 2147946720, 2147750687}
RESULTS = {0: "finished OK", 267014: "ended by Task Scheduler: its time limit was reached (or End task by hand)",
           3221225786: "ended by Ctrl+C or a console close (0xC000013A), usually a shutdown",
           2147942402: "the program or folder was not found (0x80070002)", 1: "exited with code 1 (the job reported a failure or unfinished work)"}

# ---------------------------------------------------------------- the jobs
# tasks: every task that does this work (a success of any of them closes the job's open half runs).
# resume_task: what a restart starts (default: the first). resumable: re-running continues the work without redoing or
# rewriting what is done. auto: the watchdog may restart it (otherwise its next scheduled run continues it). soon: a
# scheduled run within this many minutes continues it, so no restart. window: restarts only between these local times.
# same_day: a restart on a later day would pull a different date range, so only the same day. short: frequent job,
# repeated failures are folded into one entry and it is never restarted. probes: what "how far it got" shows.
# claude: its main work needs Claude (claude -p); while the shared Claude state (pipeline/claude_gate.py) says Claude
# is unavailable, a failed run is left to its next scheduled run instead of restarted (a restart would only skip again).
JOBS = {
    "hub-publish": dict(
        name="VOD hub publish", tasks=["VOD hub publish"], resumable=True, auto=False, short=True,
        how="hourly: the next run does whatever was cut. download.py continues .part files, build_db reloads what is "
            "missing, publish.py changes public.db in one transaction (a cut one leaves the previous publish), the "
            "backup runs when it is due. By hand: Start-ScheduledTask 'VOD hub publish'.",
        probes=[{"log": "{hub}/logs/hub-{date}.log", "label": "hub log (shared by the VOD jobs)"}]),
    "hub-publish-full": dict(
        name="VOD publish full (nightly rebuild of public.db)", tasks=["VOD publish full"], resumable=True, auto=True,
        window=("07:00", "13:00"),
        how="publish.py --full builds public.tmp.db from scratch and swaps it in as the last step; a cut run leaves "
            "public.db as it was and a rerun starts over (it removes the half-built public.tmp.db). Restarted only "
            "in the morning; later, the next night does it. By hand: Start-ScheduledTask 'VOD publish full'.",
        probes=[{"log": "{hub}/logs/hub-{date}.log", "label": "hub log (shared by the VOD jobs)"},
                {"newest": "{hub}/public*.db", "label": "public.db / the copy being built"}]),
    "hub-reel": dict(
        name="VOD reel (fact-checks, hourly)", tasks=["VOD reel"], resumable=True, auto=False, short=True, claude=True,
        how="hourly; every claude -p result is cached per stream window and claim, so the next run continues where it "
            "stopped. By hand: Start-ScheduledTask 'VOD reel'.",
        probes=[{"json": "{hub}/reels/lowfill.json", "keys": ["updated", "checked", "remaining", "last_result"]}]),
    "hub-reel-backfill": dict(
        name="VOD reel backfill", tasks=["VOD reel backfill"], resumable=True, auto=True, claude=True,
        how="reel.py weekly: results cached per window and claim, a rerun continues from the cache. By hand: "
            "Start-ScheduledTask 'VOD reel backfill'.",
        probes=[{"log": "{hub}/logs/hub-{date}.log", "label": "hub log (shared by the VOD jobs)"}]),
    "hub-features": dict(
        name="VOD features", tasks=["VOD features"], resumable=True, auto=True, claude=True,
        how="features.py run rebuilds the derived feature files (not research data) from the archive; a rerun redoes "
            "it. By hand: Start-ScheduledTask 'VOD features'.",
        probes=[{"newest": "{hub}/features/*.json"}]),
    "hub-chatflags": dict(
        name="VOD chatflags", tasks=["VOD chatflags"], resumable=True, auto=True, claude=True,
        how="chatflags.py run + verify: cached per message window, newest day first; a rerun continues. By hand: "
            "Start-ScheduledTask 'VOD chatflags'.",
        probes=[{"log": "{hub}/logs/hub-{date}.log", "label": "hub log (shared by the VOD jobs)"}]),
    "hub-reddit": dict(
        name="VOD Reddit pull (broad subs)", tasks=["VOD reddit pull", "VOD reddit comments backfill (one-off)"],
        resume_task="VOD reddit pull", resumable=True, auto=True,
        how="reddit_pull.py: Arctic Shift pages are appended to r_<sub>_<kind>_<week>.jsonl and zipped when a file is "
            "complete; a rerun reads the .jsonl, drops a half-written last line and continues after its newest "
            "record. Through win/hub.py it stops itself 20 minutes before its time limit. By hand: "
            "Start-ScheduledTask 'VOD reddit pull' (same work as the one-off comments backfill).",
        probes=[{"newest": "~/socialscope_data/reddit_pulls/broad/*/*.jsonl", "label": "file being pulled"},
                {"count": "~/socialscope_data/reddit_pulls/broad/*/*.zip", "label": "finished files"}]),
    "hub-reddit-daily": dict(
        name="VOD Reddit daily pull (the week so far)", tasks=["VOD reddit daily"], resumable=True, auto=True,
        same_day=True,
        how="reddit_pull.py --daily: the unfinished week through yesterday, started from the previous daily file; a "
            "rerun the same day continues the .jsonl after its newest record (the next day pulls a longer range, so "
            "no restart then). By hand: Start-ScheduledTask 'VOD reddit daily'.",
        probes=[{"newest": "~/socialscope_data/reddit_pulls/broad/*/*.jsonl", "label": "file being pulled"},
                {"count": "~/socialscope_data/reddit_pulls/broad/*/*.zip", "label": "finished files"}]),
    "hub-update": dict(
        name="VOD update (git pull)", tasks=["VOD update"], resumable=True, auto=False, short=True,
        how="every 10 minutes; the next run pulls again.", probes=[]),
    "ss-bsky-histories": dict(
        name="socialscope bsky histories", tasks=["socialscope bsky histories"], resumable=True, auto=False,
        how="history_daily.py writes each account's file whole (.tmp then rename) and keeps a ledger, so a cut run "
            "loses only the accounts in flight; the queue continues at the next nightly run (01:00, the owner-approved "
            "01:00-07:00 window, so the watchdog does not restart it by day). By hand, inside the window only: "
            "Start-ScheduledTask 'socialscope bsky histories'.",
        probes=[{"json": "~/socialscope_data/bluesky_status/histories.json",
                 "keys": ["run_started", "ended", "accounts_this_run", "requests_used", "queue_after"]},
                {"log": "~/socialscope_data/bsky-histories_pc.out"}]),
    "ss-reddit-weekly": dict(
        name="socialscope reddit weekly", tasks=["socialscope reddit weekly"], resumable=True, auto=True,
        how="reddit_weekly_pc.py: same Arctic Shift resume as above, pass after pass; it also resumes unfinished "
            "earlier weeks. Stops itself 20 minutes before its 20 h limit. By hand: Start-ScheduledTask "
            "'socialscope reddit weekly'.",
        probes=[{"newest": "~/socialscope_data/reddit_pulls/[a-z][a-z][a-z][0-9][0-9]/*/*.jsonl",
                 "label": "file being pulled"}, {"log": "~/socialscope_data/reddit_weekly_pc.out"}]),
    "ss-botfinds-weekly": dict(
        name="socialscope botfinds weekly", tasks=["socialscope botfinds weekly"], resumable=True, auto=True,
        same_day=True,
        how="pulls r/BotBouncer posts for a date range ending today (resumable the same day), then weekly_check.py "
            "updates the tracker. On a later day a rerun would pull a different range, so it waits for next Monday. "
            "By hand (same day): Start-ScheduledTask 'socialscope botfinds weekly'.",
        probes=[{"log": "~/socialscope_data/botfinds-weekly_pc.out"}]),
    "ss-glossary-defs": dict(
        name="socialscope glossary definitions", tasks=["socialscope glossary definitions"], resumable=True,
        auto=True, claude=True,
        how="define_pending.py merges new definitions into glossary_definitions.json (kept entries unchanged, atomic "
            "write); a rerun defines the terms still pending. By hand: Start-ScheduledTask 'socialscope glossary definitions'.",
        probes=[{"log": "~/socialscope_data/glossary-defs_pc.out"}]),
    "ss-bsky-normalize": dict(
        name="socialscope bsky normalize", tasks=["socialscope bsky normalize"], resumable=True, auto=False,
        how="to_parquet.py stages new raw files and rebuilds the derived tables; a rerun rebuilds them again, so the "
            "watchdog leaves it to the next nightly run (04:30) instead of rewriting the tables by day. By hand: "
            "Start-ScheduledTask 'socialscope bsky normalize'.",
        probes=[{"log": "~/socialscope_data/bsky-normalize.out"}]),
    "ss-dgg-site": dict(name="socialscope dgg site", tasks=["socialscope dgg site"], resumable=True, auto=False,
                        short=True, how="every 15 minutes; the next run publishes again.",
                        probes=[{"log": "~/socialscope_data/dgg-site_pc.out"}]),
    "ss-socialscope-site": dict(name="socialscope site", tasks=["socialscope site"], resumable=True, auto=False,
                                short=True, how="every 15 minutes; the next run publishes again.",
                                probes=[{"log": "~/socialscope_data/socialscope-site_pc.out"}]),
    "ss-dgg-glossary": dict(name="socialscope dgg glossary", tasks=["socialscope dgg glossary"], resumable=True,
                            auto=False, short=True, how="hourly; the next run builds again.",
                            probes=[{"log": "~/socialscope_data/dgg-glossary_pc.out"}]),
    # the PC (GPU): its own copy of this watchdog
    "pc-transcription": dict(
        name="VOD night transcription (PC)", tasks=["VOD night transcription", "VOD transcription run now"],
        resume_task="VOD transcription run now", resumable=True, auto=True, window=("00:00", "05:30"),
        how="runner.py: a VOD cut part-way is transcribed again from its start at the next run; finished ones are "
            "kept. Restarted only between 00:00 and 05:30 (transcription runs at night; it stops itself at 06:00). By "
            "hand: Start-ScheduledTask 'VOD transcription run now'.",
        probes=[{"log": "~/vod-archive/logs/pc-status.txt"}, {"log": "~/vod-archive/logs/night-runner.log"}]),
    "pc-older-chat": dict(
        name="VOD older chat (PC)", tasks=["VOD older chat"], resumable=True, auto=True, window=("06:30", "22:30"),
        how="older_chat.py (vod-archive/win): downloads the older streams' public day logs (.part then rename), "
            "appends one Whisper-sync line per video to older/sync_whisper.jsonl and sends chat bundles to the hub "
            "(sha256-checked, never overwrites); a rerun skips what is done. Daytime only (never 00:00-06:00, stops "
            "itself at 23:30). By hand: Start-ScheduledTask 'VOD older chat'.",
        probes=[{"json": "~/vod-archive/older/chat_status.json",
                 "keys": ["updated", "state", "video", "date", "position", "of", "counts", "left"]},
                {"log": "~/vod-archive/logs/older-handoff.log"}]),
    "pc-ytdlp": dict(name="VOD yt-dlp update (PC)", tasks=["VOD yt-dlp update"], resumable=True, auto=False,
                     how="daily 18:30, updates once a week (win/ytdlp_update.py); a rerun starts over, and a failed "
                         "update is rolled back by the script itself. By hand: Start-ScheduledTask 'VOD yt-dlp update'.",
                     probes=[]),
    "pc-manga": dict(name="Update manga reading list (PC)", tasks=["Update manga reading list"], resumable=False,
                     auto=False, how="weekly; not checked for resuming: look at it by hand.", probes=[]),
}
DAEMONS = ("web", "admin", "chat-logger", "cloudflared", "bsky-recorder", "dgg-live")


def job_for_task(name: str) -> str:
    for k, j in JOBS.items():
        if name in j["tasks"]:
            return k
    return "task:" + name


def job_info(key: str) -> dict:
    if key in JOBS:
        return JOBS[key]
    task = key[5:] if key.startswith("task:") else key
    return dict(name=task, tasks=[task] if key.startswith("task:") else [], resumable=False, auto=False,
                how="not in the watchdog's job list: look at it by hand.", probes=[])


# ---------------------------------------------------------------- small helpers
def fmt_t(t: float | None, now: float | None = None) -> str:
    if not t:
        return "-"
    d = dt.datetime.fromtimestamp(t)
    if now and dt.datetime.fromtimestamp(now).date() == d.date():
        return d.strftime("%H:%M")
    return d.strftime("%Y-%m-%d %H:%M")


def fmt_dur(s: float) -> str:
    s = int(max(0, s))
    h, m = divmod(s // 60, 60)
    return f"{h} h {m} min" if h else f"{m} min"


def parse_t(s) -> float | None:
    if not s:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    try:
        return dt.datetime.fromisoformat(str(s)).timestamp()
    except ValueError:
        return None


def parse_limit(s: str | None) -> int:
    """Task Scheduler's ExecutionTimeLimit (ISO 8601 duration such as PT8H, P1D, PT2H30M; PT0S = none) -> seconds."""
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", (s or "").strip())
    if not m:
        return 0
    d, h, mi, se = (int(x or 0) for x in m.groups())
    return ((d * 24 + h) * 60 + mi) * 60 + se


def result_text(r) -> str:
    if r is None:
        return "no result recorded"
    r = int(r)
    if r in RESULTS:
        return RESULTS[r]
    return f"exited with code {r}" + (f" (0x{r:08X})" if r > 255 else "")


def in_window(now: float, window) -> bool:
    if not window:
        return True
    hm = dt.datetime.fromtimestamp(now).strftime("%H:%M")
    a, b = window
    return a <= hm <= b if a <= b else (hm >= a or hm <= b)


def boot_time() -> float:
    if os.name == "nt":
        k32 = ctypes.windll.kernel32
        k32.GetTickCount64.restype = ctypes.c_ulonglong
        return time.time() - k32.GetTickCount64() / 1000
    with open("/proc/stat") as f:
        return float(next(x.split()[1] for x in f if x.startswith("btime")))


def expand(p: str, now: float) -> str:
    day = dt.datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    return os.path.expanduser(p.replace("{hub}", str(HUB)).replace("{date}", day))


def tail(path: str, n: int = 3) -> list[str]:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 16384))
            data = f.read()
    except OSError:
        return []
    enc = "utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") or data[1:2] == b"\x00" else "utf-8"
    text = data.decode(enc, errors="replace").replace("\x00", "")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return [ln[:300] for ln in lines[-n:]]


def probe(job: dict, now: float) -> dict:
    """How far a job has got, from the files it writes (counts and names only)."""
    out = {}
    for p in job.get("probes", []):
        try:
            if "log" in p:
                path = expand(p["log"], now)
                if not os.path.exists(path) and "{date}" in p["log"]:      # just after midnight: yesterday's log
                    path = expand(p["log"].replace("{date}", dt.datetime.fromtimestamp(now - 86400).strftime("%Y-%m-%d")), now)
                lines = tail(path)
                if lines:
                    out[p.get("label", "log " + os.path.basename(path))] = {
                        "last lines": lines, "written": fmt_t(os.path.getmtime(path), now)}
            elif "json" in p:
                path = expand(p["json"], now)
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
                keys = p.get("keys") or [k for k, v in data.items() if not isinstance(v, (dict, list))][:12]
                out[p.get("label", os.path.basename(path))] = {k: data.get(k) for k in keys if k in data}
            elif "newest" in p:
                files = [f for f in glob.glob(expand(p["newest"], now)) if os.path.isfile(f)]
                if files:
                    f = max(files, key=os.path.getmtime)
                    out[p.get("label", "newest file")] = {"file": os.path.basename(f),
                                                          "size_mb": round(os.path.getsize(f) / 1e6, 1),
                                                          "written": fmt_t(os.path.getmtime(f), now)}
                else:
                    out[p.get("label", "newest file")] = "none"
            elif "count" in p:
                out[p.get("label", "files")] = len(glob.glob(expand(p["count"], now)))
        except Exception as e:                      # a probe must never stop the pass
            out[p.get("label", "probe")] = f"unreadable ({type(e).__name__})"
    return out


def progress_text(pr: dict) -> str:
    parts = []
    for k, v in (pr or {}).items():
        if isinstance(v, dict) and "last lines" in v:
            parts.append(f"{k} (written {v.get('written')}): " + " / ".join(v["last lines"]))
        elif isinstance(v, dict):
            parts.append(f"{k}: " + ", ".join(f"{a}={json.dumps(b, ensure_ascii=False) if isinstance(b, (dict, list)) else b}"
                                               for a, b in v.items()))
        else:
            parts.append(f"{k}: {v}")
    return "; ".join(parts) or "no progress files"


# ---------------------------------------------------------------- Windows queries
PS_QUERY = r"""
$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
function D($d) { if ($d -and $d.Year -gt 2000) { $d.ToString('yyyy-MM-ddTHH:mm:ss') } else { $null } }
$tasks = @()
foreach ($t in (Get-ScheduledTask -TaskPath '\')) {
  if ($t.TaskName -notmatch $env:RG_PATTERN) { continue }
  $i = $t | Get-ScheduledTaskInfo
  $a = $t.Actions | Select-Object -First 1
  $tasks += [pscustomobject]@{ name = $t.TaskName; state = [string]$t.State; last = (D $i.LastRunTime);
    result = $i.LastTaskResult; next = (D $i.NextRunTime); limit = [string]$t.Settings.ExecutionTimeLimit;
    action = ([string]$a.Execute + ' ' + [string]$a.Arguments) }
}
$events = @()
if ($env:RG_SINCE) {
  Get-WinEvent -FilterHashtable @{ LogName = 'System'; Id = 41, 6008, 1074; StartTime = [datetime]$env:RG_SINCE } |
    ForEach-Object { $events += [pscustomobject]@{ id = $_.Id; t = (D $_.TimeCreated); msg = [string]$_.Message } }
}
[pscustomobject]@{ tasks = $tasks; events = $events } | ConvertTo-Json -Depth 4 -Compress
"""


def query_windows(names, since: float | None = None) -> tuple[dict, list]:
    """(tasks by name, System events 41/6008/1074 since `since`) through one PowerShell call."""
    pat = "^(" + "|".join([re.escape(p) for p in PREFIXES] + [re.escape(n) + "$" for n in names]) + ")"
    env = dict(os.environ, RG_PATTERN=pat, RG_SINCE=dt.datetime.fromtimestamp(since).strftime("%Y-%m-%dT%H:%M:%S")
               if since else "")
    import base64                         # -EncodedCommand: stdin (-Command -) runs line by line and drops blocks
    enc = base64.b64encode(PS_QUERY.encode("utf-16-le")).decode()
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc], env=env,
                       capture_output=True, text=True, timeout=180, encoding="utf-8", errors="replace")
    try:
        data = json.loads(r.stdout or "{}")
    except ValueError:
        raise RuntimeError(f"task query failed: {(r.stderr or r.stdout)[:300]}")
    tasks = {}
    for t in _as_list(data.get("tasks")):
        tasks[t["name"]] = {"name": t["name"], "state": t.get("state"), "last": parse_t(t.get("last")),
                            "result": t.get("result"), "next": parse_t(t.get("next")),
                            "limit": parse_limit(t.get("limit")), "action": t.get("action") or ""}
    events = [{"id": int(e["id"]), "t": parse_t(e.get("t")), "msg": (e.get("msg") or "")[:600]}
              for e in _as_list(data.get("events"))]
    return tasks, events


def _as_list(x):
    return [] if x is None else x if isinstance(x, list) else [x]


def start_task(name: str) -> tuple[bool, str]:
    r = subprocess.run(["schtasks", "/Run", "/TN", name], capture_output=True, text=True, timeout=60)
    return r.returncode == 0, (r.stdout or r.stderr).strip()[:200]


def daemons_status(tasks: dict | None = None) -> list[dict]:
    """The always-on programs supervised by keep_running.py (both copies share this state folder). With `tasks`, a
    stopped program whose task is disabled here (it runs on another machine) is left out."""
    out = []
    enabled = {n.split(" ", 1)[-1] for n, t in (tasks or {}).items() if DAEMON_MARK in t["action"]
               and t["state"] != "Disabled"}
    for name in DAEMONS:
        lock, info = KEEP_RUNNING / f"{name}.lock", KEEP_RUNNING / f"{name}.json"
        if not lock.exists():
            continue
        running = False
        try:
            import msvcrt
            with open(lock, "a+") as f:
                try:
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    running = True
        except Exception:
            pass
        d = {}
        if running and info.exists():
            try:
                d = json.loads(info.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        if tasks is not None and not running and name not in enabled:
            continue
        out.append({"name": name, "running": running, "since": d.get("since"), "program_since": d.get("child_since")})
    return out


def describe_shutdown(events: list, stop_req: dict | None) -> str:
    """One line for why the machine went down, from the System log events between the last pass and the boot."""
    bad = [e for e in events if e["id"] in (41, 6008)]
    planned = [e for e in events if e["id"] == 1074]
    if bad:
        return (f"unexpected shutdown (Event {bad[0]['id']} at {fmt_t(bad[0]['t'])}: power loss, a crash or a hard "
                "reset; nothing could save its work)")
    if planned:
        msg = planned[-1]["msg"]
        m = re.search(r"process (.+?) \(", msg)
        proc = os.path.basename(m.group(1)) if m else "?"
        kind = "restart" if "restart" in msg.lower() else "shutdown"
        who = "Windows Update" if re.search(r"TrustedInstaller|MoUsoCoreWorker|wuauclt|usoclient", proc, re.I) else proc
        rm = re.search(r"following reason:\s*(.+?)(?:\r|\n|Reason Code)", msg)
        extra = f": {rm.group(1).strip()}" if rm else ""
        return f"planned {kind} by {who} (Event 1074 at {fmt_t(planned[-1]['t'])}{extra})"
    if stop_req:
        return f"planned shutdown announced at {stop_req.get('at', '?')}: {stop_req.get('reason', '')}"
    return "the machine restarted (no shutdown event in the System log)"


# ---------------------------------------------------------------- the watchdog
class Guard:
    def __init__(self, d: str | None = None, now: float | None = None, alive=None, starter=None, prober=None):
        self.d = Path(d or runlog.status_dir())
        self.d.mkdir(parents=True, exist_ok=True)
        self.now = now or time.time()
        self.alive = alive or runlog.same_process
        self.starter = starter or start_task
        self.prober = prober or probe
        self.st = self._load("state.json", {})
        for k, v in (("tasks", {}), ("open", {}), ("restarts", {}), ("offset", 0), ("warned", {}), ("hb", {})):
            self.st.setdefault(k, v)
        self.entries = self._load("halfruns.json", [])
        self.tasks: dict = {}

    # -- storage
    def _load(self, name, default):
        try:
            return json.loads((self.d / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return default

    def _save(self, name, data):
        p = self.d / name
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(data if isinstance(data, str) else json.dumps(data, indent=1, ensure_ascii=False),
                       encoding="utf-8")
        os.replace(tmp, p)

    def save(self):
        cutoff = self.now - 180 * 86400
        self.entries = [e for e in self.entries if (parse_t(e.get("detected")) or self.now) >= cutoff][-500:]
        self._save("halfruns.json", self.entries)
        self._save("state.json", self.st)
        self._save("HALF-RUNS.md", self.render_log())
        self._save("NOW.md", self.render_now())

    def say(self, e: dict, what: str):
        e.setdefault("actions", []).append({"t": runlog.iso(self.now), "what": what})

    # -- entries
    def find(self, job: str, started: float | None, open_only=True) -> dict | None:
        for e in reversed(self.entries):
            if e["job"] != job or (open_only and e["state"] == "done") or e["kind"] == "warning":
                continue
            s = parse_t(e.get("started"))
            if started and started >= (parse_t(e.get("detected")) or 0):
                continue                              # it started after this entry was written: another run
            if started and s and abs(s - started) <= SAME_RUN_S:
                return e
        return None

    def upsert(self, job: str, started: float | None, reason: str, kind="half-run", task=None, run=None,
               stopped=None, result=None, extra=None) -> dict:
        """One entry per run: a second finding for the same run (ledger + Task Scheduler, or a shutdown snapshot)
        adds to the entry instead of making another."""
        info = job_info(job)
        e = self.find(job, started)
        if e:
            if kind != "planned-shutdown" and e["kind"] == "planned-shutdown":
                e["kind"] = kind
            if kind != "planned-shutdown" and e["state"] == "snapshot":
                e["state"] = "open"
            if reason and reason not in e["reason"]:
                e["reason"] = f"{e['reason']}; {reason}" if e["reason"] else reason
            for k, v in (("task", task), ("run", run), ("stopped", stopped), ("result", result)):
                if v is not None and not e.get(k):
                    e[k] = v
            if extra:
                e.update({k: v for k, v in extra.items() if v})
        elif info.get("short") and kind != "planned-shutdown" and (prev := next(
                (p for p in reversed(self.entries) if p["job"] == job and p["state"] != "done"
                 and p["kind"] not in ("warning", "planned-shutdown")), None)):
            prev["repeats"] = prev.get("repeats", 1) + 1          # fold repeats of a frequent job into one entry
            prev["last_seen"] = runlog.iso(started or self.now)
            if reason not in prev["reason"]:
                prev["reason"] += f"; then {reason}"
            e = prev
        else:
            if kind != "planned-shutdown":
                for prev in self.entries:             # an earlier half run this run was continuing: it stopped too
                    if prev["job"] == job and prev["state"] in ("resuming", "scheduled") and prev["kind"] != "warning" \
                            and (parse_t(prev.get("detected")) or 0) <= (started or self.now):
                        prev["state"] = "done"
                        prev["outcome"] = f"the run that continued it (started {fmt_t(started)}) stopped too: see that entry"
            hb = self.st["hb"].get(job) or {}
            if started and abs((parse_t(hb.get("started")) or 0) - started) > SAME_RUN_S:
                hb = {}                               # a heartbeat of some other run of this job
            e = {"id": f"{dt.datetime.fromtimestamp(self.now):%Y%m%d-%H%M%S}-{len(self.entries)}", "job": job,
                 "name": info["name"], "kind": kind, "task": task, "run": run,
                 "started": runlog.iso(started) if started else None, "stopped": stopped,
                 "detected": runlog.iso(self.now), "reason": reason, "result": result,
                 "progress": self.prober(info, self.now), "last_heartbeat": hb,
                 "state": "snapshot" if kind == "planned-shutdown" else "open",
                 "resumable": info["resumable"], "actions": [], "outcome": None}
            if extra:
                e.update({k: v for k, v in extra.items() if v})
            self.entries.append(e)
        if kind != "planned-shutdown":                # a warning about this run is answered now
            for w in self.entries:
                if w["kind"] == "warning" and w["job"] == job and w["state"] != "done" and started and \
                        abs((parse_t(w.get("started")) or 0) - started) <= SAME_RUN_S:
                    w["state"], w["outcome"] = "done", "it was stopped: see the half run below/above"
        return e

    def close_job(self, job: str, started: float, how: str):
        """A run of this job (started at `started`) ended OK: it finishes every open entry of this job up to it:
        earlier half runs (the work is done now), and warnings or snapshots of this same run."""
        for e in self.entries:
            if e["job"] != job or e["state"] == "done":
                continue
            s = parse_t(e.get("started")) or parse_t(e.get("detected")) or 0
            if s > started + SAME_RUN_S:
                continue
            same = abs(s - started) <= SAME_RUN_S and started < (parse_t(e.get("detected")) or 0)
            e["state"] = "done"
            if e["kind"] == "warning":
                e["outcome"] = "it ended OK before the limit"
            elif same:
                e["outcome"] = f"this run ended OK after all ({how})"
            else:
                e["outcome"] = (f"resume finished: {how}" if e.get("restarts") else f"finished later: {how}")

    # -- (a) the ledger
    def read_ledger(self) -> list[dict]:
        p = self.d / runlog.EVENTS
        try:
            size = p.stat().st_size
        except OSError:
            return []
        off = self.st["offset"] if self.st["offset"] <= size else 0
        with open(p, "rb") as f:
            f.seek(off)
            data = f.read()
        cut = data.rfind(b"\n") + 1               # a line still being written is read next pass
        self.st["offset"] = off + cut
        if self.st["offset"] == size and size > ROTATE_BYTES:   # all read: start a new file (writers hold the lock)
            with runlog.locked(str(p)):
                if p.stat().st_size == size:
                    os.replace(p, p.with_name("runs.1.jsonl"))
                    self.st["offset"] = 0
        evs = []
        for line in data[:cut].splitlines():
            try:
                evs.append(json.loads(line))
            except ValueError:
                pass
        return evs

    def ledger_pass(self, boot: float, booted: bool):
        for ev in self.read_ledger():
            run, kind = ev.get("run"), ev.get("ev")
            if kind == "start":
                self.st["open"][run] = {k: ev.get(k) for k in ("job", "t", "pid", "created", "deadline")}
            elif kind == "step" and run in self.st["open"]:
                self.st["open"][run].update(step=ev.get("step"), step_t=ev.get("t"))
            elif kind == "end":
                o = self.st["open"].pop(run, None) or {"job": ev.get("job"), "t": ev.get("t")}
                started = parse_t(o.get("t"))
                if ev.get("stopped") or ev.get("rc"):
                    why = (f"stopped itself at a safe point ({ev['stopped']})" if ev.get("stopped")
                           else f"the job exited with code {ev.get('rc')}")
                    e = self.upsert(o["job"], started, why, run=run, stopped=ev.get("t"),
                                    extra={"steps_done": ev.get("done"), "steps_skipped": ev.get("skipped"),
                                           "last_step": o.get("step")})
                    if ev.get("stopped"):
                        e["clean_stop"] = True
                else:
                    self.close_job(o["job"], started or self.now, f"run started {fmt_t(started, self.now)} ended OK "
                                                                   f"at {fmt_t(parse_t(ev.get('t')), self.now)}")
        for run, o in list(self.st["open"].items()):
            if self.alive(o.get("pid") or 0, o.get("created")):
                continue
            started = parse_t(o.get("t"))
            if booted and started and started < boot:
                why = CUT
            else:
                why = "the process ended without recording an end (killed, or a hard crash)"
            self.upsert(o["job"], started, why, run=run, extra={"last_step": o.get("step")})
            del self.st["open"][run]

    # -- (b) Task Scheduler
    def tasks_pass(self, boot: float, booted: bool):
        for name, t in self.tasks.items():
            if t["state"] == "Disabled" or DAEMON_MARK in t["action"]:
                continue
            job = job_for_task(name)
            prev = self.st["tasks"].get(name)
            running = t["state"] == "Running"
            cur = {"last": t["last"], "running": running, "settled": (prev or {}).get("settled")}
            if prev is None:                      # first sight: a baseline, past results are not reported
                cur["settled"] = None if running else t["last"]
                self.st["tasks"][name] = cur
                continue
            # the run seen last pass was replaced by a newer one without our seeing it end: only a boot tells us why
            if prev.get("running") and prev.get("last") and t["last"] != prev["last"] and prev["settled"] != prev["last"]:
                if booted and prev["last"] < boot:
                    self.upsert(job, prev["last"], CUT, task=name)
            if t["last"] and not running and cur["settled"] != t["last"]:
                r = t["result"]
                cur["settled"] = t["last"]
                if r == 0:
                    self.close_job(job, t["last"], f"task '{name}' run started {fmt_t(t['last'], self.now)} ended OK")
                elif r in NOT_A_RUN:
                    pass
                elif r == RUNNING:                # not running, yet no result: the machine went down under it
                    why = (CUT if booted and t["last"] < boot
                           else "ended without a result (killed with its process tree?)")
                    self.upsert(job, t["last"], why, task=name)
                else:
                    e = self.upsert(job, t["last"], result_text(r), task=name, result=r)
                    if r == 267014 and t["limit"]:
                        e["stopped"] = e.get("stopped") or runlog.iso(t["last"] + t["limit"])
            if running:
                self.near_limit(name, t, job)
            self.st["tasks"][name] = cur

    def near_limit(self, name: str, t: dict, job: str):
        if not t["limit"] or not t["last"] or t["limit"] < 3600:     # minutes-long jobs: nothing to warn about
            return
        end = t["last"] + t["limit"]
        left = end - self.now
        key = f"{name}|{t['last']:.0f}"
        if left > min(max(WARN_MIN * 60, WARN_FRAC * t["limit"]), t["limit"] / 4) or key in self.st["warned"]:
            return
        self.st["warned"][key] = self.now
        own = [o for o in self.st["open"].values() if o.get("job") == job and o.get("deadline")]
        info = job_info(job)
        if own:
            plan = f"it stops itself at a safe point at {fmt_t(parse_t(own[-1]['deadline']), self.now)} (its time budget)"
        elif info["resumable"]:
            plan = "it can't stop itself, so Task Scheduler will end it; the watchdog then logs it and resumes it"
        else:
            plan = "Task Scheduler will end it; it is not marked resumable, so it will be flagged"
        e = {"id": f"{dt.datetime.fromtimestamp(self.now):%Y%m%d-%H%M%S}-w{len(self.entries)}", "job": job,
             "name": info["name"], "kind": "warning", "task": name, "started": runlog.iso(t["last"]),
             "detected": runlog.iso(self.now), "state": "open", "actions": [], "outcome": None,
             "reason": f"{fmt_dur(left)} left before its {fmt_dur(t['limit'])} time limit ({fmt_t(end, self.now)}): {plan}",
             "progress": self.prober(info, self.now)}
        self.entries.append(e)
        for k in [k for k, v in self.st["warned"].items() if v < self.now - 7 * 86400]:
            del self.st["warned"][k]

    # -- heartbeats: what every running job is doing, every pass
    def heartbeats(self):
        running = {}
        for name, t in self.tasks.items():
            if t["state"] == "Running" and DAEMON_MARK not in t["action"]:
                running.setdefault(job_for_task(name), {"task": name, "started": t["last"]})
        for run, o in self.st["open"].items():
            r = running.setdefault(o["job"], {"started": parse_t(o.get("t"))})
            r.update(run=run, step=o.get("step"), deadline=o.get("deadline"))
        lines = []
        for job, r in running.items():
            pr = self.prober(job_info(job), self.now)
            hb = {"t": runlog.iso(self.now), "progress": pr, **{k: v for k, v in r.items() if v}}
            if r.get("started"):
                hb["started"] = runlog.iso(r["started"])
            self.st["hb"][job] = hb
            lines.append(json.dumps({"job": job, **hb}, ensure_ascii=False, default=str))
        if lines:
            p = self.d / "heartbeats.jsonl"
            if p.exists() and p.stat().st_size > ROTATE_BYTES:
                os.replace(p, self.d / "heartbeats.1.jsonl")
            with open(p, "a", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
        self.running = running

    # -- what to do about each open half run
    def decide(self, e: dict, stop_active: bool) -> tuple[str, str]:
        info = job_info(e["job"])
        today = dt.datetime.fromtimestamp(self.now).strftime("%Y-%m-%d")
        group = [self.tasks[n] for n in info["tasks"] if n in self.tasks and self.tasks[n]["state"] != "Disabled"]
        if not info["resumable"]:
            return "flag", "not marked resumable: needs a look (win/half-runs.md says how to resume by hand)"
        if any(t["state"] == "Running" for t in group) or any(o["job"] == e["job"] for o in self.st["open"].values()):
            return "scheduled", "a run of it is going now and continues the work"
        if stop_active:
            return "wait", "a planned shutdown is pending; resumed after the boot"
        if info.get("claude"):
            cs = self.claude_state()
            if not cs.get("available", True):
                return "wait", (f"Claude is unavailable since {str(cs.get('since'))[:16].replace('T', ' ')} "
                                f"({cs.get('kind')}): not restarted; its next scheduled run tries again")
        if info.get("same_day") and (e.get("started") or "")[:10] != today:
            return "flag", "a rerun on a later day would pull a different date range: left to its next weekly run"
        nxt = min([t["next"] for t in group if t["next"]], default=None)
        if nxt and nxt - self.now <= info.get("soon", 120) * 60:
            return "scheduled", f"its next scheduled run at {fmt_t(nxt, self.now)} continues it"
        if not info["auto"]:
            return ("scheduled", f"left to its next scheduled run ({fmt_t(nxt, self.now)}): " + info["how"].split(".")[0]) \
                if nxt else ("flag", "no scheduled run will continue it: resume by hand")
        if not in_window(self.now, info.get("window")):
            a, b = info["window"]
            return "wait", f"restarted only between {a} and {b}" + (f"; or its next run at {fmt_t(nxt, self.now)}" if nxt else "")
        if not group:
            return "flag", "its task is not on this machine"
        n = self.st["restarts"].get(e["job"], {}).get(today, 0)
        if n >= CAP:
            return "flag", f"already restarted {n} times today (cap {CAP}): needs a look"
        last = self.st["restarts"].get(e["job"], {}).get("last", 0)
        if self.now < last + BACKOFF_MIN[n] * 60:
            return "wait", f"next restart attempt after {fmt_t(last + BACKOFF_MIN[n] * 60, self.now)} (back-off)"
        return "restart", info.get("resume_task") or info["tasks"][0]

    def act(self, stop_active: bool):
        today = dt.datetime.fromtimestamp(self.now).strftime("%Y-%m-%d")
        restarted = {}
        for e in self.entries:
            if e["kind"] == "warning" or e["state"] not in ("open", "flagged", "waiting"):
                continue
            if e["job"] in restarted:                 # two open half runs of one job: one restart continues both
                e["state"] = "resuming"
                e["restarts"] = e.get("restarts", 0) + 1
                self.say(e, f"continued by the restart of task '{restarted[e['job']]}' made for the newer entry")
                continue
            what, why = self.decide(e, stop_active)
            if what == "restart" and e["job"] not in restarted:
                restarted[e["job"]] = why
            if what == "restart":
                ok, msg = self.starter(why)
                week_ago = (dt.datetime.fromtimestamp(self.now) - dt.timedelta(days=7)).strftime("%Y-%m-%d")
                r = {k: v for k, v in self.st["restarts"].get(e["job"], {}).items() if k == "last" or k >= week_ago}
                self.st["restarts"][e["job"]] = r
                if ok:
                    r[today] = r.get(today, 0) + 1
                    r["last"] = self.now
                    e["restarts"] = e.get("restarts", 0) + 1
                    e["state"] = "resuming"
                    self.say(e, f"restarted task '{why}' (restart {r[today]} of {CAP} today)")
                else:
                    e["state"] = "flagged"
                    self.say(e, f"could not start task '{why}': {msg}")
            elif what == "scheduled":
                e["state"] = "scheduled"
                self.say(e, why)
            else:
                state = "flagged" if what == "flag" else "waiting"
                if e["state"] != state or not e["actions"] or e["actions"][-1]["what"] != why:
                    self.say(e, why)
                e["state"] = state

    # -- upkeep: disk space, backups, Claude, Tailscale, yt-dlp, log size (win/upkeep.py)
    def claude_state(self) -> dict:
        try:
            return upkeep._gate().read()
        except Exception:  # noqa: BLE001
            return {}

    def upkeep(self, checks: list[dict] | None = None):
        """Run the upkeep checks; a problem opens a warning entry (one per check), closed when it is gone."""
        try:
            on = {n for n, t in self.tasks.items() if t.get("state") != "Disabled"}
            claude_jobs = any(set(j["tasks"]) & on for j in JOBS.values() if j.get("claude"))
            self.checks = checks if checks is not None else upkeep.run_all(
                self.st, self.now, self.d, backups="VOD hub publish" in on, claude_jobs=claude_jobs)
        except Exception as e:  # noqa: BLE001
            self.checks = [upkeep.check("upkeep", "Upkeep checks", f"failed: {e}")]
        for c in self.checks:
            job = f"upkeep:{c['key']}"
            e = next((x for x in self.entries if x["job"] == job and x["state"] != "done"), None)
            if c["warn"] and e is None:
                self.entries.append({"id": f"{dt.datetime.fromtimestamp(self.now):%Y%m%d-%H%M%S}-u{len(self.entries)}",
                                     "job": job, "name": c["label"], "kind": "warning", "upkeep": True,
                                     "task": None, "started": None, "detected": runlog.iso(self.now), "state": "open",
                                     "actions": [], "outcome": None, "reason": c["warn"], "progress": None})
            elif c["warn"]:
                e["reason"], e["last_seen"] = c["warn"], runlog.iso(self.now)
            elif e is not None:
                e["state"] = "done"
                e["outcome"] = f"fine again at {runlog.iso(self.now)[:16].replace('T', ' ')}: {c['text']}"
        if checks is None and not any(c["key"] == "upkeep" for c in self.checks):
            keys = {f"upkeep:{c['key']}" for c in self.checks}
            for e in self.entries:                  # a check this machine no longer runs: nothing to wait for
                if e.get("upkeep") and e["state"] != "done" and e["job"] not in keys:
                    e["state"], e["outcome"] = "done", "no longer checked on this machine"

    # -- one pass
    def watch(self, tasks: dict, events: list, boot: float) -> dict:
        self.tasks = tasks
        booted = abs(boot - self.st.get("boot", boot)) > 120
        stop_file = self.d / runlog.STOP
        if booted:
            req = self._load(runlog.STOP, None)
            try:
                if stop_file.stat().st_mtime < boot:       # cleared at boot: the restart it announced has happened
                    stop_file.unlink()
            except OSError:
                pass
            why = describe_shutdown([e for e in events if (e["t"] or 0) >= self.st.get("last_pass", 0) - 60
                                     and (e["t"] or 0) <= boot + 300], req)
            self.st["last_boot_reason"] = {"boot": runlog.iso(boot), "why": why}
        stop_req = runlog.stop_request(str(self.d), self.now)
        self.ledger_pass(boot, booted)
        self.tasks_pass(boot, booted)
        if booted:
            for e in self.entries:                          # name the shutdown in every run it cut
                if e["kind"] == "warning" or e["state"] == "done":
                    continue
                if e["state"] == "snapshot" or CUT in e["reason"]:
                    rest = e["reason"].replace(CUT, "").strip("; ")
                    e["reason"] = f"cut by: {self.st['last_boot_reason']['why']}" + (f"; {rest}" if rest else "")
                    if e["state"] == "snapshot":
                        e["state"] = "open"
                    e["boot"] = runlog.iso(boot)
        self.heartbeats()
        self.upkeep()
        self.act(bool(stop_req))
        self.st["boot"] = boot
        self.st["last_pass"] = self.now
        self.save()
        return {"booted": booted, "open": [e for e in self.entries if e["state"] != "done" and e["kind"] != "warning"]}

    # -- planned shutdown
    def snapshot(self, tasks: dict, reason: str) -> list[dict]:
        """Every running job's progress into the log as a 'planned-shutdown' entry (one per run)."""
        self.tasks = tasks
        self.ledger_pass(self.st.get("boot", 0), False)
        self.heartbeats()
        out = []
        for job, r in self.running.items():
            e = self.upsert(job, r.get("started"), f"planned shutdown: {reason}", kind="planned-shutdown",
                            task=r.get("task"), run=r.get("run"), extra={"last_step": r.get("step")})
            e["progress"] = self.prober(job_info(job), self.now)
            self.say(e, "status snapshot before the planned shutdown")
            out.append(e)
        self.st["last_snapshot"] = {"t": runlog.iso(self.now), "reason": reason, "jobs": list(self.running),
                                    "daemons": daemons_status(self.tasks)}
        self.save()
        return out

    # -- rendering
    def render_log(self) -> str:
        lines = ["# Half runs: long jobs that were cut, killed or failed", "",
                 f"Updated {runlog.iso(self.now)} by win/runguard.py (task \"Job watchdog\", every 15 min and at boot). "
                 "Newest first. How to read this and how to resume by hand: win/half-runs.md in the VOD archive repo.",
                 "States: open (just found), waiting, resuming (the watchdog restarted it), scheduled (its next run "
                 "continues it), flagged (needs a look), snapshot (planned shutdown), done (see outcome).", ""]
        open_ = [e for e in self.entries if e["state"] != "done" and e["kind"] != "warning"]
        lines.append(f"**Open: {len(open_)}**" + (": " + ", ".join(f"{e['name']} ({e['state']})" for e in open_) if open_ else ""))
        lines.append("")
        for e in sorted(self.entries, key=lambda e: e.get("detected") or "", reverse=True)[:120]:
            st, sp = parse_t(e.get("started")), parse_t(e.get("stopped"))
            if e["kind"] == "warning" and e.get("upkeep"):
                lines += [f"## {e['detected'][:16].replace('T', ' ')} - upkeep warning: {e['name']}", "",
                          f"- {e['reason']}"]
                if e.get("last_seen") and e["state"] != "done":
                    lines.append(f"- Still true at {e['last_seen'][:16].replace('T', ' ')}")
                lines += [f"- Outcome: {e.get('outcome') or 'still open'}", ""]
                continue
            if e["kind"] == "warning":
                lines += [f"## {e['detected'][:16].replace('T', ' ')} - warning: {e['name']}", "",
                          f"- {e['reason']}", f"- Progress then: {progress_text(e.get('progress'))}",
                          f"- Outcome: {e.get('outcome') or 'still running'}", ""]
                continue
            title = {"planned-shutdown": "planned shutdown", "half-run": "half run", "manual": "half run (found by hand)"}.get(e["kind"], e["kind"])
            lines += [f"## {e['detected'][:16].replace('T', ' ')} - {e['name']}: {title} [{e['state']}]", ""]
            run_s = f"started {fmt_t(st)}" if st else "start unknown"
            if sp:
                run_s += f", stopped about {fmt_t(sp)} (ran {fmt_dur(sp - st)})" if st else f", stopped about {fmt_t(sp)}"
            lines.append(f"- Run: {run_s}" + (f"; task '{e['task']}'" if e.get("task") else "") +
                         (f"; seen {e['repeats']} times, last {e['last_seen'][:16].replace('T', ' ')}" if e.get("repeats") else ""))
            lines.append(f"- Why it stopped: {e['reason']}" + (f" (Task Scheduler result {e['result']})" if e.get("result") else ""))
            prog = progress_text(e.get("progress"))
            if e.get("last_step"):
                prog = f"step {e['last_step']}; " + prog
            if e.get("steps_skipped"):
                prog += f"; skipped: {', '.join(e['steps_skipped'])}"
            lines.append(f"- How far it got: {prog}")
            hb = e.get("last_heartbeat") or {}
            if hb.get("t"):
                lines.append(f"- Last seen running: {hb['t'][:16].replace('T', ' ')}: {progress_text(hb.get('progress'))}")
            lines.append(f"- Resumable: {'yes' if e.get('resumable') else 'no'}: {job_info(e['job'])['how']}")
            if e.get("note"):
                lines.append(f"- Note: {e['note']}")
            for a in e.get("actions", []):
                lines.append(f"- {a['t'][:16].replace('T', ' ')}: {a['what']}")
            lines.append(f"- Outcome: {e.get('outcome') or 'not finished yet'}")
            lines.append("")
        return "\n".join(lines) + "\n"

    def render_now(self) -> str:
        req = runlog.stop_request(str(self.d), self.now)
        lines = [f"# Jobs now ({runlog.iso(self.now)[:16].replace('T', ' ')})", ""]
        lines.append(f"Planned-shutdown request: ACTIVE since {req.get('at')}, until {req.get('until')}: {req.get('reason')}"
                     if req else "Planned-shutdown request: none")
        if self.st.get("last_boot_reason"):
            b = self.st["last_boot_reason"]
            lines.append(f"Last boot {b['boot'][:16].replace('T', ' ')}: {b['why']}")
        lines += ["", "## Running"]
        for job, r in getattr(self, "running", {}).items():
            t = self.tasks.get(r.get("task") or "", {})
            s = r.get("started")
            bits = [f"started {fmt_t(s, self.now)} ({fmt_dur(self.now - s)} ago)" if s else "start unknown"]
            if t.get("limit") and t.get("last"):
                bits.append(f"time limit {fmt_dur(t['limit'])}, ends by {fmt_t(t['last'] + t['limit'], self.now)}")
            if r.get("deadline"):
                bits.append(f"stops itself by {fmt_t(parse_t(r['deadline']), self.now)}")
            if r.get("step"):
                bits.append(f"step: {r['step']}")
            lines.append(f"- **{job_info(job)['name']}**: " + "; ".join(bits))
            lines.append(f"  - {progress_text(self.st['hb'].get(job, {}).get('progress'))}")
        if not getattr(self, "running", {}):
            lines.append("- nothing")
        checks = getattr(self, "checks", None) or []
        cl = next((c for c in checks if c["key"] == "claude"), None)
        if cl:
            lines += ["", f"## Claude: {cl['text']}"]
            if not self.claude_state().get("available", True):
                lines.append("- Paused while it is unavailable: fact-checks and the weekly reel, the home page's "
                             "latest-stream summary, Spotlight/Receipts/Chat vs Hasan, the chat check, the DGG glossary "
                             "definitions. Everything else keeps running. AUTONOMY.md says what to do.")
        lines += ["", "## Always-on programs (keep_running)"]
        for dm in daemons_status(self.tasks):
            lines.append(f"- {dm['name']}: {'running' if dm['running'] else 'STOPPED'}"
                         + (f", program since {dm['program_since']}" if dm.get("program_since") else ""))
        rest = [c for c in checks if c["key"] != "claude"]
        if rest:
            lines += ["", "## Upkeep"]
            for c in rest:
                lines.append(f"- {c['label']}: {c['text']}" + (" **(warning)**" if c["warn"] else ""))
        open_ = [e for e in self.entries if e["state"] != "done" and e["kind"] != "warning"]
        lines += ["", f"## Open half runs: {len(open_)} (details in HALF-RUNS.md)"]
        for e in open_:
            last = e["actions"][-1]["what"] if e.get("actions") else ""
            lines.append(f"- {e['name']} (started {fmt_t(parse_t(e.get('started')), self.now)}): {e['state']}"
                         + (f": {last}" if last else ""))
        warn = [e for e in self.entries if e["kind"] == "warning" and e["state"] != "done"]
        for e in warn:
            lines.append(f"- warning, {e['name']}: {e['reason']}")
        for sub in sorted(self.d.glob("*/NOW.md")):
            lines += ["", f"Also: {sub.parent.name}/NOW.md (copied {fmt_t(sub.stat().st_mtime, self.now)})"]
        return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- commands
def _single_pass_lock(d: Path, wait: float = 0):
    """Only one watchdog pass at a time (the boot trigger and the 15-minute trigger can meet). `wait`: seconds to
    wait for the other pass to finish (notice waits; a watch pass just skips)."""
    import msvcrt
    d.mkdir(parents=True, exist_ok=True)
    f = open(d / "watchdog.lock", "a+")
    end = time.time() + wait
    while True:
        try:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            return f
        except OSError:
            if time.time() >= end:
                f.close()
                return None
            time.sleep(1)


def all_task_names() -> list[str]:
    return sorted({n for j in JOBS.values() for n in j["tasks"]})


def cmd_watch(a) -> int:
    d = Path(runlog.status_dir())
    lock = _single_pass_lock(d)
    if lock is None:
        print("another watchdog pass is running")
        return 0
    g = Guard()
    since = min(g.st.get("last_pass") or time.time() - 86400, g.st.get("boot") or time.time()) - 600
    tasks, events = query_windows(all_task_names(), since)
    before = {e.get("id") for e in g.entries}
    res = g.watch(tasks, events, boot_time())
    if a.mirror:
        mirror(d, a.mirror, a.mirror_name)
    # Dec 11 2026: phone push for new half runs, and a Healthchecks ping so a dead watchdog is noticed (win/alerts.py;
    # off unless <status folder>/alerts.json exists). Never allowed to break the pass.
    try:
        import alerts
        cfg = alerts.load(str(d))
        alerts.notify_new(cfg, before, g.entries)
        alerts.task_completions(cfg, str(d))         # every scheduled task (replaces the ledger pushes: no doubles)
        alerts.follow_pass(cfg, str(d))
        alerts.ping(cfg)
    except Exception as ex:
        print(f"alerts skipped: {ex}")
    print(f"pass done: {len(g.running)} running, {len(res['open'])} open half run(s)" +
          (f"; boot found: {g.st['last_boot_reason']['why']}" if res["booted"] else ""))
    return 0


def mirror(d: Path, host: str, name: str):
    """Copy NOW.md and HALF-RUNS.md to another machine's status folder (the PC -> the server), best effort."""
    base = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]
    files = [str(d / "NOW.md"), str(d / "HALF-RUNS.md")]
    r = subprocess.run(["scp", "-q", *base, *files, f"{host}:job-status/{name}/"], capture_output=True, timeout=120)
    if r.returncode != 0:
        subprocess.run(["ssh", *base, host, f"mkdir job-status\\{name}"], capture_output=True, timeout=60)
        subprocess.run(["scp", "-q", *base, *files, f"{host}:job-status/{name}/"], capture_output=True, timeout=120)


def cmd_status(a) -> int:
    d = Path(runlog.status_dir())
    for name in ("NOW.md",):
        p = d / name
        print(p.read_text(encoding="utf-8") if p.exists() else f"{p} does not exist yet (no watchdog pass)")
    return 0


def cmd_notice(a) -> int:
    d = Path(runlog.status_dir())
    d.mkdir(parents=True, exist_ok=True)
    stop = d / runlog.STOP
    if a.cancel:
        if stop.exists():
            stop.unlink()
        print("planned-shutdown request removed: jobs may start again (the watchdog resumes what stopped)")
        return 0
    now = time.time()
    tasks, events = query_windows(all_task_names(), now - 600)
    existing = runlog.stop_request(str(d), now)
    reason = a.reason
    if a.from_event:                         # the "Job shutdown snapshot" task: Windows is already going down
        planned = [e for e in events if e["id"] == 1074 and (e["t"] or 0) >= now - 600]
        if not planned:                      # started by hand (no shutdown under way): only show what it would record
            a.dry_run = True
        reason = describe_shutdown(planned, None) if planned else "Windows shutdown/restart (Event 1074)"
        if existing and existing.get("reason") not in reason:
            reason = f"{existing.get('reason')}; then {reason}"
    if not reason:
        sys.exit('give --reason "..." (what the shutdown or restart is for)')
    if a.dry_run:
        g = Guard(now=now)
        g.tasks = tasks
        g.heartbeats()                       # reads the progress files; nothing is saved
        lines = [f"# Snapshot dry run {runlog.iso(now)} (nothing requested, nothing logged): {reason}", ""]
        for job, r in g.running.items():
            lines.append(f"- {job_info(job)['name']}: started {fmt_t(r.get('started'), now)}"
                         + (f", step {r['step']}" if r.get("step") else "")
                         + f"\n    {progress_text(g.st['hb'][job]['progress'])}")
        for dm in daemons_status(tasks):
            lines.append(f"- always-on {dm['name']}: {'running' if dm['running'] else 'STOPPED'}")
        text = "\n".join(lines) + "\n"
        (d / "snapshot-dry-run.md").write_text(text, encoding="utf-8")
        print(text + f"\n(also in {d / 'snapshot-dry-run.md'})")
        return 0
    until = now + a.hold * 60
    req = {"reason": reason, "at": runlog.iso(now), "until": runlog.iso(until), "until_ts": until,
           "by": "event 1074" if a.from_event else "runguard.py notice"}
    tmp = stop.with_suffix(".tmp")
    tmp.write_text(json.dumps(req, indent=1), encoding="utf-8")
    os.replace(tmp, stop)
    lock = _single_pass_lock(d, wait=5 if a.from_event else 60)
    g = Guard(now=now)
    snaps = g.snapshot(tasks, reason)
    print(f"Planned-shutdown request written ({stop}); it lapses at {fmt_t(until, now)} unless the machine restarts "
          "first (then the first watchdog pass after the boot removes it). Cancel: runguard.py notice --cancel")
    print("Wrapped jobs (win/hub.py, run_job.py, reddit_weekly_pc.py, every Arctic Shift pull) start nothing new and "
          "stop at their next safe point; the others are snapshotted here and resumed after the boot.")
    print(f"\nRunning now ({len(snaps)}):")
    for e in snaps:
        print(f"- {e['name']}: started {fmt_t(parse_t(e.get('started')), now)}"
              + (f", step {e['last_step']}" if e.get("last_step") else "") + f"\n    {progress_text(e['progress'])}")
    for dm in g.st["last_snapshot"]["daemons"]:
        print(f"- always-on {dm['name']}: {'running' if dm['running'] else 'STOPPED'} (keep_running starts it at boot)")
    if a.wait:
        print(f"\nwaiting up to {a.wait} s for the wrapped jobs to stop...")
        end = time.time() + a.wait
        while True:
            left = [o for o in g.st["open"].values() if runlog.same_process(o.get("pid") or 0, o.get("created"))]
            if not left or time.time() >= end:
                break
            time.sleep(10)
            g.now = time.time()
            g.ledger_pass(g.st.get("boot", 0), False)    # their end events: "stopped itself at a safe point"
        print("every wrapped job has stopped" if not left else
              "still running (they will be cut by the shutdown and resumed after it): "
              + ", ".join(sorted({job_info(o['job'])['name'] for o in left})))
        g.save()
    if lock:
        lock.close()
    print(f"\nLog: {d / 'HALF-RUNS.md'}\nNow: {d / 'NOW.md'}")
    return 0


def cmd_record(a) -> int:
    lock = _single_pass_lock(Path(runlog.status_dir()), wait=60)     # not in the middle of a watchdog pass
    g = Guard()
    started = parse_t(a.started.replace(" ", "T")) if a.started else None
    stopped = parse_t(a.stopped.replace(" ", "T")) if a.stopped else None
    e = g.upsert(a.job, started, a.reason, kind="manual", task=a.task, stopped=runlog.iso(stopped) if stopped else None,
                 extra={"note": a.note})
    if a.outcome:
        e["state"], e["outcome"] = "done", a.outcome
    g.save()
    if lock:
        lock.close()
    print(f"recorded {e['id']} ({e['state']})")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("watch")
    w.add_argument("--mirror", help="also copy NOW.md and HALF-RUNS.md to HOST:job-status/NAME/ (ssh alias)")
    w.add_argument("--mirror-name", default="pc")
    sub.add_parser("status")
    n = sub.add_parser("notice")
    n.add_argument("--reason")
    n.add_argument("--hold", type=float, default=120, help="minutes the request stays active (default 120)")
    n.add_argument("--wait", type=int, default=0, help="seconds to wait for the wrapped jobs to stop")
    n.add_argument("--cancel", action="store_true")
    n.add_argument("--from-event", action="store_true")
    n.add_argument("--dry-run", action="store_true", help="only print the snapshot: no request, nothing logged")
    r = sub.add_parser("record")
    r.add_argument("--job", required=True)
    r.add_argument("--task")
    r.add_argument("--started")
    r.add_argument("--stopped")
    r.add_argument("--reason", required=True)
    r.add_argument("--note")
    r.add_argument("--outcome", help="if given, the entry is closed with this outcome")
    a = ap.parse_args()
    return {"watch": cmd_watch, "status": cmd_status, "notice": cmd_notice, "record": cmd_record}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
