#Requires -Version 5.1
# Creates a dedicated workspace sidecar + queue folder for a new workspace alias.
# Leaves it disabled by default — toggle it ON in Antigravity Automations.
param(
    [Parameter(Mandatory = $true)][ValidatePattern('^[a-z0-9][a-z0-9_-]{0,39}$')][string]$Alias,
    [Parameter(Mandatory = $true)][string]$Path
)
Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$FullPath = (Resolve-Path $Path).Path
if (-not (Test-Path $FullPath -PathType Container)) {
    throw "Directory does not exist: $FullPath"
}

$BridgeDir  = Split-Path -Parent $MyInvocation.MyCommand.Path
$SidecarDir = Join-Path $env:USERPROFILE ".gemini\config\sidecars\gemini-$Alias"
$QueueDir   = Join-Path $BridgeDir "queue\$Alias"
$PythonExe  = Join-Path $BridgeDir ".venv\Scripts\python.exe"

if (Test-Path $SidecarDir) {
    throw "Sidecar already exists: $SidecarDir"
}

New-Item -ItemType Directory -Path $SidecarDir -Force | Out-Null
New-Item -ItemType Directory -Path $QueueDir -Force | Out-Null

$drive = $FullPath.Substring(0, 1).ToLower()
$rest  = ($FullPath.Substring(2) -replace '\\', '/')
$folderUri = "file:///${drive}%3A$rest"

$cfg = [ordered]@{
    display_name      = "Gemini - $Alias"
    description       = "Dedicated workspace sidecar for $FullPath. Dispatches queued Gemini tasks into sidebar chats via agentapi."
    command           = $PythonExe
    args              = @("worker.py")
    restart_policy    = "always"
    agent_permissions = [ordered]@{
        workspace_uris = @($folderUri)
        access_grants  = @(
            "command(git status)",
            "command(git diff)",
            "command(git log)",
            "command(regex:git (status|diff|log|show|branch|rev-parse|ls-files|check-ignore)( .*)?)"
        )
    }
}
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText((Join-Path $SidecarDir "sidecar.json"), ($cfg | ConvertTo-Json -Depth 5) + "`n", $utf8NoBom)

$workerCode = "import sys`nsys.path.insert(0, r`"$BridgeDir`")`nfrom worker import run_worker`nif __name__ == `"__main__`": sys.exit(run_worker(`"$Alias`"))`n"
[System.IO.File]::WriteAllText((Join-Path $SidecarDir "worker.py"), $workerCode, $utf8NoBom)

# Add explicit alias to workspaces.json
$wsPath = Join-Path $BridgeDir "workspaces.json"
if (Test-Path $wsPath) {
    $ws = Get-Content $wsPath -Raw -Encoding UTF8 | ConvertFrom-Json
} else {
    $ws = [pscustomobject]@{}
}
$ws | Add-Member -NotePropertyName $Alias -NotePropertyValue $FullPath -Force
[System.IO.File]::WriteAllText($wsPath, ($ws | ConvertTo-Json -Depth 3) + "`n", $utf8NoBom)

Write-Host "[OK] Created disabled sidecar 'gemini-$Alias' for $FullPath" -ForegroundColor Green
Write-Host "Open Antigravity -> Automations -> toggle 'Gemini - $Alias' ON to activate." -ForegroundColor Cyan
