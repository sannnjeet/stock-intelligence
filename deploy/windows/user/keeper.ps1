<#
.SYNOPSIS
    Keeps the dashboard and its public link running - no administrator rights
    needed. setup.ps1 puts it in your Startup folder, so it starts when you
    log in.

.DESCRIPTION
    Every few seconds it checks that:
      - the dashboard answers on this computer, and starts it if not;
      - the Cloudflare quick tunnel (the public link) is running, and starts
        it if not. A quick tunnel gets a new random link each time it starts:
        the current one is kept in data\logs\public-link.txt and sent to your
        Telegram once (TELEGRAM_BOT_TOKEN in .env; with no TELEGRAM_CHAT_ID
        yet, the chat is found as soon as someone messages the bot);
      - the public link still reaches the dashboard; if it worked before and
        then fails for 15 minutes, the tunnel is restarted (new link, sent
        again);
    and every few minutes it runs ..\update.ps1 -UserMode, which installs new
    code from GitHub - tested first, rolled back if it fails to start. When
    less than 2 GB is free on this folder's drive it says so, once, in the log
    and on Telegram: a full drive stops the dashboard from saving news.

    Temporary files of everything it starts go to data\tmp, on this folder's
    drive, not to the system drive.

    Everything it runs belongs to your Windows session: closing Remote
    Desktop with the X keeps it running, signing out stops it until you log
    in again.

    One keeper runs per project folder; starting a second one does nothing.
    remove.ps1 stops it. What it does is written to data\logs\keeper.log.
