# agy-bridge

[![CI](https://github.com/darsh77952-design/agy-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/darsh77952-design/agy-bridge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg?logo=python&logoColor=white)](https://www.python.org/)
[![Windows 10/11](https://img.shields.io/badge/Windows-10%20%7C%2011-0078D6.svg?logo=windows&logoColor=white)](https://www.microsoft.com/windows)
[![MCP Streamable HTTP](https://img.shields.io/badge/MCP-Streamable%20HTTP-6E56CF.svg)](https://modelcontextprotocol.io/)

Ultra-compact, locked-down **Streamable HTTP MCP bridge** that connects **Gemini Web** to local **Google Antigravity** workspace sidecars on Windows.

<!-- Demo video coming soon -->

## Why agy-bridge

- **Ultra-low token overhead:** 4 compact tools with stripped JSON schemas, brief status responses, and zero-token local reads keep Gemini Web's context clean.
- **Sidecar-native execution:** Tasks dispatch straight into Antigravity sidebar chats via `agentapi` with pre-task git snapshots and incremental transcript watching.
- **Security by default:** Loopback-only bind (`127.0.0.1`), 48-byte `BRIDGE_SECRET` with constant-time HMAC auth, origin/host validation, automatic secret redaction, and strict sensitive-path blocking.
- **One-command Windows onboarding:** `setup.ps1` handles `.venv`, dependencies, config seeding, secret generation, and tunnel detection without ever overwriting your existing config.
- **Zero-distraction notifications:** Optional soft chime + click-through corner pill alerts that automatically respect borderless fullscreen games.

## Token Efficiency

| Metric | Value | Why It Matters |
| --- | --- | --- |
| 4-tool `tools/list` schema | `<= 1,345 B` | Strips titles, `$schema`, and boilerplate while keeping `readOnlyHint`/`destructiveHint` |
| Brief job status (`check`) | `< 520 B` | Compact summary, changed files, duration, and `STOP` signal |
| Full job status (`detail="full"`) | `< 1,950 B` | Deduplicates `C:|V:|F:` footer lines into structured `verification` JSON |
| Local `inspect` (`ws`/`ls`/`find`/`read`/`git`/`chats`) | `0` Antigravity tokens | Reads files, git state, and chat transcripts directly in Python |
| Overall polling overhead | `~40x` lower | 45s long-poll + explicit `STOP` instructions replace naive polling loops |

## Quick Start (60 seconds)

### Prerequisites
- Windows 10/11 with **Google Antigravity** desktop app installed
- **Python 3.10+** on `PATH`
- A tunnel CLI: `cloudflared` (free quick tunnels) or `ngrok` (static domain)

### Install & Configure

```powershell
git clone https://github.com/darsh77952-design/agy-bridge.git
cd agy-bridge
.\setup.ps1 -Alias myproj -Path "C:\path\to\myproj"
```

`setup.ps1` is idempotent and will:
1. Verify Python 3.10+, create `.venv`, and install `requirements.txt`.
2. Copy `.env.example` → `.env`, `models.example.json` → `models.json`, and create `{}` `workspaces.json` (only if missing).
3. Generate a 48-byte URL-safe `BRIDGE_SECRET` in `.env` (never printed).
4. Detect `cloudflared` or `ngrok` (or print exact `winget install` commands).
5. Optionally register a workspace sidecar via `add-workspace-sidecar.ps1`.

### Activate & Connect
1. Open **Antigravity → Automations** and toggle **`Gemini - myproj`** ON.
2. Start the bridge interactively with `.\start-bridge.ps1` (or install hidden auto-start via `.\install-autostart.ps1`).
3. Paste the copied connector URL into **Gemini Web → Custom MCP Connector**.

## Architecture

```mermaid
flowchart LR
    G["Gemini Web<br/>(Custom MCP Connector)"] -->|HTTPS + X-Bridge-Key / ?key=| T["cloudflared / ngrok<br/>(--inspect=false)"]
    T -->|127.0.0.1:8787/mcp| S["server.py<br/>(Streamable HTTP + Auth)"]
    S -->|0-token local| I["inspect_ops.py / git_ops.py"]
    S -->|queue/*.req.json| Q["Local Queue"]
    Q --> W["worker.py<br/>(Antigravity Sidecar)"]
    W -->|agentapi| A["Antigravity Sidebar Chat"]
    A -->|transcript.jsonl| S
    S -.->|win32 pill + chime| N["notify.py"]
```

## 4 MCP Tools

| Tool | Annotations | Description |
| --- | --- | --- |
| `inspect` | `readOnlyHint: true`, `destructiveHint: false` | Read-only local `ws`, `ls`, `find` (`dir::q`, `glob:*.ext`, or raw regex like `std::fs`), `read` (with line ranges or `batch`), `git`, and `chats` (supports negative `s` tail). |
| `run` | `readOnlyHint: false`, `destructiveHint: false` | Dispatch a prompt to a workspace sidecar (`tier`: `low`/`med`/`high`/`xhigh` or `gemini-*`), wait up to 45s, and return compact status. |
| `check` | `readOnlyHint: true`, `destructiveHint: false` | Check job `status` (`brief`/`full`), paginated `diff` (noise-stripped, sensitive files redacted), or `logs`. Long-polls up to 45s. |
| `cancel` | `readOnlyHint: false`, `destructiveHint: true` | Request cancellation of a running job. |

## Model Tiering & Auto-Pruning (`models.json`)

Copy `models.example.json` to `models.json` to configure tiers and sidebar chat retention:

```json
{
  "default_tier": "high",
  "quick_tier": "low",
  "max_kept_chats": 1,
  "tiers": {
    "low": "gemini-helium-low",
    "med": "gemini-helium-medium",
    "high": "gemini-helium-high",
    "xhigh": "gemini-helium-xhigh"
  }
}
```

- `worker.py` tracks bridge-created chats in `bridge_owned.json` and ephemeral chats in `ephemeral_owned.json`.
- When `max_kept_chats >= 1`, older bridge-owned chats are pruned automatically while **sparing active jobs and never touching manual user chats**.
- Optional `override_tier` and `override_until` (ISO-8601 with timezone) temporarily override `default_tier` for non-`quick` workspaces, falling back cleanly to `default_tier` once expired or invalid.
- Changes to `models.json` hot-reload automatically by file mtime/size.

## Game-Safe Alerts (`notify.py`)

Pure Win32 stdlib notifications with zero extra dependencies:
- Plays a synthesized soft WAV chime (`BRIDGE_NOTIFY_VOLUME`, default `0.5`, clamped to `0.05–0.85`).
- Displays a click-through, non-activating bottom-right corner pill.
- Automatically detects borderless fullscreen games (excluding desktop apps/shells) and suppresses intrusive popups.
- Optional webhook support via `BRIDGE_WEBHOOK_URL`.

## Security Model

- **Loopback-only server** (`127.0.0.1` / `localhost` / `::1`) — refuses non-loopback binds.
- **Constant-time auth** via `X-Bridge-Key` header or `?key=` query parameter.
- **Secret redaction** in logs, diffs, and tool outputs (`BRIDGE_SECRET`, `?key=`, CSRF tokens, `Bearer`, API key prefixes, private key blocks).
- **Sensitive path blocking** for `.env`, `.env.*`, `.git`, `.ssh`, keys, certs, and `jobs/` / `queue/` — while allowing safe templates (`.env.example`, `.env.sample`, `.env.template`).

See [SECURITY.md](SECURITY.md) for details and responsible disclosure.

## Management Scripts

| Script | Purpose |
| --- | --- |
| `.\setup.ps1` | One-command onboarding (`.venv`, deps, config templates, secret, tunnel check, optional sidecar) |
| `.\start-bridge.ps1` | Run server + tunnel interactively in the foreground (`-ShowKey` to print URL) |
| `.\install-autostart.ps1` | Register hidden Task Scheduler watcher (`AgyBridgeWatcher`) that follows Antigravity desktop app |
| `.\uninstall-autostart.ps1` | Stop watcher/server/tunnel cleanly and remove the scheduled task |
| `.\status-bridge.ps1` | Show watcher status, active sidecar workers, port health, public 401 check, jobs, and logs |
| `.\rotate-key.ps1` | Rotate `BRIDGE_SECRET`, restart `server.py`, verify old→401 / new→200, and copy new URL to clipboard |
| `.\add-workspace-sidecar.ps1` | Add a dedicated workspace sidecar (`-Alias`, `-Path`) and register it in `workspaces.json` |

All PowerShell scripts derive paths dynamically from `$BridgeDir` so the repo can be cloned into any directory name.

## Troubleshooting FAQ

**Sidecar did not pick up task within 8s**
Open **Antigravity → Automations** and ensure the `Gemini - <alias>` sidecar is toggled ON and shows a running worker in `.\status-bridge.ps1`.

**Port 8787 already in use**
Either the background `AgyBridgeWatcher` is already running (check `.\status-bridge.ps1`) or another process is bound to `BRIDGE_PORT`. Stop it or change `BRIDGE_PORT` in `.env`.

**`tools/list` returns HTTP 401**
Verify your connector URL includes the latest `?key=` value (or `X-Bridge-Key` header). After running `.\rotate-key.ps1`, re-paste the new URL from your clipboard into Gemini Web.

**No tunnel binary found**
Install either `winget install Cloudflare.cloudflared` or `winget install Ngrok.Ngrok`, then re-run `.\start-bridge.ps1`.

## Contributing & License

See [CONTRIBUTING.md](CONTRIBUTING.md) for dev setup and PR guidelines. Released under the [MIT License](LICENSE).
