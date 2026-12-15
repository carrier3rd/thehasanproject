# Transcription on the Windows PC

Since 2026-11-14 the PC's RTX 4050 transcribes natively on Windows (it ran in WSL before; WSL's VM kept memory
tight on the 15 GB machine). The laptop still does everything else.

`runner.py` replaces the old bash scripts (pc_backfill2.sh, older_transcribe.sh, gpu_thermostat.sh, live.sh,
night_runner.sh, run_now.sh):

- **backfill:** VODs on the laptop with no transcript, newest first; copies audio down with scp, runs
  `pipeline/process.py`, copies the transcript, embeddings and `process_times.tsv` line back (never overwrites).
- **older queue:** the newest 181 no-caption YouTube re-uploads in `older/sync.jsonl` (the owner's approved number):
  audio only, transcripts stay in `older/transcripts/`. After 3 failed downloads in a row (YouTube's bot check) it
  waits 3 h, slows down, and retries the failures once at the end.
- **older handoff (2026-11-29):** each finished older transcript goes to the hub on its own (`older_handoff.py`, called
  after every older transcript and when the queue starts): info/meta (YouTube embed, the stream's date, source label
  "YouTube re-upload"), the transcript and, only for a clean caption sync (`sync.jsonl` status ok, no
  trim_suspect_hours), chat from the cached public day logs. The hub's `pipeline/older_intake.py` checks sha256,
  refuses streams it has from Twitch, never overwrites. Placeholders ("NO STREAM TODAY") are skipped. State:
  `older/handoff.json`, log `logs/older-handoff.log`; `older_handoff.py status` / `run [--dry-run]` by hand. Needs
  `older_export.py` + `older_sync.py` (deploy/pc/) next to it or in `older/`.
- **older chat (2026-11-29, `older_chat.py`, task "VOD older chat" 07:15 + 14:15, limit 4 h):** the no-caption older
  streams get chat after all. For each Whisper transcript whose caption sync is `no_captions`: the two UTC day logs
  from logs.zonian.dev / logs.ivr.fi (one request per 20 s, backs off, `older/chat/`), then the Whisper-word alignment
  (`older_sync.sync_whisper_one`: the caption vote with the transcript's words, lag 12.3 s, threshold 20, per-hour
  trim check) -> `older/sync_whisper.jsonl`. Streams that fit (ok, no trimmed hours) and are in the hub get a chat
  bundle (`older_handoff.py chat`): `<id>.sync.json` (start, anchors) + `<id>.jsonl.gz` into the hub's `data/chat/`.
  Never 00:00-06:00, stops itself at 23:30; ledger job `pc-older-chat`; progress `older/chat_status.json`;
  `older_chat.py status`. Validation: `deploy/pc/sync_validate_whisper.py`.
- **thermostat:** suspends transcription at 85 °C, resumes at 78 °C (`HOT`/`COOL` env vars).
- **status:** one line every ~2 min in `logs/live-status.log`; `runner.py status` prints one now.

```
.venv\Scripts\python.exe deploy\pc\windows\runner.py run --until 06:00   # both queues, stop at 6 AM
.venv\Scripts\python.exe deploy\pc\windows\runner.py status
.venv\Scripts\python.exe deploy\pc\windows\runner.py stop
```

## Setup on a new PC

1. Python 3.12 (`winget install Python.Python.3.12 --scope user`), FFmpeg (`winget install Gyan.FFmpeg.Shared`), Deno
   for yt-dlp (`winget install DenoLand.Deno`). The runner finds winget's per-user FFmpeg and Deno itself.
2. `powershell -ExecutionPolicy Bypass -File deploy\pc\windows\setup.ps1`: builds `.venv` with CUDA 12.8 torch and
   the same package versions as before (`constraints.txt`), and checks the GPU.
3. Put `.env` (`HF_TOKEN=...`) and `private/config.yaml` (compute_type int8_float16, batch_size 4 for 6 GB VRAM)
   in the project folder; add an ssh alias `laptop` with a key the laptop accepts.
4. `.venv\Scripts\python.exe deploy\pc\windows\prefetch.py` downloads the models (~3 GB).
5. Scheduled tasks (current user, "run only when logged on", no admin), action
   `conhost.exe --headless <project>\.venv\Scripts\python.exe <runner.py> run --until 06:00`, start in the project
   folder, no time limit, allowed on battery: "VOD night transcription" daily at 00:00, and "VOD transcription run
   now" with no trigger for daytime runs. The runner holds a lock, so a second start exits.
   "VOD after-stream" (2026-12-04): same action with `runner.py after`, daily 00:10 repeating every 15 min for 24 h (moved from 00:05 on 2026-12-14: at :05/:20/:35/:50 it kept hitting the live draft's pieces, which hold runner.lock, and a check never waits),
   limit 3 h, priority 9. Each check is one ~2 s ssh call; a finished stream with no transcript is transcribed at
   once and the hub's "VOD hub publish" task is started, so it is on the site ~1 h after the stream ends instead of
   the next day. The night run waits for a running after-stream check instead of skipping the night.
   "VOD live" (2026-12-04): `conhost.exe --headless <project>\.venv\Scripts\python.exe win\live_pc.py run`, daily
   00:02 repeating every 15 min for 24 h, IgnoreNew, limit 23 h, priority 9. Not live: exits in seconds. Live: stays
   running and every 15 min transcribes the newest piece of the in-progress Twitch VOD (audio only, no ads) and puts
   the draft on the site's Live page (hub `features/live.json`). See the docstring of `live_pc.py`;
   `live_pc.py test <vod> --pieces 2` is a dry run on a finished VOD that touches nothing on the hub.
   "VOD older chat": `. win\tasklib.ps1` (hub repo), then `Register-Job -Name "VOD older chat" -Argv @("<project>\.venv\Scripts\python.exe",
   "win\older_chat.py", "run") -WorkDir <project> -Triggers @((New-ScheduledTaskTrigger -Daily -At 07:15),
   (New-ScheduledTaskTrigger -Daily -At 14:15)) -Priority 7 -LimitHours 4` (registered 2026-11-29).
