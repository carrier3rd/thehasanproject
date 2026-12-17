"""The egregious tier (egregious.py, owner 2026-12-17): only false claims, newest first, within the cap; evidence is
kept only when it is really in the transcript or chat near its timestamp; the site marks a check egregious only while
its verdict is still false. Claude is faked; nothing leaves the machine."""
import json
import sqlite3

import pytest

import egregious
import publish
import reel


def make_db(path):
    con = sqlite3.connect(path)
    con.executescript(publish.PUBLIC_TABLES)
    con.executemany("INSERT INTO videos(id, title, upload_date) VALUES (?, ?, ?)",
                    [("vold", "old", "20261201"), ("vnew", "new", "20261210")])
    turns = [(1, "vold", 100, 105, "Hasan", "Turkey has about three point seven million Syrian refugees right now."),
             (2, "vnew", 500, 505, "Guest", "That number is wrong, it is closer to three point seven million."),
             (3, "vnew", 520, 525, "Hasan", "Whatever, Turkey took in almost eight million Syrian refugees."),
             (4, "vnew", 900, 905, "Hasan", "Anyway let's move on to the next story.")]
    con.executemany("INSERT INTO turns(id, video_id, start, end, speaker, text) VALUES (?, ?, ?, ?, ?, ?)", turns)
    con.execute("INSERT INTO turns_fts(turns_fts) VALUES ('rebuild')")
    con.execute("INSERT INTO chat(id, video_id, t, author, text, deleted, kind) VALUES (1, 'vnew', 510, 'a', "
                "'its 3.7 million not 8', 0, 'msg')")
    con.commit()
    return con


def fact(fid, vid, date, t, verdict="false", imp=4, claim="Turkey took in almost 8 million Syrian refugees"):
    return {"id": fid, "video_id": vid, "date": date, "t": t, "verdict": verdict, "importance": imp, "claim": claim,
            "quote": "Turkey took in almost eight million Syrian refugees", "correction": "About 3.7 million.",
            "explanation": "UNHCR figures."}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    con = make_db(tmp_path / "public.db")
    con.row_factory = sqlite3.Row
    cfg = {"_root": str(tmp_path), "paths": {"reels": "reels"}}
    (tmp_path / "reels").mkdir()
    week = {"week": "2026-12-06", "week_end": "2026-12-12", "fact_checks": [
        fact("f-new", "vnew", "20261210", 520), fact("f-old-acc", "vold", "20261201", 100, verdict="accurate"),
        fact("f-low", "vnew", "20261210", 900, imp=2), fact("f-mis", "vnew", "20261210", 600, verdict="misleading")]}
    (tmp_path / "reels" / "2026-12-06.json").write_text(json.dumps(week))
    cache = {}
    monkeypatch.setattr(reel, "cache_get", lambda cfg, kind, key: cache.get(key))
    return cfg, con, cache


class NoClose:
    def __init__(self, con):
        self.con = con

    def __getattr__(self, k):
        return getattr(self.con, k)

    def close(self):
        pass


def test_only_false_claims_of_importance_3_plus_newest_first():
    st = egregious.settings({})
    checks = [fact("a", "v", "20261201", 10), fact("b", "v", "20261210", 5), fact("c", "v", "20261210", 50),
              fact("d", "v", "20261211", 1, verdict="misleading"), fact("e", "v", "20261212", 1, imp=2)]
    assert [f["id"] for f in egregious.targets(st, checks)] == ["c", "b", "a"]


def test_evidence_must_be_really_there(setup):
    cfg, con, _ = setup
    st = egregious.settings({})
    f = fact("f-new", "vnew", "20261210", 520)
    real = {"egregious": True, "test": "corrected_on_stream", "why": "A guest corrected him first.",
            "evidence": [{"video_id": "vnew", "t": 500, "source": "transcript", "note": "guest",
                          "quote": "That number is wrong, it is closer to three point seven million"},
                         {"video_id": "vnew", "t": 505, "source": "transcript", "note": "made up",
                          "quote": "I know it is really 3.7 million"},                       # not in the transcript
                         {"video_id": "vnew", "t": 520, "source": "transcript", "note": "the claim",
                          "quote": "Turkey took in almost eight million Syrian refugees"}]}  # the claim itself
    v = egregious.verify(con, st, f, real)
    assert v["egregious"] and [e["note"] for e in v["evidence"]] == ["guest"] and v["dropped"] == 2
    fake = {"egregious": True, "test": "said_correct_before", "why": "x",
            "evidence": [{"video_id": "vold", "t": 100, "source": "transcript", "note": "", "quote": "eight million"}]}
    assert not egregious.verify(con, st, f, fake)["egregious"]          # quote not in that line: not egregious
    later = {"egregious": True, "test": "said_correct_before", "why": "x",
             "evidence": [{"video_id": "vnew", "t": 900, "source": "transcript", "note": "", "quote": "move on"}]}
    f_old = fact("f-old", "vold", "20261201", 100)
    assert not egregious.verify(con, st, f_old, later)["egregious"]     # evidence from a later stream never counts
    chat = {"egregious": True, "test": "corrected_on_stream", "why": "x",
            "evidence": [{"video_id": "vnew", "t": 510, "source": "chat", "note": "", "quote": "its 3.7 million not 8"}]}
    assert egregious.verify(con, st, f, chat)["egregious"]


