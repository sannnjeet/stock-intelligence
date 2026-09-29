<#
.SYNOPSIS
    Remove the scheduled tasks install.ps1 created, and stop the dashboard.

.DESCRIPTION
    Run in PowerShell as Administrator from the project folder:

        powershell -ExecutionPolicy Bypass -File deploy\windows\uninstall.ps1

    The code, the database, the settings and the password are left exactly as
    they are; run install.ps1 again to go back to running it as a service.
#>
$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
Set-Location $Root

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Run this in PowerShell as Administrator."
}

foreach ($task in @("StockIntelligence-Update", "StockIntelligence")) {
    if (Get-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $task -Confirm:$false
        Write-Host "removed scheduled task $task"
    }
}
$py = Join-Path $Root ".venv\Scripts\python.exe"
if (Test-Path $py) { & $py run.py --stop }
Write-Host "Done. Your data in data\ is untouched."
