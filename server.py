"""Locked-down Streamable HTTP MCP bridge server (v5.5, Sidecar-only, 4 tools)."""

from __future__ import annotations

import argparse
import functools
import json
import logging
import os
import secrets
import sys
import time
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable

import uvicorn
from dotenv import dotenv_values
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.types import ASGIApp

from inspect_ops import (
    configure_auto_discover,
    op_chats,
    op_find,
    op_git,
    op_ls,
    op_read,
    op_ws,
    resolve_workspace,
)
from security import (
    BridgeAuthMiddleware,
    get_log_redactor,
    json_compact,
    set_active_secret,
)
from sidecar import (
    DEFAULT_MAX_CONCURRENT_TASKS,
    DEFAULT_MAX_WAIT_SECONDS,
    DEFAULT_TASK_TIMEOUT_SECONDS,
    DEFAULT_WAIT_SECONDS,
    JOBS_DIR,
    JobManager,
)

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
LOGS_DIR = BASE_DIR / "logs"
SERVER_LOG_PATH = LOGS_DIR / "server.log"
METRICS_LOG_PATH = LOGS_DIR / "metrics.jsonl"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
MAX_HTTP_BODY_BYTES = 256 * 1024
MIN_SECRET_LENGTH = 32

logger = logging.getLogger("agy-bridge")
metrics_logger = logging.getLogger("agy-bridge.metrics")


