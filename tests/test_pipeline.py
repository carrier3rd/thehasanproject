import json
import socket
import sqlite3
import subprocess
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from conftest import START, run


# ---------- process.py (GPU-free parts) ----------

def test_chunk_bounds_and_stitch_dedupes_overlap():
    import process as p
    assert p.chunk_bounds(100, 3600, 10) == [(0.0, 100)]
    bounds = p.chunk_bounds(7300, 3600, 10)
    assert bounds == [(0.0, 3610.0), (3600.0, 7210.0), (7200.0, 7300)]
    w = lambda word, s, e, spk: {"word": word, "start": s, "end": e, "speaker": spk}
    # the same three words fall in the overlap zone of both chunks (global 3601..3609)
    c0 = [{"start": 3590, "end": 3609, "speaker": "SPEAKER_00", "text": "x",
           "words": [w("before", 3590, 3591, "SPEAKER_00"), w("one", 3601, 3602, "SPEAKER_00"),
                     w("two", 3604.6, 3605.2, "SPEAKER_00"), w("three", 3608, 3609, "SPEAKER_00")]}]
    c1 = [{"start": 1, "end": 20, "speaker": "SPEAKER_01", "text": "x",
           "words": [w("one", 1, 2, "SPEAKER_01"), w("two", 4.6, 5.2, "SPEAKER_01"), w("three", 8, 9, "SPEAKER_01"),
                     w("after", 19, 20, "SPEAKER_01")]}]
    out = p.stitch([c0, c1, []], bounds, 10)
    words = [x["word"] for s in out for x in s["words"]]
    assert words == ["before", "one", "two", "three", "after"]      # no duplicates, nothing lost
    assert [s["speaker_raw"] for s in out] == ["c000:SPEAKER_00", "c001:SPEAKER_01"]
    assert out[0]["text"] == "before one two" and out[1]["text"] == "three after"


def test_split_by_speaker_and_missing_word_times():
    import process as p
    seg = {"start": 0, "end": 5, "speaker": "A", "text": "hi 42 there",
           "words": [{"word": "hi", "start": 0, "end": 1, "speaker": "A"}, {"word": "42"},
                     {"word": "there", "start": 3, "end": 4, "speaker": "B"}]}
    parts = p.split_by_speaker(seg)
    assert [(x["speaker"], x["text"]) for x in parts] == [("A", "hi 42"), ("B", "there")]


def test_unknown_guest_gets_one_label_across_chunks():
    import process as p
    rng = np.random.default_rng(0)
    hasan, guest, other = (p.l2(rng.normal(size=64)) for _ in range(3))
    noisy = lambda v: p.l2(v + 0.05 * rng.normal(size=64))
    embs = {"c000:S0": noisy(hasan), "c000:S1": noisy(guest), "c001:S0": noisy(guest),
            "c001:S1": noisy(hasan), "c001:S2": noisy(other)}
    smap, scores, clusters = p.name_speakers(embs, {"Hasan": hasan}, 0.55, 0.60)
    assert smap["c000:S0"] == smap["c001:S1"] == "Hasan"
    assert smap["c000:S1"] == smap["c001:S0"] == "Unknown_1"
    assert smap["c001:S2"] == "Unknown_2"
    assert clusters["Unknown_1"] == ["c000:S1", "c001:S0"]
    assert scores["c000:S0"] > 0.9


def test_cleanup_muted_and_repeats():
    import process as p
    s = lambda a, b, t: {"start": a, "end": b, "text": t, "words": []}
    segs = [s(0, 2, "hello"), s(10, 12, "inside mute"), s(20, 21, "Thank you."), s(21, 22, "Thank you."),
            s(22, 23, "thank you"), s(30, 31, "bye"), s(32, 33, "bye")]
    out = p.drop_repeats(p.drop_muted(segs, [[9, 13]]), 3)
    assert [x["text"] for x in out] == ["hello", "bye", "bye"]


def test_rename_only_rewrites_only_changed(project, tmp_path):
    import process as p
    from common import P
    root, cfg = project
    d = P(cfg, "transcripts") / "pilot-test"
    d.mkdir()
    rng = np.random.default_rng(1)
    hasan = p.l2(rng.normal(size=32))
    np.save(P(cfg, "voiceprints") / "Hasan.npy", hasan)
    embs = {"c000:S0": p.l2(hasan + 0.02 * rng.normal(size=32)), "c000:S1": p.l2(rng.normal(size=32))}
    segs = [{"start": 0, "end": 1, "speaker_raw": "c000:S0", "text": "a", "words": []},
            {"start": 2, "end": 3, "speaker_raw": "c000:S1", "text": "b", "words": []}]
    p.save_embs(d / "x.emb.npz", embs)
    p.write_json(d / "x.json", p.finish("x", "m", [(0, 3)], segs, embs, dict(cfg, speaker_match_threshold=0.999999)))
    assert json.loads((d / "x.json").read_text())["segments"][0]["speaker"].startswith("Unknown_")
    r = run(root, "process.py", "--rename-only", "--model", "pilot-test")
    assert "renamed speakers in 1" in r.stdout
    assert [s["speaker"] for s in json.loads((d / "x.json").read_text())["segments"]] == ["Hasan", "Unknown_1"]
    assert "renamed speakers in 0" in run(root, "process.py", "--rename-only", "--model", "pilot-test").stdout
    (P(cfg, "voiceprints") / "Hasan.npy").unlink()


# ---------- download planning ----------

