<#
.SYNOPSIS
    Set up the dashboard on a Windows computer where you are NOT an
    administrator, with a free public link.

.DESCRIPTION
    Run it in normal PowerShell (not as administrator) from the project folder:

        powershell -ExecutionPolicy Bypass -File deploy\windows\user\setup.ps1

    It:
      1. creates the Python environment (.venv) and installs the requirements;
      2. adds this computer's settings to .env: the dashboard listens only on
         this computer, and everyone signs in - even here, because the public
         link connects from here;
      3. creates/upgrades the database and runs the built-in check;
      4. downloads Cloudflare's free tunnel program (cloudflared) from
         Cloudflare's official GitHub releases into tools\, if it is not
         there yet;
      5. asks for the master account's password (you sign in as admin;
         everyone else creates their own account), if none is set;
      6. finds your Telegram chat, if TELEGRAM_BOT_TOKEN is in .env and you
         have sent your bot a message;
      7. puts the keeper (keeper.ps1) in your Startup folder, so it starts
         whenever you log in, and starts it now;
      8. waits for the public link and prints it.

    Run it again at any time; it updates what it set up. remove.ps1 undoes it.

.PARAMETER Port
    Port the dashboard listens on, on this computer only. Default 8000.

.PARAMETER UpdateEveryMinutes
    How often the keeper looks for new code on GitHub. Default 5.
#>
[CmdletBinding()]
param(
    [int]$Port = 8000,
    [string]$Branch = "main",
    [int]$UpdateEveryMinutes = 5,
    [string]$Cloudflared = "",
    [string]$StartupFolder = [Environment]::GetFolderPath("Startup"),
    [string]$TelegramApi = "https://api.telegram.org",
    [int]$CheckSeconds = 20,
    [switch]$SkipTests
)

$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..\..")).Path
Set-Location $Root
# The tunnel program lives in this folder (tools\), unless an older setup put
# it in your user folder - then that copy is used until move.ps1 moves it.
if (-not $Cloudflared) {
    $Cloudflared = Join-Path $Root "tools\cloudflared.exe"
    $legacyCloudflared = Join-Path $env:LOCALAPPDATA "StockIntelligence\cloudflared.exe"
    if ((Test-Path $legacyCloudflared) -and -not (Test-Path $Cloudflared)) { $Cloudflared = $legacyCloudflared }
}
# pip's and the checks' temporary files stay on this folder's drive.
$TempDir = Join-Path $Root "data\tmp"
New-Item -ItemType Directory -Force -Path $TempDir | Out-Null
$env:TEMP = $TempDir
$env:TMP = $TempDir
$env:PIP_CACHE_DIR = Join-Path $TempDir "pip-cache"
$Keeper = Join-Path $PSScriptRoot "keeper.ps1"
$EnvFile = Join-Path $Root ".env"
$LinkFile = Join-Path $Root "data\logs\public-link.txt"
$StopFile = Join-Path $Root "data\keeper.stop"
$Shortcut = Join-Path $StartupFolder "Stock Intelligence keeper.lnk"
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
$ProgressPreference = "SilentlyContinue"   # the progress bar makes downloads very slow in PowerShell 5.1

function Step($text) { Write-Host "`n== $text" -ForegroundColor Cyan }
function Done($text) { Write-Host "   $text" -ForegroundColor Green }
function Note($text) { Write-Host "   $text" -ForegroundColor Yellow }

function Get-EnvLines { $list = [System.Collections.Generic.List[string]]::new(); if (Test-Path $EnvFile) { foreach ($l in @(Get-Content $EnvFile)) { $list.Add([string]$l) } }; return ,$list }
function Save-EnvLines($lines) { [IO.File]::WriteAllLines($EnvFile, [string[]]$lines, (New-Object Text.UTF8Encoding($false))) }
function Get-EnvValue([string]$key) {
    $lines = Get-EnvLines   # one list object; piping the variable passes its lines
    $line = $lines | Where-Object { $_ -match "^\s*$([regex]::Escape($key))\s*=" } | Select-Object -Last 1
    if (-not $line) { return "" }
    return ($line -split "=", 2)[1].Trim().Trim('"').Trim("'")
}
function Set-EnvValues($values) {
    $lines = Get-EnvLines
    foreach ($key in $values.Keys) {
        $line = "$key=$($values[$key])"
        $index = -1
        for ($i = 0; $i -lt $lines.Count; $i++) { if ($lines[$i] -match "^\s*$([regex]::Escape($key))\s*=") { $index = $i } }
        if ($index -ge 0) { $lines[$index] = $line } else { $lines.Add($line) }
    }
    Save-EnvLines $lines
}

function Get-KeeperProcesses {
    @(Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine.Contains($Keeper) })
}

