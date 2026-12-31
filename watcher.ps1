#Requires -Version 5.1
# Hidden single-instance watcher for agy-bridge.
# Starts server.py + tunnel when Antigravity desktop app (Antigravity.exe) is open,
# restarts on crash with backoff, and stops cleanly when the desktop app closes.
# Never logs BRIDGE_SECRET or full `?key=` URLs.

Set-StrictMode -Version Latest
$ErrorActionPreference = "Continue"

$BridgeDir     = Split-Path -Parent $MyInvocation.MyCommand.Path
$PythonExe     = Join-Path $BridgeDir ".venv\Scripts\python.exe"
$ServerPy      = Join-Path $BridgeDir "server.py"
$EnvFile       = Join-Path $BridgeDir ".env"
$LogsDir       = Join-Path $BridgeDir "logs"
$WatcherLog    = Join-Path $LogsDir "watcher.log"
$ServerErrLog  = Join-Path $LogsDir "server-bootstrap.log"
$TunnelLog     = Join-Path $LogsDir "tunnel.log"
$StatusFile    = Join-Path $LogsDir "status.json"
$StopSignal    = Join-Path $LogsDir "watcher.stop"

New-Item -ItemType Directory -Path $LogsDir -Force | Out-Null

# Single-instance mutex (per user session).
$createdNew = $false
$mutex = New-Object System.Threading.Mutex($true, "Local\AgyBridgeWatcher", [ref]$createdNew)
if (-not $createdNew) {
    exit 0
}

function Write-RotatedLog {
    param([string]$Message, [string]$Path = $WatcherLog, [int]$MaxBytes = 1048576)
    try {
        if ((Test-Path $Path) -and ((Get-Item $Path).Length -gt $MaxBytes)) {
            for ($i = 3; $i -ge 1; $i--) {
                $src = if ($i -eq 1) { $Path } else { "$Path.$($i - 1)" }
                $dst = "$Path.$i"
                if (Test-Path $src) { Move-Item -Path $src -Destination $dst -Force -ErrorAction SilentlyContinue }
            }
        }
        $safe = $Message -replace '([?&]key=)[^&\s"'']+', '$1<REDACTED>'
        $ts = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
        Add-Content -Path $Path -Value "$ts $safe" -Encoding UTF8 -ErrorAction SilentlyContinue
    } catch {}
}

function Rotate-IfLarge {
    param([string]$Path, [int]$MaxBytes = 2097152)
    try {
        if ((Test-Path $Path) -and ((Get-Item $Path).Length -gt $MaxBytes)) {
            for ($i = 3; $i -ge 1; $i--) {
                $src = if ($i -eq 1) { $Path } else { "$Path.$($i - 1)" }
                $dst = "$Path.$i"
                if (Test-Path $src) { Move-Item -Path $src -Destination $dst -Force -ErrorAction SilentlyContinue }
            }
        }
    } catch {}
}

function Read-BridgeConfig {
    $cfg = @{}
    if (Test-Path $EnvFile) {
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
            $cfg[$k] = $v
        }
    }
    return $cfg
}

