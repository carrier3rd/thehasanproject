"""Every scheduled step that calls Claude fails soft when Claude can't be used (owner, 2026-11-28: "everything is able
to work unimpeded" if the subscription runs out or nobody can log in): one log line, exit 0, nothing half-written,
caches intact, the other work of the same job still done, and the shared state (claude_gate.py) holds every Claude
step off until its hourly retry instead of a retry storm. Claude is never really called: the CLI is faked, made
missing, or (one test) the real CLI is pointed at an empty config folder, which is exactly "logged out"."""
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import claude_gate
import reel
from conftest import REPO, run
from test_features import feat  # noqa: F401  (fixture)

WEEK = "2026-11-01"
# the real output of `claude -p --output-format stream-json --verbose` when logged out (Claude Code 2.1.332, captured
# 2026-11-28 with CLAUDE_CONFIG_DIR pointing at an empty folder), trimmed to the fields that matter
LOGGED_OUT = "\n".join(json.dumps(x) for x in [
    {"type": "system", "subtype": "init", "apiKeySource": "none"},
    {"type": "assistant", "message": {"model": "<synthetic>", "content": [{"type": "text",
     "text": "Not logged in \u00b7 Please run /login"}]}, "error": "authentication_failed", "is_api_error_message": True},
    {"type": "result", "subtype": "success", "is_error": True, "api_error_status": None,
     "result": "Not logged in \u00b7 Please run /login", "terminal_reason": "api_error"}]) + "\n"


def missing(*a, **k):
    raise FileNotFoundError(2, "The system cannot find the file specified")


class Proc:
    def __init__(self, stdout="", stderr="", returncode=1):
        self.stdout, self.stderr, self.returncode = stdout, stderr, returncode


@pytest.fixture()
def sub(project, tmp_path):
    from common import load_config
    alt = tmp_path / "proj"
    shutil.copytree(project[0], alt)
    cfg = load_config(alt / "config.yaml")
    cfg["reel"] = {**(cfg.get("reel") or {}), "backend": "subscription", "cli_workers": 2}
    return alt, cfg


def cached(cfg) -> list:
    return [p for p in reel.root(cfg).rglob("*.json") if p.parent.name in ("screen", "judge", "fact", "chat", "verify")]


# ---------------------------------------------------------------- the shared state
@pytest.mark.parametrize("text,status,error,kind", [
    ("Not logged in \u00b7 Please run /login", None, "authentication_failed", "logged out"),
    ("Invalid API key \u00b7 Please run /login", None, None, "logged out"),
    ("OAuth token has expired. Please obtain a new token or refresh your existing token.", 401, None, "logged out"),
    ("Claude AI usage limit reached|1796000000", None, None, "usage limit"),
    ("You've hit your limit \u00b7 resets 3pm (America/New_York)", None, "rate_limit", "usage limit"),
    ("5-hour limit reached \u2219 resets 9pm", None, None, "usage limit"),
    ("API Error: 529 Overloaded", 529, None, "outage"),
    ("The prompt is too long", 400, None, None),           # this request's own problem: handled as before
])
def test_classify(text, status, error, kind):
    assert claude_gate.classify(text, status, error) == kind


def test_state_backs_off_lets_one_step_through_and_clears_on_success():
    t0 = 1_800_000_000
    assert claude_gate.blocked("a", now=t0) is None                       # nothing recorded: go ahead
    claude_gate.unavailable("logged out", "Not logged in", "reel.py fact", now=t0)
    why = claude_gate.blocked("b", now=t0 + 600)
    assert why.startswith("Claude unavailable since") and "logged out" in why
    assert claude_gate.blocked("c", now=t0 + 3601) is None                # the hourly retry: one step goes
    assert claude_gate.blocked("d", now=t0 + 3700) is not None            # ...and holds the others off meanwhile
    claude_gate.unavailable("logged out", "Not logged in", "c", now=t0 + 3610)
    d = claude_gate.read()
    assert d["fails"] == 2 and d["since"] == claude_gate.iso(t0)          # same outage, counted
    claude_gate.available("e", now=t0 + 9000)
    d = claude_gate.read()
    assert d["available"] and d["last_outage"]["kind"] == "logged out" and claude_gate.blocked("f") is None
    assert "available" in claude_gate.summary() and "last outage" in claude_gate.summary()


