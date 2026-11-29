# The GPU PC's weekly yt-dlp update task (2026-11-28; win/ytdlp_update.py). The server needs no task: its hourly
# `hub.py run` does the update before the downloads when it is due.
#
#   powershell -File win\ytdlp_task.ps1 -Venv C:\path\to\vod-archive\.venv -Url https://www.youtube.com/watch?v=ID
#
# "VOD yt-dlp update": daily at 18:30 (outside the 00:00-06:00 transcription window), while the owner is logged in,
# like the PC's other tasks. The script does nothing unless the last update is a week old, and skips while
# transcription is running, so in effect it updates once a week. -Url: a video the smoke test reads (-J, no download).
param([Parameter(Mandatory = $true)][string]$Venv, [string[]]$Url = @(), [string]$At = "18:30")
$ErrorActionPreference = "Stop"
. "$PSScriptRoot\tasklib.ps1"
$Hub = Split-Path -Parent $PSScriptRoot
$argv = @("$Hub\.venv\Scripts\python.exe", "win\ytdlp_update.py", "--venv", $Venv)
foreach ($u in $Url) { $argv += @("--url", $u) }
Register-Job "VOD yt-dlp update" $argv $Hub @(New-ScheduledTaskTrigger -Daily -At $At) -Priority 7 -LimitHours 1
