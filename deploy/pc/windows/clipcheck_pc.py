"""Hear every site clip again with large-v3 (owner, 2026-12-03). The PC half of pipeline/clipcheck.py.

Transcripts are made with large-v3-turbo; this checks the clips the site shows against large-v3. For each clip the hub
lists (clipcheck.py todo, over ssh), it fetches the VOD's audio (this PC's data/audio, else Google Drive gdrive:audio,
else the hub's data/audio), cuts the clip with ffmpeg (PAD seconds extra each side), transcribes it with large-v3
and sends the text to the hub (clipcheck.py record), which judges it and holds a clip that was misheard.

  clipcheck_pc.py run [--minutes N] [--limit N] [--deadline EPOCH]

runner.py starts this after the backfill each night (time budget CLIPCHECK_MINUTES, default 60). Each result is
recorded on the hub as soon as it is made, so a run that is stopped or killed loses at most the clip in progress;
the next run lists only what is still unchecked. Audio fetched for the check is deleted after its stream's clips.
Progress: logs/clipcheck.log, one line per clip; logs/clipcheck-status.txt, the current stage, done/total and ETA.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import runner as R   # noqa: E402 - the hub helpers (ssh, scp, PATH for ffmpeg); importing runs nothing

MODEL = "large-v3"
WORK = R.DATA / "clipcheck"
HUB_PY = r".venv\Scripts\python.exe pipeline\clipcheck.py"


def say(msg: str, status: str | None = None) -> None:
    R.log("clipcheck.log", msg)
    if status:
        (R.LOGS / "clipcheck-status.txt").write_text(f"{R.now()} {status}\n", encoding="utf-8")


def fetch_audio(vid: str) -> tuple[Path | None, str, bool]:
    """(path, where it came from, delete afterwards)."""
    local = R.DATA / "audio" / f"{vid}.opus"
    if local.exists():
        return local, "local", False
    WORK.mkdir(parents=True, exist_ok=True)
    dst = WORK / f"{vid}.opus"
    rclone = R.shutil.which("rclone")
    if rclone:
        part = dst.with_name(dst.name + ".part")
        r = R.run([rclone, "copyto", f"{R.AUDIO_DRIVE}/{vid}.opus", str(part)], timeout=3600)
        if r.returncode == 0 and part.exists() and part.stat().st_size > 0:
            part.replace(dst)
            return dst, "drive", True
        part.unlink(missing_ok=True)
    if R.hub_exists(f"data/audio/{vid}.opus") and R.copy_down(f"data/audio/{vid}.opus", dst):
        return dst, "hub", True
    return None, "", False


def cut(audio: Path, start: float, end: float, out: Path) -> bool:
    r = R.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", f"{max(0.0, start):.2f}", "-to", f"{end:.2f}",
               "-i", str(audio), "-ac", "1", "-ar", "16000", str(out)], timeout=600)
    return r.returncode == 0 and out.exists() and out.stat().st_size > 1000


def record(res: dict) -> dict | None:
    r = R.hub_cmd(f"{HUB_PY} record", stdin=json.dumps(res))
    try:
        return json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        say(f"record failed on the hub (rc {r.returncode}): {(r.stderr or r.stdout)[-300:]}")
        return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run"])
    ap.add_argument("--minutes", type=float, default=60)
    ap.add_argument("--limit", type=int)
    ap.add_argument("--deadline", type=float, help="epoch seconds to stop by (the runner's stop time)")
    a = ap.parse_args()
    R.LOGS.mkdir(exist_ok=True)
    R.os.environ.update(R.env())   # .env (HF_TOKEN) and the private config dir, as the runner gives process.py
    stop_at = min(time.time() + a.minutes * 60, a.deadline or float("inf"))

    r = R.hub_cmd(f"{HUB_PY} todo" + (f" --limit {a.limit}" if a.limit else ""))
    try:
        todo = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        say(f"could not get the clip list from the hub (rc {r.returncode}): {(r.stderr or r.stdout)[-300:]}",
            "clip check: could not reach the hub")
        return 2
    if not todo:
        say("no clips waiting for the large-v3 check", "clip check: nothing waiting")
        return 0
    total = len(todo)
    say(f"start: {total} clip(s) to check, {a.minutes:g} min budget", f"clip check: started, 0/{total}")

    from common import load_config     # the PC's config: compute_type, batch_size
    import whisperx
    cfg = load_config()
    model = whisperx.load_model(MODEL, "cuda", compute_type=cfg["compute_type"], language="en")
    bs = int(cfg.get("batch_size", 4))

    done, t0, by_vid = 0, time.time(), {}
    for c in todo:
        by_vid.setdefault(c["video_id"], []).append(c)
    counts = {}
    for vid, clips in by_vid.items():
        if time.time() >= stop_at or R.STOP_FILE.exists():
            break
        say(f"{vid}: fetching audio for {len(clips)} clip(s)", f"clip check: fetching {vid} audio, {done}/{total}")
        audio, src, temp = fetch_audio(vid)
        if audio is None:
            say(f"{vid}: no audio here, on Drive or on the hub; {len(clips)} clip(s) recorded as errors")
            for c in clips:
                record({"key": c["key"], "model": MODEL, "error": "audio not found (local, Drive, hub)"})
                done += 1
            continue
        try:
            for c in clips:
                if time.time() >= stop_at or R.STOP_FILE.exists():
                    break
                wav = WORK / f"{c['key']}.wav"
                WORK.mkdir(parents=True, exist_ok=True)
                pad = c.get("pad", 3)
                if not cut(audio, c["start"] - pad, c["end"] + pad, wav):
                    res = record({"key": c["key"], "model": MODEL, "error": f"ffmpeg could not cut the clip from {src} audio"})
                else:
                    out = model.transcribe(whisperx.load_audio(str(wav)), batch_size=bs, language="en")
                    text = " ".join(s["text"].strip() for s in out.get("segments") or [])
                    res = record({"key": c["key"], "model": MODEL, "text": text})
                wav.unlink(missing_ok=True)
                done += 1
                st = (res or {}).get("status", "not recorded")
                counts[st] = counts.get(st, 0) + 1
                eta = (time.time() - t0) / done * (total - done) / 60
                say(f"{c['week']} {c['item']} ({c['end'] - c['start']:.0f} s, audio {src}): {st}"
                    + (f", held, report #{res['flag_id']}" if st == "mismatch" else ""),
                    f"clip check: {done}/{total} done, ETA ~{eta:.0f} min ({c['item']})")
        finally:
            if temp:
                audio.unlink(missing_ok=True)
    summary = ", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "none checked"
    left = total - done
    say(f"end: {done}/{total} checked ({summary}); {left} left for the next run",
        f"clip check: finished {done}/{total} ({summary}); {left} left")
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(R.ROOT / "pipeline"))
    raise SystemExit(main())
