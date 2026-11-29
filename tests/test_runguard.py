"""The job watchdog (win/runguard.py) and the run ledger (win/runlog.py): detection, ledger, restart caps, shutdowns."""
import json
import os
import re
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "win"))
import runguard  # noqa: E402
import runlog  # noqa: E402

T0 = time.mktime((2026, 11, 28, 12, 0, 0, 0, 0, -1))      # noon local time
H = 3600


def task(name, state="Ready", last=None, result=0, next_=None, limit=0, action="python.exe win\\hub.py x"):
    return {"name": name, "state": state, "last": last, "result": result, "next": next_, "limit": limit,
            "action": action}


class World:
    """A fake machine: tasks, live pids, and the watchdog's restarts."""

    def __init__(self, tmp):
        self.d = tmp / "status"
        self.alive = set()
        self.started = []
        self.boot = T0 - 10 * H

    def guard(self, now):
        return runguard.Guard(d=str(self.d), now=now, alive=lambda pid, created: pid in self.alive,
                              starter=lambda name: (self.started.append(name) or (True, "ok")),
                              prober=lambda job, now: {"probe": "ok"})

    def watch(self, now, tasks, events=(), boot=None):
        g = self.guard(now)
        res = g.watch({t["name"]: t for t in tasks}, list(events), boot or self.boot)
        return g, res

    def ledger(self, *events):
        self.d.mkdir(parents=True, exist_ok=True)
        for ev in events:
            runlog.append_event(ev, str(self.d))


@pytest.fixture
def w(tmp_path, monkeypatch):
    monkeypatch.setattr(runguard, "daemons_status", lambda tasks=None: [])
    monkeypatch.setattr(runguard.upkeep, "run_all", lambda st, now, d, **k: [])   # tested on their own below
    return World(tmp_path)


def open_entries(g):
    return [e for e in g.entries if e["state"] != "done" and e["kind"] != "warning"]


# ---------------------------------------------------------------- small pieces
def test_parse_limit():
    assert runguard.parse_limit("PT8H") == 8 * H
    assert runguard.parse_limit("P1D") == 24 * H
    assert runguard.parse_limit("PT2H30M") == 2.5 * H
    assert runguard.parse_limit("PT14M") == 14 * 60
    assert runguard.parse_limit("PT0S") == 0
    assert runguard.parse_limit("") == 0


def test_result_text():
    assert "time limit" in runguard.result_text(267014)
    assert "code 2" in runguard.result_text(2)


def test_in_window():
    at = lambda h, m: time.mktime((2026, 11, 28, h, m, 0, 0, 0, -1))
    assert runguard.in_window(at(1, 0), ("00:00", "05:30"))
    assert not runguard.in_window(at(7, 0), ("00:00", "05:30"))
    assert runguard.in_window(at(23, 30), ("23:00", "02:00")) and runguard.in_window(at(1, 0), ("23:00", "02:00"))


def test_stop_request_lapses(tmp_path):
    d = str(tmp_path)
    assert runlog.stop_request(d) is None
    (tmp_path / runlog.STOP).write_text(json.dumps({"reason": "update", "until_ts": time.time() + 60}))
    assert runlog.stop_request(d)["reason"] == "update"
    (tmp_path / runlog.STOP).write_text(json.dumps({"reason": "update", "until_ts": time.time() - 1}))
    assert runlog.stop_request(d) is None


def test_run_ledger_events_and_budget(tmp_path):
    r = runlog.Run("hub-reddit", budget_minutes=1, d=str(tmp_path)).start()
    assert r.should_stop() is None
    assert r.child_env()["RUNGUARD_DIR"] == str(tmp_path) and "RUNGUARD_DEADLINE" in r.child_env()
    r.step("pipeline/reddit_pull.py")
    r.deadline = time.time() - 1
    assert "time budget" in r.should_stop()
    r.end(1, stopped="time budget used up", skipped=["x"])
    evs = [json.loads(x) for x in (tmp_path / "runs.jsonl").read_text().splitlines()]
    assert [e["ev"] for e in evs] == ["start", "step", "end"]
    assert evs[0]["pid"] == r.pid and evs[0]["created"]
    assert evs[2]["stopped"] and evs[2]["skipped"] == ["x"]


