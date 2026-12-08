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
