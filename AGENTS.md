# AGENTS.md — agy-bridge

Compact, loopback-only Streamable HTTP MCP bridge connecting Gemini Web to Antigravity workspace sidecars on Windows.

## Modules
- `server.py` — HTTP/MCP server (`127.0.0.1` bind), constant-time auth, 4-tool schema compaction (`tools/list <= 1,345 B`).
- `sidecar.py` — `JobManager`, `models.json` hot-reload & tier resolution (supports optional `override_tier`/`override_until`), incremental transcript watcher.
- `worker.py` — Sidecar queue consumer, `agentapi` launcher, bridge-owned/ephemeral chat pruning (`max_kept_chats`).
- `inspect_ops.py` — Zero-token read-only `ws`, `ls`, `find`, `read`, `git`, `chats` operations (`_archive` skipped in auto-discovery).
- `git_ops.py` — Pre-task git snapshots, noise-stripped diffs, diff caching.
- `security.py` — Secret redaction, sensitive-path blocking, byte clamping, schema compaction.
- `notify.py` — Pure Win32 stdlib chime + corner pill alerts (game-safe fullscreen detection).
- `*.ps1` / `launch-watcher.vbs` — Setup, foreground start, Task Scheduler watcher (`AgyBridgeWatcher`), status, key rotation, sidecar onboarding.

## Hard Security Constraints
- Never bind `server.py` to a non-loopback address (`127.0.0.1` / `localhost` / `::1` only).
- Never commit or print `.env`, `BRIDGE_SECRET`, `models.json`, `workspaces.json`, `logs/`, `jobs/`, `queue/`, or `v5_report.md`.
- Never alter the 4 MCP tool names, parameters, or `readOnlyHint`/`destructiveHint` annotations without checking `tools/list <= 1,345 B`.
- Never delete manual user chats in `worker.py`; only prune chats tracked in `bridge_owned.json` / `ephemeral_owned.json`.
- Keep all repo files free of personal absolute paths or secrets.

## Verify Commands
```powershell
python -m unittest discover -s tests -v
python -m py_compile server.py sidecar.py worker.py inspect_ops.py git_ops.py security.py notify.py
Get-ChildItem -Filter *.ps1 | ForEach-Object {
  $e = $null; [System.Management.Automation.Language.Parser]::ParseFile($_.FullName, [ref]$null, [ref]$e) | Out-Null
  if ($e.Count) { throw "$($_.Name): $($e[0].Message)" }
}
```
Live docs lookup (no MCP): `ctx7 library <pkg>` then `ctx7 docs <id> "<query>"`
