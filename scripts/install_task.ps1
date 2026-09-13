<#
.SYNOPSIS
    Register (or remove) the Windows Scheduled Tasks that keep the bot running:
    the bot itself, a health probe, and a nightly backup.

.DESCRIPTION
    The recommended way to run this bot is paper mode with AUTO_SNIPE=false for
    two to four weeks while the journal collects launches. That only works if it
    is actually running for those weeks, and a terminal window does not survive
    a reboot, a Windows update, or an accidental close. Collection then stops
    silently until someone notices.

    This registers a per-user task that starts the API at boot -- before anyone
    logs in -- and restarts it if it exits. It runs `maineiac api`, not
    `maineiac start`: no dashboard and no browser, because an unattended
    collector should not open windows. Open the dashboard yourself with
    `maineiac dashboard` whenever you want to look.

    stdout and stderr go to <data dir>\bot.log so a crash leaves evidence. The
    journal itself is in SQLite and is unaffected either way. The launcher
    restarts python 30 seconds after it exits (Task Scheduler's own restart
    setting only covers a task that fails to launch, not a program that exits)
    and rotates bot.log once it passes 20 MB.

    Two more tasks ride along, same principal:
      <TaskName>Probe   every 5 minutes: scripts/probe_health.py asks /health and
                        pings HEALTHCHECK_PING_URL while it is ok - the check
                        that still works when the bot is dead or hung.
      <TaskName>Backup  nightly at 03:30: scripts/backup_db.py copies the journal
                        with SQLite's backup API, verifies it, keeps 7 daily
                        and 4 weekly copies beside the data dir.

    The tasks run as you under S4U (no stored password) so they start with
    nobody logged on. Writing that principal needs an elevated shell: run this
    from an Administrator PowerShell.

.PARAMETER Uninstall
    Remove the tasks instead of creating them.

.PARAMETER TaskName
    Bot task name; the others derive from it. Defaults to MaineiacSnipe.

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
$probeName = "${TaskName}Probe"
$backupName = "${TaskName}Backup"

if ($Uninstall) {
    foreach ($t in @($probeName, $backupName)) {
        if (Get-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName $t -Confirm:$false
            Write-Host "Removed scheduled task '$t'."
        }
    }
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "Removed scheduled task '$TaskName'."
        $env:PYTHONPATH = $repo
        $py = Join-Path $repo '.venv\Scripts\python.exe'
        if (Test-Path $py) {
            Push-Location $repo
            try { $dd = & $py -c 'import bot.config; from bot.database import DB_DIR; print(DB_DIR)' }
            finally { Pop-Location }
            $rb = Join-Path "$dd".Trim() 'run-bot.cmd'
            if (Test-Path $rb) { Remove-Item $rb -Force; Write-Host "Removed $rb." }
        }
    } else {
        Write-Host "No scheduled task named '$TaskName' - nothing to do."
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
#
# Single-quoted so PowerShell passes the Python verbatim; a double-quoted string
# here is parsed as PowerShell and chokes on the semicolons and parentheses.
# bot.config is imported first because it is what calls load_dotenv() - importing
# bot.database alone would miss a DATA_DIR set in .env and log to the wrong place.
$env:PYTHONPATH = $repo
# From the repo: `python -c` looks for .env in the current directory, and an
# elevated shell starts in system32, which put the log and launcher under
# <repo>\data instead of DATA_DIR.
Push-Location $repo
try { $dataDir = & $python -c 'import bot.config; from bot.database import DB_DIR; print(DB_DIR)' }
finally { Pop-Location }
if (-not $dataDir) { throw "Could not resolve the data directory. Run 'maineiac doctor' first." }
$dataDir = "$dataDir".Trim()
New-Item -ItemType Directory -Force -Path $dataDir | Out-Null
$logFile = Join-Path $dataDir 'bot.log'

# A generated wrapper, not an inline `cmd /c "..."` command line.
#
# Task Scheduler hands the argument string to cmd.exe, and cmd's /c quoting
# rules mangle a command that both starts with a quoted path and contains more
# quotes: it drops the command and opens an interactive shell instead, which
# the task then reports as a plain exit code 1 with no log to explain it.
# Putting the whole thing in a .cmd file means there is no argument quoting to
# get wrong -- the task just runs one file with no arguments.
#
# The loop is the crash recovery: python exiting for any reason starts it again
# 30 seconds later. bot.log is rotated to bot.log.1 at each start once it is
# past 20 MB - the only moment the file is not held open by a running process.
$runner = Join-Path $dataDir 'run-bot.cmd'
$runnerBody = @(
    '@echo off'
    'REM Generated by scripts/install_task.ps1. Edit that, not this.'
    "cd /d `"$repo`""
    ':run'
    "for %%F in (`"$logFile`") do if %%~zF GTR 20000000 move /y `"$logFile`" `"$logFile.1`" >nul"
    "`"$python`" -m bot.cli api >> `"$logFile`" 2>&1"
    'timeout /t 30 /nobreak >nul'
    'goto run'
) -join "`r`n"
Set-Content -Path $runner -Value $runnerBody -Encoding Ascii

