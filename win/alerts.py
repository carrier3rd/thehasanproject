"""Push alerts for the job watchdog (added Dec 11 2026; owner: "got ntfy. yes to healthchecks").

Why: the watchdog wrote HALF-RUNS.md and NOW.md, but nobody heard about a half run unless they looked, and nothing
noticed when the watchdog itself stopped (PC off, asleep, task broken). Comparison with other tools:
~/.claude/skills/watchdog/reference/prior-art.md.

Two things, both optional and both off until the settings file exists:
  - ntfy: one phone push per NEW half run or near-limit warning found by a watch pass (not for planned-shutdown
    snapshots, not for repeats folded into an existing entry). At most MAX_PER_PASS per pass, then one summary.
  - Healthchecks: a success ping at the end of every watch pass. If pings stop, Healthchecks alerts (set its own ntfy
    integration to the same topic, so that alert reaches the phone too).

Settings: <status folder>/alerts.json (runlog.status_dir(), outside git), e.g.
  {"machine": "pc", "ntfy_url": "https://ntfy.sh/<long random topic>", "hc_ping_url": "https://hc-ping.com/<uuid>"}
Either URL may be missing. The file is private: the topic and the ping URL are the only "keys" these services have.

Progress and completion (added Dec 11 2026, owner: "notifications of incremental progress and job completion"):
  - Long ledger runs: every run in runs.jsonl that ends after running LONG_S or more gets a push (done / stopped
    early / failed). Short runs (site builds every 15 min) stay quiet; their failures are the watchdog's business.
  - Followed jobs (one-offs not under run_job.py): <status folder>/follow/<name>.json, made with `follow`. Each pass:
    a done or fail pattern in the status file, or the job's pid gone, pushes the end once and retires the file;
    otherwise a quiet progress push (last line of the status file) every `every` minutes, and one "stalled?" push
    when the file has not changed for `stall` minutes.

Every scheduled task (added Dec 11 2026, owner: "push notifications for any scheduled tasks that complete"):
  - each pass reads every Task Scheduler task in the root folder (vendor tasks left out: OURS below) and compares its
    last run time with the last pass. A run that has finished since gets a push: done (result 0), "killed at its time
    limit" (267014) or failed (any other result). A task still running is reported at the pass after it ends.
  - FREQUENT tasks (repeating more often than every 2 h, or kept alive at logon/boot) push only when they fail, or
    when a pass saw them still running (a run long enough to have done real work, e.g. VOD after-stream transcribing
    a stream), so the 15-minute site builds and quick checks do not send ~300 pushes a day.
  - a task name never seen before gets one "new scheduled task" push (so it can be put on the calendar).
  The first pass only records what exists (no backlog of pushes).

Commands:
  python win/alerts.py follow NAME STATUS_FILE [--done REGEX] [--fail REGEX] [--pid N] [--every MIN] [--stall MIN]
  python win/alerts.py follows                  list followed jobs
  python win/alerts.py init --machine pc        make the file with a new random ntfy topic (prints the topic: the
                                                owner subscribes to it in the app)
  python win/alerts.py set-hc                   read a Healthchecks ping URL from the clipboard into the file, without
                                                printing it (so it never has to be pasted anywhere)
  python win/alerts.py test                     send one test push and one ping
Network failures are swallowed: an alert problem must never break a watchdog pass.
"""
import json
import os
import secrets
import subprocess
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import runlog  # noqa: E402

MAX_PER_PASS = 5
TIMEOUT = 10
QUIET_KINDS = ("planned-shutdown",)


def settings_path(d: str | None = None) -> Path:
    return Path(d or runlog.status_dir()) / "alerts.json"


def load(d: str | None = None) -> dict:
    try:
        return json.loads(settings_path(d).read_text(encoding="utf-8-sig"))
    except Exception:
        return {}


def save(cfg: dict, d: str | None = None) -> None:
    p = settings_path(d)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def _post(url: str, body: str, headers: dict | None = None, opener=None) -> bool:
    try:
        req = urllib.request.Request(url, data=body.encode("utf-8"), headers=headers or {}, method="POST")
        (opener or urllib.request.urlopen)(req, timeout=TIMEOUT).close()
        return True
    except Exception:
        return False


