"""Shared helpers: config, logging, failed.tsv, lock file, archive.db schema, chat anchors."""
from __future__ import annotations

import bisect
import csv
import json
try:
    import fcntl
except ImportError:  # Windows: msvcrt locks one byte of the file instead
    fcntl = None
    import msvcrt
import logging
import os
import re
import sqlite3
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import yaml

ROOT = Path(os.environ.get("VOD_ARCHIVE_ROOT", Path(__file__).resolve().parent.parent))
# Tools installed in the virtualenv (yt-dlp) must be found even when it isn't activated (systemd, cron).
_BIN = str(Path(sys.executable).parent)
if _BIN not in os.environ.get("PATH", "").split(os.pathsep):
    os.environ["PATH"] = _BIN + os.pathsep + os.environ.get("PATH", "")
SPEC_VERSION = "4"

ARCHIVE_SCHEMA = """
CREATE TABLE IF NOT EXISTS videos(
  id TEXT PRIMARY KEY, platform TEXT, source_url TEXT, title TEXT,
  upload_date TEXT,
  twitch_vod_id TEXT,
  stream_start_unix INTEGER,
  stream_start_source TEXT,
  duration INTEGER,
  embed_type TEXT,
  embed_id TEXT,
  chat_source TEXT,
  transcript_hash TEXT,
  chat_sig TEXT,                 -- signature of the chat inputs last loaded (see NOTES.md)
  processed_at TEXT);

CREATE TABLE IF NOT EXISTS chat_anchors(
  video_id TEXT, transcript_t REAL, offset REAL,
  confidence REAL,
  method TEXT,
  PRIMARY KEY(video_id, transcript_t));

CREATE TABLE IF NOT EXISTS muted(video_id TEXT, start REAL, end REAL);
CREATE INDEX IF NOT EXISTS idx_muted_vid ON muted(video_id);

CREATE TABLE IF NOT EXISTS turns(
  id INTEGER PRIMARY KEY, video_id TEXT, start REAL, end REAL,
  speaker TEXT, speaker_raw TEXT, speaker_score REAL,
  is_media INTEGER DEFAULT 0, text TEXT);
CREATE INDEX IF NOT EXISTS idx_turns_vid ON turns(video_id, start);
CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5(text, speaker, content='turns', content_rowid='id');

CREATE TABLE IF NOT EXISTS chat(
  id INTEGER PRIMARY KEY, video_id TEXT, t REAL,
  user_id TEXT, author TEXT, text TEXT,
  deleted INTEGER DEFAULT 0, kind TEXT DEFAULT 'msg',
  badges TEXT, first_msg INTEGER, returning_chatter INTEGER, subscriber INTEGER,
  source TEXT);
CREATE INDEX IF NOT EXISTS idx_chat_vid_t ON chat(video_id, t);
CREATE INDEX IF NOT EXISTS idx_chat_author ON chat(author);
CREATE INDEX IF NOT EXISTS idx_chat_user ON chat(user_id);
CREATE VIRTUAL TABLE IF NOT EXISTS chat_fts USING fts5(text, author, content='chat', content_rowid='id');

CREATE TABLE IF NOT EXISTS speakers(name TEXT PRIMARY KEY, n_clips INTEGER, updated_at TEXT);

CREATE TABLE IF NOT EXISTS live_msgs(
  ts_ms INTEGER, channel TEXT, room_id TEXT, msg_id TEXT, user_id TEXT, author TEXT, text TEXT,
  badges TEXT, first_msg INTEGER, returning_chatter INTEGER, subscriber INTEGER,
  deleted INTEGER DEFAULT 0, kind TEXT DEFAULT 'msg');
CREATE INDEX IF NOT EXISTS idx_live_ts ON live_msgs(channel, ts_ms);
CREATE INDEX IF NOT EXISTS idx_live_id ON live_msgs(msg_id);

CREATE TABLE IF NOT EXISTS sessions(channel TEXT, start_ms INTEGER, end_ms INTEGER);
CREATE INDEX IF NOT EXISTS idx_sessions ON sessions(channel, start_ms);
"""


