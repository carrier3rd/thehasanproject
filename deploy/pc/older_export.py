"""Turn older_sync.py results into archive inputs for older streams (YouTube re-uploads, no GPU, no audio).

For each synced video it writes, under older/export/:
  audio/<yt>.meta.json   platform/embed + stream_start_unix + chat_anchors (piecewise offsets; re-uploads have cuts)
  audio/<yt>.info.json   title, stream date, duration
  chat/<yt>.jsonl.gz     public-log chat on the stream clock (t = seconds since stream_start_unix), with
                         mod-deleted and timed-out/banned users' messages marked deleted like the live logger does
  transcripts/<yt>.json  interim transcript from YouTube auto-captions, speaker "Auto-captions" (replaced when the
                         audio is transcribed; build_db reloads on the hash change)
Then `rsync older/export/{audio,chat,transcripts}/ laptop:~/thehasanproject/data/...` and the nightly run (align_chat,
build_db, publish) puts them on the site.

Anchors: 10-minute windows of captions are fitted against chat (same vote as older_sync.fit). Runs of windows that agree
(within JUMP s) become one anchor; a run must have 2+ windows, so a single stray window cannot invent a cut. A cut is
placed midway between the last window of one run and the first of the next (so within ~5 minutes).

piecewise() (2026-11-29, used by older_handoff.py for Whisper fits flagged trimmed): the offsets a trimmed upload uses,
one per stretch between cuts, each stretch fitted on its own and covered only where its offset is supported; cuts
located to seconds, end-of-stream music left without chat. Validated by sync_validate_piecewise.py.

Skips videos that duplicate a stream the archive already has from Twitch (--have: JSON list of [start_unix, duration]).
"""
import argparse
import bisect
import collections
import datetime as dt
import gzip
import json
import math
import os
import re
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import older_sync as osy  # noqa: E402  (fit, captions cache, chat cache, LAG)

OUT = f"{osy.BASE}/export"
WIN = 600
JUMP = 20.0
MIN_STRENGTH = 5.0
CAPTION_SPEAKER = "Auto-captions"


def windows(words, chat, est, dur, index=None):
    index = index or osy.chat_index(chat)
    words = sorted(words)
    times = [t for t, _ in words]
    out = []
    for a in range(0, int(dur) + 1, WIN):
        w = words[bisect.bisect_left(times, a):bisect.bisect_left(times, a + WIN)]
        if len(w) < 50:
            continue
        e, s = osy.fit(w, chat, est - 4 * 3600, est + 4 * 3600, 1, index)
        if e is not None and s >= MIN_STRENGTH:
            out.append((a + WIN / 2, e - est, s))
    return out


def runs_of(ws):
    """[(center, delta, strength)] -> [[...], ...] consecutive windows agreeing within JUMP; strays dropped."""
    runs = []
    for w in ws:
        if runs and abs(w[1] - statistics.median(x[1] for x in runs[-1])) <= JUMP:
            runs[-1].append(w)
        else:
            runs.append([w])
    good = [r for r in runs if len(r) >= 2]
    merged = []
    for r in good:   # dropping a stray can leave two neighbours with the same offset: join them
        if merged and abs(statistics.median(x[1] for x in r) - statistics.median(x[1] for x in merged[-1])) <= JUMP:
            merged[-1].extend(r)
        else:
            merged.append(r)
    return merged


def anchors_for(words, chat, est, dur, index=None):
    """-> (anchors [(transcript_t, delta, confidence)], n_windows)"""
    ws = windows(words, chat, est, dur, index)
    runs = runs_of(ws)
    if not runs:
        return [(0.0, 0.0, 0.3)], len(ws)
    out = []
    for i, r in enumerate(runs):
        delta = statistics.median(x[1] for x in r)
        conf = 0.9 if len(r) >= 3 else 0.6
        t = 0.0 if i == 0 else round((runs[i - 1][-1][0] + r[0][0]) / 2, 1)
        out.append((t, round(delta, 2), conf))
    return out, len(ws)