def test_run_blocked_by_stop_request(tmp_path):
    (tmp_path / runlog.STOP).write_text(json.dumps({"reason": "reboot", "until_ts": time.time() + 60}))
    r = runlog.Run("hub-reel", d=str(tmp_path))
    assert "reboot" in r.blocked()
    assert "planned shutdown" in r.should_stop()


def test_process_created_is_this_process():
    c = runlog.process_created(os.getpid())
    assert c and abs(c - time.time()) < 7 * 86400
    assert runlog.same_process(os.getpid(), c) and not runlog.same_process(os.getpid(), c - 1000)


def test_hub_budgets_are_under_the_task_limits():
    """win/hub.py's time budgets stay at least 10 minutes under win/tasks.ps1's time limits."""
    import hub
    text = (REPO / "win" / "tasks.ps1").read_text(encoding="utf-8")
    limits = {m.group(1): float(m.group(2)) for m in
              re.finditer(r'@\("VOD [^"]+",\s*@\("win\\hub\.py", "([\w-]+)"\).*?,\s*\d+,\s*([\d.]+)\)', text)}
    assert set(hub.RUNGUARD) <= set(limits)
    for cmd, (job, budget) in hub.RUNGUARD.items():
        assert budget <= limits[cmd] * 60 - 10, cmd
        assert job in runguard.JOBS


def test_every_job_has_its_fields():
    for k, j in runguard.JOBS.items():
        assert j["tasks"] and isinstance(j["resumable"], bool) and isinstance(j["auto"], bool) and j["how"], k
        assert not (j["auto"] and not j["resumable"]), k


# ---------------------------------------------------------------- (b) Task Scheduler results
def test_first_pass_is_a_baseline(w):
    g, res = w.watch(T0, [task("VOD reel backfill", last=T0 - 5 * H, result=267014)])
    assert res["open"] == []


def test_time_limit_kill_is_logged_and_restarted(w):
    name = "VOD reddit comments backfill (one-off)"
    pull = task("VOD reddit pull", next_=T0 + 3 * 86400, limit=6 * H)
    w.watch(T0 - 8 * H, [task(name, state="Running", last=T0 - 8 * H, result=267009, limit=8 * H), pull])
    g, res = w.watch(T0 + 60, [task(name, last=T0 - 8 * H, result=267014, limit=8 * H), pull])
    [e] = res["open"]
    assert e["job"] == "hub-reddit" and "time limit" in e["reason"] and e["result"] == 267014
    assert e["state"] == "resuming" and w.started == ["VOD reddit pull"]     # the wrapped task, not the one-off
    log = (w.d / "HALF-RUNS.md").read_text(encoding="utf-8")
    assert "VOD Reddit pull" in log and "267014" in log and "restarted task 'VOD reddit pull'" in log
    # the resume runs and finishes: the entry is closed
    g, res = w.watch(T0 + 900, [task(name, last=T0 - 8 * H, result=267014, limit=8 * H),
                                task("VOD reddit pull", state="Running", last=T0 + 70, result=267009, limit=6 * H)])
    g, res = w.watch(T0 + 2 * H, [task(name, last=T0 - 8 * H, result=267014, limit=8 * H),
                                  task("VOD reddit pull", last=T0 + 70, result=0, next_=T0 + 3 * 86400)])
    assert res["open"] == []
    done = [x for x in g.entries if x["kind"] == "half-run"][0]
    assert done["outcome"].startswith("resume finished")
    assert "resume finished" in (w.d / "HALF-RUNS.md").read_text(encoding="utf-8")


