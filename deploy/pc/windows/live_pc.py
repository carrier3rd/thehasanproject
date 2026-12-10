"""Live draft transcript while Hasan streams (owner, 2026-12-04: "do the live transcribe every 15 minutes").

  live_pc.py run      the task "VOD live" starts this every 15 min. Not live: exits in a few seconds. Live: stays
                      running, and every 15 min takes the newest piece of the stream's audio, transcribes it with
                      turbo (words, speakers, names from the voiceprints) and puts the whole draft so far on the site
                      (hub features/live.json -> the site's Live page). When the stream ends it does the last piece,
                      marks the draft "ended", then hands off: 30 min after the end it starts the hub's run (download)
                      and, once the hub has the stream, this PC's "VOD after-stream" task (full transcript + publish).
  live_pc.py status   print the current state
  live_pc.py test VOD [--pieces N]   dry run on a finished VOD as if it were live: N pieces, the draft written to
                      data/live/test-VOD.json only (nothing goes to the hub or the site)

Where the audio comes from: Twitch's own in-progress VOD of the stream (yt-dlp, audio-only format, one section per
piece), not the live feed: the VOD has no ads in it, and the hub downloads the same VOD afterwards. Audio only.
Pieces overlap by 10 s and are joined the way process.py joins its hour chunks. Speaker names are worked out again
over all pieces each time, so an unknown voice keeps the same label across the stream.

State (resumable, survives a restart): data/live/<vod id>/state.json, piece_NNN.json (chunk-local segments),
piece_NNN.npz (speaker embeddings). Logs: logs/live-draft.log, logs/live-draft-status.txt.

GPU: the models are loaded for each child (~1-2 min of GPU per piece, ~3 GB) and freed after, so the GPU is free in
between. Transcription runs in a child process (`live_pc.py piece DIR I AUDIO [I AUDIO ...]`, 2026-12-07): loading the
models in the long-lived process leaked ~0.8 GB of CPU memory per piece. While catching up, one child does up to
BATCH_MAX (4) pieces with the models loaded once (2026-12-09: loading took about half of each piece's ~2 min).
live-draft.log gets a memory line per child (this process before and after, and the child's peak).
Priority 4 (owner, 2026-12-07): while a heavy job's marker in the heavy_jobs folder in the user's home has a live pid, a cycle
logs "yielding to <job>" and exits without doing anything; the next cycle after the job ends catches up.
If the night/after-stream runner holds the runner lock, the piece waits for the next cycle (they would not both fit
in 6 GB); the pieces then catch up one after another.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import msvcrt
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import runner as R   # noqa: E402 - hub helpers (ssh, scp, PATH for ffmpeg); importing runs nothing

CHANNEL_ARCHIVES = "https://www.twitch.tv/hasanabi/videos?filter=archives"
CHANNEL_LIVE = "https://www.twitch.tv/hasanabi"
PIECE_S = 15 * 60        # a piece of stream per cycle
OVERLAP_S = 10           # same as config chunk_overlap_seconds
LAG_S = 120              # Twitch's in-progress VOD runs a little behind live; stay this far back
CHECK_S = 60             # how often the loop wakes up to see if a piece is ready
FORMAT = "Audio_Only/audio_only/bestaudio/worst"
WORK = R.DATA / "live"
HUB_FILE = "features/live.json"
YTDLP = str(R.YTDLP)


HEAVY_JOBS = Path.home() / "heavy_jobs"   # owner rule 2026-12-07: the live draft is "a priority 4 task"


OVERRIDE_NOTE: str | None = None   # set by live_now.py ("owner override") for the marker


def heavy_job() -> str | None:
    """The running heavy job's name, or None: runner.heavy_job() on HEAVY_JOBS (shared with the after-stream and
    night runs since 2026-12-07; the marker rules are there)."""
    return R.heavy_job(HEAVY_JOBS)


def yielding() -> bool:
    """True (and logged) if a heavy job runs: this cycle does nothing, the next one catches up."""
    job = heavy_job()
    if job:
        say(f"yielding to {job} (heavy job running; the live draft is priority 4)", f"yielding to {job}")
    return bool(job)


def say(msg: str, status: str | None = None) -> None:
    R.log("live-draft.log", msg)
    if status:
        (R.LOGS / "live-draft-status.txt").write_text(f"{R.now()} {status}\n", encoding="utf-8")


_VOD_START: dict[str, float] = {}   # vod id -> its start time (looked up once per VOD)


def _vod_start(vid: str) -> float | None:
    if vid not in _VOD_START:
        r = R.run([YTDLP, "--no-warnings", "-J", f"https://www.twitch.tv/videos/{vid[1:]}"], timeout=120)
        try:
            ts = json.loads(r.stdout).get("timestamp") if r.returncode == 0 else None
        except ValueError:
            ts = None
        if ts is None:
            return None
        _VOD_START[vid] = float(ts)
    return _VOD_START[vid]


def live_vod() -> dict | None:
    """The channel's in-progress VOD ({id, title, timestamp}) or None when not live. Raises on a failed lookup.

    2026-12-06 fix: this used to look for an is_live flag in the flat archive listing, but yt-dlp leaves that flag
    empty there, so every check said "not live" and the 2026-12-05 stream was missed entirely. Now: ask the channel
    page whether it is live (yt-dlp errors "not currently live" when it is not), then take the newest archive VOD,
    accepted only if it started within 30 min of the stream (so an older VOD is never taken for the live one)."""
    r = R.run([YTDLP, "--no-warnings", "-J", CHANNEL_LIVE], timeout=120)
    if r.returncode != 0:
        if "not currently live" in (r.stderr or ""):
            return None
        raise RuntimeError(f"yt-dlp live check failed: {(r.stderr or '').strip()[:200]}")
    stream = json.loads(r.stdout)
    started = float(stream.get("timestamp") or time.time())
    r = R.run([YTDLP, "--no-warnings", "--flat-playlist", "--playlist-end", "1", "-J", CHANNEL_ARCHIVES], timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"yt-dlp listing failed: {(r.stderr or '').strip()[:200]}")
    entries = json.loads(r.stdout).get("entries") or []
    if not entries:
        raise RuntimeError("live, but the channel lists no VODs yet")
    vid = str(entries[0]["id"])
    vid = vid if vid.startswith("v") else f"v{vid}"
    vstart = _vod_start(vid)
    if vstart is None or abs(vstart - started) > 30 * 60:
        raise RuntimeError(f"live, but the newest VOD {vid} is not this stream's (yet)")
    return {"id": vid, "title": entries[0].get("title") or stream.get("title") or "", "timestamp": vstart}


def vod_duration(vid: str) -> float | None:
    """The VOD's length now (grows while live), from Twitch's metadata."""
    r = R.run([YTDLP, "--no-warnings", "-J", f"https://www.twitch.tv/videos/{vid[1:]}"], timeout=120)
    try:
        return float(json.loads(r.stdout).get("duration")) if r.returncode == 0 else None
    except (ValueError, TypeError):
        return None


def section(start: float, end: float) -> str:
    """yt-dlp's --download-sections value. Never a start of exactly 0 (bug found 2026-12-09): yt-dlp passes ffmpeg
    `-ss` only for a non-zero start, and without it ffmpeg reads a still-live VOD's playlist from the live edge, in
    real time. So the first piece took ~15 min AND held the 15 min after the follower started, not the stream's first
    15 min (Dec 7 and 8 drafts). With any `-ss` ffmpeg seeks from the start of the VOD and downloads in seconds."""
    return f"*{start:.0f}-{end:.0f}" if start >= 1 else f"*0.001-{end:.0f}"


def fetch_piece(vid: str, start: float, end: float, out: Path) -> float:
    """Download [start, end) of the VOD's audio to `out`; returns its real length in seconds (0 on failure)."""
    for old in out.parent.glob(out.stem + ".*"):
        old.unlink(missing_ok=True)
    r = R.run([YTDLP, "--no-warnings", "-q", "-f", FORMAT, "--download-sections", section(start, end),
               "-o", str(out.with_suffix(".%(ext)s")), f"https://www.twitch.tv/videos/{vid[1:]}"], timeout=1800)
    got = next(iter(out.parent.glob(out.stem + ".*")), None)
    if r.returncode != 0 or got is None:
        say(f"{vid}: piece {start:.0f}-{end:.0f} s download failed: {(r.stderr or '').strip()[:200]}")
        return 0.0
    got.replace(out)
    return probe(out)


