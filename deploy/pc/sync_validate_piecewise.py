"""Validate older_export.piecewise() (chat for trimmed re-uploads, 2026-11-29) against Twitch ground truth. Read-only.

Same inputs as sync_validate_whisper.py (GT_DIR/<vid>.json.gz exported from the hub: Whisper words, the VOD's own chat
replay, the start; day logs in older/chat/; YouTube twins' Whisper transcripts in older/transcripts/). The truth is
t0, the public-log time of the VOD's second 0 (replay matched to the log, sync_validate_whisper.truth).

Checks, per VOD:
  U  the VOD's own words, no cut: one covered stretch, its offset vs the truth (after the median lag PIECE_LAG) and vs
     the whole-video fit; the share of the video covered.
  P  planted cuts: 10 minutes removed at 2:00:00 and 90 s at 5:30:00 (stream time; only the first if the VOD is
     shorter): each stretch's recovered offset vs the truth + the removed seconds, error after the median lag and vs
     the same estimate on the uncut VOD (the cut handling alone); where each cut was located vs where it is; and every replay
     message put on the cut video's clock through the anchors exactly as the hub does: how many land within 2 s / 5 s
     of where they belong (after the lag), any that land more than 30 s off (should be none), messages from the
     removed minutes that got a place (should be none), and the share of messages left out (near cuts, the edges).
  Y  a real YouTube copy with a cut (vid=ytid): per covered stretch, the truth shift twitch_t - yt_t from the two
     transcripts' words in that stretch; offset error = recovered - (t0 + shift) after the lag; the cut located vs the
     cut seen by the transcripts (where the shift changes, in 5-minute steps); error_vs_twitch_vod takes out that
     VOD's own lag (its U estimate).

  python sync_validate_piecewise.py GT_DIR [vid=ytid ...]   one JSON line per check, then a summary line
"""
import datetime as dt
import gzip
import json
import os
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import older_export as ox  # noqa: E402
import older_sync as osy  # noqa: E402
from sync_validate_whisper import day_log, shift_between, tokens, truth  # noqa: E402

LAG = ox.PIECE_LAG
CUTS = [(7200.0, 600.0), (19800.0, 90.0)]     # (stream time, seconds removed)


def plant(words, cuts):
    """Remove each (at, n) stretch of stream time; -> (video words, [video positions of the cuts], to_video(t))."""
    def to_video(t):
        gone = 0.0
        for at, n in cuts:
            if at <= t < at + n:
                return None
            if t >= at + n:
                gone += n
        return t - gone
    out = [(v, w) for v, w in ((to_video(t), w) for t, w in words) if v is not None]
    pos, gone = [], 0.0
    for at, n in cuts:
        pos.append(at - gone)
        gone += n
    return out, pos, to_video


def placement(replay, t0, start, anchors, cov, to_video):
    """Replay messages (VOD time t, log time t0 + t) through the anchors -> placement errors (lag removed)."""
    errs, gone_placed, left_out, n = [], 0, 0, 0
    for t, _, _ in replay:
        n += 1
        c = t0 + t - start                      # chat clock, as the hub stores the row
        v = ox.to_transcript(anchors, c)
        keep = ox.covered(v, cov)
        want = to_video(t)
        if want is None:
            gone_placed += keep
            continue
        if not keep:
            left_out += 1
            continue
        errs.append(v - want)
    if not errs:
        return {"messages": n, "placed": 0}
    med = statistics.median(errs)
    return {"messages": n, "placed": len(errs), "left_out_share": round(left_out / max(n, 1), 4),
            "median_error": round(med, 2),
            "within_2s": round(sum(abs(e) <= 2 for e in errs) / len(errs), 4),
            "within_5s": round(sum(abs(e) <= 5 for e in errs) / len(errs), 4),
            "over_30s": sum(abs(e) > 30 for e in errs), "removed_but_placed": gone_placed}


def covered_segments(pw):
    return [s for s in pw["segments"] if s["ok"] and s["hi"] > s["lo"]]


