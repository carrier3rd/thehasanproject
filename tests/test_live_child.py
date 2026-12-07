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

    def fake_run(cmd, timeout=None):
        calls.append(cmd)
        if child_ok:
            (Path(cmd[3]) / f"piece_{int(cmd[4]):03d}.json").write_text("[]", encoding="utf-8")
        return types.SimpleNamespace(returncode=0 if child_ok else 1)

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
    monkeypatch.setattr(L, "piece_main", lambda d, i, a: got.update(d=d, i=i, a=a) or 0)
    monkeypatch.setattr(sys, "argv", ["live_pc.py", "piece", "C:/x/v1", "3", "C:/x/v1/piece_003.mp4"])
    assert L.main() == 0
    assert got == {"d": Path("C:/x/v1"), "i": 3, "a": Path("C:/x/v1/piece_003.mp4")}
