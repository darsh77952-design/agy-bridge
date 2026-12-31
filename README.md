# agy-bridge v5.5

Locked-down local Streamable HTTP MCP bridge (`127.0.0.1:8787/mcp`) connecting Gemini Web and other Streamable HTTP MCP clients to Antigravity desktop sidecars—with token-optimized tools, model tiering, and game-safe desktop alerts.

## Architecture

```
MCP Client (e.g. Gemini Web)
   │  HTTPS (cloudflared or ngrok)
   ▼
127.0.0.1:8787/mcp  (server.py + BridgeAuthMiddleware)
   ├── inspect()  ──► read-only local filesystem, git & Antigravity chat DB (0 tokens)
   ├── run()      ──► queue/<sidecar>/*.req.json ──► Antigravity sidecar (worker.py)
   ├── check()    ──► incremental transcript watcher + paginated git diffs
   └── cancel()   ──► marks job cancelled in bridge
```

## Security Model

- **Loopback-only bind:** `server.py` refuses any non-loopback bind address.
- **Bearer/path secret auth:** Requires a 32+ character `BRIDGE_SECRET` (auto-generated into `.env`).
- **Origin & Host validation:** Restricts origins (`https://gemini.google.com`, localhost, optional `ALLOWED_ORIGINS`) and hosts (`NGROK_DOMAIN`, `ALLOWED_HOSTS`, or `*.trycloudflare.com` when `ALLOW_TRYCLOUDFLARE=1`).
- **Path & secret guards:** Blocks traversal, `.env*`, private keys, credentials, `.git/`, `jobs/`, and `queue/`. All outputs, diffs, logs, and notifications pass through `redact_secrets`.
- **No external alert dependencies:** Game-safe chimes and corner pills use pure Python stdlib + Win32 `ctypes` + `winsound`.

## 4 MCP Tools

Compact schemas keep `tools/list` at `1,345 B`:

1. **`inspect(op, w="", p="", s=1, e=200, batch=None, detail="brief")`** *(read-only)*
   Zero-token inspection: `ws`, `ls`, `find` (regex, `glob:`, or `dir::query`), `read` (single or `batch`), `git`, and `chats` (supports negative `s` tail such as `s=-10`).
2. **`run(w, prompt, tier="", mode="accept-edits", sid="", ephem=None, wait=45, model="")`**
   Dispatches a task to the workspace sidecar and waits up to 45s. Returns early with `"est"` if the task estimates `>= 2m`. `quick` defaults to `low` + `ephem=True` (auto-deletes on completion).
3. **`check(jid, op="status", page=1, file="", wait=45, detail="brief")`** *(read-only)*
   Polls task status (`<520 B` brief), paginated `--unified=1` git diffs, or transcript logs.
4. **`cancel(jid)`** *(destructive)*
   Marks a running task cancelled in the bridge.

## Model Tiering (`models.json`)

Copy `models.example.json` to `models.json` to customize tiers:

| Tier | Default Model ID | Use Case |
|------|------------------|----------|
| `low` | `gemini-helium-low` | Default for `quick` (downloads, simple checks) |
| `med` | `gemini-helium-medium` | Small targeted fixes (alias: `medium`) |
| `high` | `gemini-helium-high` | Default for code workspaces |
| `xhigh` | `gemini-helium-xhigh` | Complex multi-file tasks |

`max_kept_chats` (`1` default) keeps the newest N non-ephemeral `[Gemini]` bridge chats per sidecar (`0` auto-deletes on completion; `< 0` disables pruning).

## Game-Safe Alerts (`notify.py`)

Alerts fire only on final task completion or failure (no mid-task alerts) when a task ran in the background (`>= 45s` or `notify_on_done`). They automatically suppress themselves when a fullscreen or borderless-fullscreen game or presentation is active (`SHQueryUserNotificationState` + foreground window heuristic).

- **`BRIDGE_NOTIFY`**: `pill+chime` (default, `1` maps here), `pill`, `chime`, `toast` (legacy WinRT toast), or `off` / `0` (disabled).
- **`BRIDGE_NOTIFY_VOLUME`**: Soft synthesized WAV chime volume (default `0.5`, clamped `0.05..0.85`).
- **`BRIDGE_WEBHOOK_URL`**: Optional HTTP(S) webhook URL receiving `{title, body, kind, source}` JSON POSTs.

The floating corner pill uses `WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TRANSPARENT | WS_EX_LAYERED` so it is click-through, never steals focus, and never pops an auto-hidden taskbar. It auto-skips when `Antigravity.exe` is already focused (while still playing the chime).

## Windows Setup

1. **Create virtual environment and install dependencies:**
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\pip install -r requirements.txt
   ```
2. **Copy config templates:**
   ```powershell
   Copy-Item .env.example .env
   Copy-Item workspaces.example.json workspaces.json
   Copy-Item models.example.json models.json
   ```
   Edit `workspaces.json` with your local project paths. Optionally set `AUTO_DISCOVER_ROOT=C:\Projects` in `.env` to auto-discover project subfolders.
3. **Install a tunnel CLI:**
   Install either `cloudflared` (default quick tunnel) or `ngrok` (if setting `NGROK_DOMAIN` in `.env`).
4. **Register a workspace sidecar:**
   ```powershell
   .\add-workspace-sidecar.ps1 -Alias my-app -Path C:\Projects\my-app
   ```
   Then open **Antigravity → Automations** and toggle `Gemini - my-app` ON.
5. **Install autostart watcher:**
   ```powershell
   .\install-autostart.ps1
   ```
   Starts and stops the bridge + tunnel automatically with `Antigravity.exe`.

## Management Scripts

- `.\status-bridge.ps1` — Check watcher, server, tunnel, jobs, metrics, and logs (no secrets printed).
- `.\rotate-key.ps1` — Rotate `BRIDGE_SECRET`, restart `server.py`, and copy the new connector URL to clipboard.
- `.\uninstall-autostart.ps1` — Remove the per-user logon watcher task.

## License

MIT
