#Requires -Version 5.1
Set-StrictMode -Version Latest
$ErrorActionPreference = "Continue"

$BridgeDir  = Split-Path -Parent $MyInvocation.MyCommand.Path
$LogsDir    = Join-Path $BridgeDir "logs"
$StopSignal = Join-Path $LogsDir "watcher.stop"
$TaskName   = "AgyBridgeWatcher"

New-Item -ItemType Directory -Path $LogsDir -Force | Out-Null
Set-Content -Path $StopSignal -Value "stop" -Encoding ASCII

$WatcherPattern = [regex]::Escape((Join-Path $BridgeDir "watcher.ps1"))
$ServerPattern  = [regex]::Escape((Join-Path $BridgeDir "server.py"))

# Wait briefly for watcher to shut down gracefully.
for ($i = 0; $i -lt 10; $i++) {
    $wp = Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -match $WatcherPattern }
    if (-not $wp) { break }
    Start-Sleep -Milliseconds 500
}

# Force-stop any remaining watcher / bridge server / ngrok.
Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -match $WatcherPattern } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -match $ServerPattern } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

Get-Process -Name "ngrok" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Remove-Item $StopSignal -Force -ErrorAction SilentlyContinue

$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($existing) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "[OK] Unregistered Task Scheduler task '$TaskName' and stopped bridge." -ForegroundColor Green
} else {
    Write-Host "[INFO] Task '$TaskName' was not registered; cleaned up any running processes." -ForegroundColor Yellow
}