# ---------------------------------------------------------------- reel.run_cli (reel, features, chatflags, report_tags)
REQS = [(f"k{i}", "system", "user", None) for i in range(4)]


def test_run_cli_with_the_cli_missing(sub, monkeypatch):
    _, cfg = sub
    monkeypatch.setattr("subprocess.run", missing)
    with pytest.raises(reel.UsageLimit):
        reel.run_cli(cfg, reel.settings(cfg), "screen", REQS)
    d = claude_gate.read()
    assert d["available"] is False and d["kind"] == "missing" and not cached(cfg)


def test_run_cli_logged_out_caches_nothing_and_later_calls_skip(sub, monkeypatch):
    _, cfg = sub
    calls = []
    monkeypatch.setattr("subprocess.run", lambda *a, **k: calls.append(1) or Proc(LOGGED_OUT))
    with pytest.raises(reel.UsageLimit):
        reel.run_cli(cfg, reel.settings(cfg), "screen", REQS)
    assert claude_gate.read()["kind"] == "logged out" and not cached(cfg)
    n = len(calls)
    with pytest.raises(reel.UsageLimit, match="skipped"):                 # the next step: no call at all
        reel.run_cli(cfg, reel.settings(cfg), "fact", REQS)
    assert len(calls) == n


def test_run_cli_outage_is_not_cached_as_an_attempt(sub, monkeypatch):
    _, cfg = sub
    ev = {"type": "result", "subtype": "success", "is_error": True, "api_error_status": 529, "result": "API Error: 529 Overloaded"}
    monkeypatch.setattr("subprocess.run", lambda *a, **k: Proc(json.dumps(ev) + "\n"))
    with pytest.raises(reel.UsageLimit):
        reel.run_cli(cfg, {**reel.settings(cfg), "cli_workers": 1}, "screen", REQS)
    assert claude_gate.read()["kind"] == "outage" and not cached(cfg)   # retried later, never "failed twice"
    # the CLI crashing with no output is not cached either
    claude_gate._write({"available": True})
    monkeypatch.setattr("subprocess.run", lambda *a, **k: Proc("", "segfault"))
    with pytest.raises(reel.UsageLimit):
        reel.run_cli(cfg, {**reel.settings(cfg), "cli_workers": 1}, "screen", REQS)
    assert not cached(cfg)


@pytest.mark.skipif(not claude_gate.find_cli(), reason="the claude CLI is not installed here")
def test_the_real_cli_logged_out(sub, monkeypatch, tmp_path):
    """The real claude CLI with an empty config folder: logged out, as after the login expires. Costs nothing (it
    fails before any request) and never touches the real login."""
    _, cfg = sub
    empty = tmp_path / "no-login"
    empty.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(empty))
    with pytest.raises(reel.UsageLimit):
        reel.run_cli(cfg, {**reel.settings(cfg), "cli_workers": 1}, "screen", REQS[:1])
    assert claude_gate.read()["kind"] == "logged out" and not cached(cfg)


def test_reel_build_and_lowfill_without_claude(sub, monkeypatch):
    root, cfg = sub
    monkeypatch.setattr("subprocess.run", missing)
    assert reel.build(cfg, WEEK, yes=True) == "limit"
    assert not (root / "reels" / f"{WEEK}.json").exists() and not cached(cfg)
    assert reel.build(cfg, WEEK, yes=True) == "limit"                    # skipped by the shared state this time


def test_features_still_publishes_without_claude(feat, monkeypatch):
    import features
    cfg, _fake = feat
    monkeypatch.setattr("subprocess.run", missing)
    rep = features.run(cfg)
    assert rep["stopped"] == "usage limit" and "published" in rep       # the free parts are still published
    assert claude_gate.read()["kind"] == "missing"


def test_chatflags_and_report_tags_without_claude(sub, monkeypatch):
    import chatflags
    import report_tags
    _, cfg = sub
    monkeypatch.setattr("subprocess.run", missing)
    assert chatflags.run(cfg) in ("limit", "done", "nothing")            # never an exception
    assert chatflags.verify(cfg) in ("limit", "done", "nothing", "more")
    assert report_tags.run(cfg) in ("limit", "nothing", "done")


