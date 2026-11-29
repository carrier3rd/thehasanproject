"""Shared "is Claude available?" state for every scheduled step that calls `claude -p` (2026-11-28).

The owner's goal: everything keeps running if the Claude subscription runs out or nobody can log in again. When a
call fails because the login is out of usage, logged out, or the CLI is missing, the step records it here. Every
Claude step checks this first and, while Claude is unavailable, skips its Claude work with one log line instead of
trying again on every run. One step is let through to try again every RETRY_MIN minutes (hourly); the first success
clears the state. The jobs' other work (downloads, build, publish, backups, Reddit pulls, site builds) never waits on
it, and the site keeps serving the last results.

State file: <status dir>/claude.json, the job watchdog's folder (%RUNGUARD_DIR%, else job-status in the home folder),
so NOW.md shows it. %CLAUDE_STATE_FILE% overrides the path (tests). dgg-chat-site's site/claude_gate.py is a copy of
this file and writes the same state.

  python claude_gate.py            print the state
  python claude_gate.py clear      forget an outage by hand (the next Claude step tries at once)
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

RETRY_MIN = {"usage limit": 60, "logged out": 60, "missing": 60, "outage": 30}
CLAIM_MIN = 15          # a step let through to retry holds the others off this long
OK_EVERY_S = 600        # how often a success refreshes last_ok (a busy run makes hundreds of calls)

LIMIT_RE = re.compile(r"usage limit|rate.?limit|limit reached|hit your limit|out of extra usage|credit balance|"
                      r"billing|quota", re.I)
AUTH_RE = re.compile(r"not logged in|/login|invalid api key|authenticat|oauth|token (has )?expired|unauthori[sz]ed|"
                     r"forbidden|does not have access|access denied", re.I)
OUTAGE_RE = re.compile(r"overloaded|api error: 5\d\d|internal server error|service unavailable|bad gateway|"
                       r"connection error|ECONNRESET|ETIMEDOUT|fetch failed", re.I)


class Unavailable(Exception):
    """Claude can't be used right now (usage limit, logged out, CLI missing, outage): skip the Claude work."""


def path() -> Path:
    if os.environ.get("CLAUDE_STATE_FILE"):
        return Path(os.environ["CLAUDE_STATE_FILE"])
    d = os.environ.get("RUNGUARD_DIR") or os.path.join(os.path.expanduser("~"), "job-status")
    return Path(d) / "claude.json"


def iso(t: float | None = None) -> str:
    return dt.datetime.fromtimestamp(time.time() if t is None else t).isoformat(timespec="seconds")


def _t(s) -> float | None:
    try:
        return dt.datetime.fromisoformat(s).timestamp()
    except (TypeError, ValueError):
        return None


