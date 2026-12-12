"""win/alerts.py: pushes only for new entries, never for planned-shutdown snapshots, capped per pass; never raises."""
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "win"))
import alerts  # noqa: E402


class FakeOpener:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def __call__(self, req, timeout=None):
        if self.fail:
            raise OSError("network down")
        self.calls.append((req.full_url, dict(req.header_items()), req.data))

        class R:
            def close(self):
                pass
        return R()


CFG = {"machine": "pc", "ntfy_url": "https://ntfy.example/topic", "hc_ping_url": "https://hc-ping.com/x"}


def entry(i, kind="half-run", resumable=True):
    return {"id": f"e{i}", "job": "j", "name": f"Job {i}", "kind": kind, "reason": "killed at time limit",
            "started": "2026-12-11T10:00:00", "resumable": resumable}


def test_only_new_entries_and_not_snapshots():
    op = FakeOpener()
    entries = [entry(1), entry(2), entry(3, "planned-shutdown"), entry(4, "warning")]
    sent = alerts.notify_new(CFG, {"e1"}, entries, opener=op)
    assert sent == 2
    titles = [h["Title"] for _, h, _ in op.calls]
    assert titles == ["[pc] Half run: Job 2", "[pc] Near limit: Job 4"]
    assert op.calls[0][1]["Priority"] == "high" and op.calls[1][1]["Priority"] == "default"


def test_cap_per_pass():
    op = FakeOpener()
    entries = [entry(i) for i in range(9)]
    sent = alerts.notify_new(CFG, set(), entries, opener=op)
    assert sent == alerts.MAX_PER_PASS + 1
    assert op.calls[-1][1]["Title"] == "[pc] 4 more"


def test_off_without_settings_and_failures_swallowed():
    assert alerts.notify_new({}, set(), [entry(1)], opener=FakeOpener()) == 0
    assert alerts.ping({}, opener=FakeOpener()) is False
    assert alerts.notify_new(CFG, set(), [entry(1)], opener=FakeOpener(fail=True)) == 0
    assert alerts.ping(CFG, opener=FakeOpener(fail=True)) is False


def test_ping_and_settings_roundtrip(tmp_path):
    op = FakeOpener()
    assert alerts.ping(CFG, opener=op) and op.calls[0][0] == "https://hc-ping.com/x"
    alerts.save(CFG, str(tmp_path))
    assert alerts.load(str(tmp_path)) == CFG
    assert alerts.load(str(tmp_path / "missing")) == {}


def _ledger(d, *events):
    import json as _j
    with open(d / "runs.jsonl", "a", encoding="utf-8") as f:
        for e in events:
            f.write(_j.dumps(e) + "\n")


def test_ledger_completions_long_runs_only(tmp_path):
    op = FakeOpener()
    _ledger(tmp_path, {"ev": "end", "job": "old", "seconds": 9999, "rc": 0})
    assert alerts.ledger_completions(CFG, str(tmp_path), opener=op) == 0      # first pass: no backlog
    _ledger(tmp_path, {"ev": "end", "job": "site", "seconds": 40, "rc": 1},
            {"ev": "end", "job": "pull", "seconds": 3 * 3600 + 120, "rc": 0},
            {"ev": "end", "job": "big", "seconds": 3600, "rc": 2},
            {"ev": "end", "job": "dump", "seconds": 7200, "rc": 75, "stopped": "time budget used up"})
    assert alerts.ledger_completions(CFG, str(tmp_path), opener=op) == 3
    titles = [h["Title"] for _, h, _ in op.calls]
    assert titles == ["[pc] Done: pull", "[pc] Failed: big", "[pc] Stopped early: dump"]
    assert op.calls[0][2].decode() == "finished in 3 h 2 min"
    assert alerts.ledger_completions(CFG, str(tmp_path), opener=op) == 0      # nothing twice


def _follow(tmp_path, **kw):
    import json as _j
    sf = tmp_path / "STATUS.txt"
    sf.write_text("week 1/5 start\n", encoding="utf-8")
    (tmp_path / "follow").mkdir(exist_ok=True)
    j = {"name": "gap", "status_file": str(sf), "done": "DONE", "fail": "FAILED", "pid": None, "every": 120,
         "stall": 90, "last_push": 0, **kw}
    (tmp_path / "follow" / "gap.json").write_text(_j.dumps(j), encoding="utf-8")
    return sf