# --- 1. Python environment ----------------------------------------------------
Step "Python environment"
$venvPython = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPython)) {
    if (Get-Command py -ErrorAction SilentlyContinue) { & py -m venv (Join-Path $Root ".venv") }
    elseif (Get-Command python -ErrorAction SilentlyContinue) { & python -m venv (Join-Path $Root ".venv") }
    else { throw "Python was not found. Install Python 3.12 or newer from python.org (no administrator needed), open a new PowerShell window, and run this again." }
    if ($LASTEXITCODE -or -not (Test-Path $venvPython)) { throw "Could not create the Python environment." }
}
$version = (& $venvPython -c "import sys; print('%d.%d' % sys.version_info[:2])").Trim()
if ([version]$version -lt [version]"3.11") { throw "Python $version is too old: install 3.12 or newer from python.org, delete the .venv folder, and run this again." }
& $venvPython -m pip install --quiet --disable-pip-version-check -r (Join-Path $Root "requirements.txt")
if ($LASTEXITCODE) { throw "Installing the requirements failed - see the messages above." }
Done "Python $version, requirements installed"

# --- 2. settings in .env ------------------------------------------------------
Step "Settings (.env)"
if (-not (Test-Path $EnvFile)) { Copy-Item (Join-Path $Root ".env.example") $EnvFile }
Set-EnvValues ([ordered]@{
    # Only this computer connects directly; the public link is the tunnel.
    "STOCK_INTEL__APP__HOST" = "127.0.0.1"
    "STOCK_INTEL__APP__PORT" = "$Port"
    "STOCK_INTEL__APP__REMOTE_ACCESS" = "false"
    # The tunnel connects from this computer, so "on this computer" must not mean "no sign-in".
    "STOCK_INTEL__APP__REQUIRE_LOGIN_ON_THIS_MACHINE" = "true"
    "STOCK_INTEL__APP__OPEN_BROWSER" = "false"
})
Done "listens on 127.0.0.1:$Port only; everyone signs in"

# --- 3. database and check ----------------------------------------------------
Step "Database and system check"
& $venvPython run.py --init-db
if ($LASTEXITCODE) { throw "Creating/upgrading the database failed." }
& $venvPython run.py --check
if ($LASTEXITCODE) { throw "The system check failed - see the output above." }

# --- 4. the tunnel program ----------------------------------------------------
Step "Public link program (cloudflared)"
if (-not (Test-Path $Cloudflared)) {
    $arch = if ([Environment]::Is64BitOperatingSystem) { "amd64" } else { "386" }
    $url = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-$arch.exe"
    New-Item -ItemType Directory -Force -Path (Split-Path $Cloudflared) | Out-Null
    $download = "$Cloudflared.download"
    Write-Host "   downloading $url"
    Invoke-WebRequest $url -OutFile $download -UseBasicParsing
    $signature = Get-AuthenticodeSignature $download
    if ($signature.Status -eq "Valid" -and $signature.SignerCertificate.Subject -notmatch "Cloudflare") {
        Remove-Item $download -Force
        throw "The downloaded program is signed by '$($signature.SignerCertificate.Subject)', not Cloudflare - not using it."
    }
    if ($signature.Status -ne "Valid" -and $signature.Status -ne "NotSigned") {
        Remove-Item $download -Force
        throw "The downloaded program failed its signature check ($($signature.Status)) - not using it. Try again later."
    }
    Move-Item $download $Cloudflared -Force
    if ($signature.Status -eq "Valid") { Done "downloaded; signed by Cloudflare" }
    else { Done "downloaded over HTTPS from Cloudflare's GitHub releases (this build carries no signature)" }
}
Done "ready: $Cloudflared"

# --- 5. password --------------------------------------------------------------
Step "Master password"
if (Test-Path (Join-Path $Root "data\.dashboard_auth.json")) {
    Done "already set - sign in as admin (change it with: .venv\Scripts\python.exe run.py --set-password)"
}
else {
    Write-Host "   Choose your own password: you sign in as admin with it, and everyone else"
    Write-Host "   creates their own account. Anyone who has the link can reach the sign-in"
    Write-Host "   page, so make it long: 4 or 5 random words."
    & $venvPython run.py --set-password
    if ($LASTEXITCODE) { throw "The password was not set - run this again." }
}

