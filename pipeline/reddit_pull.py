"""Weekly and daily pulls of the general-audience subreddits that Spotlight's blindspots are measured against.

  python pipeline/reddit_pull.py            pull every finished 7-day week since features.broad_since (Tuesday to Monday, like the panel) that is missing
  python pipeline/reddit_pull.py --daily    the unfinished week so far: whole days from its Tuesday through yesterday
  python pipeline/reddit_pull.py --dry-run  list what would be pulled

Days are the puller's (socialscope arctic.pull_subreddits): Eastern-time midnights, end exclusive, for the weekly and
the daily files alike. The daily file is r_<sub>_<kind>_<Tue>_to_<yesterday>.zip and replaces the week's earlier
partial files. It never carries a full week's name (<Tue>_to_<Mon>): missing() skips a week whose full-week file
exists, so a partial under that name would stand in for the complete pull forever. On a Tuesday, yesterday ends the
finished week: the daily job pulls nothing and leaves that week to the weekly job (Tue 23:00), whose complete files
replace the daily ones. A daily pull starts from the previous daily file of the week (all but its last 6 hours, which
are pulled again for posts Arctic Shift indexed late), so each night fetches about one day.

Posts and comments (features.broad_kinds; comments since 2026-11-26, the blindspot rule still counts posts only).
Uses the owner's socialscope puller (Arctic Shift) from features.socialscope_dir and writes
r_<sub>_<kind>_<Tue>_to_<Mon>.zip into <features.reddit_dir>/broad/, where
features.py already looks. A week is skipped when a file with the same name exists anywhere under reddit_dir, so a
week the weekly panel already pulled (r/LivestreamFail) is never counted twice. Rerunning resumes a stopped pull.
"""
import argparse
import json
import sys
import zipfile
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

DEFAULTS = {"broad_subs": ["news", "politics", "worldnews", "LivestreamFail"], "broad_since": "2026-11-03",
            "socialscope_dir": "~/socialscope", "broad_kinds": ["posts", "comments"]}


def settings(cfg) -> dict:
    st = {**DEFAULTS, **(cfg.get("features") or {})}
    if not st.get("reddit_dir"):
        sys.exit("features.reddit_dir is not set")
    return st


def weeks(since: str, today: date) -> list[date]:
    """First days of every finished 7-day week counted from `since` (a Tuesday, like the weekly panel's weeks)."""
    d, out = date.fromisoformat(since), []
    while d + timedelta(days=7) <= today:
        out.append(d)
        d += timedelta(days=7)
    return out


def label(monday: date) -> str:
    return f"{monday.isoformat()}_to_{(monday + timedelta(days=6)).isoformat()}"


def current_week(since: str, today: date) -> date:
    """First day of the unfinished week that contains `today`."""
    d = date.fromisoformat(since)
    while d + timedelta(days=7) <= today:
        d += timedelta(days=7)
    return d


def span(first: date, last: date) -> str:
    return f"{first.isoformat()}_to_{last.isoformat()}"


def daily_window(since: str, today: date) -> tuple[date, date] | None:
    """(first, last day) of the daily pull: the unfinished week's Tuesday through yesterday. None when today is a
    Tuesday (no whole day of the new week yet; the finished week is the weekly job's, under its full-week name). The
    last day is at most the week's Sunday, so the label is never a full week's."""
    first, last = current_week(since, today), today - timedelta(days=1)
    return (first, last) if last >= first else None


