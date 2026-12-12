"""prosody.py: pitch/loudness/rate markers per segment, on synthetic audio (no GPU, no network)."""
import logging

import numpy as np
import pytest

import prosody as pr

SR = 16000


def tone(hz, seconds, amp=0.3):
    t = np.arange(int(seconds * SR)) / SR
    # a few harmonics so it looks like a voice to an autocorrelation tracker
    return (amp * (np.sin(2 * np.pi * hz * t) + 0.5 * np.sin(4 * np.pi * hz * t) + 0.25 * np.sin(6 * np.pi * hz * t))
            ).astype(np.float32)


def words(*spans):
    return [{"word": w, "start": s, "end": e} for w, s, e in spans]


def test_syllables_and_timing():
    # rough by design: adjacent vowels said apart ("tri-al", "ri-at") count once, so long words run 1 short
    assert [pr.syllables(w) for w in ["cat", "make", "table", "industrialization", "proletariat", "42", ""]] \
        == [1, 1, 2, 6, 4, 1, 1]
    seg = {"start": 0.0, "end": 3.0, "words": words(("so", 0.0, 0.2), ("proletariat", 0.2, 1.0), ("now", 2.0, 2.4))}
    t = pr.timing(seg)
    assert t["pz"] == 1                              # the 1.0 s gap before "now"
    assert t["wps"] == 1.0                           # 3 words over 3 s
    assert t["sps"] == pytest.approx((1 + 4 + 1) / 1.4, abs=0.01)   # 2.4 s spoken minus the 1.0 s pause
    assert pr.timing({"start": 0, "end": 1, "words": []}) == {"sps": None, "wps": None, "pz": 0}


def test_pitch_and_loudness_follow_the_audio():
    pytest.importorskip("parselmouth")
    # 0-2 s: 120 Hz quiet, 2-3 s silence, 3-5 s: 220 Hz loud
    audio = np.concatenate([tone(120, 2, 0.05), np.zeros(SR, np.float32), tone(220, 2, 0.4)])
    segs = [{"start": 0.1, "end": 1.9, "words": []}, {"start": 2.1, "end": 2.9, "words": []},
            {"start": 3.1, "end": 4.9, "words": []}]
    n = pr.add_prosody(segs, lambda s, e: audio[int(s * SR):int(e * SR)], len(audio) / SR)
    low, quiet, high = (s["pros"] for s in segs)
    assert n == 2
    assert low["f0"] == pytest.approx(120, rel=0.03) and high["f0"] == pytest.approx(220, rel=0.03)
    assert quiet["f0"] is None and quiet["vf"] == 0
    assert high["db"] > low["db"] + 12               # 8x the amplitude is ~18 dB
    assert set(low) == {"f0", "f0lo", "f0hi", "vf", "db", "dbhi", "sps", "wps", "pz", "up", "dn", "ends", "endst"}


def test_spans_cover_segments_across_the_edge(monkeypatch):
    pytest.importorskip("parselmouth")
    monkeypatch.setattr(pr, "SPAN_S", 2.0)          # force several spans; one segment straddles 2.0 s
    audio = tone(150, 5)
    calls = []

    def load(s, e):
        calls.append((s, e))
        return audio[int(s * SR):int(e * SR)]
    segs = [{"start": 0.2, "end": 1.5, "words": []}, {"start": 1.6, "end": 2.8, "words": []},
            {"start": 4.0, "end": 4.8, "words": []}]
    pr.add_prosody(segs, load, 5.0)
    assert all(s["pros"]["f0"] == pytest.approx(150, rel=0.03) for s in segs)
    assert calls[0][1] >= 2.8                        # the straddling segment was read whole


def test_safe_add_prosody_never_raises(caplog):
    pytest.importorskip("parselmouth")
    segs = [{"start": 0, "end": 1, "words": []}]

    def broken(s, e):
        raise RuntimeError("ffmpeg died")
    pr.safe_add_prosody(segs, broken, 1.0, logging.getLogger("t"))
    assert "pros" not in segs[0]
    assert "prosody failed" in caplog.text


def glide(hz0, hz1, seconds, amp=0.3):
    """A tone whose pitch moves from hz0 to hz1 (linear), with harmonics."""
    n = int(seconds * SR)
    f = np.linspace(hz0, hz1, n)
    ph = 2 * np.pi * np.cumsum(f) / SR
    return (amp * (np.sin(ph) + 0.5 * np.sin(2 * ph) + 0.25 * np.sin(3 * ph))).astype(np.float32)


def test_inflections_up_down_flat():
    pytest.importorskip("parselmouth")
    gap = np.zeros(int(0.5 * SR), np.float32)
    # three phrases of 1.5 s, 0.5 s pause between: ends rising (150 -> 200 Hz), falling (150 -> 110), flat (150)
    audio = np.concatenate([tone(150, 1.0), glide(150, 200, 0.5), gap,
                            tone(150, 1.0), glide(150, 110, 0.5), gap, tone(150, 1.5)])
    seg = {"start": 0.0, "end": 5.5, "words": words(("one", 0.0, 0.7), ("up", 0.7, 1.5),
                                                     ("two", 2.0, 2.7), ("down", 2.7, 3.5),
                                                     ("three", 4.0, 4.7), ("flat", 4.7, 5.5))}
    pr.add_prosody([seg], lambda s, e: audio[int(s * SR):int(e * SR)], len(audio) / SR)
    p = seg["pros"]
    assert (p["up"], p["dn"], p["ends"]) == (1, 1, 3)
    assert abs(p["endst"]) < 1                      # the last phrase is flat
    assert pr.inflections({"words": []}, 0, np.array([]), np.array([])) == {"up": 0, "dn": 0, "ends": 0, "endst": None}


def test_octave_jump_is_not_an_inflection():
    pytest.importorskip("parselmouth")
    t_ = np.arange(0, 2, 0.01)
    f0 = np.where(t_ < 1.6, 200.0, 50.0)            # 200 -> 50 Hz = -24 st: a tracker error, not speech
    seg = {"words": words(("a", 0.0, 1.0), ("b", 1.0, 2.0))}
    assert pr.inflections(seg, 0, t_, f0)["ends"] == 0


def test_punctuation_ends_a_phrase_without_a_pause():
    pytest.importorskip("parselmouth")
    audio = np.concatenate([tone(150, 1.0), glide(150, 200, 0.5), tone(150, 1.5)])   # no silence anywhere
    seg = {"start": 0.0, "end": 3.0, "words": words(("one", 0.0, 0.7), ("up?", 0.7, 1.5), ("then", 1.5, 2.2),
                                                     ("flat", 2.2, 3.0))}
    pr.add_prosody([seg], lambda s, e: audio[int(s * SR):int(e * SR)], 3.0)
    assert (seg["pros"]["up"], seg["pros"]["ends"]) == (1, 2)