def test_restart_cap_and_backoff(w):
    name = "socialscope reddit weekly"
    t = lambda **kw: task(name, next_=T0 + 5 * 86400, limit=20 * H, **kw)
    w.watch(T0, [t(state="Running", last=T0 - H, result=267009)])
    now = T0 + 60
    g, _ = w.watch(now, [t(last=T0 - H, result=1)])                     # failure 1: restart at once
    assert w.started == [name]
    for i, gap in enumerate((30, 120), start=2):                        # failures 2 and 3: wait the back-off first
        last = now + 120
        w.watch(now + 100, [t(state="Running", last=last, result=267009)])
        g, _ = w.watch(now + 200, [t(last=last, result=1)])
        assert len(w.started) == i - 1, "restarted before the back-off"
        e = open_entries(g)[-1]
        assert e["state"] == "waiting" and "back-off" in e["actions"][-1]["what"]
        now += gap * 60 + 300
        g, _ = w.watch(now, [t(last=last, result=1)])
        assert len(w.started) == i
    last = now + 120                                                    # failure 4 the same day: flagged
    w.watch(now + 100, [t(state="Running", last=last, result=267009)])
    g, _ = w.watch(now + 200, [t(last=last, result=1)])
    assert len(w.started) == 3
    e = open_entries(g)[-1]
    assert e["state"] == "flagged" and "cap" in e["actions"][-1]["what"]
    # earlier entries were closed as "the run that continued it stopped too"
    assert sum(1 for x in g.entries if x["state"] == "done" and "stopped too" in (x["outcome"] or "")) == 3


def test_next_scheduled_run_soon_means_no_restart(w):
    t = lambda **kw: task("VOD chatflags", limit=6 * H, **kw)
    w.watch(T0, [t(state="Running", last=T0 - H, result=267009)])
    g, res = w.watch(T0 + 60, [t(last=T0 - H, result=267014, next_=T0 + 30 * 60)])
    [e] = res["open"]
    assert e["state"] == "scheduled" and w.started == []


def test_not_auto_jobs_wait_for_their_schedule(w):
    t = lambda **kw: task("socialscope bsky histories", limit=6 * H, **kw)
    w.watch(T0, [t(state="Running", last=T0 - 5 * H, result=267009)])
    g, res = w.watch(T0 + 60, [t(last=T0 - 5 * H, result=267014, next_=T0 + 13 * H)])
    [e] = res["open"]
    assert e["state"] == "scheduled" and w.started == [] and "next scheduled run" in e["actions"][-1]["what"]


def test_not_resumable_is_flagged(w):
    t = lambda **kw: task("Update manga reading list", limit=72 * H, **kw)
    w.watch(T0, [t(state="Running", last=T0 - H, result=267009)])
    g, res = w.watch(T0 + 60, [t(last=T0 - H, result=5, next_=T0 + 7 * 86400)])
    assert res["open"][0]["state"] == "flagged" and w.started == []


def test_window_and_same_day(w):
    # transcription cut at 07:00: outside its 00:00-05:30 restart window
    morning = time.mktime((2026, 11, 28, 7, 0, 0, 0, 0, -1))
    t = lambda **kw: task("VOD night transcription", **kw)
    w.watch(morning - 600, [t(state="Running", last=morning - 7 * H, result=267009)])
    g, res = w.watch(morning, [t(last=morning - 7 * H, result=1, next_=morning + 17 * H),
                               task("VOD transcription run now")])
    assert res["open"][0]["state"] == "waiting" and w.started == []
    # botfinds cut yesterday: a rerun today would pull another range
    b = lambda **kw: task("socialscope botfinds weekly", limit=24 * H, **kw)
    w.watch(T0, [b(state="Running", last=T0 - 30 * H, result=267009)])
    g, res = w.watch(T0 + 60, [b(last=T0 - 30 * H, result=267014, next_=T0 + 6 * 86400)])
    e = [x for x in res["open"] if x["job"] == "ss-botfinds-weekly"][0]
    assert e["state"] == "flagged" and w.started == []