function Find-TunnelExecutable {
    param([string]$Name, [string[]]$ExtraPaths = @())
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

function Test-AntigravityDesktopRunning {
    # Matches the desktop app (`Antigravity.exe`) only.
    $procs = Get-Process -Name "Antigravity" -ErrorAction SilentlyContinue
    if (-not $procs) { return $false }
    foreach ($p in $procs) {
        try {
            $path = $p.Path
            if ($path -and ($path -like "*\Programs\antigravity\Antigravity.exe")) {
                return $true
            }
            if (-not $path) {
                # Process name is exactly Antigravity even if Path isn't readable in this context.
                return $true
            }
        } catch {
            return $true
        }
    }
    return $false
}

function Test-PortListening {
    param([int]$Port)
    try {
        $c = New-Object System.Net.Sockets.TcpClient
        $iar = $c.BeginConnect("127.0.0.1", $Port, $null, $null)
        $ok = $iar.AsyncWaitHandle.WaitOne(200, $false) -and $c.Connected
        if ($ok) { $c.EndConnect($iar) }
        $c.Close()
        return $ok
    } catch {
        return $false
    }
}

function Write-StatusJson {
    param(
        [string]$State,
        [bool]$AppRunning,
        $ServerProc,
        $TunnelProc,
        [string]$TunnelMode,
        [string]$PublicUrl,
        [int]$Restarts,
        [string]$LastError
    )
    try {
        $obj = [ordered]@{
            state        = $State
            watcher_pid  = $PID
            app_running  = $AppRunning
            server_pid   = if ($null -ne $ServerProc -and -not $ServerProc.HasExited) { $ServerProc.Id } else { $null }
            tunnel_pid   = if ($null -ne $TunnelProc -and -not $TunnelProc.HasExited) { $TunnelProc.Id } else { $null }
            tunnel_mode  = $TunnelMode
            public_url   = $PublicUrl
            restarts     = $Restarts
            last_error   = $LastError
            updated_at   = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
        }
        $tmp = "$StatusFile.tmp"
        ($obj | ConvertTo-Json -Depth 3) | Set-Content -Path $tmp -Encoding UTF8
        Move-Item -Path $tmp -Destination $StatusFile -Force
    } catch {}
}

function Stop-TunnelProc {
    param($Proc, [string]$Mode = "")
    if ($null -ne $Proc -and -not $Proc.HasExited) {
        try { & taskkill.exe /PID $Proc.Id /T /F | Out-Null } catch {}
    }
    # Ensure MSIX-broken-away ngrok is also cleared only if watcher owns ngrok mode.
    if ($Mode -in @("", "ngrok")) {
        Get-Process -Name "ngrok" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    }
}

function Stop-ServerProc {
    param($Proc)
    # Stop server.py (both venv shim and child interpreter) WITHOUT /T so sidecar workers stay untouched.
    $serverPattern = [regex]::Escape((Join-Path $BridgeDir "server.py"))
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -match $serverPattern } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    if ($null -ne $Proc -and -not $Proc.HasExited) {
        try { Stop-Process -Id $Proc.Id -Force -ErrorAction SilentlyContinue } catch {}
    }
}

$ServerProc   = $null
$TunnelProc   = $null
$TunnelMode   = ""
$PublicUrl    = ""
$LastError    = ""
$RestartCount = 0
$BackoffSec   = 2
$StartedAt    = $null
$MissingTicks = 0
$PollSec      = 3
$State        = "idle"

Remove-Item $StopSignal -Force -ErrorAction SilentlyContinue
Write-RotatedLog "Watcher started (pid=$PID)"

