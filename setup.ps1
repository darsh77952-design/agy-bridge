#Requires -Version 5.1
# One-command onboarding setup for agy-bridge (safe to re-run; never overwrites user config).
param(
    [ValidatePattern('^$|^[a-z0-9][a-z0-9_-]{0,39}$')][string]$Alias = "",
    [string]$Path = "",
    [switch]$SkipAutostart
)
Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$BridgeDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$VenvDir   = Join-Path $BridgeDir ".venv"
$PythonExe = Join-Path $VenvDir "Scripts\python.exe"
$ReqFile   = Join-Path $BridgeDir "requirements.txt"
$ServerPy  = Join-Path $BridgeDir "server.py"

Write-Host "=== agy-bridge setup ===" -ForegroundColor Cyan

# 1. Verify Python 3.10+
$sysPy = Get-Command python -ErrorAction SilentlyContinue
if (-not $sysPy) {
    throw "Python 3.10+ not found on PATH. Install Python from https://www.python.org/downloads/ or run: winget install Python.Python.3.12"
}
$verText = (& $sysPy.Source -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>&1) | Out-String
$verText = $verText.Trim()
if ($LASTEXITCODE -ne 0 -or $verText -notmatch '^(\d+)\.(\d+)$') {
    throw "Could not determine Python version from $($sysPy.Source): $verText"
}
$pyMajor = [int]$matches[1]
$pyMinor = [int]$matches[2]
if ($pyMajor -lt 3 -or ($pyMajor -eq 3 -and $pyMinor -lt 10)) {
    throw "Python 3.10+ is required (found $verText)."
}
Write-Host "[OK] Python $verText ($($sysPy.Source))" -ForegroundColor Green

# 2. Create .venv if missing & install dependencies
if (-not (Test-Path $PythonExe)) {
    Write-Host "[INFO] Creating virtual environment at $VenvDir ..." -ForegroundColor Cyan
    & $sysPy.Source -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to create virtual environment."
    }
}
Write-Host "[INFO] Installing dependencies from requirements.txt ..." -ForegroundColor Cyan
& $PythonExe -m pip install --upgrade pip --quiet
& $PythonExe -m pip install -r $ReqFile --quiet
if ($LASTEXITCODE -ne 0) {
    throw "Failed to install Python dependencies from $ReqFile."
}
Write-Host "[OK] Dependencies installed in .venv" -ForegroundColor Green

# 3. Seed config files (never overwrite existing user files)
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$envFile    = Join-Path $BridgeDir ".env"
$envExample = Join-Path $BridgeDir ".env.example"
if (-not (Test-Path $envFile)) {
    if (Test-Path $envExample) {
        Copy-Item -Path $envExample -Destination $envFile
    } else {
        [System.IO.File]::WriteAllText($envFile, "BRIDGE_PORT=8787`n", $utf8NoBom)
    }
    Write-Host "[OK] Created .env from .env.example" -ForegroundColor Green
} else {
    Write-Host "[KEEP] .env already exists (not overwritten)" -ForegroundColor DarkGray
}

$modelsFile    = Join-Path $BridgeDir "models.json"
$modelsExample = Join-Path $BridgeDir "models.example.json"
if (-not (Test-Path $modelsFile) -and (Test-Path $modelsExample)) {
    Copy-Item -Path $modelsExample -Destination $modelsFile
    Write-Host "[OK] Created models.json from models.example.json" -ForegroundColor Green
} elseif (Test-Path $modelsFile) {
    Write-Host "[KEEP] models.json already exists (not overwritten)" -ForegroundColor DarkGray
}

$wsFile = Join-Path $BridgeDir "workspaces.json"
if (-not (Test-Path $wsFile)) {
    [System.IO.File]::WriteAllText($wsFile, "{}`n", $utf8NoBom)
    Write-Host "[OK] Created empty workspaces.json" -ForegroundColor Green
} else {
    Write-Host "[KEEP] workspaces.json already exists (not overwritten)" -ForegroundColor DarkGray
}

# 4. Generate 48-byte BRIDGE_SECRET if missing (never printed)
& $PythonExe $ServerPy --ensure-env
if ($LASTEXITCODE -ne 0) {
    throw "Failed to ensure BRIDGE_SECRET in .env."
}
Write-Host "[OK] BRIDGE_SECRET is configured in .env (value hidden)" -ForegroundColor Green

# 5. Detect tunnel CLI (cloudflared / ngrok)
function Find-TunnelCli {
    param([string]$Name)
    $cmd = Get-Command $Name -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $extras = @(
        (Join-Path $env:LOCALAPPDATA "Microsoft\WindowsApps\$Name.exe"),
        (Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Links\$Name.exe"),
        (Join-Path $env:LOCALAPPDATA "$Name\$Name.exe"),
        (Join-Path $env:ProgramFiles "$Name\$Name.exe")
    )
    foreach ($p in $extras) {
        if (Test-Path $p) { return $p }
    }
    $wingetPkgs = Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Packages"
    if (Test-Path $wingetPkgs) {
        $hit = Get-ChildItem $wingetPkgs -Filter "$Name.exe" -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($hit) { return $hit.FullName }
    }
    return $null
}

$cfExe = Find-TunnelCli -Name "cloudflared"
$ngExe = Find-TunnelCli -Name "ngrok"
if ($cfExe -or $ngExe) {
    $found = @()
    if ($cfExe) { $found += "cloudflared" }
    if ($ngExe) { $found += "ngrok" }
    Write-Host "[OK] Tunnel CLI detected: $($found -join ', ')" -ForegroundColor Green
} else {
    Write-Host ""
    Write-Host "[ACTION NEEDED] No tunnel CLI found. Install one:" -ForegroundColor Yellow
    Write-Host "  winget install Cloudflare.cloudflared" -ForegroundColor White
    Write-Host "  # OR" -ForegroundColor DarkGray
    Write-Host "  winget install Ngrok.Ngrok" -ForegroundColor White
}

# 6. Optional workspace sidecar registration
if ($Alias -and $Path) {
    $addScript = Join-Path $BridgeDir "add-workspace-sidecar.ps1"
    & $addScript -Alias $Alias -Path $Path
} elseif ($Alias -or $Path) {
    Write-Warning "Provide both -Alias and -Path together to register a workspace sidecar."
} else {
    Write-Host ""
    Write-Host "Register a workspace sidecar:" -ForegroundColor Cyan
    Write-Host '  .\add-workspace-sidecar.ps1 -Alias myproj -Path "C:\path\to\project"' -ForegroundColor White
}

Write-Host ""
Write-Host "Next steps:" -ForegroundColor Cyan
Write-Host "  1. Open Antigravity -> Automations -> toggle your 'Gemini - <alias>' sidecar ON."
if (-not $SkipAutostart) {
    Write-Host "  2. Start interactively: .\start-bridge.ps1"
    Write-Host "     Or install background auto-start: .\install-autostart.ps1"
} else {
    Write-Host "  2. Start interactively: .\start-bridge.ps1"
}
Write-Host "  3. Paste the clipboard connector URL into Gemini Web -> Custom MCP Connector."
