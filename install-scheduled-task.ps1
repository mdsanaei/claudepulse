# Registers (or, with -Remove, deletes) the Windows scheduled tasks: one keeps
# the usage archive and this week's report up to date without anyone running it,
# one starts the local report viewer (http://127.0.0.1:8765/) at logon, and, once
# this system is connected to the central report (data\central.json, made by
# `python central_sync.py --setup URL KEY`), one sends its usage there every 5 minutes.
#
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\install-scheduled-task.ps1
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\install-scheduled-task.ps1 -Remove
#
# The task runs every hour while the user is logged on (desktop alerts need the
# user's session), once more on Tuesday at 17:15 just before the weekly reset,
# and catches up after the machine wakes if a run was missed. It uses
# pythonw.exe so no console window flashes up.

param(
    [switch]$Remove
)

$ErrorActionPreference = "Stop"

$TaskName = "ClaudePulse"
$ViewerTaskName = "ClaudePulse Viewer"
$SyncTaskName = "ClaudePulse Sync"
# Earlier names of the tasks (Claude Code Weekly Usage Report until 2026-10-06, Claude Usage Radar until 2026-10-23); removed when found.
$OldTaskNames = @("Claude Code Weekly Usage Report", "Claude Code Usage Report Viewer", "Claude Usage Radar", "Claude Usage Radar Viewer", "Claude Usage Radar Sync")

if ($Remove) {
    foreach ($Name in @($TaskName, $ViewerTaskName, $SyncTaskName) + $OldTaskNames) {
        if (Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue) {
            Stop-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue
            Unregister-ScheduledTask -TaskName $Name -Confirm:$false
            Write-Host "Removed scheduled task '$Name'."
        }
    }
    exit 0
}

foreach ($Name in $OldTaskNames) {
    if (Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $Name -Confirm:$false
        Write-Host "Removed the old scheduled task '$Name'."
    }
}

$ScriptDirectory = Split-Path -Parent $MyInvocation.MyCommand.Path
$ReportScript = Join-Path $ScriptDirectory "claudepulse.py"
$ViewerScript = Join-Path $ScriptDirectory "report_server.py"
$SyncScript = Join-Path $ScriptDirectory "central_sync.py"
$CentralConfig = Join-Path $ScriptDirectory "data\central.json"

$PythonW = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source

if (-not $PythonW) {
    $PythonW = Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\pythonw.exe"
}

if (-not (Test-Path -LiteralPath $PythonW)) {
    throw "pythonw.exe was not found; install Python 3.12 or edit this script."
}

if (-not (Test-Path -LiteralPath $ReportScript)) {
    throw "Report script not found: $ReportScript"
}

$Action = New-ScheduledTaskAction `
    -Execute $PythonW `
    -Argument "`"$ReportScript`" --quiet" `
    -WorkingDirectory $ScriptDirectory

$Hourly = New-ScheduledTaskTrigger `
    -Once `
    -At (Get-Date).Date.AddHours((Get-Date).Hour + 1) `
    -RepetitionInterval (New-TimeSpan -Hours 1)

$BeforeReset = New-ScheduledTaskTrigger `
    -Weekly `
    -DaysOfWeek Tuesday `
    -At "17:15"

$Settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 15) `
    -MultipleInstances IgnoreNew

$Principal = New-ScheduledTaskPrincipal `
    -UserId "$env:USERDOMAIN\$env:USERNAME" `
    -LogonType Interactive `
    -RunLevel Limited

Register-ScheduledTask `
    -TaskName $TaskName `
    -Description "Updates the Claude Code usage archive and this week's report; warns when the weekly limit runs high. Source: $ScriptDirectory" `
    -Action $Action `
    -Trigger @($Hourly, $BeforeReset) `
    -Settings $Settings `
    -Principal $Principal `
    -Force | Out-Null

Write-Host "Registered scheduled task '$TaskName': hourly, plus Tuesday 17:15."

# The viewer: started at logon, kept running, restarted if it stops. It listens on 127.0.0.1 only.
$ViewerAction = New-ScheduledTaskAction `
    -Execute $PythonW `
    -Argument "`"$ViewerScript`"" `
    -WorkingDirectory $ScriptDirectory

$AtLogon = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"

$ViewerSettings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Seconds 0) `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask `
    -TaskName $ViewerTaskName `
    -Description "Local Claude Code usage report viewer at http://127.0.0.1:8765/ (this computer only). Source: $ScriptDirectory" `
    -Action $ViewerAction `
    -Trigger $AtLogon `
    -Settings $ViewerSettings `
    -Principal $Principal `
    -Force | Out-Null

Start-ScheduledTask -TaskName $ViewerTaskName
Write-Host "Registered and started scheduled task '$ViewerTaskName': at logon. Open http://127.0.0.1:8765/"
Write-Host "Remove it with: powershell -NoProfile -ExecutionPolicy Bypass -File `"$($MyInvocation.MyCommand.Path)`" -Remove"

# Sending to the central report: only on a system that has been connected to it.
if (Test-Path -LiteralPath $CentralConfig) {
    $SyncAction = New-ScheduledTaskAction `
        -Execute $PythonW `
        -Argument "`"$SyncScript`" --quiet" `
        -WorkingDirectory $ScriptDirectory

    $Every5 = New-ScheduledTaskTrigger `
        -Once `
        -At (Get-Date).AddMinutes(1) `
        -RepetitionInterval (New-TimeSpan -Minutes 5)

    $SyncSettings = New-ScheduledTaskSettingsSet `
        -StartWhenAvailable `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit (New-TimeSpan -Minutes 10) `
        -MultipleInstances IgnoreNew

    Register-ScheduledTask `
        -TaskName $SyncTaskName `
        -Description "Sends this system's Claude Code usage (no project names, paths or titles) to the central report. Source: $ScriptDirectory" `
        -Action $SyncAction `
        -Trigger $Every5 `
        -Settings $SyncSettings `
        -Principal $Principal `
        -Force | Out-Null

    Write-Host "Registered scheduled task '$SyncTaskName': every 5 minutes."
} elseif (Get-ScheduledTask -TaskName $SyncTaskName -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $SyncTaskName -Confirm:$false
    Write-Host "Removed scheduled task '$SyncTaskName': this system is not connected to a central report."
}
