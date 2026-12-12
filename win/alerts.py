"""Push alerts for the job watchdog (added Dec 11 2026; owner: "got ntfy. yes to healthchecks").

Why: the watchdog wrote HALF-RUNS.md and NOW.md, but nobody heard about a half run unless they looked, and nothing
noticed when the watchdog itself stopped (PC off, asleep, task broken). Comparison with other tools:
~/.claude/skills/watchdog/reference/prior-art.md.

Two things, both optional and both off until the settings file exists:
  - ntfy: one phone push per NEW half run or near-limit warning found by a watch pass (not for planned-shutdown
    snapshots, not for repeats folded into an existing entry). At most MAX_PER_PASS per pass, then one summary.
  - Healthchecks: a success ping at the end of every watch pass. If pings stop, Healthchecks alerts (set its own ntfy
    integration to the same topic, so that alert reaches the phone too).

Settings: <status folder>/alerts.json (runlog.status_dir(), outside git), e.g.
  {"machine": "pc", "ntfy_url": "https://ntfy.sh/<long random topic>", "hc_ping_url": "https://hc-ping.com/<uuid>"}
Either URL may be missing. The file is private: the topic and the ping URL are the only "keys" these services have.

Commands:
  python win/alerts.py init --machine pc        make the file with a new random ntfy topic (prints the topic: the
                                                owner subscribes to it in the app)
  python win/alerts.py set-hc                   read a Healthchecks ping URL from the clipboard into the file, without
                                                printing it (so it never has to be pasted anywhere)
  python win/alerts.py test                     send one test push and one ping
Network failures are swallowed: an alert problem must never break a watchdog pass.
"""
import json
import os
import secrets
import subprocess
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import runlog  # noqa: E402

MAX_PER_PASS = 5
TIMEOUT = 10
QUIET_KINDS = ("planned-shutdown",)


def settings_path(d: str | None = None) -> Path:
    return Path(d or runlog.status_dir()) / "alerts.json"


def load(d: str | None = None) -> dict:
    try:
        return json.loads(settings_path(d).read_text(encoding="utf-8-sig"))
    except Exception:
        return {}


def save(cfg: dict, d: str | None = None) -> None:
    p = settings_path(d)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def _post(url: str, body: str, headers: dict | None = None, opener=None) -> bool:
    try:
        req = urllib.request.Request(url, data=body.encode("utf-8"), headers=headers or {}, method="POST")
        (opener or urllib.request.urlopen)(req, timeout=TIMEOUT).close()
        return True
    except Exception:
        return False


def push(cfg: dict, title: str, body: str, priority: str = "default", tags: str = "", opener=None) -> bool:
    url = cfg.get("ntfy_url")
    if not url:
        return False
    # Header values must be latin-1; titles here are plain ASCII job names, but be safe.
    h = {"Title": title.encode("ascii", "replace").decode(), "Priority": priority}
    if tags:
        h["Tags"] = tags
    return _post(url, body[:900], h, opener)


def ping(cfg: dict, opener=None) -> bool:
    url = cfg.get("hc_ping_url")
    return bool(url) and _post(url, "", None, opener)


def describe(e: dict) -> tuple[str, str, str]:
    """(title, body, priority) for one watchdog entry. Only the job name, kind, reason and what happens next: no file
    contents."""
    kind = e.get("kind", "half-run")
    warn = kind == "warning"
    title = f"{'Near limit' if warn else 'Half run'}: {e.get('name') or e.get('job')}"
    nxt = "the watchdog may restart it (resumable)" if e.get("resumable") else "needs a person (not resumable)"
    body = f"{e.get('reason') or kind}\nstarted {e.get('started') or '?'}\n{'' if warn else nxt}".strip()
    return title, body[:400], "default" if warn else "high"


def notify_new(cfg: dict, before_ids: set, entries: list, opener=None) -> int:
    """Push the entries a pass added. Returns how many pushes were sent."""
    new = [e for e in entries if e.get("id") not in before_ids and e.get("kind") not in QUIET_KINDS]
    if not new or not cfg.get("ntfy_url"):
        return 0
    m = cfg.get("machine", "?")
    sent = 0
    for e in new[:MAX_PER_PASS]:
        title, body, pr = describe(e)
        sent += push(cfg, f"[{m}] {title}", body, pr, "warning", opener)
    if len(new) > MAX_PER_PASS:
        sent += push(cfg, f"[{m}] {len(new) - MAX_PER_PASS} more", "See HALF-RUNS.md on that machine.", "high",
                     "warning", opener)
    return sent


def _main(argv) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    cfg = load()
    if argv[0] == "init":
        machine = argv[argv.index("--machine") + 1] if "--machine" in argv else cfg.get("machine", "pc")
        cfg["machine"] = machine
        if not cfg.get("ntfy_url"):
            cfg["ntfy_url"] = "https://ntfy.sh/jobwatch-" + secrets.token_urlsafe(18).replace("_", "x").replace("-", "y")
        save(cfg)
        print(f"settings: {settings_path()}\nntfy topic: {cfg['ntfy_url'].rsplit('/', 1)[1]}")
        return 0
    if argv[0] == "set-hc":
        r = subprocess.run(["powershell", "-NoProfile", "-Command", "Get-Clipboard"], capture_output=True, text=True)
        url = r.stdout.strip()
        if not url.startswith("https://hc-ping.com/") and not url.startswith("https://healthchecks.io/"):
            print("the clipboard does not hold a Healthchecks ping URL (it should start https://hc-ping.com/)")
            return 1
        cfg["hc_ping_url"] = url
        save(cfg)
        print(f"saved to {settings_path()} (not printed); a ping now: {'ok' if ping(cfg) else 'FAILED'}")
        return 0
    if argv[0] == "test":
        print("push:", "ok" if push(cfg, f"[{cfg.get('machine', '?')}] Watchdog alerts work",
                                    "Test from win/alerts.py. Half runs will arrive like this.", "default", "white_check_mark")
              else "not sent (no ntfy_url or network error)")
        print("ping:", "ok" if ping(cfg) else "not sent (no hc_ping_url or network error)")
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
