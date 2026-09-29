<#
.SYNOPSIS
    Install the dashboard on a Windows Server as an always-on service.

.DESCRIPTION
    Run once, in PowerShell *as Administrator*, from the project folder:

        powershell -ExecutionPolicy Bypass -File deploy\windows\install.ps1

    It:
      1. creates the Python environment (.venv) and installs the requirements;
      2. writes the server's own settings to .env (not part of the code, so
         they never clash with a PC copy): the dashboard listens only on this
         server, and every visitor must sign in - even from the server itself,
         because Tailscale Funnel connects from here;
      3. creates/upgrades the database and runs the built-in check;
      4. registers two scheduled tasks, running as SYSTEM:
           StockIntelligence         starts the dashboard at boot
           StockIntelligence-Update  every few minutes, installs new code
                                     from the Git repository and starts the
                                     dashboard again if it has stopped (only
                                     if this folder is a Git clone)
      5. starts the dashboard and waits until it answers.

    Nothing is downloaded except the Python packages in requirements.txt.
    Run it again at any time; it updates what it set up.

.PARAMETER Python
    Path to the python.exe to build the environment with (3.12 or newer).
    Defaults to the "py" launcher, then "python" on PATH.

.PARAMETER Port
    Port the dashboard listens on, on this server only. Default 8000.

.PARAMETER UpdateEveryMinutes
    How often to look for new code. Default 5.

.PARAMETER Branch
    Git branch to follow. Default main.

.PARAMETER NoAutoUpdate
    Do not register the update task.
#>
[CmdletBinding()]
param(
    [string]$Python = "",
    [int]$Port = 8000,
    [int]$UpdateEveryMinutes = 5,
    [string]$Branch = "main",
    [switch]$NoAutoUpdate
)

$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
Set-Location $Root
$ServiceTask = "StockIntelligence"
$UpdateTask = "StockIntelligence-Update"

function Step($text) { Write-Host "`n== $text" -ForegroundColor Cyan }
function Done($text) { Write-Host "   $text" -ForegroundColor Green }

# --- 0. administrator ---------------------------------------------------------
$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Run this in PowerShell as Administrator (right-click PowerShell > Run as administrator)."
}

# --- 1. Python environment ----------------------------------------------------
Step "Python environment"
$venvPython = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPython)) {
    if (-not $Python) {
        if (Get-Command py -ErrorAction SilentlyContinue) { $Python = "py" }
        elseif (Get-Command python -ErrorAction SilentlyContinue) { $Python = "python" }
        else { throw "Python was not found. Install Python 3.12+ for all users from python.org, then run this again." }
    }
    & $Python -m venv (Join-Path $Root ".venv")
    if ($LASTEXITCODE) { throw "Could not create the Python environment." }
}
& $venvPython -m pip install --quiet --upgrade pip
& $venvPython -m pip install --quiet -r (Join-Path $Root "requirements.txt")
if ($LASTEXITCODE) { throw "Installing the requirements failed." }
Done ("Python " + (& $venvPython --version))

# --- 2. server settings in .env -----------------------------------------------
Step "Server settings (.env)"
$envFile = Join-Path $Root ".env"
if (-not (Test-Path $envFile)) {
    Copy-Item (Join-Path $Root ".env.example") $envFile
}
$wanted = [ordered]@{
    # Only this server can connect directly; the public link is Tailscale Funnel.
    "STOCK_INTEL__APP__HOST" = "127.0.0.1"
    "STOCK_INTEL__APP__PORT" = "$Port"
    "STOCK_INTEL__APP__REMOTE_ACCESS" = "false"
    # Funnel connects from this server, so "on this machine" must not mean "no login".
    "STOCK_INTEL__APP__REQUIRE_LOGIN_ON_THIS_MACHINE" = "true"
    "STOCK_INTEL__APP__OPEN_BROWSER" = "false"
}
$lines = [System.Collections.Generic.List[string]]::new()
foreach ($existing in @(Get-Content $envFile)) { $lines.Add([string]$existing) }
foreach ($key in $wanted.Keys) {
    $line = "$key=$($wanted[$key])"
    $index = -1
    for ($i = 0; $i -lt $lines.Count; $i++) { if ($lines[$i] -match "^\s*$([regex]::Escape($key))\s*=") { $index = $i } }
    if ($index -ge 0) { $lines[$index] = $line } else { $lines.Add($line) }
}
Set-Content -Path $envFile -Value $lines -Encoding UTF8
Done "listens on 127.0.0.1:$Port only; every visitor signs in"