try {
    while (-not (Test-Path $StopSignal)) {
        $appRunning = Test-AntigravityDesktopRunning

        if ($appRunning) {
            $MissingTicks = 0
            $cfg = Read-BridgeConfig
            $port = if ($cfg.ContainsKey("BRIDGE_PORT") -and $cfg["BRIDGE_PORT"]) { [int]$cfg["BRIDGE_PORT"] } else { 8787 }
            $ngrokDomain = if ($cfg.ContainsKey("NGROK_DOMAIN")) { ($cfg["NGROK_DOMAIN"] -replace '^https?://', '').TrimEnd('/') } else { "" }

            $srvAlive = ($null -ne $ServerProc -and -not $ServerProc.HasExited)
            $tunAlive = ($null -ne $TunnelProc -and -not $TunnelProc.HasExited)

            # Handle unexpected crash while Antigravity is still open.
            if (($State -eq "running") -and ((-not $srvAlive) -or (-not $tunAlive))) {
                $reason = if (-not $srvAlive -and -not $tunAlive) { "server and tunnel exited" }
                          elseif (-not $srvAlive) { "server exited (code=$($ServerProc.ExitCode))" }
                          else { "tunnel exited (code=$($TunnelProc.ExitCode))" }
                $LastError = "Crash detected: $reason; restarting in ${BackoffSec}s"
                Write-RotatedLog $LastError
                $State = "restarting"
                $RestartCount++
                Write-StatusJson $State $true $ServerProc $TunnelProc $TunnelMode $PublicUrl $RestartCount $LastError
                Start-Sleep -Seconds $BackoffSec
                $BackoffSec = [Math]::Min(30, $BackoffSec * 2)
                if (-not $tunAlive) { Stop-TunnelProc $TunnelProc -Mode $TunnelMode; $TunnelProc = $null }
                if (-not $srvAlive) { Stop-ServerProc $ServerProc; $ServerProc = $null }
            }

            # Reset backoff after 60s of healthy uptime.
            if ($srvAlive -and $tunAlive -and $null -ne $StartedAt -and ((Get-Date) - $StartedAt).TotalSeconds -ge 60) {
                $BackoffSec = 2
                $LastError = ""
            }

            # Start server if needed.
            if (-not ($null -ne $ServerProc -and -not $ServerProc.HasExited)) {
                if (Test-PortListening -Port $port) {
                    $LastError = "Port $port already in use (manual bridge?); waiting."
                    Write-RotatedLog $LastError
                    Write-StatusJson "port_busy" $true $null $TunnelProc $TunnelMode $PublicUrl $RestartCount $LastError
                    Start-Sleep -Seconds $PollSec
                    continue
                }
                if (-not (Test-Path $PythonExe)) {
                    $LastError = "Missing venv python: $PythonExe"
                    Write-RotatedLog $LastError
                    Write-StatusJson "error" $true $null $null "" "" $RestartCount $LastError
                    Start-Sleep -Seconds 10
                    continue
                }
                & $PythonExe $ServerPy --ensure-env | Out-Null
                Rotate-IfLarge -Path $ServerErrLog -MaxBytes 1048576
                $ServerProc = Start-Process -FilePath $PythonExe `
                    -ArgumentList @($ServerPy, "--host", "127.0.0.1", "--port", "$port") `
                    -WorkingDirectory $BridgeDir `
                    -WindowStyle Hidden `
                    -RedirectStandardOutput (Join-Path $LogsDir "server-stdout.log") `
                    -RedirectStandardError $ServerErrLog `
                    -PassThru
                try { $null = $ServerProc.Handle } catch {}
                Write-RotatedLog "Started server.py (pid=$($ServerProc.Id), port=$port)"

                $ready = $false
                for ($i = 0; $i -lt 30; $i++) {
                    if ($ServerProc.HasExited) { break }
                    if (Test-PortListening -Port $port) { $ready = $true; break }
                    Start-Sleep -Milliseconds 300
                }
                if (-not $ready) {
                    $LastError = "server.py failed to bind 127.0.0.1:$port"
                    Write-RotatedLog $LastError
                    Stop-ServerProc $ServerProc
                    $ServerProc = $null
                    Start-Sleep -Seconds $BackoffSec
                    $BackoffSec = [Math]::Min(30, $BackoffSec * 2)
                    continue
                }
                $StartedAt = Get-Date
            }

            # Start tunnel if needed.
            if (-not ($null -ne $TunnelProc -and -not $TunnelProc.HasExited)) {
                $ngrokExe = Find-TunnelExecutable -Name "ngrok" -ExtraPaths @(
                    (Join-Path $env:LOCALAPPDATA "Microsoft\WindowsApps\ngrok.exe"),
                    (Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Links\ngrok.exe"),
                    (Join-Path $env:LOCALAPPDATA "ngrok\ngrok.exe"),
                    (Join-Path $env:ProgramFiles "ngrok\ngrok.exe")
                )
                $cfExe = Find-TunnelExecutable -Name "cloudflared" -ExtraPaths @(
                    (Join-Path $env:LOCALAPPDATA "Microsoft\WindowsApps\cloudflared.exe"),
                    (Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Links\cloudflared.exe"),
                    (Join-Path $env:ProgramFiles "cloudflared\cloudflared.exe")
                )
                Rotate-IfLarge -Path $TunnelLog -MaxBytes 2097152

                if ($ngrokDomain -and $ngrokExe) {
                    $TunnelMode = "ngrok"
                    $PublicUrl = "https://$ngrokDomain/mcp"
                    $TunnelProc = Start-Process -FilePath $ngrokExe `
                        -ArgumentList @("http", "http://127.0.0.1:$port", "--url=https://$ngrokDomain", "--inspect=false", "--log=stdout", "--log-format=logfmt") `
                        -WindowStyle Hidden `
                        -RedirectStandardOutput $TunnelLog `
                        -RedirectStandardError (Join-Path $LogsDir "tunnel-err.log") `
                        -PassThru
                    try { $null = $TunnelProc.Handle } catch {}
                    Write-RotatedLog "Started ngrok (pid=$($TunnelProc.Id), url=$PublicUrl, inspect=false)"
                    Start-Sleep -Seconds 2
                } elseif ($cfExe) {
                    $TunnelMode = "cloudflared"
                    $PublicUrl = ""
                    $TunnelProc = Start-Process -FilePath $cfExe `
                        -ArgumentList @("tunnel", "--url", "http://127.0.0.1:$port", "--no-autoupdate") `
                        -WindowStyle Hidden `
                        -RedirectStandardOutput $TunnelLog `
                        -RedirectStandardError (Join-Path $LogsDir "tunnel-err.log") `
                        -PassThru
                    try { $null = $TunnelProc.Handle } catch {}
                    Write-RotatedLog "Started cloudflared (pid=$($TunnelProc.Id))"
                    Start-Sleep -Seconds 3
                } else {
                    $LastError = "Tunnel CLI not found (install cloudflared or ngrok)."
                    Write-RotatedLog $LastError
                    $TunnelMode = "none"
                    $PublicUrl = ""
                    Write-StatusJson "tunnel_missing" $true $ServerProc $null $TunnelMode $PublicUrl $RestartCount $LastError
                    Start-Sleep -Seconds 15
                    continue
                }
                if ($TunnelProc.HasExited) {
                    $LastError = "$TunnelMode exited immediately (code=$($TunnelProc.ExitCode)). Tunnel down."
                    Write-RotatedLog $LastError
                    $TunnelProc = $null
                    Start-Sleep -Seconds $BackoffSec
                    $BackoffSec = [Math]::Min(30, $BackoffSec * 2)
                    continue
                }
                $StartedAt = Get-Date
                $LastError = ""
            }

            $State = "running"
            Rotate-IfLarge -Path $TunnelLog -MaxBytes 2097152
            Write-StatusJson $State $true $ServerProc $TunnelProc $TunnelMode $PublicUrl $RestartCount $LastError
        }
        else {
            $MissingTicks++
            # Debounce ~6 seconds before shutting down so quick app reloads don't drop the bridge.
            if ($MissingTicks -ge 2 -and ($null -ne $ServerProc -or $null -ne $TunnelProc)) {
                Write-RotatedLog "Antigravity desktop app closed; stopping bridge (server & tunnel)."
                Stop-TunnelProc $TunnelProc -Mode $TunnelMode
                Stop-ServerProc $ServerProc
                $TunnelProc = $null
                $ServerProc = $null
                $StartedAt = $null
                $State = "idle"
                $LastError = ""
            } elseif ($State -eq "running" -and $MissingTicks -lt 2) {
                # Wait one more tick before tearing down.
            } else {
                $State = "idle"
            }
            Write-StatusJson $State $false $ServerProc $TunnelProc $TunnelMode $PublicUrl $RestartCount $LastError
        }

        Start-Sleep -Seconds $PollSec
    }
}
finally {
    Write-RotatedLog "Watcher stopping; tearing down tunnel and server."
    Stop-TunnelProc $TunnelProc -Mode $TunnelMode
    Stop-ServerProc $ServerProc
    Remove-Item $StopSignal -Force -ErrorAction SilentlyContinue
    Write-StatusJson "stopped" $false $null $null $TunnelMode $PublicUrl $RestartCount ""
    try { $mutex.ReleaseMutex() } catch {}
    $mutex.Dispose()
}
