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