def seed(out: Path, keep: str, sub: str, kind: str, to_ts, overlap_hours: float = 6) -> int:
    """Start a daily pull from the week's longest earlier partial file of this sub and kind (its .zip, or the .jsonl
    of a pull that stopped): its records from before `overlap_hours` ahead of its end are copied into the new .jsonl,
    and the puller continues after the newest of them. Nothing when the new file is started or done. `to_ts` is the
    puller's day boundary (arctic.to_ts). Returns the records copied."""
    new = out / keep / f"r_{sub}_{kind}_{keep}"
    if Path(f"{new}.zip").exists() or Path(f"{new}.jsonl").exists():
        return 0
    first, last = keep.split("_to_")
    best = None
    for folder in out.glob(f"{first}_to_*"):
        hi = folder.name.split("_to_")[1]
        if folder.name == keep or not folder.is_dir() or hi >= last:
            continue
        for src in (folder / f"r_{sub}_{kind}_{folder.name}.zip", folder / f"r_{sub}_{kind}_{folder.name}.jsonl"):
            if src.exists() and (best is None or hi > best[0]):
                best = (hi, src)
                break
    if best is None:
        return 0
    cutoff = to_ts((date.fromisoformat(best[0]) + timedelta(days=1)).isoformat()) - overlap_hours * 3600
    src = best[1]
    new.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(f"{new}.seed")
    with open(tmp, "wb") as w:
        if src.suffix == ".zip":
            with zipfile.ZipFile(src) as z:
                n = _copy_before((line for name in z.namelist() for line in z.open(name)), w, cutoff)
        else:
            with open(src, "rb") as f:
                n = _copy_before(f, w, cutoff)
    tmp.replace(f"{new}.jsonl")
    return n


def _copy_before(lines, w, cutoff: float) -> int:
    n = 0
    for line in lines:
        try:
            t = float(json.loads(line)["created_utc"])
        except (ValueError, KeyError, TypeError):
            continue          # a half-written last line of a stopped pull
        if t < cutoff:
            w.write(line if line.endswith(b"\n") else line + b"\n")
            n += 1
    return n


def drop_partials(out: Path, start: date, keep: str, subs: list[str], kinds=("posts",)) -> list[Path]:
    """Remove earlier partial pulls of this week (same first day, earlier last day) for these subs, so the scan never
    counts the same posts twice once a longer pull of the week exists (and the .jsonl of a partial pull that stopped)."""
    gone = []
    for folder in out.glob(f"{start.isoformat()}_to_*"):
        if folder.name == keep or not folder.is_dir() or folder.name.split("_to_")[1] > keep.split("_to_")[1]:
            continue
        for sub in subs:
            for kind in kinds:
                for ext in ("zip", "jsonl"):
                    z = folder / f"r_{sub}_{kind}_{folder.name}.{ext}"
                    if z.exists():
                        z.unlink()
                        gone.append(z)
        if not any(folder.iterdir()):
            folder.rmdir()
    return gone


def missing(st: dict, today: date) -> list[tuple[date, list[str]]]:
    """(week, subs) with at least one kind not pulled yet; the puller skips the kinds it already has."""
    root = Path(st["reddit_dir"]).expanduser()
    have = {p.name for p in root.rglob("r_*.zip")}
    todo = []
    for mon in weeks(st["broad_since"], today):
        subs = [s for s in st["broad_subs"]
                if any(f"r_{s}_{k}_{label(mon)}.zip" not in have for k in st["broad_kinds"])]
        if subs:
            todo.append((mon, subs))
    return todo


def drop_finished(st: dict, today: date | None = None) -> list[Path]:
    """The daily pulls of every finished week whose complete files exist (pulled here, or r/LivestreamFail's by the
    weekly panel): removed, the full week replaces them."""
    today = today or date.today()
    out = Path(st["reddit_dir"]).expanduser() / "broad"
    left = {m: set(s) for m, s in missing(st, today)}
    gone = []
    for mon in weeks(st["broad_since"], today):
        done = [s for s in st["broad_subs"] if s not in left.get(mon, ())]
        for z in drop_partials(out, mon, label(mon), done, tuple(st["broad_kinds"])):
            print(f"removed partial pull {z.name} (the full week replaces it)")
            gone.append(z)
    return gone