# ---------------------------------------------------------------- latest.py and whole scripts with no claude on PATH
def test_latest_keeps_the_home_page_section(sub, monkeypatch):
    import latest
    root, cfg = sub
    feat = root / cfg["paths"]["features"] if "features" in cfg["paths"] else root / "features"
    feat.mkdir(exist_ok=True)
    (feat / "latest.json").write_text('{"video_id": "old", "upload_date": "20261001"}', encoding="utf-8")
    cfg["latest"] = {"claude_bin": str(root / "no-such-claude.exe")}
    monkeypatch.setattr(latest.shutil, "which", lambda *a, **k: None)
    assert latest.build(cfg, None, False) == 0
    assert json.loads((feat / "latest.json").read_text(encoding="utf-8"))["video_id"] == "old"
    assert claude_gate.read()["kind"] == "missing"
    assert latest.build(cfg, None, False) == 0                           # skipped by the shared state, still 0


def no_claude_env(monkeypatch, tmp_path):
    """A child process that can't find claude: home folder without ~/.local/bin, PATH with only Windows' own folders."""
    home = tmp_path / "home"
    home.mkdir()
    for k in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(k, str(home))
    win = os.environ.get("SystemRoot", r"C:\Windows")
    monkeypatch.setenv("PATH", os.pathsep.join([str(Path(sys.executable).parent), win, os.path.join(win, "System32")]))


@pytest.mark.parametrize("script,args,expect", [
    ("reel.py", ["build", "--week", WEEK, "--yes"], "reel: limit"),
    ("reel.py", ["lowfill", "--minutes", "1"], "reel lowfill:"),
    ("report_tags.py", ["run"], "report_tags:"),
    ("chatflags.py", ["run"], ""),
    ("latest.py", [], ""),
])
def test_scripts_exit_0_with_no_claude_on_path(sub, monkeypatch, tmp_path, script, args, expect):
    root, _ = sub
    no_claude_env(monkeypatch, tmp_path)
    r = run(root, script, *args, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert expect in r.stdout and "Traceback" not in r.stderr


def test_features_script_publishes_with_no_claude_on_path(sub, monkeypatch, tmp_path):
    root, _ = sub
    no_claude_env(monkeypatch, tmp_path)
    r = run(root, "features.py", "run", check=False)
    assert r.returncode == 0 and "Traceback" not in r.stderr, r.stderr[-800:]
    rep = json.loads(r.stdout[r.stdout.index("{"):])
    assert rep["stopped"] in (None, "usage limit") and rep.get("published") is not None


# ---------------------------------------------------------------- the site
def test_site_says_pending_instead_of_catching_up(project):
    from fastapi.testclient import TestClient
    from webcore import create_app
    _, cfg = project
    pub = TestClient(create_app(cfg, "public"))
    before = pub.get("/api/status").json()
    assert before["paused_since"] is None and all(x["state"] != "paused" for x in before["items"])
    claude_gate.unavailable("logged out", "Not logged in - secret detail", "reel.py fact")
    st = pub.get("/api/status").json()
    assert st["paused_since"] == claude_gate.read()["since"][:10]
    keys = {x["key"]: x for x in st["items"]}
    assert keys["streams"]["state"] == "current"                          # transcripts and search: unaffected
    paused = [x for x in st["items"] if x["state"] == "paused"]
    assert paused and all("pending" in x["note"] for x in paused)
    assert "secret detail" not in json.dumps(st) and "logged out" not in json.dumps(st)   # never the error text
    assert st["behind"] == sum(1 for x in st["items"] if x["state"] in ("working", "paused"))
    assert "Fact-checks for this stream are pending" in pub.get("/thisweek.html").text


def test_a_saved_year_long_token_is_passed_to_claude(sub, monkeypatch, tmp_path):
    _, cfg = sub
    seen = []
    monkeypatch.setattr("subprocess.run", lambda args, env=None, **k: seen.append(env) or Proc(LOGGED_OUT))
    with pytest.raises(reel.UsageLimit):
        reel.run_cli(cfg, {**reel.settings(cfg), "cli_workers": 1}, "screen", REQS[:1])
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in seen[-1]                       # none saved: the ordinary login
    tok = tmp_path / "tok"
    tok.write_text("sk-ant-oat01-test\n")
    monkeypatch.setenv("CLAUDE_TOKEN_FILE", str(tok))
    claude_gate._write({"available": True})
    with pytest.raises(reel.UsageLimit):
        reel.run_cli(cfg, {**reel.settings(cfg), "cli_workers": 1}, "screen", REQS[:1])
    assert seen[-1]["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-test" and "ANTHROPIC_API_KEY" not in seen[-1]
