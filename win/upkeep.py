"""Upkeep checks for the job watchdog: the things that need a person eventually (2026-11-28).

The owner's goal: the background jobs keep working with nobody (and no Claude session) looking after them. These
checks run in every watchdog pass (win/runguard.py) and write to NOW.md; a problem also becomes a warning in
HALF-RUNS.md, closed by itself when the problem is gone. What each warning means and how to fix it by hand is in
AUTONOMY.md in the private repo.

  - disk: free space on each data drive, and days until full at the growth of the last 7 days. Warns under 15% or
    30 GB free, or when it would be full within 21 days.
  - backup: the last good encrypted backup (logs/backup-status.json). Warns after 2 days without one.
  - claude: the shared "is Claude available?" state (pipeline/claude_gate.py). Warns after 6 hours unavailable.
    claude-login: when the login the jobs use runs out (about 30 days after signing in, unless a year-long token
    from `claude setup-token` is saved). Warns 14 days before.
  - tailscale: this machine's key expiry (`tailscale status --json`, once a day). Warns 30 days before.
  - yt-dlp: the weekly update (win/ytdlp_update.py). Warns when the last update was rolled back or the test failed.
  - logs: job logs that only grow are moved to NAME.1 past 20 MB (one old copy kept), dated hub logs are deleted
    after 120 days. Not a warning.

Every check is best effort: one that fails says so in NOW.md and never stops the pass.
"""
from __future__ import annotations

import datetime as dt
import glob
import importlib.util
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

HUB = Path(__file__).resolve().parent.parent
HOME = Path.home()
DISK_MIN_FRAC, DISK_MIN_BYTES, DISK_DAYS = 0.15, 30e9, 21
DISK_EVERY_S, DISK_KEEP_S, DISK_SPAN_S = 3600, 30 * 86400, 7 * 86400
BACKUP_MAX_S = 2 * 86400
CLAUDE_WARN_S = 6 * 3600
CLAUDE_LOGIN_WARN_DAYS = 14
TAILSCALE_EVERY_S, TAILSCALE_WARN_DAYS = 86400, 30
TAILSCALE = r"C:\Program Files\Tailscale\tailscale.exe"
LOG_MAX = 20 << 20
# append-only job logs (their writers open them per line or per step, so a rename between runs is safe; one that is
# open just now is left for the next pass). Daemon logs rotate themselves at restart (keep_running.py, 50 MB).
LOG_GLOBS = ["~/socialscope_data/*.out", "~/socialscope_data/*.log", "~/vod-archive/logs/*.log",
             "{hub}/logs/*.log"]
DATED_LOG = "{hub}/logs/hub-????-??-??.log"
DATED_KEEP_DAYS = 120


