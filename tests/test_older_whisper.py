"""Chat for older no-caption streams (2026-11-29): the Whisper-words alignment (deploy/pc/older_sync.py), the PC's
chat bundles (deploy/pc/windows/older_handoff.py) and the hub's side (pipeline/older_intake.py chat bundles,
align_chat.py reading data/chat/<id>.sync.json)."""
import datetime as dt
import gzip
import importlib
import itertools
import json
import random
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

from conftest import build_project, run, seg, transcript

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "deploy" / "pc" / "windows"))
import older_handoff as oh  # noqa: E402

DAY = dt.date(2025, 3, 4)
MIDNIGHT = dt.datetime(2025, 3, 4, tzinfo=dt.timezone.utc).timestamp()
VOCAB = ["".join(p) for p in itertools.islice(itertools.product("bcdfghjklmnpqrstvwxz", "aeiou", "bcdfghjklmnp",
                                                                 "aeiou", "rstn"), 0, 6000)]
COMMON = ["chat", "lmao", "kekw", "omegalul", "true", "based", "hasan", "what", "this", "that"]


@pytest.fixture
def osy(tmp_path, monkeypatch):
    """older_sync / older_export with BASE under tmp_path, and older_handoff pointed at the same folder."""
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.syspath_prepend(str(REPO / "deploy" / "pc"))
    for m in ("older_export", "older_sync"):
        sys.modules.pop(m, None)
    mod = importlib.import_module("older_sync")
    importlib.import_module("older_export")
    base = Path(mod.BASE)
    (base / "transcripts").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(oh, "OLDER", base)
    monkeypatch.setattr(oh, "OUT", base / "handoff")
    monkeypatch.setattr(oh, "STATE", base / "handoff.json")
    monkeypatch.setattr(oh, "LOG", tmp_path / "older-handoff.log")
    yield mod
    for m in ("older_export", "older_sync"):
        sys.modules.pop(m, None)


def synth(start, hours=3.0, lag=12.3, cut=None, seed=1):
    """A talk track (word every 1.5 s, words from VOCAB) and public chat that repeats some of the words `lag` s after
    they are said, plus chatter at random times over three days. cut=(at, seconds): the upload is missing that many
    seconds of the stream at `at` (video time), as a trimmed re-upload. -> (video words, chat lines (unix, text))."""
    rnd = random.Random(seed)
    stream_words = [(i * 1.5, rnd.choice(VOCAB)) for i in range(int(hours * 3600 / 1.5))]
    chat = []
    for t, w in stream_words:
        if rnd.random() < 0.6:
            for _ in range(rnd.choice((2, 3))):
                chat.append((start + t + lag + rnd.uniform(-2, 4), f"{rnd.choice(COMMON)} {w} {rnd.choice(COMMON)}"))
    for _ in range(60000):
        chat.append((MIDNIGHT - 86400 + rnd.uniform(0, 3 * 86400), f"{rnd.choice(COMMON)} {rnd.choice(VOCAB)}"))
    for _ in range(200000):
        chat.append((MIDNIGHT - 86400 + rnd.uniform(0, 3 * 86400), " ".join(rnd.sample(COMMON, 3))))
    if cut:
        at, n = cut
        video = [(t, w) for t, w in stream_words if t < at] + [(t - n, w) for t, w in stream_words if t >= at + n]
    else:
        video = stream_words
    chat.sort()
    return video, chat


def chat_tokens(osy, chat):
    return [(t, w) for t, txt in chat for w in set(osy.tok(txt))]


@pytest.mark.parametrize("start", [MIDNIGHT + 19 * 3600 + 7.4, MIDNIGHT + 23 * 3600 + 1013.0])  # one crosses midnight
def test_whisper_words_find_a_planted_start(osy, start):
    video, chat = synth(start)
    r = osy.align(video, chat_tokens(osy, chat), DAY, osy.LAG_WHISPER)
    assert r["status"] == "ok" and r["strength"] >= osy.MIN_STRENGTH
    assert abs(r["start_unix"] - start) <= 2.5
    assert r["trim_suspect_hours"] == []