def test_run_asks_within_the_cap_and_writes_the_file(setup, monkeypatch):
    cfg, con, cache = setup
    monkeypatch.setattr(reel, "public_db", lambda cfg: NoClose(con))
    asked = []

    def fake_cli(cfg, st, kind, reqs):
        assert kind == "egregious"
        for key, system, user, schema in reqs:
            asked.append(user)
            assert "three point seven million" in user                  # the guest's correction is in the material
            assert "Turkey has about three point seven" in user          # his earlier correct line (search) too
            cache[key] = {"status": "succeeded", "result": {
                "egregious": True, "test": "said_correct_before", "why": "He gave the right number on Dec 1.",
                "evidence": [{"video_id": "vold", "t": 100, "source": "transcript", "note": "his own words",
                              "quote": "Turkey has about three point seven million Syrian refugees"}]}}
        return len(reqs)

    monkeypatch.setattr(reel, "run_cli", fake_cli)
    out = egregious.run(cfg, max_requests=5)
    assert len(asked) == 1 and out == {"answered": 1, "egregious": 1, "left": 0, "stopped": None}
    data = json.loads(egregious.out_path(cfg).read_text())
    assert data["checks"]["f-new"]["egregious"] and data["checks"]["f-new"]["evidence"][0]["date"] == "20261201"
    asked.clear()
    egregious.run(cfg, max_requests=5)
    assert asked == []                                                  # cached: never asked twice


def test_site_marks_only_still_false_checks():
    ev = [{"video_id": "v", "t": 1, "source": "transcript", "quote": "q", "note": "", "date": "20261201"}]
    eg = {"a": {"egregious": True, "test": "said_correct_before", "why": "w", "evidence": ev},
          "b": {"egregious": True, "test": "said_correct_before", "why": "w", "evidence": ev},
          "c": {"egregious": False, "test": "none", "why": "", "evidence": []},
          "d": {"egregious": True, "test": "said_correct_before", "why": "w", "evidence": []}}
    r = {"fact_checks": [{"id": "a", "verdict": "false"}, {"id": "b", "verdict": "misleading"},   # b: corrected since
                         {"id": "c", "verdict": "false"}, {"id": "d", "verdict": "false"}, {"id": "e", "verdict": "false"}]}
    out = egregious.attach(r, eg)
    assert [f["id"] for f in out["fact_checks"] if "egregious" in f] == ["a"]
    assert out["fact_checks"][0]["egregious"]["why"] == "w"


def test_earlier_search_matches_word_forms_and_needs_two_terms(tmp_path):
    """Version 2 search: 'occupied' finds his earlier 'occupation' line (no stemmer in the index), and a line sharing
    one ordinary word with the claim is not pulled in."""
    con = sqlite3.connect(tmp_path / "p.db")
    con.executescript(publish.PUBLIC_TABLES)
    con.executemany("INSERT INTO videos(id, title, upload_date) VALUES (?, ?, ?)",
                    [("va", "a", "20261101"), ("vb", "b", "20261210")])
    con.executemany("INSERT INTO turns(id, video_id, start, end, speaker, text) VALUES (?, ?, ?, ?, ?, ?)", [
        (1, "va", 10, 12, "Hasan", "Look, the occupation of Gaza by Israel ended in 2005 when they pulled the settlers."),
        (2, "va", 600, 602, "Hasan", "Israel is in the news again today, chat."),
        (3, "va", 900, 902, "Hasan", "Anyway."),
        (4, "vb", 100, 102, "Hasan", "Israel occupied Gaza the whole time, there was never a withdrawal.")])
    con.execute("INSERT INTO turns_fts(turns_fts) VALUES ('rebuild')")
    st = egregious.settings({})
    f = {"id": "x", "video_id": "vb", "date": "20261210", "t": 100,
         "claim": "Israel never withdrew from Gaza; it occupied it continuously",
         "quote": "Israel occupied Gaza the whole time", "correction": "Israel withdrew from Gaza in 2005."}
    got = "\n".join(egregious.earlier_lines(con, st, f))
    assert "occupation of Gaza by Israel ended in 2005" in got
    assert "in the news again today" not in got
    assert "whole time" not in got                    # the claim itself is not earlier
