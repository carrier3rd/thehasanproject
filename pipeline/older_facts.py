"""Fact-checks for the older streams (YouTube re-uploads from before the weekly reels), sparingly (owner, 2026-11-29).

  older_facts.py run [--minutes M]   one hourly slice (the end of win/hub.py reel)
  older_facts.py status

- Only claims rated importance 4 or 5, no clips: pass 1 screens each ~12-minute window (as the weekly reel does; the
  screens are cached under the same keys, so a later reel of those weeks reuses them), then each claim is checked
  with web search. Clip candidates in the screens are ignored.
- Lowest priority. A slice does nothing while the week in progress has work waiting (reel.regular_pending), while
  the lower-importance backfill (reel.py lowfill) still has claims left, or for `older_cooldown_h` after a usage
  limit. Each slice stops after `--minutes`.
- A daily cap (config `older_facts:`): `screens_per_day` windows and `facts_per_day` checks, newest stream first.
- Streams: every YouTube video in public.db that no weekly reel covers. The results are written to
  reels/older-facts.json in the standing reports' shape; the site lists it on the Fact-checks page as "Older streams".
Every Claude call is claude -p on the subscription (reel.run_cli; claude_gate decides whether Claude can be used).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import time
from pathlib import Path

import reel
from common import get_logger, load_config, make_dirs

log = get_logger("older_facts")
DEFAULTS = {"min_importance": 4, "screens_per_day": 24, "facts_per_day": 8, "cooldown_h": 2}   # owner: tiny (11-29)
REPORT_ID = "older-streams"


def settings(cfg: dict) -> dict:
    return {**DEFAULTS, **(cfg.get("older_facts") or {})}


def reel_settings(cfg: dict, own: dict) -> dict:
    """The reel's settings with every importance below min_importance left out (no lower-importance backfill)."""
    return {**reel.settings(cfg), "fact_min_importance": own["min_importance"], "fact_low_since": "99999999",
            "fact_low_backfill_from": ""}


def state_path(cfg) -> Path:
    return reel.reels_dir(cfg) / "older-facts-state.json"


def report_path(cfg) -> Path:
    return reel.reels_dir(cfg) / "older-facts.json"


