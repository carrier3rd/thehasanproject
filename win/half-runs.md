# Half runs: the job watchdog

Added 2026-11-28. A one-off Reddit pull ("VOD reddit comments backfill (one-off)") was ended by its 8-hour Task
Scheduler time limit part-way through a file (task result 267014), and nobody noticed for a day. Nothing was lost (the
pull resumes), but nothing told anyone either. Now every long job is recorded run by run, a watchdog finds the runs
that were cut, writes them down, and resumes the ones that can be resumed. Before a planned shutdown or restart, one
command asks the jobs to stop at a safe point and snapshots how far each one got.

## The pieces

| File | What it does |
|---|---|
| `win/runlog.py` | The run ledger. Wrappers write a start event, one event per step and an end event (exit code, and why it stopped early if it did) to `runs.jsonl`. It also reads the planned-shutdown request. The same file is in the socialscope private repo (`ops/pc/runlog.py`). |
| `win/runguard.py` | The watchdog (`watch`), the planned-shutdown command (`notice`), `status`, and `record` for adding a half run found by hand. The job list (`JOBS`) is at the top. |
| `win/watchdog.ps1` | Registers the two tasks below. `-Server` on the server; on the GPU PC `-Mirror <ssh alias of the server>`. |
| `win/hub.py` | VOD jobs: ledger, a time budget per command, and the stop check between steps. |
| socialscope `ops/pc/run_job.py`, `ops/reddit_weekly_pc.py` | socialscope jobs: the same hooks. |
| socialscope `socialscope/arctic.py` | Every Arctic Shift pull checks `stop_reason()` between pages: the wrapper's time budget (`RUNGUARD_DEADLINE`) or a planned-shutdown request. |

Tasks:

- **Job watchdog**: `runguard.py watch` every 15 minutes (:03, :18, :33, :48) and 2 minutes after boot (on the PC: after
  logon). One pass takes a few seconds.
- **Job shutdown snapshot**: `runguard.py notice --from-event`, triggered by Windows Event 1074 (System log, User32: a
  planned shutdown or restart, including Windows Update restarts). This is best effort, because Windows may end it
  before it finishes. The reliable path is running `notice` yourself before a restart. Started by hand when no 1074
  event has happened in the last 10 minutes, it only prints a dry run.

## Where to look

Everything is in the status folder, `job-status` in the home folder of the user that runs the jobs (or
`%RUNGUARD_DIR%`). Nothing is in git.

- **`HALF-RUNS.md`** is the log, newest entry first. Each entry gives:
  - the job and the task;
  - when it started and about when it stopped;
  - how far it got: the step it was on, the newest file it was writing and its size, its status JSON, the last log
    lines, and the last heartbeat before it stopped;
  - why it stopped;
  - whether it is resumable and what that means for this job;
  - what the watchdog did about it;
  - the outcome. "resume finished" means the restarted run ended OK. "the run that continued it stopped too" means
    there is a newer entry for the same job.
- **`NOW.md`**: what is running right now and how far each job has got, the always-on programs, the open half runs,
  any warnings, and the planned-shutdown request if there is one. The GPU PC's copy is in `pc/NOW.md` and
  `pc/HALF-RUNS.md`.
- `runs.jsonl` (the ledger), `heartbeats.jsonl` (each running job's progress at every pass), `halfruns.json` (the
  log's data) and `state.json` (the watchdog's memory: tasks seen, restarts per day).
- `python win/runguard.py status` prints `NOW.md`.

Entry states: **open** (just found), **waiting** (back-off, outside its window, or a planned shutdown is pending),
**resuming** (the watchdog restarted it), **scheduled** (its next scheduled run continues it), **flagged** (needs a
look), **snapshot** (taken before a planned shutdown) and **done** (see the outcome).

## What counts as a half run

1. A ledger run that started but never recorded an end, and whose process is gone. The pid is checked together with
   its creation time, so a reused pid can't hide a dead run.
2. A Task Scheduler result that means killed or failed:
   - 267014: ended by its time limit, or by End task;
   - any other nonzero exit code;
   - a task that was seen running and then ended without a result.
   Results that only mean "not run" are ignored: 267011 (never ran), and the "already running" refusals of the
   always-on tasks.
3. A shutdown or restart that cut a run. The first pass after a boot reads the System log:
   - 41 or 6008: unexpected (power loss, a crash, a hard reset);
   - 1074: planned (which process, for example Windows Update);
   - a request written by `notice`.
4. Not a half run but a **warning**: a run close to its time limit, meaning 30 minutes or 10% of the limit, whichever
   is more, and at most a quarter of the limit. For example: 48 minutes before an 8 h limit, 2 hours before a 20 h
   limit, 15 minutes before a 1 h limit. Limits under an hour are not watched. The warning says whether the job will stop itself in time (wrapped jobs with
   a budget) or will be killed and then resumed.

