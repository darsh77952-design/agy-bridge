#Requires -Version 5.1
# Rotates BRIDGE_SECRET in .env, restarts server.py, confirms old key -> 401 and new key -> 200,
# and copies the new connector URL to the Windows clipboard ONLY (never printed).
Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$BridgeDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PythonExe = Join-Path $BridgeDir ".venv\Scripts\python.exe"
$ServerPy  = Join-Path $BridgeDir "server.py"
$EnvFile   = Join-Path $BridgeDir ".env"

if (-not (Test-Path $PythonExe)) {
    throw "Missing venv python: $PythonExe"
}
if (-not (Test-Path $EnvFile)) {
    throw "Missing .env file: $EnvFile"
}

function Read-EnvValue {
    param([string]$Key)
    $line = Get-Content $EnvFile -Encoding UTF8 | Where-Object { $_ -match "^$Key=(.*)$" } | Select-Object -First 1
    if (-not $line) { return "" }
    return ($line -replace "^$Key=", "").Trim()
}

$oldSecret = Read-EnvValue -Key "BRIDGE_SECRET"
$domain    = (Read-EnvValue -Key "NGROK_DOMAIN") -replace '^https?://', ''
$domain    = $domain.TrimEnd("/")
$portStr   = Read-EnvValue -Key "BRIDGE_PORT"
$port      = if ($portStr) { [int]$portStr } else { 8787 }

& $PythonExe $ServerPy --rotate-key
if ($LASTEXITCODE -ne 0) {
    throw "Failed to rotate BRIDGE_SECRET."
}

$newSecret = Read-EnvValue -Key "BRIDGE_SECRET"
if (-not $newSecret -or $newSecret -eq $oldSecret) {
    throw "Rotation did not produce a new BRIDGE_SECRET."
}

# Copy new URL to clipboard ONLY.
$baseUrl = if ($domain) { "https://$domain" } else { "http://127.0.0.1:$port" }
$newUrl  = "$baseUrl/mcp?key=$newSecret"
Set-Clipboard -Value $newUrl
Write-Host "[OK] Rotated BRIDGE_SECRET in .env and copied new connector URL to clipboard (not printed)." -ForegroundColor Green

# Restart server.py cleanly (without /T so sidecar workers stay untouched).
$watcherPattern = [regex]::Escape((Join-Path $BridgeDir "watcher.ps1"))
$serverPattern  = [regex]::Escape((Join-Path $BridgeDir "server.py"))
$watcherRunning = [bool](Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -match $watcherPattern })

$srvProcs = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -match $serverPattern }
if ($srvProcs) {
    foreach ($sp in $srvProcs) {
        Stop-Process -Id $sp.ProcessId -Force -ErrorAction SilentlyContinue
    }
    Write-Host "[INFO] Stopped running server.py so it restarts with the new secret." -ForegroundColor Cyan
    if (-not $watcherRunning) {
        Start-Process -FilePath $PythonExe `
            -ArgumentList @($ServerPy, "--host", "127.0.0.1", "--port", "$port") `
            -WorkingDirectory $BridgeDir `
            -WindowStyle Hidden | Out-Null
    }
    # Wait up to 15s for server.py to come back up.
    $ready = $false
    for ($i = 0; $i -lt 30; $i++) {
        if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) {
            $ready = $true; break
        }
        Start-Sleep -Milliseconds 500
    }
    if ($ready) {
        $oldOk = $false; $newOk = $false
        $body = '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
        try {
            $null = Invoke-WebRequest -Uri "http://127.0.0.1:$port/mcp?key=$oldSecret" -Method Post -ContentType "application/json" -Headers @{ Accept = "application/json, text/event-stream" } -Body $body -TimeoutSec 5 -UseBasicParsing
        } catch {
            if ($_.Exception.Response -and ([int]$_.Exception.Response.StatusCode -eq 401)) { $oldOk = $true }
        }
        try {
            $r = Invoke-WebRequest -Uri "http://127.0.0.1:$port/mcp?key=$newSecret" -Method Post -ContentType "application/json" -Headers @{ Accept = "application/json, text/event-stream" } -Body $body -TimeoutSec 5 -UseBasicParsing
            if ([int]$r.StatusCode -eq 200) { $newOk = $true }
        } catch {}
        Write-Host "[CHECK] Old key -> 401: $oldOk | New key -> 200: $newOk" -ForegroundColor $(if ($oldOk -and $newOk) { "Green" } else { "Yellow" })
    } else {
        Write-Warning "Server did not come back up on port $port within 15s; run .\status-bridge.ps1."
    }
} else {
    Write-Host "[INFO] server.py is not currently running; new secret will be used on next start." -ForegroundColor DarkGray
}

Write-Host "Reconnect your Gemini Web Custom MCP Connector by pasting from your clipboard." -ForegroundColor Yellow