def _gate():
    """pipeline/claude_gate.py, loaded by path (adding pipeline/ to sys.path would shadow modules here)."""
    p = HUB / "pipeline" / "claude_gate.py"
    spec = importlib.util.spec_from_file_location("claude_gate", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def gb(b: float) -> str:
    return f"{b / 1e9:,.0f} GB" if b >= 10e9 else f"{b / 1e9:,.1f} GB"


def when(t: float | None) -> str:
    return dt.datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M") if t else "never"


def check(key: str, label: str, text: str, warn: str | None = None) -> dict:
    return {"key": key, "label": label, "text": text, "warn": warn}


# ---------------------------------------------------------------- disk
def drives(paths=None) -> dict[str, str]:
    """drive -> a folder on it, for the folders the jobs write to."""
    out = {}
    for p in paths or [HUB, HOME / "socialscope_data", HOME / "vod-archive", HOME]:
        p = Path(p)
        if p.exists():
            out.setdefault(os.path.splitdrive(str(p.resolve()))[0].upper() or str(p), str(p))
    return out


def growth(samples: list, now: float) -> float | None:
    """Bytes used per day over the last DISK_SPAN_S (least squares on free space), None with under 12 h of data."""
    pts = [(t, f) for t, f in samples if t >= now - DISK_SPAN_S]
    if len(pts) < 3 or pts[-1][0] - pts[0][0] < 12 * 3600:
        return None
    n = len(pts)
    mt, mf = sum(t for t, _ in pts) / n, sum(f for _, f in pts) / n
    var = sum((t - mt) ** 2 for t, _ in pts)
    if not var:
        return None
    slope = sum((t - mt) * (f - mf) for t, f in pts) / var        # free bytes per second (negative while filling)
    return -slope * 86400


def disk(st: dict, now: float, usage=shutil.disk_usage, paths=None) -> list[dict]:
    mem = st.setdefault("disk", {})
    out = []
    for drv, folder in drives(paths).items():
        u = usage(folder)
        s = mem.setdefault(drv, [])
        if not s or now - s[-1][0] >= DISK_EVERY_S:
            s.append([now, u.free])
        mem[drv] = [x for x in s if x[0] >= now - DISK_KEEP_S]
        rate = growth(mem[drv], now)
        frac = u.free / u.total if u.total else 1
        text = f"{gb(u.free)} free of {gb(u.total)} ({frac:.0%})"
        days = None
        if rate is not None:
            if rate > 0.05e9:
                days = u.free / rate
                text += f"; using about {gb(rate)} a day, full in about {days:,.0f} days"
            else:
                text += "; not growing (last 7 days)"
        else:
            text += "; growth: not enough history yet"
        warn = None
        if frac < DISK_MIN_FRAC or u.free < DISK_MIN_BYTES:
            warn = f"{drv} is low on space: {text}. Free some space (AUTONOMY.md: 'Disk nearly full')."
        elif days is not None and days < DISK_DAYS:
            warn = f"{drv} will be full in about {days:,.0f} days at the current growth: {text}."
        out.append(check(f"disk-{drv.rstrip(':').lower()}", f"Disk {drv.rstrip(':')}", text, warn))
    return out


# ---------------------------------------------------------------- backup
def backup(now: float, hub: Path = HUB) -> list[dict]:
    p = hub / "logs" / "backup-status.json"
    if not p.exists():
        return []                       # this machine does not run the backup
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return [check("backup", "Backup", f"status unreadable ({e})", f"backup status file unreadable: {p}")]
    last = d.get("last_ok") or 0
    errs = [f"{r}: {v.get('error')}" for r, v in (d.get("repos") or {}).items() if isinstance(v, dict) and v.get("error")]
    text = f"last good backup {when(last)}" + (f"; error: {'; '.join(errs)[:200]}" if errs else "")
    warn = None
    if now - last > BACKUP_MAX_S:
        warn = f"no good backup for {(now - last) / 86400:.1f} days (last {when(last)})" + \
               (f"; error: {'; '.join(errs)[:300]}" if errs else "") + ". AUTONOMY.md: 'Backup failing'."
    return [check("backup", "Backup (restic to Google Drive)", text, warn)]


# ---------------------------------------------------------------- Claude
def claude(now: float, gate=None) -> list[dict]:
    try:
        gate = gate or _gate()
        d = gate.read()
    except Exception as e:  # noqa: BLE001
        return [check("claude", "Claude", f"state unreadable ({e})")]
    text = gate.summary()
    warn = None
    since = gate._t(d.get("since")) if not d.get("available", True) else None
    if since and now - since > CLAUDE_WARN_S:
        warn = (f"Claude has been unavailable since {d['since'][:16].replace('T', ' ')} ({d.get('kind')}: "
                f"{str(d.get('detail'))[:150]}). Fact-checks, summaries and glossary definitions are paused; "
                "everything else runs. AUTONOMY.md: 'Claude stopped working'.")
    return [check("claude", "Claude (claude -p)", text, warn)] + claude_login(now, gate)


def claude_login(now: float, gate=None, creds: Path | None = None) -> list[dict]:
    """When the jobs' Claude login runs out. Only expiry times are read from the credentials file, never a token."""
    gate = gate or _gate()
    tf = gate.token_file()
    try:
        has_token = bool(tf.read_text(encoding="utf-8").strip())
    except OSError:
        has_token = False
    if has_token:
        return [check("claude-login", "Claude login", f"long-lived token from `claude setup-token` in {tf} "
                      "(valid about a year from when it was made)")]
    p = creds or HOME / ".claude" / ".credentials.json"
    try:
        o = json.loads(p.read_text(encoding="utf-8")).get("claudeAiOauth") or {}
    except (OSError, ValueError):
        return [check("claude-login", "Claude login", "no saved login found")]
    exp = o.get("refreshTokenExpiresAt")
    if not isinstance(exp, (int, float)):
        return [check("claude-login", "Claude login", "ordinary login (expiry not recorded)")]
    exp = exp / 1000 if exp > 1e11 else exp
    days = (exp - now) / 86400
    text = f"ordinary login, needs signing in again by {when(exp)} (in {days:,.0f} days)"
    warn = None
    if days < CLAUDE_LOGIN_WARN_DAYS:
        warn = (f"the Claude login the jobs use runs out {when(exp)} (in {days:,.0f} days). Make a year-long token "
                "with `claude setup-token` and save it in " + str(tf) + ". AUTONOMY.md: 'Claude login'.")
    return [check("claude-login", "Claude login", text, warn)]


# ---------------------------------------------------------------- Tailscale
def tailscale(st: dict, now: float, runner=subprocess.run) -> list[dict]:
    mem = st.setdefault("tailscale", {})
    if now - mem.get("t", 0) >= TAILSCALE_EVERY_S:
        mem["t"] = now
        try:
            r = runner([TAILSCALE, "status", "--json"], capture_output=True, text=True, timeout=30)
            j = json.loads(r.stdout)
            mem["expiry"] = (j.get("Self") or {}).get("KeyExpiry")
            mem["error"] = None
        except Exception as e:  # noqa: BLE001
            mem["error"] = str(e)[:150]
    if mem.get("error"):
        return [check("tailscale", "Tailscale key", f"could not read ({mem['error']})")]
    exp = mem.get("expiry")
    if not exp or exp.startswith("0001"):
        return [check("tailscale", "Tailscale key", "key expiry disabled (never expires)")]
    try:
        t = dt.datetime.fromisoformat(exp.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return [check("tailscale", "Tailscale key", f"expiry {exp}")]
    days = (t - now) / 86400
    text = f"expires {when(t)[:10]} (in {days:,.0f} days)"
    warn = None
    if days < TAILSCALE_WARN_DAYS:
        warn = (f"this machine's Tailscale key expires {when(t)[:10]} (in {days:,.0f} days); then ssh between the "
                "machines stops. AUTONOMY.md: 'Tailscale key expiry'.")
    return [check("tailscale", "Tailscale key", text, warn)]


# ---------------------------------------------------------------- yt-dlp
def ytdlp(status_dir: Path) -> list[dict]:
    p = status_dir / "ytdlp-update.json"
    if not p.exists():
        return []
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for venv, r in sorted(d.items()):
        name = Path(venv).parent.name or venv
        text = f"{r.get('version')} ({r.get('result')}, {str(r.get('t', ''))[:16].replace('T', ' ')})"
        warn = None
        if r.get("result") in ("rolled back", "test failed"):
            warn = (f"yt-dlp in {venv}: {r.get('result')}: {str(r.get('detail'))[:200]}. Downloads keep the "
                    f"version that worked ({r.get('version')}); the next weekly update tries again. "
                    "AUTONOMY.md: 'Downloads failing'.")
        out.append(check(f"ytdlp-{name}", f"yt-dlp ({name})", text, warn))
    return out


# ---------------------------------------------------------------- logs
def trim_logs(now: float, hub: Path = HUB, globs=None, dated=None, keep_days=DATED_KEEP_DAYS) -> list[str]:
    """Bound the job logs: past LOG_MAX a log moves to NAME.1 (replacing the older copy); dated hub logs older than
    keep_days are deleted. Returns what was done."""
    done = []
    for pat in globs or LOG_GLOBS:
        for f in glob.glob(os.path.expanduser(pat.format(hub=hub))):
            try:
                if os.path.getsize(f) > LOG_MAX:
                    os.replace(f, f + ".1")
                    done.append(f"moved {os.path.basename(f)} to {os.path.basename(f)}.1")
            except OSError:
                pass                    # open just now: the next pass tries again
    for f in glob.glob(os.path.expanduser((dated or DATED_LOG).format(hub=hub))):
        try:
            if now - os.path.getmtime(f) > keep_days * 86400:
                os.remove(f)
                done.append(f"deleted {os.path.basename(f)}")
        except OSError:
            pass
    return done


def run_all(st: dict, now: float, status_dir: Path, backups: bool = True, claude_jobs: bool = True) -> list[dict]:
    """backups / claude_jobs: whether this machine runs the backup (the hourly hub job) and any Claude job; the GPU
    PC runs neither, so it shows neither (its old backup status file would only raise a false warning)."""
    out = []
    for name, fn in (("disk", lambda: disk(st, now)), ("backup", lambda: backup(now) if backups else []),
                     ("claude", lambda: claude(now) if claude_jobs else []),
                     ("tailscale", lambda: tailscale(st, now)), ("yt-dlp", lambda: ytdlp(status_dir))):
        try:
            out += fn()
        except Exception as e:  # noqa: BLE001
            out.append(check(name, name, f"check failed: {e}"))
    try:
        done = trim_logs(now)
        if done:
            st.setdefault("log_trims", []).extend(f"{when(now)} {d}" for d in done)
            st["log_trims"] = st["log_trims"][-20:]
    except Exception:  # noqa: BLE001
        pass
    return out
