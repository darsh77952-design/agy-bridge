"""Read-only workspace, filesystem, git, and chat inspection operations (zero Antigravity tokens)."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import sqlite3
import threading
from collections import Counter
from pathlib import Path
from typing import Any

from git_ops import get_git_summary, is_git_repo
from security import (
    clamp_response,
    is_blocked_target,
    is_sensitive_path_str,
    is_sensitive_relative_path,
    json_len,
    redact_secrets,
    resolve_safe_project_path,
)

BASE_DIR = Path(__file__).resolve().parent
WORKSPACES_PATH = BASE_DIR / "workspaces.json"
BRAIN_DIR = Path.home() / ".gemini" / "antigravity" / "brain"
CHATS_DB_PATH = Path.home() / ".gemini" / "antigravity" / "conversation_summaries.db"
AUTO_DISCOVER_DEFAULT: Path | None = None
AUTO_DISCOVER_SKIP = frozenset({"agy-bridge", "_archive", "node_modules", "__pycache__", "dist", "build", "out"})

ALIAS_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)

SKIP_WALK_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        "target",
        "dist",
        "build",
        "out",
        ".next",
        ".nuxt",
        ".turbo",
        ".cache",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".svelte-kit",
        ".parcel-cache",
    }
)

LS_MAX_BYTES = 3_000
FIND_MAX_BYTES = 4_000
FIND_MAX_HITS = 40
FIND_MAX_FILE_BYTES = 512 * 1024
READ_MAX_LINES = 400
READ_MAX_FILE_BYTES = 5 * 1024 * 1024
READ_BATCH_MAX_ITEMS = 10
READ_BATCH_MAX_BYTES = 10_000
CHATS_LIST_MAX_BYTES = 4_000
CHATS_TURNS_MAX_BYTES = 8_000

_auto_discover_root: Path | None = AUTO_DISCOVER_DEFAULT
_ws_lock = threading.Lock()
_ws_sig: tuple[int, int, int] | None = None
_ws_val: dict[str, Path] | None = None


def configure_auto_discover(raw_root: str) -> None:
    global _auto_discover_root, _ws_sig, _ws_val
    val = (raw_root or "").strip()
    if val.lower() in ("none", "0", "false", "off"):
        _auto_discover_root = None
    elif val:
        _auto_discover_root = Path(val).expanduser().resolve(strict=False)
    else:
        _auto_discover_root = AUTO_DISCOVER_DEFAULT
    with _ws_lock:
        _ws_sig = None
        _ws_val = None


def _normalize_alias(name: str) -> str | None:
    slug = re.sub(r"[^a-z0-9_-]+", "-", name.strip().lower()).strip("-_")
    if not slug or len(slug) > 40 or not ALIAS_RE.fullmatch(slug):
        return None
    return slug


def load_workspaces() -> dict[str, Path]:
    global _ws_sig, _ws_val
    if not WORKSPACES_PATH.exists():
        raise ValueError(f"Missing workspace allowlist file: {WORKSPACES_PATH}")
    st = WORKSPACES_PATH.stat()
    disc_mtime = 0
    if _auto_discover_root is not None and _auto_discover_root.is_dir():
        try:
            disc_mtime = _auto_discover_root.stat().st_mtime_ns
        except OSError:
            disc_mtime = 0
    sig = (st.st_mtime_ns, st.st_size, disc_mtime)
    with _ws_lock:
        if _ws_sig == sig and _ws_val is not None:
            return _ws_val

    data = json.loads(WORKSPACES_PATH.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("workspaces.json must contain a JSON object mapping alias -> path.")
    result: dict[str, Path] = {}
    for alias, raw_path in data.items():
        if not isinstance(alias, str) or not ALIAS_RE.fullmatch(alias):
            raise ValueError(f"Invalid workspace alias in workspaces.json: {alias!r}")
        if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
            raise ValueError(f"Invalid workspace path for alias {alias!r}.")
        p = Path(raw_path).expanduser()
        if not p.is_absolute():
            raise ValueError(f"Workspace path for {alias!r} must be absolute: {raw_path!r}")
        result[alias] = p.resolve(strict=False)

    if _auto_discover_root is not None and _auto_discover_root.is_dir():
        known_resolved = set(result.values())
        try:
            with os.scandir(_auto_discover_root) as it:
                for entry in it:
                    if not entry.is_dir():
                        continue
                    if entry.name.startswith((".", "_")) or entry.name.lower() in AUTO_DISCOVER_SKIP:
                        continue
                    resolved = Path(entry.path).resolve(strict=False)
                    if resolved in known_resolved:
                        continue
                    slug = _normalize_alias(entry.name)
                    if slug and slug not in result:
                        result[slug] = resolved
                        known_resolved.add(resolved)
        except OSError:
            pass

    with _ws_lock:
        _ws_sig = sig
        _ws_val = result
    return result


def resolve_workspace(alias: str) -> tuple[str, Path]:
    if not isinstance(alias, str) or not ALIAS_RE.fullmatch(alias):
        raise ValueError("Invalid workspace alias format.")
    workspaces = load_workspaces()
    if alias not in workspaces:
        allowed = ", ".join(sorted(workspaces)) or "(none)"
        raise ValueError(f"Unknown workspace alias {alias!r}. Allowed: {allowed}")
    root = workspaces[alias]
    if not root.exists() or not root.is_dir():
        raise ValueError(f"Workspace {alias!r} path does not exist or is not a directory: {root}")
    return alias, root.resolve(strict=True)


def op_ws(detail: str = "brief") -> dict[str, Any]:
    workspaces = load_workspaces()
    if (detail or "brief").strip().lower() == "full":
        wmap: dict[str, str] = {}
        git_list: list[str] = []
        missing: list[str] = []
        for alias in sorted(workspaces):
            path = workspaces[alias]
            wmap[alias] = str(path)
            if not path.exists() or not path.is_dir():
                missing.append(alias)
            elif is_git_repo(path):
                git_list.append(alias)
        out: dict[str, Any] = {"w": wmap}
        if git_list:
            out["git"] = git_list
        if missing:
            out["missing"] = missing
        return clamp_response(out, max_bytes=3_000)

    aliases = sorted(a for a, p in workspaces.items() if p.exists() and p.is_dir())
    git_list = [a for a in aliases if is_git_repo(workspaces[a])]
    out = {"w": aliases}
    if git_list:
        out["git"] = git_list
    return clamp_response(out, max_bytes=1_000)


def _should_skip_entry(rel_parts: tuple[str, ...], is_dir: bool, full_path: Path) -> bool:
    name_low = rel_parts[-1].lower()
    if is_dir:
        if name_low in SKIP_WALK_DIRS:
            return True
        if is_blocked_target(full_path):
            return True
        return False
    return is_sensitive_relative_path(rel_parts)


def op_ls(w: str, p: str = "", e: int = 200) -> dict[str, Any]:
    _, root = resolve_workspace(w)
    if p.strip():
        target_dir, rel_base = resolve_safe_project_path(root, p, allow_dir=True)
    else:
        target_dir, rel_base = root, "."

    # e=200 is inspect()'s shared default for read; map sentinel/non-positive to depth 2, max 3.
    depth = 2 if e in (0, 200) or e < 0 else min(int(e), 3)

    lines: list[str] = []
    root_resolved = root.resolve(strict=True)

    def walk(cur: Path, cur_depth: int, indent: str) -> None:
        if cur_depth > depth or len(lines) >= 250:
            return
        try:
            entries = sorted(os.scandir(cur), key=lambda d: (not d.is_dir(follow_symlinks=False), d.name.lower()))
        except OSError:
            return
        for ent in entries:
            if len(lines) >= 250:
                lines.append(f"{indent}...")
                return
            is_dir = ent.is_dir(follow_symlinks=False)
            ep = Path(ent.path)
            try:
                res = ep.resolve(strict=True)
            except OSError:
                continue
            if not res.is_relative_to(root_resolved):
                continue
            rel_parts = res.relative_to(root_resolved).parts
            if rel_parts and _should_skip_entry(rel_parts, is_dir, res):
                continue
            if is_dir:
                lines.append(f"{indent}{ent.name}/")
                if cur_depth < depth:
                    walk(res, cur_depth + 1, indent + "  ")
            else:
                lines.append(f"{indent}{ent.name}")

    walk(target_dir, 1, "")
    return clamp_response(
        {"p": rel_base, "d": depth, "tree": "\n".join(lines)},
        max_bytes=LS_MAX_BYTES,
    )


def op_find(w: str, p: str) -> dict[str, Any]:
    _, root = resolve_workspace(w)
    raw_p = (p or "").strip()
    if not raw_p:
        raise ValueError("p is required for op='find' (regex, 'glob:*.ext', or 'subpath::query').")

    root_resolved = root.resolve(strict=True)
    search_root = root_resolved
    query = raw_p
    if "::" in raw_p and not raw_p.lower().startswith("glob:"):
        sub_part, q_part = raw_p.split("::", 1)
        sub_part = sub_part.strip()
        q_part = q_part.strip()
        if sub_part:
            if (
                "\x00" in sub_part
                or sub_part.startswith(("/", "\\"))
                or re.match(r"^[A-Za-z]:", sub_part)
            ):
                raise ValueError("Absolute or drive-qualified paths are not allowed.")
            sub_norm = sub_part.replace("\\", "/")
            sub_parts = [pt for pt in sub_norm.split("/") if pt not in ("", ".")]
            if any(pt == ".." for pt in sub_parts):
                raise ValueError("Path traversal ('..') is not allowed.")
            if sub_parts and is_sensitive_path_str(sub_part):
                raise ValueError("Access to sensitive or internal bridge files is blocked.")
            candidate = (root_resolved / sub_norm).resolve(strict=False)
            if is_blocked_target(candidate):
                raise ValueError("Access to agy-bridge jobs/queue is blocked.")
            try:
                resolved_sub, _ = resolve_safe_project_path(root_resolved, sub_part, allow_dir=True)
            except ValueError as exc:
                msg = str(exc)
                if msg.startswith("Not found:") or msg == "Path must point to a directory.":
                    search_root = root_resolved
                    query = raw_p
                else:
                    raise
            else:
                if not q_part:
                    raise ValueError("Query after '::' cannot be empty.")
                search_root = resolved_sub
                query = q_part
        else:
            if not q_part:
                raise ValueError("Query after '::' cannot be empty.")
            query = q_part

    is_glob = query.lower().startswith("glob:")
    glob_pat = query[5:].strip() if is_glob else ""
    if is_glob and not glob_pat:
        raise ValueError("glob: pattern cannot be empty.")

    regex: re.Pattern[str] | None = None
    if not is_glob:
        flags = re.IGNORECASE if query == query.lower() else 0
        try:
            regex = re.compile(query, flags)
        except re.error as exc:
            raise ValueError(f"Invalid regex pattern: {exc}") from exc

    hits: list[str] = []
    truncated_hits = False

    for dirpath, dirnames, filenames in os.walk(search_root, followlinks=False):
        dp = Path(dirpath)
        try:
            dp_res = dp.resolve(strict=True)
        except OSError:
            dirnames[:] = []
            continue
        if not dp_res.is_relative_to(root_resolved) or is_blocked_target(dp_res):
            dirnames[:] = []
            continue

        kept_dirs: list[str] = []
        for dn in sorted(dirnames):
            sub = dp_res / dn
            try:
                sub_res = sub.resolve(strict=True)
            except OSError:
                continue
            if not sub_res.is_relative_to(root_resolved):
                continue
            rel_parts = sub_res.relative_to(root_resolved).parts
            if not _should_skip_entry(rel_parts, True, sub_res):
                kept_dirs.append(dn)
        dirnames[:] = kept_dirs

        for fn in sorted(filenames):
            fp = dp_res / fn
            try:
                fp_res = fp.resolve(strict=True)
            except OSError:
                continue
            if not fp_res.is_relative_to(root_resolved) or not fp_res.is_file():
                continue
            rel = fp_res.relative_to(root_resolved)
            if is_sensitive_relative_path(rel.parts) or is_blocked_target(fp_res):
                continue
            rel_posix = rel.as_posix()

            if is_glob:
                pat_low = glob_pat.lower()
                rel_sub_posix = (
                    fp_res.relative_to(search_root).as_posix()
                    if search_root != root_resolved
                    else rel_posix
                )
                if (
                    fnmatch.fnmatch(fn.lower(), pat_low)
                    or fnmatch.fnmatch(rel_posix.lower(), pat_low)
                    or (
                        search_root != root_resolved
                        and fnmatch.fnmatch(rel_sub_posix.lower(), pat_low)
                    )
                ):
                    hits.append(rel_posix)
                    if len(hits) >= FIND_MAX_HITS:
                        truncated_hits = True
                        break
                continue

            try:
                st = fp_res.stat()
                if st.st_size > FIND_MAX_FILE_BYTES or st.st_size == 0:
                    continue
                with fp_res.open("rb") as fh:
                    head = fh.read(4096)
                    if b"\x00" in head:
                        continue
                    rest = fh.read()
                text = (head + rest).decode("utf-8", errors="replace")
            except OSError:
                continue

            assert regex is not None
            for lineno, line in enumerate(text.splitlines(), 1):
                if regex.search(line):
                    snippet = redact_secrets(line.strip())[:140]
                    hits.append(f"{rel_posix}:{lineno}: {snippet}")
                    if len(hits) >= FIND_MAX_HITS:
                        truncated_hits = True
                        break
            if truncated_hits:
                break
        if truncated_hits:
            break

    out: dict[str, Any] = {"hits": hits, "n": len(hits)}
    if truncated_hits:
        out["more"] = True
    return clamp_response(out, max_bytes=FIND_MAX_BYTES)


def _read_file_slice(root: Path, relative_path: str, start_line: int, end_line: int) -> dict[str, Any]:
    target, safe_rel = resolve_safe_project_path(root, relative_path, allow_dir=False)
    start = max(1, int(start_line))
    end = max(start, int(end_line))
    if end - start + 1 > READ_MAX_LINES:
        end = start + READ_MAX_LINES - 1

    size = target.stat().st_size
    if size > READ_MAX_FILE_BYTES:
        raise ValueError(
            f"File exceeds {READ_MAX_FILE_BYTES // (1024 * 1024)} MiB read limit ({size} bytes)."
        )
    with target.open("rb") as fh:
        if b"\x00" in fh.read(8192):
            raise ValueError("Refusing to read binary file.")

    selected: list[str] = []
    total_lines = 0
    with target.open("rb") as fh:
        for raw_line in fh:
            total_lines += 1
            if start <= total_lines <= end:
                selected.append(raw_line.decode("utf-8", errors="replace").rstrip())

    content = redact_secrets("\n".join(selected))
    out: dict[str, Any] = {
        "p": safe_rel,
        "s": start if total_lines else 0,
        "n": total_lines,
        "c": content,
    }
    if total_lines > end:
        out["truncated"] = True
    return out


def _trim_batch_chunk_to_fit(
    items: list[dict[str, Any]], chunk: dict[str, Any], max_bytes: int
) -> dict[str, Any] | None:
    """Binary-search-trim chunk['c'] using exact JSON length so batch never overflows or wipes."""
    full_c = chunk.get("c") or ""
    cand = dict(chunk)
    cand["c"] = ""
    cand["truncated"] = True
    if json_len({"files": [*items, cand], "truncated": True}) > max_bytes:
        return None

    lo, hi = 0, len(full_c)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        cand["c"] = full_c[:mid] + ("...[trunc]" if mid < len(full_c) else "")
        if json_len({"files": [*items, cand], "truncated": True}) <= max_bytes:
            best = cand["c"]
            lo = mid + 1
        else:
            hi = mid - 1
    if not best and full_c:
        return None
    cand["c"] = best
    return cand


def op_read(
    w: str,
    p: str = "",
    s: int = 1,
    e: int = 200,
    batch: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    _, root = resolve_workspace(w)
    if batch is not None:
        if not isinstance(batch, list) or len(batch) == 0:
            raise ValueError("batch must be a non-empty list.")
        if len(batch) > READ_BATCH_MAX_ITEMS:
            raise ValueError(f"batch supports at most {READ_BATCH_MAX_ITEMS} slices per call.")
        items: list[dict[str, Any]] = []
        truncated_batch = False
        for idx, req in enumerate(batch):
            if not isinstance(req, dict):
                items.append({"i": idx, "error": "Invalid batch entry."})
                continue
            rp = req.get("p") if req.get("p") is not None else req.get("relative_path")
            sl = req.get("s") if req.get("s") is not None else req.get("start_line", 1)
            el = req.get("e") if req.get("e") is not None else req.get("end_line", 200)
            try:
                chunk = _read_file_slice(root, str(rp or ""), int(sl), int(el))
            except (ValueError, RuntimeError) as exc:
                items.append({"p": str(rp or "")[:120], "error": str(exc)})
                continue
            if json_len({"files": [*items, chunk]}) > READ_BATCH_MAX_BYTES:
                trimmed_chunk = _trim_batch_chunk_to_fit(items, chunk, READ_BATCH_MAX_BYTES)
                if trimmed_chunk is not None:
                    items.append(trimmed_chunk)
                truncated_batch = True
                break
            items.append(chunk)
        out: dict[str, Any] = {"files": items}
        if truncated_batch:
            out["truncated"] = True
        return clamp_response(out, max_bytes=READ_BATCH_MAX_BYTES)

    if not p:
        raise ValueError("Provide either p or batch for op='read'.")
    return clamp_response(_read_file_slice(root, p, s, e), max_bytes=READ_BATCH_MAX_BYTES)


def op_git(w: str) -> dict[str, Any]:
    _, root = resolve_workspace(w)
    return get_git_summary(root)


def _open_chats_ro() -> sqlite3.Connection:
    if not CHATS_DB_PATH.exists():
        raise ValueError(f"Chat index database not found: {CHATS_DB_PATH}")
    return sqlite3.connect(f"file:{CHATS_DB_PATH.as_posix()}?mode=ro", uri=True, timeout=2.0)


def _short_chat_status(raw_status: str) -> str:
    s = (raw_status or "").upper()
    if "RUNNING" in s:
        return "running"
    if "IDLE" in s:
        return "idle"
    return (raw_status or "unknown").lower()


def _format_tool_counts(counts: Counter[str]) -> list[str]:
    return [f"{name}x{cnt}" if cnt > 1 else name for name, cnt in counts.most_common(12)]


def _read_chat_turns(cid: str, s: int, e: int, detail: str = "brief") -> dict[str, Any]:
    tp = BRAIN_DIR / cid / ".system_generated" / "logs" / "transcript.jsonl"
    if not tp.exists():
        raise ValueError(f"Transcript not found for conversation {cid!r}.")

    want_full = (detail or "brief").strip().lower() == "full"
    user_cap = 1200 if want_full else 300
    model_cap = 1500 if want_full else 400
    turns: list[dict[str, Any]] = []
    pending_tools: Counter[str] = Counter()

    def _flush_pending_tools() -> None:
        if pending_tools:
            turns.append({"r": "model", "tools": _format_tool_counts(pending_tools)})
            pending_tools.clear()

    with tp.open("r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            if not raw_line.strip():
                continue
            try:
                obj = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            typ = obj.get("type", "")
            if typ == "USER_INPUT":
                txt = str(obj.get("content") or "")
                m = re.search(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", txt)
                if m:
                    txt = m.group(1)
                txt = redact_secrets(txt.strip())
                if txt:
                    if not want_full:
                        _flush_pending_tools()
                    turns.append({"r": "user", "t": txt[:user_cap]})
            elif typ == "PLANNER_RESPONSE":
                tcs = obj.get("tool_calls") or []
                content = redact_secrets(str(obj.get("content") or "").strip())
                names = (
                    [str(tc.get("name") or "tool") for tc in tcs if isinstance(tc, dict)]
                    if isinstance(tcs, list) and tcs
                    else []
                )
                if want_full:
                    entry: dict[str, Any] = {"r": "model"}
                    if content:
                        entry["t"] = content[:1500]
                    if names:
                        entry["tools"] = names[:12]
                    if len(entry) > 1:
                        turns.append(entry)
                else:
                    if content:
                        content_lines = content.splitlines()
                        while content_lines and re.match(
                            r"^est\.?\s*time\s*:", content_lines[0].strip(), re.IGNORECASE
                        ):
                            content_lines.pop(0)
                        content = "\n".join(content_lines).strip()
                    if not content:
                        if names:
                            pending_tools.update(names)
                    else:
                        entry = {"r": "model", "t": content[:model_cap]}
                        if names:
                            pending_tools.update(names)
                        if pending_tools:
                            entry["tools"] = _format_tool_counts(pending_tools)
                            pending_tools.clear()
                        turns.append(entry)

    if not want_full:
        _flush_pending_tools()

    total = len(turns)
    raw_s = int(s)
    if raw_s < 0:
        start = max(1, total - abs(raw_s) + 1)
        end = total
    else:
        start = max(1, raw_s)
        # Default inspect() passes s=1, e=200; default chats turn window is 1..15.
        end = 15 if (start == 1 and e == 200) else max(start, int(e))
    sliced = turns[start - 1 : end]
    out: dict[str, Any] = {"cid": cid, "s": start, "n": total, "turns": sliced}
    if end < total:
        out["has_more"] = True
    return clamp_response(out, max_bytes=CHATS_TURNS_MAX_BYTES)


def _fts_sanitize(query: str) -> str:
    tokens = re.findall(r"[A-Za-z0-9_]+", query)
    return " ".join(f'"{t}"' for t in tokens[:8])


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def op_chats(p: str = "", s: int = 1, e: int = 200, detail: str = "brief") -> dict[str, Any]:
    q = (p or "").strip()
    if q and UUID_RE.fullmatch(q):
        return _read_chat_turns(q.lower(), s, e, detail=detail)

    conn = _open_chats_ro()
    try:
        if not q:
            rows = conn.execute(
                "SELECT conversation_id, title, step_count, status "
                "FROM conversation_summaries "
                "WHERE (title IS NOT NULL AND title != '') OR step_count > 2 "
                "ORDER BY last_modified_time DESC LIMIT 15"
            ).fetchall()
            chats: list[dict[str, Any]] = []
            for r in rows:
                item: dict[str, Any] = {
                    "cid": r[0],
                    "steps": int(r[2] or 0),
                }
                title = redact_secrets(str(r[1] or ""))[:100]
                if title:
                    item["title"] = title
                st = _short_chat_status(str(r[3] or ""))
                if st != "idle":
                    item["st"] = st
                chats.append(item)
            return clamp_response({"chats": chats}, max_bytes=CHATS_LIST_MAX_BYTES)

        def _search_item(cid_val: str, raw_title: Any, raw_steps: Any, raw_preview: Any) -> dict[str, Any]:
            entry: dict[str, Any] = {"cid": cid_val, "steps": int(raw_steps or 0)}
            title = redact_secrets(str(raw_title or ""))[:100]
            if title:
                entry["title"] = title
            preview = redact_secrets(str(raw_preview or ""))[:160]
            if preview:
                entry["preview"] = preview
            return entry

        like_pat = f"%{_escape_like(q)}%"
        seen: dict[str, dict[str, Any]] = {}
        for r in conn.execute(
            "SELECT conversation_id, title, step_count, preview "
            "FROM conversation_summaries WHERE title LIKE ? ESCAPE '\\' "
            "ORDER BY last_modified_time DESC LIMIT 10",
            (like_pat,),
        ).fetchall():
            seen[r[0]] = _search_item(r[0], r[1], r[2], r[3])

        fts_q = _fts_sanitize(q)
        if fts_q and len(seen) < 10:
            try:
                fts_rows = conn.execute(
                    "SELECT f.conversation_id, cs.title, cs.step_count, "
                    "COALESCE(NULLIF(cs.preview,''), substr(f.user_body, 1, 160)) "
                    "FROM conversations_fts f "
                    "LEFT JOIN conversation_summaries cs ON cs.conversation_id = f.conversation_id "
                    "WHERE conversations_fts MATCH ? "
                    "ORDER BY f.last_modified_time DESC LIMIT 10",
                    (fts_q,),
                ).fetchall()
                for r in fts_rows:
                    cid = r[0]
                    if cid and cid not in seen:
                        seen[cid] = _search_item(cid, r[1], r[2], r[3])
                        if len(seen) >= 10:
                            break
            except sqlite3.Error:
                pass

        return clamp_response({"chats": list(seen.values())[:10]}, max_bytes=CHATS_LIST_MAX_BYTES)
    finally:
        conn.close()
