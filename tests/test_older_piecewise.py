"""Chat for trimmed older re-uploads (2026-11-29): piecewise anchors and truncation (deploy/pc/older_export.py
piecewise), the PC's chat bundle for them (deploy/pc/windows/older_handoff.py) and the hub reading it."""
import datetime as dt
import functools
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

from conftest import build_project, run

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "deploy" / "pc" / "windows"))
import older_handoff as oh  # noqa: E402

DAY = dt.date(2025, 3, 4)
MIDNIGHT = dt.datetime(2025, 3, 4, tzinfo=dt.timezone.utc).timestamp()
START = MIDNIGHT + 18 * 3600 + 7.4
LAG = 12.3
VOCAB = ["".join(p) for p in itertools.islice(itertools.product("bcdfghjklmnpqrstvwxz", "aeiou", "bcdfghjklmnp",
                                                                 "aeiou", "rstn"), 0, 9000)]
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
    base = Path(mod.BASE)
    (base / "transcripts").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(oh, "OLDER", base)
    monkeypatch.setattr(oh, "OUT", base / "handoff")
    monkeypatch.setattr(oh, "STATE", base / "handoff.json")
    monkeypatch.setattr(oh, "LOG", tmp_path / "older-handoff.log")
    yield mod
    for m in ("older_export", "older_sync"):
        sys.modules.pop(m, None)


@pytest.fixture
def ox(osy):
    return importlib.import_module("older_export")


@functools.lru_cache(maxsize=None)
def stream(hours=6.0, cuts=(), music_from=None, lag_change=None, seed=1):
    """A talk track (a word every 1.5 s) and public chat that repeats some words LAG s after they are said (spread
    -2..+4 s), plus chatter over three days. cuts: ((stream_t, seconds), ...) missing from the upload. music_from:
    stream time from which nothing said is echoed (end-of-stream music). lag_change: (stream_t, lag) from then on.
    -> (video words, chat lines (unix, text), to_video(stream_t) or None in a cut)."""
    rnd = random.Random(seed)
    said = [(i * 1.5, rnd.choice(VOCAB)) for i in range(int(hours * 3600 / 1.5))]
    chat = []
    for t, w in said:
        if music_from is not None and t >= music_from:
            continue
        lag = lag_change[1] if lag_change and t >= lag_change[0] else LAG
        if rnd.random() < 0.6:
            for _ in range(rnd.choice((2, 3))):
                chat.append((START + t + lag + rnd.uniform(-2, 4), f"{rnd.choice(COMMON)} {w} {rnd.choice(COMMON)}"))
    for _ in range(60000):
        chat.append((MIDNIGHT - 86400 + rnd.uniform(0, 3 * 86400), f"{rnd.choice(COMMON)} {rnd.choice(VOCAB)}"))
    for _ in range(150000):
        chat.append((MIDNIGHT - 86400 + rnd.uniform(0, 3 * 86400), " ".join(rnd.sample(COMMON, 3))))
    chat.sort()

    def to_video(t):
        gone = 0.0
        for at, n in cuts:
            if at <= t < at + n:
                return None
            if t >= at + n:
                gone += n
        return t - gone
    video = [(v, w) for v, w in ((to_video(t), w) for t, w in said) if v is not None]
    return video, chat, to_video


def tokens(osy, chat):
    return [(t, w) for t, txt in chat for w in set(osy.tok(txt))]


def run_piecewise(osy, ox, video, chat):
    ct = tokens(osy, chat)
    r = osy.align(video, ct, DAY, osy.LAG_WHISPER)
    dur = video[-1][0] + 1.5
    return r, ox.piecewise(video, ct, r["offset_raw"], dur), dur


def covered_segments(pw):
    return [s for s in pw["segments"] if s["ok"] and s["hi"] > s["lo"]]


