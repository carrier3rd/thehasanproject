"""archive.db -> public.db: allowlisted columns, public speaker labels, chat minus opt-outs, aggregates.

  python pipeline/publish.py           incremental: only the videos whose archive rows changed are replaced, in place,
                                       in one transaction; a full rebuild instead whenever anything that touches
                                       every row changed (see `fingerprint`), or the last full rebuild is too old
  python pipeline/publish.py --full    build public.db from scratch next to the live file and swap it in

Both give the same public rows: an incremental run writes a changed video with the very code a full rebuild uses, and
row ids are the archive's. What decides "changed" and "full" is described at `video_sigs` and `fingerprint`.

public.db is in WAL mode, so the site and the jobs that read it see the previous publish until the commit and are
never blocked; nothing may open it with immutable=1 or copy it without its -wal file.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import inspect
import json
import os
import re
import secrets
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path

from common import SPEC_VERSION, Anchors, P, cfg_file, connect_archive, get_logger, load_config, replace_file, try_lock

log = get_logger("publish")

PUBLISH_VERSION = "1"      # raise it to make the next publish a full rebuild (the code's own hash does that already)
# the settings that change what is published; any change to one of them means a full rebuild
PUBLISH_SETTINGS = ("speaker_match_threshold", "low_confidence_margin", "deleted_placeholder", "publish_deleted_text",
                    "publish_min_distinct_chatters", "publish_top_terms", "public_speakers")
# meta keys that differ between two publishes of the same content
VOLATILE_META = ("published_at", "publish_mode", "full_rebuild_at", "full_rebuild_why")

PUBLIC_TABLES = """
CREATE TABLE videos(
  id TEXT PRIMARY KEY, title TEXT, upload_date TEXT, duration INTEGER,
  embed_type TEXT, embed_id TEXT, source_url TEXT, has_chat_stats INTEGER);
CREATE TABLE turns(
  id INTEGER PRIMARY KEY, video_id TEXT, start REAL, end REAL,
  speaker TEXT, low_confidence INTEGER, is_media INTEGER, text TEXT);
CREATE VIRTUAL TABLE turns_fts USING fts5(text, speaker, content='turns', content_rowid='id');
CREATE TABLE muted(video_id TEXT, start REAL, end REAL);
CREATE TABLE chat_minutes(
  video_id TEXT, minute INTEGER,
  msgs INTEGER, distinct_chatters INTEGER,
  first_msg_share REAL, top_terms TEXT,
  PRIMARY KEY(video_id, minute));
CREATE TABLE speakers(name TEXT PRIMARY KEY);
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE chat(
  id INTEGER PRIMARY KEY, video_id TEXT, t REAL,
  author TEXT, badges TEXT, first_msg INTEGER, subscriber INTEGER,
  text TEXT, deleted INTEGER, kind TEXT);
