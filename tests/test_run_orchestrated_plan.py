# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Engineering Platform v2.0 — Unit and Integration Tests for Unified Orchestrator Bridge (Phase 3)

Tests run_orchestrated_plan.py CLI bridge, plan materialization chaining,
trusted approval enforcement, TaskScheduler DAG integration, parallel worker dispatch,
failure propagation, exit codes, and execution reporting.
"""

import unittest
import tempfile
import shutil
import json
import sys
import os
import io
import subprocess
from pathlib import Path
from unittest.mock import patch, MagicMock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.run_orchestrated_plan import run_orchestrated_plan, main as bridge_main, OrchestratorBridgeError
from scripts.schedule_task_dag import TaskScheduler, init_baseline_manifest, compute_iad_document_hash
from scripts.autonomous_worker_runner import FakeWorkerExecutionAdapter, WorkerExecutionResult


class TestUnifiedOrchestratorBridge(unittest.TestCase):
    """
    Comprehensive test suite for Unified Orchestrator Execution Bridge (Phase 3).
    """

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.repo_root = Path(self.tmpdir).resolve()
        self.branch_slug = "test-bridge-slug"
        self.work_dir = self.repo_root / "ai" / "work" / self.branch_slug
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self._init_git_repo(self.repo_root)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _init_git_repo(self, repo_dir):
        subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "--global", "user.email", "test@example.com"], capture_output=True)
        subprocess.run(["git", "config", "--global", "user.name", "Test User"], capture_output=True)
        project_dir = Path(repo_dir) / "ai" / "project"
        project_dir.mkdir(parents=True, exist_ok=True)
        (project_dir / "config.json").write_text(json.dumps({
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "project": {
                "name": "test-bridge-project",
                "default_branch": self.branch_slug,
                "primary_languages": ["python"],
                "build_system": "python"
            },
            "paths": {
                "production_paths": ["src/"],
                "test_paths": ["tests/"],
                "non_production_paths": ["ai/project/", "ai/work/", "README.md"],
                "production_config_files": ["ai/project/config.json"],
                "default_forbidden_paths": []
            },
            "verification": {
                "post_integration_commands": [
                    {
                        "name": "unit-tests",
                        "command": [sys.executable, "-c", "import sys; sys.exit(0)"],
                        "timeout_seconds": 60
                    }
                ],
                "build_serialization": {"enabled": False, "lock_name": "test_suite"}
            },
            "documentation": {
                "required_paths": ["README.md"],
                "optional_paths": [],
                "testing_guide_path": None,
                "decisions_dir": "ai/project/decisions/"
            },
            "cleanup": {
                "ignored_build_paths": [".cache/", "build/"],
                "ignored_file_extensions": [".log", ".tmp"],
                "path_extension_allowlists": {},
                "always_ignored_files": [".DS_Store"]
            },
            "worktree": {
                "strategy": "sibling",
                "nested_dir": ".worktrees",
                "branch_prefix": "worktree",
                "max_workers": 2,
                "cleanup_require_operator_auth": True
            }
        }, indent=2), encoding="utf-8")

        readme = Path(repo_dir) / "README.md"
        readme.write_text("# Test Repo\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md", "ai/project/config.json"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "branch", "-M", self.branch_slug], cwd=repo_dir, check=True, capture_output=True)

    def _create_sample_plan(self) -> Path:
        plan_content = """# Implementation Plan

## Proposed Changes

### Subtask st-01 (Create Data Model)
- Category: Category A (Independent)
- Depends On: None
- Allowed Files: src/example/model.py
- Verification Commands:
  - python3 -c "from pathlib import Path; assert Path('src/example/model.py').exists()"

### Subtask st-02 (Create Repository)
- Category: Category A (Independent)
- Depends On: None
- Allowed Files: src/example/repository.py
- Verification Commands:
  - python3 -c "from pathlib import Path; assert Path('src/example/repository.py').exists()"

### Subtask st-03 (Implement Service)
- Category: Category B (Dependent)
- Depends On: st-01
- Allowed Files: src/example/service.py
- Verification Commands:
  - python3 -c "from pathlib import Path; assert Path('src/example/service.py').exists()"