def push(cfg: dict, title: str, body: str, priority: str = "default", tags: str = "", opener=None) -> bool:
    url = cfg.get("ntfy_url")
    if not url:
        return False
    # Header values must be latin-1; titles here are plain ASCII job names, but be safe.
    h = {"Title": title.encode("ascii", "replace").decode(), "Priority": priority}
    if tags:
        h["Tags"] = tags
    return _post(url, body[:900], h, opener)


def ping(cfg: dict, opener=None) -> bool:
    url = cfg.get("hc_ping_url")
    return bool(url) and _post(url, "", None, opener)


def describe(e: dict) -> tuple[str, str, str]:
    """(title, body, priority) for one watchdog entry. Only the job name, kind, reason and what happens next: no file
    contents."""
    kind = e.get("kind", "half-run")
    warn = kind == "warning"
    title = f"{'Near limit' if warn else 'Half run'}: {e.get('name') or e.get('job')}"
    nxt = "the watchdog may restart it (resumable)" if e.get("resumable") else "needs a person (not resumable)"
    body = f"{e.get('reason') or kind}\nstarted {e.get('started') or '?'}\n{'' if warn else nxt}".strip()
    return title, body[:400], "default" if warn else "high"


def notify_new(cfg: dict, before_ids: set, entries: list, opener=None) -> int:
    """Push the entries a pass added. Returns how many pushes were sent."""
    new = [e for e in entries if e.get("id") not in before_ids and e.get("kind") not in QUIET_KINDS]
    if not new or not cfg.get("ntfy_url"):
        return 0
    m = cfg.get("machine", "?")
    sent = 0
    for e in new[:MAX_PER_PASS]:
        title, body, pr = describe(e)
        sent += push(cfg, f"[{m}] {title}", body, pr, "warning", opener)
    if len(new) > MAX_PER_PASS:
        sent += push(cfg, f"[{m}] {len(new) - MAX_PER_PASS} more", "See HALF-RUNS.md on that machine.", "high",
                     "warning", opener)
    return sent


LONG_S = 30 * 60
STATE = "alerts_state.json"


def _state(d: Path) -> dict:
    try:
        return json.loads((d / STATE).read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_json(p: Path, data) -> None:
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def ledger_completions(cfg: dict, d: str, opener=None) -> int:
    """Push the ends of long runs written to runs.jsonl since the last pass. The first call only marks the place."""
    d = Path(d)
    led = d / "runs.jsonl"
    st = _state(d)
    try:
        size = led.stat().st_size
    except OSError:
        return 0
    off = st.get("ledger_offset")
    if off is None or off > size:                  # first pass, or the ledger was rotated: start from here
        st["ledger_offset"] = size
        _save_json(d / STATE, st)
        return 0
    sent = 0
    m = cfg.get("machine", "?")
    with open(led, "rb") as f:
        f.seek(off)
        chunk = f.read()
    cut = chunk.rfind(b"\n") + 1                   # whole lines only
    for line in chunk[:cut].splitlines():
        try:
            ev = json.loads(line)
        except Exception:
            continue
        if ev.get("ev") != "end" or (ev.get("seconds") or 0) < LONG_S:
            continue
        mins = int(ev["seconds"] // 60)
        dur = f"{mins // 60} h {mins % 60} min" if mins >= 60 else f"{mins} min"
        if ev.get("stopped"):
            title, pr, body = f"Stopped early: {ev.get('job')}", "default", f"after {dur}: {ev['stopped']}"
        elif ev.get("rc"):
            title, pr, body = f"Failed: {ev.get('job')}", "high", f"exit {ev['rc']} after {dur}"
        else:
            title, pr, body = f"Done: {ev.get('job')}", "default", f"finished in {dur}"
        sent += push(cfg, f"[{m}] {title}", body, pr, "", opener)
    st["ledger_offset"] = off + cut
    _save_json(d / STATE, st)
    return sent


def _pid_alive(pid: int) -> bool:
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes
    h = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
    if not h:
        return False
    code = ctypes.c_ulong()
    ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
    ctypes.windll.kernel32.CloseHandle(h)
    return code.value == 259


def _last_line(path: str) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 8192))
            lines = [l.strip() for l in f.read().decode("utf-8", "replace").splitlines() if l.strip()]
        return lines[-1][:300] if lines else ""
    except OSError:
        return ""


