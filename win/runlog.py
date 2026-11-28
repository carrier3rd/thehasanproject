"""Run ledger for long scheduled jobs: the start, steps and end of every run, and the planned-shutdown stop request.

Written 2026-11-28, after a one-off Reddit pull was ended by its Task Scheduler time limit part-way through a file
and nobody noticed for a day. win/runguard.py (the watchdog) reads what this writes; see win/half-runs.md.

The same file is in socialscope-private/ops/pc/runlog.py (keep them identical). Standard library only, and nothing
here raises: a ledger problem must never stop a job.

Status folder: %RUNGUARD_DIR%, or job-status in the home folder.
  runs.jsonl          one JSON line per event: start, step, end, skip. Appended under a lock (runs.jsonl.lock).
  stop-request.json   written by `runguard.py notice` before a planned shutdown or restart, removed at boot. While it
                      is active, wrapped jobs start nothing new and stop at their next safe point.

Use in a wrapper:
    run = Run("hub-reddit", budget_minutes=340).start()
    if run.blocked():                         # a planned shutdown is pending: don't start
        ...
    run.step("pipeline/reddit_pull.py")       # before each step
    reason = run.should_stop()                # between steps: planned shutdown, or the time budget is used up
    env = {**os.environ, **run.child_env()}   # children can check the same (socialscope.arctic does, per page)
    run.end(rc, stopped=reason, skipped=[...])
"""
import contextlib
import datetime as dt
import json
import os
import sys
import time

EVENTS = "runs.jsonl"
STOP = "stop-request.json"


def status_dir() -> str:
    return os.environ.get("RUNGUARD_DIR") or os.path.join(os.path.expanduser("~"), "job-status")


def iso(t: float | None = None) -> str:
    return dt.datetime.fromtimestamp(time.time() if t is None else t).isoformat(timespec="seconds")


@contextlib.contextmanager
def locked(path: str, wait: float = 10.0):
    """Hold an exclusive lock on path + '.lock' (other writers wait up to `wait` seconds, then go ahead)."""
    f = open(path + ".lock", "a+")
    got = False
    try:
        end = time.time() + wait
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                got = True
                break
            except OSError:
                if time.time() > end:
                    break
                time.sleep(0.05)
        yield
    finally:
        if got:
            try:
                if os.name == "nt":
                    import msvcrt
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        f.close()


def append_event(ev: dict, d: str | None = None) -> bool:
    d = d or status_dir()
    try:
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, EVENTS)
        line = json.dumps(ev, ensure_ascii=False, default=str) + "\n"
        with locked(path):
            with open(path, "a", encoding="utf-8") as f:
                f.write(line)
        return True
    except Exception:
        return False


def process_created(pid: int) -> float | None:
    """Creation time (unix seconds) of a running process, or None if no process with this pid is running. With the
    creation time a reused pid can't be mistaken for the job that had it."""
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except OSError:
            return None
        try:
            with open(f"/proc/{pid}/stat") as f:
                ticks = int(f.read().rsplit(")", 1)[1].split()[19])
            with open("/proc/stat") as f:
                btime = next(int(x.split()[1]) for x in f if x.startswith("btime"))
            return btime + ticks / os.sysconf("SC_CLK_TCK")
        except Exception:
            return 0.0
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    h = k32.OpenProcess(0x1000, False, pid)          # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    try:
        code = wintypes.DWORD()
        if not k32.GetExitCodeProcess(h, ctypes.byref(code)) or code.value != 259:   # 259 = STILL_ACTIVE
            return None
        c, e, k, u = (wintypes.FILETIME() for _ in range(4))
        if not k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
            return 0.0
        ft = (c.dwHighDateTime << 32) | c.dwLowDateTime
        return ft / 1e7 - 11644473600                    # FILETIME (100 ns since 1601) -> unix
    finally:
        k32.CloseHandle(h)


def same_process(pid: int, created: float | None) -> bool:
    """Is the process that wrote a start event still running? (pid alive and, when known, created at the same time)"""
    now = process_created(pid)
    if now is None:
        return False
    return not created or not now or abs(now - created) < 2


def stop_request(d: str | None = None, now: float | None = None) -> dict | None:
    """The active planned-shutdown request, or None. A request lapses at its `until` time (default: 2 h after it was
    written), so a reboot that never happened can't hold the jobs back for long."""
    p = os.path.join(d or status_dir(), STOP)
    try:
        st = os.stat(p)
    except OSError:
        return None
    try:
        with open(p, encoding="utf-8") as f:
            req = json.load(f)
    except Exception:
        req = {"reason": "planned shutdown (unreadable request file)"}
    until = req.get("until_ts") or st.st_mtime + 7200
    if (time.time() if now is None else now) >= until:
        return None
    return req


class Run:
    """One run of a job in the ledger. Every method swallows its own errors."""

    def __init__(self, job: str, budget_minutes: float | None = None, d: str | None = None, argv=None):
        self.job = job
        self.d = d or status_dir()
        self.t0 = time.time()
        self.pid = os.getpid()
        self.id = f"{job}-{time.strftime('%Y%m%d-%H%M%S', time.localtime(self.t0))}-{self.pid}"
        self.budget = budget_minutes
        self.deadline = self.t0 + budget_minutes * 60 if budget_minutes else None
        self.argv = list(sys.argv if argv is None else argv)
        self.done = []

    def _ev(self, kind: str, **kw) -> None:
        append_event({"ev": kind, "run": self.id, "job": self.job, "t": iso(), **kw}, self.d)

    def start(self) -> "Run":
        try:
            created = process_created(self.pid)
        except Exception:
            created = None
        append_event({"ev": "start", "run": self.id, "job": self.job, "t": iso(self.t0), "pid": self.pid,
                      "created": created, "deadline": iso(self.deadline) if self.deadline else None,
                      "argv": self.argv}, self.d)
        return self

    def blocked(self) -> str | None:
        """A planned shutdown is pending: the job should not start (records a 'skip' and ends this run)."""
        req = stop_request(self.d)
        if not req:
            return None
        why = f"planned shutdown pending: {req.get('reason', '')}".strip()
        self._ev("skip", reason=why)
        return why

    def step(self, name: str, **info) -> None:
        self._ev("step", step=name, **info)

    def step_done(self, name: str, ok: bool) -> None:
        self.done.append(name if ok else f"{name} (failed)")

    def should_stop(self) -> str | None:
        req = stop_request(self.d)
        if req:
            return f"planned shutdown: {req.get('reason', '')}".strip()
        if self.deadline and time.time() >= self.deadline:
            return f"time budget used up ({self.budget:g} min, set below the task's time limit)"
        return None

    def child_env(self) -> dict:
        env = {"RUNGUARD_DIR": self.d, "RUNGUARD_RUN": self.id}
        if self.deadline:
            env["RUNGUARD_DEADLINE"] = f"{self.deadline:.0f}"
        return env

    def end(self, rc: int, stopped: str | None = None, skipped=()) -> None:
        self._ev("end", rc=rc, stopped=stopped, skipped=list(skipped), done=self.done,
                 seconds=round(time.time() - self.t0))
