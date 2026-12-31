#Requires -Version 5.1
param(
    [switch]$NoStart
)
Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$BridgeDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$VbsPath   = Join-Path $BridgeDir "launch-watcher.vbs"
$TaskName  = "AgyBridgeWatcher"

if (-not (Test-Path $VbsPath)) {
    throw "Missing $VbsPath"
}

$wscript = Join-Path $env:SystemRoot "System32\wscript.exe"
$action  = New-ScheduledTaskAction -Execute $wscript -Argument "//B //NoLogo `"$VbsPath`"" -WorkingDirectory $BridgeDir
$userId  = "$env:USERDOMAIN\$env:USERNAME"
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $userId
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 `
    -RestartInterval ([TimeSpan]::FromMinutes(1))
$principal = New-ScheduledTaskPrincipal -UserId $userId -LogonType Interactive -RunLevel Limited

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Principal $principal `
    -Description "Hidden watcher that auto-starts agy-bridge when Antigravity desktop app opens." `
    -Force | Out-Null

Write-Host "[OK] Registered Task Scheduler task '$TaskName' (AtLogOn for $userId, hidden, no admin)." -ForegroundColor Green

if (-not $NoStart) {
    Start-ScheduledTask -TaskName $TaskName
    Start-Sleep -Seconds 2
    Write-Host "[OK] Started '$TaskName'." -ForegroundColor Green
}