"""
        plan_file = self.work_dir / "plan.md"
        plan_file.write_text(plan_content, encoding="utf-8")
        return plan_file

    def test_01_valid_plan_invokes_materialization(self):
        """1. Valid plan file is materialized into subtask directories."""
        plan_file = self._create_sample_plan()
        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=self.branch_slug,
            repo_root=self.repo_root,
            dry_run=True
        )
        self.assertTrue(res["success"])
        self.assertEqual(sorted(res["materialized_subtasks"]), ["st-01", "st-02", "st-03"])

        # Check files on disk
        self.assertTrue((self.work_dir / "subtasks" / "st-01" / "plan.md").exists())
        self.assertTrue((self.work_dir / "subtasks" / "st-02" / "plan.md").exists())
        self.assertTrue((self.work_dir / "subtasks" / "st-03" / "plan.md").exists())

    def test_02_materialized_tasks_flow_into_real_scheduler(self):
        """2. Materialized plan is discovered by TaskScheduler and DAG graph is built correctly."""
        plan_file = self._create_sample_plan()
        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=self.branch_slug,
            repo_root=self.repo_root,
            dry_run=True
        )
        self.assertTrue(res["success"])

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        graph = scheduler._build_dag_graph()
        self.assertEqual(set(graph.keys()), {"st-01", "st-02", "st-03"})
        self.assertEqual(graph["st-01"], [])
        self.assertEqual(graph["st-02"], [])
        self.assertEqual(graph["st-03"], ["st-01"])

    def test_03_trusted_approval_required_before_dispatch(self):
        """3. Execution fails closed if approval key cannot be resolved in non-interactive mode."""
        plan_file = self._create_sample_plan()
        with patch("scripts.schedule_task_dag._get_or_provision_approval_key", return_value=None):
            res = run_orchestrated_plan(
                plan_file=plan_file,
                branch_slug=self.branch_slug,
                repo_root=self.repo_root,
                interactive=False
            )
            self.assertFalse(res["success"])
            self.assertEqual(res["exit_code"], 2)
            self.assertTrue("ERR_TRUSTED_HUMAN_APPROVAL_UNAVAILABLE" in res["error"] or "ERR_APPROVAL_REJECTED" in res["error"])

    def test_04_approval_rejection_prevents_worker_execution(self):
        """4. Invalid approval token or rejected confirmation phrase prevents worker execution."""
        plan_file = self._create_sample_plan()
        # Non-hex secret token raises error during approval
        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=self.branch_slug,
            repo_root=self.repo_root,
            user_secret="invalid_secret_token_123",
            interactive=True,
            input_stream=io.StringIO("WRONG_CONFIRMATION\n"),
            output_stream=io.StringIO()
        )
        self.assertFalse(res["success"])
        self.assertIn("ERR_APPROVAL_REJECTED", res["error"])

    def test_05_materialization_failure_prevents_approval_and_execution(self):
        """5. Invalid plan file raises error before approval or scheduler initialization."""
        bad_plan = self.work_dir / "bad_plan.md"
        bad_plan.write_text("# Bad Plan\nNo proposed changes header here.\n", encoding="utf-8")

        res = run_orchestrated_plan(
            plan_file=bad_plan,
            branch_slug=self.branch_slug,
            repo_root=self.repo_root,
            dry_run=True
        )
        self.assertFalse(res["success"])
        self.assertIn("ERR_PLAN_MALFORMED", res["error"])

    def test_06_invalid_branch_slug_fails_closed(self):
        """6. Unsafe branch slug fails closed before materialization or execution."""
        plan_file = self._create_sample_plan()
        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug="invalid branch slug!",
            repo_root=self.repo_root,
            dry_run=True
        )
        self.assertFalse(res["success"])
        self.assertIn("ERR_BRANCH_SLUG_INVALID", res["error"])

    def test_07_independent_tasks_eligible_for_parallel_dispatch(self):
        """7. Independent tasks (Category A) are scheduled into READY wave 1 concurrently."""
        plan_file = self._create_sample_plan()

        valid_secret = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

        # Mock worker execution to record worker contexts
        executed_tasks = []

        def fake_exec(ctx, timeout):
            executed_tasks.append(ctx["task_id"])
            wt = Path(ctx["working_directory"])
            wt.mkdir(parents=True, exist_ok=True)
            if ctx["task_id"] == "st-01":
                (wt / "src/example").mkdir(parents=True, exist_ok=True)
                (wt / "src/example/model.py").write_text("# Model\n", encoding="utf-8")
            elif ctx["task_id"] == "st-02":
                (wt / "src/example").mkdir(parents=True, exist_ok=True)
                (wt / "src/example/repository.py").write_text("# Repo\n", encoding="utf-8")
            elif ctx["task_id"] == "st-03":
                (wt / "src/example").mkdir(parents=True, exist_ok=True)
                (wt / "src/example/service.py").write_text("# Service\n", encoding="utf-8")
            return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = FakeWorkerExecutionAdapter(behavior_map={
            "st-01": fake_exec,
            "st-02": fake_exec,
            "st-03": fake_exec,
        })

        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=self.branch_slug,
            repo_root=self.repo_root,
            user_secret=valid_secret,
            worker_adapter=adapter,
            interactive=True,
            output_stream=io.StringIO(),
            max_waves=5
        )

        self.assertTrue(res["success"])
        self.assertIn("st-01", executed_tasks)
        self.assertIn("st-02", executed_tasks)

    def test_08_dependent_task_blocked_until_prerequisite_integrated(self):
        """8. Dependent task st-03 is not dispatched until st-01 is verified and integrated."""
        plan_file = self._create_sample_plan()
        valid_secret = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

        execution_order = []

        def fake_exec(ctx, timeout):
            task_id = ctx["task_id"]
            if task_id not in execution_order:
                execution_order.append(task_id)
            wt = Path(ctx["working_directory"])
            wt.mkdir(parents=True, exist_ok=True)
            rel_file = None
            if task_id == "st-01":
                rel_file = Path("src/example/model.py")
            elif task_id == "st-02":
                rel_file = Path("src/example/repository.py")
            elif task_id == "st-03":
                self.assertIn("st-01", execution_order)
                rel_file = Path("src/example/service.py")

            if rel_file:
                target_f = wt / rel_file
                target_f.parent.mkdir(parents=True, exist_ok=True)
                target_f.write_text(f"// {task_id}\n", encoding="utf-8")

            return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = FakeWorkerExecutionAdapter(behavior_map={
            "st-01": fake_exec,
            "st-02": fake_exec,
            "st-03": fake_exec,
        })

        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=self.branch_slug,
            repo_root=self.repo_root,
            user_secret=valid_secret,
            worker_adapter=adapter,
            interactive=False,
            output_stream=io.StringIO(),
            max_workers=1,
            max_waves=5
        )

        self.assertTrue(res["success"], f"res={res}")
        self.assertIn("st-01", execution_order)
        self.assertIn("st-02", execution_order)
        self.assertIn("st-03", execution_order)
        self.assertTrue(execution_order.index("st-01") < execution_order.index("st-03"))

    def test_09_worker_failure_propagated_to_terminal_result(self):
        """9. Worker failure is captured and causes pipeline to return success=False and NEEDS_REVIEW."""
        plan_file = self._create_sample_plan()
        valid_secret = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

        def failing_exec(ctx, timeout):
            return WorkerExecutionResult(exit_code=1, completion_claimed=False, error_message="Build error")

        adapter = FakeWorkerExecutionAdapter(behavior_map={"st-01": failing_exec})

        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=self.branch_slug,
            repo_root=self.repo_root,
            user_secret=valid_secret,
            worker_adapter=adapter,
            interactive=False,
            output_stream=io.StringIO(),
            max_waves=5
        )

        self.assertFalse(res["success"])
        self.assertEqual(res["terminal_status"], "NEEDS_REVIEW")

    def test_10_execution_reporting_generated(self):
        """10. Execution report execution_report.md is persisted upon orchestration completion."""
        plan_file = self._create_sample_plan()
        valid_secret = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

        def fake_exec(ctx, timeout):
            task_id = ctx["task_id"]
            wt = Path(ctx["working_directory"])
            wt.mkdir(parents=True, exist_ok=True)
            rel_file = None
            if task_id == "st-01":
                rel_file = Path("src/example/model.py")
            elif task_id == "st-02":
                rel_file = Path("src/example/repository.py")
            elif task_id == "st-03":
                rel_file = Path("src/example/service.py")

            if rel_file:
                target_f = wt / rel_file
                target_f.parent.mkdir(parents=True, exist_ok=True)
                target_f.write_text(f"// {task_id}\n", encoding="utf-8")

            return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = FakeWorkerExecutionAdapter(behavior_map={
            "st-01": fake_exec,
            "st-02": fake_exec,
            "st-03": fake_exec,
        })

        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=self.branch_slug,
            repo_root=self.repo_root,
            user_secret=valid_secret,
            worker_adapter=adapter,
            interactive=False,
            output_stream=io.StringIO(),
            max_waves=5
        )

        self.assertTrue(res["success"])
        report_file = self.work_dir / "execution_report.md"
        self.assertTrue(report_file.exists())
        self.assertIn("execution_report.md", [p.name for p in self.work_dir.iterdir()])
        report_content = report_file.read_text(encoding="utf-8")
        self.assertIn("Consolidated Execution Report", report_content)

    def test_11_cli_argument_parsing_and_exit_codes(self):
        """11. CLI main() parses arguments and returns correct exit codes (0 for success, 1 for validation, 2 for approval, 3 for failure)."""
        plan_file = self._create_sample_plan()

        # Test CLI dry run (exit code 0)
        with patch("sys.exit") as mock_exit:
            bridge_main([
                "--plan-file", str(plan_file),
                "--branch", self.branch_slug,
                "--repo-root", str(self.repo_root),
                "--dry-run"
            ])
            # Should complete without exit(1/2/3) or call exit(0)
            if mock_exit.called:
                mock_exit.assert_called_with(0)

        # Test CLI invalid plan file (exit code 1)
        with patch("sys.exit") as mock_exit:
            bridge_main([
                "--plan-file", str(self.work_dir / "nonexistent_plan.md"),
                "--branch", self.branch_slug,
                "--repo-root", str(self.repo_root)
            ])
            mock_exit.assert_called_with(1)

    def test_12_model_b_auto_resolution_signs_manifest_non_interactively(self):
        """12. Phase 2A Model B auto-resolution resolves .git/approval.key and signs manifest when ide_approval_mode=True."""
        plan_file = self._create_sample_plan()

        def fake_exec(ctx, timeout):
            wt = Path(ctx["working_directory"])
            wt.mkdir(parents=True, exist_ok=True)
            task_id = ctx["task_id"]
            rel_f = Path("src/example") / ("model.py" if task_id == "st-01" else ("repository.py" if task_id == "st-02" else "service.py"))
            (wt / rel_f).parent.mkdir(parents=True, exist_ok=True)
            (wt / rel_f).write_text(f"# {task_id}\n", encoding="utf-8")
            return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = FakeWorkerExecutionAdapter(behavior_map={"st-01": fake_exec, "st-02": fake_exec, "st-03": fake_exec})

        with patch("sys.stdin.isatty", return_value=False):
            res = run_orchestrated_plan(
                plan_file=plan_file,
                branch_slug=self.branch_slug,
                repo_root=self.repo_root,
                user_secret=None,
                ide_approval_mode=True,  # Explicit Model B Invocation Signal
                worker_adapter=adapter,
                interactive=False,
                output_stream=io.StringIO(),
                max_waves=5
            )

        self.assertTrue(res["success"], f"res={res}")
        manifest_path = self.work_dir / ".approval_manifest.json"
        self.assertTrue(manifest_path.exists())

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug, max_workers=2)
        manifest_data, err = scheduler.load_approval_manifest()
        self.assertIsNotNone(manifest_data, f"load_approval_manifest error: {err}")
        self.assertIsNone(err)

    def test_13_model_b_auto_resolution_reuses_existing_approval_key(self):
        """13. Phase 2A Model B auto-resolution reuses existing .git/approval.key without overwriting key material."""
        plan_file = self._create_sample_plan()
        key_path = self.repo_root / ".git" / "approval.key"
        key_path.parent.mkdir(parents=True, exist_ok=True)
        fixed_key = bytes.fromhex("11223344556677889900aabbccddeeff11223344556677889900aabbccddeeff")
        key_path.write_bytes(fixed_key)

        def fake_exec(ctx, timeout):
            wt = Path(ctx["working_directory"])
            wt.mkdir(parents=True, exist_ok=True)
            task_id = ctx["task_id"]
            rel_f = Path("src/example") / ("model.py" if task_id == "st-01" else ("repository.py" if task_id == "st-02" else "service.py"))
            (wt / rel_f).parent.mkdir(parents=True, exist_ok=True)
            (wt / rel_f).write_text(f"# {task_id}\n", encoding="utf-8")
            return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = FakeWorkerExecutionAdapter(behavior_map={"st-01": fake_exec, "st-02": fake_exec, "st-03": fake_exec})

        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=self.branch_slug,
            repo_root=self.repo_root,
            user_secret=None,
            ide_approval_mode=True,
            worker_adapter=adapter,
            interactive=False,
            output_stream=io.StringIO(),
            max_waves=5
        )

        self.assertTrue(res["success"])
        self.assertEqual(key_path.read_bytes(), fixed_key, "Approval key must not be overwritten or replaced")

    def test_14_manifest_verification_rejects_tampered_plan(self):
        """14. Phase 2A manifest verification fails closed if plan.md is modified post-approval."""
        plan_file = self._create_sample_plan()

        def fake_exec(ctx, timeout):
            wt = Path(ctx["working_directory"])
            wt.mkdir(parents=True, exist_ok=True)
            task_id = ctx["task_id"]
            rel_f = Path("src/example") / ("model.py" if task_id == "st-01" else ("repository.py" if task_id == "st-02" else "service.py"))
            (wt / rel_f).parent.mkdir(parents=True, exist_ok=True)
            (wt / rel_f).write_text(f"# {task_id}\n", encoding="utf-8")
            return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = FakeWorkerExecutionAdapter(behavior_map={"st-01": fake_exec, "st-02": fake_exec, "st-03": fake_exec})

        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=self.branch_slug,
            repo_root=self.repo_root,
            user_secret=None,
            ide_approval_mode=True,
            worker_adapter=adapter,
            interactive=False,
            output_stream=io.StringIO(),
            max_waves=5
        )
        self.assertTrue(res["success"])

        # Tamper plan.md post-approval
        plan_file.write_text(plan_file.read_text(encoding="utf-8") + "\n<!-- Tampered content -->\n", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug, max_workers=2)
        manifest_data, err = scheduler.load_approval_manifest()
        self.assertIsNone(manifest_data)
        self.assertIn("ERR_APPROVAL_MANIFEST_INVALIDATED", err)

    def test_15_model_b_auto_resolution_fails_closed_on_invalid_key(self):
        """15. Phase 2A Model B fails closed with exit code 2 if approval key auto-resolution fails."""
        plan_file = self._create_sample_plan()

        with patch("scripts.schedule_task_dag._get_or_provision_approval_key", return_value=None):
            res = run_orchestrated_plan(
                plan_file=plan_file,
                branch_slug=self.branch_slug,
                repo_root=self.repo_root,
                user_secret=None,
                ide_approval_mode=True,
                interactive=False,
                output_stream=io.StringIO()
            )
            self.assertFalse(res["success"])
            self.assertEqual(res["exit_code"], 2)

    def test_16_existing_invalid_manifest_fails_closed_without_re_signing(self):
        """16. Phase 2A correction: Existing invalid manifest (tampered plan) fails closed without re-signing or overwriting manifest."""
        plan_file = self._create_sample_plan()

        def fake_exec(ctx, timeout):
            wt = Path(ctx["working_directory"])
            wt.mkdir(parents=True, exist_ok=True)
            task_id = ctx["task_id"]
            rel_f = Path("src/example") / ("model.py" if task_id == "st-01" else ("repository.py" if task_id == "st-02" else "service.py"))
            (wt / rel_f).parent.mkdir(parents=True, exist_ok=True)
            (wt / rel_f).write_text(f"# {task_id}\n", encoding="utf-8")
            return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = FakeWorkerExecutionAdapter(behavior_map={"st-01": fake_exec, "st-02": fake_exec, "st-03": fake_exec})

        # Step A: Run once to create valid manifest
        res1 = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=self.branch_slug,
            repo_root=self.repo_root,
            user_secret=None,
            ide_approval_mode=True,
            worker_adapter=adapter,
            interactive=False,
            output_stream=io.StringIO(),
            overwrite=True,
            max_waves=5
        )
        self.assertTrue(res1["success"])

        manifest_path = self.work_dir / ".approval_manifest.json"
        original_manifest_text = manifest_path.read_text(encoding="utf-8")

        # Step B: Tamper plan.md post-approval
        plan_file.write_text(plan_file.read_text(encoding="utf-8") + "\n<!-- Tampered post-approval edit -->\n", encoding="utf-8")

        # Step C: Re-run run_orchestrated_plan() on tampered plan
        res2 = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=self.branch_slug,
            repo_root=self.repo_root,
            user_secret=None,
            ide_approval_mode=True,
            worker_adapter=adapter,
            interactive=False,
            output_stream=io.StringIO(),
            overwrite=True,
            max_waves=5
        )

        # MUST FAIL CLOSED: exit code 2, error containing ERR_APPROVAL_MANIFEST_INVALIDATED
        self.assertFalse(res2["success"])
        self.assertEqual(res2["exit_code"], 2)
        self.assertIn("ERR_APPROVAL_MANIFEST_INVALIDATED", res2["error"])

        # MUST NOT OVERWRITE invalid manifest with new signature
        current_manifest_text = manifest_path.read_text(encoding="utf-8")
        self.assertEqual(current_manifest_text, original_manifest_text, "Invalid manifest must not be overwritten or re-signed")

    def test_17_corrupt_manifest_file_fails_closed_without_overwriting(self):
        """17. Phase 2A correction: Existing corrupt manifest file fails closed without being replaced."""
        plan_file = self._create_sample_plan()

        # Create corrupt .approval_manifest.json
        manifest_path = self.work_dir / ".approval_manifest.json"
        manifest_path.write_text("{corrupt_json: invalid", encoding="utf-8")

        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=self.branch_slug,
            repo_root=self.repo_root,
            user_secret=None,
            ide_approval_mode=True,
            interactive=False,
            output_stream=io.StringIO(),
            overwrite=True
        )

        self.assertFalse(res["success"])
        self.assertEqual(res["exit_code"], 2)
        self.assertIn("ERR_APPROVAL_MANIFEST_INVALIDATED", res["error"])
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), "{corrupt_json: invalid")

    def test_18_ordinary_non_interactive_invocation_fails_closed_without_ide_approval_mode(self):
        """18. Phase 2A Model B boundary: Ordinary non-interactive CLI invocation (ide_approval_mode=False) fails closed when manifest is absent."""
        plan_file = self._create_sample_plan()

        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=self.branch_slug,
            repo_root=self.repo_root,
            user_secret=None,
            ide_approval_mode=False,  # Ordinary non-interactive invocation
            interactive=False,
            output_stream=io.StringIO()
        )

        self.assertFalse(res["success"])
        self.assertEqual(res["exit_code"], 2)
        self.assertIn("ERR_TRUSTED_HUMAN_APPROVAL_UNAVAILABLE", res["error"])
        manifest_path = self.work_dir / ".approval_manifest.json"
        self.assertFalse(manifest_path.exists(), "Manifest must NOT be auto-signed during ordinary non-interactive invocation")

    def test_19_cli_flag_parsing_for_ide_approval_mode(self):
        """19. CLI main() parses --ide-approval-mode flag correctly."""
        plan_file = self._create_sample_plan()

        with patch("sys.exit") as mock_exit:
            bridge_main([
                "--plan-file", str(plan_file),
                "--branch", self.branch_slug,
                "--repo-root", str(self.repo_root),
                "--ide-approval-mode",
                "--dry-run"
            ])
            if mock_exit.called:
                mock_exit.assert_called_with(0)

    def test_20_real_worker_subprocess_end_to_end_integration(self):
        """20. Phase 2B Real-worker subprocess end-to-end integration test exercising actual SubprocessWorkerExecutionAdapter."""
        proof_slug = "proof-slug"
        proof_work_dir = self.repo_root / "ai" / "work" / proof_slug
        proof_work_dir.mkdir(parents=True, exist_ok=True)

        proof_plan_content = """# Implementation Plan - Proof E2E

