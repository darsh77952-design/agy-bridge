#Requires -Version 5.1
param([switch]$ShowKey)
Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$BridgeDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PythonExe = Join-Path $BridgeDir ".venv\Scripts\python.exe"
$ServerPy  = Join-Path $BridgeDir "server.py"
$EnvFile   = Join-Path $BridgeDir ".env"

if (-not (Test-Path $PythonExe)) {
    $sysPy = Get-Command python -ErrorAction SilentlyContinue
    if (-not $sysPy) {
        throw "Python executable not found. Create .venv in $BridgeDir and install requirements.txt."
    }
    $PythonExe = $sysPy.Source
}

# Ensure .env exists and contains a 48-byte URL-safe BRIDGE_SECRET.
& $PythonExe $ServerPy --ensure-env
if ($LASTEXITCODE -ne 0) {
    throw "Failed to initialize .env secret."
}

# Parse .env into a local hashtable without exposing secrets in process-wide profiles.
$Cfg = @{}
foreach ($line in Get-Content $EnvFile -Encoding UTF8) {
    $trim = $line.Trim()
    if (-not $trim -or $trim.StartsWith("#")) { continue }
    $eq = $trim.IndexOf("=")
    if ($eq -lt 1) { continue }
    $k = $trim.Substring(0, $eq).Trim()
    $v = $trim.Substring($eq + 1).Trim()
    if (($v.StartsWith('"') -and $v.EndsWith('"')) -or ($v.StartsWith("'") -and $v.EndsWith("'"))) {
        if ($v.Length -ge 2) { $v = $v.Substring(1, $v.Length - 2) }
    }
    $Cfg[$k] = $v
}

$BridgeSecret = if ($env:BRIDGE_SECRET) { $env:BRIDGE_SECRET } else { $Cfg["BRIDGE_SECRET"] }
$Port = if ($env:BRIDGE_PORT) { [int]$env:BRIDGE_PORT } elseif ($Cfg.ContainsKey("BRIDGE_PORT") -and $Cfg["BRIDGE_PORT"]) { [int]$Cfg["BRIDGE_PORT"] } else { 8787 }
$NgrokDomain = if ($env:NGROK_DOMAIN) { $env:NGROK_DOMAIN } elseif ($Cfg.ContainsKey("NGROK_DOMAIN")) { $Cfg["NGROK_DOMAIN"] } else { "" }
$NgrokDomain = $NgrokDomain -replace '^https?://', ''
$NgrokDomain = $NgrokDomain.TrimEnd("/")

if (-not $BridgeSecret) {
    throw "BRIDGE_SECRET is missing from .env."
}

# Warn if the hidden watcher already manages the bridge.
$WatcherPattern = [regex]::Escape((Join-Path $BridgeDir "watcher.ps1"))
$WatcherActive = Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -match $WatcherPattern }
if ($WatcherActive) {
    Write-Warning "AgyBridgeWatcher is currently running in the background. Run .\status-bridge.ps1 or .\uninstall-autostart.ps1 before launching manually."
    exit 1
}

function Find-TunnelExecutable {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [string[]]$ExtraPaths = @()
    )
    $cmd = Get-Command $Name -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    foreach ($p in $ExtraPaths) {
        if (Test-Path $p) { return (Resolve-Path $p).Path }
    }
    $wingetPkgs = Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Packages"
    if (Test-Path $wingetPkgs) {
        $hit = Get-ChildItem $wingetPkgs -Filter "$Name.exe" -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($hit) { return $hit.FullName }
    }
    return $null
}