def test_short_jobs_fold_repeats(w):
    t = lambda **kw: task("socialscope dgg site", limit=14 * 60, **kw)
    w.watch(T0, [t(state="Running", last=T0 - 600, result=267009)])
    for i in range(3):
        last = T0 + i * 900
        w.watch(last + 60, [t(state="Running", last=last, result=267009)])
        g, res = w.watch(last + 800, [t(last=last, result=267014, next_=last + 900)])
    assert len(res["open"]) == 1 and res["open"][0]["repeats"] == 3
    g, res = w.watch(T0 + 4000, [t(last=T0 + 3000, result=0, next_=T0 + 3600)])
    assert res["open"] == []


def test_daemons_and_disabled_tasks_are_ignored(w):
    d = task("VOD web", state="Running", last=T0 - H, result=267009, action="python keep_running.py run web")
    x = task("VOD hub publish", state="Disabled", last=T0 - H, result=267014)
    w.watch(T0, [d, x])
    g, res = w.watch(T0 + 60, [dict(d, state="Ready", result=2147946720), dict(x, last=T0)])
    assert res["open"] == []


# ---------------------------------------------------------------- (a) the ledger
def test_dead_ledger_run_and_task_result_are_one_entry(w):
    pid = 4242
    w.alive.add(pid)
    w.ledger({"ev": "start", "run": "r1", "job": "hub-reddit", "t": runlog.iso(T0 - 6 * H + 2), "pid": pid,
              "created": 1.0, "deadline": runlog.iso(T0 - 20 * 60)},
             {"ev": "step", "run": "r1", "job": "hub-reddit", "t": runlog.iso(T0 - 6 * H + 3), "step": "pipeline/reddit_pull.py"})
    t = lambda **kw: task("VOD reddit pull", limit=6 * H, next_=T0 + 3 * 86400, **kw)
    g, res = w.watch(T0 - 3 * H, [t(state="Running", last=T0 - 6 * H, result=267009)])
    assert res["open"] == [] and "hub-reddit" in g.running
    assert "step: pipeline/reddit_pull.py" in (w.d / "NOW.md").read_text(encoding="utf-8")
    w.alive.clear()                                         # killed at the limit
    g, res = w.watch(T0 + 60, [t(last=T0 - 6 * H, result=267014)])
    [e] = res["open"]
    assert "without recording an end" in e["reason"] and "time limit" in e["reason"]
    assert e["last_step"] == "pipeline/reddit_pull.py" and e["last_heartbeat"]["t"]
    assert w.started == ["VOD reddit pull"]


def test_clean_stop_at_budget_is_a_resumable_half_run(w):
    w.ledger({"ev": "start", "run": "r2", "job": "hub-reddit", "t": runlog.iso(T0 - 5 * H), "pid": 1, "created": 1},
             {"ev": "end", "run": "r2", "job": "hub-reddit", "t": runlog.iso(T0 - 60), "rc": 1,
              "stopped": "time budget used up (340 min)", "skipped": [], "done": ["pipeline/reddit_pull.py (failed)"]})
    g, res = w.watch(T0, [task("VOD reddit pull", next_=T0 + 3 * 86400, limit=6 * H)])
    [e] = res["open"]
    assert e["clean_stop"] and "safe point" in e["reason"] and w.started == ["VOD reddit pull"]


def test_ok_end_closes_earlier_entries(w):
    w.ledger({"ev": "start", "run": "a", "job": "hub-features", "t": runlog.iso(T0 - 2 * H), "pid": 7, "created": 1})
    g, res = w.watch(T0 - H, [task("VOD features", next_=T0 + 14 * H)])
    assert len(res["open"]) == 1 and w.started == ["VOD features"]
    w.ledger({"ev": "start", "run": "b", "job": "hub-features", "t": runlog.iso(T0 - H + 30), "pid": 8, "created": 1},
             {"ev": "end", "run": "b", "job": "hub-features", "t": runlog.iso(T0 - 60), "rc": 0})
    g, res = w.watch(T0, [task("VOD features", next_=T0 + 14 * H)])
    assert res["open"] == [] and g.entries[0]["outcome"].startswith("resume finished")