## Proposed Changes

### Subtask st-p1 (Proof Part 1)
- Category: Category A (Independent)
- Depends On: None
- Allowed Files: proof1.txt
- Verification Commands:
  - python3 -c "from pathlib import Path; p = Path('proof1.txt'); p.write_text('proof1'); assert p.exists()"

### Subtask st-p2 (Proof Part 2)
- Category: Category A (Independent)
- Depends On: None
- Allowed Files: proof2.txt
- Verification Commands:
  - python3 -c "from pathlib import Path; p = Path('proof2.txt'); p.write_text('proof2'); assert p.exists()"
"""
        plan_file = proof_work_dir / "plan.md"
        plan_file.write_text(proof_plan_content, encoding="utf-8")

        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=proof_slug,
            repo_root=self.repo_root,
            user_secret=None,
            ide_approval_mode=True,
            interactive=False,
            output_stream=io.StringIO(),
            max_workers=2,
            max_waves=5
        )

        self.assertTrue(res["success"], f"Real worker E2E failed: res={res}")
        self.assertEqual(res["exit_code"], 0)
        self.assertEqual(res["terminal_status"], "COMPLETED_OR_BLOCKED")

        # Verify files exist in repository worktree / branch
        self.assertTrue((self.repo_root / "proof1.txt").exists() or (proof_work_dir / "proof1.txt").exists())
        self.assertTrue((proof_work_dir / "execution_report.md").exists())
        self.assertIn("execution_report.md", [p.name for p in proof_work_dir.iterdir()])

    def test_21_complete_lifecycle_with_dod_verification(self):
        """21. Phase 3 Complete lifecycle integration test exercising both successful and failed DoD verification gates."""
        # Scenario A: DoD Verification Succeeds
        success_slug = "proof-dod-success"
        success_work_dir = self.repo_root / "ai" / "work" / success_slug
        success_work_dir.mkdir(parents=True, exist_ok=True)

        plan_content_a = """# Implementation Plan - DoD Success

