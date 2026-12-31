"""Git detection, pre-task snapshots, paginated diffs, and summaries for agy-bridge v5."""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from security import clamp_response, is_sensitive_path_str, redact_secrets

logger = logging.getLogger("agy-bridge.git")

MAX_SNAPSHOT_UNTRACKED = 5_000
GIT_SUMMARY_MAX_BYTES = 1_800
DIFF_CACHE_TTL_SECONDS = 60.0
DIFF_CACHE_MAX_ENTRIES = 16
GIT_INDEX_LINE_RE = re.compile(r"^index [0-9a-f]+\.\.[0-9a-f]+(?: \d+)?\r?\n?", re.MULTILINE)
GIT_REDUNDANT_HEADER_RE = re.compile(r"^diff --git a/[^\r\n]+ b/[^\r\n]+\r?\n(?=--- a/)", re.MULTILINE)

_diff_cache_lock = threading.Lock()
_diff_cache: OrderedDict[tuple[str, str, str, int], tuple[float, dict[str, Any]]] = OrderedDict()


def _run_git(
    root: Path,
    args: list[str],
    timeout: float = 8.0,
    extra_env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    if extra_env:
        env.update(extra_env)
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "env": env,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    proc = subprocess.run(["git", "-C", str(root), *args], **kwargs)
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def git_dir_path(root: Path) -> Path | None:
    """Fast pure-Python .git dir resolver (supports directories and worktree gitdir files)."""
    cur = root
    for _ in range(8):
        dot_git = cur / ".git"
        if dot_git.is_dir():
            return dot_git
        if dot_git.is_file():
            try:
                text = dot_git.read_text(encoding="utf-8", errors="replace").strip()
                if text.startswith("gitdir:"):
                    gd = Path(text[7:].strip())
                    return gd if gd.is_absolute() else (cur / gd).resolve(strict=False)
            except OSError:
                break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return None


def is_git_repo(root: Path) -> bool:
    """Pure-Python O(1) check."""
    return git_dir_path(root) is not None


def invalidate_diff_cache(root: Path | None = None) -> None:
    with _diff_cache_lock:
        if root is None:
            _diff_cache.clear()
            return
        prefix = str(root)
        for k in [k for k in _diff_cache if k[0] == prefix]:
            _diff_cache.pop(k, None)


def _write_temp_snapshot_tree(root: Path, timeout: float = 8.0) -> str | None:
    """Create a read-only git tree object using a temporary GIT_INDEX_FILE."""
    git_dir = git_dir_path(root)
    if git_dir is None:
        return None

    rc_u, out_u, _ = _run_git(root, ["ls-files", "--others", "--exclude-standard"], timeout=5.0)
    if rc_u == 0:
        untracked = [ln for ln in out_u.splitlines() if ln]
        if len(untracked) > MAX_SNAPSHOT_UNTRACKED:
            logger.warning("Skipping git snapshot for %s: %d untracked files", root, len(untracked))
            return None

    with tempfile.TemporaryDirectory(prefix="agy-bridge-idx-") as tmpdir:
        tmp_idx = Path(tmpdir) / "index"
        real_idx = git_dir / "index"
        if real_idx.exists():
            shutil.copy2(real_idx, tmp_idx)
        extra_env = {"GIT_INDEX_FILE": str(tmp_idx)}
        rc_add, _, err_add = _run_git(root, ["add", "-A"], timeout=timeout, extra_env=extra_env)
        if rc_add != 0:
            logger.warning("git snapshot add -A failed in %s: %s", root, err_add[:200])
            return None
        rc_wt, tree_sha, err_wt = _run_git(root, ["write-tree"], timeout=timeout, extra_env=extra_env)
        if rc_wt != 0 or not re.fullmatch(r"[0-9a-f]{40,64}", tree_sha):
            logger.warning("git snapshot write-tree failed in %s: %s", root, err_wt[:200])
            return None
        return tree_sha


def capture_git_snapshot(root: Path) -> dict[str, Any] | None:
    if not is_git_repo(root):
        return None
    try:
        _, branch, _ = _run_git(root, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=5.0)
        rc_h, head_sha, _ = _run_git(root, ["rev-parse", "HEAD"], timeout=5.0)
        _, status_out, _ = _run_git(root, ["status", "--porcelain=v1"], timeout=5.0)
        dirty_lines = [ln for ln in status_out.splitlines() if ln.strip()]
        tree_sha = _write_temp_snapshot_tree(root, timeout=8.0)
        return {
            "branch": branch or "HEAD",
            "head": head_sha if rc_h == 0 else None,
            "baseline_tree": tree_sha,
            "dirty_count": len(dirty_lines),
            "captured_at": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as exc:
        logger.warning("Failed to capture pre-task git snapshot in %s: %s", root, exc)
        return None


def _strip_diff_noise(diff_text: str) -> str:
    if not diff_text:
        return diff_text
    cleaned = GIT_INDEX_LINE_RE.sub("", diff_text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    cleaned = GIT_REDUNDANT_HEADER_RE.sub("", cleaned)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def compute_task_changed_files(
    root: Path, pre_snapshot: dict[str, Any] | None
) -> tuple[list[str], str]:
    """Return (changed_relative_paths, scope_label) without mutating the repo."""
    if not is_git_repo(root):
        return [], "not_git_repo"
    if isinstance(pre_snapshot, dict) and pre_snapshot.get("dirty_count") == 0:
        rc_s, out_s, _ = _run_git(root, ["status", "--porcelain=v1"], timeout=5.0)
        if rc_s == 0 and not out_s.strip():
            pre_head = pre_snapshot.get("head")
            if pre_head:
                rc_h, cur_head, _ = _run_git(root, ["rev-parse", "HEAD"], timeout=5.0)
                if rc_h == 0 and cur_head == pre_head:
                    return [], "since_task_start"
            elif not pre_snapshot.get("baseline_tree"):
                return [], "since_task_start"
    baseline_tree = (pre_snapshot or {}).get("baseline_tree")
    if baseline_tree and re.fullmatch(r"[0-9a-f]{40,64}", baseline_tree):
        cur_tree = _write_temp_snapshot_tree(root, timeout=8.0)
        if cur_tree:
            if cur_tree == baseline_tree:
                return [], "since_task_start"
            rc, out, _ = _run_git(
                root, ["diff", "--name-only", baseline_tree, cur_tree], timeout=8.0
            )
            if rc == 0:
                files = [f.strip().replace("\\", "/") for f in out.splitlines() if f.strip()]
                return files, "since_task_start"
    rc, out, _ = _run_git(root, ["status", "--porcelain=v1"], timeout=5.0)
    if rc == 0:
        files: list[str] = []
        for line in out.splitlines():
            if len(line) > 3:
                path_part = line[3:].strip()
                if " -> " in path_part:
                    path_part = path_part.split(" -> ", 1)[1].strip()
                files.append(path_part.replace("\\", "/"))
        return files, "since_head"
    return [], "unavailable"


def compute_task_diff(
    root: Path,
    pre_snapshot: dict[str, Any] | None,
    file_filter: str | None = None,
    unified: int = 1,
) -> dict[str, Any]:
    """Compute unified diff (default --unified=1) with sensitive-file blocking and 60s LRU cache."""
    norm_filter = ""
    if file_filter:
        ff = file_filter.strip().replace("\\", "/")
        if "\x00" in ff or ff.startswith("/") or re.match(r"^[A-Za-z]:", ff) or ".." in ff.split("/"):
            raise ValueError("Invalid file_filter path.")
        if is_sensitive_path_str(ff):
            raise ValueError("Access to sensitive/credential/key file diffs is blocked.")
        norm_filter = ff

    if not is_git_repo(root):
        return {
            "is_git_repo": False,
            "diff_scope": "not_git_repo",
            "files": [],
            "redacted_files": [],
            "diff": "",
        }

    baseline_tree = (pre_snapshot or {}).get("baseline_tree") or ""
    cache_key = (str(root), baseline_tree, norm_filter, int(unified))
    now = time.monotonic()
    with _diff_cache_lock:
        entry = _diff_cache.get(cache_key)
        if entry is not None:
            ts, cached_val = entry
            if (now - ts) <= DIFF_CACHE_TTL_SECONDS:
                _diff_cache.move_to_end(cache_key)
                return cached_val
            _diff_cache.pop(cache_key, None)

    diff_scope = "since_head"
    all_files: list[str] = []
    u_flag = f"--unified={max(0, int(unified))}"

    if baseline_tree and re.fullmatch(r"[0-9a-f]{40,64}", baseline_tree):
        cur_tree = _write_temp_snapshot_tree(root, timeout=8.0)
        if cur_tree:
            diff_scope = "since_task_start"
            if cur_tree == baseline_tree:
                res = {
                    "is_git_repo": True,
                    "diff_scope": diff_scope,
                    "files": [],
                    "redacted_files": [],
                    "diff": "(no changes since task start)",
                }
                _store_diff_cache(cache_key, res)
                return res
            rc_n, out_n, _ = _run_git(
                root, ["diff", "--name-only", baseline_tree, cur_tree], timeout=8.0
            )
            if rc_n == 0:
                all_files = [f.strip().replace("\\", "/") for f in out_n.splitlines() if f.strip()]
            diff_base_args = ["diff", "--no-color", u_flag, baseline_tree, cur_tree]
        else:
            diff_base_args = ["diff", "--no-color", u_flag, "HEAD"]
            rc_n, out_n, _ = _run_git(root, ["diff", "--name-only", "HEAD"], timeout=8.0)
            if rc_n == 0:
                all_files = [f.strip().replace("\\", "/") for f in out_n.splitlines() if f.strip()]
    else:
        diff_base_args = ["diff", "--no-color", u_flag, "HEAD"]
        rc_n, out_n, _ = _run_git(root, ["diff", "--name-only", "HEAD"], timeout=8.0)
        if rc_n == 0:
            all_files = [f.strip().replace("\\", "/") for f in out_n.splitlines() if f.strip()]

    if norm_filter:
        prefix = norm_filter.rstrip("/") + "/"
        all_files = [f for f in all_files if f == norm_filter or f.startswith(prefix)]

    allowed_files: list[str] = []
    redacted_files: list[str] = []
    for f in all_files:
        if is_sensitive_path_str(f):
            redacted_files.append(f)
        else:
            allowed_files.append(f)

    chunks: list[str] = []
    if allowed_files:
        cmd = [*diff_base_args, "--", *allowed_files[:200]]
        rc_d, out_d, err_d = _run_git(root, cmd, timeout=12.0)
        if rc_d != 0:
            raise RuntimeError(f"git diff failed (exit {rc_d}): {err_d[:300]}")
        if out_d:
            chunks.append(redact_secrets(_strip_diff_noise(out_d)))
    for rf in redacted_files:
        chunks.append(f"diff --git a/{rf} b/{rf}\n[REDACTED: sensitive file blocked]")

    res = {
        "is_git_repo": True,
        "diff_scope": diff_scope,
        "baseline_tree": baseline_tree[:12] if baseline_tree else None,
        "files": allowed_files[:100],
        "redacted_files": redacted_files[:50],
        "diff": "\n\n".join(chunks) if chunks else "(no matching diff)",
    }
    _store_diff_cache(cache_key, res)
    return res


def _store_diff_cache(key: tuple[str, str, str, int], val: dict[str, Any]) -> None:
    with _diff_cache_lock:
        _diff_cache[key] = (time.monotonic(), val)
        _diff_cache.move_to_end(key)
        while len(_diff_cache) > DIFF_CACHE_MAX_ENTRIES:
            _diff_cache.popitem(last=False)


def get_git_summary(root: Path) -> dict[str, Any]:
    """Parallel git status, log, diff --stat, and staged diff --stat (1,800 B cap)."""
    if not is_git_repo(root):
        return {"git": False}
    with ThreadPoolExecutor(max_workers=4) as pool:
        f_st = pool.submit(_run_git, root, ["status", "-sb"])
        f_lg = pool.submit(_run_git, root, ["log", "-n", "5", "--oneline", "--decorate", "--no-color"])
        f_df = pool.submit(_run_git, root, ["diff", "--stat", "--no-color"])
        f_sc = pool.submit(_run_git, root, ["diff", "--cached", "--stat", "--no-color"])
        rc_status, status_out, status_err = f_st.result()
        if rc_status != 0:
            raise RuntimeError(f"git status failed (exit {rc_status}): {status_err[:300]}")
        _, log_out, _ = f_lg.result()
        _, diff_stat, _ = f_df.result()
        _, staged_stat, _ = f_sc.result()

    result: dict[str, Any] = {"status": redact_secrets(status_out) or "clean"}
    if log_out:
        result["log"] = redact_secrets(log_out)
    if diff_stat:
        result["diff_stat"] = redact_secrets(diff_stat)
    if staged_stat:
        result["staged"] = redact_secrets(staged_stat)
    return clamp_response(result, max_bytes=GIT_SUMMARY_MAX_BYTES)