def main():
    gt_dir = sys.argv[1]
    twins = dict(a.split("=", 1) for a in sys.argv[2:])
    after_cut, vs_uncut, uncut, rows, rejected = [], [], [], [], []
    for name in sorted(os.listdir(gt_dir)):
        if not name.endswith(".json.gz"):
            continue
        g = json.load(gzip.open(os.path.join(gt_dir, name), "rt", encoding="utf-8"))
        vid = g["vid"]
        utc0 = dt.datetime.fromtimestamp(g["start"], dt.timezone.utc).date()
        logs = day_log(utc0) + day_log(utc0 + dt.timedelta(days=1))
        t0, n, _ = truth(g["replay"], logs)
        if t0 is None:
            print(json.dumps({"vid": vid, "error": "no ground truth (day log missing?)"}))
            continue
        chat = [(ts, w) for ts, _, txt in logs for w in set(osy.tok(txt))]
        index = osy.chat_index(chat)
        words = tokens(g["words"])
        dur = float(g["duration"])
        est = osy.align(words, chat, utc0, osy.LAG_WHISPER)["offset_raw"]
        # U: no cut
        pw = ox.piecewise(words, chat, est, dur, index)
        segs = covered_segments(pw)
        got = ox.piece_anchors(pw, LAG)
        row = {"vid": vid, "check": "U", "problem": pw["problem"], "segments": len(pw["segments"]),
               "covered_segments": len(segs),
               "covered_share": round(sum(s["hi"] - s["lo"] for s in segs) / dur, 4),
               "offset_error": [round(s["offset_raw"] - t0 - LAG, 1) for s in segs],
               "vs_whole_fit": [round(s["offset_raw"] - est, 1) for s in segs]}
        if got:
            row["chat"] = placement(g["replay"], t0, got[0], got[1], got[2], lambda t: t)
        print(json.dumps(row), flush=True)
        rows.append(row)
        uncut.extend(row["offset_error"])
        ref = segs[0]["offset_raw"] if len(segs) == 1 else est      # the same estimate on the uncut VOD
        # P: planted cuts
        cuts = [c for c in CUTS if c[0] + c[1] < dur - 1800]
        cw, pos, to_video = plant(words, cuts)
        vdur = dur - sum(n for _, n in cuts)
        pw = ox.piecewise(cw, chat, est, vdur, index)
        segs = covered_segments(pw)
        got = ox.piece_anchors(pw, LAG)
        want = [0.0] + [sum(n for _, n in cuts[:i + 1]) for i in range(len(cuts))]
        errs = []
        for s in segs:                          # which planted stretch the segment lies in
            k = sum(p <= (s["lo"] + s["hi"]) / 2 for p in pos)
            errs.append({"stretch": k, "lo": s["lo"], "hi": s["hi"], "strength": s["strength"],
                         "error_after_lag": round(s["offset_raw"] - (t0 + want[k]) - LAG, 1),
                         "vs_uncut": round(s["offset_raw"] - (ref + want[k]), 1)})
        found = [c["between"] for c in pw["cuts"]]
        row = {"vid": vid, "check": "P", "problem": pw["problem"], "cuts_planted_at_video_t": pos,
               "removed": [n for _, n in cuts],
               "cuts_located": found, "cut_inside_located": [any(a - 1 <= p <= b + 1 for a, b in found) for p in pos],
               "stretches": errs, "covered_share": round(sum(s["hi"] - s["lo"] for s in segs) / vdur, 4)}
        if got:
            row["chat"] = placement(g["replay"], t0, got[0], got[1], got[2], to_video)
        print(json.dumps(row), flush=True)
        rows.append(row)
        if pw["problem"]:
            rejected.append(vid)                # no chat for it: nothing placed, so no offsets to score
        else:
            after_cut.extend(e["error_after_lag"] for e in errs if e["stretch"] > 0)
            vs_uncut.extend(e["vs_uncut"] for e in errs if e["stretch"] > 0)
        # Y: a real YouTube copy
        yt = twins.get(vid)
        if yt:
            yw = osy.whisper_words(yt)
            if not yw:
                print(json.dumps({"vid": vid, "check": "Y", "yt": yt, "error": "no Whisper transcript here"}))
                continue
            ywhole = osy.align(yw, chat, utc0, osy.LAG_WHISPER)
            ydur = max(t for t, _ in yw) + 1
            pw = ox.piecewise(yw, chat, ywhole["offset_raw"], ydur, index)
            segs = covered_segments(pw)
            out = []
            for s in segs:
                sh, st = shift_between([x for x in yw if s["lo"] <= x[0] < s["hi"]], words)
                out.append({"lo": s["lo"], "hi": s["hi"], "strength": s["strength"], "truth_shift": round(sh, 1),
                            "error_after_lag": round(s["offset_raw"] - (t0 + sh) - LAG, 1),
                            "error_vs_twitch_vod": round(s["offset_raw"] - (ref + sh), 1)})
            steps = []
            for a in range(0, int(ydur) - 300, 300):
                sh, st = shift_between([x for x in yw if a <= x[0] < a + 300], words)
                steps.append([a, None if sh is None else round(sh, 1), round(st)])
            seen = [steps[i + 1][0] for i in range(len(steps) - 1)
                    if steps[i][1] is not None and steps[i + 1][1] is not None and abs(steps[i + 1][1] - steps[i][1]) > 20]
            print(json.dumps({"vid": vid, "check": "Y", "yt": yt, "problem": pw["problem"], "stretches": out,
                              "cuts_located": [c["between"] for c in pw["cuts"]],
                              "cut_seen_by_transcripts_near": seen, "shift_steps": steps}), flush=True)
            after_cut.extend(o["error_after_lag"] for o in out[1:])
    summ = {"summary": True, "uncut_n": len(uncut), "planted_rejected": rejected, "after_cut_n": len(after_cut),
            "after_cut_within_2s": sum(abs(e) <= 2 for e in after_cut),
            "after_cut_within_3s": sum(abs(e) <= 3 for e in after_cut),
            "after_cut_errors": after_cut, "uncut_errors": uncut,
            "planted_vs_uncut_within_2s": sum(abs(e) <= 2 for e in vs_uncut), "planted_vs_uncut": vs_uncut}
    print(json.dumps(summ))


if __name__ == "__main__":
    main()