def probe(path: Path) -> float:
    """Length in seconds from the file header (0 if unreadable)."""
    try:
        return float(R.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                            str(path)]).stdout.strip())
    except ValueError:
        return 0.0


def load_state(d: Path, info: dict) -> dict:
    p = d / "state.json"
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return {"vid": info["id"], "title": info["title"], "started": info["timestamp"], "bounds": [], "ended": False}


def save_state(d: Path, st: dict) -> None:
    tmp = d / "state.json.tmp"
    tmp.write_text(json.dumps(st), encoding="utf-8")
    tmp.replace(d / "state.json")


def runner_lock():
    """The transcription runner's lock (non-blocking). None if a runner is going."""
    f = open(R.LOGS / "runner.lock", "w")
    try:
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        return f
    except OSError:
        f.close()
        return None


def transcribe_pieces(d: Path, jobs: list[tuple[int, Path]], cfg: dict, PR) -> int:
    """Transcribe the pieces in order with the models loaded once (2026-12-09 batching: loading them took about half of
    each ~2 min piece, with the GPU idle). Stops early if a heavy job starts. Returns how many pieces were done."""
    import numpy as np
    models = PR.Models(cfg, cfg["whisper_model"])
    done = 0
    try:
        prints = PR.load_voiceprints(cfg)
        want_dim = next(iter(prints.values())).shape[0] if prints else None
        for n, (i, audio) in enumerate(jobs):
            if n and yielding():
                break
            samples = PR.load_span(audio, 0, probe(audio))
            segs, embs = models.run_chunk(samples, want_dim)
            clean = json.loads(json.dumps(segs, default=float))
            np.savez(d / f"piece_{i:03d}.npz", **{k: np.asarray(v) for k, v in embs.items()})
            (d / f"piece_{i:03d}.json").write_text(json.dumps(clean, ensure_ascii=False), encoding="utf-8")
            done += 1
    finally:
        del models
        import gc
        gc.collect()
        try:
            import torch
            torch.cuda.empty_cache()
        except Exception:   # noqa: BLE001
            pass
    return done