## Proposed Changes

### Subtask st-dod-1 (DoD Task 1)
- Category: Category A (Independent)
- Depends On: None
- Allowed Files: dod_success.txt
- Verification Commands:
  - python3 -c "from pathlib import Path; p = Path('dod_success.txt'); p.write_text('ok'); assert p.exists()"
"""
        plan_file_a = success_work_dir / "plan.md"
        plan_file_a.write_text(plan_content_a, encoding="utf-8")

        verifier_success = self.repo_root / "dod_success_ver.py"
        verifier_success.write_text("import sys; sys.exit(0)\n", encoding="utf-8")

        res_a = run_orchestrated_plan(
            plan_file=plan_file_a,
            branch_slug=success_slug,
            repo_root=self.repo_root,
            user_secret=None,
            ide_approval_mode=True,
            interactive=False,
            output_stream=io.StringIO(),
            max_workers=2,
            max_waves=5,
            verifier_commands=[[sys.executable, str(verifier_success)]]
        )

        self.assertTrue(res_a["success"], f"DoD success scenario failed: {res_a}")
        self.assertEqual(res_a["exit_code"], 0)
        self.assertTrue((success_work_dir / "execution_report.md").exists())
        self.assertIn("execution_report.md", [p.name for p in success_work_dir.iterdir()])

        # Scenario B: DoD Verification Fails
        fail_slug = "proof-dod-fail"
        fail_work_dir = self.repo_root / "ai" / "work" / fail_slug
        fail_work_dir.mkdir(parents=True, exist_ok=True)

        plan_content_b = """# Implementation Plan - DoD Fail

