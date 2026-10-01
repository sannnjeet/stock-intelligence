<#
.SYNOPSIS
    Install new code from Git - tested first, rolled back if it fails to start.

.DESCRIPTION
    Run by the StockIntelligence-Update scheduled task every few minutes (see
    install.ps1); safe to run by hand too. When the Git branch has new
    commits it:

      1. refuses if files on the server were edited by hand (changes belong in
         the repository), or if the server's history has diverged;
      2. checks the new version out into a separate folder and runs the full
         test suite there - the live copy is untouched until they pass;
      3. stops the dashboard (with the code that started it) and backs up the
         database (schema changes are forward-only);
      4. switches the live copy to the new version and starts the service;
      5. waits for the dashboard to answer. If it does not within three
         minutes, rolls back to the previous version, restarts that, and does
         not try the broken version again until a newer commit arrives.

    It also restarts the dashboard if it has stopped: Task Scheduler does not
    always restart a program that exits with an error. Disable the
    StockIntelligence task to keep the dashboard stopped (updates pause too).

    Changes are written to data\logs\deploy.log, and the result of the latest
    check to data\logs\update-last-check.txt. With nothing new it exits
    quietly.

.PARAMETER Branch
    Git branch to follow. Default main.

.PARAMETER Port
    Port the dashboard listens on. Default 8000.

.PARAMETER SkipTests
    Deploy without running the tests first. Not recommended.

.PARAMETER UserMode
    For a copy set up without administrator rights (deploy\windows\user):
    the dashboard is started directly instead of through Task Scheduler,
    and the keeper (keeper.ps1), which runs this script, restarts it if it
    stops.
#>
[CmdletBinding()]
param(
    [string]$Branch = "main",
    [int]$Port = 8000,
    [switch]$SkipTests,
    [string]$TaskName = "StockIntelligence",
    [switch]$UserMode
)

$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
Set-Location $Root
$Py = Join-Path $Root ".venv\Scripts\python.exe"
$LogDir = Join-Path $Root "data\logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$LogFile = Join-Path $LogDir "deploy.log"
$StateFile = Join-Path $LogDir "deploy-state.json"
$CheckFile = Join-Path $LogDir "update-last-check.txt"
$SafeDir = $Root -replace "\\", "/"
# The test copy, pytest's folders and pip's downloads stay on this folder's
# drive: the system drive may be small, or full.
$TempDir = Join-Path $Root "data\tmp"
New-Item -ItemType Directory -Force -Path $TempDir | Out-Null
$env:TEMP = $TempDir
$env:TMP = $TempDir
$env:PIP_CACHE_DIR = Join-Path $TempDir "pip-cache"

function Log([string]$message) {
    $line = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $message"
    Add-Content -Path $LogFile -Value $line -Encoding UTF8
    Write-Host $line
}

function Note-Check([string]$result) {
    Set-Content -Path $CheckFile -Value "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $result" -Encoding UTF8
}

# A problem that stops this check. Logged once, not every few minutes while it
# lasts; the latest check always shows it.
function Stop-WithProblem([string]$message) {
    $previous = ""
    if (Test-Path $CheckFile) { $previous = [string](Get-Content $CheckFile -Raw) }
    if (-not $previous.Contains($message)) { Log $message }
    Note-Check $message
    exit 1
}

trap { Stop-WithProblem "update check failed: $_" }

# The SYSTEM account needs git on the machine-wide PATH (Git for Windows puts
# it there by default).
$GitExe = (Get-Command git -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1).Source
if (-not $GitExe) { Stop-WithProblem "update check failed: git was not found on the system PATH. Install Git for Windows for all users." }

