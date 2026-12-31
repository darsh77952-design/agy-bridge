"""Sidecar-only JobManager, Helium model tiering, and incremental transcript watcher."""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from git_ops import (
    capture_git_snapshot,
    compute_task_changed_files,
    compute_task_diff,
    invalidate_diff_cache,
)
from notify import notify_event
from security import clamp_response, json_compact, redact_secrets

logger = logging.getLogger("agy-bridge.sidecar")

BASE_DIR = Path(__file__).resolve().parent
MODELS_PATH = BASE_DIR / "models.json"
JOBS_DIR = BASE_DIR / "jobs"
QUEUE_DIR = BASE_DIR / "queue"
BRAIN_DIR = Path.home() / ".gemini" / "antigravity" / "brain"
SIDECARS_DIR = Path.home() / ".gemini" / "config" / "sidecars"
CHATS_DB_PATH = Path.home() / ".gemini" / "antigravity" / "conversation_summaries.db"

BRIEF_STATUS_MAX_BYTES = 520
FULL_STATUS_MAX_BYTES = 1_950
RUNNING_STATUS_MAX_BYTES = 240
LOGS_MAX_BYTES = 8_000
MAX_RESPONSE_BYTES = 14_000
DEFAULT_DIFF_PAGE_SIZE = 2_500
MAX_PROMPT_CHARS = 24_000
DEFAULT_WAIT_SECONDS = 45
DEFAULT_MAX_WAIT_SECONDS = 55
DEFAULT_TASK_TIMEOUT_SECONDS = 20 * 60
DEFAULT_MAX_CONCURRENT_TASKS = 3
IDLE_DEBOUNCE_SECONDS = 2.5
INTERIM_IDLE_DEBOUNCE_SECONDS = 15.0
EPHEMERAL_CLEANUP_DELAY_SECONDS = 8.0
INTERIM_NARRATION_PREFIXES = (
    "waiting for ",
    "restarting ",
    "running ",
    "checking ",
    "pushing ",
    "building ",
    "deploying ",
    "verifying ",
    "compiling ",
    "installing ",
    "starting ",
    "applying ",
    "monitoring ",
    "polling ",
)

OUTPUT_FOOTER_INSTRUCTION = "\n[<=3 lines. End: C:<files|none>|V:<check|none>|F:<err|none>]"
EPHEMERAL_FOOTER_INSTRUCTION = "\n[<=2 lines]"
STOP_INSTRUCTION = "STOP. Running; wait for user."
APPROVAL_STOP_INSTRUCTION = "STOP. Needs Antigravity approval; do not poll."
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "blocked"})
PRUNE_MAX_AGE_DAYS = 14
PRUNE_KEEP_NEWEST = 50