# --- 3. database and check ----------------------------------------------------
Step "Database and system check"
& $venvPython run.py --init-db
if ($LASTEXITCODE) { throw "Creating/upgrading the database failed." }
& $venvPython run.py --check
if ($LASTEXITCODE) { throw "The system check failed - see the output above." }

# --- 4. scheduled tasks -------------------------------------------------------
Step "Always-on service"
# Stop a copy that may be running (an older install, or a manual start).
& $venvPython run.py --stop --stop-wait 60 | Out-Host

$system = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
$serviceSettings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
$serviceAction = New-ScheduledTaskAction -Execute $venvPython -Argument "run.py --no-browser" -WorkingDirectory $Root
Register-ScheduledTask -TaskName $ServiceTask -Force `
    -Description "Indian Stock Market Intelligence dashboard ($Root). Starts at boot; restarts if it stops unexpectedly." `
    -Action $serviceAction -Trigger (New-ScheduledTaskTrigger -AtStartup) `
    -Principal $system -Settings $serviceSettings | Out-Null
Done "task '$ServiceTask': starts at boot"

if (-not $NoAutoUpdate) {
    if (Test-Path (Join-Path $Root ".git")) {
        $updateSettings = New-ScheduledTaskSettingsSet `
            -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
            -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -MultipleInstances IgnoreNew
        $updateTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
            -RepetitionInterval (New-TimeSpan -Minutes $UpdateEveryMinutes)
        $updateScript = Join-Path $Root "deploy\windows\update.ps1"
        $updateAction = New-ScheduledTaskAction -Execute "powershell.exe" -WorkingDirectory $Root `
            -Argument "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$updateScript`" -Branch $Branch -Port $Port"
        Register-ScheduledTask -TaskName $UpdateTask -Force `
            -Description "Installs new code for $ServiceTask from Git (branch $Branch), tested first, rolled back if it fails to start." `
            -Action $updateAction -Trigger $updateTrigger -Principal $system -Settings $updateSettings | Out-Null
        Done "task '$UpdateTask': every $UpdateEveryMinutes minutes, installs new code from branch '$Branch' and starts the dashboard again if it has stopped"
    }
    else {
        Write-Host "   Not a Git clone, so automatic code updates are off. See README: Running it on a server." -ForegroundColor Yellow
    }
}

# --- 5. start and wait --------------------------------------------------------
Step "Starting"
Start-ScheduledTask -TaskName $ServiceTask
$up = $false
for ($i = 0; $i -lt 60; $i++) {
    Start-Sleep -Seconds 2
    try {
        if ((Invoke-WebRequest "http://127.0.0.1:$Port/healthz" -UseBasicParsing -TimeoutSec 3).StatusCode -eq 200) { $up = $true; break }
    } catch { }
}
if (-not $up) { throw "The dashboard did not start within 2 minutes. Look in data\logs\stock_intelligence.log." }
Done "running at http://127.0.0.1:$Port/ (on this server only)"

$hasPassword = Test-Path (Join-Path $Root "data\.dashboard_auth.json")
Write-Host ""
Write-Host "Next steps:" -ForegroundColor Cyan
if (-not $hasPassword) {
    Write-Host "  1. Set the sign-in password:   .venv\Scripts\python.exe run.py --set-password"
} else {
    Write-Host "  1. A sign-in password is already set (change it with: .venv\Scripts\python.exe run.py --set-password)"
}
Write-Host "  2. Publish it with Tailscale Funnel (install Tailscale and sign in first):"
Write-Host "        tailscale funnel --bg $Port"
Write-Host "     It prints the link, https://<this-server>.<your-tailnet>.ts.net"
Write-Host "  See README: Running it on a server."