# ---------------------------------------------------------------- (c) shutdowns and (4) the planned-shutdown notice
def test_unexpected_shutdown_cuts_running_task(w):
    t = lambda **kw: task("VOD reel backfill", limit=8 * H, **kw)
    w.watch(T0, [t(state="Running", last=T0 - H, result=267009)])
    boot = T0 + 1800
    ev = [{"id": 41, "t": boot + 20, "msg": "The system has rebooted without cleanly shutting down first."}]
    g, res = w.watch(boot + 180, [t(last=T0 - H, result=267009, next_=T0 + 23 * H)], ev, boot=boot)
    assert res["booted"]
    [e] = res["open"]
    assert e["reason"].startswith("cut by: unexpected shutdown") and w.started == ["VOD reel backfill"]


def test_notice_snapshot_then_planned_restart_then_resume(w):
    name = "VOD reddit comments backfill (one-off)"
    t = lambda **kw: task(name, limit=8 * H, **kw)
    pull = task("VOD reddit pull", next_=T0 + 3 * 86400, limit=6 * H)
    w.watch(T0, [t(state="Running", last=T0 - H, result=267009), pull])
    # the owner announces a restart
    w.d.mkdir(parents=True, exist_ok=True)
    (w.d / runlog.STOP).write_text(json.dumps({"reason": "Windows update", "at": runlog.iso(T0 + 60),
                                               "until_ts": time.time() + 3600}))
    os.utime(w.d / runlog.STOP, (T0 + 60, T0 + 60))          # written before the (fake) boot
    g = w.guard(T0 + 60)
    snaps = g.snapshot({x["name"]: x for x in [t(state="Running", last=T0 - H, result=267009), pull]}, "Windows update")
    g.save()
    assert [s["job"] for s in snaps] == ["hub-reddit"] and snaps[0]["state"] == "snapshot"
    assert "planned shutdown" in (w.d / "HALF-RUNS.md").read_text(encoding="utf-8")
    # it restarts; the first pass after the boot
    boot = T0 + 600
    ev = [{"id": 1074, "t": T0 + 300, "msg": "The process C:\\WINDOWS\\servicing\\TrustedInstaller.exe (X) has "
                                               "initiated the restart of computer X on behalf of user SYSTEM"}]
    g, res = w.watch(boot + 120, [t(last=T0 - H, result=267009), pull], ev, boot=boot)
    [e] = res["open"]
    assert "planned restart by Windows Update" in e["reason"] and "Windows update" in e["reason"]
    assert not (w.d / runlog.STOP).exists()                 # cleared at boot
    assert w.started == ["VOD reddit pull"] and e["state"] == "resuming"


def test_no_restart_while_a_stop_request_is_active(w):
    t = lambda **kw: task("VOD features", **kw)
    w.watch(T0, [t(state="Running", last=T0 - H, result=267009)])
    w.d.mkdir(parents=True, exist_ok=True)
    (w.d / runlog.STOP).write_text(json.dumps({"reason": "x", "until_ts": time.time() + 3600}))
    g, res = w.watch(T0 + 60, [t(last=T0 - H, result=1, next_=T0 + 14 * H)])
    assert res["open"][0]["state"] == "waiting" and w.started == []


# ---------------------------------------------------------------- (d) near the time limit
def test_near_limit_warning_once_then_closed(w):
    t = lambda **kw: task("VOD reel backfill", limit=8 * H, **kw)
    w.watch(T0, [t(state="Running", last=T0 - 7 * H, result=267009)])
    for k in range(2):
        g, _ = w.watch(T0 + 1800 + k * 60, [t(state="Running", last=T0 - 7 * H, result=267009)])
    warns = [e for e in g.entries if e["kind"] == "warning"]
    assert len(warns) == 1 and "time limit" in warns[0]["reason"]
    g, res = w.watch(T0 + 2 * H, [t(last=T0 - 7 * H, result=0, next_=T0 + 23 * H)])
    assert [e for e in g.entries if e["kind"] == "warning"][0]["state"] == "done" and res["open"] == []


def test_short_limits_do_not_warn(w):
    t = lambda **kw: task("socialscope dgg site", limit=14 * 60, **kw)
    w.watch(T0, [t(state="Running", last=T0 - 60, result=267009)])
    g, _ = w.watch(T0 + 600, [t(state="Running", last=T0 - 60, result=267009)])
    assert not [e for e in g.entries if e["kind"] == "warning"]