def load(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save(p: Path, value: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def covered_by_reels(cfg) -> set[str]:
    out = set()
    for p in reel.reels_dir(cfg).glob("????-??-??.json"):
        try:
            out |= {s["video_id"] for s in json.loads(p.read_text(encoding="utf-8")).get("streams", [])}
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return out


def older_streams(cfg, con) -> list[dict]:
    """YouTube videos no weekly reel covers, newest first, in reel.week_streams' shape."""
    skip = covered_by_reels(cfg)
    rows = con.execute("SELECT id, title, upload_date, duration, embed_type, embed_id FROM videos "
                       "WHERE embed_type='youtube' ORDER BY upload_date DESC, id").fetchall()
    return [dict(r) for r in rows if r["id"] not in skip]


def lowfill_left(cfg) -> int:
    return int(load(reel.lowfill_path(cfg)).get("remaining") or 0)


def current_week(now: dt.datetime) -> str:
    d = now.date()
    return (d - dt.timedelta(days=(d.weekday() + 1) % 7)).isoformat()


def collect(cfg, st: dict, con, streams: list[dict]) -> tuple[list[dict], dict]:
    """Every cached fact-check of these streams (reel.fact_from), and per-stream progress. Reads the cache only."""
    facts, progress = [], {"screened": 0, "windows": 0, "claims": 0, "checked": 0}
    for v in streams:
        need, have, _ = reel.screen_requests(cfg, st, con, [v])
        progress["windows"] += len(need) + len(have)
        progress["screened"] += len(have)
        claims = reel.claims_from(st, have)
        fneed, fhave, _ = reel.fact_requests(cfg, st, con, [v], claims)
        progress["claims"] += len(fneed) + len(fhave)
        progress["checked"] += len(fhave)
        facts += [f for f in (reel.fact_from(*x) for x in fhave) if f]
    return facts, progress


def write_report(cfg, facts: list[dict], progress: dict) -> dict:
    reel.unique_ids(facts, "fact")
    items = [{"id": f["id"], "verdict": f["verdict"], "section": f.get("topic") or "other", "what_he_said": f["claim"],
              "quote": f["quote"], "finding": f.get("correction") or f.get("explanation") or "", "vid": f["video_id"],
              "t": f["t"], "date": f["date"], "title": f["stream_title"], "sources": f.get("sources") or [],
              "importance": f.get("importance")} for f in sorted(facts, key=lambda f: (f["date"], f["t"]), reverse=True)]
    dates = sorted(x["date"] for x in items)
    fmt = lambda d: f"{d[:4]}-{d[4:6]}-{d[6:]}"
    topics = sorted({x["section"] for x in items})
    rep = {"id": REPORT_ID, "title": "Older streams",
           "subtitle": "The most consequential claims (importance 4-5) in the older streams, checked a few a day",
           "period": f"streams of {fmt(dates[0])} to {fmt(dates[-1])}" if dates else "",
           "checked_on": dt.date.today().isoformat(),
           "method": "The older streams are unofficial YouTube re-uploads, transcribed here. Claude reads each "
                     "transcript in 12-minute windows and lists the factual claims Hasan states as fact; only the ones "
                     "it rates most consequential (4 or 5 of 5) are checked, with web search as of the day he said "
                     "them. Verdicts assess accuracy only. This runs a few claims a day, after the current week's "
                     "checks, so it fills in over time.",
           "sections": [{"key": t, "title": t.replace("_", " ").capitalize()} for t in topics],
           "items": items, "progress": progress}
    save(report_path(cfg), rep)
    return rep


def run(cfg, now: dt.datetime | None = None, minutes: float | None = None) -> str:
    own = settings(cfg)
    st = reel_settings(cfg, own)
    now = now or dt.datetime.now()
    sp = state_path(cfg)
    state = load(sp)
    today = now.date().isoformat()
    used = state.setdefault("days", {}).setdefault(today, {"screens": 0, "facts": 0})
    state["days"] = {d: u for d, u in state["days"].items() if d >= (now.date() - dt.timedelta(days=14)).isoformat()}
    con = reel.public_db(cfg)
    t0 = time.monotonic()

    sent = [0]

    def finish(result: str, **extra) -> str:
        if sent[0] or not report_path(cfg).exists():      # the report changes only when something was asked
            streams = older_streams(cfg, con)
            facts, progress = collect(cfg, st, con, streams)
            write_report(cfg, facts, {**progress, "streams": len(streams)})
        progress = load(report_path(cfg)).get("progress") or {}
        state.update(updated=dt.datetime.now().isoformat(timespec="seconds"), last_result=result, **extra)
        save(sp, state)
        con.close()
        return (f"{result}: today {used['screens']}/{own['screens_per_day']} screens, "
                f"{used['facts']}/{own['facts_per_day']} checks; {progress.get('checked')} of {progress.get('claims')} "
                f"claims checked, {progress.get('screened')}/{progress.get('windows')} windows screened")

    until = state.get("limit_until")
    if until and now < dt.datetime.fromisoformat(until):
        return finish("resting after a usage limit")
    state.pop("limit_until", None)
    if lowfill_left(cfg):
        return finish("waiting: the lower-importance backfill of the reel weeks goes first")
    if reel.regular_pending(cfg, reel.settings(cfg), con, current_week(now)):
        return finish("waiting: the week in progress has work")
    for v in older_streams(cfg, con):
        if minutes is not None and time.monotonic() - t0 > minutes * 60:
            return finish("time is up")
        screens_left = own["screens_per_day"] - used["screens"]
        need, have, _ = reel.screen_requests(cfg, st, con, [v])
        try:
            if need:
                if screens_left <= 0:
                    return finish("daily screen cap reached")
                take = need[:screens_left]
                used["screens"] += len(take)
                sent[0] += len(take)
                save(sp, state)
                reel.run_cli(cfg, st, "screen", take)
                need, have, _ = reel.screen_requests(cfg, st, con, [v])
            fneed, _, _ = reel.fact_requests(cfg, st, con, [v], reel.claims_from(st, have))
            facts_left = own["facts_per_day"] - used["facts"]
            if fneed:
                if facts_left <= 0:
                    return finish("daily check cap reached")
                take = fneed[:facts_left]
                used["facts"] += len(take)
                sent[0] += len(take)
                save(sp, state)
                reel.run_cli(cfg, st, "fact", take)
        except reel.UsageLimit as e:
            log.warning("older_facts: Claude unavailable (%s); resting %sh", e, own["cooldown_h"])
            rest = dt.datetime.now() + dt.timedelta(hours=own["cooldown_h"])
            return finish("usage limit", limit_until=rest.isoformat(timespec="seconds"))
        if need:                                 # this stream's screens are not all done yet (cap): stop here
            return finish("daily screen cap reached")
    return finish("ok")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["run", "status"])
    ap.add_argument("--minutes", type=float)
    a = ap.parse_args()
    cfg = load_config()
    make_dirs(cfg)
    if a.cmd == "status":
        st = reel_settings(cfg, settings(cfg))
        con = reel.public_db(cfg)
        streams = older_streams(cfg, con)
        _, progress = collect(cfg, st, con, streams)
        con.close()
        print(json.dumps({"streams": len(streams), **progress, "state": load(state_path(cfg))}, indent=1))
        return 0
    print("older facts:", run(cfg, minutes=a.minutes))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