def test_download_plan_prefers_twitch_and_skips_live():
    import download as d
    cfg = {"dedupe_date_days": 1, "dedupe_duration_tolerance": 0.02, "skip_if_ended_within_hours": 2}
    now = 1_800_000_000
    rows = [
        {"id": "v1", "platform": "twitch", "date": "20261101", "duration": "10000", "is_live": "0", "timestamp": str(now - 90000), "url": ""},
        {"id": "yt1", "platform": "youtube", "date": "20261102", "duration": "9900", "is_live": "0", "timestamp": "", "url": ""},
        {"id": "yt2", "platform": "youtube", "date": "20260101", "duration": "5000", "is_live": "0", "timestamp": "", "url": ""},
        {"id": "v2", "platform": "twitch", "date": "20261109", "duration": "3600", "is_live": "0", "timestamp": str(now - 3600 - 600), "url": ""},
        {"id": "v3", "platform": "twitch", "date": "20261109", "duration": "", "is_live": "1", "timestamp": str(now - 100), "url": ""},
    ]
    todo, twins = d.plan(rows, cfg, have=set())
    assert twins["yt1"]["id"] == "v1"
    assert [r["id"] for r in todo] == ["v1", "yt2", "v2", "v3"]            # yt1 waits while the Twitch copy exists
    assert [r["id"] for r in todo if d.is_recent_or_live(r, cfg, now)] == ["v2", "v3"]
    assert d.meta_for(rows[1], twins["yt1"])["twitch_vod_id"] == "1"
    todo, _ = d.plan(rows, cfg, have={"yt1"})
    assert "v1" not in [r["id"] for r in todo]                             # already hold the YouTube copy


# ---------- muted.py ----------

@pytest.mark.parametrize("ext,codec", [("wav", []), ("opus", ["-c:a", "libopus", "-b:a", "64k"])])
def test_muted_span_detected_within_5s(tmp_path, ext, codec):
    import muted
    path = tmp_path / f"a.{ext}"
    src = "anoisesrc=d=30:c=pink:a=0.3,volume=1[a];anullsrc=r=48000:d=25[b];anoisesrc=d=20:c=pink:a=0.3[c];[a][b][c]concat=n=3:v=0:a=1"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", src, "-ar", "48000", "-ac", "1", *codec, str(path)], check=True)
    spans = muted.detect(path, {"mute_noise_db": -70, "mute_min_seconds": 20})
    assert len(spans) == 1
    assert abs(spans[0][0] - 30) < 5 and abs(spans[0][1] - 55) < 5
    assert muted.from_metadata({"muted_segments": [{"offset": 10, "duration": 30}]}) == [[10.0, 40.0]]


# ---------- align_chat.py ----------

def speechlike(seconds, seed):
    rng = np.random.default_rng(seed)
    n = seconds * 100
    env = np.convolve(rng.normal(size=n + 200), np.ones(40) / 40, mode="valid")[:n]
    return (4 + 3 * env + 0.05 * rng.normal(size=n)).astype(np.float32)


def test_anchor_map_finds_trim_and_mid_stream_cut():
    import align_chat as a
    from common import Anchors
    cfg = {"chat_anchor_window_seconds": 60, "chat_anchor_every_minutes": 15, "chat_anchor_max_jump_seconds": 2.0,
           "chat_anchor_bisect_seconds": 30}
    twitch = speechlike(2 * 3600, 3)
    # re-upload: first 95 s trimmed, and 400 s cut out starting at twitch time 3000 s
    yt = np.concatenate([twitch[95 * 100:3000 * 100], twitch[3400 * 100:]])
    yt = yt + 0.1 * np.random.default_rng(9).normal(size=len(yt)).astype(np.float32)   # re-encode noise
    anchors = a.build_anchors(yt, twitch, cfg)
    assert all(c >= 0.5 for _, _, c in anchors), anchors
    m = Anchors([(t, o) for t, o, _ in anchors])
    cut_at = 3000 - 95                                    # transcript time of the cut
    for t in (10, 1500, cut_at - 40, cut_at + 40, 5000, 6500):   # spot checks across the stream
        truth = t + 95 if t < cut_at else t + 495
        assert abs(m.to_chat(t) - truth) <= 2.0, (t, m.to_chat(t), truth, anchors)
    assert m.to_transcript(3200) is None                  # chat sent during the cut maps nowhere
    assert abs(m.to_transcript(3500) - (3500 - 495)) <= 2.0


def test_anchor_same_audio_is_single_zero_anchor():
    import align_chat as a
    cfg = {"chat_anchor_window_seconds": 60, "chat_anchor_every_minutes": 15, "chat_anchor_max_jump_seconds": 2.0,
           "chat_anchor_bisect_seconds": 30}
    x = speechlike(3600, 5)
    assert [(t, o) for t, o, _ in a.build_anchors(x, x, cfg)] == [(0.0, 0.0)]


def test_envelope_decodes_audio(tmp_path):
    import align_chat as a
    path = tmp_path / "t.wav"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:d=3", str(path)], check=True)
    assert abs(len(a.envelope(path)) - 300) <= 2


# ---------- chat_logger.py ----------

IRC = [
    ":tmi.twitch.tv 001 justinfan1 :Welcome",
    "@badge-info=subscriber/14;badges=subscriber/12,premium/1;first-msg=1;id=abc-1;returning-chatter=0;room-id=99;"
    "subscriber=1;tmi-sent-ts=1793500001000;user-id=42;display-name=Al\\sice :alice!alice@alice.tmi.twitch.tv PRIVMSG #teststreamer :hello : world",
    "@first-msg=0;id=abc-2;room-id=99;subscriber=0;tmi-sent-ts=1793500002000;user-id=43 :bob!bob@bob.tmi.twitch.tv PRIVMSG #teststreamer :\x01ACTION waves\x01",
    "PING :tmi.twitch.tv",
    "@login=bob;room-id=99;target-msg-id=abc-2;tmi-sent-ts=1793500003000 :tmi.twitch.tv CLEARMSG #teststreamer :waves",
    "@ban-duration=600;room-id=99;target-user-id=43;tmi-sent-ts=1793500004000 :tmi.twitch.tv CLEARCHAT #teststreamer :bob",
    "@room-id=99;target-user-id=44;tmi-sent-ts=1793500005000 :tmi.twitch.tv CLEARCHAT #teststreamer :eve",
    "@room-id=99;tmi-sent-ts=1793500006000 :tmi.twitch.tv CLEARCHAT #teststreamer",
    "garbage line that should not crash anything",
]