# ---------------------------------------------------------------- probes and the hub wrapper
def test_probe_reads_logs_json_and_newest(tmp_path):
    (tmp_path / "a.out").write_text("one\ntwo\nthree\nfour\n", encoding="utf-8")
    (tmp_path / "s.json").write_text(json.dumps({"ended": "time cap", "queue": {"n": 3}, "x": 1}))
    (tmp_path / "p").mkdir()
    (tmp_path / "p" / "r_x.jsonl").write_bytes(b"x" * 2_000_000)
    job = {"probes": [{"log": str(tmp_path / "a.out")}, {"json": str(tmp_path / "s.json"), "keys": ["ended", "queue"]},
                      {"newest": str(tmp_path / "p" / "*.jsonl"), "label": "file being pulled"},
                      {"count": str(tmp_path / "p" / "*.zip"), "label": "finished"}, {"log": str(tmp_path / "none")}]}
    pr = runguard.probe(job, time.time())
    assert pr["log a.out"]["last lines"] == ["two", "three", "four"]
    assert pr["s.json"] == {"ended": "time cap", "queue": {"n": 3}}
    assert pr["file being pulled"]["file"] == "r_x.jsonl" and pr["file being pulled"]["size_mb"] == 2.0
    assert pr["finished"] == 0
    assert "r_x.jsonl" in runguard.progress_text(pr)


def test_hub_step_skips_when_asked_to_stop(tmp_path, monkeypatch):
    import hub
    monkeypatch.setattr(hub, "LOG", tmp_path / "hub.log")
    monkeypatch.setattr(hub, "STOPPED", [])
    monkeypatch.setattr(hub, "SKIPPED", [])
    (tmp_path / "st").mkdir()
    (tmp_path / "st" / runlog.STOP).write_text(json.dumps({"reason": "reboot", "until_ts": time.time() + 60}))
    monkeypatch.setattr(hub, "RUN", runlog.Run("hub-reel", d=str(tmp_path / "st")))
    called = []
    monkeypatch.setattr(hub.subprocess, "run", lambda *a, **k: called.append(a))
    assert hub.step("pipeline/reel.py", "build") is False
    assert called == [] and hub.SKIPPED == ["pipeline/reel.py build"] and "reboot" in hub.STOPPED[0]


def test_ledger_rotates_once_read(w, monkeypatch):
    monkeypatch.setattr(runguard, "ROTATE_BYTES", 100)
    w.ledger({"ev": "start", "run": "a", "job": "ss-dgg-site", "t": runlog.iso(T0 - 60), "pid": 5, "created": 1},
             {"ev": "end", "run": "a", "job": "ss-dgg-site", "t": runlog.iso(T0 - 30), "rc": 0})
    g, _ = w.watch(T0, [])
    assert (w.d / "runs.1.jsonl").exists() and not (w.d / "runs.jsonl").exists() and g.st["offset"] == 0
    w.ledger({"ev": "start", "run": "b", "job": "ss-dgg-site", "t": runlog.iso(T0), "pid": 6, "created": 1})
    w.alive.add(6)
    g, _ = w.watch(T0 + 60, [])
    assert "b" in g.st["open"]


def test_a_resume_that_fails_at_once_is_a_new_entry(w):
    """A job that fails within seconds and is restarted in the same minute: the resumed run's failure must not be
    merged into the first entry (their start times are close), or that entry would stay 'resuming' for ever."""
    t = lambda **kw: task("VOD features", **kw)
    w.watch(T0, [t(last=T0 - 2 * H, result=0, next_=T0 + 14 * H)])
    g, res = w.watch(T0 + 60, [t(last=T0 + 30, result=1, next_=T0 + 14 * H)])     # failed in seconds
    assert w.started == ["VOD features"] and res["open"][0]["state"] == "resuming"
    g, res = w.watch(T0 + 900, [t(last=T0 + 61, result=1, next_=T0 + 14 * H)])    # the resume failed too
    first, second = [e for e in g.entries if e["kind"] == "half-run"]
    assert first["state"] == "done" and "stopped too" in first["outcome"]
    assert second["state"] == "waiting" and "back-off" in second["actions"][-1]["what"]
    g, res = w.watch(T0 + 3 * H, [t(last=T0 + 2 * H, result=0, next_=T0 + 14 * H)])    # a later restart works
    second = [e for e in g.entries if e["kind"] == "half-run"][1]
    assert res["open"] == [] and second["outcome"].startswith("finished later")