def clean_hf_token() -> None:
    """A token pasted with a trailing space or newline makes every Hugging Face request fail with
    'Invalid leading whitespace ... in header value' (seen on Colab); strip it once for every script."""
    tok = os.environ.get("HF_TOKEN")
    if tok:
        m = re.search(r"hf_[A-Za-z0-9]{20,}", tok)   # also rescues a paste with line breaks or HF_TOKEN= in it
        os.environ["HF_TOKEN"] = m.group(0) if m else tok.strip()


def load_config(path: str | os.PathLike | None = None) -> dict:
    clean_hf_token()
    path = Path(path or os.environ.get("VOD_ARCHIVE_CONFIG", ROOT / "config.yaml"))
    with open(path) as f:
        cfg = yaml.safe_load(f)
    cfg["_root"] = str(path.resolve().parent)
    return merge_local(merge_private(cfg))


def merge_local(cfg: dict) -> dict:
    """Overlay config.local.yaml next to config.yaml, if present (not in git): settings for this one machine, such as
    a Reddit folder at a different path on the PC hub. Sections merge key by key, like the private overlay."""
    p = Path(cfg["_root"]) / "config.local.yaml"
    if not p.is_file():
        return cfg
    for key, value in (yaml.safe_load(p.read_text(encoding="utf-8")) or {}).items():
        cfg[key] = {**cfg[key], **value} if isinstance(value, dict) and isinstance(cfg.get(key), dict) else value
    return cfg


def merge_private(cfg: dict) -> dict:
    """Overlay <private_dir>/config.yaml (site-specific settings kept out of the public repo).
    Relative file settings in the overlay (optout_file) resolve against the private dir."""
    pdir = os.environ.get("VOD_ARCHIVE_PRIVATE_DIR") or cfg.get("private_dir")
    if not pdir:
        return cfg
    pdir = Path(pdir)
    if not pdir.is_absolute():
        pdir = Path(cfg["_root"]) / pdir
    overlay_path = pdir / "config.yaml"
    if not overlay_path.is_file():
        return cfg
    overlay = yaml.safe_load(overlay_path.read_text()) or {}
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(cfg.get(key), dict):   # sections merge key by key (paths, reel, backup)
            cfg[key] = {**cfg[key], **value}
        elif key == "optout_file" and not Path(value).is_absolute():
            cfg[key] = str(pdir / value)
        else:
            cfg[key] = value
    cfg["_private"] = str(pdir.resolve())
    return cfg


def P(cfg: dict, key: str) -> Path:
    """Resolve a configured path (paths.<key>) against the config's directory."""
    p = Path(cfg["paths"][key])
    return p if p.is_absolute() else Path(cfg["_root"]) / p


def drive_manifest(cfg: dict) -> Path:
    """logs/drive-moved.jsonl: one line per audio file moved to Google Drive or brought back (offload_audio.py)."""
    return P(cfg, "logs") / "drive-moved.jsonl"


def offloaded_audio(cfg: dict) -> set[str]:
    """VOD ids whose audio is on Google Drive instead of in data/audio: still held, so download.py must not fetch
    them again (Twitch deletes VODs after about 60 days; most could not be fetched anyway). The last line per id wins."""
    state = {}
    try:
        for line in drive_manifest(cfg).read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
                state[row["id"]] = row["action"]
            except (ValueError, KeyError, TypeError):
                continue
    except OSError:
        return set()
    return {vid for vid, action in state.items() if action == "moved"}


def try_lock(f) -> bool:
    """Non-blocking exclusive lock on an open file, on Linux and Windows. False when another process holds it.
    (Moved here from backup.py Nov 26 2026 so chatflags.py locks on Windows too.)"""
    try:
        import fcntl
    except ImportError:                       # Windows
        import msvcrt
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def replace_file(src: str | os.PathLike, dst: str | os.PathLike, wait_s: float = 60) -> None:
    """os.replace, retried while Windows refuses because a reader has dst open (Nov 26 2026: the site moved to the
    PC). The site opens public.db read-only for each request and closes it, and np.load closes vecs.npy, so a gap
    comes within milliseconds. On Linux the first try always works."""
    deadline = time.time() + wait_s
    while True:
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if time.time() > deadline:
                raise
            time.sleep(0.05)


