"""The live draft transcribes each piece in a child process (2026-12-07: loading the models in the long-lived `run`
process leaked ~0.8 GB of CPU memory per piece, 9.6 GB after 11 pieces). These tests check the parent side: the
child is the same script with `piece DIR I AUDIO`, a failed child leaves the piece for the next cycle, and a good one
records the piece and logs the memory line."""
import sys
import types
from pathlib import Path

import pytest

pytest.importorskip("msvcrt")   # live_pc.py is Windows-only
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "deploy" / "pc" / "windows"))
import live_pc as L  # noqa: E402


def setup(monkeypatch, tmp_path, child_ok: bool):
    calls, logs = [], []

    def fake_run(cmd, timeout=None):   # child_ok: True = all pieces, False = none, an int = that many
        calls.append(cmd)
        idx = [int(x) for x in cmd[4::2]]
        n = len(idx) if child_ok is True else int(child_ok)
        for i in idx[:n]:
            (Path(cmd[3]) / f"piece_{i:03d}.json").write_text("[]", encoding="utf-8")
        return types.SimpleNamespace(returncode=0 if n == len(idx) else 1)

    monkeypatch.setattr(L.subprocess, "run", fake_run)
    monkeypatch.setattr(L, "fetch_piece", lambda vid, s, e, out: (out.write_bytes(b"x"), e - s)[1])
    monkeypatch.setattr(L, "runner_lock", lambda: open(tmp_path / "lock", "w"))
    monkeypatch.setattr(L, "say", lambda msg, status=None: logs.append(msg))
    monkeypatch.setattr(L, "save_state", lambda d, st: None)
    st = {"vid": "v1", "bounds": [], "started": 0.0, "ended": False}
    return calls, logs, st


def test_piece_runs_in_child_and_logs_memory(monkeypatch, tmp_path):
    calls, logs, st = setup(monkeypatch, tmp_path, child_ok=True)
    assert L.step(tmp_path, st, {}, None, 900.0)
    cmd = calls[0]
    assert cmd[0] == sys.executable and cmd[1].endswith("live_pc.py") and cmd[2] == "piece"
    assert cmd[3] == str(tmp_path) and cmd[4] == "0" and cmd[5].endswith("piece_000.mp4")
    assert st["bounds"] == [[0.0, 900.0]]
    assert any("memory: this process" in m for m in logs)


def test_failed_child_leaves_piece_for_next_cycle(monkeypatch, tmp_path):
    calls, logs, st = setup(monkeypatch, tmp_path, child_ok=False)
    assert not L.step(tmp_path, st, {}, None, 900.0)
    assert st["bounds"] == []
    assert any("transcription failed" in m for m in logs)


def test_piece_command_is_parsed(monkeypatch):
    got = {}
    monkeypatch.setattr(L, "piece_main", lambda d, rest: got.update(d=d, rest=rest) or 0)
    monkeypatch.setattr(sys, "argv", ["live_pc.py", "piece", "C:/x/v1", "3", "C:/x/v1/piece_003.mp4"])
    assert L.main() == 0
    assert got == {"d": Path("C:/x/v1"), "rest": ["3", "C:/x/v1/piece_003.mp4"]}


def test_catch_up_is_one_child_for_a_batch(monkeypatch, tmp_path):
    """2026-12-09: a backlog of pieces goes to one child (models loaded once), at most BATCH_MAX at a time."""
    calls, logs, st = setup(monkeypatch, tmp_path, child_ok=True)
    assert L.step(tmp_path, st, {}, None, 900.0 * 6)
    assert len(calls) == 1 and calls[0][4::2] == ["0", "1", "2", "3"]
    assert st["bounds"] == [[0.0, 900.0], [890.0, 1800.0], [1790.0, 2700.0], [2690.0, 3600.0]]
    assert not list(tmp_path.glob("piece_*.mp4"))   # the audio is deleted after
    assert L.step(tmp_path, st, {}, None, 900.0 * 6)   # the rest: 2 pieces
    assert calls[1][4::2] == ["4", "5"] and st["bounds"][-1] == [4490.0, 5400.0]


def test_child_that_stops_part_way_keeps_its_finished_pieces(monkeypatch, tmp_path):
    calls, logs, st = setup(monkeypatch, tmp_path, child_ok=2)
    (tmp_path / "piece_002.json").write_text("[]", encoding="utf-8")   # stale, from an earlier failed try
    assert L.step(tmp_path, st, {}, None, 900.0 * 6)
    assert st["bounds"] == [[0.0, 900.0], [890.0, 1800.0]]
    assert any("piece 3: transcription failed or stopped" in m for m in logs)


def test_caught_up_does_one_piece(monkeypatch, tmp_path):
    calls, logs, st = setup(monkeypatch, tmp_path, child_ok=True)
    st["bounds"] = [[0.0, 900.0]]
    monkeypatch.setattr(L, "vod_duration", lambda vid: 900.0 + L.PIECE_S + L.LAG_S + 30)
    assert L.step(tmp_path, st, {}, None, None)
    assert calls[0][4::2] == ["1"] and len(st["bounds"]) == 2


def test_first_piece_section_never_starts_at_zero():
    """2026-12-09: a start of 0 made yt-dlp skip ffmpeg's -ss, and a still-live VOD was then read from the live edge."""
    assert L.section(0.0, 900.0) == "*0.001-900"
    assert L.section(890.0, 1800.0) == "*890-1800"