def private_gb() -> float:
    """This process's private memory, GB (what Windows has to back with RAM or the page file)."""
    try:
        import psutil
        mi = psutil.Process().memory_info()
        return getattr(mi, "private", mi.rss) / 1e9
    except Exception:   # noqa: BLE001
        return -1.0


def transcribe_in_child(d: Path, jobs: list[tuple[int, Path]]) -> int:
    """transcribe_pieces in a separate Python process that exits afterwards (2026-12-07 leak fix). Returns how many of
    `jobs`, from the first, have their piece file (a child that fails part way keeps the pieces it finished).

    Loading the models anew for every piece inside the long-lived `run` process leaked about 0.8 GB of CPU memory per
    piece (9.6 GB private after 11 pieces of a stream; freeing the models returned the GPU memory but not all CPU
    memory). A child process gives everything back to Windows when it exits, so `run` stays small all stream. One child
    does up to BATCH_MAX pieces (2026-12-09), loading the models once for all of them."""
    for i, _ in jobs:   # a piece file left by an earlier failed try must not count as done
        (d / f"piece_{i:03d}.json").unlink(missing_ok=True)
    cmd = [sys.executable, str(Path(__file__).resolve()), "piece", str(d)]
    for i, audio in jobs:
        cmd += [str(i), str(audio)]
    subprocess.run(cmd, timeout=3600 * len(jobs))
    done = 0
    for i, _ in jobs:
        if not (d / f"piece_{i:03d}.json").exists():
            break
        done += 1
    return done


