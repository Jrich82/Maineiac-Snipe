<#
.SYNOPSIS
    Register (or remove) a Windows Scheduled Task that starts the bot at logon.

.DESCRIPTION
    The recommended way to run this bot is paper mode with AUTO_SNIPE=false for
    two to four weeks while the journal collects launches. That only works if it
    is actually running for those weeks, and a terminal window does not survive
    a reboot, a Windows update, or an accidental close. Collection then stops
    silently until someone notices.

    This registers a per-user task that starts the API at logon and restarts it
    if it exits. It runs `maineiac api`, not `maineiac start`: no dashboard and
    no browser, because an unattended collector should not open windows. Open
    the dashboard yourself with `maineiac dashboard` whenever you want to look.

    stdout and stderr go to <data dir>\bot.log so a crash leaves evidence. The
    journal itself is in SQLite and is unaffected either way.

    This does NOT change any security setting and does NOT need elevation: it
    is an ordinary per-user task, visible and removable in Task Scheduler.

.PARAMETER Uninstall
    Remove the task instead of creating it.

.PARAMETER TaskName
    Task name. Defaults to MaineiacSnipe.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\install_task.ps1
    powershell -ExecutionPolicy Bypass -File scripts\install_task.ps1 -Uninstall
#>

[CmdletBinding()]
param(
    [switch]$Uninstall,
    [string]$TaskName = 'MaineiacSnipe'
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot

if ($Uninstall) {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "Removed scheduled task '$TaskName'."
    } else {
        Write-Host "No scheduled task named '$TaskName' — nothing to do."
    }
    return
}

# Prefer the venv, same rule the launchers use.
$python = Join-Path $repo '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $cmd) { throw "No .venv and no python on PATH. Create a venv first: py -3.13 -m venv .venv" }
    $python = $cmd.Source
    Write-Warning "No .venv found; the task will use $python. If its packages are missing the task will fail at startup."
}

# Log next to the database, wherever DATA_DIR points it.
$dataDir = & $python -c "import sys; sys.path.insert(0, r'$repo'); from bot.database import DB_DIR; print(DB_DIR)"
if (-not $dataDir) { throw "Could not resolve the data directory. Run 'maineiac doctor' first." }
New-Item -ItemType Directory -Force -Path $dataDir | Out-Null
$logFile = Join-Path $dataDir 'bot.log'

# cmd.exe wraps it so the redirect happens; UTF-8 so the log is not mangled.
$inner = "`"$python`" -m bot.cli api >> `"$logFile`" 2>&1"
$action = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument "/c $inner" -WorkingDirectory $repo

$trigger  = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit (New-TimeSpan -Seconds 0) -Hidden
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
}

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Settings $settings -Principal $principal `
    -Description 'Maineiac-Snipe: start the bot API at logon so the paper run survives reboots.' | Out-Null

Write-Host "Registered scheduled task '$TaskName'."
Write-Host "  python  : $python"
Write-Host "  workdir : $repo"
Write-Host "  log     : $logFile"
Write-Host ""
Write-Host "Start it now without waiting for a logon:"
Write-Host "  Start-ScheduledTask -TaskName $TaskName"
Write-Host "Check it is collecting:"
Write-Host "  maineiac status        (read the Health line)"
Write-Host "Remove it:"
Write-Host "  powershell -ExecutionPolicy Bypass -File scripts\install_task.ps1 -Uninstall"