def test_logger_against_fake_irc_server(tmp_path):
    import chat_logger as cl
    from common import load_config
    import yaml
    from conftest import REPO
    cfg = yaml.safe_load((REPO / "config.yaml").read_text())
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    cfg.update(irc_host="127.0.0.1", irc_port=srv.getsockname()[1], log_channels=["teststreamer"], logger_batch_seconds=0.1)
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(cfg))
    cfg = load_config(tmp_path / "config.yaml")
    received = []

    def serve():
        conn, _ = srv.accept()
        conn.settimeout(3)
        for line in IRC:
            conn.sendall((line + "\r\n").encode())
        try:
            while True:
                data = conn.recv(4096)
                if not data:
                    break
                received.append(data.decode())
                if "PONG" in "".join(received):
                    break
        except OSError:
            pass
        time.sleep(0.5)
        conn.close()

    th = threading.Thread(target=serve, daemon=True)
    th.start()
    store = cl.Store(cfg)
    with pytest.raises(ConnectionError):          # server closes -> the caller's reconnect loop takes over
        cl.run_once(cfg, store, time.monotonic() + 10)
    th.join()
    sent = "".join(received)
    assert "CAP REQ :twitch.tv/tags twitch.tv/commands" in sent and "JOIN #teststreamer" in sent
    assert "NICK justinfan" in sent and "PONG :tmi.twitch.tv" in sent
    con = sqlite3.connect(tmp_path / "archive" / "archive.db")
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT * FROM live_msgs ORDER BY ts_ms").fetchall()
    assert [(r["author"], r["text"], r["kind"], r["deleted"]) for r in rows] == [
        ("alice", "hello : world", "msg", 0), ("bob", "/me waves", "msg", 1),
        ("bob", "timeout 600s", "mod_action", 0), ("eve", "ban", "mod_action", 0)]
    a = rows[0]
    assert (a["ts_ms"], a["room_id"], a["msg_id"], a["user_id"], a["badges"], a["first_msg"], a["returning_chatter"], a["subscriber"]) == \
        (1793500001000, "99", "abc-1", "42", "subscriber/12,premium/1", 1, 0, 1)
    assert con.execute("SELECT channel, start_ms, end_ms FROM sessions").fetchall()[0][:] == ("teststreamer", 1793500001000, 1793500002000)
    # a message 31 minutes later opens a new session; one 5 minutes after that extends it
    store.handle(cl.parse_line("@tmi-sent-ts=1793501862000;user-id=1;id=z :a!a@a PRIVMSG #teststreamer :later"))
    store.handle(cl.parse_line("@tmi-sent-ts=1793502162000;user-id=1;id=y :a!a@a PRIVMSG #teststreamer :later2"))
    store.maybe_commit(force=True)
    assert con.execute("SELECT start_ms, end_ms FROM sessions ORDER BY start_ms").fetchall()[1][:] == (1793501862000, 1793502162000)


# ---------- build_db.py + publish.py ----------

def dbs(project):
    root, _ = project
    arc, pub = sqlite3.connect(root / "archive" / "archive.db"), sqlite3.connect(root / "public.db")
    arc.row_factory = pub.row_factory = sqlite3.Row
    return arc, pub


def test_build_db_turns_media_and_chat(project):
    arc, _ = dbs(project)
    turns = arc.execute("SELECT * FROM turns WHERE video_id='v1001' ORDER BY start").fetchall()
    assert turns[0]["text"] == "Welcome back everybody to the broadcast. Today we are talking about the housing market and rent control."
    assert [(t["speaker"], t["is_media"]) for t in turns] == [
        ("Hasan", 0), ("Unknown_1", 0), ("Hasan", 0), ("Unknown_2", 1), ("Unknown_2", 1), ("Hasan", 0)]
    v = arc.execute("SELECT * FROM videos WHERE id='v1001'").fetchone()
    assert (v["chat_source"], v["stream_start_unix"], v["stream_start_source"], v["embed_id"]) == ("live", START, "twitch_info", "v1001")
    chat = arc.execute("SELECT * FROM chat WHERE video_id='v1001' ORDER BY t").fetchall()
    assert len(chat) == 12 and chat[0]["t"] == 5 and chat[0]["source"] == "live"       # post-stream message excluded
    y = arc.execute("SELECT chat_source, stream_start_unix FROM videos WHERE id='ytABCDEFGH1'").fetchone()
    assert tuple(y) == ("replay", None)
    assert arc.execute("SELECT COUNT(*) FROM turns_fts WHERE turns_fts MATCH 'glaciers'").fetchone()[0] == 2
    assert arc.execute("SELECT start, end FROM muted").fetchall()[0][:] == (400.0, 430.0)


def test_build_db_reloads_exactly_the_changed_vod(project):
    root, cfg = project
    from common import P
    assert "reloaded 0 VOD(s)" in run(root, "build_db.py").stdout
    jp = P(cfg, "transcripts") / "ytABCDEFGH1.json"
    doc = json.loads(jp.read_text())
    doc["segments"][0]["text"] += " Solidarity."
    jp.write_text(json.dumps(doc))
    out = run(root, "build_db.py").stdout
    assert "reloaded 1 VOD(s): ytABCDEFGH1" in out and "2 videos" in out
    arc, _ = dbs(project)
    assert arc.execute("SELECT COUNT(*) FROM turns_fts WHERE turns_fts MATCH 'solidarity'").fetchone()[0] == 1
    assert arc.execute("SELECT COUNT(*) FROM turns WHERE video_id='ytABCDEFGH1'").fetchone()[0] == 3   # no duplicates
    arc.close(); _.close()     # Windows can't replace public.db while a connection holds it open:
    import gc; gc.collect()    # earlier tests' unclosed dbs() connections too
    run(root, "publish.py")