def _tail_text(path: str) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 8192))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def follow_pass(cfg: dict, d: str, now: float | None = None, alive=_pid_alive, opener=None) -> int:
    import re
    import time as _t
    now = now or _t.time()
    fd = Path(d) / "follow"
    if not fd.is_dir():
        return 0
    m = cfg.get("machine", "?")
    sent = 0
    for p in sorted(fd.glob("*.json")):
        try:
            j = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        name, sf = j["name"], j["status_file"]
        text = _tail_text(sf)
        last = _last_line(sf)
        try:
            mtime = os.path.getmtime(sf)
        except OSError:
            mtime = None
        end = None
        if j.get("fail") and re.search(j["fail"], text):
            end = ("Failed", "high")
        elif j.get("done") and re.search(j["done"], text):
            end = ("Done", "default")
        elif j.get("pid") and not alive(int(j["pid"])):
            end = ("Ended (process gone, no done line)", "high")
        if end:
            sent += push(cfg, f"[{m}] {end[0]}: {name}", last or "(status file empty)", end[1], "", opener)
            os.replace(p, p.with_suffix(".ended"))
            continue
        if mtime and now - mtime >= j.get("stall", 90) * 60 and not j.get("stall_sent"):
            sent += push(cfg, f"[{m}] Stalled? {name}", f"status unchanged for {int((now - mtime) / 60)} min\n{last}",
                         "default", "", opener)
            j["stall_sent"] = True
        elif mtime and now - mtime < j.get("stall", 90) * 60:
            j["stall_sent"] = False
        if now - j.get("last_push", 0) >= j.get("every", 120) * 60:
            sent += push(cfg, f"[{m}] Progress: {name}", last or "(no status yet)", "low", "", opener)
            j["last_push"] = now
        _save_json(p, j)
    return sent


FREQUENT_MIN = 120
TASK_PS = r"""
$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$out = @()
foreach ($t in (Get-ScheduledTask -TaskPath '\')) {
  $a = $t.Actions | Select-Object -First 1
  $act = ([string]$a.Execute + ' ' + [string]$a.Arguments + ' ' + [string]$a.WorkingDirectory)
  $i = $t | Get-ScheduledTaskInfo
  $rep = 99999; $keep = $false
  foreach ($g in $t.Triggers) {
    $c = $g.CimClass.CimClassName
    if ($c -match 'Logon|Boot') { $keep = $true }
    if ($g.Repetition.Interval) { $m = [Xml.XmlConvert]::ToTimeSpan($g.Repetition.Interval).TotalMinutes; if ($m -lt $rep) { $rep = $m } }
  }
  $last = if ($i.LastRunTime -and $i.LastRunTime.Year -gt 2000) { $i.LastRunTime.ToString('yyyy-MM-ddTHH:mm:ss') } else { $null }
  $out += [pscustomobject]@{ name = $t.TaskName; state = [string]$t.State; last = $last; result = $i.LastTaskResult;
    rep = $rep; keep = $keep; act = $act }
}
$out | ConvertTo-Json -Depth 3 -Compress
"""
# Our tasks: the action runs something under a user folder, and it is not a browser/vendor helper.
NOT_OURS = ("\\Google\\", "\\Microsoft\\", "OneDrive", "\\HP\\", "HPPrint", "Warranty")
RESULT_TEXT = {0: "done", 267014: "killed at its time limit", 1: "failed (exit 1)", 2147946720: "refused to start",
               2147750687: "skipped: still running from before"}


def query_tasks() -> list[dict]:
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", TASK_PS], capture_output=True,
                       text=True, encoding="utf-8", timeout=120)
    data = json.loads(r.stdout or "[]")
    return data if isinstance(data, list) else [data]


def ours(t: dict) -> bool:
    act = t.get("act") or ""
    return ("\\Users\\" in act or "/Users/" in act) and not any(x in act for x in NOT_OURS)