CREATE VIRTUAL TABLE chat_fts USING fts5(text, author, content='chat', content_rowid='id');
CREATE TABLE publish_sigs(video_id TEXT PRIMARY KEY, sig TEXT);
CREATE TABLE chat_ranges(video_id TEXT PRIMARY KEY, lo INTEGER, hi INTEGER);
"""
PUBLIC_INDEXES = """
CREATE INDEX idx_turns_vid ON turns(video_id, start);
CREATE INDEX idx_muted_vid ON muted(video_id);
CREATE INDEX idx_chat_vid_t ON chat(video_id, t);
CREATE INDEX idx_chat_author ON chat(author COLLATE NOCASE);
"""
PUBLIC_SCHEMA = PUBLIC_TABLES + PUBLIC_INDEXES
EXPECTED_COLUMNS = {
    "videos": ["id", "title", "upload_date", "duration", "embed_type", "embed_id", "source_url", "has_chat_stats"],
    "turns": ["id", "video_id", "start", "end", "speaker", "low_confidence", "is_media", "text"],
    "muted": ["video_id", "start", "end"],
    "chat_minutes": ["video_id", "minute", "msgs", "distinct_chatters", "first_msg_share", "top_terms"],
    "speakers": ["name"],
    "meta": ["key", "value"],
    "chat": ["id", "video_id", "t", "author", "badges", "first_msg", "subscriber", "text", "deleted", "kind"],
    "publish_sigs": ["video_id", "sig"],
    "chat_ranges": ["video_id", "lo", "hi"],
}
FORBIDDEN_COLUMNS = {"user_id", "msg_id", "room_id", "speaker_raw", "speaker_score"}

_URL = re.compile(r"https?://\S+|www\.\S+")
_MENTION = re.compile(r"@\w+")
_STOP = set("""a an and are as at be but by for from had has have he her his i if in is it its me my no not of on or
our she so that the their them they this to us was we were what who will with you your im its dont just like do did
can all one out up get got about been would there when how why than then too very""".split())


def tokens(text: str) -> set[str]:
    text = _MENTION.sub(" ", _URL.sub(" ", text.lower()))
    out = set()
    for tok in text.split():
        tok = tok.strip(".,!?;:\"'()[]{}<>*~`")
        if 2 <= len(tok) <= 30 and tok not in _STOP:
            out.add(tok)
    return out


def read_optout(cfg: dict) -> set[str]:
    path = cfg_file(cfg, "optout_file")
    if not path.exists():
        return set()
    return {line.split("#")[0].strip().lower() for line in path.read_text().splitlines()} - {""}


# every distinct chat author, by one index seek each (about 300 thousand) instead of a pass over 24 million messages
_AUTHORS = ("WITH RECURSIVE a(x) AS (SELECT MIN(author) FROM chat UNION ALL "
            "SELECT (SELECT MIN(author) FROM chat WHERE author > a.x) FROM a WHERE a.x IS NOT NULL) "
            "SELECT x FROM a WHERE x IS NOT NULL AND lower(x) IN (SELECT v FROM _oo)")


def resolve_optout(arc: sqlite3.Connection, entries: set[str], scan: bool = False) -> tuple[set[str], set[str]]:
    """-> (excluded user_ids, excluded lowercase names). A listed name excludes every user_id that
    ever used it, and every other name those user_ids used, so renames stay excluded.

    Both ways read the same rows and give the same answer. The default finds the listed names among the distinct
    authors in the author index and then reads only those authors' messages (seconds). scan=True is the plain
    pass over every chat message it replaced (minutes on the full archive, 2026-11-29); every full rebuild runs both
    and compares them."""
    if not entries:
        return set(), set()
    arc.execute("CREATE TEMP TABLE IF NOT EXISTS _oo(v TEXT PRIMARY KEY)")
    arc.execute("DELETE FROM _oo")
    arc.executemany("INSERT OR IGNORE INTO _oo VALUES(?)", [(e,) for e in entries])
    ids = set(entries)
    if scan:
        ids |= {r[0] for r in arc.execute(
            "SELECT DISTINCT user_id FROM chat WHERE user_id IS NOT NULL AND lower(author) IN (SELECT v FROM _oo)")}
    else:
        arc.execute("CREATE TEMP TABLE IF NOT EXISTS _ooa(v TEXT PRIMARY KEY)")
        arc.execute("DELETE FROM _ooa")
        arc.executemany("INSERT OR IGNORE INTO _ooa VALUES(?)", [(r[0],) for r in arc.execute(_AUTHORS)])
        ids |= {r[0] for r in arc.execute(
            "SELECT DISTINCT user_id FROM chat WHERE user_id IS NOT NULL AND author IN (SELECT v FROM _ooa)")}
    ids |= {r[0] for r in arc.execute(
        "SELECT DISTINCT user_id FROM live_msgs WHERE user_id IS NOT NULL AND lower(author) IN (SELECT v FROM _oo)")}
    arc.execute("CREATE TEMP TABLE IF NOT EXISTS _ooid(v TEXT PRIMARY KEY)")
    arc.execute("DELETE FROM _ooid")
    arc.executemany("INSERT OR IGNORE INTO _ooid VALUES(?)", [(i,) for i in ids])
    names = set(entries)
    for table in ("chat", "live_msgs"):
        names |= {r[0] for r in arc.execute(
            f"SELECT DISTINCT lower(author) FROM {table} WHERE author IS NOT NULL AND user_id IN (SELECT v FROM _ooid)")}
    return ids, names


def public_speaker(name: str, is_media: int, allowed: set[str]) -> str:
    if name in allowed:
        return name
    return "Media" if is_media else "Guest"


def publish_video(arc, pub, cfg: dict, v, allowed: set[str], ex_ids: set[str], ex_names: set[str],
                  fts: bool = False) -> None:
    """Write one video's public rows. fts: add them to the search indexes too (an incremental publish; a full
    rebuild builds both indexes in one pass at the end)."""
    vid = v["id"]
    thr, margin = cfg["speaker_match_threshold"], cfg["low_confidence_margin"]
    for t in arc.execute("SELECT * FROM turns WHERE video_id=? ORDER BY start", (vid,)):
        score = t["speaker_score"]
        low = int(score is not None and abs(score - thr) < margin)
        pub.execute("INSERT INTO turns(id, video_id, start, end, speaker, low_confidence, is_media, text) VALUES(?,?,?,?,?,?,?,?)",
                    (t["id"], vid, t["start"], t["end"], public_speaker(t["speaker"], t["is_media"], allowed),
                     low, t["is_media"], t["text"]))
    pub.executemany("INSERT INTO muted VALUES(?,?,?)",
                    arc.execute("SELECT video_id, start, end FROM muted WHERE video_id=?", (vid,)).fetchall())

    anchors = Anchors.load(arc, vid)
    duration = float(v["duration"] or 0)
    placeholder = cfg["deleted_placeholder"]
    show_deleted = bool(cfg["publish_deleted_text"])
    authors = {r[0] for r in arc.execute("SELECT DISTINCT lower(author) FROM chat WHERE video_id=? AND author IS NOT NULL", (vid,))}
    minutes = defaultdict(lambda: {"msgs": 0, "first": 0, "who": set(), "terms": defaultdict(set)})
    rows = []
    for c in arc.execute("SELECT * FROM chat WHERE video_id=? ORDER BY t", (vid,)):
        if (c["user_id"] and c["user_id"] in ex_ids) or (c["author"] or "").lower() in ex_names:
            continue
        t = anchors.to_transcript(c["t"])
        if t is None or t < 0 or t > duration + 1:
            continue   # falls in a cut, or outside the published audio
        text = c["text"] if (show_deleted or not c["deleted"]) else placeholder
        rows.append((c["id"], vid, round(t, 3), c["author"], c["badges"], c["first_msg"], c["subscriber"],
                     text, c["deleted"], c["kind"]))
        if c["kind"] == "msg":
            m = minutes[int(t // 60)]
            who = c["user_id"] or c["author"]
            m["msgs"] += 1
            m["first"] += 1 if c["first_msg"] else 0
            m["who"].add(who)
            if not c["deleted"]:
                for tok in tokens(c["text"] or ""):
                    m["terms"][tok].add(who)
    pub.executemany("INSERT INTO chat(id, video_id, t, author, badges, first_msg, subscriber, text, deleted, kind) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)", rows)
    if rows:   # the video's lowest and highest chat id: lets the site count a common word per stream (webcore.py)
        pub.execute("INSERT INTO chat_ranges VALUES(?,?,?)", (vid, min(r[0] for r in rows), max(r[0] for r in rows)))
    k, top = cfg["publish_min_distinct_chatters"], cfg["publish_top_terms"]
    for minute, m in minutes.items():
        terms = sorted(((term, len(users)) for term, users in m["terms"].items()
                        if len(users) >= k and term not in authors), key=lambda x: (-x[1], x[0]))[:top]
        pub.execute("INSERT INTO chat_minutes VALUES(?,?,?,?,?,?)",
                    (vid, minute, m["msgs"], len(m["who"]), round(m["first"] / m["msgs"], 4), json.dumps(terms)))
    pub.execute("INSERT INTO videos VALUES(?,?,?,?,?,?,?,?)",
                (vid, v["title"], v["upload_date"], v["duration"], v["embed_type"], v["embed_id"], v["source_url"],
                 int(bool(minutes))))


    if fts:
        pub.execute("INSERT INTO turns_fts(rowid, text, speaker) SELECT id, text, speaker FROM turns WHERE video_id=?", (vid,))
        pub.execute("INSERT INTO chat_fts(rowid, text, author) SELECT id, text, author FROM chat WHERE video_id=?", (vid,))


def unpublish_video(pub, vid: str) -> None:
    """Remove one video's public rows, search index entries included (FTS5 needs the old text to delete them)."""
    pub.execute("INSERT INTO turns_fts(turns_fts, rowid, text, speaker) "
                "SELECT 'delete', id, text, speaker FROM turns WHERE video_id=?", (vid,))
    pub.execute("INSERT INTO chat_fts(chat_fts, rowid, text, author) "
                "SELECT 'delete', id, text, author FROM chat WHERE video_id=?", (vid,))
    for table in ("turns", "chat", "muted", "chat_minutes", "publish_sigs", "chat_ranges"):
        pub.execute(f"DELETE FROM {table} WHERE video_id=?", (vid,))
    pub.execute("DELETE FROM videos WHERE id=?", (vid,))