def test_a_trimmed_upload_is_flagged_and_lined_up_piecewise(osy):
    start = MIDNIGHT + 19 * 3600
    video, chat = synth(start, cut=(3600.0, 600.0))
    r = osy.align(video, chat_tokens(osy, chat), DAY, osy.LAG_WHISPER)
    assert r["trim_suspect_hours"]
    ok, why = oh.whisper_chat_plan({**r, "date": str(DAY), "duration": 9000})
    assert ok and "trimmed" in why and "piecewise" in why          # tests/test_older_piecewise.py


def test_weak_fits_get_no_chat(osy):
    rnd = random.Random(5)
    video = [(i * 1.5, rnd.choice(VOCAB)) for i in range(4000)]
    _, chat = synth(MIDNIGHT + 19 * 3600, seed=9)       # chat about a different stream
    r = osy.align(video, chat_tokens(osy, chat), DAY, osy.LAG_WHISPER)
    assert r["status"] in ("weak", "no_fit")
    assert not oh.whisper_chat_plan({**r, "date": str(DAY)})[0]
    assert not oh.whisper_chat_plan(None)[0]
    assert "no public chat log" in oh.whisper_chat_plan({"status": "no_chat_log"})[1]


def test_a_missing_day_log_only_matters_if_the_video_spans_that_day(osy):
    rec = {"status": "ok", "trim_suspect_hours": [], "duration": 3 * 3600, "start_unix": MIDNIGHT + 19 * 3600,
           "chat_days_missing": ["2025-03-05"]}
    assert oh.whisper_chat_plan(rec)[0]
    assert not oh.whisper_chat_plan({**rec, "start_unix": MIDNIGHT + 23 * 3600})[0]


def test_words_from_doc_uses_word_times_and_spreads_segments_without_them(osy):
    doc = {"segments": [{"start": 10.0, "end": 12.0, "text": "hello there",
                         "words": [{"word": "Hello", "start": 10.1}, {"word": "there,", "start": 10.9},
                                   {"word": "it's", "start": None}]},
                        {"start": 20.0, "end": 24.0, "text": "tariffs again basically"}]}
    assert osy.words_from_doc(doc) == [(10.1, "hello"), (10.9, "there"), (20 + 4 / 6, "tariffs"), (22.0, "again"),
                                       (20 + 4 * 5 / 6, "basically")]


def irc(ts, uid, name, text, mid):
    return f"@id={mid};tmi-sent-ts={int(ts * 1000)};user-id={uid};badges= :{name}!{name}@x PRIVMSG #hasanabi :{text}\n"


def write_case(osy, yt, start, hours=2.0):
    """A Whisper transcript in older/transcripts and the two cached day logs for a stream starting at `start`."""
    base = Path(osy.BASE)
    video, chat = synth(start, hours=hours)
    segs = []
    for i in range(0, len(video), 8):
        chunk = video[i:i + 8]
        segs.append({"start": chunk[0][0], "end": chunk[-1][0] + 1.0, "speaker": "Hasan", "speaker_raw": "c000:S0",
                     "score": 0.9, "text": " ".join(w for _, w in chunk),
                     "words": [{"word": w, "start": t, "end": t + 0.4} for t, w in chunk]})
    doc = {"video_id": f"yt_{yt}", "model": "large-v3", "segments": segs}
    (base / "transcripts" / f"yt_{yt}.json").write_text(json.dumps(doc), encoding="utf-8")
    (base / "chat").mkdir(exist_ok=True)
    for d in (DAY, DAY + dt.timedelta(days=1)):
        lo = dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc).timestamp()
        with gzip.open(base / "chat" / f"{d}.txt.gz", "wt", encoding="utf-8") as f:
            f.writelines(irc(t, 100 + i % 50, f"user{i % 50}", txt, f"m{i}")
                         for i, (t, txt) in enumerate(chat) if lo <= t < lo + 86400)
    return doc


