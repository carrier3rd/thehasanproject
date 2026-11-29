"""Validate older_sync's Whisper mode against Twitch ground truth (2026-11-29). Read-only on everything it reads.

The ground truth is the one the caption mode was validated on (2026-11-11, sync_validate.py): Twitch VODs whose own
chat replay is in the hub. Each replay message matched to the same (user, text) in the public day log gives the log
time of the VOD's second 0 (median over ~70k-150k matches, spread ~0.25 s).

Inputs (made on the hub with a read-only export: words from data/transcripts/<vid>.json, the replay from
data/chat/<vid>.jsonl, the start from archive.db): GT_DIR/<vid>.json.gz = {vid, start, duration, date, words, replay}.
Day logs: older/chat/. YouTube twins transcribed by Whisper on this PC: older/transcripts/yt_<id>.json.

Checks, per VOD:
  A  the Whisper words of the Twitch VOD itself -> older_sync.align(): offset_raw - truth is the chat lag behind the
     Whisper word times; the strength and the per-hour trim check (no hour may be flagged: a Twitch VOD has no cuts).
  T  the same words with a planted 10-minute cut at 2:00:00 (words after it moved 600 s earlier): the trim check must
     flag hour 2 or 3 (whichever first holds mostly post-cut words).
  Y  for YouTube twins with a Whisper transcript here: shift = twitch_t - yt_t for the same spoken words (vote), so
     the twin's truth is truth + shift; the Whisper mode on the twin's words gives lag = offset_raw - that.

  python sync_validate_whisper.py GT_DIR [vid=ytid ...]   prints one JSON line per check, then a summary line
"""
import datetime as dt
import gzip
import json
import os
import re
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import older_sync as osy  # noqa: E402


def day_log(day):
    """[(unix_t, user_id, text)] from the cached public day log (never downloads)."""
    path = f"{osy.BASE}/chat/{day}.txt.gz"
    out = []
    if not os.path.exists(path):
        return out
    for line in gzip.open(path, "rt", encoding="utf-8", errors="replace"):
        if "PRIVMSG" not in line:
            continue
        ts, uid = re.search(r"tmi-sent-ts=(\d+)", line), re.search(r"user-id=(\d+)", line)
        if ts and uid:
            out.append((int(ts.group(1)) / 1000, uid.group(1), line.split(" :", 2)[-1].rstrip("\r\n")))
    return out


def truth(replay, logs):
    first = {}
    for ts, uid, txt in logs:
        first.setdefault((uid, txt), []).append(ts)
    diffs = [first[(u, x)][0] - t for t, u, x in replay if len(first.get((u, x), [])) == 1]
    if not diffs:
        return None, 0, None
    m = statistics.median(diffs)
    return m, len(diffs), statistics.median(abs(d - m) for d in diffs)


def tokens(words):
    """The export's words: [t, word] or [start, text, end] (a segment without word times) -> [(t, token)]."""
    out = []
    for w in words:
        if len(w) == 2:
            out += [(w[0], x) for x in osy.tok(w[1])]
        else:
            toks = osy.tok(w[1])
            out += [(w[0] + (w[2] - w[0]) * (i + 0.5) / len(toks), x) for i, x in enumerate(toks)]
    out.sort()
    return out


def shift_between(yt_words, tw_words):
    """twitch_t - yt_t for the same spoken words (the vote, both sides transcripts)."""
    return osy.fit(yt_words, tw_words, -4 * 3600, 4 * 3600, 1)


def main():
    gt_dir = sys.argv[1]
    twins = dict(a.split("=", 1) for a in sys.argv[2:])
    lags, rows = [], []
    for name in sorted(os.listdir(gt_dir)):
        if not name.endswith(".json.gz"):
            continue
        g = json.load(gzip.open(os.path.join(gt_dir, name), "rt", encoding="utf-8"))
        vid = g["vid"]
        utc0 = dt.datetime.fromtimestamp(g["start"], dt.timezone.utc).date()
        logs = day_log(utc0) + day_log(utc0 + dt.timedelta(days=1))
        t0, n, spread = truth(g["replay"], logs)
        if t0 is None:
            print(json.dumps({"vid": vid, "check": "A", "error": "no ground truth (day log missing?)"}))
            continue
        chat = [(ts, w) for ts, _, txt in logs for w in set(osy.tok(txt))]
        words = tokens(g["words"])
        r = osy.align(words, chat, utc0, 0.0)
        row = {"vid": vid, "check": "A", "date": str(utc0), "matched": n, "spread": round(spread, 2),
               "truth_vs_twitchinfo": round(t0 - g["start"], 1), "status": r["status"], "strength": r.get("strength"),
               "lag": round(r["offset_raw"] - t0, 1) if "offset_raw" in r else None,
               "trim_suspect_hours": r.get("trim_suspect_hours")}
        print(json.dumps(row), flush=True)
        rows.append(row)
        if row["lag"] is not None and r["status"] == "ok":
            lags.append(row["lag"])
        cut = [(t, w) for t, w in words if t < 7200] + [(t - 600, w) for t, w in words if t >= 7800]
        rt = osy.align(cut, chat, utc0, 0.0)
        print(json.dumps({"vid": vid, "check": "T", "status": rt["status"], "strength": rt.get("strength"),
                          "start_error": round(rt["offset_raw"] - t0, 1) if "offset_raw" in rt else None,
                          "trim_suspect_hours": rt.get("trim_suspect_hours"),
                          "hours": rt.get("hours")}), flush=True)
        yt = twins.get(vid)
        if yt:
            yw = osy.whisper_words(yt)
            if not yw:
                print(json.dumps({"vid": vid, "check": "Y", "yt": yt, "error": "no Whisper transcript here"}))
                continue
            sh, s_sh = shift_between(yw, words)
            ry = osy.align(yw, chat, utc0, 0.0)
            print(json.dumps({"vid": vid, "check": "Y", "yt": yt, "shift": round(sh, 1) if sh is not None else None,
                              "shift_strength": round(s_sh), "status": ry["status"], "strength": ry.get("strength"),
                              "lag": round(ry["offset_raw"] - (t0 + sh), 1) if sh is not None and "offset_raw" in ry
                              else None, "trim_suspect_hours": ry.get("trim_suspect_hours"),
                              "hours": ry.get("hours")}), flush=True)
    if lags:
        med = statistics.median(lags)
        errs = [round(x - med, 1) for x in lags]
        print(json.dumps({"summary": True, "n": len(lags), "lag_median": round(med, 1), "lag_min": min(lags),
                          "lag_max": max(lags), "errors_after_median_lag": errs,
                          "within_2s": sum(abs(e) <= 2 for e in errs), "within_3s": sum(abs(e) <= 3 for e in errs)}))


if __name__ == "__main__":
    main()
