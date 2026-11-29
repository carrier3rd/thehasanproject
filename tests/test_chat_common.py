"""Chat search for very common text (kekw): answered stream by stream from public.db's chat_ranges, never ranked.
Counts, time-sorted pages and filters must match the plain path exactly; only best-match order gives way to newest."""
import random
import shutil
import sqlite3

import pytest
from fastapi.testclient import TestClient

import publish

# (id, upload_date); ids are deliberately not in date order (older streams got their chat later) and have gaps
VIDEOS = [("vA", "20261101", 5000), ("vB", "20261102", 1000), ("vC", "20261103", 9000), ("vD", "20261104", 3000),
          ("vNOCHAT", "20261105", None)]
MID = 50   # between one stream's kekw and the whole archive's
WORDS = ["kekw", "kekw", "kekw lul", "lul", "tariffs are up", "kekw kekw kekw", "ceasefire now", "hello"]


def build(path):
    rnd = random.Random(7)
    con = sqlite3.connect(path)
    con.executescript(publish.PUBLIC_SCHEMA)
    for vid, day, base in VIDEOS:
        con.execute("INSERT INTO videos VALUES(?,?,?,600,'youtube',?,'',1)", (vid, f"Stream {vid}", day, vid))
        if base is None:
            continue
        rows, cid = [], base
        for i in range(60):
            cid += rnd.choice((1, 1, 1, 3))                    # gaps, as opted-out or cut messages leave
            author = "rare_one" if i % 40 == 0 else f"user{rnd.randrange(8)}"
            t = float(i // 2)                                  # two messages at every second: ties on t
            rows.append((cid, vid, t, author, "", int(i % 25 == 0), 0, rnd.choice(WORDS), 0, "msg"))
        con.executemany("INSERT INTO chat VALUES(?,?,?,?,?,?,?,?,?,?)", rows)
        con.execute("INSERT INTO chat_ranges VALUES(?,?,?)", (vid, rows[0][0], rows[-1][0]))
    con.execute("INSERT INTO chat_fts(chat_fts) VALUES('rebuild')")
    con.commit()
    con.close()


@pytest.fixture(scope="module")
def dbs(project, tmp_path_factory):
    _, cfg = project
    from webcore import create_app
    d = tmp_path_factory.mktemp("common")
    good = d / "public.db"
    build(good)
    norange = d / "norange.db"
    shutil.copy(good, norange)
    con = sqlite3.connect(norange)
    con.execute("DROP TABLE chat_ranges")
    con.commit()
    con.close()
    overlap = d / "overlap.db"
    shutil.copy(good, overlap)
    con = sqlite3.connect(overlap)
    con.execute("UPDATE chat_ranges SET hi = hi + 5000 WHERE video_id = 'vB'")      # vB's span now covers vD's
    con.commit()
    con.close()

    def app(db, common_at):
        c = {**cfg, "paths": {**cfg["paths"], "public_db": str(db)}, "chat_search_common_matches": common_at}
        return TestClient(create_app(c, "public"))
    return {"plain": app(good, 10**9), "common": app(good, 1), "mid": app(good, MID), "norange": app(norange, 1),
            "overlap": app(overlap, 1)}


def ids(r):
    return [h["id"] for h in r.json()["hits"]]


QUERIES = ["kekw", "lul", "kekw lul", '"ceasefire now"', "tariffs", "kek*", "nothingmatches", '"unbalanced', "*"]


@pytest.mark.parametrize("q", QUERIES)
@pytest.mark.parametrize("extra", [{}, {"from": "2026-11-02", "to": "2026-11-03"}, {"author": "rare_one"},
                                   {"author": "USER3"}, {"first_msg": 1}, {"from": "2026-11-05"}])
def test_timeline_counts_match_the_plain_path(dbs, q, extra):
    want = dbs["plain"].get("/api/search/timeline", params={"q": q, **extra}).json()
    for name in ("common", "norange", "overlap"):
        assert dbs[name].get("/api/search/timeline", params={"q": q, **extra}).json() == want, name


@pytest.mark.parametrize("q", QUERIES)
@pytest.mark.parametrize("sort", ["newest", "oldest"])
@pytest.mark.parametrize("extra", [{}, {"from": "2026-11-02", "to": "2026-11-03"}, {"video": "vC"}, {"video": "vNOCHAT"},
                                   {"author": "rare_one"}, {"author": "@User3"}, {"first_msg": 1}])
def test_time_sorted_pages_match_the_plain_path(dbs, q, sort, extra):
    """Every page, also ones that start part-way into a stream, has the plain path's hits (ties on t broken by id)."""
    plain = dbs["plain"].get("/api/chat/search", params={"q": q, "sort": sort, "limit": 200, **extra}).json()["hits"]
    key = (lambda h: (-int(h["upload_date"]), h["video_id"], h["t"], h["id"])) if sort == "newest" else \
          (lambda h: (int(h["upload_date"]), h["video_id"], h["t"], h["id"]))
    want = [h["id"] for h in sorted(plain, key=key)]
    assert sorted(want) == sorted(h["id"] for h in plain)
    for name in ("common", "norange", "overlap"):
        got = []
        for offset in range(0, len(want) + 7, 7):
            got += ids(dbs[name].get("/api/chat/search", params={"q": q, "sort": sort, "limit": 7, "offset": offset, **extra}))
        assert got == want, name


def test_best_match_for_common_text_is_newest_first_and_says_so(dbs):
    plain = dbs["plain"].get("/api/chat/search", params={"q": "kekw", "limit": 200}).json()
    assert plain["common"] is False and plain["order"] == "relevance"
    for name in ("common", "norange", "overlap"):
        r = dbs[name].get("/api/chat/search", params={"q": "kekw", "limit": 200}).json()
        assert r["common"] is True and r["order"] == "newest"
        assert [h["id"] for h in r["hits"]] == ids(dbs["plain"].get("/api/chat/search",
                                                                     params={"q": "kekw", "limit": 200, "sort": "newest"}))
        assert all("[[kekw]]" in h["snippet"].lower() for h in r["hits"])


def test_below_the_threshold_nothing_changes(dbs):
    """With the threshold between one stream's matches and the archive's, a search that is not common where it looks
    (rarer text, or common text inside one stream or a date range) answers exactly as before, best-match order too."""
    total = dbs["plain"].get("/api/search/timeline", params={"q": "kekw"}).json()["totals"]["chat"]
    assert total >= MID
    assert dbs["mid"].get("/api/chat/search", params={"q": "kekw"}).json()["common"] is True
    for q in QUERIES:
        for extra in ({}, {"video": "vA"}, {"video": "vC"}, {"from": "2026-11-04"}, {"author": "user1"}):
            want = dbs["plain"].get("/api/chat/search", params={"q": q, "limit": 200, **extra}).json()
            # how common the text alone is where it is searched (an author does not make text rarer)
            line = dbs["plain"].get("/api/search/timeline", params={"q": q, "from": extra.get("from", "")}).json()
            n = sum(v["chat"] for v in line["videos"] if v["video_id"] == extra.get("video", v["video_id"]))
            if n >= MID:
                continue
            got = dbs["mid"].get("/api/chat/search", params={"q": q, "limit": 200, **extra}).json()
            assert got == want and got["common"] is False, (q, extra)
    one = dbs["mid"].get("/api/chat/search", params={"q": "kekw", "video": "vC", "limit": 200}).json()
    assert one["order"] == "relevance" and len(one["hits"]) > 10