def test_follow_progress_then_done(tmp_path):
    import os as _o
    import time as _t
    sf = _follow(tmp_path)
    op = FakeOpener()
    now = _t.time()
    assert alerts.follow_pass(CFG, str(tmp_path), now=now, opener=op) == 1    # first progress push
    assert op.calls[-1][1]["Title"] == "[pc] Progress: gap" and op.calls[-1][1]["Priority"] == "low"
    assert alerts.follow_pass(CFG, str(tmp_path), now=now + 600, opener=op) == 0   # not again within 'every'
    with open(sf, "a") as f:
        f.write("DONE\n")
    assert alerts.follow_pass(CFG, str(tmp_path), now=now + 900, opener=op) == 1
    assert op.calls[-1][1]["Title"] == "[pc] Done: gap"
    assert not (tmp_path / "follow" / "gap.json").exists() and (tmp_path / "follow" / "gap.ended").exists()
    assert alerts.follow_pass(CFG, str(tmp_path), now=now + 1800, opener=op) == 0


def test_follow_fail_pid_gone_and_stall(tmp_path):
    import os as _o
    import time as _t
    sf = _follow(tmp_path, pid=123, last_push=_t.time())
    op = FakeOpener()
    old = _t.time() - 100 * 60
    _o.utime(sf, (old, old))
    assert alerts.follow_pass(CFG, str(tmp_path), alive=lambda p: True, opener=op) == 1
    assert op.calls[-1][1]["Title"] == "[pc] Stalled? gap"
    assert alerts.follow_pass(CFG, str(tmp_path), alive=lambda p: True, opener=op) == 0   # stall said once
    assert alerts.follow_pass(CFG, str(tmp_path), alive=lambda p: False, opener=op) == 1
    assert op.calls[-1][1]["Title"].startswith("[pc] Ended (process gone")
    sf2 = _follow(tmp_path)
    with open(sf2, "a") as f:
        f.write("2026 FAILED: 1 of 5 weeks\n")
    assert alerts.follow_pass(CFG, str(tmp_path), opener=op) == 1
    assert op.calls[-1][1]["Title"] == "[pc] Failed: gap" and op.calls[-1][1]["Priority"] == "high"


def T(name, last, result=0, state="Ready", rep=99999, keep=False):
    return {"name": name, "last": last, "result": result, "state": state, "rep": rep, "keep": keep,
            "act": r"C:\Users\x\py.exe job.py"}


def test_task_completions(tmp_path):
    op = FakeOpener()
    d = str(tmp_path)
    base = [T("daily", "2026-12-10T02:30:00"), T("site", "2026-12-11T10:00:00", rep=15),
            T("after", "2026-12-11T10:00:00", rep=15), T("vendor", "2026-12-11T10:00:00")]
    base[3]["act"] = r"C:\Program Files\HP\x.exe"
    assert alerts.task_completions(CFG, d, base, opener=op) == 0            # first pass: record only
    nxt = [T("daily", "2026-12-11T02:30:00"), T("site", "2026-12-11T10:15:00", rep=15),
           T("after", "2026-12-11T10:15:00", rep=15, state="Running"), T("new one", "2026-12-11T10:00:00")]
    assert alerts.task_completions(CFG, d, nxt, opener=op) == 2              # daily done + new task
    assert [h["Title"] for _, h, _ in op.calls] == ["[pc] Done: daily", "[pc] New scheduled task: new one"]
    nxt2 = [T("daily", "2026-12-11T02:30:00"), T("site", "2026-12-11T10:30:00", 1, rep=15),
            T("after", "2026-12-11T10:15:00", rep=15), T("new one", "2026-12-11T10:00:00")]
    # 'after' was seen running, so its finish is pushed even though it is frequent; the failed site run is pushed
    assert alerts.task_completions(CFG, d, nxt2, opener=op) == 2
    nxt3 = [T("daily", "2026-12-11T02:30:00"), T("site", "2026-12-11T10:45:00", rep=15),
            T("after", "2026-12-11T10:45:00", rep=15), T("new one", "2026-12-11T10:00:00")]
    assert alerts.task_completions(CFG, d, nxt3, opener=op) == 0             # quick frequent runs stay quiet
    titles = [h["Title"] for _, h, _ in op.calls]
    assert titles[2:] == ["[pc] Failed: site", "[pc] Done: after"]


def test_task_long_frequent_run(tmp_path):
    op = FakeOpener()
    d = str(tmp_path)
    alerts.task_completions(CFG, d, [T("after", "2026-12-11T10:00:00", rep=15)], opener=op)
    alerts.task_completions(CFG, d, [T("after", "2026-12-11T10:15:00", rep=15, state="Running")], opener=op)
    assert alerts.task_completions(CFG, d, [T("after", "2026-12-11T10:15:00", rep=15)], opener=op) == 1
    assert op.calls[-1][1]["Title"] == "[pc] Done: after"