def cfg_file(cfg: dict, name: str) -> Path:
    p = Path(cfg[name])
    return p if p.is_absolute() else Path(cfg["_root"]) / p


def make_dirs(cfg: dict) -> None:
    for key in ("audio", "chat", "transcripts", "muted", "index", "voices", "voiceprints", "logs", "qa", "reels"):
        P(cfg, key).mkdir(parents=True, exist_ok=True)


def get_logger(name: str, cfg: dict | None = None) -> logging.Logger:
    log = logging.getLogger(name)
    if not log.handlers:
        h = logging.StreamHandler(sys.stderr)
        h.setFormatter(logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
        log.addHandler(h)
        log.setLevel(logging.INFO)
        log.propagate = False
    return log


def log_failure(cfg: dict, video_id: str, step: str, error) -> None:
    """Append to logs/failed.tsv (id, step, error, timestamp). Never raises."""
    try:
        path = P(cfg, "logs") / "failed.tsv"
        path.parent.mkdir(parents=True, exist_ok=True)
        new = not path.exists()
        with open(path, "a", newline="") as f:
            w = csv.writer(f, delimiter="\t")
            if new:
                w.writerow(["id", "step", "error", "timestamp"])
            msg = " ".join(str(error).split())[:500]
            w.writerow([video_id, step, msg, time.strftime("%Y-%m-%dT%H:%M:%S%z")])
    except Exception:  # pragma: no cover
        pass


@contextmanager
def lock(cfg: dict, name: str):
    """Exclusive non-blocking lock; exits quietly if another run holds it."""
    path = P(cfg, "logs") / f"{name}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "w")
    try:
        if fcntl:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:  # BlockingIOError on Linux, PermissionError on Windows
        print(f"{name}: another run holds {path}; exiting", file=sys.stderr)
        sys.exit(0)
    try:
        yield
    finally:
        if fcntl:
            fcntl.flock(f, fcntl.LOCK_UN)
        else:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        f.close()


def connect_archive(cfg: dict, init: bool = True) -> sqlite3.Connection:
    P(cfg, "archive_db").parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(P(cfg, "archive_db"), timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=10000")
    # After a checkpoint resets the log, cut the file back to 256 MB. Without this a big backfill leaves the
    # -wal file at its peak size for good (it reached 12.3 GB on the server, Nov 29 2026).
    con.execute("PRAGMA journal_size_limit=268435456")
    if init:
        con.executescript(ARCHIVE_SCHEMA)
        con.commit()
    return con


def read_tsv(path: Path) -> list[dict]:
    if not Path(path).exists():
        return []
    with open(path, newline="") as f:
        return list(csv.DictReader(f, delimiter="\t"))


def write_tsv(path: Path, rows: list[dict], fields: list[str]) -> None:
    tmp = Path(str(path) + ".tmp")
    with open(tmp, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, delimiter="\t", extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    tmp.replace(path)


def fmt_ts(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def parse_ts(text: str) -> float:
    parts = [float(x) for x in str(text).split(":")]
    out = 0.0
    for p in parts:
        out = out * 60 + p
    return out


_PHRASE_NORM = re.compile(r"[^a-z0-9 ]")


def phrase_key(text: str) -> str:
    """Lowercase, punctuation and brackets removed, spaces collapsed: '[Music]' -> 'music', 'Thank you.' -> 'thank you'."""
    return " ".join(_PHRASE_NORM.sub(" ", (text or "").lower()).split())


def hallucinated(segments: list[dict], cfg: dict) -> set[int]:
    """Indexes of segments that are Whisper filler over music/silence: the whole text is a stock phrase (or has no
    letters or digits) and no other speech is within `hallucination_isolation_seconds`. Neighbouring filler doesn't
    count as speech, so a run of 'you' / 'Thank you.' / 'so' in a pre-stream screen goes as a whole."""
    phrases = {phrase_key(p) for p in cfg.get("hallucination_phrases") or []}
    gap = float(cfg.get("hallucination_isolation_seconds", 8))
    stock = [phrase_key(s.get("text")) in phrases or not phrase_key(s.get("text")) for s in segments]
    speech = sorted((s["start"], s["end"]) for s, k in zip(segments, stock) if not k)
    starts = [a for a, _ in speech]
    out = set()
    for i, (s, k) in enumerate(zip(segments, stock)):
        if not k:
            continue
        j = bisect.bisect_left(starts, s["start"])
        near = speech[max(j - 2, 0):j + 2]
        if all(max(a - s["end"], s["start"] - b) >= gap for a, b in near):
            out.add(i)
    return out


def spoken(segments: list[dict], cfg: dict) -> list[dict]:
    """Segments without Whisper filler (see hallucinated)."""
    drop = hallucinated(segments, cfg)
    return [s for i, s in enumerate(segments) if i not in drop]


def site_url(cfg: dict) -> str:
    """Base URL for links printed by the CLI tools."""
    d = cfg.get("site_domain") or "auto"
    return "http://localhost:8000/" if d == "auto" else f"https://{d}/"


def watch_link(video_id: str, t: float) -> str:
    return f"watch.html?v={video_id}&t={int(t)}"


class Anchors:
    """Piecewise chat<->transcript clock mapping for one video.

    chat_t = transcript_t + offset, using the latest anchor with transcript_t <= t.
    With no anchors the two clocks are treated as identical.
    """

    def __init__(self, rows):
        rows = sorted((float(t), float(o)) for t, o in rows)
        self.ts = [r[0] for r in rows]
        self.offs = [r[1] for r in rows]
        # chat-clock start of each anchor segment
        self.cstarts = [t + o for t, o in rows]

    @classmethod
    def load(cls, con: sqlite3.Connection, video_id: str) -> "Anchors":
        return cls(con.execute(
            "SELECT transcript_t, offset FROM chat_anchors WHERE video_id=? ORDER BY transcript_t",
            (video_id,)).fetchall())

    def to_chat(self, t: float) -> float:
        if not self.ts:
            return t
        i = max(bisect.bisect_right(self.ts, t) - 1, 0)
        return t + self.offs[i]

    def to_transcript(self, c: float):
        """Chat-clock time -> transcript time, or None if it falls in a cut (not in the audio)."""
        if not self.ts:
            return c
        # segments are ordered on both clocks unless offsets decrease sharply; scan from the end
        for i in range(len(self.ts) - 1, -1, -1):
            t = c - self.offs[i]
            lo = self.ts[i] if i > 0 else float("-inf")
            hi = self.ts[i + 1] if i + 1 < len(self.ts) else float("inf")
            if lo <= t < hi:
                return t
        return None

    def chat_ranges(self, start: float, end: float) -> list[tuple[float, float, float]]:
        """Transcript range -> list of (chat_lo, chat_hi, offset) pieces covering it."""
        if not self.ts:
            return [(start, end, 0.0)]
        out = []
        for i in range(len(self.ts)):
            lo = self.ts[i] if i > 0 else float("-inf")
            hi = self.ts[i + 1] if i + 1 < len(self.ts) else float("inf")
            a, b = max(start, lo), min(end, hi)
            if a < b:
                out.append((a + self.offs[i], b + self.offs[i], self.offs[i]))
        return out


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Project housekeeping")
    ap.add_argument("--make-dirs", action="store_true")
    ap.add_argument("--init-db", action="store_true")
    a = ap.parse_args()
    cfg = load_config()
    if a.make_dirs:
        make_dirs(cfg)
        print("directories created")
    if a.init_db:
        connect_archive(cfg).close()
        print("archive.db initialised")