def complete(out: Path, lab: str, subs: list[str], kinds) -> list[str]:
    return [s for s in subs if all((out / lab / f"r_{s}_{k}_{lab}.zip").exists() for k in kinds)]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--daily", action="store_true",
                    help="pull the unfinished week through yesterday (replaces the week's earlier partial pulls)")
    ap.add_argument("--this-week", action="store_true", help="the same as --daily (it used to include today so far, "
                    "which on a Monday gave a partial pull the full week's name)")
    ap.add_argument("--subs", help="comma-separated subs for --daily (default: features.broad_subs)")
    ap.add_argument("--reddit-dir", help="override features.reddit_dir (e.g. pulling on another machine)")
    ap.add_argument("--socialscope-dir", help="override features.socialscope_dir")
    a = ap.parse_args()
    st = settings(common.load_config())
    if a.reddit_dir:
        st["reddit_dir"] = a.reddit_dir
    if a.socialscope_dir:
        st["socialscope_dir"] = a.socialscope_dir
    if a.daily or a.this_week:
        return daily(st, a.subs.split(",") if a.subs else st["broad_subs"], a.dry_run)
    todo = missing(st, date.today())
    if not todo:
        if not a.dry_run:
            drop_finished(st)
        print("nothing to pull")
        return
    for mon, subs in todo:
        print(f"week {label(mon)}: {', '.join('r/' + s for s in subs)}")
    if a.dry_run:
        return
    sys.path.insert(0, str(Path(st["socialscope_dir"]).expanduser()))
    from socialscope import arctic
    out = Path(st["reddit_dir"]).expanduser() / "broad"
    for mon, subs in todo:
        kinds = tuple(st["broad_kinds"])
        try:
            arctic.pull_subreddits(subs, mon.isoformat(), (mon + timedelta(days=7)).isoformat(), kinds=kinds,
                                   out_dir=str(out))
        except Exception as e:     # Arctic Shift too busy: keep what finished, the next run resumes the rest
            print(f"week {label(mon)} stopped: {e}")
    drop_finished(st)
    left = missing(st, date.today())
    if left:   # Arctic Shift said "too busy" for some; the next run resumes them
        print("unfinished:", "; ".join(f"{label(m)} {','.join(s)}" for m, s in left))
        sys.exit(1)
    print("all weeks pulled")


def daily(st: dict, subs: list[str], dry_run: bool, today: date | None = None) -> None:
    today = today or date.today()
    win = daily_window(st["broad_since"], today)
    if win is None:
        print("today starts a new week: nothing to pull yet (the finished week is the weekly pull's, Tuesday 23:00)")
        return
    start, last = win
    keep = span(start, last)
    assert keep != label(start), keep          # never a full week's name (see the top of this file)
    print(f"this week so far {keep}: {', '.join('r/' + s for s in subs)}")
    if dry_run:
        return
    sys.path.insert(0, str(Path(st["socialscope_dir"]).expanduser()))
    from socialscope import arctic
    out = Path(st["reddit_dir"]).expanduser() / "broad"
    kinds = tuple(st["broad_kinds"])
    for sub in subs:
        for kind in kinds:
            n = seed(out, keep, sub, kind, arctic.to_ts)
            if n:
                print(f"r/{sub} {kind}: starting from {n:,} records of the earlier partial pull")
    try:
        arctic.pull_subreddits(subs, start.isoformat(), (last + timedelta(days=1)).isoformat(), kinds=kinds,
                               out_dir=str(out))
    except Exception as e:     # Arctic Shift too busy: keep what finished, a rerun today resumes the rest
        print(f"stopped: {e}")
    done = complete(out, keep, subs, kinds)
    for z in drop_partials(out, start, keep, done, kinds):
        print(f"removed older partial pull {z.name}")
    missing_subs = sorted(set(subs) - set(done))
    if missing_subs:
        print("unfinished:", ", ".join(missing_subs))
        sys.exit(1)
    print(f"pulled {len(done)} sub(s) for {keep}")


if __name__ == "__main__":
    main()
