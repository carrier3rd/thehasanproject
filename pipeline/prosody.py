"""Prosody markers per transcript segment: pitch, loudness, speaking rate, pauses.

Why (owner, 2026-12-12; inflections added the same day): the audio leaves the PC after transcription, and pitch and loudness cannot be rebuilt from a
transcript. So process.py measures them while the audio is still here and stores a few numbers on every segment:

    seg["pros"] = {"f0": median pitch Hz, "f0lo": 10th pct Hz, "f0hi": 90th pct Hz, "vf": share of frames voiced,
                   "db": median loudness dB, "dbhi": 90th pct dB, "sps": syllables per second while talking,
                   "wps": words per second over the segment, "pz": pauses >= 0.25 s inside the segment,
                   "up"/"dn": phrase ends with an upward/downward inflection (>= 2 semitones), "ends": phrase
                   ends that had enough pitch to judge, "endst": the last phrase end's movement in semitones}

Pitch is Praat's autocorrelation tracker (parselmouth), 60-500 Hz, 10 ms steps. Loudness is Praat intensity in dB
(relative: the stream's mixing changes it, so compare a speaker with themself, not across streams). Pitch and loudness
are None when the segment has too few voiced frames (music, noise, a single word). Missing parselmouth or any error
here never fails a transcription: the segments are written without "pros".

Run on its own to add the markers to transcripts that already exist, while their audio is still on disk:
    python pipeline/prosody.py --only <id>        (or --all; skips transcripts that already have them)
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import numpy as np

SR = 16000
PAUSE_S = 0.25
F0_MIN, F0_MAX = 60.0, 500.0
MIN_VOICED = 10          # frames (100 ms) of voiced pitch before f0 is reported
SPAN_S = 1800.0          # audio is measured 30 minutes at a time
PAD_S = 30.0             # extra audio past each span so segments that straddle the edge are whole
INFL_ST = 2.0            # semitones of pitch movement at a phrase end that count as an up/down inflection
END_S, END_FRAMES = 0.4, 8   # the phrase end: the last 8 voiced 10 ms frames within its last 0.4 s
REF_S = 0.6              # compared with the 0.6 s before that
PUNCT = set(".,?!;:")    # Whisper's punctuation also ends a phrase (fast talkers barely pause)
MAX_ST = 12.0            # bigger moves are pitch-tracker octave errors and are skipped


def syllables(word: str) -> int:
    """Rough syllable count from spelling (vowel groups, silent final e). Numbers count as one."""
    w = re.sub(r"[^a-z]", "", word.lower())
    if not w:
        return 1
    n = len(re.findall(r"[aeiouy]+", w))
    if w.endswith("e") and not w.endswith(("le", "ee")) and n > 1:
        n -= 1
    return max(1, n)


def timing(seg: dict) -> dict:
    """Rate and pause markers from the segment's word times (no audio needed)."""
    words = [w for w in seg.get("words") or [] if w.get("start") is not None and w.get("end") is not None]
    dur = seg["end"] - seg["start"]
    if len(words) < 2 or dur <= 0:
        return {"sps": None, "wps": None, "pz": 0}
    gaps = [b["start"] - a["end"] for a, b in zip(words, words[1:])]
    talk = (words[-1]["end"] - words[0]["start"]) - sum(g for g in gaps if g >= PAUSE_S)
    syl = sum(syllables(w["word"]) for w in words)
    return {"sps": round(syl / talk, 2) if talk > 0.2 else None, "wps": round(len(words) / dur, 2),
            "pz": int(sum(g >= PAUSE_S for g in gaps))}


def tracks(audio: np.ndarray, sr: int = SR):
    """(times, f0 Hz with nan where unvoiced, intensity times, intensity dB) for a mono float32 array."""
    import parselmouth
    snd = parselmouth.Sound(audio.astype(np.float64), sampling_frequency=sr)
    pitch = snd.to_pitch_ac(time_step=0.01, pitch_floor=F0_MIN, pitch_ceiling=F0_MAX)
    f0 = pitch.selected_array["frequency"]
    f0 = np.where(f0 > 0, f0, np.nan)
    inten = snd.to_intensity(minimum_pitch=F0_MIN, time_step=0.01)
    return pitch.xs(), f0, inten.xs(), inten.values[0]


def measure(seg_start: float, seg_end: float, t0: float, pt, f0, it, db) -> dict:
    """Pitch/loudness for [seg_start, seg_end) given tracks whose time 0 is t0 (absolute seconds)."""
    a, b = seg_start - t0, seg_end - t0
    v = f0[(pt >= a) & (pt < b)]
    voiced = v[~np.isnan(v)]
    d = db[(it >= a) & (it < b)]
    out = {"f0": None, "f0lo": None, "f0hi": None, "vf": round(len(voiced) / len(v), 2) if len(v) else 0.0,
           "db": None, "dbhi": None}
    if len(voiced) >= MIN_VOICED:
        lo, med, hi = np.percentile(voiced, [10, 50, 90])
        out.update(f0=round(float(med), 1), f0lo=round(float(lo), 1), f0hi=round(float(hi), 1))
    if len(d):
        out.update(db=round(float(np.median(d)), 1), dbhi=round(float(np.percentile(d, 90)), 1))
    return out


