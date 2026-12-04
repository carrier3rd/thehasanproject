"""The large-v3 clip check (clipcheck.py, owner 2026-12-03): clips are listed once, a misheard quote holds the clip
off the served reel and files a report, and resolving the report puts it back (or keeps it down when withdrawn)."""
import json

import clipcheck
import feedback


def _cfg(tmp_path):
    (tmp_path / "reels").mkdir()
    return {"_root": str(tmp_path), "paths": {"reels": str(tmp_path / "reels"), "feedback": str(tmp_path / "fb.db")}}


def _reel(tmp_path, week="2026-11-22"):
    lines = [{"t": 100.0, "speaker": "Hasan", "text": "We should nationalize every grocery store tomorrow."},
             {"t": 400.0, "speaker": "Hasan", "text": "The war ended in 1975."}]
    r = {"week": week, "week_end": "2026-11-28", "streams": [], "generated_at": "x",
         "clips": [{"id": "c-v1-95", "video_id": "v1", "start": 95.0, "end": 130.0, "severity": 3,
                    "quote": "nationalize every grocery store", "lines": lines[:1]}],
         "fact_checks": [{"id": "f-v1-400", "video_id": "v1", "t": 400.0, "claim": "c", "quote": "ended in 1975"}],
         "wrong": [{"id": "w-v1-400", "kind": "wrong", "fact_id": "f-v1-400", "video_id": "v1", "start": 392.0,
                    "end": 410.0, "t": 400.0, "quote": "ended in 1975", "lines": lines[1:]}]}
    (tmp_path / "reels" / f"{week}.json").write_text(json.dumps(r))
    return r


def test_judge_passes_small_slips_and_catches_changed_words():
    assert clipcheck.judge("nationalize every grocery store", "", "uh we should nationalize, every grocery store")["status"] == "ok"
    bad = clipcheck.judge("nationalize every grocery store", "", "we should rationalize every grocery store")
    assert bad["status"] == "mismatch" and bad["missed"] == ["nationalize"]
    long_q = " ".join(f"w{i}" for i in range(25))
    assert clipcheck.judge(long_q, "", long_q.replace("w7", "x7"))["status"] == "ok"      # 24/25 = 96%
    assert clipcheck.judge("", "one two three four five six seven", "one two three four five six")["status"] == "ok"


def test_fillers_contractions_and_name_spellings_do_not_hold_a_clip():
    j = clipcheck.judge
    assert j("um a its a big deal", "", "big deal")["status"] == "ok"
    assert j("therell be war", "", "there will be war")["status"] == "ok"
    assert j("Fouad said Melenchon and Anna agree", "", "fuad said melanchon and ana agree")["status"] == "ok"
    assert j("pot shots at J.D. Vance", "", "pot shots at JD Vance")["status"] == "ok"
    assert j("rallying behind melenchon", "", "rallying behind Mélenchon")["status"] == "ok"
    assert j("he would win", "", "he could win")["status"] == "mismatch"          # different word, not a spelling
    assert j("it was never true", "", "it was ever true")["status"] == "mismatch"  # negations never match loosely
    assert j("they dont care", "", "they do care")["status"] == "mismatch"


def test_rejudge_releases_clips_the_looser_rule_passes(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    r = _reel(tmp_path)
    todo = clipcheck.todo(cfg)
    strict = lambda q, l, h: {"status": "mismatch", "match": 0.5, "missed": ["x"], "basis": "quote"}
    monkeypatch.setattr(clipcheck, "judge", strict)
    bad = clipcheck.record(cfg, {"key": todo[0]["key"], "text": "We should nationalize every grocery store"})
    assert clipcheck.held(cfg, r["week"]) == {"c-v1-95"}
    monkeypatch.undo()
    assert [x["item"] for x in clipcheck.rejudge(cfg)] == ["c-v1-95"]
    assert clipcheck.held(cfg, r["week"]) == set()
    con = feedback.connect(cfg)
    assert con.execute("SELECT status FROM flags WHERE id=?", (bad["flag_id"],)).fetchone()[0] == "dismissed"
    con.close()


def test_todo_lists_each_clip_once_and_record_holds_a_mismatch_until_resolved(tmp_path):
    cfg = _cfg(tmp_path)
    r = _reel(tmp_path)
    todo = clipcheck.todo(cfg)
    assert [t["item"] for t in todo] == ["c-v1-95", "w-v1-400"] and todo[0]["pad"] == clipcheck.PAD_S
    ok = clipcheck.record(cfg, {"key": todo[0]["key"], "model": "large-v3",
                                "text": "We should nationalize every grocery store tomorrow."})
    assert ok["status"] == "ok"
    bad = clipcheck.record(cfg, {"key": todo[1]["key"], "model": "large-v3", "text": "The war ended in 1957."})
    assert bad["status"] == "mismatch" and bad["flag_id"]
    assert clipcheck.todo(cfg) == []                                    # nothing checked twice

    served = feedback.apply_corrections(cfg, json.loads(json.dumps(r)))
    assert served["wrong"] == [] and [c["id"] for c in served["clips"]] == ["c-v1-95"]
    assert [f["id"] for f in served["fact_checks"]] == ["f-v1-400"] and served["held_for_review"] == 1
    con = feedback.connect(cfg)
    f = con.execute("SELECT * FROM flags").fetchone()
    con.close()
    assert (f["item"], f["kind"], f["reason"]) == ("f-v1-400", "fact", "misheard") and "1957" in f["note"]

    feedback.resolve(cfg, bad["flag_id"], "dismiss")                    # owner: the transcript was right
    served = feedback.apply_corrections(cfg, json.loads(json.dumps(r)))
    assert [w["id"] for w in served["wrong"]] == ["w-v1-400"] and served["held_for_review"] == 0


def test_a_changed_clip_is_checked_again_and_errors_do_not_hold(tmp_path):
    cfg = _cfg(tmp_path)
    r = _reel(tmp_path)
    for t in clipcheck.todo(cfg):
        assert clipcheck.record(cfg, {"key": t["key"], "error": "no audio"})["status"] == "error"
    assert clipcheck.held(cfg, r["week"]) == set() and clipcheck.todo(cfg) == []
    r["clips"][0]["end"] = 140.0                                       # reel rebuilt with a longer segment
    (tmp_path / "reels" / f"{r['week']}.json").write_text(json.dumps(r))
    assert [t["item"] for t in clipcheck.todo(cfg)] == ["c-v1-95"]
    assert clipcheck.record(cfg, {"key": "nope", "text": "x"})["status"] == "gone"


def test_a_broken_results_file_never_takes_the_reel_down(tmp_path):
    cfg = _cfg(tmp_path)
    r = _reel(tmp_path)
    (tmp_path / "reels" / "clipcheck.json").write_text("{not json")
    served = feedback.apply_corrections(cfg, json.loads(json.dumps(r)))
    assert len(served["clips"]) == 1 and len(served["wrong"]) == 1
    assert clipcheck.held({}, r["week"]) == set()
