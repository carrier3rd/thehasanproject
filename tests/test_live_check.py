"""The PC's live check (deploy/pc/windows/live_pc.py live_vod). 2026-12-06: the old check read an is_live flag that
yt-dlp leaves empty in the flat archive listing, so it always said "not live" and missed the 2026-12-05 stream."""
import json
import sys
import types
from pathlib import Path

import pytest

pytest.importorskip("msvcrt")   # live_pc.py is Windows-only
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "deploy" / "pc" / "windows"))
import live_pc as L  # noqa: E402

START = 1796498352.0


def fake_run(live: bool, vod_id="2950262189", vod_start=START + 60, stream_start=START):
    def run(cmd, timeout=None):
        url = cmd[-1]
        out = types.SimpleNamespace(returncode=0, stdout="", stderr="")
        if url == L.CHANNEL_LIVE:
            if not live:
                out.returncode, out.stderr = 1, "ERROR: [twitch:stream] hasanabi: The channel is not currently live"
            else:
                out.stdout = json.dumps({"id": "123", "timestamp": stream_start, "title": "t"})
        elif url == L.CHANNEL_ARCHIVES:
            # the flat listing has no is_live / timestamp: exactly what broke the old check
            out.stdout = json.dumps({"entries": [{"id": f"v{vod_id}", "title": "stream title"}]})
        else:
            out.stdout = json.dumps({"timestamp": vod_start})
        return out
    return run


@pytest.fixture(autouse=True)
def _clear():
    L._VOD_START.clear()


def test_not_live(monkeypatch):
    monkeypatch.setattr(L.R, "run", fake_run(False))
    assert L.live_vod() is None


def test_live_finds_the_vod(monkeypatch):
    monkeypatch.setattr(L.R, "run", fake_run(True))
    info = L.live_vod()
    assert info["id"] == "v2950262189" and info["timestamp"] == START + 60 and info["title"] == "stream title"


def test_live_but_newest_vod_is_an_old_one(monkeypatch):
    monkeypatch.setattr(L.R, "run", fake_run(True, vod_start=START - 86400))
    with pytest.raises(RuntimeError):
        L.live_vod()


def test_other_error_raises(monkeypatch):
    def run(cmd, timeout=None):
        return types.SimpleNamespace(returncode=1, stdout="", stderr="ERROR: HTTP 500")
    monkeypatch.setattr(L.R, "run", run)
    with pytest.raises(RuntimeError):
        L.live_vod()
