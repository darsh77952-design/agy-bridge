"""Security, authentication, secret redaction, path guards, and payload compaction for agy-bridge v5."""

from __future__ import annotations

import fnmatch
import hmac
import json
import logging
import re
import threading
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

BASE_DIR = Path(__file__).resolve().parent
JOBS_DIR = BASE_DIR / "jobs"
QUEUE_DIR = BASE_DIR / "queue"

MAX_RESPONSE_BYTES = 14_000
TRYCLOUDFLARE_HOST_RE = re.compile(r"^[a-z0-9-]+\.trycloudflare\.com$")
TOOLS_LIST_METHOD_RE = re.compile(rb'"method"\s*:\s*"tools/list"')
_tools_list_cache_lock = threading.Lock()
_tools_list_last_raw: bytes | None = None
_tools_list_last_compacted: bytes | None = None
KEY_QUERY_RE = re.compile(r"([?&]key=)[^&\s\"']+")
CSRF_HEADER_RE = re.compile(
    r"(x-antigravity-csrf-token\s*[:=]\s*['\"]?)([A-Za-z0-9._+/=-]{8,})(['\"]?)",
    re.IGNORECASE,
)
X_BRIDGE_KEY_HEADER_RE = re.compile(
    r"(x-bridge-key\s*[:=]\s*['\"]?)([A-Za-z0-9._+/=-]{8,})(['\"]?)",
    re.IGNORECASE,
)
BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE)
TOKEN_PREFIX_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{20,}|AIza[0-9A-Za-z_-]{20,}|gh[pousr]_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{10,})\b"
)
PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
BRIDGE_SECRET_ASSIGN_RE = re.compile(
    r"(BRIDGE_SECRET\s*=\s*['\"]?)([^\s'\"`)]{8,})(['\"]?)"
)

SENSITIVE_DIR_NAMES = frozenset(
    {".git", ".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker"}
)
SAFE_TEMPLATE_NAMES = frozenset({".env.example", ".env.sample", ".env.template"})
SENSITIVE_EXACT_NAMES = frozenset(
    {
        ".env",
        ".netrc",
        ".npmrc",
        ".pypirc",
        ".git-credentials",
        ".htpasswd",
        ".dockercfg",
        "credentials",
        "auth.json",
        "token.json",
        "kubeconfig",
        "wp-config.php",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
    }
)
SENSITIVE_GLOB_PATTERNS = (
    ".env.*",
    "*.env",
    "*.pem",
    "*.key",
    "*.pfx",
    "*.p12",
    "*.jks",
    "*.keystore",
    "*.ppk",
    "*.asc",
    "*.gpg",
    "*.kdbx",
    "*.ovpn",
    "*.token",
    "id_rsa.*",
    "id_ed25519.*",
    "id_ecdsa.*",
    "id_dsa.*",
    "credentials.*",
    "secrets.*",
    "*client_secret*.json",
    "*service-account*.json",
    "*service_account*.json",
    "*.tfvars",
)

_active_secret: str = ""


def set_active_secret(secret: str) -> None:
    """Register the active BRIDGE_SECRET so redact_secrets() masks it everywhere."""
    global _active_secret
    _active_secret = secret or ""
    _redactor.set_secret(_active_secret)


def redact_secrets(text: str) -> str:
    """Mask BRIDGE_SECRET, ?key=, CSRF tokens, Bearer/API tokens, and private keys."""
    if not text:
        return text
    out = KEY_QUERY_RE.sub(r"\1<REDACTED>", text)
    out = CSRF_HEADER_RE.sub(r"\1<REDACTED>\3", out)
    out = X_BRIDGE_KEY_HEADER_RE.sub(r"\1<REDACTED>\3", out)
    out = BEARER_RE.sub(r"\1<REDACTED>", out)
    out = TOKEN_PREFIX_RE.sub("<REDACTED_TOKEN>", out)
    out = PRIVATE_KEY_BLOCK_RE.sub("<REDACTED_PRIVATE_KEY>", out)
    out = BRIDGE_SECRET_ASSIGN_RE.sub(r"\1<REDACTED>\3", out)
    if _active_secret:
        out = out.replace(_active_secret, "<REDACTED>")
    return out