def inflections(seg: dict, t0: float, pt, f0) -> dict:
    """Upward / downward inflections at phrase ends (a phrase ends at a pause >= PAUSE_S, a word ending in . , ? ! ; :,
    or the segment's last word).
    The pitch of the last voiced frames before the end (up to END_FRAMES, within END_S) against the stretch just
    before it (REF_S): a move of >= INFL_ST semitones up is an upward inflection, down a downward one.
    up/dn: counts; ends: phrase ends with enough voiced pitch to judge; endst: the segment's last move in semitones."""
    words = [w for w in seg.get("words") or [] if w.get("start") is not None and w.get("end") is not None]
    out = {"up": 0, "dn": 0, "ends": 0, "endst": None}
    if not words:
        return out
    last = [i for i in range(len(words) - 1)
            if words[i + 1]["start"] - words[i]["end"] >= PAUSE_S or words[i]["word"].rstrip()[-1:] in PUNCT]
    last.append(len(words) - 1)
    first = [0] + [i + 1 for i in last[:-1]]
    for a, b in zip(first, last):
        p0, we = words[a]["start"] - t0, words[b]["end"] - t0
        fin = f0[(pt >= max(p0, we - END_S)) & (pt < we)]
        fin = fin[~np.isnan(fin)][-END_FRAMES:]
        cut = we - END_S
        ref = f0[(pt >= max(p0, cut - REF_S)) & (pt < cut)]
        ref = ref[~np.isnan(ref)]
        if len(fin) < 5 or len(ref) < 8:
            continue
        st = 12 * np.log2(np.median(fin) / np.median(ref))
        if abs(st) > MAX_ST:     # an octave jump is the tracker halving/doubling, not speech: not judged
            continue
        out["ends"] += 1
        out["up"] += st >= INFL_ST
        out["dn"] += st <= -INFL_ST
        if b == last[-1]:
            out["endst"] = round(float(st), 1)
    out["up"], out["dn"] = int(out["up"]), int(out["dn"])
    return out


def add_prosody(segments: list[dict], load, total_s: float, log=None) -> int:
    """Add seg["pros"] to every segment. load(start, end) -> 16 kHz mono float32 for [start, end) seconds.
    Returns how many segments got pitch. Reads the audio SPAN_S at a time."""
    todo = sorted(segments, key=lambda s: s["start"])
    with_f0, i, start = 0, 0, 0.0
    while i < len(todo) and start < total_s:
        end = min(start + SPAN_S, total_s)
        here = []
        while i < len(todo) and todo[i]["start"] < end:
            here.append(todo[i])
            i += 1
        if here:
            stop = min(max(end, max(s["end"] for s in here)) + 0.05, total_s, start + SPAN_S + PAD_S)
            audio = load(start, stop)
            pt, f0, it, db = tracks(audio)
            for s in here:
                s["pros"] = {**measure(s["start"], min(s["end"], stop), start, pt, f0, it, db), **timing(s),
                             **inflections(s, start, pt, f0)}
                with_f0 += s["pros"]["f0"] is not None
            del audio
            if log:
                log.info("prosody: %.0f/%.0f min", end / 60, total_s / 60)
        start = end
    return with_f0


def safe_add_prosody(segments: list[dict], load, total_s: float, log) -> None:
    """add_prosody, but a failure (or parselmouth missing) only logs: the transcript is written either way."""
    try:
        import parselmouth  # noqa: F401
    except ImportError:
        log.warning("prosody skipped: parselmouth not installed (pip install praat-parselmouth)")
        return
    try:
        n = add_prosody(segments, load, total_s, log)
        log.info("prosody: pitch on %d of %d segments", n, len(segments))
    except Exception:
        log.exception("prosody failed; transcript written without it")
        for s in segments:
            s.pop("pros", None)


def main():
    sys.path.insert(0, str(Path(__file__).parent))
    from common import P, get_logger, load_config
    from process import audio_seconds, load_span, out_dir, write_json
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--only")
    g.add_argument("--all", action="store_true")
    ap.add_argument("--model")
    ap.add_argument("--redo", action="store_true", help="measure again even if the transcript has markers")
    a = ap.parse_args()
    cfg, log = load_config(), get_logger("prosody")
    tdir = out_dir(cfg, a.model)
    jsons = [tdir / f"{a.only}.json"] if a.only else sorted(tdir.glob("*.json"))
    done = 0
    for jp in jsons:
        audio = P(cfg, "audio") / f"{jp.stem}.{cfg['audio_format']}"
        if not jp.exists() or not audio.exists():
            log.info("%s: %s", jp.stem, "no transcript" if not jp.exists() else "audio not on disk; skipped")
            continue
        doc = json.loads(jp.read_text())  # same encoding as write_json
        if not a.redo and doc["segments"] and all("pros" in s for s in doc["segments"]):
            continue
        n = add_prosody(doc["segments"], lambda s, e: load_span(audio, s, e), audio_seconds(audio), log)
        write_json(jp, doc)
        done += 1
        log.info("%s: prosody on %d segments (%d with pitch)", jp.stem, len(doc["segments"]), n)
    print(f"{done} transcript(s) updated")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
