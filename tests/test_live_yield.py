"""The live draft is priority 4 (owner, 2026-12-07: "turn it off when other things are running, its a priority 4
task"): while a heavy job's marker in ~/heavy_jobs has a live pid, a cycle logs "yielding to <job>" and does nothing."""
import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("msvcrt")   # live_pc.py is Windows-only
psutil = pytest.importorskip("psutil")
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "deploy" / "pc" / "windows"))
import live_pc as L  # noqa: E402


@pytest.fixture(autouse=True)
def no_real_markers(monkeypatch, tmp_path):
    """Never touch the real heavy_jobs folder. 2026-12-08: test_catch_up_stops_between_pieces ran run() -> write_marker
    -> drop_marker on the real folder, overwrote the live draft's vod_live_draft.json and deleted it mid-stream."""
    monkeypatch.setattr(L.R, "HEAVY_JOBS", tmp_path / "heavy_jobs_test")
    monkeypatch.setattr(L, "HEAVY_JOBS", tmp_path / "heavy_jobs_test")


def marker(folder: Path, name: str, pid, started: str | None = None):
    folder.mkdir(exist_ok=True)
    (folder / f"{name}.json").write_text(json.dumps({"pid": pid, "job": name, "started": started,
                                                     "project": "test"}), encoding="utf-8")


def test_live_marker_yields(monkeypatch, tmp_path):
    monkeypatch.setattr(L, "HEAVY_JOBS", tmp_path)
    now = dt.datetime.now().astimezone().isoformat()
    marker(tmp_path, "big run", os.getpid(), started=now)   # this test's own process: alive, started before the marker
    assert L.heavy_job() == "big run"


def test_dead_pid_is_stale(monkeypatch, tmp_path):
    monkeypatch.setattr(L, "HEAVY_JOBS", tmp_path)
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    marker(tmp_path, "finished run", p.pid)
    assert L.heavy_job() is None


def test_reused_pid_is_stale(monkeypatch, tmp_path):
    monkeypatch.setattr(L, "HEAVY_JOBS", tmp_path)
    later = (dt.datetime.now().astimezone() - dt.timedelta(days=3650)).isoformat()
    marker(tmp_path, "old run", os.getpid(), started=later)   # marker older than the process now holding the pid
    assert L.heavy_job() is None


def test_broken_marker_and_no_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(L, "HEAVY_JOBS", tmp_path / "missing")
    assert L.heavy_job() is None
    monkeypatch.setattr(L, "HEAVY_JOBS", tmp_path)
    (tmp_path / "bad.json").write_text("{not json", encoding="utf-8")
    assert L.heavy_job() is None


def test_run_yields_before_doing_anything(monkeypatch, tmp_path):
    logs = []
    monkeypatch.setattr(L, "heavy_job", lambda: "socialscope sitewide_june_score")
    monkeypatch.setattr(L, "say", lambda msg, status=None: logs.append(msg))
    monkeypatch.setattr(L, "live_vod", lambda: pytest.fail("must not check live while yielding"))
    monkeypatch.setattr(L, "WORK", tmp_path / "live")
    monkeypatch.setattr(L.R, "LOGS", tmp_path)
    monkeypatch.setattr(L.R, "env", lambda: {})
    assert L.run() == 0
    assert logs and logs[0].startswith("yielding to socialscope sitewide_june_score")


def test_catch_up_stops_between_pieces(monkeypatch, tmp_path):
    """2026-12-07: a long catch-up ran past a new heavy job's marker; the check now also comes after each piece."""
    checks = iter([None, None, "new heavy job"])   # top of run(), top of the loop, after piece 1
    monkeypatch.setattr(L, "heavy_job", lambda: next(checks))
    monkeypatch.setattr(L, "say", lambda msg, status=None: None)
    monkeypatch.setattr(L, "WORK", tmp_path / "live")
    monkeypatch.setattr(L.R, "LOGS", tmp_path)
    monkeypatch.setattr(L.R, "STOP_FILE", tmp_path / "STOP")
    monkeypatch.setattr(L.R, "env", lambda: {})
    monkeypatch.setattr(L, "live_vod", lambda: {"id": "v1", "title": "t"})
    monkeypatch.setattr(L, "load_state", lambda d, info: {"vid": "v1", "ended": False, "started": 0})
    monkeypatch.setattr(L, "save_state", lambda d, st: None)
    pieces, published = [], []
    monkeypatch.setattr(L, "step", lambda *a: pieces.append(1) or len(pieces) < 10)   # a 10-piece backlog
    monkeypatch.setattr(L, "publish", lambda *a: published.append(1))
    monkeypatch.setattr(L.time, "sleep", lambda s: pytest.fail("must not wait for the next check"))
    assert L.run() == 0
    assert len(pieces) == 1 and published == [1]   # the finished piece is still published