# ---------------------------------------------------------------- what changed since the last publish
def publish_key(cfg: dict) -> bytes:
    """A random key kept next to archive.db (private). The signatures stored in public.db are keyed with it, so they
    say nothing about the private rows or the opt-out list they were made from. A lost key only means a full rebuild."""
    path = P(cfg, "archive_db").parent / "publish.key"
    try:
        key = path.read_text(encoding="ascii").strip()
        if len(key) >= 32:
            return key.encode()
    except OSError:
        pass
    key = secrets.token_hex(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(key, encoding="ascii")
    return key.encode()


def code_version() -> str:
    """This file's text and the chat clock mapping it uses: any edit to either makes the next publish a full rebuild."""
    src = Path(__file__).read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(src + inspect.getsource(Anchors).replace("\r\n", "\n").encode()).hexdigest()


def fingerprint(cfg: dict, key: bytes, optout: set[str], ex_ids: set[str], ex_names: set[str]) -> str:
    """Everything that affects EVERY video's public rows: the opt-out list as written and as resolved (the user ids
    and every name they used, so a rename seen in a new stream counts), the publish settings, this code, the public
    schema. When it differs from the one stored at the last publish, per-video signatures mean nothing: full rebuild."""
    doc = {"version": PUBLISH_VERSION, "spec": SPEC_VERSION, "code": code_version(), "schema": PUBLIC_SCHEMA,
           "settings": {k: cfg.get(k) for k in PUBLISH_SETTINGS},
           "optout": sorted(optout), "ex_ids": sorted(ex_ids), "ex_names": sorted(ex_names)}
    return hmac.new(key, json.dumps(doc, sort_keys=True, default=str).encode(), hashlib.sha256).hexdigest()


def video_sigs(arc: sqlite3.Connection, key: bytes) -> dict[str, str]:
    """One signature per publishable video, over what publish_video reads for it.

    In full, column by column: its videos row, its chat clock anchors, its muted spans and every turn.
    Chat (24 million rows, most of archive.db) is summarised from the (video_id, t) index alone, without reading the
    table: per video the number of messages and the sums and range of their ids and times. That is enough because
    the only writer of archive chat, build_db.load_chat, deletes and re-inserts a video's messages as a whole and in
    the same transaction changes the videos row (chat_sig, processed_at), which is part of the signature. A message
    edited in place by hand would not be seen until the nightly full rebuild. Opt-outs never depend on these
    signatures: they are part of `fingerprint`, and the opt-out test reads all of public chat at every publish."""
    hs = {}
    for v in arc.execute("SELECT * FROM videos WHERE transcript_hash IS NOT NULL"):
        hs[v["id"]] = hmac.new(key, repr(tuple(v)).encode(), hashlib.sha256)

    def feed(tag: str, sql: str) -> None:
        cur = arc.cursor()
        cur.row_factory = None                     # plain tuples: much faster than Row over many rows
        cur.execute(sql)
        last, h = None, None
        while True:
            rows = cur.fetchmany(20000)
            if not rows:
                return
            for r in rows:
                if r[0] != last:
                    last, h = r[0], hs.get(r[0])
                    if h is not None:
                        h.update(f"|{tag}|".encode())
                if h is not None:
                    h.update(repr(r).encode())

    feed("anchors", "SELECT video_id, transcript_t, offset FROM chat_anchors ORDER BY video_id, transcript_t")
    feed("muted", "SELECT video_id, start, end FROM muted ORDER BY video_id, rowid")
    feed("turns", "SELECT video_id, id, start, end, speaker, speaker_score, is_media, text FROM turns "
                  "ORDER BY video_id, start, id")
    feed("chat", "SELECT video_id, COUNT(*), MIN(id), MAX(id), SUM(id), MIN(t), MAX(t), TOTAL(t) FROM chat "
                 "INDEXED BY idx_chat_vid_t GROUP BY video_id")
    return {vid: h.hexdigest() for vid, h in hs.items()}


def write_summary(pub: sqlite3.Connection, cfg: dict, fp: str, sigs: dict[str, str], n_names: int, mode: str,
                  why: str = "") -> dict:
    """The tables derived from all videos (speakers, meta) and the signatures this publish was made from."""
    pub.execute("DELETE FROM speakers")
    pub.execute("INSERT INTO speakers SELECT DISTINCT speaker FROM turns")
    pub.execute("DELETE FROM publish_sigs")
    pub.executemany("INSERT INTO publish_sigs VALUES(?,?)", sorted(sigs.items()))
    counts = {t: pub.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("videos", "turns", "chat", "chat_minutes")}
    now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    meta = {"published_at": now, "spec_version": SPEC_VERSION,
            "publish_deleted_text": str(int(bool(cfg["publish_deleted_text"]))),
            "optout_excluded_names": str(n_names), **{f"count_{k}": str(n) for k, n in counts.items()},
            "publish_fingerprint": fp, "publish_mode": mode}
    if mode == "full":
        meta.update(full_rebuild_at=now, full_rebuild_why=why)
    pub.executemany("INSERT OR REPLACE INTO meta VALUES(?,?)", meta.items())
    return counts


def last_publish(dest: Path) -> dict | None:
    """What the live public.db says about the publish that made it, or None when it can't be updated in place."""
    if not dest.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{dest.as_posix()}?mode=ro", uri=True, timeout=30)
        try:
            meta = dict(con.execute("SELECT key, value FROM meta"))
            sigs = dict(con.execute("SELECT video_id, sig FROM publish_sigs"))
            videos = {r[0] for r in con.execute("SELECT id FROM videos")}
            mode = con.execute("PRAGMA journal_mode").fetchone()[0]
        finally:
            con.close()
    except sqlite3.Error:
        return None
    return {"meta": meta, "sigs": sigs, "videos": videos, "wal": mode.lower() == "wal"}


def full_reason(cfg: dict, last: dict | None, fp: str) -> str | None:
    """Why this publish must be a full rebuild, or None when an incremental one is certain to give the same rows."""
    if last is None:
        return "no public.db that can be updated in place"
    if not last["wal"]:
        return "public.db is not in WAL mode"
    if last["meta"].get("publish_fingerprint") != fp:
        return "the opt-out list, a publish setting, the publish code or the schema changed"
    if last["videos"] != set(last["sigs"]):
        return "public.db's videos and its signatures disagree"
    try:
        age = time.time() - time.mktime(time.strptime(last["meta"]["full_rebuild_at"][:19], "%Y-%m-%dT%H:%M:%S"))
    except (KeyError, ValueError):
        return "no record of the last full rebuild"
    max_days = float(cfg.get("publish_full_max_age_days", 8))
    if age > max_days * 86400:
        return f"the last full rebuild is over {max_days:g} days old"
    return None


def check(pub: sqlite3.Connection, ex_names: set[str], scan: bool = True) -> list[str]:
    """Opt-out + schema test. Any returned problem fails the publish. The opt-out test covers all of public chat
    either way: scan=True reads every author in it (a full rebuild); scan=False looks each excluded name up in the
    case-insensitive author index, which finds exactly the messages whose lower(author) is that name."""
    problems = []
    for table, cols in EXPECTED_COLUMNS.items():
        got = [r[1] for r in pub.execute(f"PRAGMA table_info({table})")]
        if got != cols:
            problems.append(f"schema: {table} has columns {got}, expected {cols}")
    for (name,) in pub.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        bad = {r[1] for r in pub.execute(f"PRAGMA table_info('{name}')")} & FORBIDDEN_COLUMNS
        if bad:
            problems.append(f"schema: {name} exposes {sorted(bad)}")
    extra = {r[0] for r in pub.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE '%\\_fts%' ESCAPE '\\'")} - set(EXPECTED_COLUMNS)
    if extra:
        problems.append(f"schema: unexpected tables {sorted(extra)}")
    if ex_names and scan:
        hits = [a for (a,) in pub.execute("SELECT DISTINCT lower(author) FROM chat WHERE author IS NOT NULL") if a in ex_names]
        if hits:
            problems.append(f"opt-out: {len(hits)} opted-out author(s) present in public chat")
    elif ex_names:
        hits = [n for n in sorted(ex_names) if pub.execute(
            "SELECT 1 FROM chat INDEXED BY idx_chat_author WHERE author = ? COLLATE NOCASE LIMIT 1", (n,)).fetchone()]
        if hits:
            problems.append(f"opt-out: {len(hits)} opted-out author(s) present in public chat")
    return problems


# ---------------------------------------------------------------- the two ways to publish
def sidecars(db: Path) -> list[Path]:
    return [db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm")]


def checkpoint(db: Path, wait_s: float = 30) -> bool:
    """Move the write-ahead log into the database file and empty it. False when readers kept it from finishing
    (harmless: the log stays valid and the next publish tries again)."""
    try:
        con = sqlite3.connect(db, timeout=wait_s)
        try:
            busy = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
        finally:
            con.close()
        return not busy
    except sqlite3.Error as e:
        log.warning("checkpoint of %s: %s", db.name, e)
        return False


def swap_in(tmp: Path, dest: Path, wait_s: float) -> None:
    """Move a freshly built database over the live one. The old file's write-ahead log must not survive next to the
    new file (SQLite would replay it into the wrong database), so each try first empties it into the old file, then
    removes it and the shared-memory file, and only then replaces the database. A log that still holds changes is
    never removed. On Windows every step is refused while a reader has the old file open, so this waits for a moment
    when nobody does: the site opens public.db per request, and reel.py, features.py and older_facts.py keep it open
    for a whole step (up to ~35 min; 2026-11-29: 60 s was not enough).
    (On Linux nothing is refused; there a reader that opens the old file in the instant between the last two steps
    could hand its shared-memory file on to the new one. Nothing runs this on Linux since the site moved to Windows.)"""
    wal, shm = sidecars(dest)
    deadline = time.time() + wait_s
    while True:
        try:
            if dest.exists() and wal.exists() and wal.stat().st_size and not checkpoint(dest, wait_s=5):
                raise PermissionError(f"{wal.name} is in use")
            if dest.exists() and wal.exists() and wal.stat().st_size:
                raise PermissionError(f"{wal.name} is not empty")
            for p in (wal, shm):
                if p.exists():
                    p.unlink()
            os.replace(tmp, dest)
            return
        except PermissionError:
            if time.time() > deadline:
                raise
            time.sleep(0.2)


def publish_full(cfg: dict, arc, dest: Path, key: bytes, why: str, optout: set[str], ex_ids: set[str],
                 ex_names: set[str], fp: str) -> int:
    """Called inside the archive read snapshot the opt-outs were resolved in."""
    tmp = dest.with_name("public.tmp.db")
    for p in (tmp, tmp.with_name(tmp.name + "-journal"), *sidecars(tmp)):
        if p.exists():
            p.unlink()
    # The opt-out list resolved a second time, the slow plain way, in the same snapshot. The two always agree; if
    # they ever did not, everything either one excludes stays out, and the fingerprint (made from both) no longer
    # matches what an hourly publish computes, so every publish is a full rebuild until someone has looked.
    scan_ids, scan_names = resolve_optout(arc, optout, scan=True)
    if (scan_ids, scan_names) != (ex_ids, ex_names):
        log.error("OPT-OUT: the two ways of resolving the opt-out list disagree (%d id(s), %d name(s)); using both",
                  len(scan_ids ^ ex_ids), len(scan_names ^ ex_names))
        ex_ids, ex_names = ex_ids | scan_ids, ex_names | scan_names
        fp = fingerprint(cfg, key, optout, ex_ids, ex_names)
    sigs = video_sigs(arc, key)
    pub = sqlite3.connect(tmp)
    pub.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA cache_size=-262144;")   # a scratch file
    pub.executescript(PUBLIC_TABLES)
    allowed = set(cfg["public_speakers"])
    videos = arc.execute("SELECT * FROM videos WHERE transcript_hash IS NOT NULL ORDER BY id").fetchall()
    for v in videos:
        publish_video(arc, pub, cfg, v, allowed, ex_ids, ex_names)
    pub.commit()
    pub.executescript(PUBLIC_INDEXES)          # after the rows: sorted once instead of updated for every row
    pub.execute("INSERT INTO turns_fts(turns_fts) VALUES('rebuild')")
    pub.execute("INSERT INTO chat_fts(chat_fts) VALUES('rebuild')")
    counts = write_summary(pub, cfg, fp, sigs, len(ex_names), "full", why)
    pub.commit()
    arc.rollback()
    # derived once more, now that chat that arrived during the build is visible, for the test
    _, verify_names = resolve_optout(arc, read_optout(cfg))
    arc.rollback()
    problems = check(pub, verify_names | ex_names)
    if set(sigs) != {v["id"] for v in videos}:
        problems.append("the published videos are not the archive's publishable videos")
    if not problems and pub.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() != "wal":
        problems.append("could not switch the new public.db to WAL mode")
    pub.close()
    if problems:
        for p in problems:
            log.error("PUBLISH FAILED: %s", p)
        tmp.unlink()
        return 1
    try:
        swap_in(tmp, dest, wait_s=3600)
    except PermissionError as e:
        log.error("PUBLISH FAILED: public.db stayed open in another program for an hour, the new copy was not "
                  "swapped in (%s)", e)
        tmp.unlink()
        return 1
    size = dest.stat().st_size / 1e6
    print(f"public.db: full rebuild ({why}): {size:.1f} MB, " + ", ".join(f"{n} {k}" for k, n in counts.items()))
    print(f"opt-out test passed ({len(ex_names)} name(s), {len(ex_ids)} id(s) excluded)")
    return 0


def publish(cfg: dict, arc, dest: Path, key: bytes, force_full: str | None = None) -> int:
    # one read snapshot of the archive for the opt-outs, the signatures and the rows, so they can't disagree
    arc.commit()
    arc.execute("BEGIN")
    optout = read_optout(cfg)
    ex_ids, ex_names = resolve_optout(arc, optout)
    fp = fingerprint(cfg, key, optout, ex_ids, ex_names)
    last = last_publish(dest)
    why = force_full or full_reason(cfg, last, fp)
    if why:
        return publish_full(cfg, arc, dest, key, why, optout, ex_ids, ex_names, fp)
    sigs = video_sigs(arc, key)
    videos = {v["id"]: v for v in arc.execute("SELECT * FROM videos WHERE transcript_hash IS NOT NULL ORDER BY id")}
    gone = sorted(set(last["sigs"]) - set(sigs))
    changed = sorted(vid for vid, sig in sigs.items() if last["sigs"].get(vid) != sig)
    if not gone and not changed:
        arc.rollback()
        print(f"public.db: unchanged ({len(sigs)} videos checked, nothing to publish)")
        return 0
    # when most of the archive changed at once (a mass re-alignment, build_db --rebuild), writing it all through the
    # write-ahead log would cost more time and disk than building the file afresh
    arc.execute("CREATE TEMP TABLE IF NOT EXISTS _chg(v TEXT PRIMARY KEY)")
    arc.execute("DELETE FROM _chg")
    arc.executemany("INSERT INTO _chg VALUES(?)", [(v,) for v in changed])
    n_changed = arc.execute("SELECT COUNT(*) FROM chat INDEXED BY idx_chat_vid_t WHERE video_id IN (SELECT v FROM _chg)").fetchone()[0]
    n_all = int(last["meta"].get("count_chat") or 0)
    share = float(cfg.get("publish_full_above_share", 0.4))
    if n_changed > int(cfg.get("publish_full_above_rows", 500_000)) and n_changed > share * n_all:
        return publish_full(cfg, arc, dest, key, f"{len(changed)} videos with {n_changed:,} chat messages changed, over "
                            f"{share:.0%} of the archive", optout, ex_ids, ex_names, fp)
    allowed = set(cfg["public_speakers"])
    pub = sqlite3.connect(dest, timeout=60, isolation_level=None)
    try:
        pub.execute("PRAGMA cache_size=-262144")
        pub.execute("BEGIN IMMEDIATE")
        for vid in gone + [v for v in changed if v in last["sigs"]]:
            unpublish_video(pub, vid)
        for vid in changed:
            publish_video(arc, pub, cfg, videos[vid], allowed, ex_ids, ex_names, fts=True)
        counts = write_summary(pub, cfg, fp, sigs, len(ex_names), "incremental")
        arc.rollback()
        # second, independent derivation of opted-out names for the test, which covers the whole of public chat
        _, verify_names = resolve_optout(arc, read_optout(cfg))
        arc.rollback()
        problems = check(pub, verify_names | ex_names, scan=False)
        if set(sigs) != {r[0] for r in pub.execute("SELECT id FROM videos")}:
            problems.append("the published videos are not the archive's publishable videos")
        if problems:
            pub.execute("ROLLBACK")
            for p in problems:
                log.error("PUBLISH FAILED: %s", p)
            return 1
        pub.execute("COMMIT")
        wal_mb = sidecars(dest)[0].stat().st_size / 1e6 if sidecars(dest)[0].exists() else 0.0   # the extra disk used
    finally:
        pub.close()
    if not checkpoint(dest):
        log.warning("public.db's write-ahead log is still in use by a reader; the next publish empties it")
    new = [v for v in changed if v not in last["sigs"]]
    print(f"public.db: incremental: {len(new)} new, {len(changed) - len(new)} replaced, {len(gone)} removed "
          f"({' '.join(gone + changed)}); now " + ", ".join(f"{n} {k}" for k, n in counts.items())
          + f"; {wal_mb:.0f} MB written")
    print(f"opt-out test passed ({len(ex_names)} name(s), {len(ex_ids)} id(s) excluded)")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--full", action="store_true", help="rebuild public.db from scratch and swap it in")
    ap.add_argument("--lock-wait", type=float, default=120, metavar="MIN",
                    help="how long to wait for another publish to finish (default 120)")
    a = ap.parse_args()
    cfg = load_config()
    lock_path = P(cfg, "logs") / "publish.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+") as lf:          # one publish at a time: the hourly one and the nightly full rebuild
        deadline, told = time.time() + a.lock_wait * 60, False
        while True:
            lf.seek(0)
            if try_lock(lf):
                break
            if time.time() > deadline:
                log.error("PUBLISH FAILED: another publish still holds %s after %g min", lock_path, a.lock_wait)
                return 1
            if not told:
                log.info("another publish is running; waiting for it")
                told = True
            time.sleep(5)
        t0 = time.time()
        arc = connect_archive(cfg)
        try:
            rc = publish(cfg, arc, P(cfg, "public_db"), publish_key(cfg), "asked for (--full)" if a.full else None)
        finally:
            arc.close()
        print(f"publish took {time.time() - t0:.0f} s")
        return rc


if __name__ == "__main__":
    raise SystemExit(main())
