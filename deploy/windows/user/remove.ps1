<#
.SYNOPSIS
    Undo setup.ps1: stop the keeper, the public link and the dashboard, and
    take the keeper out of your Startup folder.

.DESCRIPTION
    Run in normal PowerShell from the project folder:

        powershell -ExecutionPolicy Bypass -File deploy\windows\user\remove.ps1

    The code, the database, the settings and the password are left exactly as
    they are; run setup.ps1 again to turn it back on.
#>
[CmdletBinding()]
param(
    [string]$Cloudflared = "",
    [string]$StartupFolder = [Environment]::GetFolderPath("Startup")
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
$Keeper = Join-Path $PSScriptRoot "keeper.ps1"
$StopFile = Join-Path $Root "data\keeper.stop"

function Get-KeeperProcesses {
    @(Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine.Contains($Keeper) })
}

$shortcut = Join-Path $StartupFolder "Stock Intelligence keeper.lnk"
if (Test-Path $shortcut) { Remove-Item $shortcut -Force; Write-Host "removed the keeper from your Startup folder" }

if (@(Get-KeeperProcesses).Count -gt 0) {
    Set-Content -Path $StopFile -Value "remove" -Encoding ASCII
    for ($i = 0; $i -lt 60 -and @(Get-KeeperProcesses).Count -gt 0; $i++) { Start-Sleep -Seconds 1 }
    foreach ($process in Get-KeeperProcesses) { Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue }
    Write-Host "stopped the keeper"
}
Remove-Item $StopFile -Force -ErrorAction SilentlyContinue

$tunnels = @(Get-Process -Name ([IO.Path]::GetFileNameWithoutExtension($Cloudflared)) -ErrorAction SilentlyContinue |
    Where-Object { $_.Path -and ($_.Path -ieq $Cloudflared) })
foreach ($tunnel in $tunnels) { Stop-Process -Id $tunnel.Id -Force -ErrorAction SilentlyContinue }
if ($tunnels.Count -gt 0) { Write-Host "stopped the public link" }

$py = Join-Path $Root ".venv\Scripts\python.exe"
if (Test-Path $py) { & $py run.py --stop }
Write-Host "Done. Your data in data\ is untouched; run setup.ps1 to turn it back on."