def test_public_db_speakers_and_schema(project):
    _, pub = dbs(project)
    turns = pub.execute("SELECT speaker, low_confidence, is_media FROM turns WHERE video_id='v1001' ORDER BY start").fetchall()
    assert [tuple(t) for t in turns] == [("Hasan", 0, 0), ("Guest", 0, 0), ("Hasan", 1, 0), ("Media", 0, 1), ("Media", 0, 1), ("Hasan", 0, 0)]
    assert {r[0] for r in pub.execute("SELECT name FROM speakers")} == {"Hasan", "Guest", "Media"}
    schema = " ".join(r[0] or "" for r in pub.execute("SELECT sql FROM sqlite_master")).lower()
    for banned in ("user_id", "msg_id", "speaker_raw", "speaker_score", "unknown_", "live_msgs"):
        assert banned not in schema
    assert pub.execute("SELECT COUNT(*) FROM turns WHERE speaker LIKE 'Unknown%'").fetchone()[0] == 0
    assert pub.execute("SELECT value FROM meta WHERE key='spec_version'").fetchone()[0] == "4"


def test_public_chat_optout_deleted_and_cut(project):
    _, pub = dbs(project)
    chat = pub.execute("SELECT * FROM chat WHERE video_id='v1001' ORDER BY t").fetchall()
    authors = {c["author"] for c in chat}
    assert "carol_old" not in authors and "carol_new" not in authors            # rename stays excluded via user_id
    removed = [c for c in chat if c["deleted"]]
    assert [c["text"] for c in removed] == ["[deleted by mods]"]
    assert [c["text"] for c in chat if c["kind"] == "mod_action"] == ["timeout 600s"]
    dump = " ".join(str(v) for row in pub.execute("SELECT * FROM chat") for v in row)
    assert "something the mods removed" not in dump and "rename" not in dump
    yt = pub.execute("SELECT t, text FROM chat WHERE video_id='ytABCDEFGH1' ORDER BY t").fetchall()
    assert [tuple(r) for r in yt] == [(4.0, "union strong"), (325.0, "welcome back")]   # cut message dropped, offset applied


def test_chat_minutes_k_anonymity(project):
    _, pub = dbs(project)
    rows = {r["minute"]: r for r in pub.execute("SELECT * FROM chat_minutes WHERE video_id='v1001'")}
    assert rows[0]["msgs"] == 3 and rows[0]["distinct_chatters"] == 3 and json.loads(rows[0]["top_terms"]) == []
    assert rows[0]["first_msg_share"] == pytest.approx(1 / 3, abs=1e-3)
    assert json.loads(rows[1]["top_terms"]) == [["kekw", 6], ["lol", 5]]        # 'secretword' (1 chatter) and @alice never appear
    assert pub.execute("SELECT has_chat_stats FROM videos WHERE id='v1001'").fetchone()[0] == 1


def test_publish_fails_closed_when_optout_check_trips(project):
    import publish
    _, pub = dbs(project)
    assert publish.check(pub, {"nobody"}) == []
    assert any("opt-out" in p for p in publish.check(pub, {"alice"}))
    bad = sqlite3.connect(":memory:")
    bad.executescript(publish.PUBLIC_SCHEMA + "ALTER TABLE chat ADD COLUMN user_id TEXT;")
    assert any("user_id" in p for p in publish.check(bad, set()))


def test_publish_deleted_text_flag_and_id_optout(project, tmp_path):
    """publish_deleted_text: true shows the text; a numeric user_id in optout.txt excludes all of that user's names."""
    import shutil, yaml
    root, _ = project
    alt = tmp_path / "alt"
    shutil.copytree(root, alt, ignore=shutil.ignore_patterns("public*.db"))
    c = yaml.safe_load((alt / "config.yaml").read_text())
    c["publish_deleted_text"] = True
    (alt / "config.yaml").write_text(yaml.safe_dump(c))
    (alt / "optout.txt").write_text("4\n")
    run(alt, "publish.py")
    pub = sqlite3.connect(alt / "public.db")
    authors = {r[0] for r in pub.execute("SELECT author FROM chat")}
    assert "dave" not in authors and "carol_new" in authors
    pub.close()      # Windows can't replace a file that is still open (the site closes its connection per request)
    (alt / "optout.txt").write_text("")
    run(alt, "publish.py")
    pub = sqlite3.connect(alt / "public.db")
    assert pub.execute("SELECT text FROM chat WHERE deleted=1").fetchone()[0] == "something the mods removed"


def test_qa_report_sheet_and_health(project):
    root, cfg = project
    out = run(root, "qa.py").stdout
    assert "media" in out and "recommended" in out and "00:06:40-00:07:10" in out
    sheet = (root / "qa" / "qa_labels.tsv").read_text().splitlines()
    assert sheet[0].split("\t")[-2:] == ["true_speaker", "transcript_ok"] and len(sheet) > 3
    assert "unlabeled" in run(root, "qa.py", "--score").stdout
    health = run(root, "qa.py", "--health").stdout
    assert "low-confidence alignments" in health and "VODs without chat" in health


def test_ban_hides_that_users_earlier_messages(tmp_path):
    import chat_logger as cl
    import yaml
    from common import load_config
    from conftest import REPO
    c = yaml.safe_load((REPO / "config.yaml").read_text())
    c["log_channels"] = ["ch"]
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(c))
    store = cl.Store(load_config(tmp_path / "config.yaml"))
    msg = lambda ts, uid, text: cl.parse_line(f"@tmi-sent-ts={ts};user-id={uid};id=m{ts} :u{uid}!u@u PRIVMSG #ch :{text}")
    for ts, uid in ((1000, 7), (2000, 8), (3000, 7)):
        store.handle(msg(ts, uid, "hi"))
    store.handle(cl.parse_line("@ban-duration=60;target-user-id=7;tmi-sent-ts=4000 :tmi.twitch.tv CLEARCHAT #ch :u7"))
    store.handle(msg(5000, 7, "after the timeout"))
    store.maybe_commit(force=True)
    rows = store.con.execute("SELECT ts_ms, deleted FROM live_msgs WHERE kind='msg' ORDER BY ts_ms").fetchall()
    assert [tuple(r) for r in rows] == [(1000, 1), (2000, 0), (3000, 1), (5000, 0)]


