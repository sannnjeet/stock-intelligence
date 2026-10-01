<#
.SYNOPSIS
    Move this copy of the system - code, data, logs, Python environment and
    the tunnel program - to another folder, for example from a full C: drive
    to D:, and run it from there. No administrator rights needed.

.DESCRIPTION
    Step 1. In the folder it runs from now:

        powershell -ExecutionPolicy Bypass -File deploy\windows\user\move.ps1 -To D:\StockIntelligence

    It creates the new folder and makes it private to your Windows account
    (on a shared computer, other accounts can otherwise open folders on D:,
    and .env holds your keys); stops the keeper (after an update in progress
    finishes), the public link and the dashboard; copies everything and
    checks the copy; brings in the market-history file if .env points
    somewhere else (STOCK_INTEL_HISTORY_DB); then runs setup.ps1 in the new
    folder, which points the keeper in your Startup folder there and starts
    it. The public link changes - the new one goes to Telegram.

    The old folder is not changed. If anything fails, run setup.ps1 there to
    turn the website back on as it was.

    Step 2. Once the website runs from the new folder - from there:

        cd D:\StockIntelligence
        powershell -ExecutionPolicy Bypass -File deploy\windows\user\move.ps1 -RemoveOld C:\Users\User4\StockIntelligence

    It checks that the new copy is running and that nothing runs from the
    old folder, lists what it will delete, asks, and deletes: the old folder,
    the market-history file that was kept outside it, the old copy of the
    tunnel program in your user folder, leftovers of earlier update checks
    and tests in your TEMP folder, and pip's download cache.

    The GitHub access key (.stock-intel in your user folder) stays where it
    is: it is tiny, and your user folder is private.

.PARAMETER To
    Step 1: the new folder. It must not exist yet, or be empty.

.PARAMETER RemoveOld
    Step 2: the old folder, to delete. Run from the new folder.

.PARAMETER Yes
    Step 2 without the "type DELETE" question.
#>
[CmdletBinding()]
param(
    [string]$To = "",
    [string]$RemoveOld = "",
    [int]$Port = 8000,
    [string]$StartupFolder = [Environment]::GetFolderPath("Startup"),
    [string]$Cloudflared = "",
    [switch]$Yes
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..\..")).Path.TrimEnd('\')
Set-Location $Root
$Py = Join-Path $Root ".venv\Scripts\python.exe"
$LegacyCloudflared = Join-Path $env:LOCALAPPDATA "StockIntelligence\cloudflared.exe"
$HistoryKey = "STOCK_INTEL_HISTORY_DB"

function Step($text) { Write-Host "`n== $text" -ForegroundColor Cyan }
function Done($text) { Write-Host "   $text" -ForegroundColor Green }
function Note($text) { Write-Host "   $text" -ForegroundColor Yellow }
function Fail($text) { Write-Host "`n$text" -ForegroundColor Red; exit 1 }

function Format-Size([double]$bytes) {
    if ($bytes -ge 1GB) { return "{0:N1} GB" -f ($bytes / 1GB) }
    return "{0:N0} MB" -f ($bytes / 1MB)
}

function Test-Inside([string]$path, [string]$folder) {
    return $path.StartsWith($folder.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)
}

# Files under a folder (all of them, hidden too), leaving out one subfolder.
function Get-Inventory([string]$folder, [string]$skip = "") {
    $count = 0; $bytes = [double]0
    if (Test-Path -LiteralPath $folder) {
        foreach ($file in Get-ChildItem -LiteralPath $folder -Recurse -Force -File -ErrorAction SilentlyContinue) {
            if ($skip -and (Test-Inside $file.FullName $skip)) { continue }
            $count++; $bytes += $file.Length
        }
    }
    return [pscustomobject]@{ Count = $count; Bytes = $bytes }
}

function Get-Size([string]$path) {
    if (-not (Test-Path -LiteralPath $path)) { return [double]0 }
    $item = Get-Item -LiteralPath $path -Force
    if (-not $item.PSIsContainer) { return [double]$item.Length }
    return (Get-Inventory $path).Bytes
}

function Get-Free([string]$path) {
    return [double](New-Object IO.DriveInfo([IO.Path]::GetPathRoot($path))).AvailableFreeSpace
}

# A native program's output and exit code, without PowerShell 5.1 turning its
# stderr into a terminating error.
function Invoke-Native([scriptblock]$block) {
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $out = @(& $block 2>&1 | ForEach-Object { "$_" } |
            Where-Object { $_ -and $_ -ne "System.Management.Automation.RemoteException" })
        $code = $LASTEXITCODE
    }
    finally { $ErrorActionPreference = $previous }
    return [pscustomobject]@{ Code = $code; Out = $out }
}