def read() -> dict:
    try:
        d = json.loads(path().read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(d: dict) -> None:
    p = path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(d, indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
    except OSError:          # the state is a convenience: a job never fails because it can't be written
        pass


def classify(text: str = "", status=None, error: str | None = None) -> str | None:
    """What a failed call means: 'usage limit', 'logged out', 'outage' (Anthropic's side, retried sooner) or None
    (a problem with this one request: the caller handles it as before)."""
    error = (error or "").lower()
    if error in ("rate_limit", "billing_error") or status == 429:
        return "usage limit"
    if error in ("authentication_failed", "oauth_org_not_allowed") or status in (401, 403):
        return "logged out"
    text = str(text or "")
    if LIMIT_RE.search(text):
        return "usage limit"
    if AUTH_RE.search(text):
        return "logged out"
    if (isinstance(status, int) and status >= 500) or error in ("server_error", "overloaded_error") \
            or OUTAGE_RE.search(text):
        return "outage"
    return None


def blocked(source: str, now: float | None = None) -> str | None:
    """None if `source` may call Claude now; else one line saying why not. While Claude is unavailable, the first
    step after the retry time is let through (and holds the others off for CLAIM_MIN minutes)."""
    now = time.time() if now is None else now
    d = read()
    if d.get("available", True):
        return None
    nxt = _t(d.get("next_try")) or 0
    if now >= nxt:
        d.update(next_try=iso(now + CLAIM_MIN * 60), trying=source, tried_at=iso(now))
        _write(d)
        return None
    return (f"Claude unavailable since {d.get('since', '?')[:16].replace('T', ' ')} ({d.get('kind')}: "
            f"{str(d.get('detail') or '')[:120]}); skipping, next try after {d.get('next_try', '?')[11:16]}")


def unavailable(kind: str, detail: str, source: str, now: float | None = None) -> dict:
    """Record a failed call. Returns the new state."""
    now = time.time() if now is None else now
    d = read()
    if d.get("available", True):
        d = {"available": False, "since": iso(now), "fails": 0, "last_ok": d.get("last_ok"),
             "last_ok_source": d.get("last_ok_source")}
    d.update(kind=kind, detail=" ".join(str(detail).split())[:300], source=source, last_fail=iso(now),
             fails=int(d.get("fails") or 0) + 1, next_try=iso(now + RETRY_MIN.get(kind, 60) * 60))
    d.pop("trying", None)
    _write(d)
    return d


def available(source: str, now: float | None = None) -> None:
    """Record a successful call: clears an outage at once; otherwise refreshes last_ok every few minutes."""
    now = time.time() if now is None else now
    d = read()
    if d.get("available", True) and now - (_t(d.get("last_ok")) or 0) < OK_EVERY_S:
        return
    out = {"available": True, "last_ok": iso(now), "last_ok_source": source}
    if not d.get("available", True):
        out["last_outage"] = {k: d.get(k) for k in ("since", "kind", "detail", "fails")} | {"ended": iso(now)}
    elif d.get("last_outage"):
        out["last_outage"] = d["last_outage"]
    _write(out)


def token_file() -> Path:
    return Path(os.environ.get("CLAUDE_TOKEN_FILE") or Path.home() / ".config" / "claude-code" / "oauth-token")


def login_env(env: dict) -> dict:
    """The environment for a `claude -p` child, with the long-lived login token if one is saved.

    The ordinary login (`claude` then /login) lasts about 30 days and then needs a person at a browser. A token from
    `claude setup-token` lasts a year: save it (one line) in ~/.config/claude-code/oauth-token and every Claude step
    uses it (CLAUDE_CODE_OAUTH_TOKEN). An empty or missing file means: use the ordinary login."""
    try:
        tok = token_file().read_text(encoding="utf-8").strip()
    except OSError:
        tok = ""
    if tok and not env.get("CLAUDE_CODE_OAUTH_TOKEN"):
        env["CLAUDE_CODE_OAUTH_TOKEN"] = tok
    return env


def find_cli(name: str = "claude") -> str | None:
    """Full path of the claude CLI, or None. Looks in ~/.local/bin (where its installer puts it) and PATH."""
    return shutil.which(name, path=str(Path.home() / ".local" / "bin") + os.pathsep + os.environ.get("PATH", ""))


def summary(now: float | None = None) -> str:
    """One line for NOW.md and the logs."""
    d = read()
    if not d:
        return "no Claude call recorded yet"
    if d.get("available", True):
        s = f"available (last success {str(d.get('last_ok') or '?')[:16].replace('T', ' ')}, {d.get('last_ok_source')})"
        lo = d.get("last_outage")
        if lo:
            s += (f"; last outage {str(lo.get('since'))[:16].replace('T', ' ')} to "
                  f"{str(lo.get('ended'))[:16].replace('T', ' ')} ({lo.get('kind')})")
        return s
    return (f"UNAVAILABLE since {d.get('since', '?')[:16].replace('T', ' ')}: {d.get('kind')} ({d.get('detail')}); "
            f"failed {d.get('fails')} time(s), last by {d.get('source')} at {str(d.get('last_fail'))[11:16]}; "
            f"Claude steps skip until {str(d.get('next_try'))[:16].replace('T', ' ')}, then one tries again")


if __name__ == "__main__":
    if sys.argv[1:] == ["clear"]:
        _write({"available": True, "last_ok": read().get("last_ok"), "cleared_by_hand": iso()})
        print("cleared")
    print(f"{path()}: {summary()}")