def test_logger_holds_messages_while_another_job_locks_the_db(tmp_path):
    import chat_logger as cl
    import yaml
    from common import P, load_config
    from conftest import REPO
    c = yaml.safe_load((REPO / "config.yaml").read_text())
    c["log_channels"] = ["ch"]
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(c))
    cfg = load_config(tmp_path / "config.yaml")
    store = cl.Store(cfg)
    store.con.execute("PRAGMA busy_timeout=50")
    msg = lambda ts, text: cl.parse_line(f"@tmi-sent-ts={ts};user-id=1;id=m{ts} :u!u@u PRIVMSG #ch :{text}")
    store.handle(msg(1000, "before"))
    store.maybe_commit(force=True)
    other = sqlite3.connect(P(cfg, "archive_db"), timeout=0)
    other.execute("BEGIN IMMEDIATE")                      # another job holds the write lock
    store.handle(msg(2000, "during 1"))
    store.handle(cl.parse_line("@target-msg-id=m2000;tmi-sent-ts=2500 :tmi.twitch.tv CLEARMSG #ch :during 1"))
    store.handle(msg(3000, "during 2"))
    assert len(store.backlog) == 3
    store.maybe_commit(force=True)                        # still locked: nothing lost, nothing written
    assert len(store.backlog) == 3
    other.rollback()
    store.handle(msg(4000, "after"))                      # queues behind the held ones, keeping the order
    store.maybe_commit(force=True)
    assert not store.backlog
    rows = store.con.execute("SELECT ts_ms, text, deleted FROM live_msgs ORDER BY ts_ms").fetchall()
    assert [tuple(r) for r in rows] == [(1000, "before", 0), (2000, "during 1", 1), (3000, "during 2", 0),
                                        (4000, "after", 0)]
    assert store.con.execute("PRAGMA journal_size_limit").fetchone()[0] == 268435456


def test_private_config_overlay(tmp_path):
    import yaml
    from common import cfg_file, load_config
    from conftest import REPO
    priv = tmp_path / "private"
    priv.mkdir()
    (priv / "config.yaml").write_text(yaml.safe_dump({"site_domain": "example.org", "optout_file": "optout.txt",
                                                      "paths": {"archive_db": "/srv/a.db"},
                                                      "reel": {"backfill_from": "2026-09-13"}}))
    c = yaml.safe_load((REPO / "config.yaml").read_text())
    c["private_dir"] = "private"
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(c))
    cfg = load_config(tmp_path / "config.yaml")
    assert cfg["site_domain"] == "example.org" and cfg["paths"]["archive_db"] == "/srv/a.db"
    assert cfg["paths"]["audio"] == "data/audio"
    assert cfg["reel"]["backfill_from"] == "2026-09-13" and cfg["reel"]["max_clips"] == 10   # merged, not replaced
    assert cfg_file(cfg, "optout_file") == priv / "optout.txt"


def test_pending_lists_untranscribed_audio_and_muted(project):
    import pending
    from common import P
    root, cfg = project
    (P(cfg, "audio") / "v1001.opus").write_bytes(b"x")
    (P(cfg, "audio") / "vNEW.opus").write_bytes(b"x")
    assert pending.pending(cfg) == ["vNEW"]                       # v1001 already has a transcript
    assert pending.pending(cfg, model="large-v3-turbo") == ["v1001", "vNEW"]
    out = run(root, "pending.py", "--model", "large-v3-turbo", "--batch", "1").stdout.split()
    assert out == ["data/audio/v1001.opus", "data/muted/v1001.json"]
    for leftover in ("vNEW.mp4", "vNEW.f160.mp4.part", "vNEW.mp4.ytdl"):   # still downloading/converting: not ready
        (P(cfg, "audio") / leftover).write_bytes(b"x")
        assert pending.pending(cfg) == []
        (P(cfg, "audio") / leftover).unlink()
    for f in ("v1001.opus", "vNEW.opus"):
        (P(cfg, "audio") / f).unlink()


def test_download_refresh_meta_fills_missing_times():
    import download as d
    from types import SimpleNamespace
    calls = []
    def runner(cmd, **kw):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
            {"timestamp": 1_800_000_000, "duration": 7200, "upload_date": "20270115", "live_status": "was_live"}))
    row = {"id": "v123", "platform": "twitch", "url": "", "date": "", "duration": "6000", "is_live": "0", "timestamp": ""}
    r = d.refresh_meta(row, runner)
    assert calls[0][-1] == "https://www.twitch.tv/videos/123"
    assert (r["timestamp"], r["duration"], r["date"], r["is_live"]) == (1_800_000_000, 7200, "20270115", 0)
    cfg = {"skip_if_ended_within_hours": 2}
    assert d.is_recent_or_live(r, cfg, now=1_800_000_000 + 7200 + 3600)          # ended 1 h ago -> skip
    assert not d.is_recent_or_live(r, cfg, now=1_800_000_000 + 7200 + 3 * 3600)
    live = lambda cmd, **kw: SimpleNamespace(returncode=0, stderr="", stdout=json.dumps({"is_live": True, "timestamp": 1}))
    assert d.is_recent_or_live(d.refresh_meta(row, live), cfg)
    fail = lambda cmd, **kw: SimpleNamespace(returncode=1, stderr="ERROR: gone", stdout="")
    with pytest.raises(RuntimeError):
        d.refresh_meta(row, fail)
    assert d.refresh_meta(r, fail) is r            # already complete: no lookup


