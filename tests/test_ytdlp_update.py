"""win/ytdlp_update.py: the weekly yt-dlp update keeps the new version only if it passes the smoke test."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "win"))
import ytdlp_update as yu  # noqa: E402


class FakeVenv:
    """pip and yt-dlp in a venv: `latest` is what PyPI offers; `broken` versions fail the smoke test."""

    def __init__(self, installed="2026.11.23", latest="2026.12.01", broken=(), ejs=None, bot=False):
        self.v, self.latest, self.broken, self.ejs, self.bot, self.calls = installed, latest, set(broken), ejs, bot, []

    def __call__(self, args, **kw):
        self.calls.append(args)
        if args[1:3] == ["-m", "pip"]:
            for a in args:
                if a.startswith("yt-dlp=="):
                    self.v = a.split("==")[1]
                elif a.startswith("yt-dlp-ejs=="):
                    self.ejs = a.split("==")[1]
            if "-U" in args:
                self.v = self.latest
            return NS(returncode=0, stdout="", stderr="")
        if args[1] == "-c":                  # versions()
            out = {"yt-dlp": self.v, "ejs_wanted": "0.9.0" if self.v == "2026.12.01" else "0.8.0"}
            if self.ejs:
                out["yt-dlp-ejs"] = self.ejs
            return NS(returncode=0, stdout=json.dumps(out) + "\n", stderr="")
        if "--version" in args:
            return NS(returncode=0, stdout=self.v + "\n", stderr="")
        if self.bot:
            return NS(returncode=1, stdout="", stderr="ERROR: Sign in to confirm you're not a bot")
        if self.v in self.broken:
            return NS(returncode=1, stdout="", stderr="ERROR: Unable to extract playback access token")
        if "--flat-playlist" in args:
            return NS(returncode=0, stdout=json.dumps({"id": "v1", "url": "https://www.twitch.tv/videos/1"}) + "\n", stderr="")
        return NS(returncode=0, stdout=json.dumps({"id": "v1", "formats": []}), stderr="")


@pytest.fixture(autouse=True)
def status(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNGUARD_DIR", str(tmp_path / "status"))
    return tmp_path / "status"


URL = ["https://www.twitch.tv/somechannel/videos?filter=archives"]


def test_update_kept_when_the_test_passes(tmp_path):
    f = FakeVenv()
    rec = yu.update(tmp_path / ".venv", URL, run=f)
    assert rec["result"] == "updated" and rec["version"] == "2026.12.01" and rec["previous"] == "2026.11.23"
    assert any("-J" in c and "https://www.twitch.tv/videos/1" in c for c in f.calls)   # the newest video is read too
    assert all("--no-deps" in c for c in f.calls if c[1:3] == ["-m", "pip"])          # nothing else upgraded
    assert not yu.due(tmp_path / ".venv") and yu.due(tmp_path / ".venv", now=__import__("time").time() + 8 * 86400)


def test_rolled_back_when_the_new_version_fails(tmp_path):
    f = FakeVenv(broken={"2026.12.01"}, ejs="0.8.0")
    rec = yu.update(tmp_path / ".venv", URL, run=f)
    assert rec["result"] == "rolled back" and rec["version"] == "2026.11.23" and rec["rejected"] == "2026.12.01"
    assert f.v == "2026.11.23" and f.ejs == "0.8.0" and "passes" in rec["detail"]
    saved = json.loads(yu.state_path().read_text())
    assert saved[str(tmp_path / ".venv")]["result"] == "rolled back"


def test_up_to_date_and_bot_check_is_inconclusive(tmp_path):
    assert yu.update(tmp_path / ".venv", URL, run=FakeVenv(latest="2026.11.23"))["result"] == "up to date"
    rec = yu.update(tmp_path / "v2", ["https://www.youtube.com/watch?v=abc"], run=FakeVenv(bot=True))
    assert rec["result"] == "updated" and "inconclusive" in rec["detail"]


def test_ejs_follows_the_pin_of_the_new_yt_dlp(tmp_path):
    f = FakeVenv(ejs="0.8.0")
    assert yu.update(tmp_path / ".venv", URL, run=f)["result"] == "updated" and f.ejs == "0.9.0"