The first pass after the watchdog is installed only records what it sees, so older results are not reported.

## What it does about one

A half run is restarted with its own scheduled task (`schtasks /Run`) only if every one of these holds:

- the job is resumable, and allowed to restart automatically (`auto`);
- no run of it is going now;
- no planned shutdown is pending;
- no scheduled run of it is due within 2 hours;
- it is inside its restart window, if it has one;
- it is the same day, for jobs whose date range depends on the day;
- it has been restarted fewer than **3 times today**, with a **back-off of 0, 30 and 120 minutes** between restarts.

Otherwise the job is left to its next scheduled run, or flagged. A restart only continues work: every job below
either appends to what it has or redoes only what is missing. Frequent jobs (every 10 to 60 minutes) are never
restarted, and their repeated failures are folded into one entry ("seen N times").

## The jobs

| Job (task) | Resumable? What a rerun does | Watchdog restarts it? |
|---|---|---|
| VOD hub publish (hourly) | Yes. download.py continues `.part` files; build_db reloads what is missing; publish.py changes `public.db` in one transaction (only the videos that changed), so a cut run leaves the previous publish; the backup runs when it is due. | No: the next hourly run |
| VOD publish full (daily 07:20) | Yes. It builds `public.tmp.db` from scratch and swaps it in as its last step; a cut run leaves `public.db` as it was and a rerun starts over. It shares one lock with the hourly publish, so the two wait for each other. | Yes, between 07:00 and 13:00 only; later, the next morning |
| VOD reel (hourly) | Yes. Every claude -p result is cached per window and claim. | No: the next hourly run |
| VOD reel backfill (daily 11:30) | Yes, from the same cache. | Yes |
| VOD features (daily 02:30) | Yes. It rebuilds derived feature files (not research data). | Yes |
| VOD chatflags (daily 01:30) | Yes. Cached per message window. | Yes |
| VOD reddit pull (weekly) and the one-off comments backfill | Yes. Each Arctic Shift page is appended to the week's `.jsonl`, which is zipped when complete. A rerun drops a half-written last line and continues after the newest record. Through hub.py it stops itself 20 minutes before its time limit. | Yes, through "VOD reddit pull" (the same work, wrapped, with the budget) |
| VOD reddit daily (the week so far, 01:45) | Yes. The same `.jsonl` resume as the weekly pull; a new day starts from the previous daily file. | Yes, the same day only (the next day pulls a longer range anyway) |
| VOD update (every 10 min) | Yes. | No: the next run |
| socialscope bsky histories (daily 01:00) | Yes. Each account's file is written whole, so only the accounts in flight are lost; the queue continues. | No: the next night. Its owner-approved window is 01:00 to 07:00. |
| socialscope reddit weekly (Thursdays) | Yes, the same Arctic Shift resume. It also resumes unfinished earlier weeks. It stops itself 20 minutes before its 20 h limit. | Yes |
| socialscope botfinds weekly (Mondays) | Yes, the same day only: its date range ends today. | Yes, the same day; otherwise flagged |
| socialscope glossary definitions (daily) | Yes. New definitions are merged in; kept entries are unchanged. | Yes |
| socialscope bsky normalize (daily 04:30) | It rebuilds its derived tables, so a rerun rewrites them. | No: the next night |
| socialscope dgg site / site / dgg glossary | Yes (every 15 to 60 minutes). | No: the next run |
| VOD night transcription (GPU PC) | Yes. A VOD cut part-way is transcribed again from its start; finished ones are kept. | Yes, between 00:00 and 05:30 only, with "VOD transcription run now" |
| VOD older chat (GPU PC, 07:15 and 14:15) | Yes. Day logs are written .part then renamed, each video's sync is one appended line, chat bundles are sha256-checked and never replace a file; a rerun skips what is done. | Yes, between 06:30 and 22:30 only (never during night transcription) |
| VOD yt-dlp update (GPU PC, daily 18:30, updates weekly) | Yes. It starts over; a failed update is rolled back by the script itself. | No: flagged if it fails |
| Update manga reading list (GPU PC) | Not checked. | No: flagged |

Any other task whose name starts with "VOD " or "socialscope " is watched too. It is flagged when it fails, never
restarted. The always-on programs (web, admin, chat-logger, cloudflared, bsky-recorder, dgg-live) are kept alive by
keep_running. They appear in `NOW.md` and in shutdown snapshots, but they are not half runs.

## Before a planned shutdown or restart

```
python win\runguard.py notice --reason "Windows update" --wait 300
```