# ---------------------------------------------------------------- Claude unavailable, upkeep checks (2026-11-28)
import upkeep  # noqa: E402


def test_claude_job_is_not_restarted_while_claude_is_unavailable(w):
    import importlib.util
    spec = importlib.util.spec_from_file_location("claude_gate", REPO / "pipeline" / "claude_gate.py")
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    gate.unavailable("logged out", "Not logged in", "reel.py fact", now=T0 - 3 * H)
    name = "VOD reel backfill"
    w.watch(T0 - 2 * H, [task(name, state="Running", last=T0 - 2 * H, result=267009, limit=8 * H, next_=T0 + 22 * H)])
    g, res = w.watch(T0, [task(name, last=T0 - 2 * H, result=1, limit=8 * H, next_=T0 + 22 * H)])
    [e] = res["open"]
    assert e["state"] == "waiting" and "Claude is unavailable" in e["actions"][-1]["what"] and w.started == []
    now = (w.d / "NOW.md").read_text(encoding="utf-8")
    gate._write({"available": True})                                  # Claude is back: the usual restart rules
    g, res = w.watch(T0 + 900, [task(name, last=T0 - 2 * H, result=1, limit=8 * H, next_=T0 + 22 * H)])
    assert w.started == [name]


def test_now_shows_claude_and_upkeep_warnings_open_and_close(w):
    checks = [upkeep.check("claude", "Claude (claude -p)", "UNAVAILABLE since 2026-11-28 09:00: logged out", "Claude down"),
              upkeep.check("disk-c", "Disk C", "20 GB free of 476 GB (4%)", "C: is low on space")]
    g = w.guard(T0)
    g.upkeep(checks)
    g.save()
    now = (w.d / "NOW.md").read_text(encoding="utf-8")
    assert "## Claude: UNAVAILABLE since" in now and "Disk C: 20 GB free" in now and "(warning)" in now
    assert "C: is low on space" in now and "Claude down" in now       # open warnings listed
    log = (w.d / "HALF-RUNS.md").read_text(encoding="utf-8")
    assert "upkeep warning: Disk C" in log and "still open" in log
    g = w.guard(T0 + 900)
    g.upkeep([upkeep.check("disk-c", "Disk C", "200 GB free of 476 GB (42%)")])
    g.save()
    assert [e["outcome"] for e in g.entries if e["job"] == "upkeep:disk-c"][0].startswith("fine again")
    assert len([e for e in g.entries if e["job"] == "upkeep:disk-c"]) == 1


def test_disk_projects_days_to_full_and_warns():
    st = {}
    U = type("U", (), {})

    def usage(free, total=500e9):
        u = U()
        u.free, u.total = free, total
        return lambda p: u
    t = T0
    for i in range(48):                                   # two days, 5 GB a day used, 200 GB free at the end
        upkeep.disk(st, t + i * H, usage=usage(210e9 - i * H * 5e9 / 86400), paths=[REPO])
    [c] = upkeep.disk(st, t + 48 * H, usage=usage(200e9), paths=[REPO])
    assert "using about 5.0 GB a day" in c["text"] and "full in about 40 days" in c["text"] and c["warn"] is None
    [c] = upkeep.disk({}, t, usage=usage(25e9), paths=[REPO])
    assert c["warn"] and "low on space" in c["warn"]       # under 30 GB
    [c] = upkeep.disk({}, t, usage=usage(60e9, 1000e9), paths=[REPO])
    assert c["warn"]                                       # under 15%
    fast = {}
    for i in range(48):
        upkeep.disk(fast, t + i * H, usage=usage(400e9 - i * H * 30e9 / 86400), paths=[REPO])
    [c] = upkeep.disk(fast, t + 48 * H, usage=usage(340e9), paths=[REPO])
    assert c["warn"] and "full in about" in c["warn"]      # plenty free, but full within 21 days


