# Security Policy

## Security Architecture

`agy-bridge` is designed to expose a tightly scoped, authenticated MCP endpoint from a local Windows machine to Gemini Web:

- **Loopback-only bind:** `server.py` refuses to bind to any host outside `127.0.0.1`, `localhost`, or `::1`. Remote traffic enters only through your configured HTTPS tunnel (`cloudflared` or `ngrok` with `--inspect=false`).
- **Constant-time authentication:** Every `/mcp` request requires a valid `BRIDGE_SECRET` (48-byte URL-safe token generated locally in `.env`), passed via `X-Bridge-Key` header or `?key=` query parameter and checked with `hmac.compare_digest`.
- **Origin & Host validation:** DNS rebinding protection and origin allowlisting (`https://gemini.google.com`, loopback, and optional `ALLOWED_ORIGINS`).
- **Secret redaction:** `security.py` scrubs `BRIDGE_SECRET`, `?key=`, CSRF headers, `Bearer` tokens, API key prefixes, and private key blocks from logs, tool responses, and git diffs.
- **Blocked sensitive paths:** File reads, directory listings, finds, and diffs block `.git`, `.ssh`, `.gnupg`, `.aws`, `.azure`, `.kube`, `.docker`, `.env`, `.env.*` (except safe templates `.env.example`, `.env.sample`, `.env.template`), private keys, certificates, credentials files, and internal bridge `jobs/` / `queue/` directories.
- **Safe sidecar ownership:** `worker.py` only deletes conversations strictly tracked in `ephemeral_owned.json` or `bridge_owned.json`, and never deletes manual user chats.

## Reporting a Vulnerability

If you discover a security vulnerability, **please do not open a public issue**.

Instead, use GitHub Security Advisories (**Security → Report a vulnerability**) on this repository with:
1. A clear description of the issue and impact.
2. Steps or a minimal proof of concept to reproduce.
3. Your OS, Python version, and `agy-bridge` version.

We will acknowledge reports and work on a fix promptly.