This:

1. writes `stop-request.json` (it lapses after `--hold` minutes, 120 by default). While it is active, the wrapped jobs
   (hub.py, run_job.py, reddit_weekly_pc.py) start nothing new and stop at their next safe point: between steps, or
   between Arctic Shift pages. A job that stops this way records "stopped itself at a safe point".
2. takes a snapshot of every running job (its progress, the step it is on, its files, its last log lines) and of the
   always-on programs, and writes it into the log as a "planned shutdown" entry, one per run.
3. with `--wait N`, waits up to N seconds for the wrapped jobs to stop, then says which are still running. The others
   (the one-off task, transcription, bsky histories, normalize) can't stop on request. They are cut by the restart and
   resumed after it.

Then restart. The first watchdog pass after the boot:

- removes the request;
- reads the System log to name the restart;
- turns each snapshot entry into a half run;
- resumes the resumable ones under the rules above. Jobs that are due anyway start by themselves, because every task
  has "run as soon as possible after a missed start".

If the restart is off: `python win\runguard.py notice --cancel`.

## Resuming by hand

Start the job's own task: `Start-ScheduledTask -TaskName "<task>"`, or `schtasks /Run /TN "<task>"`. The table above
says which task. Only start bsky histories and transcription inside their night windows. Then:

```
python win\runguard.py record --job hub-reddit --started "2026-11-27 01:04" --reason "..." --note "..." [--outcome "..."]
```

`record` adds a half run you found yourself; with `--outcome` the entry is closed. The job keys are the keys of
`JOBS` in `win/runguard.py`.

## When Claude is unavailable (added 2026-11-28)

The Claude steps (fact-checks and the reel, `latest.py`, features, the chat check, report tags, and the DGG glossary
definitions in dgg-chat-site) share one state file, `claude.json` in the status folder (`pipeline/claude_gate.py`;
dgg-chat-site has a copy at `site/claude_gate.py`). A call that fails because the login is out of usage, logged
out, the CLI is missing, or Anthropic has an outage writes "unavailable since ...". While that holds:

- every Claude step skips its Claude work with one log line and exits 0, and the rest of its job still runs (the
  features job still publishes its free parts; the hourly hub run still downloads, builds, publishes and backs up);
- once an hour (30 minutes after an outage) one step is let through to try again; the first success clears the state;
- nothing is cached as a failed attempt, so no fact-check is dropped for having "failed twice" during an outage;
- the watchdog does not restart the Claude jobs (`claude=True` in `JOBS`): their next scheduled run tries again;
- `NOW.md` shows a "Claude:" line, and after 6 hours a warning is opened in `HALF-RUNS.md`;
- `/api/status` marks the Claude-written sections "Pending" (never the error text), and the landing page says the
  newest stream's fact-checks are pending instead of "within a few hours".

`python pipeline/claude_gate.py` prints the state; `python pipeline/claude_gate.py clear` forgets it (the next Claude
step then tries at once, for example right after logging in again).

## Upkeep checks (added 2026-11-28)

Every pass also runs `win/upkeep.py`. Its results are the "Upkeep" list in `NOW.md`; a problem opens an "upkeep
warning" entry in `HALF-RUNS.md`, closed by itself when it is gone:

| Check | Warns when |
|---|---|
| Disk (each drive the jobs write to) | under 15% or 30 GB free, or full within 21 days at the last 7 days' growth (shown as "full in about N days") |
| Backup | no good backup for 2 days (`logs/backup-status.json`) |
| Claude | unavailable for 6 hours |
| Tailscale key | this machine's key expires within 30 days (read once a day) |
| yt-dlp | the weekly update was rolled back (`win/ytdlp_update.py`, state in `ytdlp-update.json`) |

It also keeps the job logs bounded: `~/socialscope_data/*.out|*.log`, `logs/*.log` here and `~/vod-archive/logs/*.log`
move to `NAME.1` past 20 MB (one old copy kept); dated `logs/hub-YYYY-MM-DD.log` files are deleted after 120 days.
The always-on programs' logs rotate themselves at a restart once over 50 MB (`keep_running.py`).

## Adding a job

1. Add an entry to `JOBS` in `win/runguard.py`, with its tasks, whether it is resumable, whether it may be restarted
   automatically, any window, and its probes (log, status JSON, newest file, file count).
2. If it runs through a wrapper, give it a ledger name and a budget: 20 minutes under the task's time limit
   (`RUNGUARD` in hub.py, `LEDGER` in run_job.py).
3. Add a row to the table above.
4. Run `python -m pytest tests/test_runguard.py`. It checks that hub.py's budgets stay under `tasks.ps1`'s limits.
