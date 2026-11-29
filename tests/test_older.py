"""Older YouTube re-uploads: the PC's handoff records (deploy/pc/windows/older_handoff.py), the chat alignment
conversion (deploy/pc/older_export.py) and the hub's intake (pipeline/older_intake.py)."""
import gzip
import importlib
import json
import sqlite3
import sys
from pathlib import Path

import pytest

from conftest import build_project, run, seg, transcript

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "deploy" / "pc" / "windows"))
import older_handoff as oh  # noqa: E402

REC = {"yt": "-abcDEF1234", "date": "2025-03-04", "title": "HasanAbi March 4, 2025 – tariffs, Gaza ceasefire",
       "duration": 600.0, "status": "no_captions"}


def doc(words=600, vid="yt_-abcDEF1234"):
    return transcript(vid, [seg(i * 2.0, i * 2.0 + 1.5, "Hasan", " ".join(["word"] * 10)) for i in range(words // 10)])


def test_video_records_are_youtube_with_the_stream_date_and_a_source_label():
    info, meta, tr = oh.video_records(REC["yt"], REC, doc())
    assert info == {"title": REC["title"], "upload_date": "20250304", "duration": 600,
                    "webpage_url": "https://www.youtube.com/watch?v=-abcDEF1234"}
    assert meta["platform"] == meta["embed_type"] == "youtube" and meta["embed_id"] == "-abcDEF1234"
    assert meta["source_label"] == "YouTube re-upload" and meta["stream_date"] == "2025-03-04"
    assert "stream_start_unix" not in meta and "chat_anchors" not in meta    # no chat: no start time claimed
    assert tr["video_id"] == "-abcDEF1234" and tr["segments"] == doc()["segments"]
    _, meta, _ = oh.video_records(REC["yt"], {**REC, "status": "ok"}, doc(),
                                  {"stream_start_unix": 1741100000, "chat_anchors": [[0.0, 0.4, 0.9]]})
    assert meta["stream_start_unix"] == 1741100000 and meta["stream_start_source"] == "caption_sync"
    assert meta["chat_anchors"] == [[0.0, 0.4, 0.9]] and meta["chat_source_note"] == oh.CHAT_NOTE


def test_placeholders_and_empty_transcripts_are_skipped():
    assert oh.skip_reason({**REC, "title": "HasanAbi July 6, 2025 – NO STREAM TODAY (In NYC)"}, doc()) is not None
    assert "words" in oh.skip_reason(REC, doc(words=100))
    assert oh.skip_reason(REC, doc()) is None


def test_chat_only_for_a_clean_caption_sync():
    assert oh.chat_plan({"status": "ok", "trim_suspect_hours": []}) == (True, oh.CHAT_NOTE)
    assert oh.chat_plan({"status": "no_captions"})[0] is False
    assert oh.chat_plan({"status": "weak", "trim_suspect_hours": []})[0] is False
    ok, why = oh.chat_plan({"status": "ok", "trim_suspect_hours": [0, 1]})
    assert not ok and "trimmed" in why


@pytest.fixture
def older_export(tmp_path, monkeypatch):
    """older_export with its older_sync BASE under tmp_path (older_sync makes folders under ~ when imported)."""
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.syspath_prepend(str(REPO / "deploy" / "pc"))
    for m in ("older_export", "older_sync"):
        sys.modules.pop(m, None)
    mod = importlib.import_module("older_export")
    yield mod
    for m in ("older_export", "older_sync"):
        sys.modules.pop(m, None)


def test_day_log_becomes_stream_clock_chat_in_build_db_format(older_export, tmp_path):
    import datetime as dt
    base = Path(older_export.osy.BASE)
    start = 1741110000                       # 2025-03-04 17:40 UTC
    line = lambda ts, tags, rest: f"@tmi-sent-ts={int(ts * 1000)};{tags} {rest}\n"
    log = [line(start - 300, "id=a0;user-id=1;badges=", ":early!early@x PRIVMSG #hasanabi :before the window"),
           line(start + 10, "id=a1;user-id=7;badges=subscriber/12;subscriber=1;first-msg=0",
                ":erin!erin@x PRIVMSG #hasanabi :hello chat"),
           line(start + 20, "id=a2;user-id=8;badges=", ":frank!frank@x PRIVMSG #hasanabi :\x01ACTION waves\x01"),
           line(start + 25, "id=a3;user-id=9;badges=", ":gus!gus@x PRIVMSG #hasanabi :bad words"),
           line(start + 26, "target-msg-id=a3", ":tmi.twitch.tv CLEARMSG #hasanabi :bad words"),
           line(start + 30, "target-user-id=8;ban-duration=60", ":tmi.twitch.tv CLEARCHAT #hasanabi :frank")]
    (base / "chat").mkdir(parents=True, exist_ok=True)
    with gzip.open(base / "chat" / "2025-03-04.txt.gz", "wt", encoding="utf-8") as f:
        f.writelines(log)
    rows = older_export.chat_rows(dt.date(2025, 3, 4), start - 60, start + 700, start)
    assert [(r["t"], r["author"], r["kind"]) for r in rows] == [
        (10.0, "erin", "msg"), (20.0, "frank", "msg"), (25.0, "gus", "msg"), (30.0, "frank", "mod_action")]
    erin, frank, gus, timeout = rows
    assert erin["subscriber"] == 1 and erin["first_msg"] == 0 and erin["user_id"] == "7"
    assert frank["text"] == "/me waves" and frank["deleted"] == 1      # timed out: Twitch hides earlier messages
    assert gus["deleted"] == 1 and "deleted" not in erin
    assert timeout["text"] == "timeout 60s"
    # the rows load through build_db's replay path (the same file the hub gets as data/chat/<id>.jsonl.gz)
    root = tmp_path / "proj"
    root.mkdir()
    cfg = build_project(root)
    from common import P
    vid = "-abcDEF1234"
    info, meta, tr = oh.video_records(vid, {**REC, "status": "ok"}, doc(),
                                      {"stream_start_unix": start, "chat_anchors": [[0.0, 0.0, 0.9]]})
    (P(cfg, "audio") / f"{vid}.info.json").write_text(json.dumps(info))
    (P(cfg, "audio") / f"{vid}.meta.json").write_text(json.dumps(meta))
    with gzip.open(P(cfg, "chat") / f"{vid}.jsonl.gz", "wt", encoding="utf-8") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)
    (P(cfg, "transcripts") / f"{vid}.json").write_text(json.dumps(tr))
    run(root, "align_chat.py")
    run(root, "build_db.py")
    arc = sqlite3.connect(root / "archive" / "archive.db")
    assert arc.execute("SELECT chat_source, embed_type, upload_date FROM videos WHERE id=?", (vid,)).fetchone() == (
        "replay", "youtube", "20250304")
    assert arc.execute("SELECT t, deleted, kind FROM chat WHERE video_id=? ORDER BY t", (vid,)).fetchall() == [
        (10.0, 0, "msg"), (20.0, 1, "msg"), (25.0, 1, "msg"), (30.0, 0, "mod_action")]


def make_bundle(cfg, folder: Path, vid: str, rec: dict, d: dict, tamper: bool = False) -> dict:
    folder.mkdir(parents=True)
    info, meta, tr = oh.video_records(vid, rec, d)
    for name, obj in ((f"{vid}.info.json", info), (f"{vid}.meta.json", meta), (f"{vid}.json", tr)):
        (folder / name).write_text(json.dumps(obj))
    files = {p.name: oh.sha256(p) for p in folder.iterdir()}
    if tamper:
        (folder / f"{vid}.json").write_text("{}")
    (folder / "manifest.json").write_text(json.dumps({"id": vid, "upload_date": info["upload_date"], "files": files}))
    return files


def test_intake_checks_hashes_refuses_twitch_twins_and_never_overwrites(tmp_path):
    cfg = build_project(tmp_path)
    run(tmp_path, "build_db.py")                     # the archive has v1001 (Twitch, 2026-11-01)
    from common import P
    import older_intake
    inbox = P(cfg, "audio").parent / "incoming"
    vid = REC["yt"]
    make_bundle(cfg, inbox / vid, vid, REC, doc(), tamper=True)
    r = older_intake.intake_one(cfg, inbox / vid)
    assert r["status"] == "bad_copy" and not (P(cfg, "transcripts") / f"{vid}.json").exists()
    (inbox / vid / "manifest.json").unlink()
    import shutil
    shutil.rmtree(inbox / vid)
    make_bundle(cfg, inbox / vid, vid, REC, doc())
    r = older_intake.intake_one(cfg, inbox / vid)
    assert r["status"] == "in_hub" and not (inbox / vid).exists()
    assert json.loads((P(cfg, "audio") / f"{vid}.meta.json").read_text())["source_label"] == "YouTube re-upload"
    # sent again: the same files count as done; a different file already in the hub is kept and reported
    make_bundle(cfg, inbox / vid, vid, REC, doc())
    assert older_intake.intake_one(cfg, inbox / vid)["status"] == "in_hub"
    make_bundle(cfg, inbox / vid, vid, {**REC, "title": "HasanAbi March 4, 2025 – renamed"}, doc())
    r = older_intake.intake_one(cfg, inbox / vid)
    assert r["status"] == "conflict" and "renamed" not in (P(cfg, "audio") / f"{vid}.info.json").read_text()
    # the archive already has this stream from Twitch
    twin = {**REC, "yt": "twinTWIN123", "date": "2026-11-01", "title": "HasanAbi November 1, 2026 – same stream"}
    make_bundle(cfg, inbox / "twinTWIN123", "twinTWIN123", twin, doc())
    r = older_intake.intake_one(cfg, inbox / "twinTWIN123")
    assert r["status"] == "duplicate" and "v1001" in r["why"]
    assert not (P(cfg, "transcripts") / "twinTWIN123.json").exists()
    # the accepted one reaches the site as a YouTube video, without chat
    run(tmp_path, "align_chat.py")
    run(tmp_path, "build_db.py")
    run(tmp_path, "publish.py")
    pub = sqlite3.connect(tmp_path / "public.db")
    assert pub.execute("SELECT embed_type, embed_id, upload_date FROM videos WHERE id=?", (vid,)).fetchone() == (
        "youtube", vid, "20250304")
    assert pub.execute("SELECT COUNT(*) FROM chat WHERE video_id=?", (vid,)).fetchone()[0] == 0
    assert pub.execute("SELECT COUNT(*) FROM turns WHERE video_id=?", (vid,)).fetchone()[0] > 0


def test_prepare_writes_a_bundle_the_intake_accepts(tmp_path, monkeypatch):
    older = tmp_path / "older"
    (older / "transcripts").mkdir(parents=True)
    monkeypatch.setattr(oh, "OLDER", older)
    monkeypatch.setattr(oh, "OUT", older / "handoff")
    folder, why = oh.prepare(REC["yt"], REC, doc())
    man = json.loads((folder / "manifest.json").read_text())
    assert set(man["files"]) == {f"{REC['yt']}.info.json", f"{REC['yt']}.meta.json", f"{REC['yt']}.json"}
    assert all(oh.sha256(folder / n) == h for n, h in man["files"].items())
    assert "no chat" in why and man["upload_date"] == "20250304"