## Proposed Changes

### Subtask st-dod-2 (DoD Task 2)
- Category: Category A (Independent)
- Depends On: None
- Allowed Files: dod_fail.txt
- Verification Commands:
  - python3 -c "from pathlib import Path; p = Path('dod_fail.txt'); p.write_text('ok'); assert p.exists()"
"""
        plan_file_b = fail_work_dir / "plan.md"
        plan_file_b.write_text(plan_content_b, encoding="utf-8")

        verifier_fail = self.repo_root / "dod_fail_ver.py"
        verifier_fail.write_text("import sys; sys.exit(1)\n", encoding="utf-8")

        res_b = run_orchestrated_plan(
            plan_file=plan_file_b,
            branch_slug=fail_slug,
            repo_root=self.repo_root,
            user_secret=None,
            ide_approval_mode=True,
            interactive=False,
            output_stream=io.StringIO(),
            max_workers=2,
            max_waves=5,
            verifier_commands=[[sys.executable, str(verifier_fail)]]
        )

        self.assertFalse(res_b["success"], "DoD failure scenario should not have succeeded")
        self.assertNotEqual(res_b["exit_code"], 0)

    def test_21b_missing_project_config_fails_closed(self):
        """21b. Missing ai/project/config.json fails closed with exit_code=1 and ERR_PROJECT_CONFIG_MISSING."""
        plan_file = self._create_sample_plan()
        (self.repo_root / "ai" / "project" / "config.json").unlink()
        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=self.branch_slug,
            repo_root=self.repo_root,
            dry_run=True,
        )
        self.assertFalse(res["success"])
        self.assertEqual(res["exit_code"], 1)
        self.assertIn("ERR_PROJECT_CONFIG_MISSING", res["error"])

    def test_22_preflight_blocked_by_dirty_main_workspace_prevents_worker_dispatch(self):
        """22. Main workspace containing uncommitted changes in Allowed Files blocks wave dispatch with ERR_PREFLIGHT_BASELINE_DIRTY."""
        dirty_slug = "dirty-preflight-slug"
        dirty_work_dir = self.repo_root / "ai" / "work" / dirty_slug
        dirty_work_dir.mkdir(parents=True, exist_ok=True)

        plan_content = """# Implementation Plan - Dirty Preflight