# git writes progress to stderr; under "Stop" PowerShell 5.1 would treat that
# as a failure, so only the exit code decides here. safe.directory lets the
# SYSTEM account use a clone that an administrator owns.
function Invoke-Git {
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $out = @(& $GitExe -c "safe.directory=$SafeDir" -C $Root @args 2>&1 | ForEach-Object { "$_" } |
            Where-Object { $_ -and $_ -ne "System.Management.Automation.RemoteException" })
        $code = $LASTEXITCODE
    }
    finally { $ErrorActionPreference = $previous }
    if ($code -ne 0) {
        # git's own error lines, not the usage text that can follow them
        $why = @($out | Where-Object { $_ -match "^(error|fatal|ERROR):" })
        if (-not $why) { $why = $out | Select-Object -First 2 }
        throw "git $($args -join ' ') failed: $(($why | Select-Object -First 3) -join ' ')"
    }
    return ($out -join "`n").Trim()
}

function Get-State {
    if (Test-Path $StateFile) { try { return Get-Content $StateFile -Raw | ConvertFrom-Json } catch { } }
    return [pscustomobject]@{ skip = ""; reason = "" }
}

function Set-Skip([string]$commit, [string]$why) {
    [pscustomobject]@{ skip = $commit; reason = $why; at = (Get-Date -Format s) } |
        ConvertTo-Json | Set-Content -Path $StateFile -Encoding UTF8
}

function Test-Healthy {
    try { return (Invoke-WebRequest "http://127.0.0.1:$Port/healthz" -UseBasicParsing -TimeoutSec 3).StatusCode -eq 200 }
    catch { return $false }
}

function Wait-Healthy([int]$seconds) {
    $deadline = (Get-Date).AddSeconds($seconds)
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Seconds 3
        if (Test-Healthy) { return $true }
    }
    return $false
}

function Stop-Dashboard([int]$wait) {
    & $Py run.py --stop --stop-wait $wait | Out-Null
}

function Start-Dashboard {
    if ($UserMode) {
        Start-Process -FilePath $Py -ArgumentList "run.py", "--no-browser" -WorkingDirectory $Root -WindowStyle Hidden | Out-Null
    }
    else {
        Start-ScheduledTask -TaskName $TaskName
    }
}

# Starts the dashboard if its task is idle and nothing answers.
function Start-IfStopped {
    if ($UserMode) { return }   # the keeper does this
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if (-not $task -or "$($task.State)" -ne "Ready") { return }   # not installed, disabled, or running
    if (Test-Healthy) { return }                                  # started by hand, outside the task
    Log "the dashboard was not running - starting it. Why it stopped: data\logs\stock_intelligence.log"
    Start-ScheduledTask -TaskName $TaskName
}

function Install-Requirements([string]$folder) {
    & $Py -m pip install --quiet -r (Join-Path $folder "requirements.txt")
    if ($LASTEXITCODE) { throw "pip install failed" }
}

$service = if ($UserMode) { $null } else { Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue }
if ($service -and "$($service.State)" -eq "Disabled") {
    Note-Check "task $TaskName is disabled, so updates are paused"
    exit 0
}
# Before anything that needs GitHub, so an outage there cannot keep it down.
Start-IfStopped

# --- is there anything new? ---------------------------------------------------
$current = Invoke-Git rev-parse HEAD
Invoke-Git fetch --quiet origin $Branch | Out-Null
$target = Invoke-Git rev-parse "origin/$Branch"
$from = $current.Substring(0, 8)
$to = $target.Substring(0, 8)
if ($current -eq $target) {
    Note-Check "up to date: running $from"
    exit 0
}
$state = Get-State
if ($state.skip -eq $target) {
    Note-Check "running $from; $to was tried and not installed ($($state.reason)) - waiting for a newer commit"
    exit 0
}

