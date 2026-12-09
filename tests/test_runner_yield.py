"""The after-stream and night transcription runs are priority 4 too (owner, 2026-12-07: "yeah they are prio 4 also"):
before each VOD / clip check / older video they check the heavy-job markers. The after-stream check exits (the next
15-min check catches up); the night / run-now runner waits until the heavy job ends or its stop time."""
import sys
from pathlib import Path

import pytest

pytest.importorskip("msvcrt")   # runner.py is Windows-only
pytest.importorskip("psutil")
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "deploy" / "pc" / "windows"))
import runner as R  # noqa: E402


@pytest.fixture(autouse=True)
def no_real_markers(monkeypatch, tmp_path):
    """Never touch the real heavy_jobs folder (2026-12-08: a test deleted the live draft's real marker mid-stream)."""
    monkeypatch.setattr(R, "HEAVY_JOBS", tmp_path / "heavy_jobs_test")


@pytest.fixture
def quiet(monkeypatch, tmp_path):
    logs = []
    monkeypatch.setattr(R, "log", lambda name, msg, status=None: logs.append(msg))
    monkeypatch.setattr(R, "LOGS", tmp_path)
    monkeypatch.setattr(R, "YIELD_POLL", 0)
    monkeypatch.setitem(R.mode, "after", False)
    R.stop.clear()
    yield logs
    R.stop.clear()


def test_no_heavy_job_goes_on(monkeypatch, quiet):
    monkeypatch.setattr(R, "heavy_job", lambda: None)
    assert R.clear_to_go("x.log") is True
    assert quiet == []


def test_after_mode_yields_at_once(monkeypatch, quiet):
    monkeypatch.setitem(R.mode, "after", True)
    monkeypatch.setattr(R, "heavy_job", lambda: "big run")
    assert R.clear_to_go("x.log") is False
    assert quiet[0].startswith("yielding to big run")


def test_night_mode_waits_then_goes_on(monkeypatch, quiet):
    answers = iter(["big run", "big run", "big run", None])
    monkeypatch.setattr(R, "heavy_job", lambda: next(answers))
    assert R.clear_to_go("x.log") is True
    assert quiet[0].startswith("waiting for big run") and quiet[-1].startswith("heavy job done")


def test_night_mode_stop_time_ends_the_wait(monkeypatch, quiet):
    monkeypatch.setattr(R, "heavy_job", lambda: "big run")
    R.stop.set()   # the stop time or `runner.py stop` came while waiting
    assert R.clear_to_go("x.log") is False


def test_backfill_transcribes_nothing_while_yielding(monkeypatch, quiet, tmp_path):
    monkeypatch.setitem(R.mode, "after", True)
    monkeypatch.setattr(R, "DATA", tmp_path / "data")
    monkeypatch.setattr(R, "hub_pending", lambda: ["v1"])
    monkeypatch.setattr(R, "heavy_job", lambda: "big run")
    monkeypatch.setattr(R, "hub_exists", lambda rel: pytest.fail("must not touch the hub while yielding"))
    monkeypatch.setattr(R, "transcribe", lambda *a: pytest.fail("must not transcribe while yielding"))
    assert R.backfill() == ([], None)   # not a failure: the stream is not written to after-failed.txt


def test_after_check_exits_before_the_lock(monkeypatch, quiet, tmp_path):
    monkeypatch.setattr(sys, "argv", ["runner.py", "after"])
    monkeypatch.setattr(R, "AFTER_FAILED", tmp_path / "after-failed.txt")
    monkeypatch.setattr(R, "hub_pending", lambda: ["v1"])
    monkeypatch.setattr(R, "heavy_job", lambda: "big run")
    monkeypatch.setattr(R, "backfill", lambda *a: pytest.fail("must not start while yielding"))
    R.main()
    assert "yielding to big run" in (tmp_path / "after-status.txt").read_text(encoding="utf-8")
    assert not (tmp_path / "runner.lock").exists()


def _marker(folder, name, pid, **kw):
    import json
    folder.mkdir(exist_ok=True)
    (folder / f"{name}.json").write_text(json.dumps({"pid": pid, "job": name, **kw}), encoding="utf-8")


def test_priority_field(monkeypatch, tmp_path):
    """heavy_jobs/README.md "Priority field": wait only for priority 1-3; no field counts as 2."""
    import os
    monkeypatch.setattr(R, "HEAVY_JOBS", tmp_path)
    _marker(tmp_path, "a_ours", os.getpid(), priority=4)
    assert R.heavy_job() is None                      # our own priority-4 markers never block us
    _marker(tmp_path, "b_extra", os.getpid(), priority=3)
    assert R.heavy_job() == "b_extra"
    (tmp_path / "b_extra.json").unlink()
    _marker(tmp_path, "c_old", os.getpid())           # no priority field = 2
    assert R.heavy_job() == "c_old"


def test_marker_written_and_dropped(monkeypatch, tmp_path):
    import json
    monkeypatch.setattr(R, "HEAVY_JOBS", tmp_path / "hj")
    m = R.write_marker("vod_x", "vod-archive test", 6, "soon", "owner override")
    j = json.loads(m.read_text(encoding="utf-8"))
    assert j["priority"] == 4 and j["expected_peak_gb"] == 6 and j["note"] == "owner override"
    assert R.heavy_job() is None                      # it doesn't block our other jobs
    R.drop_marker(m)
    assert not m.exists()


def test_marker_with_bom_counts(monkeypatch, tmp_path):
    """2026-12-08: socialscope's markers, written by PowerShell 5, began with a UTF-8 BOM; json.loads rejected them,
    so the live draft never yielded to two priority-2 runs (16:44-19:01)."""
    import datetime as dt
    import json
    import os
    monkeypatch.setattr(R, "HEAVY_JOBS", tmp_path)
    rec = {"pid": os.getpid(), "job": "bom run", "priority": 2,
           "started": dt.datetime.now().astimezone().isoformat(timespec="seconds")}
    (tmp_path / "bom.json").write_bytes(b"\xef\xbb\xbf" + json.dumps(rec).encode("utf-8"))
    assert R.heavy_job() == "bom run"