## Proposed Changes

### Subtask st-dirty-01
- Category: Category A (Independent)
- Depends On: None
- Allowed Files: dirty_target.txt
- Verification Commands:
  - python3 -c "print('ok')"
"""
        plan_file = dirty_work_dir / "plan.md"
        plan_file.write_text(plan_content, encoding="utf-8")

        # Create uncommitted dirty file in main repo root before running orchestrated plan
        dirty_target = self.repo_root / "dirty_target.txt"
        dirty_target.write_text("uncommitted developer change", encoding="utf-8")

        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=dirty_slug,
            repo_root=self.repo_root,
            user_secret=None,
            ide_approval_mode=True,
            interactive=False,
            output_stream=io.StringIO(),
            max_workers=2,
            max_waves=5
        )

        self.assertFalse(res["success"], "Preflight-blocked execution must return success = False")
        self.assertEqual(res["exit_code"], 3)
        self.assertIn("ERR_PREFLIGHT_BASELINE_DIRTY", str(res.get("error", "")) + str(res.get("terminal_status", "")))

    def test_23_cli_main_propagates_exit_code_3_on_preflight_blocked_tasks(self):
        """23. bridge_main CLI entrypoint propagates exit code 3 on preflight-blocked execution."""
        dirty_slug = "dirty-cli-slug"
        dirty_work_dir = self.repo_root / "ai" / "work" / dirty_slug
        dirty_work_dir.mkdir(parents=True, exist_ok=True)

        plan_content = """# Implementation Plan - CLI Exit Code 3