# Processes started from a folder - its Python, its keeper, a download -
# other than this script.
function Get-ProcessesIn([string]$folder) {
    $folder = $folder.TrimEnd('\')
    @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.ProcessId -ne $PID -and (
            ($_.ExecutablePath -and (Test-Inside $_.ExecutablePath $folder)) -or
            ($_.CommandLine -and $_.CommandLine.IndexOf($folder + '\', [StringComparison]::OrdinalIgnoreCase) -ge 0))
    })
}

function Show-Processes($list) {
    foreach ($process in $list) { Write-Host "     process $($process.ProcessId): $($process.CommandLine)" }
}

function Get-EnvLines([string]$file) {
    $list = [System.Collections.Generic.List[string]]::new()
    if (Test-Path -LiteralPath $file) { foreach ($line in @(Get-Content -LiteralPath $file)) { $list.Add([string]$line) } }
    return ,$list
}

function Get-EnvValueFrom([string]$file, [string]$key) {
    $lines = Get-EnvLines $file
    $line = $lines | Where-Object { $_ -match "^\s*$([regex]::Escape($key))\s*=" } | Select-Object -Last 1
    if (-not $line) { return "" }
    return ($line -split "=", 2)[1].Trim().Trim('"').Trim("'")
}

function Test-Healthy {
    try { return (Invoke-WebRequest "http://127.0.0.1:$Port/healthz" -UseBasicParsing -TimeoutSec 5).StatusCode -eq 200 }
    catch { return $false }
}

function Remove-Folder([string]$path) {
    for ($attempt = 1; $attempt -le 3 -and (Test-Path -LiteralPath $path); $attempt++) {
        try { Remove-Item -LiteralPath $path -Recurse -Force -ErrorAction Stop }
        catch { Start-Sleep -Seconds 2 }
    }
    return -not (Test-Path -LiteralPath $path)
}

if ($To -and $RemoveOld) { Fail "Use -To first; then, from the new folder, -RemoveOld." }
if (-not $To -and -not $RemoveOld) { Fail "Say where to move it, for example:  -To D:\StockIntelligence" }

# ============================================================================
# Step 1: copy to the new folder and run from there
# ============================================================================
if ($To) {
    $Target = [IO.Path]::GetFullPath($To).TrimEnd('\')
    $Drive = [IO.Path]::GetPathRoot($Target)
    $Keeper = Join-Path $Root "deploy\windows\user\keeper.ps1"
    $StopFile = Join-Path $Root "data\keeper.stop"
    $TempSkip = Join-Path $Root "data\tmp"
    $restartHere = "To run the website from $Root again:  powershell -ExecutionPolicy Bypass -File deploy\windows\user\setup.ps1"

    Step "Checking"
    if ($Target -ieq $Root -or (Test-Inside $Target $Root) -or (Test-Inside $Root $Target)) {
        Fail "The new folder must be separate from $Root - not the same, inside it, or around it."
    }
    if (-not (Test-Path -LiteralPath $Drive)) { Fail "There is no drive $Drive on this computer." }
    if ((Test-Path -LiteralPath $Target) -and @(Get-ChildItem -LiteralPath $Target -Force).Count -gt 0) {
        Fail "$Target already exists and is not empty. Choose a new folder, or empty that one first."
    }
    if (-not (Test-Path $Py)) { Fail "$Py is missing - run this from the project folder's deploy\windows\user." }

    # The market-history file, if .env keeps it outside the folder.
    $historyOutside = ""
    $historyBytes = [double]0
    $configured = Get-EnvValueFrom (Join-Path $Root ".env") $HistoryKey
    if ($configured -and (Test-Path -LiteralPath $configured)) {
        $full = [IO.Path]::GetFullPath($configured)
        if (-not (Test-Inside $full $Root)) {
            $historyOutside = $full
            foreach ($suffix in "", "-wal", "-shm") { $historyBytes += Get-Size "$full$suffix" }
        }
    }

    $size = (Get-Inventory $Root $TempSkip).Bytes
    $free = Get-Free $Target
    Done "to copy: $(Format-Size $size) from $Root"
    if ($historyOutside) { Done "and the market-history file $historyOutside ($(Format-Size $historyBytes))" }
    Done "free on $($Drive.TrimEnd('\')) $(Format-Size $free)"
    if ($free -lt $size + $historyBytes + 2GB) {
        Fail "Not enough free space on $Drive - $(Format-Size ($size + $historyBytes + 2GB)) needed (the copy, plus 2 GB to keep working)."
    }

    # Anything started by hand from this folder - a history download, say -
    # would be cut off mid-write: whoever started it stops it first.
    $others = @(Get-ProcessesIn $Root | Where-Object {
        $line = "$($_.CommandLine)"
        -not ($line.Contains($Keeper) -or $line -match "update\.ps1" -or $line -match "run\.py`"?\s+--(no-browser|stop)" -or
              $line -match "-m (pytest|pip)")
    })
    if ($others.Count -gt 0) {
        Show-Processes $others
        Fail "These run from $Root - stop them first (Ctrl+C in their windows; a history download continues where it stopped when you start it again later), then run this again. Nothing was changed."
    }

    Step "New folder $Target, private to $env:USERNAME"
    try { New-Item -ItemType Directory -Force -Path $Target | Out-Null }
    catch { Fail "Windows did not let this account create $Target ($($_.Exception.Message)). Ask the computer's owner for a folder on $Drive that you can write to, and use it with -To. Nothing was changed." }
    $me = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    # Only you, plus Windows itself (SYSTEM) and the computer's administrators.
    $allowed = @($me, "S-1-5-18", "S-1-5-32-544")
    $result = Invoke-Native { icacls $Target /inheritance:r /grant:r "*${me}:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F" }
    if ($result.Code) { Fail "Could not make $Target private: $($result.Out -join ' '). Nothing was changed in $Root." }
    $rules = (Get-Acl -LiteralPath $Target).GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])
    $extra = @($rules | Where-Object { $allowed -notcontains $_.IdentityReference.Value })
    if ($extra.Count -gt 0) { Fail "$Target still lets others in ($(@($extra | ForEach-Object { $_.IdentityReference.Value }) -join ', ')). Nothing was changed in $Root." }
    Done "only your account (and Windows/administrators) can open it"

    Step "Stopping the keeper, the public link and the dashboard here"
    $keepers = @(Get-ProcessesIn $Root | Where-Object { "$($_.CommandLine)".Contains($Keeper) })
    if ($keepers.Count -gt 0) {
        $asked = $false
        try { Set-Content -LiteralPath $StopFile -Value "move" -Encoding ASCII; $asked = $true }
        catch { Note "could not ask the keeper to stop ($($_.Exception.Message)) - stopping it directly" }
        if (-not $asked) { foreach ($process in $keepers) { Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue } }
    }
    # The keeper finishes an update in progress before it stops.
    $deadline = (Get-Date).AddMinutes(15)
    $told = $false
    while ($true) {
        $busy = @(Get-ProcessesIn $Root | Where-Object { $line = "$($_.CommandLine)"; $line.Contains($Keeper) -or $line -match "update\.ps1" })
        if ($busy.Count -eq 0) { break }
        if ((Get-Date) -gt $deadline) {
            Show-Processes $busy
            Fail "The keeper or an update is still running after 15 minutes. Try again later. $restartHere"
        }
        if (-not $told -and @($busy | Where-Object { "$($_.CommandLine)" -match "update\.ps1" }).Count -gt 0) {
            Note "waiting for an update in progress to finish (a few minutes)..."
            $told = $true
        }
        Start-Sleep -Seconds 2
    }
    Done "keeper stopped"

    $tunnelPaths = @($LegacyCloudflared, (Join-Path $Root "tools\cloudflared.exe"))
    $tunnels = @(Get-Process -Name cloudflared -ErrorAction SilentlyContinue | Where-Object { $_.Path -and ($tunnelPaths -contains $_.Path) })
    foreach ($tunnel in $tunnels) { Stop-Process -Id $tunnel.Id -Force -ErrorAction SilentlyContinue }
    if ($tunnels.Count -gt 0) { Done "public link stopped" }

    $result = Invoke-Native { & $Py run.py --stop --stop-wait 60 }
    Start-Sleep -Seconds 2
    $still = @(Get-ProcessesIn $Root)
    if ($still.Count -gt 0) {
        Show-Processes $still
        Fail "These still run from $Root - stop them, then run this again. $restartHere"
    }
    Remove-Item -LiteralPath $StopFile -Force -ErrorAction SilentlyContinue
    Done "dashboard stopped - the website is down until the new folder starts"

    Step "Copying (a few minutes)"
    $copy = Invoke-Native { robocopy $Root $Target /E /COPY:DAT /DCOPY:T /R:2 /W:2 /XJ /NP /NFL /NDL /XD $TempSkip }
    if ($copy.Code -ge 8) {
        $copy.Out | Select-Object -Last 12 | ForEach-Object { Write-Host "     $_" }
        Fail "Copying failed (robocopy code $($copy.Code)). Nothing was changed in $Root. $restartHere"
    }
    $source = Get-Inventory $Root $TempSkip
    $copied = Get-Inventory $Target
    if ($copied.Count -ne $source.Count -or $copied.Bytes -ne $source.Bytes) {
        Fail "The copy does not match: $($copied.Count) files / $(Format-Size $copied.Bytes) in $Target, $($source.Count) / $(Format-Size $source.Bytes) here. Nothing was changed in $Root. $restartHere"
    }
    Done "$($copied.Count) files, $(Format-Size $copied.Bytes) - identical"

    $NewPy = Join-Path $Target ".venv\Scripts\python.exe"
    $TargetEnv = Join-Path $Target ".env"
    $envLines = Get-EnvLines $TargetEnv
    $changed = @()

    if ($historyOutside) {
        Step "Market-history file"
        $dest = Join-Path $Target "data\market_history.db"
        if ((Test-Path -LiteralPath $dest) -and (Get-Size $dest) -ge $historyBytes) {
            Note "the folder had a bigger market-history file than $historyOutside - kept that one"
        }
        else {
            foreach ($suffix in "", "-wal", "-shm") {
                Remove-Item -LiteralPath "$dest$suffix" -Force -ErrorAction SilentlyContinue
                if (Test-Path -LiteralPath "$historyOutside$suffix") { Copy-Item -LiteralPath "$historyOutside$suffix" -Destination "$dest$suffix" }
            }
            Done "copied into $dest (the original is deleted in step 2)"
        }
        $kept = [System.Collections.Generic.List[string]]::new()
        foreach ($line in $envLines) { if ($line -notmatch "^\s*$HistoryKey\s*=") { $kept.Add($line) } }
        $envLines = $kept
        $changed += $HistoryKey
    }

    # Settings that name the old folder now name the new one.
    for ($i = 0; $i -lt $envLines.Count; $i++) {
        if ($envLines[$i].IndexOf($Root, [StringComparison]::OrdinalIgnoreCase) -ge 0) {
            $envLines[$i] = [regex]::Replace($envLines[$i], [regex]::Escape($Root), $Target.Replace('$', '$$'), "IgnoreCase")
            $changed += ($envLines[$i] -split "=", 2)[0].Trim()
        }
    }
    if ($changed.Count -gt 0) {
        [IO.File]::WriteAllLines($TargetEnv, [string[]]$envLines, (New-Object Text.UTF8Encoding($false)))
        Done ".env in the new folder updated: $($changed -join ', ')"
    }

    # A copied environment normally works where it lands; if not, a new one.
    $check = Invoke-Native { & $NewPy -c "import sys, fastapi, uvicorn, httpx; print(sys.prefix)" }
    $expected = Join-Path $Target ".venv"
    $prefix = "$(@($check.Out) | Select-Object -Last 1)".Trim()
    if ($check.Code -or $prefix -ine $expected) {
        Note "the copied Python environment does not work from the new folder - setup.ps1 creates a fresh one (needs the internet, a few minutes)"
        if (-not (Remove-Folder $expected)) { Fail "Could not remove $expected. $restartHere" }
    }

    if (-not $Cloudflared) {
        $Cloudflared = Join-Path $Target "tools\cloudflared.exe"
        $oldTunnelProgram = Join-Path $Root "tools\cloudflared.exe"
        if (-not (Test-Path -LiteralPath $Cloudflared) -and -not (Test-Path -LiteralPath $oldTunnelProgram) -and (Test-Path -LiteralPath $LegacyCloudflared)) {
            New-Item -ItemType Directory -Force -Path (Split-Path $Cloudflared) | Out-Null
            Copy-Item -LiteralPath $LegacyCloudflared -Destination $Cloudflared
            Done "tunnel program copied into $(Split-Path $Cloudflared)"
        }
    }

    Step "Starting it from $Target"
    # setup.ps1 and everything it starts keep temporary files on the new drive.
    $newTemp = Join-Path $Target "data\tmp"
    New-Item -ItemType Directory -Force -Path $newTemp | Out-Null
    $env:TEMP = $newTemp; $env:TMP = $newTemp; $env:PIP_CACHE_DIR = Join-Path $newTemp "pip-cache"
    Set-Location $Target
    & (Join-Path $PSHOME "powershell.exe") -NoProfile -ExecutionPolicy Bypass -File (Join-Path $Target "deploy\windows\user\setup.ps1") `
        -Port $Port -StartupFolder $StartupFolder -Cloudflared $Cloudflared
    if ($LASTEXITCODE) {
        Fail "setup.ps1 in $Target did not finish - see above. $Root is unchanged. $restartHere"
    }
    $left = @(Get-ProcessesIn $Root)
    if ($left.Count -gt 0) { Show-Processes $left; Note "something still runs from $Root (above)" }

    Write-Host ""
    Write-Host "Moved. The website now runs from $Target." -ForegroundColor Green
    Write-Host "The link changed: the new one is in your Telegram (and data\logs\public-link.txt)."
    Write-Host ""
    Write-Host "Step 2 - once the new link works, delete the old copy from this window:" -ForegroundColor Cyan
    Write-Host "  cd $Target"
    Write-Host "  powershell -ExecutionPolicy Bypass -File deploy\windows\user\move.ps1 -RemoveOld `"$Root`""
    exit 0
}

# ============================================================================
# Step 2: delete the old copy and the system's leftovers on that drive
# ============================================================================
$Old = [IO.Path]::GetFullPath($RemoveOld).TrimEnd('\')
$OldDrive = [IO.Path]::GetPathRoot($Old)

Step "Checking"
if ($Old -ieq $Root -or (Test-Inside $Old $Root) -or (Test-Inside $Root $Old)) {
    Fail "Run this from the NEW folder and name the OLD one: $Root is the copy in use."
}
if (-not (Test-Path -LiteralPath $Old)) { Fail "$Old does not exist - nothing to delete." }
foreach ($marker in "run.py", "backend\market_data", "deploy\windows\user\keeper.ps1") {
    if (-not (Test-Path -LiteralPath (Join-Path $Old $marker))) { Fail "$Old does not look like a copy of this system (no $marker) - not deleting it." }
}
if (-not (Test-Healthy)) { Fail "The dashboard is not answering on port $Port - finish step 1 first (or wait a minute and try again)." }
$pidRecord = Join-Path $Root "data\stock_intelligence.db.pid"
$runningHere = $false
if (Test-Path $pidRecord) {
    try {
        $info = Get-Content $pidRecord -Raw | ConvertFrom-Json
        $process = Get-Process -Id ([int]$info.pid) -ErrorAction SilentlyContinue
        $runningHere = [bool]($process -and $process.ProcessName -like "python*")
    } catch { }
}
if (-not $runningHere) { Fail "The dashboard answering is not the one in $Root - finish step 1 first." }
$shortcut = Join-Path $StartupFolder "Stock Intelligence keeper.lnk"
if (Test-Path -LiteralPath $shortcut) {
    $linkArguments = "$((New-Object -ComObject WScript.Shell).CreateShortcut($shortcut).Arguments)"
    if ($linkArguments.IndexOf($Old + '\', [StringComparison]::OrdinalIgnoreCase) -ge 0) {
        Fail "The keeper in your Startup folder still starts $Old - run setup.ps1 here first:  powershell -ExecutionPolicy Bypass -File deploy\windows\user\setup.ps1"
    }
}
$newDb = Join-Path $Root "data\stock_intelligence.db"
$oldDb = Join-Path $Old "data\stock_intelligence.db"
if ((Test-Path $oldDb) -and (Get-Size $newDb) -lt 0.5 * (Get-Size $oldDb)) {
    Fail "The database here ($(Format-Size (Get-Size $newDb))) is much smaller than the old one ($(Format-Size (Get-Size $oldDb))) - not deleting anything."
}
$running = @(Get-ProcessesIn $Old)
if ($running.Count -gt 0) {
    Show-Processes $running
    Fail "These still run from $Old - stop them first (Ctrl+C in their windows)."
}
Done "the website runs from $Root; nothing runs from $Old"

# What goes.
$doomed = [System.Collections.Generic.List[object]]::new()
$doomed.Add([pscustomobject]@{ Path = $Old; What = "the old copy" })
$oldHistory = Get-EnvValueFrom (Join-Path $Old ".env") $HistoryKey
if ($oldHistory -and (Test-Path -LiteralPath $oldHistory)) {
    $full = [IO.Path]::GetFullPath($oldHistory)
    $inUse = Get-EnvValueFrom (Join-Path $Root ".env") $HistoryKey
    $copiedHere = Test-Path -LiteralPath (Join-Path $Root "data\market_history.db")
    if (-not (Test-Inside $full $Old) -and -not (Test-Inside $full $Root) -and -not $inUse -and $copiedHere) {
        foreach ($suffix in "", "-wal", "-shm") {
            if (Test-Path -LiteralPath "$full$suffix") { $doomed.Add([pscustomobject]@{ Path = "$full$suffix"; What = "market history, now in $Root\data" }) }
        }
    }
}
$tunnelHere = Join-Path $Root "tools\cloudflared.exe"
if ((Test-Path -LiteralPath $LegacyCloudflared) -and (Test-Path -LiteralPath $tunnelHere)) {
    $legacyRunning = @(Get-Process -Name cloudflared -ErrorAction SilentlyContinue | Where-Object { $_.Path -ieq $LegacyCloudflared })
    if ($legacyRunning.Count -eq 0) { $doomed.Add([pscustomobject]@{ Path = (Split-Path $LegacyCloudflared); What = "old copy of the tunnel program" }) }
}
foreach ($folder in @(Get-ChildItem -LiteralPath $env:TEMP -Directory -Filter "stock-intel-update-*" -ErrorAction SilentlyContinue)) {
    $doomed.Add([pscustomobject]@{ Path = $folder.FullName; What = "leftover update check" })
}

Write-Host ""
foreach ($item in $doomed) { Write-Host ("   {0,9}  {1}  ({2})" -f (Format-Size (Get-Size $item.Path)), $item.Path, $item.What) }
Write-Host "             and pytest's temporary folders and pip's download cache in your TEMP / user folder"
if (-not $Yes) {
    Write-Host ""
    $answer = Read-Host "Type DELETE to delete these"
    if ($answer -cne "DELETE") { Fail "Nothing deleted." }
}

Step "Deleting"
$freeBefore = Get-Free $Old
Set-Location $Root
foreach ($item in $doomed) {
    $gone = $true
    if ((Get-Item -LiteralPath $item.Path -Force).PSIsContainer) { $gone = Remove-Folder $item.Path }
    else { try { Remove-Item -LiteralPath $item.Path -Force -ErrorAction Stop } catch { $gone = $false } }
    if ($gone) { Done "deleted $($item.Path)" }
    elseif ($item.Path -eq $Old -and @(Get-ChildItem -LiteralPath $Old -Force -ErrorAction SilentlyContinue).Count -eq 0) {
        Note "$Old is empty but still open in another window (as its current folder) - close that window, then: Remove-Item `"$Old`""
    }
    else { Note "could not delete everything in $($item.Path) - something still uses it; close it and run this again" }
}
foreach ($item in $doomed) {
    # The folder the market-history file was moved out of, if now empty.
    if ($item.What -like "market history*") {
        $parent = Split-Path $item.Path
        if ((Test-Path -LiteralPath $parent) -and @(Get-ChildItem -LiteralPath $parent -Force).Count -eq 0) { Remove-Item -LiteralPath $parent -Force }
    }
}

# Python may keep these in its own private copy of your user folder (the
# Microsoft Store Python does), so Python deletes them.
$cleanup = "import getpass, os, shutil, tempfile; shutil.rmtree(os.path.join(tempfile.gettempdir(), 'pytest-of-' + getpass.getuser()), ignore_errors=True)"
$null = Invoke-Native { & $Py -c $cleanup }
$null = Invoke-Native { & $Py -m pip cache purge }
Done "cleared pytest's temporary folders and pip's download cache"

$git = (Get-Command git -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1).Source
if ($git) { $null = Invoke-Native { & $git -C $Root worktree prune } }

$freeAfter = Get-Free $Old
Write-Host ""
Write-Host "Done: $(Format-Size ([Math]::Max(0, $freeAfter - $freeBefore))) freed on $OldDrive - $(Format-Size $freeAfter) free there now." -ForegroundColor Green