def _configure_logging(secret: str = "") -> None:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    set_active_secret(secret)
    redactor = get_log_redactor()
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for existing in list(root.handlers):
        root.removeHandler(existing)

    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    sh.addFilter(redactor)
    root.addHandler(sh)

    fh = RotatingFileHandler(SERVER_LOG_PATH, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    fh.addFilter(redactor)
    root.addHandler(fh)

    metrics_logger.setLevel(logging.INFO)
    metrics_logger.propagate = False
    for existing in list(metrics_logger.handlers):
        metrics_logger.removeHandler(existing)
    mh = RotatingFileHandler(METRICS_LOG_PATH, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
    mh.setFormatter(logging.Formatter("%(message)s"))
    mh.addFilter(redactor)
    metrics_logger.addHandler(mh)


def _record_metric(
    tool: str,
    duration_ms: float,
    response_bytes: int,
    *,
    job_id: str | None = None,
    status: str | None = None,
    is_error: bool = False,
) -> None:
    entry: dict[str, Any] = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "tool": tool,
        "duration_ms": round(duration_ms, 1),
        "response_bytes": response_bytes,
        "job_id": job_id,
        "is_error": is_error,
    }
    if status is not None:
        entry["status"] = status
    metrics_logger.info(json.dumps(entry, separators=(",", ":")))


def _write_env_secret(env_path: Path, secret: str) -> None:
    existing_text = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
    lines = existing_text.splitlines()
    new_lines: list[str] = []
    replaced = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("BRIDGE_SECRET=") or stripped.startswith("export BRIDGE_SECRET="):
            new_lines.append(f"BRIDGE_SECRET={secret}")
            replaced = True
        else:
            new_lines.append(line)
    if not replaced:
        new_lines.insert(0, f"BRIDGE_SECRET={secret}")
    tmp = env_path.with_name(env_path.name + ".tmp")
    tmp.write_text("\n".join(new_lines) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp, env_path)


def rotate_env_secret(env_path: Path = ENV_PATH) -> None:
    old_secret = ""
    if env_path.exists():
        old_secret = str(dotenv_values(env_path).get("BRIDGE_SECRET") or "").strip()
    new_secret = secrets.token_urlsafe(48)
    while new_secret == old_secret:
        new_secret = secrets.token_urlsafe(48)
    _write_env_secret(env_path, new_secret)


def ensure_env_secret(env_path: Path = ENV_PATH) -> dict[str, str]:
    values: dict[str, str] = {}
    if env_path.exists():
        values = {k: str(v) for k, v in dotenv_values(env_path).items() if v is not None}

    for key in (
        "BRIDGE_SECRET",
        "BRIDGE_HOST",
        "BRIDGE_PORT",
        "NGROK_DOMAIN",
        "ALLOWED_HOSTS",
        "ALLOWED_ORIGINS",
        "ALLOW_TRYCLOUDFLARE",
        "MAX_CONCURRENT_TASKS",
        "TASK_TIMEOUT_SECONDS",
        "DEFAULT_WAIT_SECONDS",
        "MAX_WAIT_SECONDS",
        "AUTO_DISCOVER_ROOT",
        "BRIDGE_NOTIFY",
        "BRIDGE_NOTIFY_VOLUME",
        "BRIDGE_WEBHOOK_URL",
    ):
        if os.environ.get(key):
            values[key] = os.environ[key]

    secret = values.get("BRIDGE_SECRET", "").strip()
    if not secret:
        secret = secrets.token_urlsafe(48)
        _write_env_secret(env_path, secret)
        values["BRIDGE_SECRET"] = secret
    elif len(secret) < MIN_SECRET_LENGTH:
        raise RuntimeError(f"BRIDGE_SECRET must be at least {MIN_SECRET_LENGTH} characters long.")
    return values


def _parse_csv_env(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [item.strip().lower() for item in raw.split(",") if item.strip()]


def _instrument_tool(
    name: str, fn: Callable[..., dict[str, Any]], *, job_id: str | None = None
) -> Callable[..., str]:
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> str:
        t0 = time.perf_counter()
        jid_arg = job_id or kwargs.get("jid") or kwargs.get("job_id")
        try:
            payload = fn(*args, **kwargs)
            encoded = json_compact(payload)
            _record_metric(
                name,
                (time.perf_counter() - t0) * 1000.0,
                len(encoded.encode("utf-8")),
                job_id=payload.get("jid") or payload.get("job_id") or (str(jid_arg) if jid_arg else None),
                status=payload.get("status"),
                is_error=False,
            )
            return encoded
        except (ValueError, RuntimeError) as exc:
            msg = str(exc)
            _record_metric(
                name,
                (time.perf_counter() - t0) * 1000.0,
                len(msg.encode("utf-8")),
                job_id=str(jid_arg) if jid_arg else None,
                is_error=True,
            )
            raise ToolError(msg) from exc

    return wrapper


def create_app(env_values: dict[str, str]) -> ASGIApp:
    configure_auto_discover(env_values.get("AUTO_DISCOVER_ROOT", ""))
    for nkey in ("BRIDGE_NOTIFY", "BRIDGE_NOTIFY_VOLUME", "BRIDGE_WEBHOOK_URL"):
        if env_values.get(nkey):
            os.environ.setdefault(nkey, env_values[nkey])
    secret = env_values["BRIDGE_SECRET"]
    timeout_seconds = int(env_values.get("TASK_TIMEOUT_SECONDS") or DEFAULT_TASK_TIMEOUT_SECONDS)
    max_concurrent = int(env_values.get("MAX_CONCURRENT_TASKS") or DEFAULT_MAX_CONCURRENT_TASKS)
    max_wait = int(env_values.get("MAX_WAIT_SECONDS") or DEFAULT_MAX_WAIT_SECONDS)
    default_wait = int(env_values.get("DEFAULT_WAIT_SECONDS") or DEFAULT_WAIT_SECONDS)
    allow_trycloudflare = env_values.get("ALLOW_TRYCLOUDFLARE", "1").strip() != "0"

    allowed_hosts: set[str] = set(_parse_csv_env(env_values.get("ALLOWED_HOSTS")))
    ngrok_domain = env_values.get("NGROK_DOMAIN", "").strip().lower()
    if ngrok_domain:
        allowed_hosts.add(ngrok_domain.removeprefix("https://").removeprefix("http://").strip("/"))

    allowed_origins = [
        "https://gemini.google.com",
        "http://127.0.0.1:*",
        "http://localhost:*",
        "http://[::1]:*",
        *_parse_csv_env(env_values.get("ALLOWED_ORIGINS")),
    ]

    jobs = JobManager(
        JOBS_DIR,
        timeout_seconds=timeout_seconds,
        max_concurrent=max_concurrent,
        default_wait_seconds=default_wait,
        max_wait_seconds=max_wait,
    )

    mcp = MCPServer(
        name="agy-bridge",
        title="Antigravity Bridge",
        instructions=(
            "agy-bridge v5.4. run/check wait 45s. "
            "running/waiting_for_approval:STOP, do not poll. "
            "inspect: read-only ws/code/git/chats."
        ),
    )

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False),
    )
    def inspect(
        op: str,
        w: str = "",
        p: str = "",
        s: int = 1,
        e: int = 200,
        batch: list[dict[str, Any]] | None = None,
        detail: str = "brief",
    ) -> str:
        """ws|ls|find(dir::q|glob)|read|git|chats"""

        def _impl() -> dict[str, Any]:
            kind = (op or "").strip().lower()
            if kind == "ws":
                return op_ws(detail=detail)
            if kind == "ls":
                return op_ls(w=w, p=p, e=e)
            if kind == "find":
                return op_find(w=w, p=p)
            if kind == "read":
                return op_read(w=w, p=p, s=s, e=e, batch=batch)
            if kind == "git":
                return op_git(w=w)
            if kind == "chats":
                return op_chats(p=p, s=s, e=e, detail=detail)
            raise ValueError(f"Unknown op {op!r}. Allowed: ws, ls, find, read, git, chats.")

        return _instrument_tool("inspect", _impl)()

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False),
    )
    def run(
        w: str,
        prompt: str,
        tier: str = "",
        mode: str = "accept-edits",
        sid: str = "",
        ephem: bool | None = None,
        wait: int = DEFAULT_WAIT_SECONDS,
        model: str = "",
    ) -> str:
        """Helium 45s; low|med|high|xhigh|gemini-*. STOP if running"""

        def _impl() -> dict[str, Any]:
            alias, root = resolve_workspace(w)
            return jobs.start_task(
                workspace_alias=alias,
                workspace_path=root,
                prompt=prompt,
                tier=tier,
                mode=mode,
                session_id=sid or None,
                wait_seconds=wait,
                ephemeral=ephem,
                model=model or None,
            )

        return _instrument_tool("run", _impl)()

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False),
    )
    def check(
        jid: str,
        op: str = "status",
        page: int = 1,
        file: str = "",
        wait: int = DEFAULT_WAIT_SECONDS,
        detail: str = "brief",
    ) -> str:
        """status|diff|logs 45s; STOP"""

        def _impl() -> dict[str, Any]:
            kind = (op or "status").strip().lower()
            if kind == "status":
                return jobs.get_status(job_id=jid, wait_seconds=wait, detail=detail)
            if kind == "diff":
                return jobs.get_diff(job_id=jid, page=page, file_filter=file or None)
            if kind == "logs":
                return jobs.get_logs(job_id=jid)
            raise ValueError(f"Unknown op {op!r}. Allowed: status, diff, logs.")

        return _instrument_tool("check", _impl, job_id=jid or None)()

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True),
    )
    def cancel(jid: str) -> str:
        """Cancel"""
        return _instrument_tool("cancel", lambda: jobs.cancel_task(job_id=jid), job_id=jid or None)()

    transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        validate_host=False,
        validate_origin=True,
        allowed_origins=allowed_origins,
    )

    starlette_app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        max_request_body_size=MAX_HTTP_BODY_BYTES,
        transport_security=transport_security,
        host=env_values.get("BRIDGE_HOST") or DEFAULT_HOST,
    )

    return BridgeAuthMiddleware(
        starlette_app,
        secret=secret,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
        allow_trycloudflare=allow_trycloudflare,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Antigravity local MCP bridge server v5.5")
    parser.add_argument("--ensure-env", action="store_true", help="Ensure .env BRIDGE_SECRET and exit.")
    parser.add_argument("--rotate-key", action="store_true", help="Rotate BRIDGE_SECRET in .env and exit.")
    parser.add_argument("--host", default=None, help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="Bind port (default: 8787)")
    args = parser.parse_args()

    if args.rotate_key:
        rotate_env_secret()
        return 0

    env_values = ensure_env_secret()
    if args.ensure_env:
        return 0

    _configure_logging(env_values["BRIDGE_SECRET"])
    host = args.host or env_values.get("BRIDGE_HOST") or DEFAULT_HOST
    port = args.port or int(env_values.get("BRIDGE_PORT") or DEFAULT_PORT)
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise RuntimeError(f"Refusing non-loopback bind {host!r}.")

    app = create_app(env_values)
    logger.info("Starting agy-bridge v5.5 on http://%s:%d/mcp", host, port)
    uvicorn.run(app, host=host, port=port, log_level="warning", access_log=False, log_config=None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
