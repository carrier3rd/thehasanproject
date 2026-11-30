import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pipeline"))
import reddit_pull  # noqa: E402


def test_weeks_are_finished_tuesday_weeks():
    got = reddit_pull.weeks("2026-11-03", date(2026, 11, 25))
    assert [d.isoformat() for d in got] == ["2026-11-03", "2026-11-10", "2026-11-17"]
    assert reddit_pull.weeks("2026-11-03", date(2026, 11, 9)) == []      # first week not over yet


def test_missing_skips_weeks_already_pulled_anywhere(tmp_path):
    panel = tmp_path / "nov10" / "2026-11-10_to_2026-11-16"
    panel.mkdir(parents=True)
    (panel / "r_LivestreamFail_posts_2026-11-10_to_2026-11-16.zip").write_bytes(b"")
    (panel / "r_LivestreamFail_comments_2026-11-10_to_2026-11-16.zip").write_bytes(b"")
    broad = tmp_path / "broad" / "2026-11-10_to_2026-11-16"
    broad.mkdir(parents=True)
    (broad / "r_news_posts_2026-11-10_to_2026-11-16.zip").write_bytes(b"")     # posts done, comments not yet
    st = {**reddit_pull.DEFAULTS, "reddit_dir": str(tmp_path), "broad_since": "2026-11-10"}
    todo = dict(reddit_pull.missing(st, date(2026, 11, 25)))
    assert todo[date(2026, 11, 10)] == ["news", "politics", "worldnews"]
    assert todo[date(2026, 11, 17)] == ["news", "politics", "worldnews", "LivestreamFail"]
    posts_only = {**st, "broad_kinds": ["posts"]}
    assert dict(reddit_pull.missing(posts_only, date(2026, 11, 25)))[date(2026, 11, 10)] == ["politics", "worldnews"]


def test_this_week_starts_on_the_panel_tuesday():
    assert reddit_pull.current_week("2026-11-03", date(2026, 11, 26)) == date(2026, 11, 24)
    assert reddit_pull.current_week("2026-11-03", date(2026, 11, 24)) == date(2026, 11, 24)
    assert reddit_pull.current_week("2026-11-03", date(2026, 11, 23)) == date(2026, 11, 17)


def test_a_longer_pull_replaces_the_partial_one(tmp_path):
    def zip_at(label, sub):
        d = tmp_path / label
        d.mkdir(exist_ok=True)
        (d / f"r_{sub}_posts_{label}.zip").write_bytes(b"x")
    zip_at("2026-11-24_to_2026-11-26", "news")
    zip_at("2026-11-24_to_2026-11-26", "worldnews")          # a sub the new pull didn't fetch: kept
    zip_at("2026-11-24_to_2026-11-30", "news")
    zip_at("2026-11-17_to_2026-11-23", "news")              # another week: kept
    gone = reddit_pull.drop_partials(tmp_path, date(2026, 11, 24), "2026-11-24_to_2026-11-30", ["news"])
    assert [g.name for g in gone] == ["r_news_posts_2026-11-24_to_2026-11-26.zip"]
    assert (tmp_path / "2026-11-24_to_2026-11-26" / "r_worldnews_posts_2026-11-24_to_2026-11-26.zip").exists()
    assert (tmp_path / "2026-11-17_to_2026-11-23" / "r_news_posts_2026-11-17_to_2026-11-23.zip").exists()
    # a shorter pull never removes a longer one
    assert reddit_pull.drop_partials(tmp_path, date(2026, 11, 24), "2026-11-24_to_2026-11-25", ["news"]) == []


def test_daily_label_is_never_a_full_week():
    """missing() skips a week whose full-week file exists, so a partial pull under that name would stand in for the
    complete weekly pull forever."""
    d = date(2026, 11, 3)
    while d < date(2027, 1, 5):
        win = reddit_pull.daily_window("2026-11-03", d)
        if d.weekday() == 1:                                   # Tuesday: the finished week is the weekly job's
            assert win is None, d
        else:
            first, last = win
            assert first == reddit_pull.current_week("2026-11-03", d) and last == d - timedelta(days=1)
            assert reddit_pull.span(first, last) != reddit_pull.label(first), d
        d += timedelta(days=1)
    # Monday Nov 30: Tuesday Nov 24 through Sunday Nov 29, not the full week's name
    assert reddit_pull.daily_window("2026-11-03", date(2026, 11, 30)) == (date(2026, 11, 24), date(2026, 11, 29))
    assert reddit_pull.daily_window("2026-11-03", date(2026, 12, 1)) is None
    assert reddit_pull.daily_window("2026-11-03", date(2026, 12, 2)) == (date(2026, 12, 1), date(2026, 12, 1))


