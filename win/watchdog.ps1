# The job watchdog's two scheduled tasks (2026-11-28; win/runguard.py, win/half-runs.md).
#
#   powershell -File win\watchdog.ps1 -Server            the server: run whether anyone is logged in or not (S4U)
#   powershell -File win\watchdog.ps1 -Mirror server     the PC: while logged in; copy its NOW.md / HALF-RUNS.md to
#                                                        the server's job-status\pc\ after each pass (ssh alias)
#   powershell -File win\watchdog.ps1 -Disable           switch both off here
#
#   "Job watchdog"           runguard.py watch every 15 minutes (at :03, :18, :33, :48) and 2 minutes after boot
#                            (desktop: after logon): finds half runs, logs them, resumes the resumable ones
#   "Job shutdown snapshot"  runguard.py notice --from-event when Windows logs a planned shutdown or restart (System
#                            log, User32, Event ID 1074; Windows Update restarts too): a status snapshot of every
#                            running job. Best effort: Windows may end it before it finishes; the manual
#                            `runguard.py notice` before a planned restart is the reliable path.
param([switch]$Server, [switch]$Disable, [string]$Mirror = "")
$ErrorActionPreference = "Stop"
. "$PSScriptRoot\tasklib.ps1"
$Hub = Split-Path -Parent $PSScriptRoot
$Py = "$Hub\.venv\Scripts\python.exe"
$Names = @("Job watchdog", "Job shutdown snapshot")

if ($Disable) {
  foreach ($n in $Names) {
    if (Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue) { Disable-ScheduledTask -TaskName $n | Out-Null; "disabled: $n" }
  }
  return
}

$u = (whoami)
function New-Action([string[]]$Argv) {
  if ($Server) {
    New-ScheduledTaskAction -Execute $Py -Argument (($Argv | % { Quote $_ }) -join " ") -WorkingDirectory $Hub
  } else {
    New-ScheduledTaskAction -Execute "C:\Windows\System32\conhost.exe" -Argument ("--headless " + ((@($Py) + $Argv | % { Quote $_ }) -join " ")) -WorkingDirectory $Hub
  }
}
$p = if ($Server) { New-ScheduledTaskPrincipal -UserId $u -LogonType S4U -RunLevel Highest }
     else { New-ScheduledTaskPrincipal -UserId $u -LogonType Interactive -RunLevel Limited }

# 1. the watchdog pass
$watch = @("win\runguard.py", "watch")
if ($Mirror) { $watch += @("--mirror", $Mirror, "--mirror-name", "pc") }
$boot = if ($Server) { New-ScheduledTaskTrigger -AtStartup } else { New-ScheduledTaskTrigger -AtLogOn -User $u }
$boot.Delay = "PT2M"
$t = @((Every-Minutes 15 3), $boot)
$s = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -MultipleInstances IgnoreNew `
      -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -Priority 6
Register-ScheduledTask -TaskName "Job watchdog" -Action (New-Action $watch) -Trigger $t -Settings $s -Principal $p -Force | Out-Null
"registered: Job watchdog (every 15 min and at " + $(if ($Server) { "boot" } else { "logon" }) + ")"

# 2. the snapshot when Windows starts a planned shutdown or restart
$cls = Get-CimClass -ClassName MSFT_TaskEventTrigger -Namespace Root/Microsoft/Windows/TaskScheduler
$ev = New-CimInstance -CimClass $cls -ClientOnly
$ev.Enabled = $true
$ev.Subscription = '<QueryList><Query Id="0" Path="System"><Select Path="System">*[System[Provider[@Name=''User32''] and EventID=1074]]</Select></Query></QueryList>'
$s2 = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -MultipleInstances IgnoreNew `
       -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Priority 4
Register-ScheduledTask -TaskName "Job shutdown snapshot" -Action (New-Action @("win\runguard.py", "notice", "--from-event", "--hold", "30")) `
  -Trigger $ev -Settings $s2 -Principal $p -Force | Out-Null
"registered: Job shutdown snapshot (Event 1074)"