def piece_main(d: Path, args: list[str]) -> int:
    """`live_pc.py piece DIR I AUDIO [I AUDIO ...]`: the child side of transcribe_in_child."""
    jobs = [(int(args[k]), Path(args[k + 1])) for k in range(0, len(args) - 1, 2)]
    R.os.environ.update(R.env())
    sys.path.insert(0, str(R.ROOT / "pipeline"))
    import process as PR
    from common import load_config
    done = transcribe_pieces(d, jobs, load_config(), PR)
    try:
        import psutil
        mi = psutil.Process().memory_info()
        first, last = jobs[0][0] + 1, jobs[-1][0] + 1
        name = f"piece {first}" if len(jobs) == 1 else f"pieces {first}-{last}"
        say(f"{d.name}: {name} child: {done}/{len(jobs)} done, peak working set {mi.peak_wset / 1e9:.2f} GB, "
            f"private at exit {mi.private / 1e9:.2f} GB")
    except Exception:   # noqa: BLE001
        pass
    return 0 if done == len(jobs) else 1


def build_draft(d: Path, st: dict, cfg: dict, PR) -> dict:
    """All pieces so far -> one draft, joined and named the way process.py does a whole VOD."""
    import numpy as np
    chunks, embs = [], {}
    bounds = [tuple(b) for b in st["bounds"]]
    for i in range(len(bounds)):
        chunks.append(json.loads((d / f"piece_{i:03d}.json").read_text(encoding="utf-8")))
        with np.load(d / f"piece_{i:03d}.npz") as z:
            embs.update({f"c{i:03d}:{k}": PR.l2(z[k]) for k in z.files})
    segs = PR.stitch(chunks, bounds, OVERLAP_S)
    segs = PR.drop_repeats(segs, cfg["hallucination_repeat_n"])
    doc = PR.finish(st["vid"], cfg["whisper_model"], bounds, segs, embs, cfg)
    return {"video_id": st["vid"], "title": st["title"], "started": st["started"], "updated": time.time(),
            "covered_s": bounds[-1][1] if bounds else 0, "ended": st["ended"], "model": cfg["whisper_model"],
            "draft": True,
            "segments": [{"start": s["start"], "end": s["end"], "speaker": s.get("speaker"), "text": s["text"]}
                         for s in doc["segments"]]}


def push(doc: dict) -> bool:
    """features/live.json on the hub (overwritten each time; the site reads it)."""
    local = WORK / "live.json"
    local.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    tmp = "features/.live.json.part"
    if not R.HUB_HOST:
        shutil.copyfile(local, R.HUB / tmp)
        (R.HUB / tmp).replace(R.HUB / HUB_FILE)
        return True
    if R.run(["scp", "-q", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=15", str(local),
              f"{R.HUB_HOST}:{R.HUB_REL}/{tmp}"], timeout=600).returncode != 0:
        return False
    return R.hub_cmd(f'move /Y "{R._win(tmp)}" "{R._win(HUB_FILE)}" >nul').returncode == 0


BATCH_MAX = 4   # pieces one child does in a row while catching up (2026-12-09; owner: "do the batching")


def next_range(done_to: float, first: bool, avail: float, final: bool) -> tuple[float, float] | None:
    """The next piece's [start, end) in VOD seconds, or None if not enough new audio is there yet."""
    if not final and avail < done_to + PIECE_S:
        return None
    if avail <= done_to + 5:
        return None
    start = 0.0 if first else max(0.0, done_to - OVERLAP_S)
    return start, min(avail, start + PIECE_S + (0 if first else OVERLAP_S))