class SecretRedactingFilter(logging.Filter):
    """Defense-in-depth log filter ensuring secrets never hit server or metric logs."""

    def __init__(self, secret: str = "") -> None:
        super().__init__()
        self._secret = secret

    def set_secret(self, secret: str) -> None:
        self._secret = secret or ""

    def _redact(self, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        out = redact_secrets(value)
        if self._secret:
            out = out.replace(self._secret, "<REDACTED>")
        return out

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self._redact(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(self._redact(a) for a in record.args)
            elif isinstance(record.args, dict):
                record.args = {k: self._redact(v) for k, v in record.args.items()}
        return True


_redactor = SecretRedactingFilter()


def get_log_redactor() -> SecretRedactingFilter:
    return _redactor


def json_compact(obj: dict[str, Any]) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def json_len(obj: dict[str, Any]) -> int:
    return len(json_compact(obj).encode("utf-8"))


def _trim_string_to_fit(
    trimmed: dict[str, Any], key: str, max_bytes: int
) -> None:
    """Binary-search-trim trimmed[key] so the serialized payload fits max_bytes."""
    val = trimmed.get(key)
    if not isinstance(val, str) or not val or json_len(trimmed) <= max_bytes:
        return
    suffix = "...[trunc]"
    # Check if even an empty value leaves payload over budget (another huge field exists).
    trimmed[key] = ""
    if json_len(trimmed) > max_bytes:
        trimmed[key] = val[: min(len(val), 80)] + (suffix if len(val) > 80 else "")
        return

    lo, hi = 0, len(val)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = val[:mid] + (suffix if mid < len(val) else "")
        trimmed[key] = cand
        if json_len(trimmed) <= max_bytes:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    trimmed[key] = best


def clamp_response(
    payload: dict[str, Any], max_bytes: int = MAX_RESPONSE_BYTES
) -> dict[str, Any]:
    """Ensure compact JSON response fits <= max_bytes without wiping valid data."""
    if json_len(payload) <= max_bytes:
        return payload

    trimmed = dict(payload)
    trimmed["truncated"] = True

    string_keys = ("c", "summary", "diff", "log", "status", "diff_stat", "staged", "error", "tree")
    list_keys = ("files", "hits", "chats", "turns", "tail", "w")

    # Pass 1: shrink oversized strings (longest first) while preserving structure.
    present_strs = [
        k for k in string_keys if isinstance(trimmed.get(k), str) and len(trimmed[k]) > 40
    ]
    present_strs.sort(key=lambda k: len(trimmed[k]), reverse=True)
    for k in present_strs:
        if json_len(trimmed) <= max_bytes:
            break
        _trim_string_to_fit(trimmed, k, max_bytes)

    # Pass 2: trim dict 'w' (from op_ws(detail='full')) and list fields.
    w_val = trimmed.get("w")
    if isinstance(w_val, dict) and json_len(trimmed) > max_bytes:
        w_copy = dict(w_val)
        trimmed["w"] = w_copy
        while w_copy and json_len(trimmed) > max_bytes:
            w_copy.pop(next(reversed(w_copy)))

    for k in list_keys:
        val = trimmed.get(k)
        if not isinstance(val, list) or json_len(trimmed) <= max_bytes:
            continue
        lst = list(val)
        trimmed[k] = lst
        pop_front = k == "tail"
        while len(lst) > 1 and json_len(trimmed) > max_bytes:
            lst.pop(0 if pop_front else -1)
        if len(lst) == 1 and json_len(trimmed) > max_bytes:
            item = lst[0]
            if isinstance(item, dict):
                trim_field = (
                    "c"
                    if isinstance(item.get("c"), str)
                    else ("t" if isinstance(item.get("t"), str) else None)
                )
                if trim_field is not None:
                    item_copy = dict(item)
                    if trim_field == "c":
                        item_copy["truncated"] = True
                    lst[0] = item_copy
                    full_val = item_copy[trim_field]
                    lo, hi = 0, len(full_val)
                    best_val = ""
                    while lo <= hi:
                        mid = (lo + hi) // 2
                        item_copy[trim_field] = full_val[:mid] + (
                            "...[trunc]" if mid < len(full_val) else ""
                        )
                        if json_len(trimmed) <= max_bytes:
                            best_val = item_copy[trim_field]
                            lo = mid + 1
                        else:
                            hi = mid - 1
                    item_copy[trim_field] = best_val
            if json_len(trimmed) > max_bytes:
                lst.clear()

    # Pass 3: second binary-search pass on string fields now that lists are trimmed.
    if json_len(trimmed) > max_bytes:
        for k in present_strs:
            if json_len(trimmed) <= max_bytes:
                break
            _trim_string_to_fit(trimmed, k, max_bytes)

    # Pass 4: absolute last resort if metadata itself exceeds max_bytes.
    if json_len(trimmed) > max_bytes:
        keep_keys = (
            "truncated",
            "job_id",
            "jid",
            "status",
            "p",
            "s",
            "n",
            "cid",
            "scope",
            "page",
            "git",
            "sid",
            "dur_s",
            "error_kind",
            "next_action",
        )
        minimal: dict[str, Any] = {"truncated": True}
        for k in keep_keys:
            if k in trimmed and k != "truncated":
                v = trimmed[k]
                minimal[k] = v[:120] if isinstance(v, str) else v
                if json_len(minimal) > max_bytes:
                    minimal.pop(k, None)
        return minimal
    return trimmed


def is_sensitive_relative_path(parts: tuple[str, ...]) -> bool:
    if not parts:
        return True
    for part in parts[:-1]:
        if part.lower() in SENSITIVE_DIR_NAMES:
            return True
    name_lower = parts[-1].lower()
    if name_lower in SAFE_TEMPLATE_NAMES:
        return False
    if name_lower in SENSITIVE_DIR_NAMES or name_lower in SENSITIVE_EXACT_NAMES:
        return True
    return any(fnmatch.fnmatch(name_lower, pattern) for pattern in SENSITIVE_GLOB_PATTERNS)


def is_sensitive_path_str(rel_path: str) -> bool:
    normalized = rel_path.replace("\\", "/")
    parts = tuple(p for p in normalized.split("/") if p not in ("", "."))
    if not parts or any(p == ".." for p in parts):
        return True
    return is_sensitive_relative_path(parts)


def is_blocked_target(target: Path) -> bool:
    """Block agy-bridge/jobs and agy-bridge/queue even when reached via any root."""
    try:
        res = target.resolve(strict=False)
        for blocked in (JOBS_DIR.resolve(strict=False), QUEUE_DIR.resolve(strict=False)):
            if res == blocked or res.is_relative_to(blocked):
                return True
    except OSError:
        return True
    return False


def resolve_safe_project_path(
    root: Path, relative_path: str, *, allow_dir: bool = False
) -> tuple[Path, str]:
    """Validate relative_path stays inside root and is not sensitive or bridge-internal."""
    if not isinstance(relative_path, str) or not relative_path.strip():
        raise ValueError("Path must be a non-empty string.")
    if "\x00" in relative_path:
        raise ValueError("Path contains invalid null byte.")
    if relative_path.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", relative_path):
        raise ValueError("Absolute or drive-qualified paths are not allowed.")

    normalized = relative_path.replace("\\", "/")
    raw_parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if not raw_parts:
        if allow_dir:
            root_resolved = root.resolve(strict=True)
            return root_resolved, "."
        raise ValueError("Path must point to a file.")
    if any(p == ".." for p in raw_parts):
        raise ValueError("Path traversal ('..') is not allowed.")
    if is_sensitive_relative_path(tuple(raw_parts)):
        raise ValueError("Access to sensitive or internal bridge files is blocked.")

    root_resolved = root.resolve(strict=True)
    cursor = root_resolved
    for part in raw_parts:
        cursor = cursor / part
        if not cursor.exists():
            raise ValueError(f"Not found: {'/'.join(raw_parts)}")
        cur_resolved = cursor.resolve(strict=True)
        if not cur_resolved.is_relative_to(root_resolved):
            raise ValueError("Path escapes the allowlisted workspace root.")
        if is_blocked_target(cur_resolved):
            raise ValueError("Access to agy-bridge jobs/queue is blocked.")

    target = cursor.resolve(strict=True)
    rel_resolved = target.relative_to(root_resolved)
    if rel_resolved.parts and is_sensitive_relative_path(rel_resolved.parts):
        raise ValueError("Access to sensitive or internal bridge files is blocked.")
    if allow_dir:
        if not target.is_dir():
            raise ValueError("Path must point to a directory.")
    elif not target.is_file():
        raise ValueError("Path must point to a regular file.")
    return target, (rel_resolved.as_posix() if rel_resolved.parts else ".")


def compact_tools_list_bytes(raw_body: bytes) -> bytes:
    """Compact tools/list JSON while preserving annotations.readOnlyHint & destructiveHint."""
    global _tools_list_last_raw, _tools_list_last_compacted
    with _tools_list_cache_lock:
        if _tools_list_last_raw == raw_body and _tools_list_last_compacted is not None:
            return _tools_list_last_compacted
    try:
        doc = json.loads(raw_body)
    except Exception:
        return raw_body
    tools = (doc.get("result") or {}).get("tools") if isinstance(doc, dict) else None
    if not isinstance(tools, list):
        return raw_body

    for tool in tools:
        if not isinstance(tool, dict):
            continue
        tool.pop("title", None)
        ann = tool.get("annotations")
        if isinstance(ann, dict):
            kept: dict[str, Any] = {}
            if ann.get("readOnlyHint") is True:
                kept["readOnlyHint"] = True
            if "destructiveHint" in ann and ann["destructiveHint"] is not None:
                kept["destructiveHint"] = ann["destructiveHint"]
            if kept:
                tool["annotations"] = kept
            else:
                tool.pop("annotations", None)
        schema = tool.get("inputSchema")
        if isinstance(schema, dict):
            schema.pop("title", None)
            schema.pop("$schema", None)
            if schema.get("additionalProperties") is True:
                schema.pop("additionalProperties", None)
            required = set(schema.get("required") or [])
            props = schema.get("properties")
            if isinstance(props, dict):
                for pname, pspec in props.items():
                    if not isinstance(pspec, dict):
                        continue
                    pspec.pop("title", None)
                    pspec.pop("description", None)
                    any_of = pspec.get("anyOf")
                    if isinstance(any_of, list):
                        non_null = [
                            x for x in any_of if isinstance(x, dict) and x.get("type") != "null"
                        ]
                        if len(non_null) == 1:
                            pspec.pop("anyOf", None)
                            for k, v in non_null[0].items():
                                pspec.setdefault(k, v)
                    if pname not in required or pspec.get("default") in (None, False, "", 0):
                        pspec.pop("default", None)
                    items = pspec.get("items")
                    if isinstance(items, dict):
                        items.pop("title", None)
                        if items.get("additionalProperties") is True:
                            items.pop("additionalProperties", None)
    compacted = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with _tools_list_cache_lock:
        _tools_list_last_raw = raw_body
        _tools_list_last_compacted = compacted
    return compacted


class BridgeAuthMiddleware:
    """ASGI security gate: Host/Origin checks, HMAC auth, headers, and tools/list compaction."""

    def __init__(
        self,
        app: ASGIApp,
        secret: str,
        *,
        allowed_hosts: set[str],
        allowed_origins: list[str],
        allow_trycloudflare: bool = True,
    ) -> None:
        self.app = app
        self._secret_bytes = secret.encode("utf-8")
        self._allowed_hosts = {h.lower() for h in allowed_hosts}
        self._allowed_origins = [o.lower() for o in allowed_origins]
        self._allow_trycloudflare = allow_trycloudflare

    def _is_allowed_host(self, raw_host: str | None) -> bool:
        if not raw_host:
            return False
        host_val = raw_host.strip().lower()
        if host_val.startswith("["):
            end = host_val.find("]")
            if end == -1:
                return False
            hostname = host_val[: end + 1]
            rest = host_val[end + 1 :]
            if rest and not re.fullmatch(r":\d+", rest):
                return False
        else:
            hostname, colon, port = host_val.rpartition(":")
            if not (colon and port.isascii() and port.isdigit()):
                hostname = host_val

        if hostname in ("127.0.0.1", "localhost", "[::1]"):
            return True
        if host_val in self._allowed_hosts or hostname in self._allowed_hosts:
            return True
        if self._allow_trycloudflare and TRYCLOUDFLARE_HOST_RE.fullmatch(hostname):
            return True
        return False

    def _is_allowed_origin(self, raw_origin: str) -> bool:
        origin = raw_origin.strip().lower().rstrip("/")
        for pat in self._allowed_origins:
            if pat.endswith(":*"):
                prefix = pat[:-1]
                if origin.startswith(prefix) and origin[len(prefix) :].isdigit():
                    return True
            elif origin == pat.rstrip("/"):
                return True
        if origin.startswith("https://"):
            host_part = origin[8:]
            if host_part in self._allowed_hosts:
                return True
            if self._allow_trycloudflare and TRYCLOUDFLARE_HOST_RE.fullmatch(host_part):
                return True
        return False

    def _is_authorized(self, scope: Scope, headers: Headers) -> bool:
        query_string = scope.get("query_string", b"").decode("latin-1")
        params = parse_qs(query_string, keep_blank_values=True)
        query_keys = params.get("key", [])
        header_keys = headers.getlist("x-bridge-key")

        if len(query_keys) > 1 or len(header_keys) > 1:
            return False
        if not query_keys and not header_keys:
            return False
        if query_keys and not hmac.compare_digest(
            query_keys[0].encode("utf-8"), self._secret_bytes
        ):
            return False
        if header_keys and not hmac.compare_digest(
            header_keys[0].strip().encode("utf-8"), self._secret_bytes
        ):
            return False
        return True

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        sec_headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        if scope.get("path", "") != "/mcp":
            await JSONResponse({"error": "Not found"}, status_code=404, headers=sec_headers)(
                scope, receive, send
            )
            return

        headers = Headers(scope=scope)
        hosts = headers.getlist("host")
        if len(hosts) != 1 or not self._is_allowed_host(hosts[0]):
            await JSONResponse({"error": "Invalid Host header"}, status_code=421, headers=sec_headers)(
                scope, receive, send
            )
            return

        origins = headers.getlist("origin")
        if origins and any(not self._is_allowed_origin(o) for o in origins):
            await JSONResponse({"error": "Invalid Origin header"}, status_code=403, headers=sec_headers)(
                scope, receive, send
            )
            return

        if not self._is_authorized(scope, headers):
            await JSONResponse({"error": "Unauthorized"}, status_code=401, headers=sec_headers)(
                scope, receive, send
            )
            return

        # Peek request chunks (without delaying/buffering) to detect tools/list requests ONLY.
        is_tools_list_req = False
        req_peeked = bytearray()

        async def peeking_receive() -> dict[str, Any]:
            nonlocal is_tools_list_req
            msg = await receive()
            if msg.get("type") == "http.request" and len(req_peeked) < 4096:
                req_peeked.extend(msg.get("body", b"")[: 4096 - len(req_peeked)])
                if TOOLS_LIST_METHOD_RE.search(req_peeked):
                    is_tools_list_req = True
            return msg

        start_headers: list[tuple[bytes, bytes]] = []
        body_chunks: list[bytes] = []
        status_code = 200
        compact_this = False

        async def send_with_security_headers(message: dict[str, Any]) -> None:
            nonlocal start_headers, status_code, compact_this
            if message["type"] == "http.response.start":
                status_code = int(message.get("status", 200))
                raw_headers = list(message.get("headers", []))
                existing = {k.lower() for k, _ in raw_headers}
                if b"cache-control" not in existing:
                    raw_headers.append((b"cache-control", b"no-store"))
                if b"x-content-type-options" not in existing:
                    raw_headers.append((b"x-content-type-options", b"nosniff"))
                is_json = any(
                    k.lower() == b"content-type" and b"application/json" in v.lower()
                    for k, v in raw_headers
                )
                compact_this = is_tools_list_req and is_json and status_code == 200
                start_headers = raw_headers
                if not compact_this:
                    await send({**message, "headers": raw_headers})
            elif message["type"] == "http.response.body":
                if not compact_this:
                    await send(message)
                    return
                body_chunks.append(message.get("body", b""))
                if not message.get("more_body", False):
                    full_body = compact_tools_list_bytes(b"".join(body_chunks))
                    out_headers = [
                        (k, v) for k, v in start_headers if k.lower() != b"content-length"
                    ]
                    out_headers.append((b"content-length", str(len(full_body)).encode("ascii")))
                    await send(
                        {"type": "http.response.start", "status": status_code, "headers": out_headers}
                    )
                    await send({"type": "http.response.body", "body": full_body, "more_body": False})

        await self.app(scope, peeking_receive, send_with_security_headers)