def test_download_fetches_fragments_concurrently(tmp_path, monkeypatch):
    import download
    cfg = {"paths": {"audio": str(tmp_path / "audio"), "logs": str(tmp_path / "logs")}, "download_sleep": [5, 20],
           "audio_format": "opus", "audio_quality": "64K", "download_fragments": 6}
    (tmp_path / "audio").mkdir()
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        (tmp_path / "audio" / "v1.opus").write_bytes(b"x")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(download.subprocess, "run", fake_run)
    monkeypatch.setattr(download, "P", lambda c, k: Path(c["paths"][k]))
    download.fetch({"id": "v1", "platform": "twitch", "url": "https://www.twitch.tv/videos/1"}, cfg)
    i = seen["cmd"].index("--concurrent-fragments")
    assert seen["cmd"][i + 1] == "6"


def test_download_check_complete_catches_cut_off_conversion(tmp_path):
    import download as d
    row = {"id": "v42", "duration": "3600"}
    assert d.check_complete(tmp_path, row, "opus", probe=lambda f: 3600.0) == "no audio produced (skipped as live?)"
    (tmp_path / "v42.opus").write_bytes(b"x")
    (tmp_path / "v42.info.json").write_text("{}")
    assert d.check_complete(tmp_path, row, "opus", probe=lambda f: 3599.0) is None
    assert "0.80 h" in d.check_complete(tmp_path, row, "opus", probe=lambda f: 2880.0)
    (tmp_path / "v42.mp4").write_bytes(b"x")   # yt-dlp deletes this only after a finished conversion
    assert "leftover v42.mp4" in d.check_complete(tmp_path, row, "opus", probe=lambda f: 3600.0)
    assert [f.name for f in d.leftovers(tmp_path, "v42", "opus")] == ["v42.mp4"]
    (tmp_path / "v42.mp4").unlink()
    (tmp_path / "v42.opus.incomplete").write_bytes(b"x")
    assert d.leftovers(tmp_path, "v42", "opus") == []


def test_load_config_strips_hf_token_whitespace(monkeypatch):
    import os
    import common
    monkeypatch.setenv("HF_TOKEN", "hf_abc123\n ")
    common.load_config()
    assert os.environ["HF_TOKEN"] == "hf_abc123"


def test_load_config_rescues_messy_hf_token(monkeypatch):
    import os
    import common
    monkeypatch.setenv("HF_TOKEN", "HF_TOKEN=hf_" + "a1B2" * 8 + "\nsomething else")
    common.load_config()
    assert os.environ["HF_TOKEN"] == "hf_" + "a1B2" * 8


def test_qa_label_and_score(project):
    root, c = project
    import qa
    run(root, "qa.py", "--force")
    rows = qa.read_tsv(root / "qa" / "qa_labels.tsv")
    # first turn: replay once, then call it the opposite of the prediction; the rest: agree with the prediction
    answers = []
    for i, r in enumerate(rows):
        hasan = qa.is_hasan(r["predicted_speaker"])
        answers += (["r", "x"] if i == 0 else []) + [("o" if hasan else "h") if i == 0 else ("h" if hasan else "o"), "y"]
    it = iter(answers)
    played = []
    assert qa.label(c, ask=lambda q: next(it), say=lambda *a: None, play=played.append) == len(rows)
    assert len(played) == len(rows) + 1
    labelled = qa.read_tsv(root / "qa" / "qa_labels.tsv")
    assert all(r["true_speaker"] in ("Hasan", "other") and r["transcript_ok"] == "y" for r in labelled)
    out = run(root, "qa.py", "--score").stdout
    assert f"{len(rows) - 1}/{len(rows)}" in out and "wrong:" in out and "transcript ok 100%" in out
    assert qa.speaker_correct("other", "Unknown_3") and not qa.speaker_correct("other", "Hasan")
    assert qa.speaker_correct("Hasan", "hasan") and not qa.speaker_correct("Hasan", "Unknown_1")


# ---------- older streams: precomputed start + anchors (deploy/pc/older_export.py) ----------

def test_older_stream_meta_anchors_and_gzip_chat(tmp_path):
    import gzip
    from conftest import build_project, transcript, seg
    from common import P
    cfg = build_project(tmp_path)
    audio, tr, chat = P(cfg, "audio"), P(cfg, "transcripts"), P(cfg, "chat")
    vid, s0 = "ytOLDER0001", 1700000000
    (audio / f"{vid}.info.json").write_text(json.dumps({"title": "HasanAbi November 14, 2023", "upload_date": "20231114",
                                                        "duration": 400}))
    (audio / f"{vid}.meta.json").write_text(json.dumps(
        {"platform": "youtube", "embed_type": "youtube", "embed_id": vid, "stream_start_unix": s0,
         "stream_start_source": "caption_sync", "chat_anchors": [[0.0, 0.5, 0.9], [200.0, 100.5, 0.9]]}))
    (tr / f"{vid}.json").write_text(json.dumps(transcript(vid, [
        seg(1, 5, "Auto-captions", "good morning chat", score=None), seg(250, 255, "Auto-captions", "back again", score=None)])))
    rows = [{"t": 10.5, "user_id": "7", "author": "erin", "text": "hi", "badges": "subscriber/1", "subscriber": 1, "kind": "msg"},
            {"t": 60.5, "user_id": "8", "author": "frank", "text": "removed words", "badges": "", "kind": "msg", "deleted": 1},
            {"t": 61.0, "user_id": "8", "author": "frank", "text": "timeout 60s", "kind": "mod_action"},
            {"t": 250.0, "user_id": "7", "author": "erin", "text": "during the cut", "badges": "", "kind": "msg"},
            {"t": 320.5, "user_id": "7", "author": "erin", "text": "after the cut", "badges": "", "kind": "msg"}]
    with gzip.open(chat / f"{vid}.jsonl.gz", "wt") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)
    run(tmp_path, "align_chat.py", "--only", vid)
    run(tmp_path, "build_db.py", "--only", vid)
    run(tmp_path, "publish.py")
    arc, pub = sqlite3.connect(tmp_path / "archive" / "archive.db"), sqlite3.connect(tmp_path / "public.db")
    assert arc.execute("SELECT stream_start_unix, stream_start_source, chat_source FROM videos WHERE id=?",
                       (vid,)).fetchone() == (s0, "caption_sync", "replay")
    assert arc.execute("SELECT transcript_t, offset, method FROM chat_anchors WHERE video_id=? ORDER BY 1",
                       (vid,)).fetchall() == [(0.0, 0.5, "caption_sync"), (200.0, 100.5, "caption_sync")]
    assert arc.execute("SELECT t, deleted, kind, subscriber FROM chat WHERE video_id=? ORDER BY t", (vid,)).fetchall()[:3] == [
        (10.5, 0, "msg", 1), (60.5, 1, "msg", 0), (61.0, 0, "mod_action", 0)]
    got = pub.execute("SELECT t, text FROM chat WHERE video_id=? ORDER BY t", (vid,)).fetchall()
    assert got == [(10.0, "hi"), (60.0, cfg["deleted_placeholder"]), (60.5, "timeout 60s"), (220.0, "after the cut")]
    assert {r[0] for r in pub.execute("SELECT speaker FROM turns WHERE video_id=?", (vid,))} == {"Auto-captions"}
    assert pub.execute("SELECT embed_type, embed_id FROM videos WHERE id=?", (vid,)).fetchone() == ("youtube", vid)