# Choose tunnel backend before spawning the server.
$NgrokExe = Find-TunnelExecutable -Name "ngrok" -ExtraPaths @(
    (Join-Path $env:LOCALAPPDATA "Microsoft\WindowsApps\ngrok.exe"),
    (Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Links\ngrok.exe"),
    (Join-Path $env:LOCALAPPDATA "ngrok\ngrok.exe"),
    (Join-Path $env:ProgramFiles "ngrok\ngrok.exe"),
    (Join-Path ${env:ProgramFiles(x86)} "ngrok\ngrok.exe")
)
$CloudflaredExe = Find-TunnelExecutable -Name "cloudflared" -ExtraPaths @(
    (Join-Path $env:LOCALAPPDATA "Microsoft\WindowsApps\cloudflared.exe"),
    (Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Links\cloudflared.exe"),
    (Join-Path $env:ProgramFiles "cloudflared\cloudflared.exe"),
    (Join-Path ${env:ProgramFiles(x86)} "cloudflared\cloudflared.exe"),
    (Join-Path $env:LOCALAPPDATA "cloudflared\cloudflared.exe")
)

$TunnelMode = $null
if ($NgrokDomain) {
    if ($NgrokExe) {
        $TunnelMode = "ngrok"
    } else {
        Write-Warning "NGROK_DOMAIN is set in .env ($NgrokDomain), but 'ngrok' was not found."
        if ($CloudflaredExe) {
            Write-Warning "Falling back to cloudflared quick tunnel."
            $TunnelMode = "cloudflared"
        }
    }
} elseif ($CloudflaredExe) {
    $TunnelMode = "cloudflared"
}

if (-not $TunnelMode) {
    Write-Host ""
    Write-Host "No tunnel binary found (cloudflared or ngrok)." -ForegroundColor Yellow
    Write-Host "Install one of the following, then re-run .\start-bridge.ps1:" -ForegroundColor Cyan
    Write-Host "  winget install Cloudflare.cloudflared"
    Write-Host "  # OR"
    Write-Host "  winget install Ngrok.Ngrok"
    Write-Host ""
    Write-Host "Server was NOT started. Local secret is already ready in $EnvFile."
    exit 1
}

$ServerProc = $null
$TunnelProc = $null
$TunnelLog  = Join-Path $env:TEMP ("agy-bridge-tunnel-{0}.log" -f ([guid]::NewGuid().ToString("N")))
$TunnelErr  = Join-Path $env:TEMP ("agy-bridge-tunnel-{0}.err" -f ([guid]::NewGuid().ToString("N")))

function Stop-BridgeProcess {
    param($Proc)
    if ($null -ne $Proc -and -not $Proc.HasExited) {
        try {
            & taskkill.exe /PID $Proc.Id /T /F | Out-Null
        } catch {
            try { Stop-Process -Id $Proc.Id -Force -ErrorAction SilentlyContinue } catch {}
        }
    }
}

try {
    Write-Host "Starting local MCP bridge on http://127.0.0.1:$Port/mcp ..." -ForegroundColor Cyan
    $ServerProc = Start-Process -FilePath $PythonExe `
        -ArgumentList @($ServerPy, "--host", "127.0.0.1", "--port", "$Port") `
        -WorkingDirectory $BridgeDir `
        -PassThru -NoNewWindow

    # Wait up to 15s for the local server socket to listen.
    $ready = $false
    for ($i = 0; $i -lt 30; $i++) {
        if ($ServerProc.HasExited) {
            throw "server.py exited unexpectedly with code $($ServerProc.ExitCode)."
        }
        try {
            $client = New-Object System.Net.Sockets.TcpClient
            $iar = $client.BeginConnect("127.0.0.1", $Port, $null, $null)
            if ($iar.AsyncWaitHandle.WaitOne(250, $false) -and $client.Connected) {
                $client.EndConnect($iar)
                $client.Close()
                $ready = $true
                break
            }
            $client.Close()
        } catch {}
        Start-Sleep -Milliseconds 300
    }
    if (-not $ready) {
        throw "Timed out waiting for server.py to listen on 127.0.0.1:$Port."
    }

    $PublicBaseUrl = $null
    if ($TunnelMode -eq "ngrok") {
        Write-Host "Starting ngrok tunnel for https://$NgrokDomain ..." -ForegroundColor Cyan
        $TunnelProc = Start-Process -FilePath $NgrokExe `
            -ArgumentList @("http", "http://127.0.0.1:$Port", "--url=https://$NgrokDomain", "--inspect=false", "--log=stdout", "--log-format=logfmt") `
            -PassThru -NoNewWindow `
            -RedirectStandardOutput $TunnelLog `
            -RedirectStandardError $TunnelErr

        for ($i = 0; $i -lt 40; $i++) {
            if ($TunnelProc.HasExited) {
                $outText = if (Test-Path $TunnelLog) { Get-Content $TunnelLog -Raw -ErrorAction SilentlyContinue } else { "" }
                $errText = if (Test-Path $TunnelErr) { Get-Content $TunnelErr -Raw -ErrorAction SilentlyContinue } else { "" }
                throw "ngrok exited immediately: $errText $outText"
            }
            $combined = ""
            if (Test-Path $TunnelLog) { $combined += (Get-Content $TunnelLog -Raw -ErrorAction SilentlyContinue) }
            if ($combined -match "started tunnel") {
                break
            }
            Start-Sleep -Milliseconds 300
        }
        $PublicBaseUrl = "https://$NgrokDomain"
    } else {
        Write-Host "Starting cloudflared quick tunnel to http://127.0.0.1:$Port ..." -ForegroundColor Cyan
        $TunnelProc = Start-Process -FilePath $CloudflaredExe `
            -ArgumentList @("tunnel", "--url", "http://127.0.0.1:$Port", "--no-autoupdate") `
            -PassThru -NoNewWindow `
            -RedirectStandardOutput $TunnelLog `
            -RedirectStandardError $TunnelErr

        for ($i = 0; $i -lt 60; $i++) {
            if ($TunnelProc.HasExited) {
                $errText = if (Test-Path $TunnelErr) { Get-Content $TunnelErr -Raw } else { "" }
                throw "cloudflared exited unexpectedly: $errText"
            }
            $combined = ""
            if (Test-Path $TunnelLog) { $combined += (Get-Content $TunnelLog -Raw -ErrorAction SilentlyContinue) }
            if (Test-Path $TunnelErr) { $combined += "`n" + (Get-Content $TunnelErr -Raw -ErrorAction SilentlyContinue) }
            if ($combined -match '(https://[a-z0-9-]+\.trycloudflare\.com)') {
                $PublicBaseUrl = $matches[1]
                break
            }
            Start-Sleep -Milliseconds 500
        }
        if (-not $PublicBaseUrl) {
            throw "Timed out waiting for cloudflared tunnel URL. Check $TunnelErr"
        }
    }

    $ConnectorUrl = "$PublicBaseUrl/mcp?key=$BridgeSecret"
    $ClipboardNote = ""
    try {
        Set-Clipboard -Value $ConnectorUrl
        $ClipboardNote = " (copied to clipboard)"
    } catch {
        $ClipboardNote = " (clipboard copy failed: $($_.Exception.Message))"
    }
    try {
        $Host.UI.RawUI.WindowTitle = "agy-bridge ($TunnelMode) - $PublicBaseUrl"
    } catch {}

    $DisplayUrl = if ($ShowKey) { $ConnectorUrl } else { "$PublicBaseUrl/mcp?key=<COPIED_TO_CLIPBOARD>" }

    Write-Host ""
    Write-Host "=================================================================" -ForegroundColor Green
    Write-Host " agy-bridge is LIVE ($TunnelMode)" -ForegroundColor Green
    Write-Host " Paste this URL into Gemini Web -> Custom MCP Connector$ClipboardNote :" -ForegroundColor Green
    Write-Host ""
    Write-Host "   $DisplayUrl" -ForegroundColor Yellow
    Write-Host ""
    Write-Host " (Or use $PublicBaseUrl/mcp with header X-Bridge-Key; pass -ShowKey to display secret)" -ForegroundColor DarkGray
    Write-Host " Keep this window open. Press Ctrl+C to stop both server & tunnel." -ForegroundColor DarkGray
    Write-Host "=================================================================" -ForegroundColor Green
    Write-Host ""

    while (-not $ServerProc.HasExited -and -not $TunnelProc.HasExited) {
        Start-Sleep -Seconds 1
    }
    if ($ServerProc.HasExited) {
        Write-Warning "server.py exited with code $($ServerProc.ExitCode). Stopping tunnel."
    } elseif ($TunnelProc.HasExited) {
        Write-Warning "$TunnelMode exited with code $($TunnelProc.ExitCode). Stopping server."
    }
}
finally {
    Stop-BridgeProcess $TunnelProc
    Stop-BridgeProcess $ServerProc
    Remove-Item $TunnelLog, $TunnelErr -Force -ErrorAction SilentlyContinue
}
