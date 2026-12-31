# Contributing to agy-bridge

Contributions that improve reliability, portability, token efficiency, or security are welcome.

## Development Setup

```powershell
git clone https://github.com/darsh77952-design/agy-bridge.git
cd agy-bridge
.\setup.ps1 -SkipAutostart
```

This creates `.venv`, installs `requirements.txt`, seeds local config files from templates (without overwriting existing ones), and generates a local `BRIDGE_SECRET` in `.env`.

## Running Tests & Checks

```powershell
# Compile all Python modules
.\.venv\Scripts\python.exe -m py_compile server.py sidecar.py worker.py security.py inspect_ops.py git_ops.py notify.py tests\test_bridge.py

# Run offline unit tests
.\.venv\Scripts\python.exe -m unittest discover -s tests -v

# Validate all PowerShell scripts via AST parser
Get-ChildItem -Filter "*.ps1" | ForEach-Object {
  $e = $null
  [void][System.Management.Automation.Language.Parser]::ParseFile($_.FullName, [ref]$null, [ref]$e)
  if ($e) { throw "Parse error in $($_.Name): $e" }
}
```

## Module Layout

| File | Responsibility |
| --- | --- |
| `server.py` | Streamable HTTP MCP server (`inspect`, `run`, `check`, `cancel`), auth middleware wiring, metrics logging |
| `sidecar.py` | Job manager, `models.json` tiering, incremental `transcript.jsonl` watcher, status compaction |
| `worker.py` | Shared Antigravity sidecar worker (`agentapi` dispatch, ephemeral & `bridge_owned` pruning) |
| `inspect_ops.py` | Read-only local `ws`, `ls`, `find`, `read`, `git`, `chats` operations |
| `git_ops.py` | Pre-task snapshot trees, paginated diffs, diff noise stripping, parallel git summaries |
| `security.py` | HMAC auth middleware, secret redaction, path guards, response clamping, `tools/list` compaction |
| `notify.py` | Game-safe Win32 soft chime + click-through corner pill notifications |
| `tests/test_bridge.py` | Offline stdlib `unittest` suite |

## Pull Request Checklist

- [ ] No secrets, personal paths, domains, or workspace names committed (`.env`, `workspaces.json`, `models.json`, `logs/`, `jobs/`, `queue/` remain untracked).
- [ ] Keep the 4 MCP tool names (`inspect`, `run`, `check`, `cancel`), parameters, and `readOnlyHint`/`destructiveHint` annotations intact (`tools/list` <= 1,345 B).
- [ ] All unit tests, `py_compile`, and PowerShell AST checks pass.
- [ ] Update `README.md` or tests when changing behavior.