def test_whisper_filler_is_dropped_only_when_isolated():
    from common import hallucinated, spoken
    cfg = {"hallucination_isolation_seconds": 8,
           "hallucination_phrases": ["you", "thank you", "so", "thanks for watching", "music"]}
    s = lambda a, b, t: {"start": a, "end": b, "text": t}
    segs = [s(17, 18, " you"), s(101, 103, "Thank you."), s(221, 222, "so"), s(359, 360, "[Music]"),
            s(361, 362, "..."),                                                 # pre-stream screen: all filler
            s(600, 605, "Welcome back everybody."), s(606, 607, "Thank you."),  # real thanks inside speech
            s(608, 615, "Let's get into the news."),
            s(900, 901, "Thanks for watching!"),                                # filler after the stream ends
            s(1200, 1206, "So, you know what I mean?")]                         # contains stock words, not stock
    assert hallucinated(segs, cfg) == {0, 1, 2, 3, 4, 8}
    assert [x["text"] for x in spoken(segs, cfg)] == ["Welcome back everybody.", "Thank you.",
                                                      "Let's get into the news.", "So, you know what I mean?"]
    assert hallucinated([s(0, 1, "you")], cfg) == {0}
    assert hallucinated([s(0, 1, "you"), s(5, 9, "real words here")], cfg) == set()   # 4 s from speech


def test_build_db_reloads_turns_but_not_chat_when_the_filter_changes(project, tmp_path):
    import shutil, sqlite3, yaml
    root, _ = project
    alt = tmp_path / "alt"
    shutil.copytree(root, alt)
    out = run(alt, "build_db.py").stdout
    assert "reloaded 0 VOD(s)" in out
    c = yaml.safe_load((alt / "config.yaml").read_text())
    c["hallucination_phrases"] = c["hallucination_phrases"] + ["okay chat that was the glacier video"]
    (alt / "config.yaml").write_text(yaml.safe_dump(c))
    con = sqlite3.connect(alt / "archive" / "archive.db")
    chat_ids = [r[0] for r in con.execute("SELECT id FROM chat ORDER BY id")]
    out = run(alt, "build_db.py").stdout
    assert "reloaded 2 VOD(s)" in out
    texts = [r[0] for r in con.execute("SELECT text FROM turns WHERE video_id='v1001'")]
    assert not any("glacier video" in t for t in texts) and any("housing" in t for t in texts)
    assert [r[0] for r in con.execute("SELECT id FROM chat ORDER BY id")] == chat_ids     # chat not reloaded
    fts = lambda q: con.execute("SELECT COUNT(*) FROM turns_fts WHERE turns_fts MATCH ?", (q,)).fetchone()[0]
    assert fts("glacier") == 0 and fts("glaciers") == 2          # search index follows the filtered turns


# ---------- offload_audio.py: audio moved to Google Drive ----------

def _offload_project(tmp_path, now):
    """One finished old VOD (vOLD), one recent (vNEW), one without a transcript (vPEND); a fake rclone 'Drive' folder."""
    import sqlite3
    cfg = {"_root": str(tmp_path), "audio_format": "opus", "whisper_model": "large-v3",
           "paths": {k: str(tmp_path / k) for k in ("audio", "transcripts", "muted", "logs")} | {"archive_db": str(tmp_path / "a.db")}}
    for k in ("audio", "transcripts", "muted", "logs", "drive"):
        (tmp_path / k).mkdir()
    con = sqlite3.connect(tmp_path / "a.db")
    con.execute("CREATE TABLE videos(id TEXT PRIMARY KEY, transcript_hash TEXT)")
    con.execute("CREATE TABLE chat_anchors(video_id TEXT)")
    for vid, age_days, done in (("vOLD", 30, True), ("vNEW", 2, True), ("vPEND", 30, False)):
        (tmp_path / "audio" / f"{vid}.opus").write_bytes(vid.encode() * 1000)
        (tmp_path / "audio" / f"{vid}.info.json").write_text(json.dumps({"timestamp": now - age_days * 86400, "duration": 3600}))
        (tmp_path / "audio" / f"{vid}.meta.json").write_text("{}")
        (tmp_path / "muted" / f"{vid}.json").write_text("[]")
        if done:
            (tmp_path / "transcripts" / f"{vid}.json").write_text(json.dumps({"model": "large-v3", "segments": [{"text": "x"}]}))
            con.execute("INSERT INTO videos VALUES(?, 'h')", (vid,))
            con.execute("INSERT INTO chat_anchors VALUES(?)", (vid,))
    con.commit()
    con.close()
    return cfg


