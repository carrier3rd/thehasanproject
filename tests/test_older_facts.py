"""Older streams' fact-checks (pipeline/older_facts.py): importance 4-5 only, no clips, a daily cap, newest stream
first, and always after the week in progress and the lower-importance backfill."""
import datetime as dt
import json
import sqlite3

import older_facts
import reel

NOW = dt.datetime(2026, 11, 29, 12)


def public_db(path):
    con = sqlite3.connect(path)
    con.executescript("CREATE TABLE videos(id TEXT PRIMARY KEY, title TEXT, upload_date TEXT, duration INTEGER, "
                      "embed_type TEXT, embed_id TEXT, source_url TEXT, has_chat_stats INTEGER);"
                      "CREATE TABLE turns(id INTEGER PRIMARY KEY, video_id TEXT, start REAL, end REAL, speaker TEXT, "
                      "low_confidence INTEGER, is_media INTEGER, text TEXT);")
    for vid, date, embed in (("ytNEW", "20250304", "youtube"), ("ytOLD", "20240110", "youtube"),
                             ("v1", "20261101", "twitch")):
        con.execute("INSERT INTO videos VALUES(?,?,?,?,?,?,?,0)", (vid, f"s {vid}", date, 600, embed, vid, ""))
        for i, text in enumerate(["the moon is made of cheese everyone knows", "taxes went up ten percent last year"]):
            con.execute("INSERT INTO turns(video_id, start, end, speaker, low_confidence, is_media, text) "
                        "VALUES(?,?,?,?,0,0,?)", (vid, 5.0 + i * 60, 10.0 + i * 60, "Hasan", text))
    con.commit()
    con.close()


def setup(monkeypatch, tmp_path, cfg_extra=None, lowfill_left=0, regular=False, limit=False):
    db = tmp_path / "public.db"
    public_db(db)

    def open_db(cfg):
        con = sqlite3.connect(db)
        con.row_factory = sqlite3.Row
        return con
    calls = []
    monkeypatch.setattr(reel, "public_db", open_db)
    monkeypatch.setattr(reel, "reels_dir", lambda cfg: tmp_path / "reels")
    monkeypatch.setattr(reel, "root", lambda cfg: tmp_path / "cache")
    monkeypatch.setattr(reel, "regular_pending", lambda cfg, st, con, week: regular)
    (tmp_path / "reels").mkdir()
    (tmp_path / "reels" / "lowfill.json").write_text(json.dumps({"remaining": lowfill_left}))

    def run_cli(cfg, st, kind, reqs):
        if limit:
            raise reel.UsageLimit("usage", "test")
        for key, _, user, _ in reqs:
            calls.append((kind, user))
            if kind == "screen":
                res = {"moments": [{"quote": "x", "severity": 9}], "claims": [
                    {"claim": "The moon is cheese", "quote": "the moon is made of cheese", "start": 5.0, "importance": 5,
                     "topic": "science_and_health"},
                    {"claim": "Taxes rose 10%", "quote": "taxes went up ten percent", "start": 65.0, "importance": 3,
                     "topic": "economy"}]}
                reel.cache_put(cfg, "screen", key, {"status": "succeeded", "result": res})
            else:
                reel.cache_put(cfg, "fact", key, {"status": "succeeded", "urls": ["https://example.org/moon"], "result": {
                    "verdict": "false", "claim": "The moon is cheese", "correction": "It is rock.",
                    "sources": [{"url": "https://example.org/moon", "title": "Moon"}]}})
        return len(reqs)
    monkeypatch.setattr(reel, "run_cli", run_cli)
    return {"older_facts": cfg_extra or {}}, calls


def test_only_importance_4_5_newest_stream_first_within_the_daily_cap(monkeypatch, tmp_path):
    cfg, calls = setup(monkeypatch, tmp_path, {"screens_per_day": 1, "facts_per_day": 5})
    out = older_facts.run(cfg, now=NOW)
    assert out.startswith("daily screen cap reached")
    assert [k for k, _ in calls] == ["screen", "fact"] and "s ytNEW" in calls[0][1]
    assert "The moon is cheese" in calls[1][1] and not any("Taxes" in u for _, u in calls)   # importance 3: never
    rep = json.loads((tmp_path / "reels" / "older-facts.json").read_text())
    assert rep["id"] == "older-streams" and [(x["vid"], x["verdict"], x["importance"]) for x in rep["items"]] == [
        ("ytNEW", "false", 5)]
    assert rep["progress"]["streams"] == 2                       # the Twitch VOD is not an older stream
    # the same day: the cap holds; the next day the older stream gets its turn
    assert older_facts.run(cfg, now=NOW).startswith("daily screen cap reached") and len(calls) == 2
    older_facts.run(cfg, now=NOW + dt.timedelta(days=1))
    assert "s ytOLD" in calls[2][1]
    rep = json.loads((tmp_path / "reels" / "older-facts.json").read_text())
    assert [x["vid"] for x in rep["items"]] == ["ytNEW", "ytOLD"]


def test_waits_for_the_week_in_progress_and_the_lowfill(monkeypatch, tmp_path):
    cfg, calls = setup(monkeypatch, tmp_path, lowfill_left=12)
    assert older_facts.run(cfg, now=NOW).startswith("waiting: the lower-importance backfill") and not calls
    (tmp_path / "b").mkdir()
    cfg, calls = setup(monkeypatch, tmp_path / "b", regular=True)
    assert older_facts.run(cfg, now=NOW).startswith("waiting: the week in progress") and not calls


def test_rests_after_a_usage_limit_and_skips_weeks_a_reel_covers(monkeypatch, tmp_path):
    cfg, calls = setup(monkeypatch, tmp_path, limit=True)
    (tmp_path / "reels" / "2025-03-02.json").write_text(json.dumps({"streams": [{"video_id": "ytNEW"}]}))
    now = dt.datetime.now()
    assert older_facts.run(cfg, now=now).startswith("usage limit")
    state = json.loads((tmp_path / "reels" / "older-facts-state.json").read_text())
    assert state["limit_until"] and older_facts.run(cfg, now=now).startswith("resting")
    con = reel.public_db(cfg)
    assert [v["id"] for v in older_facts.older_streams(cfg, con)] == ["ytOLD"]
