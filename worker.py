"""Shared Antigravity sidecar worker for all workspaces in agy-bridge v5.

- Uses official `language_server.exe agentapi` CLI (bypasses cmd.exe .bat).
- Passes `--model=<model_id>` to both `new-conversation` and `send-message --as-user`.
- Persists strictly owned ephemeral conversation IDs to `DATA_DIR / "ephemeral_owned.json"`.
- Auto-reloads via `sys.exit(0)` if this file's mtime changes while idle (Antigravity `restart_policy: "always"` spawns a single clean replacement).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BRIDGE_DIR = Path(__file__).resolve().parent
QUEUE_ROOT = BRIDGE_DIR / "queue"
JOBS_DIR = BRIDGE_DIR / "jobs"
MODELS_PATH = BRIDGE_DIR / "models.json"
BRAIN_DIR = Path.home() / ".gemini" / "antigravity" / "brain"
JOB_ID_RE = re.compile(r"^[0-9a-f]{12}$")
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}$")
ACTIVE_JOB_STATUSES = frozenset({"running", "waiting_for_approval"})


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _resolve_agentapi_prefix() -> list[str]:
    ls_exe = (
        Path(os.environ.get("LOCALAPPDATA", ""))
        / "Programs"
        / "antigravity"
        / "resources"
        / "bin"
        / "language_server.exe"
    )
    if ls_exe.exists():
        return [str(ls_exe), "agentapi"]
    env_exe = os.environ.get("ANTIGRAVITY_AGENTAPI_EXE")
    if env_exe and Path(env_exe).exists() and env_exe.lower().endswith(".exe"):
        return [env_exe]
    return [
        shutil.which("agentapi")
        or str(Path.home() / ".gemini" / "antigravity" / "bin" / "agentapi.bat")
    ]


AGENTAPI_PREFIX = _resolve_agentapi_prefix()


def _atomic_write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


def _load_ephemeral_owned(owned_file: Path) -> set[str]:
    if not owned_file.exists():
        return set()
    try:
        data = json.loads(owned_file.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return {str(x) for x in data if isinstance(x, str) and x.strip()}
    except Exception:
        pass
    return set()


def _save_ephemeral_owned(owned_file: Path, owned: set[str]) -> None:
    _atomic_write_json(owned_file, sorted(owned))


def _load_bridge_owned(bridge_file: Path) -> list[str]:
    if not bridge_file.exists():
        return []
    try:
        data = json.loads(bridge_file.read_text(encoding="utf-8"))
        if isinstance(data, list):
            seen: set[str] = set()
            out: list[str] = []
            for x in data:
                if isinstance(x, str):
                    s = x.strip()
                    if s and s not in seen:
                        seen.add(s)
                        out.append(s)
            return out
    except Exception:
        pass
    return []


def _save_bridge_owned(bridge_file: Path, bridge_owned: list[str]) -> None:
    _atomic_write_json(bridge_file, list(bridge_owned))


def _read_max_kept_chats(models_path: Path = MODELS_PATH) -> int:
    try:
        data = json.loads(models_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and "max_kept_chats" in data:
            return int(data["max_kept_chats"])
    except Exception:
        pass
    return 1


def _seed_bridge_owned(
    alias: str,
    bridge_file: Path,
    jobs_dir: Path = JOBS_DIR,
    brain_dir: Path = BRAIN_DIR,
) -> list[str]:
    """One-time safe seed strictly from jobs/*.json (never touches conversation_summaries.db)."""
    if bridge_file.exists():
        return _load_bridge_owned(bridge_file)
    records: list[tuple[float, str]] = []
    if jobs_dir.is_dir():
        for meta_file in jobs_dir.glob("*.json"):
            try:
                job = json.loads(meta_file.read_text(encoding="utf-8"))
                if not isinstance(job, dict):
                    continue
                if job.get("backend") != "sidecar":
                    continue
                if bool(job.get("ephemeral", False)):
                    continue
                if str(job.get("sidecar") or "") != alias:
                    continue
                sid = str(job.get("session_id") or "").strip()
                if not sid or not (brain_dir / sid).is_dir():
                    continue
                raw_epoch = job.get("started_epoch")
                try:
                    epoch = float(raw_epoch) if raw_epoch is not None else 0.0
                except (TypeError, ValueError):
                    epoch = 0.0
                records.append((epoch, sid))
            except Exception:
                continue
    records.sort(key=lambda item: item[0])
    seeded: list[str] = []
    for _, sid in records:
        if sid in seeded:
            seeded.remove(sid)
        seeded.append(sid)
    _save_bridge_owned(bridge_file, seeded)
    return seeded


def _collect_active_sids(jobs_dir: Path = JOBS_DIR) -> set[str]:
    active: set[str] = set()
    if not jobs_dir.is_dir():
        return active
    for meta_file in jobs_dir.glob("*.json"):
        try:
            job = json.loads(meta_file.read_text(encoding="utf-8"))
            if not isinstance(job, dict):
                continue
            if job.get("status") in ACTIVE_JOB_STATUSES:
                sid = str(job.get("session_id") or "").strip()
                if sid:
                    active.add(sid)
        except Exception:
            continue
    return active


def _queue_bridge_prunes(
    bridge_owned: list[str],
    max_kept_chats: int,
    protected: set[str],
    pending_cleanups: dict[str, tuple[str, float, bool]],
    delay_s: float = 1.0,
) -> int:
    if max_kept_chats < 1 or len(bridge_owned) <= max_kept_chats:
        return 0
    queued = 0
    when = time.monotonic() + delay_s
    for cid in bridge_owned[:-max_kept_chats]:
        if cid in protected:
            continue
        key = f"prune-{cid}"
        if key not in pending_cleanups:
            pending_cleanups[key] = (cid, when, False)
            queued += 1
    return queued


def _remove_owned(
    conv_id: str,
    in_ephem: bool,
    in_bridge: bool,
    owned: set[str],
    owned_file: Path,
    bridge_owned: list[str] | None,
    bridge_file: Path | None,
) -> None:
    if in_ephem:
        owned.discard(conv_id)
        _save_ephemeral_owned(owned_file, owned)
    if in_bridge and bridge_owned is not None and bridge_file is not None:
        while conv_id in bridge_owned:
            bridge_owned.remove(conv_id)
        _save_bridge_owned(bridge_file, bridge_owned)


def _delete_owned_conversation(
    conv_id: str,
    owned: set[str],
    owned_file: Path,
    bridge_owned: list[str] | None = None,
    bridge_file: Path | None = None,
) -> tuple[bool, str]:
    """Delete a bridge-owned chat using documented ConversationService/DeleteConversation."""
    in_ephem = conv_id in owned
    in_bridge = bridge_owned is not None and conv_id in bridge_owned
    if not in_ephem and not in_bridge:
        return False, "Refused: conversation not owned by bridge."
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not addr or not token:
        return False, "Missing LS address/token in sidecar env."
    url = f"http://{addr}/product.v1.ConversationService/DeleteConversation"
    body = json.dumps({"conversationId": conv_id}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": token,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            ok = 200 <= resp.status < 300
            if ok:
                _remove_owned(conv_id, in_ephem, in_bridge, owned, owned_file, bridge_owned, bridge_file)
            return ok, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            _remove_owned(conv_id, in_ephem, in_bridge, owned, owned_file, bridge_owned, bridge_file)
            return True, "HTTP 404"
        return False, str(exc)[:200]
    except Exception as exc:
        return False, str(exc)[:200]


def _write_capabilities(data_dir: Path, workspace_alias: str) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    caps = {
        "sidecar": f"gemini-{workspace_alias}",
        "workspace": workspace_alias,
        "checked_at": _utc_now(),
        "agentapi_on_path": bool(shutil.which("agentapi")),
        "has_project_id": bool(os.environ.get("ANTIGRAVITY_PROJECT_ID")),
        "has_ls_address": bool(os.environ.get("ANTIGRAVITY_LS_ADDRESS")),
        "has_csrf_token": bool(os.environ.get("ANTIGRAVITY_CSRF_TOKEN")),
        "has_data_dir": bool(os.environ.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR")),
    }
    _atomic_write_json(data_dir / "capabilities.json", caps)


def _handle_request(
    req_path: Path,
    queue_dir: Path,
    workspace_alias: str,
    owned: set[str],
    owned_file: Path,
    bridge_owned: list[str] | None = None,
    bridge_file: Path | None = None,
    pending_cleanups: dict[str, tuple[str, float, bool]] | None = None,
) -> None:
    job_id = req_path.name.removesuffix(".req.json")
    if not JOB_ID_RE.fullmatch(job_id):
        req_path.unlink(missing_ok=True)
        return
    res_path = queue_dir / f"{job_id}.res.json"
    try:
        req = json.loads(req_path.read_text(encoding="utf-8"))
        req_path.unlink(missing_ok=True)
    except Exception as exc:
        _atomic_write_json(res_path, {"job_id": job_id, "ok": False, "error": str(exc)})
        return

    req_sidecar = str(req.get("sidecar") or req.get("workspace") or "")
    if req_sidecar != workspace_alias:
        _atomic_write_json(
            res_path,
            {"job_id": job_id, "ok": False, "error": f"Sidecar mismatch: expected {workspace_alias!r}."},
        )
        return

    prompt = str(req.get("prompt") or "").strip()
    if not prompt:
        _atomic_write_json(res_path, {"job_id": job_id, "ok": False, "error": "Empty prompt."})
        return

    ephemeral = bool(req.get("ephemeral", False))
    prefix_tag = "[Quick]" if ephemeral else f"[Gemini] {req.get('workspace') or workspace_alias}:"
    short = " ".join(prompt.split())[:48] or "task"
    title = str(req.get("title") or f"{prefix_tag} {short}")[:100]
    session_id = str(req.get("session_id") or "").strip()
    raw_model = str(req.get("model") or "").strip()
    model_args = [f"--model={raw_model}"] if raw_model and MODEL_RE.fullmatch(raw_model) else []

    if session_id:
        cmd = [*AGENTAPI_PREFIX, "send-message", "--as-user", *model_args, session_id, "--", prompt]
    else:
        cmd = [*AGENTAPI_PREFIX, "new-conversation", *model_args, f"--title={title}", "--", prompt]

    try:
        kwargs: dict[str, object] = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": 30,
        }
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        proc = subprocess.run(cmd, **kwargs)  # type: ignore[arg-type]
        parsed = json.loads(proc.stdout) if proc.stdout.strip().startswith("{") else {}
        conv_id = (
            ((parsed.get("response") or {}).get("newConversation") or {}).get("conversationId")
            or session_id
            or None
        )
        if proc.returncode == 0 and conv_id:
            if ephemeral and not session_id:
                owned.add(conv_id)
                _save_ephemeral_owned(owned_file, owned)
            elif not ephemeral:
                if conv_id in owned:
                    owned.discard(conv_id)
                    _save_ephemeral_owned(owned_file, owned)
                if bridge_owned is not None and bridge_file is not None:
                    while conv_id in bridge_owned:
                        bridge_owned.remove(conv_id)
                    bridge_owned.append(conv_id)
                    _save_bridge_owned(bridge_file, bridge_owned)
                    if pending_cleanups is not None:
                        try:
                            max_kept = int(req.get("max_kept_chats", 1))
                        except (TypeError, ValueError):
                            max_kept = 1
                        if max_kept >= 1:
                            protected = {str(s) for s in (req.get("active_sids") or []) if s} | {conv_id}
                            _queue_bridge_prunes(
                                bridge_owned, max_kept, protected, pending_cleanups, delay_s=1.0
                            )
        _atomic_write_json(
            res_path,
            {
                "job_id": job_id,
                "workspace": req.get("workspace") or workspace_alias,
                "ok": proc.returncode == 0,
                "conversation_id": conv_id,
                "title": title,
                "model": raw_model or None,
                "exit_code": proc.returncode,
                "error": (parsed.get("error") or proc.stderr or "")[:400] if proc.returncode != 0 else None,
                "created_at": _utc_now(),
            },
        )
    except Exception as exc:
        _atomic_write_json(res_path, {"job_id": job_id, "ok": False, "error": str(exc)})


def _handle_cleanup(path: Path, pending_cleanups: dict[str, tuple[str, float, bool]]) -> None:
    job_id = path.name.removesuffix(".cleanup.json")
    try:
        req = json.loads(path.read_text(encoding="utf-8"))
        path.unlink(missing_ok=True)
    except Exception:
        path.unlink(missing_ok=True)
        return
    conv_id = str(req.get("conversation_id") or "").strip()
    delay_s = max(0.0, min(float(req.get("delay_s", 3.0)), 60.0))
    if not JOB_ID_RE.fullmatch(job_id) or not conv_id:
        return
    pending_cleanups[job_id] = (conv_id, time.monotonic() + delay_s, True)


def _flush_cleanups(
    queue_dir: Path,
    pending_cleanups: dict[str, tuple[str, float, bool]],
    owned: set[str],
    owned_file: Path,
    bridge_owned: list[str] | None = None,
    bridge_file: Path | None = None,
) -> bool:
    if not pending_cleanups:
        return False
    now = time.monotonic()
    due = [jid for jid, (_, when, _) in pending_cleanups.items() if now >= when]
    for jid in due:
        conv_id, _, write_cleaned = pending_cleanups.pop(jid)
        ok, msg = _delete_owned_conversation(conv_id, owned, owned_file, bridge_owned, bridge_file)
        if write_cleaned:
            _atomic_write_json(
                queue_dir / f"{jid}.cleaned.json",
                {"job_id": jid, "deleted": ok, "note": msg},
            )
    return bool(due)


CLEANED_MAX_AGE_SECONDS = 3600.0
CLEANED_PRUNE_INTERVAL_SECONDS = 300.0


def _prune_old_cleaned(queue_dir: Path, max_age_s: float = CLEANED_MAX_AGE_SECONDS) -> int:
    cutoff = time.time() - max_age_s
    pruned = 0
    try:
        with os.scandir(queue_dir) as it:
            for entry in it:
                if not entry.is_file() or not entry.name.endswith(".cleaned.json"):
                    continue
                try:
                    if entry.stat().st_mtime < cutoff:
                        Path(entry.path).unlink(missing_ok=True)
                        pruned += 1
                except OSError:
                    continue
    except OSError:
        return 0
    return pruned


def run_worker(workspace_alias: str) -> int:
    alias = workspace_alias.strip()
    queue_dir = QUEUE_ROOT / alias
    fallback_dir = Path.home() / ".gemini" / "config" / "sidecars" / f"gemini-{alias}"
    data_dir = Path(os.environ.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR") or fallback_dir)
    owned_file = data_dir / "ephemeral_owned.json"
    bridge_file = data_dir / "bridge_owned.json"
    self_path = Path(__file__).resolve()

    _write_capabilities(data_dir, alias)
    queue_dir.mkdir(parents=True, exist_ok=True)
    owned = _load_ephemeral_owned(owned_file)
    bridge_owned = _seed_bridge_owned(alias, bridge_file)
    pending_cleanups: dict[str, tuple[str, float, bool]] = {}

    startup_max_kept = _read_max_kept_chats()
    if startup_max_kept >= 1 and len(bridge_owned) > startup_max_kept:
        _queue_bridge_prunes(
            bridge_owned,
            startup_max_kept,
            _collect_active_sids(),
            pending_cleanups,
            delay_s=1.0,
        )

    try:
        initial_mtime = self_path.stat().st_mtime_ns
    except OSError:
        initial_mtime = 0

    last_active = 0.0
    last_reload_check = 0.0
    last_prune_check = 0.0
    _prune_old_cleaned(queue_dir)
    while True:
        found = False
        try:
            with os.scandir(queue_dir) as it:
                for entry in it:
                    if not entry.is_file():
                        continue
                    if entry.name.endswith(".req.json"):
                        found = True
                        _handle_request(
                            Path(entry.path),
                            queue_dir,
                            alias,
                            owned,
                            owned_file,
                            bridge_owned,
                            bridge_file,
                            pending_cleanups,
                        )
                    elif entry.name.endswith(".cleanup.json"):
                        found = True
                        _handle_cleanup(Path(entry.path), pending_cleanups)
        except OSError:
            pass

        if _flush_cleanups(queue_dir, pending_cleanups, owned, owned_file, bridge_owned, bridge_file):
            found = True

        now = time.monotonic()
        if (now - last_prune_check) >= CLEANED_PRUNE_INTERVAL_SECONDS:
            last_prune_check = now
            _prune_old_cleaned(queue_dir)
        if found:
            last_active = now
        elif not pending_cleanups and initial_mtime and (now - last_reload_check) >= 2.0:
            last_reload_check = now
            try:
                cur_mtime = self_path.stat().st_mtime_ns
                if cur_mtime != initial_mtime:
                    sys.exit(0)
            except OSError:
                pass

        time.sleep(0.05 if (now - last_active) < 10.0 else 0.15)


def main() -> int:
    parser = argparse.ArgumentParser(description="Shared Antigravity sidecar worker")
    parser.add_argument("--workspace", required=True, help="Workspace alias")
    args = parser.parse_args()
    return run_worker(args.workspace)


if __name__ == "__main__":
    sys.exit(main())