## Proposed Changes

### Subtask st-cli-dirty-01
- Category: Category A (Independent)
- Depends On: None
- Allowed Files: cli_dirty_target.txt
- Verification Commands:
  - python3 -c "print('ok')"
"""
        plan_file = dirty_work_dir / "plan.md"
        plan_file.write_text(plan_content, encoding="utf-8")

        # Create uncommitted dirty file in main repo root
        (self.repo_root / "cli_dirty_target.txt").write_text("uncommitted change", encoding="utf-8")

        argv = [
            "--plan-file", str(plan_file),
            "--branch", dirty_slug,
            "--repo-root", str(self.repo_root),
            "--ide-approval-mode"
        ]

        with self.assertRaises(SystemExit) as ctx:
            bridge_main(argv)

        self.assertEqual(ctx.exception.code, 3)

    def test_24_preflight_blocked_error_summary_includes_blocked_reason(self):
        """24. Preflight-blocked execution returns terminal_status BLOCKED with detailed preflight reason."""
        dirty_slug = "dirty-summary-slug"
        dirty_work_dir = self.repo_root / "ai" / "work" / dirty_slug
        dirty_work_dir.mkdir(parents=True, exist_ok=True)

        plan_content = """# Implementation Plan - Summary Reason

## Proposed Changes

### Subtask st-summary-dirty
- Category: Category A (Independent)
- Depends On: None
- Allowed Files: summary_dirty.txt
- Verification Commands:
  - python3 -c "print('ok')"
"""
        plan_file = dirty_work_dir / "plan.md"
        plan_file.write_text(plan_content, encoding="utf-8")

        (self.repo_root / "summary_dirty.txt").write_text("dirty content", encoding="utf-8")

        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=dirty_slug,
            repo_root=self.repo_root,
            user_secret=None,
            ide_approval_mode=True,
            interactive=False,
            output_stream=io.StringIO(),
            max_workers=2,
            max_waves=5
        )

        self.assertEqual(res["terminal_status"], "BLOCKED")
        self.assertEqual(res["exit_code"], 3)
        self.assertIn("ERR_PREFLIGHT_BASELINE_DIRTY", res["error"])


if __name__ == "__main__":
    main()