def task_completions(cfg: dict, d: str, tasks: list[dict] | None = None, opener=None) -> int:
    d = Path(d)
    st = _state(d)
    tasks = [t for t in (query_tasks() if tasks is None else tasks) if ours(t)]
    seen = st.get("tasks")
    first = seen is None
    seen = seen or {}
    m = cfg.get("machine", "?")
    sent = 0
    for t in tasks:
        name, last = t["name"], t.get("last")
        prev = seen.get(name)
        if prev is None:
            seen[name] = {"last": last}
            if not first:
                sent += push(cfg, f"[{m}] New scheduled task: {name}",
                             "Not on the calendar yet: ask Claude to add it (and describe it).", "default", "", opener)
            continue
        if t.get("state") == "Running":
            prev["long"] = True                         # seen running at a pass: this run did real work
            continue                                   # report when it ends
        if not last or last == prev.get("last"):
            continue                                   # no new run
        long_run = prev.get("long", False)
        seen[name] = {"last": last}
        res = t.get("result")
        if res in (267009, 267011):                     # running / never run
            continue
        frequent = t.get("keep") or (t.get("rep") or 99999) < FREQUENT_MIN
        ok = res == 0
        if frequent and ok and not long_run:            # a quick check that found nothing to do
            continue
        what = RESULT_TEXT.get(res, f"failed (result {res})")
        title = f"{'Done' if ok else 'Failed'}: {name}"
        sent += push(cfg, f"[{m}] {title}", f"{what}; run started {last.replace('T', ' ')}",
                     "default" if ok else "high", "", opener)
    st["tasks"] = seen
    _save_json(d / STATE, st)
    return sent


def _main(argv) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    cfg = load()
    if argv[0] == "init":
        machine = argv[argv.index("--machine") + 1] if "--machine" in argv else cfg.get("machine", "pc")
        cfg["machine"] = machine
        if not cfg.get("ntfy_url"):
            cfg["ntfy_url"] = "https://ntfy.sh/jobwatch-" + secrets.token_urlsafe(18).replace("_", "x").replace("-", "y")
        save(cfg)
        print(f"settings: {settings_path()}\nntfy topic: {cfg['ntfy_url'].rsplit('/', 1)[1]}")
        return 0
    if argv[0] == "set-hc":
        r = subprocess.run(["powershell", "-NoProfile", "-Command", "Get-Clipboard"], capture_output=True, text=True)
        url = r.stdout.strip()
        if not url.startswith("https://hc-ping.com/") and not url.startswith("https://healthchecks.io/"):
            print("the clipboard does not hold a Healthchecks ping URL (it should start https://hc-ping.com/)")
            return 1
        cfg["hc_ping_url"] = url
        save(cfg)
        print(f"saved to {settings_path()} (not printed); a ping now: {'ok' if ping(cfg) else 'FAILED'}")
        return 0
    if argv[0] == "follow" and len(argv) >= 3:
        import time as _t

        def opt(k, default=None, cast=str):
            return cast(argv[argv.index(k) + 1]) if k in argv else default
        j = {"name": argv[1], "status_file": os.path.abspath(argv[2]), "done": opt("--done"), "fail": opt("--fail"),
             "pid": opt("--pid", None, int), "every": opt("--every", 120, int), "stall": opt("--stall", 90, int),
             "last_push": _t.time()}
        fd = Path(runlog.status_dir()) / "follow"
        fd.mkdir(parents=True, exist_ok=True)
        _save_json(fd / f"{argv[1]}.json", j)
        push(cfg, f"[{cfg.get('machine', '?')}] Following: {argv[1]}",
             f"progress every {j['every']} min, stall after {j['stall']} min\n{_last_line(j['status_file'])}", "low")
        print(f"following {argv[1]}: {fd / (argv[1] + '.json')}")
        return 0
    if argv[0] == "follows":
        fd = Path(runlog.status_dir()) / "follow"
        for p in sorted(fd.glob("*.json")) if fd.is_dir() else []:
            j = json.loads(p.read_text(encoding="utf-8"))
            print(f"{j['name']}: {j['status_file']} (every {j['every']} min)")
        return 0
    if argv[0] == "test":
        print("push:", "ok" if push(cfg, f"[{cfg.get('machine', '?')}] Watchdog alerts work",
                                    "Test from win/alerts.py. Half runs will arrive like this.", "default", "white_check_mark")
              else "not sent (no ntfy_url or network error)")
        print("ping:", "ok" if ping(cfg) else "not sent (no hc_ping_url or network error)")
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