def _fake_rclone(drive, corrupt=False):
    """Stands in for rclone copyto / lsjson / check against a local folder."""
    import hashlib

    def run(cfg, *args, timeout=0):
        out, rc = "", 0
        if args[0] == "copyto":
            src, dst = Path(args[1]), args[2]
            if dst.startswith("fake:"):
                (drive / dst.split("/")[-1]).write_bytes(src.read_bytes()[:-1] if corrupt else src.read_bytes())
            else:
                Path(dst).write_bytes((drive / src.name).read_bytes())
        elif args[0] == "lsjson":
            f = drive / args[-1].split("/")[-1]
            rc = 0 if f.exists() else 3
            out = json.dumps([{"Name": f.name, "Size": f.stat().st_size,
                               "Hashes": {"md5": hashlib.md5(f.read_bytes()).hexdigest()}}]) if f.exists() else ""
        elif args[0] == "check":
            name = args[args.index("--include") + 1]
            rc = 0 if (drive / name).read_bytes() == (Path(args[1]) / name).read_bytes() else 1
        return subprocess.CompletedProcess(args, rc, out, "")
    return run


def test_offload_moves_only_finished_old_audio_and_download_still_counts_it(tmp_path, monkeypatch):
    import common
    import offload_audio as oa
    now = time.time()
    cfg = _offload_project(tmp_path, now)
    drive = tmp_path / "drive"
    monkeypatch.setattr(oa, "rclone", _fake_rclone(drive))
    go, stay = oa.survey(cfg, now)
    assert [p.stem for p in go] == ["vOLD"]
    assert {p.stem: why.split(" (")[0].split(" ago")[0][:14] for p, why in stay} == {"vNEW": "stream ended 2", "vPEND": "no transcript "}
    (tmp_path / "audio" / "vOLD.mp4.part").write_text("x")                 # a download in progress is never moved
    assert oa.survey(cfg, now)[0] == []
    (tmp_path / "audio" / "vOLD.mp4.part").unlink()
    audio = tmp_path / "audio" / "vOLD.opus"
    data = audio.read_bytes()
    assert oa.move_one(cfg, audio, "fake:audio") is None
    assert not audio.exists() and (drive / "vOLD.opus").read_bytes() == data
    assert (tmp_path / "audio" / "vOLD.info.json").exists()                # the small files stay
    row = oa.read_manifest(cfg)[-1]
    assert row["action"] == "moved" and row["size"] == len(data) and row["sha256"] == oa.hashes(drive / "vOLD.opus")[1]
    assert common.offloaded_audio(cfg) == {"vOLD"}                         # download.py adds these to what it holds
    assert oa.restore_one(cfg, "vOLD", "fake:audio") is None
    assert audio.read_bytes() == data and common.offloaded_audio(cfg) == set()


def test_offload_treats_turbo_and_large_v3_transcripts_as_final(tmp_path):
    import offload_audio as oa
    now = time.time()
    cfg = _offload_project(tmp_path, now) | {"whisper_model": "large-v3-turbo", "final_models": ["large-v3", "large-v3-turbo"]}
    (tmp_path / "transcripts" / "vNEW.json").write_text(json.dumps({"model": "large-v3-turbo", "segments": [{"text": "x"}]}))
    assert [p.stem for p in oa.survey(cfg, now + 30 * 86400)[0]] == ["vNEW", "vOLD"]      # old large-v3 + new turbo
    (tmp_path / "transcripts" / "vNEW.json").write_text(json.dumps({"model": "small", "segments": [{"text": "x"}]}))
    assert "not final" in dict((p.stem, w) for p, w in oa.survey(cfg, now + 30 * 86400)[1])["vNEW"]


def test_offload_keeps_the_local_file_when_drive_copy_differs(tmp_path, monkeypatch):
    import common
    import offload_audio as oa
    now = time.time()
    cfg = _offload_project(tmp_path, now)
    monkeypatch.setattr(oa, "rclone", _fake_rclone(tmp_path / "drive", corrupt=True))
    audio = tmp_path / "audio" / "vOLD.opus"
    assert "size on Drive" in oa.move_one(cfg, audio, "fake:audio")
    assert audio.exists() and common.offloaded_audio(cfg) == set() and oa.read_manifest(cfg) == []


def test_media_speakers_stay_media():
    """A named voice heard only through played media (media_speakers) is media like an unknown voice; Hasan is not."""
    from build_db import media_flags
    cfg = {"media_segment_min_seconds": 4, "media_minute_share": 0.6, "media_speakers": ["Ethan Klein"]}
    segs = [{"start": 0, "end": 10, "speaker": "Ethan Klein"}, {"start": 70, "end": 72, "speaker": "Hasan"},
            {"start": 130, "end": 140, "speaker": "Unknown_3"}]
    assert media_flags(segs, cfg) == [1, 0, 1]
    assert media_flags(segs, dict(cfg, media_speakers=[]))[0] == 0   # without the setting he would count as a guest


def test_per_voice_match_threshold():
    import numpy as np
    from process import name_speakers
    prints = {"Hasan": np.array([1.0, 0.0, 0.0]), "Ethan Klein": np.array([0.0, 1.0, 0.0])}
    v = lambda a, b: np.array([a, b, (1 - a * a - b * b) ** 0.5])   # noqa: E731
    embs = {"x": v(0.0, 0.6), "y": v(0.0, 0.8), "z": v(0.6, 0.0)}
    m, _, _ = name_speakers(embs, prints, 0.55, 0.6, {"Ethan Klein": 0.7})
    assert m["x"].startswith("Unknown_") and m["y"] == "Ethan Klein" and m["z"] == "Hasan"