$edited = Invoke-Git status --porcelain --untracked-files=no
if ($edited) {
    Stop-WithProblem "update to $to waiting: files on this server were edited by hand ($($edited -replace "`n", '; ')). Make changes in the repository instead; undo these with: git checkout -- ."
}

& $GitExe -c "safe.directory=$SafeDir" -C $Root merge-base --is-ancestor $current $target
if ($LASTEXITCODE -ne 0) {
    Stop-WithProblem "update to $to waiting: this server's copy is not an ancestor of origin/$Branch (history was rewritten?). Fix by hand: git reset --hard origin/$Branch"
}

$subject = Invoke-Git log -1 --format=%s $target
Log "new version $to available (running $from): $subject"
$requirementsChanged = [bool](Invoke-Git diff --name-only $current $target -- requirements.txt)

# --- 1. test the new version in its own folder --------------------------------
if (-not $SkipTests) {
    $work = Join-Path $TempDir "stock-intel-update-$to"
    if (Test-Path $work) { Invoke-Git worktree remove --force $work | Out-Null }
    Invoke-Git worktree add --detach $work $target | Out-Null
    try {
        if ($requirementsChanged) { Install-Requirements $work }
        Push-Location $work
        try {
            $previous = $ErrorActionPreference
            $ErrorActionPreference = "Continue"
            # pytest.ini already adds -q; a second one would hide the summary line
            $testOutput = & $Py -m pytest -p no:cacheprovider 2>&1 | ForEach-Object { "$_" }
            $testCode = $LASTEXITCODE
            $ErrorActionPreference = $previous
        }
        finally { Pop-Location }
    }
    finally {
        Invoke-Git worktree remove --force $work | Out-Null
        Invoke-Git worktree prune | Out-Null
    }
    if ($testCode -ne 0) {
        Log "update to $to NOT installed: tests failed. Still running $from. Last lines:"
        ($testOutput | Select-Object -Last 15) | ForEach-Object { Log "    $_" }
        if ($requirementsChanged) { Install-Requirements $Root }   # back to the running version's packages
        Set-Skip $target "tests failed"
        Note-Check "running $from; $to was not installed: tests failed"
        exit 1
    }
    $summary = $testOutput | Where-Object { $_ -match "\d+ passed" } | Select-Object -Last 1
    Log "tests passed on ${to}: $summary"
}
elseif ($requirementsChanged) {
    Install-Requirements $Root
}

# --- 2. stop, and back up the database ----------------------------------------
# Stopped with the code that started it: a new version whose stop command is
# broken cannot then leave the old copy answering the check below.
Stop-Dashboard 120
if (Test-Healthy) {
    Stop-WithProblem "update to $to NOT installed: the running dashboard did not stop. Still running $from."
}
$database = (& $Py -c "from backend.config.settings import load_settings; print(load_settings().database.resolved_path)").Trim()
if ($database -and (Test-Path $database)) {
    $backups = Join-Path $Root "data\backups"
    New-Item -ItemType Directory -Force -Path $backups | Out-Null
    $backup = Join-Path $backups "before-update-$to.db"
    & $Py -c "import sqlite3, sys; s = sqlite3.connect(sys.argv[1]); d = sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" $database $backup
    if ($LASTEXITCODE) {
        Start-Dashboard
        Stop-WithProblem "update to $to NOT installed: could not back up the database. Restarted $from."
    }
    Get-ChildItem $backups -Filter "before-update-*.db" | Sort-Object LastWriteTime -Descending |
        Select-Object -Skip 3 | Remove-Item -Force
}

# --- 3. switch and start ------------------------------------------------------
Invoke-Git merge --ff-only $target | Out-Null
Start-Dashboard
if (Wait-Healthy 180) {
    Log "updated $from -> $to and restarted; the dashboard is answering."
    Set-Skip "" ""
    Note-Check "up to date: running $to"
    exit 0
}

# --- 4. roll back -------------------------------------------------------------
Log "version $to did not start within 3 minutes - rolling back to $from."
if (-not $UserMode) { Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue }
Invoke-Git reset --hard $current | Out-Null
Stop-Dashboard 60   # the previous code's stop, in case the new version is half-running
if ($requirementsChanged) { Install-Requirements $Root }
Start-Dashboard
Set-Skip $target "failed to start"
if (Wait-Healthy 180) {
    Log "rolled back: $from is running again. $to will not be tried again; push a fix. Database backup from before the attempt: data\backups\before-update-$to.db"
    Note-Check "running $from; $to was not installed: it did not start (rolled back)"
}
else {
    Log "ROLLBACK DID NOT START EITHER - needs attention. See data\logs\stock_intelligence.log."
    Note-Check "NOT RUNNING: $to did not start and neither did $from after rolling back"
}
exit 1