# ---------------------------------------------------------------- piecewise: trimmed re-uploads (owner OK 2026-11-29)
# A re-upload with cuts (the uploader removed a stretch, or joined two broadcasts of the day) has a different chat offset
# on each side of every cut, and end-of-stream music or a long stretch without talk has no offset at all. piecewise()
# finds the offsets the upload uses, gives every 10-minute window the one its words echo in chat, fits every stretch of
# one offset on its own and keeps only what it can support: chat goes only to the covered stretches it returns.
CAND_WIN = 1800     # candidate offsets come from fits of 30-minute windows (every 15 minutes) ...
CAND_STRENGTH = 8   # ... at least this strong (older_sync.align's per-hour trim check uses the same 8)
ECHO = (-4.0, 8.0)  # a word "echoes" when chat has it within offset + ECHO seconds of being said
MIN_ECHOES = 8      # a window takes an offset with at least this many echoes and 1.5x + 2 those of any other offset
                    # (not 2x: chat keeps repeating a word for a minute, so an offset ~40 s later gets about half)
SEG_MIN_STRENGTH = osy.MIN_STRENGTH   # each stretch's own fit must pass the bar a whole video has to pass
CUT_PAD = 45.0      # no chat this close to the stretch where a cut was located
EDGE_PAD = 120.0    # a stretch's chat ends this long after the last word that echoes at its offset (and starts this
                    # long before the first): no talk, no evidence (end-of-stream music, a start screen)
MIN_JUMP = 45.0     # a cut moves the offset forward by at least this much; a smaller change, or one backwards (a cut
                    # can only remove time), is chat's reaction lag changing (e.g. watching a live event that chat
                    # sees elsewhere first: one ground-truth VOD does this), so the stream gets no chat at all
MIN_COVER = 1800.0  # less covered than this (seconds) and the stream gets no chat


def _echoes(words, index, offset):
    """[(t, echoed?)] for the rare words (as fit() counts them): is the word in chat within offset + ECHO?"""
    common, idx = index
    out = []
    for t, w in words:
        if w in common or not 2 <= len(idx.get(w, ())) <= 400:
            continue
        lo, hi = t + offset + ECHO[0], t + offset + ECHO[1]
        out.append((t, any(lo <= c <= hi for c in idx[w])))
    return out


def locate_cut(words, index, o1, o2, lo, hi):
    """Where between lo and hi the offset changes from o1 to o2, word by word: -> (a, b), the stretch in which a cut
    placed anywhere best explains the words, echoed at o1 before it and at o2 after it. Talk on both sides locates a
    cut to seconds; a stretch with no echoes either way (music, no talk) stays as wide as it is."""
    w = [x for x in words if lo <= x[0] < hi]
    pts = [(t, int(a) - int(b)) for (t, a), (_, b) in zip(_echoes(w, index, o1), _echoes(w, index, o2)) if a != b]
    vals = [0]
    for _, d in pts:
        vals.append(vals[-1] + d)            # vals[k]: the cut right after the first k points
    best = max(vals)
    ks = [k for k, v in enumerate(vals) if v == best]
    return (lo if ks[0] == 0 else pts[ks[0] - 1][0]), (hi if ks[-1] == len(pts) else pts[ks[-1]][0])


REFINE_HALF = 60.0  # refine(): votes within this many seconds of a stretch's offset ...
REFINE_STEP = 0.5   # ... in bins this wide
PIECE_LAG = 12.2    # chat lag behind the Whisper words as refine() measures it: median of the 12 Twitch ground-truth
                    # VODs (sync_validate_piecewise.py; fit()'s own is older_sync.LAG_WHISPER, 12.3)