def _fake_arctic(monkeypatch, pulled):
    """socialscope.arctic stand-in: to_ts is midnight UTC; pull_subreddits names its files like the real one and
    appends one record per missing hour after the .jsonl's newest record."""
    import json
    import types
    import zipfile
    from datetime import datetime, timezone

    def to_ts(s):
        return datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp()

    def pull_subreddits(subs, start, end, kinds=("posts", "comments"), out_dir="pulls"):
        lab = f"{start}_to_{(date.fromisoformat(end) - timedelta(days=1)).isoformat()}"
        pulled.append(lab)
        for sub in subs:
            for kind in kinds:
                base = Path(out_dir) / lab / f"r_{sub}_{kind}_{lab}"
                base.parent.mkdir(parents=True, exist_ok=True)
                jl = Path(f"{base}.jsonl")
                lines = jl.read_text().splitlines() if jl.exists() else []
                t = json.loads(lines[-1])["created_utc"] + 3600 if lines else to_ts(start)
                while t < to_ts(end):
                    lines.append(json.dumps({"id": f"{sub}{t}", "created_utc": t}))
                    t += 3600
                with zipfile.ZipFile(f"{base}.zip", "w") as z:
                    z.writestr(jl.name, "\n".join(lines) + "\n")
                jl.unlink(missing_ok=True)
    fake = types.ModuleType("socialscope.arctic")
    fake.to_ts, fake.pull_subreddits = to_ts, pull_subreddits
    pkg = types.ModuleType("socialscope")
    pkg.arctic = fake
    monkeypatch.setitem(sys.modules, "socialscope", pkg)
    monkeypatch.setitem(sys.modules, "socialscope.arctic", fake)
    return fake


def test_daily_pull_continues_the_partial_and_the_weekly_replaces_it(tmp_path, monkeypatch):
    import json
    import zipfile
    pulled = []
    _fake_arctic(monkeypatch, pulled)
    st = {**reddit_pull.DEFAULTS, "reddit_dir": str(tmp_path), "broad_subs": ["news"]}
    out = tmp_path / "broad"
    reddit_pull.daily(st, ["news"], False, today=date(2026, 11, 27))          # Friday: Tue-Thu
    assert pulled == ["2026-11-24_to_2026-11-26"]
    reddit_pull.daily(st, ["news"], False, today=date(2026, 11, 30))          # Monday: Tue-Sun, never the full name
    assert pulled[-1] == "2026-11-24_to_2026-11-29"
    assert not (out / "2026-11-24_to_2026-11-26").exists()                   # the earlier partial is gone
    with zipfile.ZipFile(out / "2026-11-24_to_2026-11-29" / "r_news_posts_2026-11-24_to_2026-11-29.zip") as z:
        ts = [json.loads(l)["created_utc"] for l in z.read(z.namelist()[0]).decode().splitlines()]
    assert len(ts) == len(set(ts)) == 6 * 24 and ts == sorted(ts)              # every hour once: seeded, then continued
    # the daily file never satisfies missing(): the finished week is still the weekly job's
    assert date(2026, 11, 24) in dict(reddit_pull.missing(st, date(2026, 12, 1)))
    reddit_pull.daily(st, ["news"], False, today=date(2026, 12, 1))           # Tuesday: nothing
    assert pulled[-1] == "2026-11-24_to_2026-11-29"
    # the weekly pull's complete files replace the daily ones, for each sub once all its kinds exist (anywhere:
    # r/LivestreamFail's full weeks come from the weekly panel's own folder)
    full = out / "2026-11-24_to_2026-11-30"
    full.mkdir()
    (full / "r_news_posts_2026-11-24_to_2026-11-30.zip").write_bytes(b"x")
    assert reddit_pull.drop_finished(st, date(2026, 12, 2)) == []             # comments not pulled yet: kept
    panel = tmp_path / "panel" / "2026-11-24_to_2026-11-30"
    panel.mkdir(parents=True)
    (panel / "r_news_comments_2026-11-24_to_2026-11-30.zip").write_bytes(b"x")
    gone = reddit_pull.drop_finished(st, date(2026, 12, 2))
    assert sorted(g.name for g in gone) == ["r_news_comments_2026-11-24_to_2026-11-29.zip",
                                            "r_news_posts_2026-11-24_to_2026-11-29.zip"]
    assert not (out / "2026-11-24_to_2026-11-29").exists() and full.exists()


def test_seed_keeps_all_but_the_last_hours_of_the_earlier_partial(tmp_path):
    import json
    from datetime import datetime, timezone
    to_ts = lambda s: datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp()
    old = tmp_path / "2026-11-24_to_2026-11-25"
    old.mkdir()
    end = to_ts("2026-11-26")
    rows = [json.dumps({"id": str(h), "created_utc": end - h * 3600}) for h in range(48, 0, -1)]
    (old / "r_news_posts_2026-11-24_to_2026-11-25.jsonl").write_text("\n".join(rows) + '\n{"id": "half', encoding="utf-8")
    n = reddit_pull.seed(tmp_path, "2026-11-24_to_2026-11-27", "news", "posts", to_ts)
    assert n == 48 - 6
    new = tmp_path / "2026-11-24_to_2026-11-27" / "r_news_posts_2026-11-24_to_2026-11-27.jsonl"
    assert max(json.loads(l)["created_utc"] for l in new.read_text().splitlines()) < end - 6 * 3600
    assert reddit_pull.seed(tmp_path, "2026-11-24_to_2026-11-27", "news", "posts", to_ts) == 0   # already started
