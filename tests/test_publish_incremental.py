"""publish.py: an incremental publish gives the same public.db content as a full rebuild, and anything that touches
every row (opt-outs, publish settings, the code) forces a full rebuild."""
import gc
import json
import sqlite3
import time

import pytest
import yaml
from conftest import build_project, run, seg, transcript

import publish
from common import P, connect_archive, load_config


@pytest.fixture()
def proj(tmp_path):
    cfg = build_project(tmp_path)
    run(tmp_path, "align_chat.py")
    run(tmp_path, "align_chat.py", "--set", "ytABCDEFGH1", "0", "0")
    run(tmp_path, "align_chat.py", "--set", "ytABCDEFGH1", "300", "120")
    (tmp_path / "optout.txt").write_text("# opt-outs\ncarol_old\n")
    add_video(cfg, "ytGONESOON01", "A stream that is deleted later", "glaciers again", 3)
    run(tmp_path, "build_db.py")
    assert "full rebuild (no public.db" in run(tmp_path, "publish.py").stdout
    yield tmp_path, cfg
    gc.collect()


def add_video(cfg, vid, title, word, n_chat):
    (P(cfg, "audio") / f"{vid}.info.json").write_text(json.dumps({"title": title, "upload_date": "20261105", "duration": 400}))
    (P(cfg, "audio") / f"{vid}.meta.json").write_text(json.dumps(
        {"platform": "youtube", "source_url": f"https://www.youtube.com/watch?v={vid}", "embed_type": "youtube", "embed_id": vid}))
    segs = [seg(1, 8, "Hasan", f"A new stream about {word} and nothing else."), seg(9, 12, "Unknown_1", "Sure.", score=0.3)]
    (P(cfg, "transcripts") / f"{vid}.json").write_text(json.dumps(transcript(vid, segs)))
    rows = [{"t": 3 + 61 * i, "user_id": str(10 + i), "author": f"u{10 + i}", "text": f"{word} hype @alice", "badges": ""}
            for i in range(n_chat)]
    rows.append({"t": 5, "user_id": "3", "author": "carol_newest", "text": "the opted-out user under a third name", "badges": ""})
    (P(cfg, "chat") / f"{vid}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))


def content(db) -> dict:
    """Everything a reader of public.db can see: every table's rows, and both search indexes entry by entry."""
    con = sqlite3.connect(db)
    try:
        out = {}
        for table in publish.EXPECTED_COLUMNS:
            rows = con.execute(f"SELECT * FROM {table}").fetchall()
            if table == "meta":
                rows = [r for r in rows if r[0] not in publish.VOLATILE_META]
            out[table] = sorted(rows, key=repr)
        for fts in ("turns_fts", "chat_fts"):
            con.execute(f"INSERT INTO {fts}({fts}, rank) VALUES('integrity-check', 1)")     # index == content table
            con.execute(f"CREATE VIRTUAL TABLE temp.v_{fts} USING fts5vocab(main, {fts}, instance)")
            out[fts] = sorted(con.execute(f"SELECT term, doc, col, offset FROM temp.v_{fts}").fetchall())
            out[fts + " search"] = con.execute(
                f"SELECT rowid FROM {fts} WHERE {fts} MATCH 'glaciers OR union OR kekw OR hype' ORDER BY rank, rowid").fetchall()
        out["indexes"] = sorted(r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='index' AND sql IS NOT NULL"))
        out["journal"] = con.execute("PRAGMA journal_mode").fetchone()[0]
        return out
    finally:
        con.close()


def meta(db, key):
    con = sqlite3.connect(db)
    try:
        return con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()[0]
    finally:
        con.close()


def change_everything(root, cfg):
    """A new stream, an edited transcript, re-aligned chat, a metadata edit, changed muted spans and a deletion."""
    add_video(cfg, "ytNEWSTREAM1", "Brand new stream", "tariffs", 6)
    jp = P(cfg, "transcripts") / "ytABCDEFGH1.json"
    doc = json.loads(jp.read_text())
    doc["segments"][0]["text"] += " Solidarity forever."
    jp.write_text(json.dumps(doc))
    run(root, "align_chat.py", "--set", "ytABCDEFGH1", "300", "100")          # re-aligned: chat after the cut moves 20 s
    ip = P(cfg, "audio") / "v1001.info.json"
    info = json.loads(ip.read_text())
    info["title"] = "Solo stream, retitled"
    ip.write_text(json.dumps(info))
    for suffix in (".json",):
        (P(cfg, "transcripts") / f"ytGONESOON01{suffix}").unlink()
    con = connect_archive(cfg)
    for table, col in (("turns", "video_id"), ("chat", "video_id"), ("muted", "video_id"), ("videos", "id")):
        con.execute(f"DELETE FROM {table} WHERE {col}='ytGONESOON01'")
    con.commit()
    con.close()
    run(root, "build_db.py")


def test_incremental_equals_full_rebuild(proj):
    root, cfg = proj
    db = root / "public.db"
    before = content(db)
    assert before["journal"] == "wal" and len(before["videos"]) == 3
    assert not any("carol" in (r[3] or "") for r in before["chat"])

    # nothing changed: nothing is written, not even the publish time
    stamp, published = db.stat().st_mtime_ns, meta(db, "published_at")
    time.sleep(1.1)
    assert "unchanged (3 videos checked" in run(root, "publish.py").stdout
    assert (db.stat().st_mtime_ns, meta(db, "published_at")) == (stamp, published) and content(db) == before

    change_everything(root, cfg)
    out = run(root, "publish.py").stdout
    assert "incremental: 1 new, 2 replaced, 1 removed" in out and "opt-out test passed" in out
    incremental = content(db)
    assert incremental != before
    assert {r[0] for r in incremental["videos"]} == {"v1001", "ytABCDEFGH1", "ytNEWSTREAM1"}
    assert ("v1001", "Solo stream, retitled") in {r[:2] for r in incremental["videos"]}
    assert not [r for t in ("turns", "chat", "muted", "chat_minutes", "publish_sigs") for r in incremental[t]
                if "ytGONESOON01" in r]
    assert (345.0, "welcome back") in {(r[2], r[7]) for r in incremental["chat"]}       # 445 - 100 after re-aligning
    assert not any("carol" in (r[3] or "") for r in incremental["chat"])                # the third name is excluded too
    assert meta(db, "publish_mode") == "incremental"

    out = run(root, "publish.py", "--full").stdout
    assert "full rebuild (asked for (--full))" in out
    assert meta(db, "publish_mode") == "full"
    assert content(db) == incremental                # row for row, both search indexes included
    assert "unchanged" in run(root, "publish.py").stdout
    assert not (root / "public.tmp.db").exists()


def test_what_touches_every_row_forces_a_full_rebuild(proj):
    root, cfg = proj
    db = root / "public.db"
    assert "unchanged" in run(root, "publish.py").stdout

    # an opt-out added
    (root / "optout.txt").write_text("# opt-outs\ncarol_old\nBob\n")
    out = run(root, "publish.py").stdout
    assert "full rebuild (the opt-out list" in out
    con = sqlite3.connect(db)
    assert not con.execute("SELECT COUNT(*) FROM chat WHERE lower(author) IN ('bob', 'carol_old', 'carol_new')").fetchone()[0]
    assert not con.execute("SELECT COUNT(*) FROM chat_fts WHERE chat_fts MATCH 'author:bob'").fetchone()[0]
    con.close()
    assert "unchanged" in run(root, "publish.py").stdout

    # an opted-out user shows up in live chat under a name not seen before: the resolved list changed
    con = connect_archive(cfg)
    con.execute("INSERT INTO live_msgs(ts_ms, channel, user_id, author, text) VALUES(1, 'teststreamer', '2', 'bobby_tables', 'x')")
    con.commit()
    con.close()
    assert "full rebuild (the opt-out list" in run(root, "publish.py").stdout

    # a publish setting
    c = yaml.safe_load((root / "config.yaml").read_text())
    c["publish_top_terms"] = c["publish_top_terms"] + 1
    (root / "config.yaml").write_text(yaml.safe_dump(c))
    assert "full rebuild (the opt-out list, a publish setting" in run(root, "publish.py").stdout
    c["rate_limit_per_minute"] = 999                 # a setting that publishes nothing
    (root / "config.yaml").write_text(yaml.safe_dump(c))
    assert "unchanged" in run(root, "publish.py").stdout

    # the key the signatures are made with is gone
    (root / "archive" / "publish.key").unlink()
    assert "full rebuild (the opt-out list" in run(root, "publish.py").stdout

    # the last full rebuild is too old
    con = sqlite3.connect(db)
    con.execute("UPDATE meta SET value='2020-01-01T00:00:00+0000' WHERE key='full_rebuild_at'")
    con.commit()
    con.close()
    assert "full rebuild (the last full rebuild is over 8 days old)" in run(root, "publish.py").stdout


def test_most_of_the_archive_changed_is_a_full_rebuild(proj):
    root, cfg = proj
    c = yaml.safe_load((root / "config.yaml").read_text())
    c.update(publish_full_above_rows=2, publish_full_above_share=0.2)        # neither is a publish setting
    (root / "config.yaml").write_text(yaml.safe_dump(c))
    assert "unchanged" in run(root, "publish.py").stdout
    before = content(root / "public.db")
    change_everything(root, cfg)
    out = run(root, "publish.py").stdout
    assert "full rebuild (3 videos with 22 chat messages changed, over 20% of the archive)" in out
    after = content(root / "public.db")
    assert after != before and {r[0] for r in after["videos"]} == {"v1001", "ytABCDEFGH1", "ytNEWSTREAM1"}


def test_code_change_forces_a_full_rebuild(proj, monkeypatch):
    root, _ = proj
    cfg = load_config(root / "config.yaml")
    key = publish.publish_key(cfg)
    names = ({"carol_old"}, {"carol_old", "3"}, {"carol_old", "carol_new", "3"})
    fp = publish.fingerprint(cfg, key, *names)
    last = publish.last_publish(root / "public.db")
    assert last["wal"] and publish.full_reason(cfg, last, last["meta"]["publish_fingerprint"]) is None
    monkeypatch.setattr(publish, "PUBLISH_VERSION", "next")
    assert publish.fingerprint(cfg, key, *names) != fp
    monkeypatch.undo()
    monkeypatch.setattr(publish, "code_version", lambda: "edited")
    assert publish.fingerprint(cfg, key, *names) != fp
    monkeypatch.undo()
    assert publish.fingerprint(cfg, key, *names) == fp
    assert publish.fingerprint(cfg, b"another key", *names) != fp
    assert "opt-out list" in publish.full_reason(cfg, last, "another fingerprint")
    assert "WAL" in publish.full_reason(cfg, {**last, "wal": False}, last["meta"]["publish_fingerprint"])
    assert "disagree" in publish.full_reason(cfg, {**last, "videos": {"x"}}, last["meta"]["publish_fingerprint"])
    # the stored signatures give nothing away without the key
    assert all(len(s) == 64 for s in last["sigs"].values()) and len(set(last["sigs"].values())) == 3


def test_readers_are_never_blocked_and_a_failed_publish_changes_nothing(proj, monkeypatch):
    root, cfg = proj
    db = root / "public.db"
    cfg = load_config(root / "config.yaml")
    reader = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, isolation_level=None)   # as the site opens it
    reader.execute("BEGIN")
    n_before = reader.execute("SELECT COUNT(*) FROM videos").fetchone()[0]           # a reader in the middle of a request
    before = content(db)

    change_everything(root, cfg)
    arc = connect_archive(cfg)
    monkeypatch.setattr(publish, "check", lambda pub, names, scan=True: ["opt-out: pretend an opted-out author got through"])
    assert publish.publish(cfg, arc, db, publish.publish_key(cfg)) == 1
    assert content(db) == before                                                     # rolled back as a whole
    monkeypatch.undo()
    assert publish.publish(cfg, arc, db, publish.publish_key(cfg)) == 0
    arc.close()

    assert reader.execute("SELECT COUNT(*) FROM videos").fetchone()[0] == n_before   # still its own snapshot
    assert reader.execute("SELECT COUNT(*) FROM chat WHERE video_id='ytGONESOON01'").fetchone()[0] > 0
    reader.execute("COMMIT")
    assert reader.execute("SELECT COUNT(*) FROM chat WHERE video_id='ytGONESOON01'").fetchone()[0] == 0
    assert reader.execute("SELECT COUNT(*) FROM chat WHERE video_id='ytNEWSTREAM1'").fetchone()[0] == 6
    reader.close()
    assert content(db) != before


def test_fast_optout_resolution_and_test_match_the_plain_scan(proj):
    """Names are matched without regard to ASCII case, and a user id links every name it used, both ways."""
    root, cfg = proj
    con = connect_archive(cfg)
    con.execute("INSERT INTO chat(video_id, t, user_id, author, text) VALUES('v1001', 30, '77', 'MiXed_Case', 'hi')")
    con.execute("INSERT INTO chat(video_id, t, user_id, author, text) VALUES('v1001', 31, '77', 'Second_Name', 'hi')")
    con.execute("INSERT INTO chat(video_id, t, user_id, author, text) VALUES('v1001', 32, NULL, 'MIXED_CASE', 'no id')")
    con.execute("INSERT INTO chat(video_id, t, user_id, author, text) VALUES('v1001', 33, '78', 'mixed_case2', 'someone else')")
    con.commit()
    for entries in ({"mixed_case"}, {"carol_old", "u11"}, {"77"}, {"nobody_here"}, {"alice", "bob", "dave", "2"}, set()):
        fast = publish.resolve_optout(con, entries)
        assert fast == publish.resolve_optout(con, entries, scan=True), entries
    ids, names = publish.resolve_optout(con, {"mixed_case"})
    assert ids == {"mixed_case", "77"} and names == {"mixed_case", "second_name"}
    con.close()

    pub = sqlite3.connect(":memory:")
    pub.executescript(publish.PUBLIC_SCHEMA)
    pub.execute("INSERT INTO chat(id, video_id, t, author, text) VALUES(1, 'v', 1, 'Second_NAME', 'x')")
    pub.execute("INSERT INTO chat(id, video_id, t, author, text) VALUES(2, 'v', 2, 'second_name2', 'x')")
    for names, hit in (({"second_name"}, True), ({"second_name2", "zz"}, True), ({"second"}, False), (set(), False)):
        for scan in (True, False):
            assert any("opt-out" in p for p in publish.check(pub, names, scan=scan)) == hit, (names, scan)


def test_full_rebuild_never_keeps_the_old_write_ahead_log(proj):
    """The swap empties the old file's log first; a log left without its database is removed."""
    root, cfg = proj
    db = root / "public.db"
    change_everything(root, cfg)
    assert "incremental" in run(root, "publish.py").stdout
    expect = content(db)
    wal = root / "public.db-wal"
    # leave committed changes in the log, as a publish whose final checkpoint was held up by a reader does
    con = sqlite3.connect(db)
    con.execute("PRAGMA wal_autocheckpoint=0")
    con.execute("UPDATE meta SET value='x' WHERE key='published_at'")
    con.commit()
    hold = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)     # a reader: it can't empty the log when it closes
    hold.execute("SELECT COUNT(*) FROM meta").fetchone()
    con.close()
    hold.close()
    assert wal.stat().st_size > 0
    assert "full rebuild" in run(root, "publish.py", "--full").stdout
    assert not wal.exists() or wal.stat().st_size == 0
    assert content(db) == expect

    db.unlink()                                     # a log with no database next to it (a copied folder)
    for p in publish.sidecars(db):
        p.write_bytes(b"stale" * 100)
    assert "full rebuild (no public.db" in run(root, "publish.py").stdout
    assert content(db) == expect


def test_hub_publishes_when_the_optout_list_or_publish_code_changes(tmp_path, monkeypatch):
    import sys
    from conftest import REPO
    sys.path.insert(0, str(REPO / "win"))
    import hub
    build_project(tmp_path)
    monkeypatch.setenv("VOD_ARCHIVE_CONFIG", str(tmp_path / "config.yaml"))
    monkeypatch.setattr(hub, "say", lambda msg: None)
    a = hub.publish_inputs()
    assert a == hub.publish_inputs()
    (tmp_path / "optout.txt").write_bytes(b"someone\n")
    b = hub.publish_inputs()
    assert b != a
    (tmp_path / "optout.txt").write_bytes(b"someone\r\n")        # line endings alone change nothing
    assert hub.publish_inputs() == b