def _vote_hist(words, index, center):
    """fit()'s votes for words (chat time - said time of the rare words) within center +- REFINE_HALF, binned by
    REFINE_STEP, the background (median bin) taken off."""
    common, idx = index
    fs = collections.Counter(w for _, w in words)
    n = int(2 * REFINE_HALF / REFINE_STEP) + 1
    h = [0] * n
    for t, w in words:
        if w in common or fs[w] > 15 or not 2 <= len(idx.get(w, ())) <= 400:
            continue
        for c in idx[w]:
            x = c - t - center + REFINE_HALF
            if 0 <= x <= 2 * REFINE_HALF:
                h[int(x / REFINE_STEP)] += 1
    med = sorted(h)[n // 2]
    return [v - med for v in h]


def _shift(h, tmpl, max_bins=40):
    """The shift (seconds) that best lines histogram h up with the template: cross-correlation peak, parabola-refined."""
    n = len(h)
    score = {}
    for k in range(-max_bins, max_bins + 1):
        score[k] = sum(h[i] * tmpl[i - k] for i in range(max(0, k), min(n, n + k)))
    k = max(score, key=score.get)
    if -max_bins < k < max_bins:
        a, b, c = score[k - 1], score[k], score[k + 1]
        d = a - 2 * b + c
        k = k + (0.5 * (a - c) / d if d else 0.0)
    return k * REFINE_STEP


def _peak(h, sigma=3.0):
    """Where a vote histogram (from _vote_hist) peaks, in seconds from its centre: the maximum after smoothing with a
    Gaussian of sigma seconds, parabola-refined. Chat's reaction-lag peak is broad and flat-topped, and this finds its
    middle more steadily than fit()'s 2-second bins: on the 12 ground-truth VODs all 12 whole-video estimates fell
    within 2.0 s of their median lag PIECE_LAG (fit(): 11, worst 3.4 s)."""
    k = int(3 * sigma / REFINE_STEP)
    ker = [math.exp(-0.5 * (i * REFINE_STEP / sigma) ** 2) for i in range(-k, k + 1)]
    n = len(h)
    sm = [sum(h[j] * ker[j - i + k] for j in range(max(0, i - k), min(n, i + k + 1))) for i in range(n)]
    i = max(range(n), key=sm.__getitem__)
    if 0 < i < n - 1:
        a, b, c = sm[i - 1], sm[i], sm[i + 1]
        d = a - 2 * b + c
        i = i + (0.5 * (a - c) / d if d else 0.0)
    return -REFINE_HALF + (i + 0.5) * REFINE_STEP


def refine(groups, index, rounds=8):
    """Offsets of several stretches to a fraction of a second. groups: [(words, rough offset)] -> [offset].
    Each stretch's votes are lined up with the sum of the other stretches' votes (the shape of chat's reaction lag,
    which a stretch of an hour or two shows too faintly for its own peak to be sharp; its own votes are left out of
    the template, or they would hold it where it started), which gives where the stretches sit relative to each other;
    then the peak of all their votes together (_peak) sets where they all sit, as for one video without cuts. The
    result is "chat time - said time" at the peak: subtract PIECE_LAG for the start."""
    offs = [o for _, o in groups]
    for _ in range(rounds if len(groups) > 1 else 0):
        hs = [_vote_hist(w, index, o) for (w, _), o in zip(groups, offs)]
        total = [sum(col) for col in zip(*hs)]
        moved = [_shift(h, [a - b for a, b in zip(total, h)]) for h in hs]
        offs = [o + d for o, d in zip(offs, moved)]
        if max(abs(d) for d in moved) < 0.05:
            break
    total = [sum(col) for col in zip(*(_vote_hist(w, index, o) for (w, _), o in zip(groups, offs)))]
    m = _peak(total)
    return [o + m for o in offs]


def candidates(words, chat, est, dur, index):
    """The offsets the upload uses: 30-minute window fits at least CAND_STRENGTH strong, chained within JUMP (median of
    each chain), and the whole video's own fit."""
    times = [t for t, _ in words]
    found = [est]
    for a in range(0, max(int(dur) - CAND_WIN // 2, 1), CAND_WIN // 2):
        w = words[bisect.bisect_left(times, a):bisect.bisect_left(times, a + CAND_WIN)]
        e, s = osy.fit(w, chat, est - 4 * 3600, est + 4 * 3600, 2, index) if len(w) >= 50 else (None, 0)
        if e is not None and s >= CAND_STRENGTH:
            found.append(e)
    chains = []
    for o in sorted(found):
        if chains and o - chains[-1][-1] <= JUMP:
            chains[-1].append(o)
        else:
            chains.append([o])
    return [statistics.median(c) for c in chains]


def piecewise(words, chat, est, dur, index=None):
    """-> {"candidates": offsets tried, "windows": [[start, offset index or None, echoes per candidate]],
           "segments": stretches of one offset in video order [{"lo", "hi", "offset_raw", "strength", "ok"}]
                       (lo..hi is what gets chat when ok; cuts already trimmed off),
           "cuts": [{"between": [a, b], "jump": seconds}] one per pair of neighbouring segments,
           "problem": why the stream gets no chat at all (an offset change no cut can make), or None}.
    A stretch is covered only when its own fit reaches SEG_MIN_STRENGTH and agrees with its offset; next to a cut only
    up to where its words still echo at its offset, and at most EDGE_PAD past its first and last echo; windows with no
    clear offset (music, no talk) between two windows
    of the same offset go with them (nothing can have been cut there: the offset is the same on both sides), and
    nothing is covered past the last window with a clear offset (end-of-stream music)."""
    index = index or osy.chat_index(chat)
    words = sorted(words)
    times = [t for t, _ in words]

    def span(lo, hi):
        return words[bisect.bisect_left(times, lo):bisect.bisect_left(times, hi)]

    cands = candidates(words, chat, est, dur, index)
    wins = []
    for a in range(0, int(dur) + 1, WIN):
        w = span(a, a + WIN)
        n = [sum(h for _, h in _echoes(w, index, o)) for o in cands]
        order = sorted(range(len(cands)), key=lambda i: -n[i])
        best = order[0] if n[order[0]] >= MIN_ECHOES and (len(n) == 1 or n[order[0]] >= 1.5 * n[order[1]] + 2) else None
        wins.append([a, best, n])
    segs = []
    for a, best, _ in wins:
        if best is None:
            continue
        if segs and segs[-1]["cand"] == best:
            segs[-1]["hi"] = min(float(dur), a + WIN)
        else:
            segs.append({"cand": best, "lo": float(a), "hi": min(float(dur), a + WIN)})
    for s in segs:
        o, st = osy.fit(span(s["lo"], s["hi"]), chat, est - 4 * 3600, est + 4 * 3600, 2, index)
        s.update(offset_raw=None if o is None else round(o, 2), strength=round(st, 1),
                 ok=o is not None and st >= SEG_MIN_STRENGTH and abs(o - cands[s["cand"]]) <= JUMP)
        if o is None:
            s["offset_raw"] = round(cands[s["cand"]], 2)
    ok = [s for s in segs if s["ok"]]
    if ok:
        for s, o in zip(ok, refine([(span(s["lo"], s["hi"]), s["offset_raw"]) for s in ok], index)):
            s["offset_raw"] = round(o, 2)
    problem = None
    for p, q in zip(ok, ok[1:]):
        jump = q["offset_raw"] - p["offset_raw"]
        if not (abs(jump) <= JUMP or jump >= MIN_JUMP):
            problem = (f"the offset changes by {jump:+.0f} s at {p['hi'] / 3600:.2f}-{q['lo'] / 3600:.2f} h: too small "
                       f"or backwards for a cut (chat's reaction lag changed?)")
            break
    if segs and segs[0]["lo"] <= WIN:
        segs[0]["lo"] = 0.0                     # the first window had too few words to tell (a start screen)
    if segs and segs[-1]["hi"] >= dur - WIN:
        segs[-1]["hi"] = float(dur)
    cuts = []
    for p, q in zip(segs, segs[1:]):
        a, b = locate_cut(words, index, p["offset_raw"], q["offset_raw"], max(p["lo"], p["hi"] - WIN),
                          min(q["hi"], q["lo"] + WIN))
        cuts.append({"between": [round(a, 1), round(b, 1)], "jump": round(q["offset_raw"] - p["offset_raw"], 1)})
        p["hi"] = max(p["lo"], min(p["hi"], a - CUT_PAD))
        q["lo"] = min(q["hi"], max(q["lo"], b + CUT_PAD))
    for s in segs:
        if s["ok"]:
            echoed = [t for t, e in _echoes(span(s["lo"], s["hi"]), index, s["offset_raw"]) if e]
            if echoed:
                s["lo"], s["hi"] = max(s["lo"], echoed[0] - EDGE_PAD), min(s["hi"], echoed[-1] + EDGE_PAD)
        s["lo"], s["hi"] = round(s["lo"], 1), round(s["hi"], 1)
    return {"candidates": [round(c, 2) for c in cands], "windows": wins, "segments": segs, "cuts": cuts,
            "problem": problem}


def piece_anchors(pw, lag):
    """piecewise() result -> (stream_start_unix (int), anchors [[transcript_t, offset, confidence]] for
    align_chat/common.Anchors, coverage [[lo, hi]] in video seconds), or None when no stretch is covered or there is
    a problem. One anchor
    per covered segment: the first at 0, each later one in the middle of the stretch where the cut before it was
    located (an uncovered stretch maps through a neighbour's offset, and the chat that lands there is left out). The
    start is the first covered segment's."""
    segs = pw["segments"]
    keep = [i for i, s in enumerate(segs) if s["ok"] and s["hi"] > s["lo"]]
    if not keep or pw.get("problem"):
        return None
    start = math.floor(segs[keep[0]]["offset_raw"] - lag)
    anchors = []
    for i in keep:
        s = segs[i]
        t = 0.0 if not anchors else round(sum(pw["cuts"][i - 1]["between"]) / 2, 1)
        anchors.append([t, round(s["offset_raw"] - lag - start, 2), 0.9 if s["hi"] - s["lo"] >= 3 * WIN else 0.6])
    return start, anchors, [[segs[i]["lo"], segs[i]["hi"]] for i in keep]


def to_transcript(anchors, c):
    """Chat-clock time -> video time, or None in a cut: pipeline/common.py Anchors.to_transcript (the hub's mapping),
    for anchors [[transcript_t, offset, ...]] sorted by transcript_t."""
    for i in range(len(anchors) - 1, -1, -1):
        t = c - anchors[i][1]
        lo = anchors[i][0] if i > 0 else float("-inf")
        hi = anchors[i + 1][0] if i + 1 < len(anchors) else float("inf")
        if lo <= t < hi:
            return t
    return None


def covered(t, coverage):
    return t is not None and any(lo <= t < hi for lo, hi in coverage)


def coverage_hours(coverage, min_seconds=600):
    """Hours of the video (0 = the first) with at least min_seconds of chat."""
    end = max((hi for _, hi in coverage), default=0)
    return [h for h in range(int(end // 3600) + 1)
            if sum(max(0.0, min(hi, (h + 1) * 3600) - max(lo, h * 3600)) for lo, hi in coverage) >= min_seconds]


def parse_tags(s):
    return dict(kv.split("=", 1) if "=" in kv else (kv, "") for kv in s.split(";"))


def chat_rows(day, lo, hi, start):
    """Public log lines between unix lo..hi -> stream-clock rows, deletions applied."""
    rows, by_id, by_user = [], {}, {}
    for d in (day, day + dt.timedelta(days=1)):
        path = f"{osy.BASE}/chat/{d}.txt.gz"
        if not os.path.exists(path):
            continue
        for line in gzip.open(path, "rt", encoding="utf-8", errors="replace"):
            if not line.startswith("@"):
                continue
            tags_s, _, rest = line.rstrip("\r\n").partition(" ")
            tags = parse_tags(tags_s[1:])
            try:
                ts = int(tags.get("tmi-sent-ts", "")) / 1000
            except ValueError:
                continue
            if not lo <= ts <= hi:
                continue
            m = re.match(r":(\S+) (PRIVMSG|CLEARMSG|CLEARCHAT) #\S+(?: :(.*))?$", rest)
            if not m:
                continue
            prefix, cmd, arg = m.group(1), m.group(2), m.group(3) or ""
            if cmd != "PRIVMSG":
                arg = arg.lstrip(":")   # the logs write some targets as "::name"
            if cmd == "PRIVMSG":
                text = arg
                if text.startswith("\x01ACTION ") and text.endswith("\x01"):
                    text = "/me " + text[8:-1]
                badges = tags.get("badges", "")
                r = {"t": round(ts - start, 3), "user_id": tags.get("user-id"), "author": prefix.split("!")[0],
                     "text": text, "badges": badges, "subscriber": int(tags.get("subscriber") == "1"), "kind": "msg"}
                if tags.get("first-msg") in ("0", "1"):
                    r["first_msg"] = int(tags["first-msg"])
                if tags.get("returning-chatter") in ("0", "1"):
                    r["returning_chatter"] = int(tags["returning-chatter"])
                rows.append(r)
                if tags.get("id"):
                    by_id[tags["id"]] = r
                by_user.setdefault(r["user_id"], []).append(r)
            elif cmd == "CLEARMSG":
                r = by_id.get(tags.get("target-msg-id"))
                if r:
                    r["deleted"] = 1
            elif cmd == "CLEARCHAT" and arg and tags.get("target-user-id"):
                dur = tags.get("ban-duration")
                rows.append({"t": round(ts - start, 3), "user_id": tags["target-user-id"], "author": arg,
                             "text": f"timeout {dur}s" if dur else "ban", "kind": "mod_action"})
                for r in by_user.get(tags["target-user-id"], []):   # Twitch hides their earlier messages
                    r["deleted"] = 1
    rows.sort(key=lambda r: r["t"])
    return rows


def caption_segments(ytid):
    """json3 auto-captions -> segments split at pauses (> 1.2 s) or every ~12 s."""
    doc = json.load(gzip.open(f"{osy.BASE}/captions/{ytid}.json3.gz", "rt"))
    words = []
    for ev in doc.get("events", []):
        t0 = ev.get("tStartMs", 0)
        for s in ev.get("segs") or []:
            w = (s.get("utf8") or "").strip()
            if w and w != "\n":
                words.append(((t0 + s.get("tOffsetMs", 0)) / 1000, w))
    words.sort(key=lambda x: x[0])
    segs, cur = [], []
    for t, w in words:
        if cur and (t - cur[-1][0] > 1.2 or t - cur[0][0] > 12):
            segs.append(cur)
            cur = []
        cur.append((t, w))
    if cur:
        segs.append(cur)
    out = []
    for i, s in enumerate(segs):
        end = min(s[-1][0] + 0.6, segs[i + 1][0][0]) if i + 1 < len(segs) else s[-1][0] + 0.6
        out.append({"start": round(s[0][0], 2), "end": round(max(end, s[0][0] + 0.1), 2), "speaker": CAPTION_SPEAKER,
                    "speaker_raw": "captions", "score": None, "text": " ".join(w for _, w in s), "words": []})
    return out


def overlaps(start, dur, have):
    return any(start < s + d and s < start + dur for s, d in have)


def write_json(path, obj, gz=False):
    tmp = path + ".part"
    with (gzip.open(tmp, "wt", encoding="utf-8") if gz else open(tmp, "w", encoding="utf-8")) as f:
        if isinstance(obj, list):
            for r in obj:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        else:
            json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def export_one(r, have, force=False):
    yt = r["yt"]
    meta_path = f"{OUT}/audio/{yt}.meta.json"
    if os.path.exists(meta_path) and not force:
        return "kept"
    dur = float(r["duration"] or 0)
    if not dur:
        return "no duration"
    start = r["start_unix"]
    if overlaps(start, dur, have):
        return "skip (archive has this stream from Twitch)"
    day = dt.date.fromisoformat(r["date"])
    words = osy.captions(yt)
    d0, d1 = osy.chat_day(day), osy.chat_day(day + dt.timedelta(days=1))
    chat = [(t, w) for t, txt in (d0 or []) + (d1 or []) for w in set(osy.tok(txt))]
    est = r["offset_raw"]
    anchors, nwin = anchors_for(words, chat, est, dur)
    s_int = math.floor(start)
    frac = start - s_int
    anchors = [(t, round(o + frac, 2), c) for t, o, c in anchors]
    offs = [o for _, o, _ in anchors]
    rows = chat_rows(day, s_int + min(offs) - 60, s_int + max(offs) + dur + 60, s_int)
    segs = caption_segments(yt)
    write_json(f"{OUT}/chat/{yt}.jsonl.gz", rows, gz=True)
    write_json(f"{OUT}/transcripts/{yt}.json",
               {"video_id": yt, "model": "youtube-auto-captions", "chunks": [], "speaker_map": {},
                "speaker_scores": {}, "unknown_clusters": {}, "segments": segs})
    write_json(f"{OUT}/audio/{yt}.info.json",
               {"title": r["title"], "upload_date": day.strftime("%Y%m%d"), "duration": int(dur),
                "webpage_url": f"https://www.youtube.com/watch?v={yt}"})
    write_json(meta_path,
               {"platform": "youtube", "source_url": f"https://www.youtube.com/watch?v={yt}", "embed_type": "youtube",
                "embed_id": yt, "stream_start_unix": s_int, "stream_start_source": "caption_sync",
                "chat_anchors": anchors, "chat_source_note": "public logs (logs.zonian.dev / logs.ivr.fi)",
                "sync": {"strength": r["strength"], "windows": nwin, "lag_assumed": osy.LAG}})
    return f"ok: {len(anchors)} anchor(s) from {nwin} windows, {len(rows)} chat rows, {len(segs)} caption segments"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--have", help="JSON [[start_unix, duration], ...] of streams already in the archive")
    ap.add_argument("--limit", type=int, default=0, help="export at most N new videos (newest first)")
    ap.add_argument("--only")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    for d in ("audio", "chat", "transcripts"):
        os.makedirs(f"{OUT}/{d}", exist_ok=True)
    have = json.load(open(a.have)) if a.have else []
    recs = [json.loads(line) for line in open(osy.RESULTS) if line.strip()]
    recs = [r for r in recs if r["status"] == "ok" and (not a.only or r["yt"] == a.only)]
    recs.sort(key=lambda r: r["date"], reverse=True)
    n = 0
    for r in recs:
        try:
            res = export_one(r, have, a.force)
        except Exception as e:
            res = f"error: {e!r}"
        if res != "kept":
            osy.log(f"{r['yt']} {r['date']} {res}")
        if res.startswith("ok"):
            n += 1
            if a.limit and n >= a.limit:
                break
    osy.log(f"exported {n} new video(s)")


if __name__ == "__main__":
    main()