JOB_ID_RE = re.compile(r"^[0-9a-f]{12}$")
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}$")
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
EST_TIME_RE = re.compile(
    r"Est\.?\s*time\s*:\s*~?\s*(\d+(?:\.\d+)?)\s*(?:[-–—]|to)?\s*(?:(\d+(?:\.\d+)?)\s*)?(sec(?:ond)?s?|s|min(?:ute)?s?|m|h(?:ou)?rs?|h)\b",
    re.IGNORECASE,
)
EST_LINE_RE = re.compile(r"^est\.?\s*time\s*:", re.IGNORECASE)
ALLOWED_MODES = frozenset({"accept-edits", "auto", "plan"})
ALLOWED_TIERS = frozenset({"low", "med", "medium", "high", "xhigh"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _strip_ansi(text: str) -> str:
    return ANSI_ESCAPE_RE.sub("", text)


def _fmt_est_num(raw: str) -> str:
    val = float(raw)
    if val.is_integer():
        return str(int(val))
    s = f"{val:.4f}".rstrip("0").rstrip(".")
    return s or "0"


def _parse_est_time(text: str) -> tuple[str, int] | None:
    """Parse `Est. time: ~6–8 mins` -> `("6-8m", 360)` using the lower bound."""
    if not text:
        return None
    m = EST_TIME_RE.search(text)
    if not m:
        return None
    lo_raw, hi_raw, unit_raw = m.group(1), m.group(2), m.group(3).lower()
    if unit_raw.startswith("s"):
        unit, mult = "s", 1
    elif unit_raw.startswith("m"):
        unit, mult = "m", 60
    else:
        unit, mult = "h", 3600
    lo_val = float(lo_raw)
    lo_str = _fmt_est_num(lo_raw)
    if hi_raw:
        est_str = f"{lo_str}-{_fmt_est_num(hi_raw)}{unit}"
    else:
        est_str = f"{lo_str}{unit}"
    return est_str, int(round(lo_val * mult))


def _format_dur(sec: float) -> str:
    total = max(0, int(round(sec)))
    if total < 60:
        return f"{total}s"
    mins, rem = divmod(total, 60)
    return f"{mins}m {rem}s"


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(content, encoding="utf-8", newline="\n")
    os.replace(tmp_path, path)


def _transcript_path(conversation_id: str) -> Path:
    return BRAIN_DIR / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"


def _clean_full_summary_text(text: str) -> str:
    """Strip local file-URI markdown links and leading Est. time banner for detail='full'."""
    if not text:
        return ""
    s = MD_LINK_RE.sub(r"\1", text)
    lines = s.splitlines()
    while lines and (not lines[0].strip() or EST_LINE_RE.match(lines[0].strip())):
        if EST_LINE_RE.match(lines[0].strip()):
            lines.pop(0)
            while lines and not lines[0].strip():
                lines.pop(0)
        else:
            lines.pop(0)
    return "\n".join(lines)


def _compact_summary_text(text: str) -> str:
    """Strip markdown fluff, leading Est. time banner, local file-URI links, and redundant whitespace."""
    if not text:
        return ""
    s = re.sub(r"```[a-zA-Z0-9_-]*\n?", "", text)
    s = MD_LINK_RE.sub(r"\1", s)
    s = s.replace("**", "").replace("### ", "").replace("## ", "").replace("# ", "")
    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    while lines and EST_LINE_RE.match(lines[0]):
        lines.pop(0)
    return "\n".join(lines)


def _is_interim_narration(text: str) -> bool:
    """Return True for short in-progress narration lines that often precede a brief IDLE pause."""
    cleaned = MD_LINK_RE.sub(r"\1", text or "").strip()
    if not cleaned or len(cleaned) > 260:
        return False
    non_empty_lines = [ln for ln in cleaned.splitlines() if ln.strip()]
    if len(non_empty_lines) > 2:
        return False
    if "|" in cleaned and re.search(r"\b[CVF]\s*:", cleaned, re.IGNORECASE):
        return False
    if cleaned.endswith("...") or cleaned.endswith("…"):
        return True
    low = cleaned.lower()
    return low.startswith(INTERIM_NARRATION_PREFIXES)


def _extract_verification_summary(summary: str) -> dict[str, str]:
    """Parse `C:...|V:...|F:...` first, falling back to `Changed:/Verified:/Failed:` for missing keys."""
    out: dict[str, str] = {}
    if not summary:
        return out
    summary = MD_LINK_RE.sub(r"\1", summary)
    short_map = {"c": "changed", "v": "verified", "f": "failed"}
    cleaned_lines = [
        raw_line.strip().lstrip("-*• ").replace("**", "")
        for raw_line in summary.splitlines()
    ]
    # First pass: explicit compact footer C:...|V:...|F:...
    for line in cleaned_lines:
        if "|" in line and re.search(r"\b[CVF]\s*:", line, re.IGNORECASE):
            for seg in line.split("|"):
                seg = seg.strip()
                m = re.match(r"^([CVF])\s*:\s*(.+)$", seg, re.IGNORECASE)
                if m:
                    full_k = short_map[m.group(1).lower()]
                    val = m.group(2).strip()
                    if val and full_k not in out:
                        out[full_k] = val[:240]
    # Second pass: prose prefixes only for keys not already found
    for line in cleaned_lines:
        low = line.lower()
        for key in ("changed", "verified", "failed"):
            prefix = f"{key}:"
            if low.startswith(prefix) and key not in out:
                val = line[len(prefix) :].strip()
                if val:
                    out[key] = val[:240]
    return out


_models_lock = threading.Lock()
_models_sig: tuple[int, int] | None = None
_models_val: dict[str, Any] = {
    "default_tier": "high",
    "quick_tier": "low",
    "max_kept_chats": 1,
    "tiers": {
        "low": "gemini-helium-low",
        "med": "gemini-helium-medium",
        "high": "gemini-helium-high",
        "xhigh": "gemini-helium-xhigh",
    },
}


def load_models_config() -> dict[str, Any]:
    global _models_sig, _models_val
    if not MODELS_PATH.exists():
        return _models_val
    try:
        st = MODELS_PATH.stat()
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return _models_val
    with _models_lock:
        if _models_sig == sig:
            return _models_val
        data = json.loads(MODELS_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("tiers"), dict):
            _models_sig = sig
            _models_val = data
        return _models_val


def resolve_model_and_tier(
    workspace_alias: str, tier: str = "", model: str = ""
) -> tuple[str, str]:
    """Return (resolved_tier, resolved_model_id) using models.json and optional overrides."""
    cfg = load_models_config()
    tiers_map: dict[str, str] = cfg.get("tiers") or {}
    reverse_tiers = {str(v).lower(): str(k) for k, v in tiers_map.items()}

    raw_tier_orig = (tier or "").strip()
    raw_tier = raw_tier_orig.lower()
    tier_direct_model = ""
    if raw_tier == "medium":
        raw_tier = "med"
    if raw_tier.startswith("gemini-"):
        if not MODEL_RE.fullmatch(raw_tier_orig):
            raise ValueError("Invalid model identifier format.")
        tier_direct_model = raw_tier_orig
        raw_tier = reverse_tiers.get(raw_tier, raw_tier)
    elif raw_tier and raw_tier not in ALLOWED_TIERS:
        raise ValueError(f"Invalid tier {tier!r}. Allowed: low, med, high, xhigh, or gemini-* model ID.")

    if not raw_tier:
        if workspace_alias == "quick":
            raw_tier = str(cfg.get("quick_tier") or "low")
        else:
            raw_tier = str(cfg.get("default_tier") or "high")
            override_tier = str(cfg.get("override_tier") or "").strip().lower()
            override_until = str(cfg.get("override_until") or "").strip()
            if override_tier == "medium":
                override_tier = "med"
            if override_tier in ALLOWED_TIERS and override_until:
                try:
                    until_dt = datetime.fromisoformat(override_until)
                    if until_dt.tzinfo is None:
                        until_dt = until_dt.replace(tzinfo=timezone.utc)
                    if datetime.now(timezone.utc) < until_dt.astimezone(timezone.utc):
                        raw_tier = override_tier
                except (ValueError, TypeError):
                    pass
        if raw_tier == "medium":
            raw_tier = "med"

    raw_model = (model or "").strip()
    if raw_model:
        if not MODEL_RE.fullmatch(raw_model):
            raise ValueError("Invalid model identifier format.")
        return raw_tier, raw_model

    if tier_direct_model:
        return raw_tier, tier_direct_model

    model_id = str(tiers_map.get(raw_tier) or tiers_map.get("high") or "gemini-helium-high")
    return raw_tier, model_id


def _query_db_chat_state(conversation_id: str) -> tuple[str, int] | None:
    """Read (status, step_count) from conversation_summaries.db in read-only mode."""
    if not CHATS_DB_PATH.exists():
        return None
    try:
        conn = sqlite3.connect(
            f"file:{CHATS_DB_PATH.as_posix()}?mode=ro", uri=True, timeout=1.0
        )
        try:
            row = conn.execute(
                "SELECT status, step_count FROM conversation_summaries WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            if row:
                return str(row[0] or ""), int(row[1] or 0)
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return None


def _transcript_baseline(path: Path) -> tuple[int, int]:
    """Stream transcript.jsonl in binary mode; return (non_empty_lines, offset_after_last_nl)."""
    if not path.exists():
        return 0, 0
    steps = 0
    pos = 0
    last_nl_end = 0
    try:
        with path.open("rb") as fh:
            for raw in fh:
                pos += len(raw)
                if raw.endswith(b"\n"):
                    last_nl_end = pos
                    if raw.strip():
                        steps += 1
    except OSError:
        return 0, 0
    return steps, last_nl_end


class IncrementalTranscriptReader:
    """Tail-reads transcript.jsonl incrementally by tracking byte offset."""

    def __init__(
        self, path: Path, baseline_steps: int = 0, baseline_offset: int = 0
    ) -> None:
        self.path = path
        self.baseline_steps = max(0, int(baseline_steps))
        self.baseline_offset = max(0, int(baseline_offset))
        self.offset = self.baseline_offset
        self.line_count = self.baseline_steps if self.baseline_offset > 0 else 0
        self.done = False
        self.candidate_done = False
        self.failed_error: str | None = None
        self.final_summary = ""
        self.last_planner_text = ""
        self.last_step_error: str | None = None
        self.pending_tool_count = 0
        self.pending_tool = False
        self.saw_activity = False
        self.last_mtime = 0.0
        self.est_str: str | None = None
        self.est_min_s: int = 0

    def poll(self) -> bool:
        """Read any newly appended complete lines. Returns True if new lines were processed."""
        try:
            st = self.path.stat()
            self.last_mtime = st.st_mtime
            file_size = st.st_size
        except OSError:
            return False

        if file_size < self.offset:
            # File truncated/replaced; reset cleanly.
            self.offset = 0
            self.line_count = 0
            self.pending_tool_count = 0
            self.pending_tool = False
            self.candidate_done = False
        if file_size == self.offset:
            return False

        try:
            with self.path.open("rb") as fh:
                fh.seek(self.offset)
                chunk = fh.read()
        except OSError:
            return False

        last_nl = chunk.rfind(b"\n")
        if last_nl == -1:
            return False
        complete = chunk[: last_nl + 1]
        self.offset += len(complete)

        progressed = False
        for raw_line in complete.decode("utf-8", errors="replace").splitlines():
            if not raw_line.strip():
                continue
            self.line_count += 1
            if self.line_count <= self.baseline_steps:
                continue
            try:
                obj = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue

            progressed = True
            typ = obj.get("type", "")
            status = str(obj.get("status") or "").upper()
            tcs = obj.get("tool_calls")
            content = obj.get("content")
            err = obj.get("error")

            if typ != "USER_INPUT":
                self.saw_activity = True

            if typ == "PLANNER_RESPONSE" and content and self.est_str is None:
                parsed_est = _parse_est_time(_strip_ansi(str(content)))
                if parsed_est is not None:
                    self.est_str, self.est_min_s = parsed_est

            if typ == "PLANNER_RESPONSE" and tcs:
                self.candidate_done = False
                tc_count = len(tcs) if isinstance(tcs, list) else 1
                self.pending_tool_count += tc_count
                if content:
                    self.last_planner_text = _strip_ansi(str(content)).strip()
            elif typ == "GENERIC":
                self.candidate_done = False
                if self.pending_tool_count > 0:
                    self.pending_tool_count -= 1
                if status in ("ERROR", "FAILED") and err:
                    self.last_step_error = _strip_ansi(str(err))[:300]
            elif typ == "PLANNER_RESPONSE" and not tcs:
                self.pending_tool_count = 0
                if status in ("ERROR", "FAILED"):
                    self.failed_error = _strip_ansi(str(err or content or f"Model status={status}"))[:400]
                    self.done = True
                elif status == "DONE":
                    if err:
                        self.failed_error = _strip_ansi(str(err))[:400]
                        self.done = True
                    else:
                        self.final_summary = _strip_ansi(str(content or "")).strip()
                        self.candidate_done = True
                elif content:
                    self.last_planner_text = _strip_ansi(str(content)).strip()

        self.pending_tool = (not self.done) and (self.pending_tool_count > 0)
        return progressed


def _read_transcript_tail(
    conversation_id: str,
    baseline_steps: int = 0,
    tail_lines: int = 60,
    baseline_offset: int = 0,
) -> tuple[list[str], int, str]:
    tp = _transcript_path(conversation_id)
    if not tp.exists():
        return [], 0, ""
    tail: deque[str] = deque(maxlen=max(1, tail_lines))
    final_summary = ""
    last_planner_text = ""
    line_count = 0
    seek_pos = max(0, int(baseline_offset))
    try:
        file_size = tp.stat().st_size
    except OSError:
        return [], 0, ""
    if seek_pos > file_size:
        seek_pos = 0
    if seek_pos > 0:
        line_count = max(0, int(baseline_steps))

    try:
        with tp.open("rb") as fh:
            if seek_pos > 0:
                fh.seek(seek_pos)
            for raw_bytes in fh:
                if not raw_bytes.strip():
                    continue
                line_count += 1
                if line_count <= baseline_steps:
                    continue
                try:
                    obj = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                typ = obj.get("type", "")
                status = obj.get("status", "")
                idx = obj.get("step_index")
                tcs = obj.get("tool_calls")
                content = obj.get("content")
                if typ == "PLANNER_RESPONSE" and tcs:
                    names = [str(tc.get("name", "tool")) for tc in tcs if isinstance(tc, dict)]
                    tail.append(f"[step {idx}] tools: {', '.join(names)}")
                    if content:
                        last_planner_text = redact_secrets(_strip_ansi(str(content)).strip())
                elif typ == "GENERIC":
                    snippet = _strip_ansi(str(content or "")).replace("\n", " ")[:200]
                    tail.append(f"[step {idx}] result ({status}): {redact_secrets(snippet)}")
                elif typ == "PLANNER_RESPONSE" and not tcs:
                    txt = redact_secrets(_strip_ansi(str(content or "")).strip())
                    if status == "DONE" and txt:
                        final_summary = txt
                        for sub in txt.splitlines():
                            tail.append(sub[:300])
                    elif txt:
                        last_planner_text = txt
    except OSError:
        return [], 0, ""
    return list(tail), line_count, (final_summary or last_planner_text)


class JobManager:
    """Sidecar-only task dispatcher and status/diff/log tracker."""

    def __init__(
        self,
        jobs_dir: Path = JOBS_DIR,
        timeout_seconds: int = DEFAULT_TASK_TIMEOUT_SECONDS,
        max_concurrent: int = DEFAULT_MAX_CONCURRENT_TASKS,
        default_wait_seconds: int = DEFAULT_WAIT_SECONDS,
        max_wait_seconds: int = DEFAULT_MAX_WAIT_SECONDS,
    ) -> None:
        self.jobs_dir = jobs_dir
        self.timeout_seconds = max(30, timeout_seconds)
        self.max_concurrent = max(1, max_concurrent)
        self.default_wait_seconds = max(0, min(default_wait_seconds, max_wait_seconds))
        self.max_wait_seconds = max(0, max_wait_seconds)
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._events: dict[str, threading.Event] = {}
        self._start_wait_events: dict[str, threading.Event] = {}
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self._load_existing_jobs()

    def _meta_path(self, job_id: str) -> Path:
        return self.jobs_dir / f"{job_id}.json"

    def _save_job(self, job: dict[str, Any]) -> None:
        _atomic_write_text(self._meta_path(job["job_id"]), json.dumps(job, indent=2))

    def _get_or_create_event(self, job_id: str) -> threading.Event:
        ev = self._events.get(job_id)
        if ev is None:
            ev = threading.Event()
            self._events[job_id] = ev
        return ev

    def _set_job_events(self, job_id: str, *, pop_start: bool = False) -> None:
        """Caller must hold self._lock."""
        self._get_or_create_event(job_id).set()
        sev = self._start_wait_events.pop(job_id, None) if pop_start else self._start_wait_events.get(job_id)
        if sev is not None:
            sev.set()

    def _prune_old_jobs(
        self,
        max_age_days: int = PRUNE_MAX_AGE_DAYS,
        keep_newest: int = PRUNE_KEEP_NEWEST,
    ) -> int:
        """Delete terminal job files older than max_age_days while always keeping the newest keep_newest."""
        cutoff = time.time() - (max_age_days * 86400.0)
        entries: list[tuple[float, Path]] = []
        for meta_file in self.jobs_dir.glob("*.json"):
            if not JOB_ID_RE.fullmatch(meta_file.stem):
                continue
            try:
                entries.append((meta_file.stat().st_mtime, meta_file))
            except OSError:
                continue
        if len(entries) <= keep_newest:
            return 0
        entries.sort(key=lambda pair: pair[0], reverse=True)
        pruned = 0
        for mtime, meta_file in entries[keep_newest:]:
            if mtime >= cutoff:
                continue
            try:
                job = json.loads(meta_file.read_text(encoding="utf-8"))
                if isinstance(job, dict) and job.get("status") in TERMINAL_STATUSES:
                    meta_file.unlink(missing_ok=True)
                    pruned += 1
            except Exception as exc:
                logger.warning("Failed checking old job %s for prune: %s", meta_file.name, exc)
        if pruned:
            logger.info("Pruned %d terminal job file(s) older than %dd.", pruned, max_age_days)
        return pruned

    def _load_existing_jobs(self) -> None:
        self._prune_old_jobs()
        recovered_running = 0
        for meta_file in self.jobs_dir.glob("*.json"):
            if not JOB_ID_RE.fullmatch(meta_file.stem):
                continue
            try:
                job = json.loads(meta_file.read_text(encoding="utf-8"))
                if not isinstance(job, dict) or job.get("job_id") != meta_file.stem:
                    continue
                job_id = job["job_id"]
                self._jobs[job_id] = job
                ev = self._get_or_create_event(job_id)
                if job.get("status") in ("running", "waiting_for_approval") and job.get("session_id"):
                    recovered_running += 1
                    t = threading.Thread(
                        target=self._watch_sidecar_job,
                        args=(
                            job_id,
                            str(job["session_id"]),
                            int(job.get("baseline_steps") or 0),
                            int(job.get("baseline_db_steps") or 0),
                            int(job.get("baseline_offset") or 0),
                        ),
                        daemon=True,
                        name=f"sc-reattach-{job_id}",
                    )
                    t.start()
                else:
                    ev.set()
            except Exception as exc:
                logger.warning("Failed to load job metadata %s: %s", meta_file.name, exc)
        if recovered_running:
            logger.info("Re-attached to %d running sidecar job(s).", recovered_running)

    def _validate_job_id(self, job_id: str) -> dict[str, Any]:
        if not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id):
            raise ValueError("Invalid job_id format.")
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise ValueError(f"Unknown jid: {job_id!r}")
            return dict(job)

    def _wait_if_running(self, job_id: str, wait_seconds: int | None) -> None:
        wait = (
            self.default_wait_seconds
            if wait_seconds is None
            else max(0, min(int(wait_seconds), self.max_wait_seconds))
        )
        if wait <= 0:
            return
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.get("status") != "running":
                return
            ev = self._get_or_create_event(job_id)
        ev.wait(timeout=wait)

    def _wait_for_start(self, job_id: str, wait_seconds: int | None) -> None:
        wait = (
            self.default_wait_seconds
            if wait_seconds is None
            else max(0, min(int(wait_seconds), self.max_wait_seconds))
        )
        if wait <= 0:
            return
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.get("status") != "running":
                return
            ev = self._start_wait_events.get(job_id) or self._get_or_create_event(job_id)
        ev.wait(timeout=wait)

    def _schedule_ephemeral_cleanup(
        self, job_id: str, conversation_id: str, cleanup_sidecar: str
    ) -> None:
        if not cleanup_sidecar:
            return
        cdir = QUEUE_DIR / cleanup_sidecar
        if cdir.is_dir():
            _atomic_write_text(
                cdir / f"{job_id}.cleanup.json",
                json_compact(
                    {
                        "job_id": job_id,
                        "conversation_id": conversation_id,
                        "delay_s": EPHEMERAL_CLEANUP_DELAY_SECONDS,
                    }
                ),
            )

    def _watch_sidecar_job(
        self,
        job_id: str,
        conversation_id: str,
        baseline_steps: int,
        baseline_db_steps: int = 0,
        baseline_offset: int = 0,
    ) -> None:
        start_mono = time.monotonic()
        deadline = start_mono + self.timeout_seconds
        reader = IncrementalTranscriptReader(
            _transcript_path(conversation_id),
            baseline_steps=baseline_steps,
            baseline_offset=baseline_offset,
        )
        last_activity_mono = start_mono
        last_db_check_mono = 0.0
        idle_since_mono: float | None = None
        est_recorded = False

        while time.monotonic() < deadline:
            with self._lock:
                job = self._jobs.get(job_id)
                if job is None or job.get("status") in ("cancelled", "completed", "failed", "blocked"):
                    self._set_job_events(job_id, pop_start=True)
                    return

            if reader.poll():
                last_activity_mono = time.monotonic()
                idle_since_mono = None
            if reader.pending_tool:
                idle_since_mono = None

            if reader.est_str is not None and not est_recorded:
                est_recorded = True
                with self._lock:
                    job = self._jobs.get(job_id)
                    if job is not None and job.get("status") in ("running", "waiting_for_approval"):
                        job["est"] = reader.est_str
                        job["est_min_s"] = reader.est_min_s
                        self._save_job(job)
                        if reader.est_min_s >= 120:
                            sev = self._start_wait_events.get(job_id)
                            if sev is not None:
                                sev.set()

            now = time.monotonic()
            confirmed_done = False
            db_idle_done = False
            if reader.candidate_done and not reader.done:
                required_idle = (
                    INTERIM_IDLE_DEBOUNCE_SECONDS
                    if _is_interim_narration(reader.final_summary)
                    else IDLE_DEBOUNCE_SECONDS
                )
                if (now - last_db_check_mono) >= 0.5:
                    last_db_check_mono = now
                    db_state = _query_db_chat_state(conversation_id)
                    if db_state is not None:
                        db_status, db_steps = db_state
                        if (
                            "IDLE" in db_status.upper()
                            and db_steps > baseline_db_steps
                            and not reader.pending_tool
                        ):
                            if idle_since_mono is None:
                                idle_since_mono = now
                            if (
                                (now - idle_since_mono) >= required_idle
                                and (now - last_activity_mono) >= required_idle
                            ):
                                confirmed_done = True
                        else:
                            idle_since_mono = None
                    elif (now - last_activity_mono) >= max(4.0, required_idle):
                        confirmed_done = True
            elif (
                not reader.done
                and not reader.pending_tool
                and (reader.saw_activity or (now - start_mono) >= 15.0)
                and (now - last_activity_mono) >= 5.0
                and (now - last_db_check_mono) >= 2.0
            ):
                last_db_check_mono = now
                db_state = _query_db_chat_state(conversation_id)
                if db_state is not None:
                    db_status, db_steps = db_state
                    if "IDLE" in db_status.upper() and db_steps > baseline_db_steps:
                        if idle_since_mono is None:
                            idle_since_mono = now
                        if (now - idle_since_mono) >= IDLE_DEBOUNCE_SECONDS:
                            db_idle_done = True
                    else:
                        idle_since_mono = None
                else:
                    idle_since_mono = None

            if reader.done or confirmed_done or db_idle_done:
                if reader.poll():
                    last_activity_mono = time.monotonic()
                    idle_since_mono = None
                if not reader.done and (
                    (confirmed_done and not reader.candidate_done)
                    or (db_idle_done and reader.pending_tool)
                ):
                    confirmed_done = False
                    db_idle_done = False
                    continue

                should_cleanup = False
                cleanup_sidecar = ""
                notify_payload: tuple[str, str, str] | None = None
                auto_delete_non_ephem = int(load_models_config().get("max_kept_chats", 1)) == 0
                failed_err = reader.failed_error or (
                    reader.last_step_error
                    if (confirmed_done or db_idle_done) and not (reader.final_summary or reader.last_planner_text)
                    else None
                )
                summary_text = redact_secrets(reader.final_summary or reader.last_planner_text)

                with self._lock:
                    job = self._jobs.get(job_id)
                    if job is not None and job.get("status") not in ("cancelled",):
                        if failed_err:
                            job["status"] = "failed"
                            job["exit_code"] = 1
                            job["error_kind"] = "sidecar_error"
                            job["error"] = redact_secrets(failed_err)
                        else:
                            job["status"] = "completed"
                            job["exit_code"] = 0
                            job["error_kind"] = None
                            job["error"] = None
                        job["summary_override"] = summary_text
                        job["finished_at"] = _utc_now_iso()
                        dur_s = 0.0
                        if job.get("started_epoch"):
                            dur_s = max(0.0, time.time() - float(job["started_epoch"]))
                            job["duration_seconds"] = round(dur_s, 2)
                        if job["status"] == "completed" and (
                            job.get("ephemeral") or auto_delete_non_ephem
                        ):
                            should_cleanup = True
                            cleanup_sidecar = str(job.get("sidecar") or job.get("workspace") or "")
                            job["auto_delete"] = "scheduled"
                        self._save_job(job)
                        if job.get("notify_on_done") or dur_s >= 45.0:
                            ws = str(job.get("workspace") or "ws")
                            dur = _format_dur(dur_s)
                            if job["status"] == "completed":
                                compact_first = (_compact_summary_text(summary_text).splitlines() or ["Completed"])[0]
                                suffix = f" (jid {job_id})"
                                max_lead = max(1, 160 - len(suffix))
                                notify_payload = (f"[agy:{ws}] Done ({dur})", f"{compact_first[:max_lead]}{suffix}", "done")
                            else:
                                err_txt = str(job.get("error") or "Error").splitlines()[0]
                                suffix = f" (jid {job_id})"
                                max_lead = max(1, 160 - len(suffix))
                                notify_payload = (f"[agy:{ws}] Failed ({dur})", f"{err_txt[:max_lead]}{suffix}", "error")
                    self._set_job_events(job_id, pop_start=True)

                if job is not None and job.get("workspace_path"):
                    invalidate_diff_cache(Path(job["workspace_path"]))
                if should_cleanup:
                    self._schedule_ephemeral_cleanup(job_id, conversation_id, cleanup_sidecar)
                if notify_payload is not None:
                    notify_event(notify_payload[0], notify_payload[1], kind=notify_payload[2])
                return

            if reader.pending_tool and reader.last_mtime and (time.time() - reader.last_mtime) >= 30.0:
                with self._lock:
                    job = self._jobs.get(job_id)
                    if job is not None and job.get("status") == "running":
                        job["status"] = "waiting_for_approval"
                        self._save_job(job)
                        self._set_job_events(job_id, pop_start=False)
            elif not reader.pending_tool:
                with self._lock:
                    job = self._jobs.get(job_id)
                    if job is not None and job.get("status") == "waiting_for_approval":
                        job["status"] = "running"
                        self._save_job(job)
                        self._get_or_create_event(job_id).clear()

            time.sleep(0.2)

        timeout_toast: tuple[str, str] | None = None
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None and job.get("status") in ("running", "waiting_for_approval"):
                job["status"] = "failed"
                job["error_kind"] = "timeout"
                job["error"] = f"Sidecar chat did not finish within {self.timeout_seconds}s."
                job["finished_at"] = _utc_now_iso()
                dur_s = float(self.timeout_seconds)
                if job.get("started_epoch"):
                    dur_s = max(0.0, time.time() - float(job["started_epoch"]))
                    job["duration_seconds"] = round(dur_s, 2)
                self._save_job(job)
                if job.get("notify_on_done") or dur_s >= 45.0:
                    ws = str(job.get("workspace") or "ws")
                    dur = _format_dur(dur_s)
                    suffix = f" (jid {job_id})"
                    max_lead = max(1, 160 - len(suffix))
                    timeout_toast = (
                        f"[agy:{ws}] Failed ({dur})",
                        f"{str(job['error'])[:max_lead]}{suffix}",
                    )
            self._set_job_events(job_id, pop_start=True)
        if timeout_toast is not None:
            notify_event(timeout_toast[0], timeout_toast[1], kind="error")

    def start_task(
        self,
        workspace_alias: str,
        workspace_path: Path,
        prompt: str,
        tier: str = "",
        mode: str = "accept-edits",
        session_id: str | None = None,
        wait_seconds: int | None = None,
        ephemeral: bool | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt must be a non-empty string.")
        if "\x00" in prompt:
            raise ValueError("prompt contains invalid null byte.")
        if mode not in ALLOWED_MODES:
            raise ValueError(f"Invalid mode {mode!r}. Allowed: {', '.join(sorted(ALLOWED_MODES))}")

        eff_sid: str | None = None
        if session_id is not None:
            s_clean = session_id.strip()
            if s_clean:
                if not SESSION_ID_RE.fullmatch(s_clean):
                    raise ValueError("Invalid sid format.")
                eff_sid = s_clean

        eff_tier, eff_model = resolve_model_and_tier(workspace_alias, tier=tier, model=model or "")

        eff_ephemeral = (workspace_alias == "quick") if ephemeral is None else bool(ephemeral)
        footer = EPHEMERAL_FOOTER_INSTRUCTION if eff_ephemeral else OUTPUT_FOOTER_INSTRUCTION
        full_prompt = prompt.rstrip() + footer
        if len(full_prompt) > MAX_PROMPT_CHARS:
            raise ValueError(
                f"prompt exceeds {MAX_PROMPT_CHARS - len(footer)} character limit."
            )

        if (SIDECARS_DIR / f"gemini-{workspace_alias}" / "sidecar.json").exists():
            sidecar_alias = workspace_alias
            dispatch_prompt = full_prompt
        else:
            sidecar_alias = "ai"
            dispatch_prompt = f"[Target folder: {workspace_path}]\n{full_prompt}"

        if mode == "plan":
            dispatch_prompt = f"[Read-only plan — do not edit files]\n{dispatch_prompt}"

        job_id = uuid.uuid4().hex[:12]
        max_kept_chats = int(load_models_config().get("max_kept_chats", 1))

        # Atomic concurrency slot reservation under _lock.
        with self._lock:
            active = sum(
                1 for j in self._jobs.values() if j.get("status") in ("running", "waiting_for_approval")
            )
            if active >= self.max_concurrent:
                raise RuntimeError(
                    f"Max concurrent tasks ({self.max_concurrent}) reached. Wait for or cancel a running task."
                )
            active_sids = sorted(
                {
                    str(j["session_id"])
                    for j in self._jobs.values()
                    if j.get("status") in ("running", "waiting_for_approval") and j.get("session_id")
                }
                | ({eff_sid} if eff_sid else set())
            )
            self._jobs[job_id] = {
                "job_id": job_id,
                "status": "running",
                "workspace": workspace_alias,
                "sidecar": sidecar_alias,
            }
            self._events[job_id] = threading.Event()
            self._start_wait_events[job_id] = threading.Event()

        dispatched = False
        try:
            qdir = QUEUE_DIR / sidecar_alias
            qdir.mkdir(parents=True, exist_ok=True)
            pre_snapshot = (
                None
                if (workspace_alias == "quick" or mode == "plan")
                else capture_git_snapshot(workspace_path)
            )
            invalidate_diff_cache(workspace_path)

            baseline_steps = 0
            baseline_offset = 0
            baseline_db_steps = 0
            if eff_sid:
                baseline_steps, baseline_offset = _transcript_baseline(_transcript_path(eff_sid))
                db_state = _query_db_chat_state(eff_sid)
                if db_state is not None:
                    baseline_db_steps = int(db_state[1])

            short = " ".join(prompt.split())[:48] or "task"
            title = f"[Quick] {short}" if eff_ephemeral else f"[Gemini] {workspace_alias}: {short}"
            req_path = qdir / f"{job_id}.req.json"
            res_path = qdir / f"{job_id}.res.json"
            _atomic_write_text(
                req_path,
                json_compact(
                    {
                        "job_id": job_id,
                        "sidecar": sidecar_alias,
                        "workspace": workspace_alias,
                        "model": eff_model,
                        "tier": eff_tier,
                        "mode": mode,
                        "ephemeral": eff_ephemeral,
                        "session_id": eff_sid or "",
                        "title": title,
                        "prompt": dispatch_prompt,
                        "max_kept_chats": max_kept_chats,
                        "active_sids": active_sids,
                    }
                ),
            )

            res: dict[str, Any] | None = None
            for _ in range(200):
                if res_path.exists():
                    res = json.loads(res_path.read_text(encoding="utf-8"))
                    res_path.unlink(missing_ok=True)
                    break
                time.sleep(0.04)

            if res is None:
                req_path.unlink(missing_ok=True)
                raise RuntimeError(
                    f"Sidecar 'gemini-{sidecar_alias}' did not pick up task within 8s. "
                    f"Toggle it ON in Antigravity Automations and retry."
                )
            if not res.get("ok") or not res.get("conversation_id"):
                raise RuntimeError(
                    f"Sidecar 'gemini-{sidecar_alias}' failed: {res.get('error') or 'unknown error'}"
                )

            conv_id = str(res["conversation_id"])
            job: dict[str, Any] = {
                "job_id": job_id,
                "backend": "sidecar",
                "sidecar": sidecar_alias,
                "ephemeral": eff_ephemeral,
                "workspace": workspace_alias,
                "workspace_path": str(workspace_path),
                "mode": mode,
                "tier": eff_tier,
                "model": eff_model,
                "title": res.get("title") or title,
                "requested_session_id": eff_sid,
                "session_id": conv_id,
                "baseline_steps": baseline_steps,
                "baseline_offset": baseline_offset,
                "baseline_db_steps": baseline_db_steps,
                "status": "running",
                "exit_code": None,
                "error_kind": None,
                "error": None,
                "cancel_requested": False,
                "pre_snapshot": pre_snapshot,
                "started_at": _utc_now_iso(),
                "finished_at": None,
                "duration_seconds": None,
                "started_epoch": time.time(),
            }
            with self._lock:
                self._jobs[job_id] = job
                self._save_job(job)
            dispatched = True
        finally:
            if not dispatched:
                with self._lock:
                    self._jobs.pop(job_id, None)
                    ev = self._events.pop(job_id, None)
                    if ev is not None:
                        ev.set()
                    sev = self._start_wait_events.pop(job_id, None)
                    if sev is not None:
                        sev.set()

        watcher = threading.Thread(
            target=self._watch_sidecar_job,
            args=(job_id, conv_id, baseline_steps, baseline_db_steps, baseline_offset),
            daemon=True,
            name=f"sc-watch-{job_id}",
        )
        watcher.start()

        self._wait_for_start(job_id, wait_seconds)
        with self._lock:
            live = self._jobs.get(job_id)
            if live is not None and live.get("status") in ("running", "waiting_for_approval"):
                live["notify_on_done"] = True
                self._save_job(live)
        return self.get_status(job_id=job_id, wait_seconds=0, detail="brief")

    def get_status(
        self,
        job_id: str,
        wait_seconds: int | None = None,
        detail: str = "brief",
    ) -> dict[str, Any]:
        self._validate_job_id(job_id)
        self._wait_if_running(job_id, wait_seconds)
        job = self._validate_job_id(job_id)

        want_full = (detail or "brief").strip().lower() == "full"
        session_id = job.get("session_id")
        duration = job.get("duration_seconds")
        if duration is None and job.get("started_epoch"):
            duration = round(max(0.0, time.time() - float(job["started_epoch"])), 1)

        if job.get("status") == "waiting_for_approval":
            payload: dict[str, Any] = {
                "jid": job_id,
                "status": "waiting_for_approval",
                "dur_s": duration,
                "sid": session_id,
                "next_action": APPROVAL_STOP_INSTRUCTION,
            }
            if job.get("est"):
                payload["est"] = job["est"]
            return clamp_response(payload, max_bytes=RUNNING_STATUS_MAX_BYTES)

        if job.get("status") == "running":
            payload = {
                "jid": job_id,
                "status": "running",
                "dur_s": duration,
                "sid": session_id,
                "next_action": STOP_INSTRUCTION,
            }
            if job.get("est"):
                payload["est"] = job["est"]
            return clamp_response(payload, max_bytes=RUNNING_STATUS_MAX_BYTES)

        if job.get("auto_delete") == "scheduled":
            cleanup_sidecar = str(job.get("sidecar") or job.get("workspace") or "")
            if cleanup_sidecar:
                cleaned_path = QUEUE_DIR / cleanup_sidecar / f"{job_id}.cleaned.json"
                if cleaned_path.exists():
                    new_ad: str | None = None
                    try:
                        cdata = json.loads(cleaned_path.read_text(encoding="utf-8"))
                        cleaned_path.unlink(missing_ok=True)
                        if isinstance(cdata, dict) and cdata.get("deleted") is True:
                            new_ad = "deleted"
                        else:
                            note = redact_secrets(
                                str((cdata or {}).get("note") or "unknown")
                                if isinstance(cdata, dict)
                                else "invalid"
                            )[:120]
                            new_ad = f"failed:{note}"
                    except Exception as exc:
                        cleaned_path.unlink(missing_ok=True)
                        new_ad = f"failed:{redact_secrets(str(exc))[:120]}"
                    if new_ad:
                        job["auto_delete"] = new_ad
                        with self._lock:
                            live = self._jobs.get(job_id)
                            if live is not None:
                                live["auto_delete"] = new_ad
                                self._save_job(live)

        summary = redact_secrets((job.get("summary_override") or "").strip())
        if not summary and session_id:
            _, _, tr_sum = _read_transcript_tail(
                str(session_id),
                baseline_steps=int(job.get("baseline_steps") or 0),
                tail_lines=10,
                baseline_offset=int(job.get("baseline_offset") or 0),
            )
            summary = tr_sum

        ws_path = job.get("workspace_path")
        pre_snap = job.get("pre_snapshot")
        files_changed: list[str] = []
        if "cached_files_changed" in job:
            files_changed = list(job.get("cached_files_changed") or [])
        elif ws_path and Path(ws_path).is_dir() and job.get("mode") != "plan" and job.get("workspace") != "quick":
            try:
                files_changed, _ = compute_task_changed_files(Path(ws_path), pre_snap)
                with self._lock:
                    live = self._jobs.get(job_id)
                    if live is not None:
                        live["cached_files_changed"] = files_changed[:50]
                        self._save_job(live)
            except Exception:
                pass

        result: dict[str, Any] = {"jid": job_id, "status": job.get("status")}
        if session_id:
            result["sid"] = session_id
        if job.get("tier"):
            result["tier"] = job["tier"]
        if duration is not None:
            result["dur_s"] = round(float(duration), 1)
        if summary:
            result["summary"] = _clean_full_summary_text(summary) if want_full else _compact_summary_text(summary)
        if job.get("auto_delete"):
            result["auto_delete"] = job["auto_delete"]
        if files_changed:
            result["files"] = files_changed[: (25 if want_full else 15)]
        if want_full:
            ver = _extract_verification_summary(summary)
            if ver:
                result["verification"] = ver
                if isinstance(result.get("summary"), str):
                    stripped_lines = [
                        ln
                        for ln in result["summary"].splitlines()
                        if not ("|" in ln and re.search(r"\b[CVF]\s*:", ln, re.IGNORECASE))
                    ]
                    cleaned = "\n".join(stripped_lines).strip()
                    if cleaned:
                        result["summary"] = cleaned
                    else:
                        result.pop("summary", None)
            if job.get("model"):
                result["model"] = job["model"]
        if job.get("error_kind"):
            result["error_kind"] = job["error_kind"]
        if job.get("error"):
            result["error"] = redact_secrets(str(job["error"]))

        return clamp_response(
            result, max_bytes=(FULL_STATUS_MAX_BYTES if want_full else BRIEF_STATUS_MAX_BYTES)
        )

    def get_diff(
        self,
        job_id: str,
        page: int = 1,
        page_size: int = DEFAULT_DIFF_PAGE_SIZE,
        file_filter: str | None = None,
    ) -> dict[str, Any]:
        job = self._validate_job_id(job_id)
        ws_path = job.get("workspace_path")
        if not ws_path or not Path(ws_path).is_dir():
            raise ValueError("Workspace path is no longer available.")

        page = max(1, int(page))
        page_size = max(500, min(int(page_size), 10_000))
        info = compute_task_diff(
            Path(ws_path), job.get("pre_snapshot"), file_filter=file_filter, unified=1
        )
        full_diff = info["diff"]
        total_chars = len(full_diff)
        total_pages = max(1, (total_chars + page_size - 1) // page_size)
        page = min(page, total_pages)
        start = (page - 1) * page_size
        chunk = full_diff[start : start + page_size]

        payload: dict[str, Any] = {
            "jid": job_id,
            "scope": info["diff_scope"],
            "page": f"{page}/{total_pages}",
            "diff": chunk,
        }
        if page < total_pages:
            payload["has_more"] = True
        if info["files"]:
            payload["files"] = info["files"]
        if info["redacted_files"]:
            payload["redacted_files"] = info["redacted_files"]
        return clamp_response(payload, max_bytes=MAX_RESPONSE_BYTES)

    def get_logs(self, job_id: str, tail_lines: int = 60) -> dict[str, Any]:
        job = self._validate_job_id(job_id)
        sid = job.get("session_id")
        if not sid:
            return {"jid": job_id, "status": job.get("status"), "tail": []}
        tail, total, _ = _read_transcript_tail(
            str(sid),
            baseline_steps=int(job.get("baseline_steps") or 0),
            tail_lines=max(1, min(int(tail_lines), 200)),
            baseline_offset=int(job.get("baseline_offset") or 0),
        )
        tail = [ln for ln in tail if not EST_LINE_RE.match(ln.strip())]
        return clamp_response(
            {"jid": job_id, "status": job.get("status"), "total_lines": total, "tail": tail},
            max_bytes=LOGS_MAX_BYTES,
        )

    def cancel_task(self, job_id: str) -> dict[str, Any]:
        job = self._validate_job_id(job_id)
        if job.get("status") not in ("running", "waiting_for_approval"):
            return clamp_response(
                {
                    "jid": job_id,
                    "status": job.get("status"),
                    "cancelled": False,
                    "message": f"Task is already {job.get('status')}.",
                },
                max_bytes=FULL_STATUS_MAX_BYTES,
            )
        with self._lock:
            live = self._jobs.get(job_id)
            if live is not None:
                live["status"] = "cancelled"
                live["cancel_requested"] = True
                live["error_kind"] = "cancelled"
                live["error"] = "Marked cancelled in bridge; click Stop in Antigravity UI if still running."
                live["finished_at"] = _utc_now_iso()
                self._save_job(live)
                self._set_job_events(job_id, pop_start=True)
        return clamp_response(
            {
                "jid": job_id,
                "status": "cancelled",
                "cancelled": False,
                "message": "Marked cancelled in bridge; click Stop in Antigravity UI to halt the chat.",
            },
            max_bytes=FULL_STATUS_MAX_BYTES,
        )