def test_backup_tailscale_and_ytdlp_checks(tmp_path):
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "backup-status.json").write_text(json.dumps({"last_ok": T0 - 3 * 86400, "repos": {
        "rclone:gdrive:backup": {"error": "rateLimitExceeded"}}}))
    [b] = upkeep.backup(T0, hub=tmp_path)
    assert b["warn"] and "rateLimitExceeded" in b["warn"]
    assert upkeep.backup(T0, hub=tmp_path / "nope") == []

    class R:
        def __init__(self, exp):
            self.stdout = json.dumps({"Self": {"KeyExpiry": exp}})
    st = {}
    [c] = upkeep.tailscale(st, T0, runner=lambda *a, **k: R("2026-12-10T12:00:00Z"))
    assert c["warn"] and "expires 2026-12-10" in c["text"]
    [c] = upkeep.tailscale({}, T0, runner=lambda *a, **k: R(None))
    assert c["warn"] is None and "disabled" in c["text"]
    (tmp_path / "ytdlp-update.json").write_text(json.dumps({"C:/x/hub/.venv": {
        "version": "2026.11.23", "result": "rolled back", "detail": "test failed", "t": "2026-11-28T10:00:00"}}))
    [y] = upkeep.ytdlp(tmp_path)
    assert y["warn"] and "rolled back" in y["warn"]


def test_trim_logs(tmp_path):
    big, small, old = tmp_path / "logs" / "a.log", tmp_path / "logs" / "b.log", tmp_path / "logs" / "hub-2026-01-01.log"
    big.parent.mkdir()
    big.write_bytes(b"x" * (upkeep.LOG_MAX + 1))
    small.write_text("ok")
    old.write_text("old")
    os.utime(old, (T0 - 200 * 86400, T0 - 200 * 86400))
    done = upkeep.trim_logs(T0, hub=tmp_path, globs=["{hub}/logs/*.log"])
    assert (tmp_path / "logs" / "a.log.1").exists() and not big.exists() and small.exists() and not old.exists()
    assert any("moved a.log" in d for d in done) and any("deleted hub-2026-01-01.log" in d for d in done)


def test_machine_without_backup_or_claude_jobs_skips_those_checks(w, monkeypatch):
    seen = {}
    monkeypatch.setattr(runguard.upkeep, "run_all", lambda st, now, d, **k: seen.update(k) or [])
    w.watch(T0, [task("VOD hub publish", state="Disabled"), task("VOD night transcription")])
    assert seen == {"backups": False, "claude_jobs": False}           # the GPU PC
    w.watch(T0 + 900, [task("VOD hub publish"), task("VOD reel")])
    assert seen == {"backups": True, "claude_jobs": True}             # the server


def test_claude_login_expiry(tmp_path, monkeypatch):
    creds = tmp_path / "creds.json"
    creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "secret", "refreshTokenExpiresAt": (T0 + 10 * 86400) * 1000}}))
    [c] = upkeep.claude_login(T0, creds=creds)
    assert c["warn"] and "setup-token" in c["warn"] and "in 10 days" in c["text"] and "secret" not in json.dumps(c)
    creds.write_text(json.dumps({"claudeAiOauth": {"refreshTokenExpiresAt": (T0 + 40 * 86400) * 1000}}))
    assert upkeep.claude_login(T0, creds=creds)[0]["warn"] is None
    tok = tmp_path / "tok"
    tok.write_text("x")
    monkeypatch.setenv("CLAUDE_TOKEN_FILE", str(tok))
    [c] = upkeep.claude_login(T0, creds=tmp_path / "none.json")
    assert c["warn"] is None and "long-lived token" in c["text"]