$action = New-ScheduledTaskAction -Execute $runner -WorkingDirectory $repo

# Two triggers. A logon trigger alone does not survive a reboot: the task sits
# waiting for someone to log in, and collection stays dark until they do. The
# startup trigger closes that hole; the logon trigger stays as a fallback for a
# task registered mid-session. MultipleInstances=IgnoreNew means the second one
# cannot start a duplicate collector.
$atStartup = New-ScheduledTaskTrigger -AtStartup
$atStartup.Delay = 'PT1M'   # give networking a minute before the first RPC call
$atLogon   = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$trigger   = @($atStartup, $atLogon)

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit (New-TimeSpan -Seconds 0) -Hidden

# S4U, not Interactive: the task has to start with nobody logged on. S4U runs as
# this user without storing a password. Local access is what the collector needs
# -- the venv, the repo, and the SQLite journal under the user profile -- plus
# outbound network, which needs no user credentials. It does require the account
# to hold the "Log on as a batch job" right, which local admins have by default.
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType S4U -RunLevel Limited

if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
}

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Settings $settings -Principal $principal `
    -Description 'Maineiac-Snipe: start the bot API at boot so the paper run survives reboots.' | Out-Null

# The probe and the backup: short scripts, no console window (pythonw), same
# principal so they run with nobody logged on. They write their own logs.
$pythonw = Join-Path (Split-Path -Parent $python) 'pythonw.exe'
if (-not (Test-Path $pythonw)) { $pythonw = $python }
$opsSettings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -Hidden

$probeTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Date `
    -RepetitionInterval (New-TimeSpan -Minutes 5) -RepetitionDuration (New-TimeSpan -Days 3650)
$probeAction = New-ScheduledTaskAction -Execute $pythonw -Argument 'scripts\probe_health.py' -WorkingDirectory $repo
foreach ($t in @($probeName, $backupName)) {
    if (Get-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue) { Unregister-ScheduledTask -TaskName $t -Confirm:$false }
}
Register-ScheduledTask -TaskName $probeName -Action $probeAction -Trigger $probeTrigger `
    -Settings $opsSettings -Principal $principal `
    -Description 'Maineiac-Snipe: ask /health every 5 minutes and ping the dead-man switch while it is ok.' | Out-Null

$backupTrigger = New-ScheduledTaskTrigger -Daily -At 3:30am
$backupAction = New-ScheduledTaskAction -Execute $pythonw -Argument 'scripts\backup_db.py' -WorkingDirectory $repo
Register-ScheduledTask -TaskName $backupName -Action $backupAction -Trigger $backupTrigger `
    -Settings $opsSettings -Principal $principal `
    -Description 'Maineiac-Snipe: nightly verified copy of the journal, 7 daily + 4 weekly kept.' | Out-Null

Write-Host "Registered scheduled tasks '$TaskName', '$probeName', '$backupName'."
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
