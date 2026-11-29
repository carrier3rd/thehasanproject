"""Chat for the older no-caption streams (owner OK 2026-11-29): the PC's daytime job. No Claude anywhere.

For each Whisper transcript in older/transcripts whose caption sync (older/sync.jsonl) is `no_captions` and that has
no Whisper sync yet, newest stream first:
  1. download the stream's two UTC day logs if they are not in older/chat/ yet (older_sync.fetch_day: logs.zonian.dev
     then logs.ivr.fi, one request every LOG_GAP >= 20 s, backs off on errors, gzipped, written .part then renamed);
  2. line the video up with its Whisper words (older_sync.sync_whisper_one) -> one line in older/sync_whisper.jsonl.
A day that failed (network or server error) or that no source has is tried again on the next run; after MAX_TRIES
runs on different days the video is recorded as `no_chat_log`. Then older_handoff.run_chat_all() sends chat to the hub
for every stream that passed (fit ok; an upload with trimmed hours is lined up piecewise, one offset per stretch
between its cuts, chat only where an offset is supported; the ones rejected as trimmed before that existed are tried
once more). Everything is resumable: a cut run loses at most the video in flight, which the next run redoes.

When: scheduled task "VOD older chat" (PC, 07:15 and 14:15 daily, time limit 4 h, budget BUDGET_MIN). It never works
between 00:00 and 06:00 (night transcription) and stops by itself at STOP_AT. Run ledger: win/runlog.py (job
pc-older-chat) from the watchdog's copy of the hub (~/projects/hasan-hub/win); progress in older/chat_status.json.

  python older_chat.py run [--limit N] [--no-handoff] [--only YTID]
  python older_chat.py status
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import older_handoff as oh  # noqa: E402

OLDER = oh.OLDER
TRIES = OLDER / "chat_fetch.json"
STATUS = OLDER / "chat_status.json"
MAX_TRIES = 3
BUDGET_MIN = 220                    # the task's limit is 240 min
QUIET = (dt.time(0, 0), dt.time(6, 0))
STOP_AT = dt.time(23, 30)
JOB = "pc-older-chat"


def quiet(now: dt.datetime | None = None) -> str | None:
    t = (now or dt.datetime.now()).time()
    if QUIET[0] <= t < QUIET[1]:
        return "night transcription hours (00:00-06:00)"
    if t >= STOP_AT:
        return f"past {STOP_AT:%H:%M}"
    return None


def ledger():
    for d in (Path.home() / "projects" / "hasan-hub" / "win", HERE.parents[2] / "win"):
        if (d / "runlog.py").exists():
            sys.path.insert(0, str(d))
            try:
                import runlog
                return runlog
            except Exception:  # noqa: BLE001  the ledger must never stop the job
                return None
    return None


def candidates(only: str | None = None) -> list[dict]:
    """Caption records (no_captions) with a Whisper transcript here and no Whisper sync yet, newest first."""
    _, osy = oh._older_modules()
    recs = oh.sync_records()
    done = osy.whisper_records(str(OLDER / "sync_whisper.jsonl"))
    out = []
    for y in oh.finished():
        r = recs.get(y)
        if not r or r.get("status") != "no_captions" or (y in done and not only) or (only and y != only):
            continue
        if oh.PLACEHOLDER.search(r.get("title") or ""):
            continue
        out.append(r)
    out.sort(key=lambda r: r["date"], reverse=True)
    return out


def write_status(**kw) -> None:
    oh.save_json(STATUS, {"updated": dt.datetime.now().isoformat(timespec="seconds"), **kw})


def run(limit: int = 0, handoff: bool = True, only: str | None = None) -> int:
    rl = ledger()
    r = rl.Run(JOB, budget_minutes=BUDGET_MIN) if rl else None
    if r is not None:
        why = r.blocked()
        if why:
            oh.log(f"older chat: not started ({why})")
            return 0
        r.start()
    stopped = None
    rc = 0
    counts: dict[str, int] = {}
    try:
        _, osy = oh._older_modules()
        tries = oh.load_json(TRIES, {})
        todo = candidates(only)
        oh.log(f"older chat: {len(todo)} video(s) to line up")
        today = str(dt.date.today())
        for i, rec in enumerate(todo):
            stopped = quiet() or (r.should_stop() if r is not None else None)
            if stopped or (limit and i >= limit):
                break
            y = rec["yt"]
            if (tries.get(y) or {}).get("last") == today and not only:
                continue                        # already failed today: one try per day
            if r is not None:
                r.step(f"sync {y}", date=rec["date"])
            write_status(state="running", video=y, date=rec["date"], position=i + 1, of=len(todo))
            t0 = time.time()
            day = dt.date.fromisoformat(rec["date"])
            w = osy.sync_whisper_one(y, rec["duration"], rec["title"], day)
            w["seconds"] = round(time.time() - t0, 1)
            if w["status"] == "no_chat_log":
                t = tries.setdefault(y, {"n": 0})
                t.update(n=t["n"] + 1, last=today, fetch=w.get("fetch"))
                oh.save_json(TRIES, tries)
                if t["n"] < MAX_TRIES:
                    oh.log(f"older chat: {y} {rec['date']} day log not available ({w.get('fetch')}); try {t['n']}"
                           f" of {MAX_TRIES}")
                    counts["retry later"] = counts.get("retry later", 0) + 1
                    continue
            with open(OLDER / "sync_whisper.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(w) + "\n")
            counts[w["status"]] = counts.get(w["status"], 0) + 1
            oh.log(f"older chat: {y} {rec['date']} whisper sync {w['status']} strength={w.get('strength')} "
                   f"start={w.get('start_utc')} trims={w.get('trim_suspect_hours')} in {w['seconds']} s")
        if handoff and not stopped:
            stop = (lambda: bool(quiet() or (r.should_stop() if r is not None else None)))
            if r is not None:
                r.step("handoff chat")
            got = oh.run_chat_all(only=only, stop=stop)
            oh.log(f"older chat: handoff {got}")
            counts.update({f"chat {k}": v for k, v in got.items()})
            if "busy" in got or got.get("error") or got.get("copy failed"):
                rc = 1                      # the hub did not answer: unfinished, so the watchdog may resume it
        write_status(state="stopped early" if stopped else "done", stopped=stopped, counts=counts,
                     left=len(candidates()))
    except Exception as e:  # noqa: BLE001
        oh.log(f"older chat: {e!r}")
        write_status(state="failed", error=repr(e)[:300])
        rc = 1
    if r is not None:
        r.end(rc, stopped=stopped)
    return rc


def status() -> dict:
    _, osy = oh._older_modules()
    w = osy.whisper_records(str(OLDER / "sync_whisper.jsonl"))
    by: dict[str, int] = {}
    for v in w.values():
        k = v["status"] + (" (trimmed)" if v.get("trim_suspect_hours") else "")
        by[k] = by.get(k, 0) + 1
    state = oh.load_json(oh.STATE, {})
    chat: dict[str, int] = {}
    for v in state.values():
        if v.get("chat"):
            chat[v["chat"]["status"]] = chat.get(v["chat"]["status"], 0) + 1
    return {"whisper_sync": by, "left_to_sync": len(candidates()), "chat_handoff": chat,
            "last_run": oh.load_json(STATUS, {})}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["run", "status"])
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--no-handoff", action="store_true")
    ap.add_argument("--only")
    a = ap.parse_args()
    if a.cmd == "status":
        print(json.dumps(status(), indent=1))
        return 0
    return run(a.limit, not a.no_handoff, a.only)


if __name__ == "__main__":
    raise SystemExit(main())