def test_sync_whisper_one_records_source_and_strength_and_waits_for_missing_logs(osy):
    start = MIDNIGHT + 20 * 3600 + 3.0
    write_case(osy, "-abcDEF1234", start)
    r = osy.sync_whisper_one("-abcDEF1234", 7200.0, "HasanAbi March 4, 2025 - x", DAY, fetch=False)
    assert r["source"] == "whisper" and r["status"] == "ok" and r["strength"] >= 20
    assert abs(r["start_unix"] - start) <= 2.5 and r["lag_assumed"] == osy.LAG_WHISPER
    assert r["trim_suspect_hours"] == [] and "chat_days_missing" not in r
    assert osy.sync_whisper_one("nothingHere", 7200.0, "t", DAY, fetch=False)["status"] == "no_transcript"
    for p in (Path(osy.BASE) / "chat").iterdir():
        p.unlink()
    r = osy.sync_whisper_one("-abcDEF1234", 7200.0, "t", DAY, fetch=False)
    assert r["status"] == "no_chat_log" and set(r["fetch"].values()) == {"missing"}


def full_bundle(folder: Path, vid: str, rec: dict, d: dict) -> None:
    folder.mkdir(parents=True)
    info, meta, tr = oh.video_records(vid, rec, d)
    for name, obj in ((f"{vid}.info.json", info), (f"{vid}.meta.json", meta), (f"{vid}.json", tr)):
        (folder / name).write_text(json.dumps(obj))
    (folder / "manifest.json").write_text(json.dumps({"id": vid, "upload_date": info["upload_date"],
                                                      "files": {p.name: oh.sha256(p) for p in folder.iterdir()}}))


def test_chat_bundle_goes_to_the_hub_and_reaches_the_site(osy, tmp_path):
    yt = "-abcDEF1234"
    start = MIDNIGHT + 20 * 3600 + 3.0
    doc = write_case(osy, yt, start)
    rec = {"yt": yt, "date": str(DAY), "title": "HasanAbi March 4, 2025 – tariffs", "duration": 7200.0,
           "status": "no_captions"}
    w = osy.sync_whisper_one(yt, 7200.0, rec["title"], DAY, fetch=False)
    # the PC side: a chat bundle with the sidecar and the chat, sha256 in the manifest
    folder, why, n = oh.prepare_chat(yt, w)
    man = json.loads((folder / "manifest.json").read_text())
    assert man["kind"] == "chat" and set(man["files"]) == {f"{yt}.sync.json", f"{yt}.jsonl.gz"} and n > 1000
    side = json.loads((folder / f"{yt}.sync.json").read_text())
    assert side["stream_start_source"] == "whisper_sync" and side["chat_source_note"] == oh.CHAT_NOTE
    assert abs(side["stream_start_unix"] - start) <= 3 and side["sync"]["source"] == "whisper"
    assert all(abs(o) <= 3 for _, o, _ in side["chat_anchors"])
    # a weak record gives no bundle (a trimmed one goes piecewise: tests/test_older_piecewise.py)
    assert oh.prepare_chat(yt, {**w, "status": "weak"})[0] is None

    # the hub side
    root = tmp_path / "proj"
    root.mkdir()
    cfg = build_project(root)
    from common import P
    import older_intake
    inbox = P(cfg, "audio").parent / "incoming"
    inbox.mkdir(exist_ok=True)
    shutil.copytree(folder, inbox / yt)
    r = older_intake.intake_one(cfg, inbox / yt)
    assert r["status"] == "not_loaded" and (inbox / yt).exists()          # the stream is not in the hub yet
    shutil.rmtree(inbox / yt)
    full_bundle(inbox / yt, yt, rec, {**doc, "video_id": yt})
    assert older_intake.intake_one(cfg, inbox / yt)["status"] == "in_hub"
    run(root, "align_chat.py")
    run(root, "build_db.py")
    arc = sqlite3.connect(root / "archive" / "archive.db")
    assert arc.execute("SELECT chat_source FROM videos WHERE id=?", (yt,)).fetchone() == ("none",)
    meta_before = (P(cfg, "audio") / f"{yt}.meta.json").read_bytes()
    # tampered copy: refused, nothing placed
    shutil.copytree(folder, inbox / yt)
    (inbox / yt / f"{yt}.jsonl.gz").write_bytes(b"broken")
    assert older_intake.intake_one(cfg, inbox / yt)["status"] == "bad_copy"
    assert not (P(cfg, "chat") / f"{yt}.jsonl.gz").exists() and not (P(cfg, "chat") / f"{yt}.sync.json").exists()
    shutil.rmtree(inbox / yt)
    shutil.copytree(folder, inbox / yt)
    r = older_intake.intake_one(cfg, inbox / yt)
    assert r["status"] == "in_hub" and r["files"] == {f"{yt}.sync.json": "copied", f"{yt}.jsonl.gz": "copied"}
    assert (P(cfg, "audio") / f"{yt}.meta.json").read_bytes() == meta_before            # meta.json untouched
    # sent again: done; different content: kept the hub's file
    shutil.copytree(folder, inbox / yt)
    assert older_intake.intake_one(cfg, inbox / yt)["status"] == "in_hub"
    other, _, _ = oh.prepare_chat(yt, {**w, "strength": 999})
    shutil.copytree(other, inbox / yt)
    r = older_intake.intake_one(cfg, inbox / yt)
    assert r["status"] == "conflict" and json.loads((P(cfg, "chat") / f"{yt}.sync.json").read_text())["sync"][
        "strength"] == w["strength"]
    # the next build: start time and anchors from the sidecar, the chat on the site
    run(root, "align_chat.py")
    run(root, "build_db.py")
    row = arc.execute("SELECT stream_start_unix, stream_start_source, chat_source FROM videos WHERE id=?", (yt,)).fetchone()
    assert row == (side["stream_start_unix"], "whisper_sync", "replay")
    assert {m for (m,) in arc.execute("SELECT method FROM chat_anchors WHERE video_id=?", (yt,))} == {"whisper_sync"}
    assert arc.execute("SELECT COUNT(*) FROM chat WHERE video_id=?", (yt,)).fetchone()[0] == n
    run(root, "publish.py")
    pub = sqlite3.connect(root / "public.db")
    assert pub.execute("SELECT COUNT(*) FROM chat WHERE video_id=?", (yt,)).fetchone()[0] > 0