def test_planted_cuts_give_one_offset_per_stretch_each_within_2_s(osy, ox):
    cuts = ((7200.0, 600.0), (16200.0, 90.0))       # 10 minutes at 2:00 and 90 s at 4:30 (stream time)
    video, chat, to_video = stream(cuts=cuts)
    r, pw, dur = run_piecewise(osy, ox, video, chat)
    assert r["trim_suspect_hours"]                                  # the whole-video check flags it, as before
    assert pw["problem"] is None
    segs = covered_segments(pw)
    assert len(segs) == 3
    for s, removed in zip(segs, (0.0, 600.0, 690.0)):
        assert abs(s["offset_raw"] - ox.PIECE_LAG - (START + removed)) <= 2.0, s
        assert s["strength"] >= osy.MIN_STRENGTH
    # each cut located near where it is on the video's clock, and no chat right at it
    for (at, _), cut, p, q in zip(cuts, pw["cuts"], segs, segs[1:]):
        v = to_video(at - 1e-6) + 1e-6                               # video time of the cut
        a, b = cut["between"]
        assert a - 60 <= v <= b + 60
        assert p["hi"] <= v + 60 and q["lo"] >= v - 60 and p["hi"] < q["lo"]
    start, anchors, cov = ox.piece_anchors(pw, ox.PIECE_LAG)
    assert [round(o - anchors[0][1]) for _, o, _ in anchors] == [0, 600, 690]
    assert ox.coverage_hours(cov) == list(range(int(dur // 3600) + 1))
    # every echo line put on the video's clock through the anchors (as the hub maps chat) lands within 5 s of where
    # its word was said + the lag; lines from the removed minutes land nowhere
    said = {}
    for t, w in stream(cuts=())[0]:
        said.setdefault(w, []).append(t)
    off, placed = [], 0
    for ts, txt in chat:
        if not START <= ts <= START + 6 * 3600 + 60:
            continue
        v = ox.to_transcript(anchors, ts - start)
        if not ox.covered(v, cov):
            continue
        placed += 1
        w = txt.split()[1] if len(txt.split()) == 3 else None
        if w in said and len(said[w]) == 1:
            want = to_video(said[w][0])
            assert want is not None, "a line about the removed minutes got a place"
            off.append(v - want)
    assert placed > 20000 and len(off) > 3000
    assert sum(abs(x - LAG - 1.0) <= 5 for x in off) / len(off) > 0.99


def test_end_of_stream_music_is_cut_off_at_the_last_supported_window(osy, ox):
    video, chat, _ = stream(hours=5.0, music_from=4 * 3600 + 300)
    r, pw, dur = run_piecewise(osy, ox, video, chat)
    assert pw["problem"] is None
    segs = covered_segments(pw)
    assert len(segs) == 1
    assert 4 * 3600 + 300 - ox.EDGE_PAD <= segs[0]["hi"] <= 4 * 3600 + 300 + ox.EDGE_PAD
    assert segs[0]["lo"] == 0.0 and abs(segs[0]["offset_raw"] - ox.PIECE_LAG - START) <= 2.0
    start, anchors, cov = ox.piece_anchors(pw, ox.PIECE_LAG)
    assert ox.coverage_hours(cov) == [0, 1, 2, 3]                  # hour 4 (music from 4:05) gets no chat


def test_an_uncut_video_is_one_stretch_covering_everything(osy, ox):
    video, chat, _ = stream(hours=4.0, seed=2)
    r, pw, dur = run_piecewise(osy, ox, video, chat)
    segs = covered_segments(pw)
    assert len(segs) == 1 and pw["cuts"] == [] and pw["problem"] is None
    assert segs[0]["lo"] <= 60 and segs[0]["hi"] >= dur - 60
    assert abs(segs[0]["offset_raw"] - ox.PIECE_LAG - START) <= 2.0


def test_an_offset_change_no_cut_can_make_means_no_chat(osy, ox):
    video, chat, _ = stream(hours=5.0, lag_change=(2.5 * 3600, LAG + 30), seed=4)    # +30 s: less than MIN_JUMP
    r, pw, dur = run_piecewise(osy, ox, video, chat)
    assert pw["problem"] and "too small or backwards" in pw["problem"]
    assert ox.piece_anchors(pw, ox.PIECE_LAG) is None


def test_to_transcript_is_the_hubs_mapping(ox):
    from common import Anchors
    rnd = random.Random(7)
    for _ in range(50):
        anchors = sorted([[0.0, rnd.uniform(-5, 5), 0.9]] + [[rnd.uniform(100, 30000), rnd.uniform(-3000, 3000), 0.9]
                                                             for _ in range(rnd.randint(0, 3))])
        anchors[0][0] = 0.0
        hub = Anchors([(t, o) for t, o, _ in anchors])
        for _ in range(200):
            c = rnd.uniform(-100, 40000)
            assert ox.to_transcript(anchors, c) == hub.to_transcript(c)


def test_coverage_hours_and_spans(ox):
    assert ox.coverage_hours([[0.0, 7000.0], [7300.0, 9000.0]]) == [0, 1, 2]
    assert ox.coverage_hours([[0.0, 3000.0], [10900.0, 12000.0]]) == [0, 3]   # hour 3 has 1100 s, 1 and 2 none
    assert oh.fmt_spans([[0.0, 15840.0], [15880.5, 23094.0]]) == "0:00-4:24, 4:24-6:24"


def irc(ts, uid, name, text, mid):
    return f"@id={mid};tmi-sent-ts={int(ts * 1000)};user-id={uid};badges= :{name}!{name}@x PRIVMSG #hasanabi :{text}\n"


def write_case(osy, yt, video, chat):
    """A Whisper transcript in older/transcripts and the cached day logs (older/chat/) for the synthetic stream."""
    base = Path(osy.BASE)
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


def test_a_trimmed_upload_gets_piecewise_chat_through_the_hub(osy, ox, tmp_path):
    yt = "-trimCUT123"
    video, chat, _ = stream(cuts=((7200.0, 600.0), (16200.0, 90.0)))
    doc = write_case(osy, yt, video, chat)
    dur = video[-1][0] + 1.5
    w = osy.sync_whisper_one(yt, dur, "HasanAbi March 4, 2025 - x", DAY, fetch=False)
    assert w["status"] == "ok" and w["trim_suspect_hours"]
    ok, why = oh.whisper_chat_plan(w)
    assert ok and "piecewise" in why
    folder, why, n = oh.prepare_chat(yt, w)
    assert folder is not None and "piecewise: chat for 0:00-" in why and n > 20000
    side = json.loads((folder / f"{yt}.sync.json").read_text())
    assert side["chat_mode"] == "piecewise" and side["chat_source_note"] == oh.CHAT_NOTE
    assert side["stream_start_source"] == "whisper_sync" and len(side["chat_anchors"]) == 3
    assert side["chat_hours"] == list(range(int(dur // 3600) + 1)) and len(side["chat_coverage"]) == 3
    assert side["sync"]["lag_assumed"] == ox.PIECE_LAG and len(side["sync"]["cuts"]) == 2
    with gzip.open(folder / f"{yt}.jsonl.gz", "rt", encoding="utf-8") as f:
        rows = [json.loads(line) for line in f]
    assert len(rows) == n
    assert all(ox.covered(ox.to_transcript(side["chat_anchors"], r["t"]), side["chat_coverage"]) for r in rows)

    # the hub: intake, align_chat (anchors from the sidecar), build_db: every chat row maps into the covered stretches
    root = tmp_path / "proj"
    root.mkdir()
    cfg = build_project(root)
    from common import Anchors, P
    import older_intake
    rec = {"yt": yt, "date": str(DAY), "title": "HasanAbi March 4, 2025 – trimmed", "duration": dur,
           "status": "no_captions"}
    inbox = P(cfg, "audio").parent / "incoming"
    full = inbox / yt
    full.mkdir(parents=True)
    info, meta, tr = oh.video_records(yt, rec, {**doc, "video_id": yt})
    for name, obj in ((f"{yt}.info.json", info), (f"{yt}.meta.json", meta), (f"{yt}.json", tr)):
        (full / name).write_text(json.dumps(obj))
    (full / "manifest.json").write_text(json.dumps({"id": yt, "upload_date": info["upload_date"],
                                                    "files": {p.name: oh.sha256(p) for p in full.iterdir()}}))
    assert older_intake.intake_one(cfg, full)["status"] == "in_hub"
    shutil.copytree(folder, inbox / yt)
    assert older_intake.intake_one(cfg, inbox / yt)["status"] == "in_hub"
    run(root, "align_chat.py")
    run(root, "build_db.py")
    arc = sqlite3.connect(root / "archive" / "archive.db")
    assert arc.execute("SELECT stream_start_source, chat_source FROM videos WHERE id=?", (yt,)).fetchone() == (
        "whisper_sync", "replay")
    got = arc.execute("SELECT transcript_t, offset FROM chat_anchors WHERE video_id=? ORDER BY transcript_t",
                      (yt,)).fetchall()
    assert [list(a) for a in got] == [a[:2] for a in side["chat_anchors"]]
    anchors = Anchors(got)
    ts = [t for (t,) in arc.execute("SELECT t FROM chat WHERE video_id=?", (yt,))]
    assert len(ts) == n
    assert all(ox.covered(anchors.to_transcript(t), side["chat_coverage"]) for t in ts)


def test_streams_rejected_as_trimmed_before_are_tried_once_more(osy, ox, monkeypatch):
    yt = "-trimCUT123"
    video, chat, _ = stream(cuts=((7200.0, 600.0), (16200.0, 90.0)))
    write_case(osy, yt, video, chat)
    w = osy.sync_whisper_one(yt, video[-1][0] + 1.5, "t", DAY, fetch=False)
    with open(Path(osy.BASE) / "sync_whisper.jsonl", "w", encoding="utf-8") as f:
        f.write(json.dumps(w) + "\n")
    old = {"status": "rejected", "why": "upload looks trimmed (hours [2, 4]): no chat", "at": "2026-11-29T14:00:00"}
    oh.save_json(oh.STATE, {yt: {"status": "in_hub", "date": str(DAY), "chat": old},
                            "weakOne1234": {"status": "in_hub", "date": str(DAY),
                                            "chat": {"status": "rejected", "why": "Whisper sync: weak fit"}}})
    assert oh.retry_piecewise({"chat": old}) and not oh.retry_piecewise({"chat": {**old, "mode": "piecewise"}})
    sent = []
    monkeypatch.setattr(oh, "copy_folder", lambda f: sent.append(f.name) or True)
    monkeypatch.setattr(oh, "hub_intake", lambda y: {"id": y, "status": "in_hub"})
    assert oh.run_chat_all() == {"in_hub": 1}
    st = oh.load_json(oh.STATE, {})
    c = st[yt]["chat"]
    assert c["status"] == "in_hub" and c["mode"] == "piecewise" and c["messages"] > 20000
    assert c["hours"] == list(range(6)) and len(c["coverage"]) == 3
    assert oh.run_chat_all() == {} and sent == [yt]                 # done: not sent again


def test_a_piecewise_failure_is_recorded_and_not_retried(osy, ox, monkeypatch):
    yt = "-lagSHIFT12"
    video, chat, _ = stream(hours=5.0, lag_change=(2.5 * 3600, LAG + 30), seed=4)
    write_case(osy, yt, video, chat)
    w = osy.sync_whisper_one(yt, video[-1][0] + 1.5, "t", DAY, fetch=False)
    w["trim_suspect_hours"] = w["trim_suspect_hours"] or [3]          # as the whole-video check would flag it
    state = {yt: {"status": "in_hub", "date": str(DAY)}}
    assert oh.send_chat(yt, w, state) == "rejected"
    assert state[yt]["chat"]["mode"] == "piecewise" and "too small or backwards" in state[yt]["chat"]["why"]
    assert not oh.retry_piecewise(state[yt])
