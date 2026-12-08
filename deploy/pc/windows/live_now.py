"""One-off: run the live draft now, ignoring heavy-job markers (owner override, 2026-12-07 ~20:45: "so are you
transcribing now? do so"). Same as `live_pc.py run` otherwise: follows the stream to its end, then the hand-off.
Its marker in heavy_jobs carries the note "owner override".
Start it detached from C:\Users\carri\vod-archive:  .venv\Scripts\python.exe win\live_now.py
While it runs, disable the "VOD live" task (two followers on one stream would collide) and re-enable it after."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import live_pc as L  # noqa: E402

L.heavy_job = lambda: None
L.OVERRIDE_NOTE = "owner override"
L.say("owner override: running now and ignoring heavy-job markers (live_now.py)")
sys.exit(L.run())