def test_send_chat_records_the_outcome_and_only_for_streams_in_the_hub(osy, monkeypatch):
    yt = "-abcDEF1234"
    write_case(osy, yt, MIDNIGHT + 20 * 3600)
    w = osy.sync_whisper_one(yt, 7200.0, "t", DAY, fetch=False)
    state = {yt: {"status": "in_hub", "date": str(DAY)}}
    sent = []
    monkeypatch.setattr(oh, "copy_folder", lambda f: sent.append(sorted(p.name for p in f.iterdir())) or True)
    monkeypatch.setattr(oh, "hub_intake", lambda y: {"id": y, "status": "in_hub"})
    assert oh.send_chat(yt, w, state) == "in_hub"
    assert sent == [sorted([f"{yt}.jsonl.gz", f"{yt}.sync.json", "manifest.json"])]
    assert state[yt]["chat"]["status"] == "in_hub" and state[yt]["chat"]["messages"] > 1000
    assert not (oh.OUT / yt).exists()
    state = {yt: {"status": "in_hub", "date": str(DAY)}}
    assert oh.send_chat(yt, {**w, "status": "weak"}, state) == "rejected"
    assert "weak" in state[yt]["chat"]["why"] and "mode" not in state[yt]["chat"] and len(sent) == 1
    assert oh.send_chat(yt, w, {yt: {"status": "skipped"}}) == "not in hub"
    monkeypatch.setattr(oh, "hub_intake", lambda y: {"id": y, "status": "bad_copy", "why": "x"})
    state = {yt: {"status": "in_hub", "date": str(DAY)}}
    assert oh.send_chat(yt, w, state) == "bad_copy" and "chat" not in state[yt]      # retried next run
