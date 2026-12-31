#Requires -Version 5.1
# Status check for agy-bridge (never prints BRIDGE_SECRET or full `?key=` URL).
Set-StrictMode -Version Latest
$ErrorActionPreference = "Continue"

$BridgeDir   = Split-Path -Parent $MyInvocation.MyCommand.Path
$LogsDir     = Join-Path $BridgeDir "logs"
$EnvFile     = Join-Path $BridgeDir ".env"
$StatusFile  = Join-Path $LogsDir "status.json"
$WatcherLog  = Join-Path $LogsDir "watcher.log"
$ServerLog   = Join-Path $LogsDir "server.log"
$MetricsFile = Join-Path $LogsDir "metrics.jsonl"
$TaskName    = "AgyBridgeWatcher"

$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
Write-Host "=== Task Scheduler ($TaskName) ===" -ForegroundColor Cyan
if ($task) {
    $info = Get-ScheduledTaskInfo -TaskName $TaskName -ErrorAction SilentlyContinue
    Write-Host "  Registered: True | State: $($task.State) | LastResult: $($info.LastTaskResult) | LastRun: $($info.LastRunTime)"
} else {
    Write-Host "  Registered: False"
}

$watcherPattern = [regex]::Escape((Join-Path $BridgeDir "watcher.ps1"))
$watcherProcs = Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -match $watcherPattern }
$appProcs = @(Get-Process -Name "Antigravity" -ErrorAction SilentlyContinue)
$workerProcs = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -match 'worker\.py' })
$workerPids = @($workerProcs | ForEach-Object { $_.ProcessId })
$activeWorkers = @($workerProcs | Where-Object { $workerPids -notcontains $_.ParentProcessId })
$modelsFile = Join-Path $BridgeDir "models.json"
$modelsSummary = "(missing)"
if (Test-Path $modelsFile) {
    try {
        $m = Get-Content $modelsFile -Raw -Encoding UTF8 | ConvertFrom-Json
        $pairs = @()
        foreach ($prop in $m.tiers.PSObject.Properties) { $pairs += "$($prop.Name)=$($prop.Value)" }
        $modelsSummary = "$($pairs -join ', ') (default=$($m.default_tier), quick=$($m.quick_tier))"
    } catch {
        $modelsSummary = "(invalid JSON)"
    }
}
$ngProcs  = @(Get-Process -Name "ngrok" -ErrorAction SilentlyContinue)
$l8787    = Get-NetTCPConnection -LocalPort 8787 -State Listen -ErrorAction SilentlyContinue

Write-Host "=== Processes ===" -ForegroundColor Cyan
Write-Host "  Watcher running : $([bool]$watcherProcs) $(if ($watcherProcs) { "(PID: $(($watcherProcs | ForEach-Object { $_.ProcessId }) -join ', '))" })"
Write-Host "  Antigravity app : $($appProcs.Count -gt 0) ($($appProcs.Count) Antigravity.exe procs)"
Write-Host "  Sidecar workers : $($activeWorkers.Count) active ($($workerProcs.Count) procs)"
Write-Host "  Model tiers     : $modelsSummary"
Write-Host "  Port 8787 listen: $([bool]$l8787) $(if ($l8787) { "(PID: $($l8787.OwningProcess))" })"
Write-Host "  ngrok running   : $($ngProcs.Count -gt 0) $(if ($ngProcs) { "(PID: $(($ngProcs | ForEach-Object { $_.Id }) -join ', '))" })"

if (Test-Path $StatusFile) {
    Write-Host "=== Watcher status.json ===" -ForegroundColor Cyan
    Get-Content $StatusFile -Raw
}

# Check ngrok request inspection is disabled (0 captured requests).
$l4040 = Get-NetTCPConnection -LocalPort 4040 -State Listen -ErrorAction SilentlyContinue
if ($l4040) {
    try {
        $resp = Invoke-RestMethod -Uri "http://127.0.0.1:4040/api/requests/http" -TimeoutSec 2
        Write-Host "  ngrok inspect requests captured: $($resp.requests.Count) (should be 0)"
    } catch {
        Write-Host "  ngrok 4040 API unreachable"
    }
}

# Check public tunnel reachability (unauthenticated POST should return 401 JSON).
$domain = ""
if (Test-Path $EnvFile) {
    $line = Get-Content $EnvFile -Encoding UTF8 | Where-Object { $_ -match '^NGROK_DOMAIN=(.+)$' } | Select-Object -First 1
    if ($line) { $domain = ($line -replace '^NGROK_DOMAIN=', '').Trim() -replace '^https?://', '' }
}
if ($domain) {
    Write-Host "=== Public endpoint check (no key sent) ===" -ForegroundColor Cyan
    try {
        $null = Invoke-WebRequest -Uri "https://$domain/mcp" -Method Post -ContentType "application/json" -Body '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' -TimeoutSec 6 -UseBasicParsing
        Write-Host "  [WARN] Unexpected 200 without key!" -ForegroundColor Red
    } catch {
        $code = $null
        if ($_.Exception.Response) { $code = [int]$_.Exception.Response.StatusCode }
        if ($code -eq 401) {
            Write-Host "  [OK] https://$domain/mcp -> HTTP 401 (tunnel up & auth enforced)" -ForegroundColor Green
        } else {
            Write-Host "  [WARN] https://$domain/mcp -> HTTP $code ($($_.Exception.Message))" -ForegroundColor Yellow
        }
    }
}

$jobsDir = Join-Path $BridgeDir "jobs"
$jobFiles = @(Get-ChildItem $jobsDir -Filter "*.json" -ErrorAction SilentlyContinue)
$runningJobs = 0
foreach ($jf in $jobFiles) {
    try { if ((Get-Content $jf.FullName -Raw | ConvertFrom-Json).status -eq "running") { $runningJobs++ } } catch {}
}
Write-Host "=== Jobs & Metrics ===" -ForegroundColor Cyan
Write-Host "  Total jobs: $($jobFiles.Count) | Running: $runningJobs"
if (Test-Path $MetricsFile) {
    $mCount = (Get-Content $MetricsFile -Encoding UTF8 | Measure-Object -Line).Lines
    Write-Host "  Metrics entries: $mCount (in logs\metrics.jsonl)"
    Get-Content $MetricsFile -Tail 5 -Encoding UTF8 | ForEach-Object { Write-Host "    $_" }
}

if (Test-Path $WatcherLog) {
    Write-Host "=== Recent watcher.log ===" -ForegroundColor Cyan
    Get-Content $WatcherLog -Tail 8 -Encoding UTF8 | ForEach-Object { Write-Host "  $_" }
}
if (Test-Path $ServerLog) {
    Write-Host "=== Recent server.log ===" -ForegroundColor Cyan
    Get-Content $ServerLog -Tail 5 -Encoding UTF8 | ForEach-Object { Write-Host "  $_" }
}