def step(d: Path, st: dict, cfg: dict, PR, final_len: float | None, batch: int = BATCH_MAX) -> bool:
    """Do the next piece(s) if enough new audio is there (or, at the end, whatever is left): up to `batch` pieces are
    downloaded, then one child transcribes them all. True if at least one piece was done."""
    if final_len is not None:
        avail = final_len
    else:   # Twitch's length of the in-progress VOD; if it gives none, the time since the stream started
        avail = (vod_duration(st["vid"]) or (time.time() - st["started"])) - LAG_S
    done_to = st["bounds"][-1][1] if st["bounds"] else 0.0
    rng = next_range(done_to, not st["bounds"], avail, final_len is not None)
    if rng is None:
        return False
    lock = runner_lock()
    if lock is None:
        say(f"{st['vid']}: the transcription runner is busy; piece {rng[0]:.0f}-{rng[1]:.0f} s waits",
            "waiting for the runner")
        return False
    jobs, ranges = [], []
    try:
        while rng is not None and len(jobs) < batch:
            i = len(st["bounds"]) + len(jobs)
            start, end = rng
            audio = d / f"piece_{i:03d}.mp4"
            say(f"{st['vid']}: piece {i + 1} ({start / 60:.0f}-{end / 60:.0f} min): downloading",
                f"live {st['vid']}: piece {i + 1} downloading")
            t_dl = time.time()
            got = fetch_piece(st["vid"], start, end, audio)
            if got < 5:
                break
            say(f"{st['vid']}: piece {i + 1}: {got / 60:.1f} min downloaded in {time.time() - t_dl:.0f} s")
            jobs.append((i, audio))
            ranges.append([start, start + got])
            rng = next_range(start + got, False, avail, final_len is not None)
        if not jobs:
            return False
        first, last = jobs[0][0] + 1, jobs[-1][0] + 1
        name = f"piece {first}" if len(jobs) == 1 else f"pieces {first}-{last}"
        say(f"{st['vid']}: {name}: transcribing {sum(e - s for s, e in ranges) / 60:.1f} min",
            f"live {st['vid']}: {name} transcribing")
        t0 = time.time()
        before = private_gb()
        done = transcribe_in_child(d, jobs)
        say(f"{st['vid']}: {name} memory: this process {before:.2f} -> {private_gb():.2f} GB private")
        for (i, _), r in zip(jobs[:done], ranges):
            st["bounds"].append(r)
        if done:
            save_state(d, st)
        each = (time.time() - t0) / max(done, 1)
        for i, _ in jobs[:done]:
            say(f"{st['vid']}: piece {i + 1} done in {each:.0f} s" + (" (batch average)" if len(jobs) > 1 else ""))
        if done < len(jobs):
            say(f"{st['vid']}: piece {jobs[done][0] + 1}: transcription failed or stopped; retried next cycle")
        return done > 0
    finally:
        for _, audio in jobs:
            audio.unlink(missing_ok=True)
        lock.close()


def publish(d: Path, st: dict, cfg: dict, PR) -> None:
    if not st["bounds"]:
        return
    doc = build_draft(d, st, cfg, PR)
    ok = push(doc)
    mins = doc["covered_s"] / 60
    say(f"{st['vid']}: draft {'on the site' if ok else 'NOT pushed (hub unreachable)'}: {mins:.0f} min, "
        f"{len(doc['segments'])} lines{', ended' if st['ended'] else ''}",
        f"live {st['vid']}: {'ended, ' if st['ended'] else ''}draft covers {mins:.0f} min")


