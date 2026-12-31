"""Offline stdlib unit tests for agy-bridge (no personal paths, no live audio/GUI)."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

BRIDGE_DIR = Path(__file__).resolve().parent.parent
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import git_ops  # noqa: E402
import inspect_ops  # noqa: E402
import notify  # noqa: E402
import security  # noqa: E402
import sidecar  # noqa: E402
import worker  # noqa: E402


class TestSecurity(unittest.TestCase):
    def test_redact_secrets(self) -> None:
        security.set_active_secret("my-super-secret-value-1234567890")
        try:
            raw = (
                "url=https://example.invalid/mcp?key=abc123def456 "
                "BRIDGE_SECRET=my-super-secret-value-1234567890 "
                "Authorization: Bearer tok_1234567890abcdef "
                "sk-1234567890abcdefghijklmno"
            )
            redacted = security.redact_secrets(raw)
            self.assertNotIn("abc123def456", redacted)
            self.assertNotIn("my-super-secret-value-1234567890", redacted)
            self.assertNotIn("tok_1234567890abcdef", redacted)
            self.assertNotIn("sk-1234567890abcdefghijklmno", redacted)
            self.assertIn("<REDACTED>", redacted)
        finally:
            security.set_active_secret("")

    def test_sensitive_paths_and_safe_templates(self) -> None:
        self.assertTrue(security.is_sensitive_relative_path((".env",)))
        self.assertTrue(security.is_sensitive_relative_path((".env.local",)))
        self.assertTrue(security.is_sensitive_relative_path((".env.production",)))
        self.assertTrue(security.is_sensitive_relative_path(("keys", "server.pem")))
        self.assertTrue(security.is_sensitive_relative_path((".ssh", "id_rsa")))
        self.assertTrue(security.is_sensitive_relative_path(("client_secret_1.json",)))
        self.assertFalse(security.is_sensitive_relative_path((".env.example",)))
        self.assertFalse(security.is_sensitive_relative_path(("config", ".env.sample")))
        self.assertFalse(security.is_sensitive_relative_path((".env.template",)))
        self.assertFalse(security.is_sensitive_relative_path(("src", "app.py")))

    def test_clamp_response_trims_to_budget(self) -> None:
        payload = {"status": "ok", "c": "x" * 5000}
        clamped = security.clamp_response(payload, max_bytes=400)
        self.assertTrue(clamped.get("truncated"))
        self.assertLessEqual(security.json_len(clamped), 400)
        self.assertIn("...[trunc]", clamped["c"])

    def test_compact_tools_list_cache_and_annotations(self) -> None:
        raw = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "tools": [
                        {
                            "name": "inspect",
                            "title": "Inspect",
                            "description": "read-only",
                            "annotations": {
                                "readOnlyHint": True,
                                "destructiveHint": False,
                                "openWorldHint": False,
                            },
                            "inputSchema": {
                                "$schema": "https://json-schema.org/draft/2020-12/schema",
                                "title": "InspectArgs",
                                "type": "object",
                                "properties": {"op": {"type": "string", "title": "Op"}},
                                "required": ["op"],
                            },
                        }
                    ]
                },
            }
        ).encode("utf-8")
        out1 = security.compact_tools_list_bytes(raw)
        out2 = security.compact_tools_list_bytes(raw)
        self.assertIs(out1, out2)
        doc = json.loads(out1)
        tool = doc["result"]["tools"][0]
        self.assertNotIn("title", tool)
        self.assertEqual(tool["annotations"], {"readOnlyHint": True, "destructiveHint": False})
        self.assertNotIn("$schema", tool["inputSchema"])


class TestInspectOps(unittest.TestCase):
    def test_find_rust_double_colon_and_scoped_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src" / "main.rs").write_text("use std::collections::HashMap;\n", encoding="utf-8")
            (root / "other.rs").write_text("use std::collections::HashMap;\n", encoding="utf-8")

            with mock.patch.object(inspect_ops, "resolve_workspace", return_value=("demo", root)):
                rust_res = inspect_ops.op_find("demo", "std::collections")
                self.assertGreaterEqual(len(rust_res["hits"]), 2)

                scoped_res = inspect_ops.op_find("demo", "src::HashMap")
                self.assertEqual(len(scoped_res["hits"]), 1)
                self.assertIn("src/main.rs", scoped_res["hits"][0])

    def test_chats_negative_s_tail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            brain = Path(tmp)
            cid = "11111111-1111-1111-1111-111111111111"
            log_dir = brain / cid / ".system_generated" / "logs"
            log_dir.mkdir(parents=True)
            lines = [
                json.dumps({"type": "USER_INPUT", "content": f"turn {i}"})
                for i in range(1, 6)
            ]
            (log_dir / "transcript.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

            with mock.patch.object(inspect_ops, "BRAIN_DIR", brain):
                res = inspect_ops._read_chat_turns(cid, s=-2, e=200, detail="brief")
                self.assertEqual(res["n"], 5)
                self.assertEqual(res["s"], 4)
                self.assertEqual(len(res["turns"]), 2)
                self.assertIn("turn 5", res["turns"][-1]["t"])

    def test_auto_discover_skips_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws_file = root / "workspaces.json"
            ws_file.write_text("{}", encoding="utf-8")
            (root / "_archive").mkdir()
            (root / "_backup").mkdir()
            (root / "_scratch").mkdir()
            (root / "real-project").mkdir()

            with (
                mock.patch.object(inspect_ops, "WORKSPACES_PATH", ws_file),
                mock.patch.object(inspect_ops, "_auto_discover_root", root),
                mock.patch.object(inspect_ops, "_ws_sig", None),
                mock.patch.object(inspect_ops, "_ws_val", None),
            ):
                ws = inspect_ops.load_workspaces()
                self.assertNotIn("_archive", ws)
                self.assertNotIn("archive", ws)
                self.assertNotIn("_backup", ws)
                self.assertNotIn("backup", ws)
                self.assertNotIn("_scratch", ws)
                self.assertNotIn("scratch", ws)
                self.assertIn("real-project", ws)


class TestGitOps(unittest.TestCase):
    def test_strip_diff_noise_removes_index_and_redundant_header(self) -> None:
        raw = (
            "diff --git a/app.py b/app.py\n"
            "index 1111111..2222222 100644\n"
            "--- a/app.py\n"
            "+++ b/app.py\n"
            "@@ -1 +1 @@\n"
            "-old\n"
            "+new\n"
        )
        cleaned = git_ops._strip_diff_noise(raw)
        self.assertNotIn("index 1111111..2222222", cleaned)
        self.assertNotIn("diff --git a/app.py b/app.py", cleaned)
        self.assertTrue(cleaned.startswith("--- a/app.py"))

    def test_strip_diff_noise_preserves_binary_and_rename_headers(self) -> None:
        raw = (
            "diff --git a/old.py b/new.py\n"
            "similarity index 100%\n"
            "rename from old.py\n"
            "rename to new.py\n\n"
            "diff --git a/img.png b/img.png\n"
            "index 1111111..2222222 100644\n"
            "Binary files a/img.png and b/img.png differ\n"
        )
        cleaned = git_ops._strip_diff_noise(raw)
        self.assertIn("diff --git a/old.py b/new.py", cleaned)
        self.assertIn("rename from old.py", cleaned)
        self.assertIn("diff --git a/img.png b/img.png", cleaned)
        self.assertNotIn("index 1111111..2222222", cleaned)

    def test_compute_task_changed_files_non_git_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            files, scope = git_ops.compute_task_changed_files(Path(tmp), None)
            self.assertEqual(files, [])
            self.assertEqual(scope, "not_git_repo")


class TestSidecar(unittest.TestCase):
    def test_parse_est_time(self) -> None:
        parsed = sidecar._parse_est_time("Est. time: ~2–3 mins | Complexity: Medium")
        self.assertEqual(parsed, ("2-3m", 120))
        self.assertIsNone(sidecar._parse_est_time("No estimate here."))

    def test_candidate_done_mid_task_vs_idle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tr = Path(tmp) / "transcript.jsonl"
            tr.write_text("", encoding="utf-8")
            reader = sidecar.IncrementalTranscriptReader(tr)

            with tr.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "read"}], "content": "working"}) + "\n")
            reader.poll()
            self.assertFalse(reader.candidate_done)
            self.assertTrue(reader.pending_tool)

            with tr.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "GENERIC", "status": "DONE"}) + "\n")
                fh.write(json.dumps({"type": "PLANNER_RESPONSE", "status": "DONE", "content": "All done.\nC:app.py|V:ok|F:none"}) + "\n")
            reader.poll()
            self.assertTrue(reader.candidate_done)
            self.assertFalse(reader.pending_tool)

    def test_verification_deduplication_in_full_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            jobs_dir = Path(tmp)
            mgr = sidecar.JobManager(jobs_dir)
            jid = "abcdef012345"
            mgr._jobs[jid] = {
                "job_id": jid,
                "status": "completed",
                "workspace": "quick",
                "sidecar": "quick",
                "tier": "low",
                "model": "gemini-helium-low",
                "duration_seconds": 1.2,
                "summary_override": "Updated config cleanly.\nC:app.py|V:unittest ok|F:none",
            }
            full = mgr.get_status(jid, wait_seconds=0, detail="full")
            self.assertEqual(full["verification"], {"changed": "app.py", "verified": "unittest ok", "failed": "none"})
            self.assertIn("Updated config cleanly.", full["summary"])
            self.assertNotIn("C:app.py|V:unittest ok|F:none", full["summary"])

    def test_resolve_model_and_tier(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "models.json"
            cfg.write_text(
                json.dumps(
                    {
                        "default_tier": "high",
                        "quick_tier": "low",
                        "tiers": {
                            "low": "gemini-helium-low",
                            "med": "gemini-helium-medium",
                            "high": "gemini-helium-high",
                            "xhigh": "gemini-helium-xhigh",
                        },
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(sidecar, "MODELS_PATH", cfg), mock.patch.object(sidecar, "_models_sig", None):
                self.assertEqual(sidecar.resolve_model_and_tier("quick"), ("low", "gemini-helium-low"))
                self.assertEqual(sidecar.resolve_model_and_tier("proj", tier="medium"), ("med", "gemini-helium-medium"))
                self.assertEqual(sidecar.resolve_model_and_tier("proj", tier="gemini-custom-1"), ("gemini-custom-1", "gemini-custom-1"))

    def test_resolve_model_override_until(self) -> None:
        base_tiers = {
            "low": "gemini-helium-low",
            "med": "gemini-helium-medium",
            "high": "gemini-helium-high",
            "xhigh": "gemini-helium-xhigh",
        }
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "models.json"
            # Active future override (maps "medium" -> "med")
            cfg.write_text(
                json.dumps(
                    {
                        "default_tier": "high",
                        "override_tier": "medium",
                        "override_until": "2099-01-01T00:00:00+00:00",
                        "quick_tier": "low",
                        "tiers": base_tiers,
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(sidecar, "MODELS_PATH", cfg), mock.patch.object(sidecar, "_models_sig", None):
                self.assertEqual(sidecar.resolve_model_and_tier("proj"), ("med", "gemini-helium-medium"))
                self.assertEqual(sidecar.resolve_model_and_tier("quick"), ("low", "gemini-helium-low"))

            # Expired past override -> falls back to default_tier
            cfg.write_text(
                json.dumps(
                    {
                        "default_tier": "high",
                        "override_tier": "med",
                        "override_until": "2020-01-01T00:00:00+00:00",
                        "quick_tier": "low",
                        "tiers": base_tiers,
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(sidecar, "MODELS_PATH", cfg), mock.patch.object(sidecar, "_models_sig", None):
                self.assertEqual(sidecar.resolve_model_and_tier("proj"), ("high", "gemini-helium-high"))

            # Invalid timestamp -> safe fallback to default_tier
            cfg.write_text(
                json.dumps(
                    {
                        "default_tier": "high",
                        "override_tier": "med",
                        "override_until": "not-a-timestamp",
                        "quick_tier": "low",
                        "tiers": base_tiers,
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(sidecar, "MODELS_PATH", cfg), mock.patch.object(sidecar, "_models_sig", None):
                self.assertEqual(sidecar.resolve_model_and_tier("proj"), ("high", "gemini-helium-high"))

    def test_is_interim_narration(self) -> None:
        self.assertTrue(sidecar._is_interim_narration("Waiting for cargo clippy and cargo test to finish."))
        self.assertTrue(sidecar._is_interim_narration("Restarting AgyBridgeWatcher..."))
        self.assertTrue(sidecar._is_interim_narration("Building release bundle…"))
        self.assertFalse(sidecar._is_interim_narration(""))
        self.assertFalse(
            sidecar._is_interim_narration(
                "Updated config cleanly.\nC:app.py|V:unittest ok|F:none"
            )
        )
        self.assertFalse(
            sidecar._is_interim_narration("Waiting for nothing. Done.\nC:none|V:ok|F:none")
        )
        self.assertFalse(
            sidecar._is_interim_narration(
                "Finished refactoring the watcher debounce logic and verified all tests pass."
            )
        )
        self.assertFalse(sidecar._is_interim_narration("a\nb\nc"))

    def test_extract_verification_summary_strips_md_links(self) -> None:
        summary = (
            "Updated config.\n"
            "C:[config.ts](file:///c:/AI/studio-portfolio/src/config.ts)|V:npm test ok|F:none"
        )
        ver = sidecar._extract_verification_summary(summary)
        self.assertEqual(
            ver,
            {"changed": "config.ts", "verified": "npm test ok", "failed": "none"},
        )

    def test_watch_sidecar_job_interim_idle_debounce(self) -> None:
        import time as _time

        with tempfile.TemporaryDirectory() as tmp:
            brain = Path(tmp) / "brain"
            jobs_dir = Path(tmp) / "jobs"
            cid = "test-debounce-cid"
            tr_dir = brain / cid / ".system_generated" / "logs"
            tr_dir.mkdir(parents=True)
            tr = tr_dir / "transcript.jsonl"
            tr.write_text(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "content": "Waiting for cargo clippy and cargo test to finish.",
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            mgr = sidecar.JobManager(jobs_dir=jobs_dir, timeout_seconds=30)
            jid = "123456abcdef"
            mgr._jobs[jid] = {
                "job_id": jid,
                "status": "running",
                "workspace": "demo",
                "sidecar": "demo",
                "session_id": cid,
                "started_epoch": _time.time(),
            }

            state = {"calls": 0}

            def fake_db_state(_cid: str) -> tuple[str, int]:
                state["calls"] += 1
                if state["calls"] == 1:
                    # Brief IDLE blip during interim narration.
                    return ("IDLE", 1)
                if state["calls"] == 2:
                    # Subsequent final turn arrives while DB goes back to RUNNING/IDLE.
                    with tr.open("a", encoding="utf-8") as fh:
                        fh.write(
                            json.dumps(
                                {
                                    "type": "PLANNER_RESPONSE",
                                    "status": "DONE",
                                    "content": "All checks passed.\nC:main.rs|V:cargo test ok|F:none",
                                }
                            )
                            + "\n"
                        )
                    return ("RUNNING", 2)
                return ("IDLE", 3)

            with (
                mock.patch.object(sidecar, "BRAIN_DIR", brain),
                mock.patch.object(sidecar, "_query_db_chat_state", side_effect=fake_db_state),
                mock.patch.object(sidecar, "IDLE_DEBOUNCE_SECONDS", 0.2),
                mock.patch.object(sidecar, "INTERIM_IDLE_DEBOUNCE_SECONDS", 2.0),
                mock.patch.object(sidecar, "notify_event") as mock_notify,
            ):
                mgr._watch_sidecar_job(jid, cid, baseline_steps=0, baseline_db_steps=0, baseline_offset=0)
                mock_notify.assert_not_called()

            job = mgr._jobs[jid]
            self.assertEqual(job["status"], "completed")
            self.assertIn("All checks passed.", job["summary_override"])
            self.assertNotIn("Waiting for cargo clippy", job["summary_override"])


class TestWorker(unittest.TestCase):
    def test_delete_owned_refuses_manual_chat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            owned_file = Path(tmp) / "ephemeral_owned.json"
            ok, msg = worker._delete_owned_conversation("manual-chat-id", set(), owned_file, [], None)
            self.assertFalse(ok)
            self.assertIn("Refused", msg)

    def test_queue_bridge_prunes_spares_active_sids(self) -> None:
        pending: dict[str, tuple[str, float, bool]] = {}
        owned = ["cid-1", "cid-2", "cid-3"]
        queued = worker._queue_bridge_prunes(owned, max_kept_chats=1, protected={"cid-1"}, pending_cleanups=pending)
        self.assertEqual(queued, 1)
        self.assertIn("prune-cid-2", pending)
        self.assertNotIn("prune-cid-1", pending)
        self.assertNotIn("prune-cid-3", pending)


class TestNotify(unittest.TestCase):
    def test_default_volume_and_clamp(self) -> None:
        self.assertEqual(notify.DEFAULT_VOLUME, 0.5)
        self.assertEqual(notify._clamp_volume(0.0), notify.MIN_VOLUME)
        self.assertEqual(notify._clamp_volume(1.0), notify.MAX_VOLUME)
        self.assertEqual(notify._clamp_volume(0.4), 0.4)
        self.assertEqual(notify._clamp_volume("invalid"), notify.DEFAULT_VOLUME)

    def test_borderless_game_detection(self) -> None:
        self.assertTrue(
            notify.is_borderless_fullscreen_game(
                "UnityWndClass",
                notify.WS_POPUP,
                (0, 0, 1920, 1080),
                (0, 0, 1920, 1080),
                "C:\\Games\\SomeGame.exe",
            )
        )
        self.assertFalse(
            notify.is_borderless_fullscreen_game(
                "Chrome_WidgetWin_1",
                notify.WS_POPUP,
                (0, 0, 1920, 1080),
                (0, 0, 1920, 1080),
                "brave.exe",
            )
        )
        self.assertFalse(
            notify.is_borderless_fullscreen_game(
                "Progman",
                notify.WS_POPUP,
                (0, 0, 1920, 1080),
                (0, 0, 1920, 1080),
                "explorer.exe",
            )
        )

    def test_wav_synthesis_valid(self) -> None:
        wav_bytes = notify.synthesize_chime_wav(kind="done", volume=0.5)
        self.assertTrue(wav_bytes.startswith(b"RIFF"))
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            self.assertEqual(wf.getframerate(), notify.SAMPLE_RATE)
            self.assertGreater(wf.getnframes(), 0)


if __name__ == "__main__":
    unittest.main()