# --- 6. Telegram --------------------------------------------------------------
Step "Telegram (the new link is sent there whenever it changes)"
$token = Get-EnvValue "TELEGRAM_BOT_TOKEN"
$chat = Get-EnvValue "TELEGRAM_CHAT_ID"
if (-not $token) {
    Note "not set up: without it, the link is only in data\logs\public-link.txt. See README: Running it without administrator rights."
}
elseif ($chat) {
    Done "set up"
}
else {
    $updates = $null
    try { $updates = Invoke-RestMethod "$TelegramApi/bot$token/getUpdates" -TimeoutSec 20 }
    catch {
        $status = 0
        try { $status = [int]$_.Exception.Response.StatusCode } catch { }
        if ($status -eq 401 -or $status -eq 404) { Note "Telegram did not accept TELEGRAM_BOT_TOKEN (HTTP $status) - check it in .env: the whole token, nothing else on the line." }
        elseif ($status) { Note "Telegram answered HTTP $status - try running this again in a few minutes." }
        else { Note "could not reach Telegram from this computer (its network may block api.telegram.org). The link is still in data\logs\public-link.txt." }
    }
    if ($updates) {
        $chats = @($updates.result | ForEach-Object { $_.message; $_.channel_post } | Where-Object { $_ -and $_.chat } | ForEach-Object { $_.chat })
        if ($chats.Count -gt 0) {
            $found = $chats[$chats.Count - 1]
            Set-EnvValues @{ "TELEGRAM_CHAT_ID" = "$($found.id)" }
            $name = if ($found.title) { $found.title } else { "$($found.first_name) $($found.last_name)".Trim() }
            Done "found your chat ($name) - links will be sent there"
        }
        else { Note "open your bot in Telegram, press Start and send it anything - the keeper then finds the chat by itself within a minute and sends the link." }
    }
}

# --- 7. keeper ----------------------------------------------------------------
Step "Keeper (starts when you log in)"
$arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$Keeper`" -Port $Port -Branch $Branch " +
    "-UpdateEveryMinutes $UpdateEveryMinutes -Cloudflared `"$Cloudflared`" -CheckSeconds $CheckSeconds"
if ($TelegramApi -ne "https://api.telegram.org") { $arguments += " -TelegramApi $TelegramApi" }
if ($SkipTests) { $arguments += " -SkipTests" }
New-Item -ItemType Directory -Force -Path $StartupFolder | Out-Null
$shell = New-Object -ComObject WScript.Shell
$link = $shell.CreateShortcut($Shortcut)
$link.TargetPath = Join-Path $PSHOME "powershell.exe"
$link.Arguments = $arguments
$link.WorkingDirectory = $Root
$link.WindowStyle = 7
$link.Description = "Keeps the Stock Intelligence dashboard and its public link running"
$link.Save()
Done "added to your Startup folder"

# A keeper already running may have older settings: stop it (the dashboard and
# the link keep running), then start the new one.
if (@(Get-KeeperProcesses).Count -gt 0) {
    Set-Content -Path $StopFile -Value "setup" -Encoding ASCII
    for ($i = 0; $i -lt 60 -and @(Get-KeeperProcesses).Count -gt 0; $i++) { Start-Sleep -Seconds 1 }
}
Remove-Item $StopFile -Force -ErrorAction SilentlyContinue
Start-Process -FilePath (Join-Path $PSHOME "powershell.exe") -ArgumentList $arguments -WorkingDirectory $Root -WindowStyle Hidden
Done "started"

# --- 8. wait for it -----------------------------------------------------------
Step "Starting"
$up = $false
for ($i = 0; $i -lt 60; $i++) {
    try { if ((Invoke-WebRequest "http://127.0.0.1:$Port/healthz" -UseBasicParsing -TimeoutSec 3).StatusCode -eq 200) { $up = $true; break } } catch { }
    Start-Sleep -Seconds 3
}
if (-not $up) { throw "The dashboard did not start within 3 minutes. Look in data\logs\keeper.log and data\logs\stock_intelligence.log." }
Done "the dashboard is running"
$publicLink = ""
for ($i = 0; $i -lt 40 -and -not $publicLink; $i++) {
    if (Test-Path $LinkFile) { $publicLink = ([string](Get-Content $LinkFile -Raw)).Trim() }
    if (-not $publicLink) { Start-Sleep -Seconds 3 }
}

Write-Host ""
if ($publicLink) {
    Write-Host "Your link:  $publicLink" -ForegroundColor Green
    Write-Host "(it can take a minute before it opens)"
}
else {
    Write-Host "The public link is not ready yet. Look in data\logs\keeper.log and data\logs\tunnel\ ." -ForegroundColor Yellow
}
Write-Host ""
Write-Host "Important:" -ForegroundColor Cyan
Write-Host "  - Close Remote Desktop with the X at the top. Do NOT click Sign out:"
Write-Host "    signing out stops the dashboard until you log in again."
Write-Host "  - The link changes whenever the server restarts; the new one goes to your"
Write-Host "    Telegram and into data\logs\public-link.txt."
Write-Host "  - After a server restart, log in once with Remote Desktop to start it again."