def run() -> int:
    R.LOGS.mkdir(exist_ok=True)
    WORK.mkdir(parents=True, exist_ok=True)
    R.os.environ.update(R.env())
    sys.path.insert(0, str(R.ROOT / "pipeline"))
    import process as PR
    from common import load_config
    cfg = load_config()
    if yielding():          # before anything: no live check, no catching up, no GPU
        return 0
    try:
        info = live_vod()
    except (RuntimeError, ValueError) as e:
        say(f"live check failed: {e}", "live check failed (see logs/live-draft.log)")
        return 1
    # a stream that ended while nothing was running: finish its draft first
    # (only real stream folders "v<digits>"; a `test` dry run's folder is "test-..." and is never touched. 2026-12-04:
    # the first smoke test picked up a dry-run folder and started on it.) A stream that started over 12 h ago is just
    # closed: its full transcript is on the way, more draft would only compete with it for the GPU.
    for d in sorted(p for p in WORK.iterdir() if p.is_dir() and re.fullmatch(r"v\d+", p.name)):
        st = json.loads((d / "state.json").read_text(encoding="utf-8")) if (d / "state.json").exists() else None
        if st and not st["ended"] and (not info or info["id"] != st["vid"]):
            if time.time() - st["started"] > 12 * 3600:
                st["ended"] = True
                save_state(d, st)
                say(f"{st['vid']}: old unfinished draft closed without more work")
            else:
                finish_stream(d, st, cfg, PR)
    if not info:
        (R.LOGS / "live-draft-status.txt").write_text(f"{R.now()} not live\n", encoding="utf-8")
        cleanup()
        return 0
    d = WORK / info["id"]
    d.mkdir(exist_ok=True)
    st = load_state(d, info)
    save_state(d, st)
    say(f"{info['id']}: live ({info['title'][:80]}); following it", f"live {info['id']}: following")
    marker = R.write_marker("vod_live_draft", f"vod-archive live draft {info['id']}", 9,
                            "when the stream ends (+ hand-off ~45 min)", OVERRIDE_NOTE)
    try:
        return follow(d, st, cfg, PR)
    finally:
        R.drop_marker(marker)


def follow(d: Path, st: dict, cfg: dict, PR) -> int:
    """Follow a live stream piece by piece until it ends (then finish_stream) or we yield / are stopped."""
    misses = 0
    while not R.STOP_FILE.exists():
        if yielding():      # a heavy job started mid-stream: stop; the 15-min task re-checks and catches up after
            return 0
        did = yielded = False
        while step(d, st, cfg, PR, None):
            did = True
            # also between pieces while catching up (2026-12-07: a 10+ piece catch-up after a heavy job ran straight
            # past a new heavy job's marker for ~25 min, because the check only came once per 15-min cycle)
            if yielding():
                yielded = True
                break
        if did:
            publish(d, st, cfg, PR)
        if yielded:
            return 0
        time.sleep(CHECK_S)
        try:
            now_live = live_vod()
            misses = 0
        except (RuntimeError, ValueError) as e:
            misses += 1
            say(f"live check failed ({misses}): {e}")
            if misses < 5:
                continue
            now_live = None
        if not now_live or now_live["id"] != st["vid"]:
            finish_stream(d, st, cfg, PR)
            return 0
    say("stop requested (runner.py stop)", "stopped")
    return 0