#>
[CmdletBinding()]
param(
    [int]$Port = 8000,
    [string]$Branch = "main",
    [int]$UpdateEveryMinutes = 5,
    [string]$Cloudflared = "",
    [int]$CheckSeconds = 20,
    [int]$LinkCheckMinutes = 5,
    [string]$TelegramApi = "https://api.telegram.org",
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
$Py = Join-Path $Root ".venv\Scripts\python.exe"
# Everything started from here (dashboard, updates, tests, pip, the tunnel)
# keeps its temporary files on this folder's drive.
$TempDir = Join-Path $Root "data\tmp"
New-Item -ItemType Directory -Force -Path $TempDir | Out-Null
$env:TEMP = $TempDir
$env:TMP = $TempDir
$env:PIP_CACHE_DIR = Join-Path $TempDir "pip-cache"
$LogDir = Join-Path $Root "data\logs"
$TunnelDir = Join-Path $LogDir "tunnel"
New-Item -ItemType Directory -Force -Path $TunnelDir | Out-Null
$KeeperLog = Join-Path $LogDir "keeper.log"
$LinkFile = Join-Path $LogDir "public-link.txt"
$SentFile = Join-Path $LogDir "public-link-sent.txt"
$StopFile = Join-Path $Root "data\keeper.stop"
$EnvFile = Join-Path $Root ".env"
$UpdateScript = Join-Path $Root "deploy\windows\update.ps1"
$Self = $PSCommandPath
$LocalHealth = "http://127.0.0.1:$Port/healthz"
# Windows PowerShell 5.1 may default to TLS 1.0, which Telegram refuses.
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

function KLog([string]$message) {
    Add-Content -Path $KeeperLog -Value "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $message" -Encoding UTF8
}

# A problem is logged once, not every few seconds while it lasts.
$lastProblem = ""
$problemThisRound = $false
function Problem([string]$message) {
    $script:problemThisRound = $true
    if ($message -ne $script:lastProblem) { KLog $message; $script:lastProblem = $message }
}

function Test-Url([string]$url) {
    try { return (Invoke-WebRequest $url -UseBasicParsing -TimeoutSec 10).StatusCode -eq 200 }
    catch { return $false }
}

function Get-EnvValue([string]$key) {
    if (-not (Test-Path $EnvFile)) { return "" }
    $line = Get-Content $EnvFile | Where-Object { $_ -match "^\s*$([regex]::Escape($key))\s*=" } | Select-Object -Last 1
    if (-not $line) { return "" }
    return ($line -split "=", 2)[1].Trim().Trim('"').Trim("'")
}

# "sent", "not set up", or "failed (...)". Never logs the request: its URL
# holds the bot token.
function Send-Telegram([string]$text) {
    $token = Get-EnvValue "TELEGRAM_BOT_TOKEN"
    $chat = Get-EnvValue "TELEGRAM_CHAT_ID"
    if (-not $token -or -not $chat) { return "not set up" }
    $body = @{ chat_id = $chat; text = $text; disable_web_page_preview = $true } | ConvertTo-Json -Compress
    try {
        Invoke-RestMethod -Method Post -Uri "$TelegramApi/bot$token/sendMessage" -TimeoutSec 20 `
            -ContentType "application/json; charset=utf-8" -Body ([Text.Encoding]::UTF8.GetBytes($body)) | Out-Null
        return "sent"
    }
    catch {
        $status = 0
        try { $status = [int]$_.Exception.Response.StatusCode } catch { }
        if ($status) { return "failed (Telegram answered HTTP $status)" }
        return "failed (Telegram could not be reached)"
    }
}

# With a bot token but no chat yet, ask Telegram - once a minute - who has
# messaged the bot, and keep the latest chat. So "send your bot a message" is
# all it takes; setup.ps1 need not be run again.
$nextChatLookup = Get-Date
$toldToMessage = $false
function Find-TelegramChat {
    $token = Get-EnvValue "TELEGRAM_BOT_TOKEN"
    if (-not $token -or (Get-EnvValue "TELEGRAM_CHAT_ID") -or (Get-Date) -lt $script:nextChatLookup) { return }
    $script:nextChatLookup = (Get-Date).AddMinutes(1)
    try { $updates = Invoke-RestMethod "$TelegramApi/bot$token/getUpdates" -TimeoutSec 20 }
    catch { return }   # Send-Telegram reports reachability problems; no need to twice
    $chats = @($updates.result | ForEach-Object { $_.message; $_.channel_post } |
        Where-Object { $_ -and $_.chat } | ForEach-Object { $_.chat })
    if ($chats.Count -eq 0) {
        if (-not $script:toldToMessage) {
            KLog "Telegram: waiting for a message to the bot (open it, press Start, send anything) to learn where to send the link"
            $script:toldToMessage = $true
        }
        return
    }
    $chat = $chats[$chats.Count - 1]
    $lines = [System.Collections.Generic.List[string]]::new()
    if (Test-Path $EnvFile) { foreach ($l in @(Get-Content $EnvFile)) { $lines.Add([string]$l) } }
    $lines.Add("TELEGRAM_CHAT_ID=$($chat.id)")
    [IO.File]::WriteAllLines($EnvFile, [string[]]$lines, (New-Object Text.UTF8Encoding($false)))
    $name = if ($chat.title) { $chat.title } else { "$($chat.first_name) $($chat.last_name)".Trim() }
    KLog "Telegram: found the chat ($name) - links will be sent there"
}

# --- one keeper per project folder --------------------------------------------
$sha = [Security.Cryptography.SHA1]::Create()
$folderId = -join ($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($Root.ToLowerInvariant())) |
    Select-Object -First 8 | ForEach-Object { $_.ToString("x2") })
$mutex = New-Object Threading.Mutex($false, "Local\StockIntelligenceKeeper-$folderId")
$owned = $false
try { $owned = $mutex.WaitOne(30000) } catch [Threading.AbandonedMutexException] { $owned = $true }
if (-not $owned) { exit 0 }
if (Test-Path $StopFile) { $mutex.ReleaseMutex(); exit 0 }

# --- the dashboard ------------------------------------------------------------
$dashboardStartedAt = $null
$dashboardSeenUp = $false
$silentSince = $null

# Is the copy that holds the database still running? run.py records its
# process next to the database; a stale record points at a process that is
# gone, or at one that is not Python.
function Test-DashboardProcess {
    $record = Join-Path $Root "data\stock_intelligence.db.pid"
    if (-not (Test-Path $record)) { return $false }
    try { $info = Get-Content $record -Raw | ConvertFrom-Json } catch { return $false }
    if (-not $info.pid) { return $false }
    $process = Get-Process -Id ([int]$info.pid) -ErrorAction SilentlyContinue
    return [bool]($process -and $process.ProcessName -like "python*")
}

function Confirm-Dashboard {
    if (Test-Url $LocalHealth) {
        $script:dashboardSeenUp = $true; $script:dashboardStartedAt = $null; $script:silentSince = $null
        return
    }
    if ($script:dashboardStartedAt -and ((Get-Date) - $script:dashboardStartedAt).TotalSeconds -lt 180) { return }   # still starting
    if (Test-DashboardProcess) {
        # Running but not answering: busy with a long job, or stuck. Busy is
        # far more likely, and restarting would throw the job away, so it gets
        # 20 minutes before being treated as stuck.
        if (-not $script:silentSince) { $script:silentSince = Get-Date }
        if (((Get-Date) - $script:silentSince).TotalMinutes -lt 20) { return }
        KLog "the dashboard is running but has not answered for 20 minutes - restarting it. Why: data\logs\stock_intelligence.log"
    }
    elseif ($script:dashboardSeenUp -or $script:dashboardStartedAt) { KLog "the dashboard stopped - starting it again. Why: data\logs\stock_intelligence.log" }
    else { KLog "starting the dashboard" }
    & $Py run.py --stop --stop-wait 30 | Out-Null   # a copy that is stuck, if any
    Start-Process -FilePath $Py -ArgumentList "run.py", "--no-browser" -WorkingDirectory $Root -WindowStyle Hidden | Out-Null
    $script:dashboardStartedAt = Get-Date
    $script:silentSince = $null
}

# --- the public link ------------------------------------------------------------
$tunnel = $null
$tunnelLog = $null
$tunnelStartedAt = $null
$linkWorked = $false
$linkFailures = 0
$nextLinkCheck = Get-Date
$toldNoTelegram = $false

function Get-OurTunnels {
    @(Get-Process -Name ([IO.Path]::GetFileNameWithoutExtension($Cloudflared)) -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -and ($_.Path -ieq $Cloudflared) })
}

function Stop-Tunnel {
    foreach ($process in @(Get-OurTunnels) + @($script:tunnel)) {
        if ($process -and -not $process.HasExited) { try { Stop-Process -Id $process.Id -Force } catch { } }
    }
    $script:tunnel = $null
}

function Start-Tunnel {
    if (-not (Test-Path $Cloudflared)) { Problem "the tunnel program is missing ($Cloudflared) - run setup.ps1 again"; return }
    Get-ChildItem $TunnelDir -Filter "tunnel-*" | Sort-Object LastWriteTime -Descending |
        Select-Object -Skip 6 | Remove-Item -Force -ErrorAction SilentlyContinue
    $stamp = Get-Date -Format "yyyyMMdd-HHmmss"
    $script:tunnelLog = Join-Path $TunnelDir "tunnel-$stamp.log"
    $script:tunnel = Start-Process -FilePath $Cloudflared -PassThru -WorkingDirectory $Root -WindowStyle Hidden `
        -ArgumentList "tunnel", "--no-autoupdate", "--url", "http://127.0.0.1:$Port" `
        -RedirectStandardError $script:tunnelLog -RedirectStandardOutput (Join-Path $TunnelDir "tunnel-$stamp.out.log")
    $script:tunnelStartedAt = Get-Date
    $script:linkWorked = $false
    $script:linkFailures = 0
    KLog "started the public link (Cloudflare quick tunnel, process $($script:tunnel.Id))"
}

function Read-Text([string]$path) {
    if (-not (Test-Path $path)) { return "" }
    return ([string](Get-Content $path -Raw -ErrorAction SilentlyContinue)).Trim()
}

function Update-Link {
    if ($script:tunnelLog -and (Test-Path $script:tunnelLog)) {
        $text = [string](Get-Content $script:tunnelLog -Raw -ErrorAction SilentlyContinue)
        $found = [regex]::Matches($text, "https://[a-z0-9-]+\.trycloudflare\.com")
        if ($found.Count -gt 0) {
            $link = $found[$found.Count - 1].Value
            if ($link -ne (Read-Text $LinkFile)) {
                Set-Content -Path $LinkFile -Value $link -Encoding ASCII
                KLog "public link: $link"
            }
        }
    }

    # Whatever the current link is, Telegram gets it once. What was last sent
    # is kept on disk, so a restarted keeper neither repeats it nor - when
    # Telegram was set up after the link appeared - forgets to send it.
    $current = Read-Text $LinkFile
    $sent = Read-Text $SentFile
    if (-not $current -or $current -eq $sent) { return }
    $message = if ($sent) {
        "Stock Intelligence dashboard - new link:`n$current`n`nThe free tunnel restarted, so the old link no longer works."
    } else {
        "Stock Intelligence dashboard link:`n$current`n`nOpen it on any phone or computer and sign in. If it ever changes, the new one is sent here."
    }
    $result = Send-Telegram $message
    if ($result -eq "sent") {
        Set-Content -Path $SentFile -Value $current -Encoding ASCII
        KLog "sent the link to Telegram"
    }
    elseif ($result -eq "not set up") {
        # Sent as soon as Telegram is set up.
        if (-not $script:toldNoTelegram) { KLog "Telegram is not set up, so the link was not sent - it is in data\logs\public-link.txt"; $script:toldNoTelegram = $true }
    }
    else { Problem "could not send the link to Telegram: $result - trying again" }
}

# Restarts a tunnel whose link has stopped reaching the dashboard - but only one
# that worked from here before, since some networks cannot reach their own
# public address at all.
function Test-PublicLink {
    if ($LinkCheckMinutes -le 0 -or -not $script:tunnelStartedAt) { return }
    if (((Get-Date) - $script:tunnelStartedAt).TotalMinutes -lt 2 -or (Get-Date) -lt $script:nextLinkCheck) { return }
    $script:nextLinkCheck = (Get-Date).AddMinutes($LinkCheckMinutes)
    if (-not (Test-Path $LinkFile)) { return }
    $link = ([string](Get-Content $LinkFile -Raw)).Trim()
    if (-not $link) { return }
    if (Test-Url "$link/healthz") { $script:linkWorked = $true; $script:linkFailures = 0; return }
    if (-not $script:linkWorked -or -not (Test-Url $LocalHealth)) { return }   # cannot judge, or the dashboard is the problem
    $script:linkFailures++
    if ($script:linkFailures -ge 3) {
        KLog "the public link has not worked for $(3 * $LinkCheckMinutes) minutes - restarting the tunnel (the link will change)"
        Stop-Tunnel
        Start-Tunnel
    }
}

# --- disk space -----------------------------------------------------------------
# A full drive stops the dashboard saving news, silently: warn once below 2 GB
# (again only after it has recovered to 3 GB).
$nextDiskCheck = Get-Date
$diskWarned = $false
function Test-DiskSpace {
    if ((Get-Date) -lt $script:nextDiskCheck) { return }
    $script:nextDiskCheck = (Get-Date).AddMinutes(30)
    $drive = New-Object IO.DriveInfo([IO.Path]::GetPathRoot($Root))
    $freeGb = [Math]::Round($drive.AvailableFreeSpace / 1GB, 1)
    if ($freeGb -ge 3) { $script:diskWarned = $false; return }
    if ($freeGb -ge 2 -or $script:diskWarned) { return }
    $script:diskWarned = $true
    $message = "only $freeGb GB free on $($drive.Name) - when it is full the dashboard cannot save news. Free some space, or move the system to a bigger drive: deploy\windows\user\move.ps1"
    KLog $message
    $result = Send-Telegram "Stock Intelligence server: $message"
    if ($result -ne "sent") { KLog "could not send the disk warning to Telegram: $result" }
}

# --- new code -------------------------------------------------------------------
$nextUpdate = (Get-Date).AddMinutes(1)
function Invoke-Update {
    if ((Get-Date) -lt $script:nextUpdate -or -not (Test-Path (Join-Path $Root ".git"))) { return }
    $script:nextUpdate = (Get-Date).AddMinutes([Math]::Max(1, $UpdateEveryMinutes))
    $before = (Get-FileHash $Self).Hash
    $arguments = @("-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", "`"$UpdateScript`"",
        "-UserMode", "-Branch", $Branch, "-Port", "$Port")
    if ($SkipTests) { $arguments += "-SkipTests" }
    # update.ps1 writes what it does to data\logs\deploy.log and update-last-check.txt.
    # WaitForExit, not -Wait: in Windows PowerShell -Wait also waits for every
    # process it starts - here the dashboard itself.
    $update = Start-Process -FilePath (Join-Path $PSHOME "powershell.exe") -ArgumentList $arguments -WorkingDirectory $Root -WindowStyle Hidden -PassThru
    $update.WaitForExit()
    if ((Get-FileHash $Self).Hash -ne $before) {
        KLog "the keeper itself was updated - restarting it (the public link stays the same)"
        $again = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-File", "`"$Self`"",
            "-Port", "$Port", "-Branch", $Branch, "-UpdateEveryMinutes", "$UpdateEveryMinutes",
            "-Cloudflared", "`"$Cloudflared`"", "-CheckSeconds", "$CheckSeconds",
            "-LinkCheckMinutes", "$LinkCheckMinutes", "-TelegramApi", $TelegramApi)
        if ($SkipTests) { $again += "-SkipTests" }
        $mutex.ReleaseMutex()
        $mutex.Dispose()
        Start-Process -FilePath (Join-Path $PSHOME "powershell.exe") -ArgumentList $again -WorkingDirectory $Root -WindowStyle Hidden
        exit 0
    }
}

# --- main loop ----------------------------------------------------------------
KLog "keeper started (process $PID) for $Root, port $Port"
$running = @(Get-OurTunnels)
if ($running.Count -gt 0) {
    # A previous keeper's tunnel: keep it, and with it the link people have.
    $tunnel = $running[0]
    $running | Select-Object -Skip 1 | ForEach-Object { try { Stop-Process -Id $_.Id -Force } catch { } }
    $tunnelLog = (Get-ChildItem $TunnelDir -Filter "tunnel-*.log" | Where-Object { $_.Name -notlike "*.out.log" } |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1).FullName
    $tunnelStartedAt = $tunnel.StartTime
    $linkWorked = $true
    KLog "kept the public link that was already running (process $($tunnel.Id))"
}

while ($true) {
    if (Test-Path $StopFile) { KLog "stop requested - keeper exiting"; break }
    $problemThisRound = $false
    try {
        Confirm-Dashboard
        if (-not $tunnel -or $tunnel.HasExited) {
            if ($tunnel) { KLog "the public link stopped (tunnel exited) - starting a new one" }
            Start-Tunnel
        }
        Find-TelegramChat
        Update-Link
        Test-PublicLink
        Test-DiskSpace
        Invoke-Update
    }
    catch { Problem "keeper problem: $($_.Exception.Message)" }
    if (-not $problemThisRound) { $lastProblem = "" }
    for ($i = 0; $i -lt $CheckSeconds -and -not (Test-Path $StopFile); $i++) { Start-Sleep -Seconds 1 }
}
$mutex.ReleaseMutex()