def finish_stream(d: Path, st: dict, cfg: dict, PR) -> None:
    """The stream is over: transcribe what is left, mark the draft ended."""
    length = vod_duration(st["vid"])
    say(f"{st['vid']}: stream over ({(length or 0) / 3600:.1f} h); last piece(s)")
    if length:
        for _ in range(8 // BATCH_MAX):   # a long tail: give up after 8 pieces = 2 h worth (the full run covers it)
            if not step(d, st, cfg, PR, length):
                break
    st["ended"] = True
    save_state(d, st)
    publish(d, st, cfg, PR)
    if length:
        handoff(st, st["started"] + length, cfg)


AFTER_TASK = "VOD after-stream"     # this PC's after-stream check (runner.py after)
HANDOFF_MAX_S = 3 * 3600            # only for a stream that ended this recently (not one found after a PC restart)


def handoff(st: dict, end_ts: float, cfg: dict) -> None:
    """Owner, 2026-12-04: get the full transcript started as soon as the hub may download the stream, instead of
    waiting for the hub's hourly :45 run. Waits until `skip_if_ended_within_hours` (30 min) after the end, starts the
    hub's run (it downloads the stream; "VOD hub publish"), and when the hub lists the stream as pending, starts this
    PC's "VOD after-stream" task (transcribe + publish). Gives up after 45 min; the hourly runs then do it as before."""
    vid = st["vid"]
    if time.time() - end_ts > HANDOFF_MAX_S:
        return
    wait_s = float(cfg.get("skip_if_ended_within_hours", 0.5)) * 3600 + 120   # + 2 min of margin
    ready = end_ts + wait_s
    say(f"{vid}: full transcript: asking the hub to download at {dt.datetime.fromtimestamp(ready):%H:%M}",
        f"live {vid}: ended; hub download at {dt.datetime.fromtimestamp(ready):%H:%M}")
    while time.time() < ready:
        if R.STOP_FILE.exists():
            return
        time.sleep(30)
    give_up, last_kick = time.time() + 45 * 60, 0.0
    while time.time() < give_up and not R.STOP_FILE.exists():
        pending = R.hub_pending() or []
        if vid in pending:
            r = R.run(["schtasks", "/run", "/tn", AFTER_TASK], timeout=60)
            say(f"{vid}: the hub has it; started '{AFTER_TASK}'" if r.returncode == 0 else
                f"{vid}: the hub has it, but '{AFTER_TASK}' did not start ({r.stdout.strip()[:120]}); the 15-min check will",
                f"live {vid}: ended; full transcript started")
            return
        if R.hub_exists(f"data/transcripts/{vid}.json"):
            say(f"{vid}: the full transcript is already in the hub")
            return
        if time.time() - last_kick > 10 * 60:   # (re)start the hub's run; Task Scheduler ignores it if one is going
            R.hub_publish_now()
            last_kick = time.time()
        time.sleep(60)
    say(f"{vid}: the hub had not downloaded it after 45 min; the hourly run will")


def cleanup() -> None:
    """Drop the pieces of streams that ended over 2 days ago (the real transcript has replaced them)."""
    cut = time.time() - 2 * 86400
    for d in (p for p in WORK.iterdir() if p.is_dir() and re.fullmatch(r"v\d+", p.name)):
        s = d / "state.json"
        if s.exists() and s.stat().st_mtime < cut and json.loads(s.read_text(encoding="utf-8")).get("ended"):
            shutil.rmtree(d, ignore_errors=True)


def test(vid: str, pieces: int) -> int:
    WORK.mkdir(parents=True, exist_ok=True)
    R.os.environ.update(R.env())
    sys.path.insert(0, str(R.ROOT / "pipeline"))
    import process as PR
    from common import load_config
    cfg = load_config()
    d = WORK / f"test-{vid}"
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir()
    st = {"vid": vid, "title": "test", "started": time.time(), "bounds": [], "ended": False}
    length = vod_duration(vid)
    while len(st["bounds"]) < pieces:   # in batches, like a catch-up
        if not step(d, st, cfg, PR, length, min(BATCH_MAX, pieces - len(st["bounds"]))):
            print("piece not done (see logs/live-draft.log)")
            return 1
    doc = build_draft(d, st, cfg, PR)
    (WORK / f"test-{vid}.json").write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{len(doc['segments'])} lines over {doc['covered_s'] / 60:.1f} min -> {WORK / f'test-{vid}.json'}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "status", "test", "piece"])
    ap.add_argument("vod", nargs="?")
    ap.add_argument("rest", nargs="*")
    ap.add_argument("--pieces", type=int, default=2)
    a = ap.parse_args()
    if a.cmd == "piece":   # internal: one piece in a child process (see transcribe_in_child)
        return piece_main(Path(a.vod), a.rest)
    if a.cmd == "test":
        return test(a.vod, a.pieces)
    if a.cmd == "status":
        p = R.LOGS / "live-draft-status.txt"
        print(p.read_text(encoding="utf-8").strip() if p.exists() else "never ran")
        return 0
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
