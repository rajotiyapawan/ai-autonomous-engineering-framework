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
from typing import Optional
from unittest.mock import patch, MagicMock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.run_orchestrated_plan import run_orchestrated_plan, main as bridge_main, OrchestratorBridgeError
from scripts.materialize_plan import materialize_plan
from scripts.schedule_task_dag import (
    TaskScheduler,
    init_baseline_manifest,
    sign_manifest_with_user_confirmation,
    _safe_create_secure_file,
)
from scripts.autonomous_worker_runner import AutonomousWorkerRunner, FakeWorkerExecutionAdapter, WorkerExecutionAdapter, WorkerExecutionResult


class _ApprovalChallengeInput:
    def __init__(self, output_stream):
        self.output_stream = output_stream

    def readline(self):
        output = self.output_stream.getvalue()
        marker = "Approval Context:"
        if marker not in output:
            raise AssertionError("Approval context digest was not displayed before the prompt")
        context_hash = output.split(marker, 1)[1].strip().splitlines()[0].strip()
        return f"APPROVE {context_hash[:8]}\n"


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
        gov_files = [
            "AI_RULES.md",
            "PLATFORM.md",
            "ai/core/orchestrator.md",
            "ai/core/context.md",
            "ai/core/safety.md",
            "ai/core/production-code.md",
            "ai/core/definition-of-done.md",
        ]
        for rel in gov_files:
            target = Path(repo_dir) / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                target.write_text(f"# {target.name}\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md", "ai/project/config.json", *gov_files], cwd=repo_dir, check=True, capture_output=True)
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

    def _approve_plan(
        self,
        plan_file: Path,
        run_id: str,
        branch_slug: Optional[str] = None,
        repo_root: Optional[Path] = None,
        max_workers: int = 2,
    ) -> None:
        approval_repo = repo_root or self.repo_root
        approval_branch = branch_slug or self.branch_slug
        work_dir = approval_repo / "ai" / "work" / approval_branch
        materialize_plan(
            plan_file=plan_file,
            branch_slug=approval_branch,
            repo_root=approval_repo,
            overwrite=True,
        )
        from scripts.review_plan import init_plan_review
        review_path, review_err = init_plan_review(work_dir, approval_repo, reviewer="Test Reviewer")
        self.assertIsNone(review_err)
        review_path.write_text(
            review_path.read_text(encoding="utf-8").replace("`PENDING`", "`READY_FOR_APPROVAL`", 1),
            encoding="utf-8",
        )
        output_stream = io.StringIO()
        sign_manifest_with_user_confirmation(
            work_dir=work_dir,
            interactive=True,
            input_stream=_ApprovalChallengeInput(output_stream),
            output_stream=output_stream,
            repo_root=approval_repo,
            branch_slug=approval_branch,
            max_workers=max_workers,
            run_id=run_id,
        )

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
        """3. Execution fails closed when no human-approved manifest exists."""
        plan_file = self._create_sample_plan()
        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=self.branch_slug,
            repo_root=self.repo_root,
            run_id="run_missing_approval",
        )
        self.assertFalse(res["success"])
        self.assertEqual(res["exit_code"], 2)
        self.assertIn("ERR_APPROVAL_MANIFEST_MISSING", res["error"])

    def test_04_approval_rejection_prevents_worker_execution(self):
        """4. A manifest rejected by validation prevents worker execution."""
        plan_file = self._create_sample_plan()
        self._approve_plan(plan_file, "run_rejected_approval")
        manifest_path = self.work_dir / ".approval_manifest.json"
        manifest_path.write_text("{invalid", encoding="utf-8")
        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=self.branch_slug,
            repo_root=self.repo_root,
            run_id="run_rejected_approval",
        )
        self.assertFalse(res["success"])
        self.assertIn("ERR_APPROVAL_MANIFEST_CORRUPT", res["error"])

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
        self._approve_plan(plan_file, "run_parallel")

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
            worker_adapter=adapter,
            run_id="run_parallel",
            max_waves=5
        )

        self.assertTrue(res["success"])
        self.assertIn("st-01", executed_tasks)
        self.assertIn("st-02", executed_tasks)

    def test_08_dependent_task_blocked_until_prerequisite_integrated(self):
        """8. Dependent task st-03 is not dispatched until st-01 is verified and integrated."""
        plan_file = self._create_sample_plan()
        self._approve_plan(plan_file, "run_dependency", max_workers=1)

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
            worker_adapter=adapter,
            run_id="run_dependency",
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
        self._approve_plan(plan_file, "run_worker_failure")

        def failing_exec(ctx, timeout):
            return WorkerExecutionResult(exit_code=1, completion_claimed=False, error_message="Build error")

        adapter = FakeWorkerExecutionAdapter(behavior_map={"st-01": failing_exec})

        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=self.branch_slug,
            repo_root=self.repo_root,
            worker_adapter=adapter,
            run_id="run_worker_failure",
            max_waves=5
        )

        self.assertFalse(res["success"])
        self.assertEqual(res["terminal_status"], "NEEDS_REVIEW")

    def test_10_execution_reporting_generated(self):
        """10. Execution report execution_report.md is persisted upon orchestration completion."""
        plan_file = self._create_sample_plan()
        self._approve_plan(plan_file, "run_reporting")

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
            worker_adapter=adapter,
            run_id="run_reporting",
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
                "--run-id", "run_cli_dry",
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
                ,"--run-id", "run_cli_invalid"
            ])
            mock_exit.assert_called_with(1)

        with self.assertRaises(SystemExit) as ctx:
            bridge_main([
                "--plan-file", str(plan_file),
                "--branch", self.branch_slug,
                "--repo-root", str(self.repo_root),
                "--run-id", "run_cli_token_rejected",
                "--token", "secret",
            ])
        self.assertEqual(ctx.exception.code, 2)

    def test_12_preapproved_manifest_runs_without_prompt(self):
        """12. A preapproved manifest permits execution without signing or prompting."""
        plan_file = self._create_sample_plan()
        self._approve_plan(plan_file, "run_preapproved")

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
            run_id="run_preapproved",
            worker_adapter=adapter,
            max_waves=5,
        )

        self.assertTrue(res["success"], f"res={res}")
        manifest_path = self.work_dir / ".approval_manifest.json"
        self.assertTrue(manifest_path.exists())

        scheduler = TaskScheduler(
            repo_root=self.repo_root,
            branch_slug=self.branch_slug,
            max_workers=2,
            run_id="run_preapproved",
        )
        manifest_data, err = scheduler.load_approval_manifest()
        self.assertIsNotNone(manifest_data, f"load_approval_manifest error: {err}")
        self.assertIsNone(err)

    def test_13_existing_secure_approval_key_is_reused(self):
        """13. Existing secure approval key material is reused without replacement."""
        plan_file = self._create_sample_plan()
        key_path = self.repo_root / ".git" / "approval.key"
        key_path.parent.mkdir(parents=True, exist_ok=True)
        fixed_key = bytes.fromhex("11223344556677889900aabbccddeeff11223344556677889900aabbccddeeff")
        fd = _safe_create_secure_file(key_path)
        try:
            os.write(fd, fixed_key)
        finally:
            os.close(fd)
        self._approve_plan(plan_file, "run_key_reuse")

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
            run_id="run_key_reuse",
            worker_adapter=adapter,
            max_waves=5
        )

        self.assertTrue(res["success"])
        self.assertEqual(key_path.read_bytes(), fixed_key, "Approval key must not be overwritten or replaced")

    def test_14_manifest_verification_rejects_tampered_plan(self):
        """14. Manifest verification fails closed if plan.md is modified post-approval."""
        plan_file = self._create_sample_plan()
        self._approve_plan(plan_file, "run_tampered_plan")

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
            run_id="run_tampered_plan",
            worker_adapter=adapter,
            max_waves=5
        )
        self.assertTrue(res["success"])

        # Tamper plan.md post-approval
        plan_file.write_text(plan_file.read_text(encoding="utf-8") + "\n<!-- Tampered content -->\n", encoding="utf-8")

        scheduler = TaskScheduler(
            repo_root=self.repo_root,
            branch_slug=self.branch_slug,
            max_workers=2,
            run_id="run_tampered_plan",
        )
        manifest_data, err = scheduler.load_approval_manifest()
        self.assertIsNone(manifest_data)
        self.assertIn("ERR_APPROVAL_MANIFEST_INVALIDATED", err)

    def test_15_insecure_approval_key_fails_closed(self):
        """15. Insecure approval-key permissions fail closed before execution."""
        plan_file = self._create_sample_plan()
        self._approve_plan(plan_file, "run_insecure_key")
        key_path = self.repo_root / ".git" / "approval.key"
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            pSD = ctypes.c_void_p()
            advapi32 = ctypes.windll.advapi32
            if advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                "D:(A;;GA;;;WD)", 1, ctypes.byref(pSD), None
            ):
                try:
                    pDacl = ctypes.c_void_p()
                    lPresent = wintypes.BOOL(False)
                    defaulted = wintypes.BOOL(False)
                    advapi32.GetSecurityDescriptorDacl(pSD, ctypes.byref(lPresent), ctypes.byref(pDacl), ctypes.byref(defaulted))
                    if lPresent.value and pDacl.value:
                        advapi32.SetNamedSecurityInfoW(
                            str(key_path), 1, 0x00000004, None, None, pDacl, None
                        )
                finally:
                    ctypes.windll.kernel32.LocalFree(pSD)
        else:
            key_path.chmod(0o644)

        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=self.branch_slug,
            repo_root=self.repo_root,
            run_id="run_insecure_key",
        )
        self.assertFalse(res["success"])
        self.assertEqual(res["exit_code"], 2)
        self.assertIn("ERR_APPROVAL_KEY_INSECURE", res["error"])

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

        self._approve_plan(plan_file, "run_invalid_manifest")

        # Step A: Run once
        res1 = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=self.branch_slug,
            repo_root=self.repo_root,
            worker_adapter=adapter,
            run_id="run_invalid_manifest",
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
            worker_adapter=adapter,
            run_id="run_invalid_manifest",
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
            run_id="run_corrupt_manifest",
            overwrite=True
        )

        self.assertFalse(res["success"])
        self.assertEqual(res["exit_code"], 2)
        self.assertIn("ERR_APPROVAL_MANIFEST_CORRUPT", res["error"])
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), "{corrupt_json: invalid")

    def test_18_noninteractive_invocation_requires_existing_approval(self):
        """18. Ordinary invocation fails closed when an approval manifest is absent."""
        plan_file = self._create_sample_plan()

        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=self.branch_slug,
            repo_root=self.repo_root,
            run_id="run_no_approval",
        )

        self.assertFalse(res["success"])
        self.assertEqual(res["exit_code"], 2)
        self.assertIn("ERR_APPROVAL_MANIFEST_MISSING", res["error"])
        manifest_path = self.work_dir / ".approval_manifest.json"
        self.assertFalse(manifest_path.exists(), "Manifest must NOT be auto-signed during ordinary non-interactive invocation")

    def test_19_cli_requires_approval_bound_run_id(self):
        """19. CLI main() accepts an explicit approval-bound run ID."""
        plan_file = self._create_sample_plan()

        with patch("sys.exit") as mock_exit:
            bridge_main([
                "--plan-file", str(plan_file),
                "--branch", self.branch_slug,
                "--repo-root", str(self.repo_root),
                "--run-id", "run_cli_approval",
                "--dry-run"
            ])
            if mock_exit.called:
                mock_exit.assert_called_with(0)

    def test_20_real_worker_subprocess_end_to_end_integration(self):
        """20. Phase 2B Real-worker subprocess end-to-end integration test exercising actual SubprocessWorkerExecutionAdapter."""
        proof_slug = "proof-slug"
        proof_work_dir = self.repo_root / "ai" / "work" / proof_slug
        proof_work_dir.mkdir(parents=True, exist_ok=True)

        worker_script = proof_work_dir / "worker.py"
        worker_script.write_text("""
import os, sys
from pathlib import Path
task_id = os.environ.get("SUBTASK_ID", "")
wt_path = Path(os.environ["WORKTREE_PATH"]).resolve()
if task_id == "st-p1":
    (wt_path / "proof1.txt").write_text("proof1", encoding="utf-8")
elif task_id == "st-p2":
    (wt_path / "proof2.txt").write_text("proof2", encoding="utf-8")
""", encoding="utf-8")

        proof_plan_content = """# Implementation Plan - Proof E2E

## Proposed Changes

### Subtask st-p1 (Proof Part 1)
- Category: Category A (Independent)
- Depends On: None
- Allowed Files: proof1.txt
- Verification Commands:
  - python3 -c "from pathlib import Path; p = Path('proof1.txt'); assert p.exists()"

### Subtask st-p2 (Proof Part 2)
- Category: Category A (Independent)
- Depends On: None
- Allowed Files: proof2.txt
- Verification Commands:
  - python3 -c "from pathlib import Path; p = Path('proof2.txt'); assert p.exists()"
"""
        plan_file = proof_work_dir / "plan.md"
        plan_file.write_text(proof_plan_content, encoding="utf-8")
        self._approve_plan(plan_file, "run_real_worker", proof_slug)

        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=proof_slug,
            repo_root=self.repo_root,
            run_id="run_real_worker",
            max_workers=2,
            max_waves=5,
            worker_cmd=[sys.executable, str(worker_script)]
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
        self._approve_plan(plan_file_a, "run_dod_success", success_slug)

        verifier_success = self.repo_root / "dod_success_ver.py"
        verifier_success.write_text("import sys; sys.exit(0)\n", encoding="utf-8")

        class DodWorkerAdapter(WorkerExecutionAdapter):
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                wt = Path(subtask_context["working_directory"])
                for af in subtask_context.get("allowed_files", []):
                    (wt / af).write_text("dod implementation", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        res_a = run_orchestrated_plan(
            plan_file=plan_file_a,
            branch_slug=success_slug,
            repo_root=self.repo_root,
            run_id="run_dod_success",
            max_workers=2,
            max_waves=5,
            verifier_commands=[[sys.executable, str(verifier_success)]],
            worker_adapter=DodWorkerAdapter(),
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
        self._approve_plan(plan_file_b, "run_dod_fail", fail_slug)

        verifier_fail = self.repo_root / "dod_fail_ver.py"
        verifier_fail.write_text("import sys; sys.exit(1)\n", encoding="utf-8")

        res_b = run_orchestrated_plan(
            plan_file=plan_file_b,
            branch_slug=fail_slug,
            repo_root=self.repo_root,
            run_id="run_dod_fail",
            max_workers=2,
            max_waves=5,
            verifier_commands=[[sys.executable, str(verifier_fail)]],
            worker_adapter=DodWorkerAdapter(),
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
        self._approve_plan(plan_file, "run_dirty_preflight", dirty_slug)

        # Create uncommitted dirty file in main repo root before running orchestrated plan
        dirty_target = self.repo_root / "dirty_target.txt"
        dirty_target.write_text("uncommitted developer change", encoding="utf-8")

        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=dirty_slug,
            repo_root=self.repo_root,
            run_id="run_dirty_preflight",
            max_workers=2,
            max_waves=5,
            worker_adapter=FakeWorkerExecutionAdapter(),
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
        self._approve_plan(plan_file, "run_dirty_cli", dirty_slug)

        # Create uncommitted dirty file in main repo root
        (self.repo_root / "cli_dirty_target.txt").write_text("uncommitted change", encoding="utf-8")

        dummy_worker = self.repo_root / "dummy_worker.py"
        dummy_worker.write_text("import sys; sys.exit(0)\n", encoding="utf-8")

        argv = [
            "--plan-file", str(plan_file),
            "--branch", dirty_slug,
            "--repo-root", str(self.repo_root),
            "--run-id", "run_dirty_cli",
            "--worker-cmd", sys.executable, str(dummy_worker),
            "--overwrite"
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
        self._approve_plan(plan_file, "run_dirty_summary", dirty_slug)

        (self.repo_root / "summary_dirty.txt").write_text("dirty content", encoding="utf-8")

        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=dirty_slug,
            repo_root=self.repo_root,
            run_id="run_dirty_summary",
            max_workers=2,
            max_waves=5,
            worker_adapter=FakeWorkerExecutionAdapter(),
        )

        self.assertEqual(res["terminal_status"], "BLOCKED")
        self.assertEqual(res["exit_code"], 3)
        self.assertIn("ERR_PREFLIGHT_BASELINE_DIRTY", res["error"])

    def test_25_global_git_config_never_modified_by_bridge_tests(self):
        """25. Repo-local git identity suffices; bridge setup and execution never mutate global git config."""
        sentinel_cfg = Path(self.tmpdir) / "isolated_gitconfig"
        sentinel_text = "[user]\n\tname = Sentinel Global\n\temail = sentinel@example.com\n"
        sentinel_cfg.write_text(sentinel_text, encoding="utf-8")

        iso_repo = Path(self.tmpdir) / "iso_repo"
        iso_repo.mkdir(parents=True, exist_ok=True)
        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(sentinel_cfg)}):
            self._init_git_repo(iso_repo)
            work_dir = iso_repo / "ai" / "work" / self.branch_slug
            work_dir.mkdir(parents=True, exist_ok=True)
            plan_file = work_dir / "plan.md"
            plan_file.write_text("""# Implementation Plan

## Proposed Changes

### Subtask st-01 (Isolated Git Config Test)
- Category: Category A (Independent)
- Depends On: None
- Allowed Files: src/iso.py
- Verification Commands:
  - python3 -c "from pathlib import Path; assert Path('src/iso.py').exists()"
""", encoding="utf-8")
            self._approve_plan(
                plan_file,
                "run_isolated_git_config",
                self.branch_slug,
                iso_repo,
            )

            def fake_exec(ctx, timeout):
                wt = Path(ctx["working_directory"])
                (wt / "src").mkdir(parents=True, exist_ok=True)
                (wt / "src" / "iso.py").write_text("# iso\n", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

            adapter = FakeWorkerExecutionAdapter(behavior_map={"st-01": fake_exec})
            res = run_orchestrated_plan(
                plan_file=plan_file,
                branch_slug=self.branch_slug,
                repo_root=iso_repo,
                run_id="run_isolated_git_config",
                worker_adapter=adapter,
                max_waves=5,
            )

        self.assertTrue(res["success"], res)
        self.assertEqual(sentinel_cfg.read_text(encoding="utf-8"), sentinel_text)

    def test_26_uses_returned_task_states_and_evaluates_unknown_termination_and_cancelled(self):
        """26. run_orchestrated_plan uses returned task_states (no unlocked load_state) and marks UNKNOWN_TERMINATION/CANCELLED as failed."""
        for term_state in ("UNKNOWN_TERMINATION", "CANCELLED"):
            with self.subTest(term_state=term_state):
                sub_slug = f"test-bridge-{term_state.lower().replace('_', '-')}"
                sub_work_dir = self.repo_root / "ai" / "work" / sub_slug
                sub_work_dir.mkdir(parents=True, exist_ok=True)
                plan_file = sub_work_dir / "plan.md"
                plan_file.write_text(self._create_sample_plan().read_text(encoding="utf-8"), encoding="utf-8")
                run_id = f"run_{term_state.lower()}"
                self._approve_plan(plan_file, run_id, sub_slug)
                returned_states = {
                    "st-01": {"internal_state": term_state},
                }
                with patch(
                    "scripts.autonomous_orchestration_engine.AutonomousOrchestrationEngine.run_orchestration_cycle",
                    return_value={
                        "success": True,
                        "waves_executed": 1,
                        "terminal_status": "COMPLETED_OR_BLOCKED",
                        "task_states": returned_states,
                    },
                ), patch(
                    "scripts.schedule_task_dag.TaskScheduler.claim_approval_manifest",
                    return_value=({}, None),
                ), patch(
                    "scripts.schedule_task_dag.TaskScheduler.load_state",
                    side_effect=AssertionError("Unlocked scheduler.load_state() should not be called when task_states is returned"),
                ):
                    res = run_orchestrated_plan(
                        plan_file=plan_file,
                        branch_slug=sub_slug,
                        repo_root=self.repo_root,
                        run_id=run_id,
                        max_waves=5,
                        worker_adapter=FakeWorkerExecutionAdapter(),
                    )
                self.assertFalse(res["success"], res)
                self.assertEqual(res["terminal_status"], "NEEDS_REVIEW", res)
                self.assertEqual(res["exit_code"], 3, res)

    def test_27_mid_wave_engine_exception_cleans_completed_quarantines_interrupted_and_persists_report(self):
        """27. Mid-wave engine exception returns ENGINE_EXCEPTION while cleaning wave-1 worktree, quarantining wave-2, and persisting report."""
        cfg_path = self.repo_root / "ai" / "project" / "config.json"
        cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg_data["worktree"]["cleanup_require_operator_auth"] = False
        cfg_path.write_text(json.dumps(cfg_data, indent=2), encoding="utf-8")
        subprocess.run(["git", "add", "ai/project/config.json"], cwd=self.repo_root, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Enable auto cleanup"], cwd=self.repo_root, check=True, capture_output=True)

        plan_file = self.work_dir / "plan.md"
        plan_file.write_text("""# Implementation Plan

## Proposed Changes

### Subtask st-01 (Create Model)
- Category: Category A (Independent)
- Depends On: None
- Allowed Files: src/example/model.py
- Verification Commands:
  - python3 -c "from pathlib import Path; assert Path('src/example/model.py').exists()"

### Subtask st-02 (Implement Service)
- Category: Category B (Dependent)
- Depends On: st-01
- Allowed Files: src/example/service.py
- Verification Commands:
  - python3 -c "from pathlib import Path; assert Path('src/example/service.py').exists()"
""", encoding="utf-8")
        self._approve_plan(plan_file, "run_engine_exception", max_workers=1)

        def exec_task(ctx, timeout):
            wt = Path(ctx["working_directory"])
            (wt / "src" / "example").mkdir(parents=True, exist_ok=True)
            if ctx["task_id"] == "st-01":
                (wt / "src" / "example" / "model.py").write_text("# model\n", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)
            # Simulate partial work left in st-02 before unexpected mid-wave orchestrator crash
            (wt / "src" / "example" / "service.py").write_text("# partial\n", encoding="utf-8")
            raise RuntimeError("Simulated wave-2 worker dispatch crash")

        adapter = FakeWorkerExecutionAdapter(behavior_map={"st-01": exec_task, "st-02": exec_task})
        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=self.branch_slug,
            repo_root=self.repo_root,
            worker_adapter=adapter,
            run_id="run_engine_exception",
            max_workers=1,
            max_waves=5,
        )

        self.assertFalse(res["success"])
        self.assertIn("terminal_status", res, res)
        self.assertEqual(res["terminal_status"], "ENGINE_EXCEPTION")
        self.assertEqual(res["exit_code"], 3)
        self.assertIn("ERR_ORCHESTRATION_ENGINE_EXCEPTION: Simulated wave-2 worker dispatch crash", res["error"])

        t_states = res.get("task_states", {})
        self.assertEqual(t_states["st-01"]["internal_state"], "VERIFIED_INTEGRATED")
        self.assertEqual(t_states["st-01"]["cleanup_status"], "CLEANUP_COMPLETED")
        self.assertEqual(t_states["st-01"]["branch_retirement_status"], "BRANCH_RETIRED")
        self.assertFalse(Path(t_states["st-01"]["worktree_path"]).exists())

        self.assertEqual(t_states["st-02"]["internal_state"], "UNKNOWN_TERMINATION")
        self.assertEqual(t_states["st-02"]["cleanup_status"], "CLEANUP_NEEDS_REVIEW")
        wt2 = Path(t_states["st-02"]["worktree_path"])
        self.assertTrue((wt2 / "src" / "example" / "service.py").exists())

        report_data = json.loads((self.work_dir / "execution_report.json").read_text(encoding="utf-8"))
        summary_by_id = {entry["task_id"]: entry for entry in report_data["tasks_summary"]}
        self.assertEqual(summary_by_id["st-01"]["cleanup_status"], "CLEANUP_COMPLETED")
        self.assertEqual(summary_by_id["st-01"]["branch_retirement_status"], "BRANCH_RETIRED")
        self.assertEqual(summary_by_id["st-02"]["internal_state"], "UNKNOWN_TERMINATION")
        self.assertEqual(summary_by_id["st-02"]["cleanup_status"], "CLEANUP_NEEDS_REVIEW")

    def test_28_cli_exit_3_on_max_waves_with_incomplete_tasks(self):
        """CLI exits nonzero when the engine exhausts waves with unfinished tasks."""
        plan_file = self._create_sample_plan()
        self._approve_plan(plan_file, "run_max_waves_incomplete")
        incomplete = {
            "st-01": {
                "internal_state": "PENDING",
                "verification_passed": False,
            }
        }

        dummy_worker = self.repo_root / "dummy_worker.py"
        dummy_worker.write_text("import sys; sys.exit(0)\n", encoding="utf-8")

        with patch(
            "scripts.autonomous_orchestration_engine.AutonomousOrchestrationEngine.run_orchestration_cycle",
            return_value={
                "success": False,
                "waves_executed": 1,
                "terminal_status": "MAX_WAVES_REACHED",
                "error": "ERR_MAX_WAVES_REACHED_INCOMPLETE_DELIVERY: 1 task(s) incomplete",
                "incomplete_task_ids": ["st-01"],
                "task_states": incomplete,
            },
        ), self.assertRaises(SystemExit) as ctx:
            bridge_main([
                "--plan-file", str(plan_file),
                "--branch", self.branch_slug,
                "--repo-root", str(self.repo_root),
                "--run-id", "run_max_waves_incomplete",
                "--worker-cmd", sys.executable, str(dummy_worker),
                "--overwrite",
            ])

        self.assertEqual(ctx.exception.code, 3)

    def test_29_missing_implementation_worker_fails_closed(self):
        """29. Missing implementation worker fails closed with ERR_WORKER_CMD_MISSING."""
        plan_file = self._create_sample_plan()
        self._approve_plan(plan_file, "run_missing_worker")
        proj_cfg_path = self.repo_root / "ai" / "project" / "config.json"
        cfg_data = json.loads(proj_cfg_path.read_text(encoding="utf-8"))
        cfg_data.pop("worker", None)
        proj_cfg_path.write_text(json.dumps(cfg_data, indent=2), encoding="utf-8")

        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=self.branch_slug,
            repo_root=self.repo_root,
            run_id="run_missing_worker",
            worker_cmd=None,
            worker_adapter=None,
        )
        self.assertFalse(res["success"])
        self.assertEqual(res["exit_code"], 1)
        self.assertIn("ERR_WORKER_CMD_MISSING", res["error"])

    def test_30_invalid_worker_configuration_fails_early(self):
        """30. Invalid or empty worker configuration fails closed with ERR_WORKER_CMD_INVALID early."""
        plan_file = self._create_sample_plan()
        self._approve_plan(plan_file, "run_invalid_worker")
        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=self.branch_slug,
            repo_root=self.repo_root,
            run_id="run_invalid_worker",
            worker_cmd=[],
        )
        self.assertFalse(res["success"])
        self.assertEqual(res["exit_code"], 1)
        self.assertIn("ERR_WORKER_CMD_INVALID", res["error"])

    def test_31_verification_only_execution_cannot_falsely_report_implementation_success(self):
        """31. Verification-only worker execution without qualifying allowed-files modification fails closed with ERR_WORKTREE_IMPLEMENTATION_ABSENT."""
        st_id = "st-verif-only"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-verif-only
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({"approval_record": {"status": "APPROVED"}, "schema_version": "2.1.0"}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        ok, wt_path_str = scheduler.setup_worktree(st_id, branch_slug=self.branch_slug)
        self.assertTrue(ok)
        worktree_dir = Path(wt_path_str).resolve()

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "READY",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-verif-only-1",
            "worktree_path": str(worktree_dir),
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        class VerificationOnlyAdapter(WorkerExecutionAdapter):
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=VerificationOnlyAdapter())
        res = runner.run_subtask(st_id)
        self.assertFalse(res.get("success", True))
        self.assertIn("ERR_WORKTREE_IMPLEMENTATION_ABSENT", str(res.get("error", "")))

    def test_32_execution_coordinator_callback_clipboard_and_dedup(self) -> None:
        """Coordinator dispatches callback/clipboard triggers once and rejects missing/tampered manifests."""
        from scripts.run_orchestrated_plan import coordinate_approved_execution, parse_clipboard_approval_trigger
        from unittest.mock import patch

        parsed = parse_clipboard_approval_trigger(
            "Review submitted successfully (READY_FOR_APPROVAL, Branch: feat-x, Revision: 2). You can safely close this tab."
        )
        self.assertEqual(parsed["branch_slug"], "feat-x")
        self.assertEqual(parsed["revision"], "2")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_dir = root / "ai" / "work" / "feat-x"
            work_dir.mkdir(parents=True)
            plan_path = work_dir / "plan.md"
            plan_path.write_text("# Plan\nselected_strategy: DIRECT_SEQUENTIAL\n", encoding="utf-8")

            # Missing manifest -> fail closed even with clipboard text
            res_no_manifest = coordinate_approved_execution(
                root,
                "feat-x",
                trigger_source="clipboard",
                clipboard_text="Review submitted successfully (READY_FOR_APPROVAL, Branch: feat-x, Revision: 1).",
            )
            self.assertFalse(res_no_manifest["success"])
            self.assertIn("ERR_APPROVAL_MANIFEST_MISSING", res_no_manifest["error"])

            (work_dir / ".approval_manifest.json").write_text('{"ok": true}', encoding="utf-8")
            with patch(
                "scripts.run_orchestrated_plan.run_orchestrated_plan",
                return_value={"success": True, "terminal_status": "READY_FOR_SEQUENTIAL_EXECUTION", "exit_code": 0},
            ) as mock_run:
                res1 = coordinate_approved_execution(root, "feat-x", trigger_source="callback")
                self.assertTrue(res1["success"])
                self.assertEqual(mock_run.call_count, 1)

                # Second trigger via clipboard is deduplicated -> no duplicate execution
                res2 = coordinate_approved_execution(
                    root,
                    "feat-x",
                    trigger_source="clipboard",
                    clipboard_text="Review submitted successfully (READY_FOR_APPROVAL, Branch: feat-x, Revision: 1).",
                )
                self.assertTrue(res2["success"])
                self.assertTrue(res2.get("deduplicated"))
                self.assertEqual(mock_run.call_count, 1)

    def test_33_chat_approval_convergence_and_ambiguity_rejection(self) -> None:
        """Chat approval rejects ambiguous text, signs manifest once on explicit approval, and deduplicates."""
        from scripts.run_orchestrated_plan import coordinate_approved_execution, coordinate_chat_approval
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_dir = root / "ai" / "work" / "feat-chat"
            work_dir.mkdir(parents=True)
            (work_dir / "plan.md").write_text("# Plan\nselected_strategy: DIRECT_SEQUENTIAL\n", encoding="utf-8")

            for bad in ["looks okay maybe", "approve if tests pass", "change section 2"]:
                res_bad = coordinate_chat_approval(root, "feat-chat", bad)
                self.assertFalse(res_bad["success"])
                self.assertIn("ERR_CHAT_APPROVAL_AMBIGUOUS", res_bad["error"])
                self.assertFalse((work_dir / ".approval_manifest.json").exists())

            def fake_sign(**kwargs):
                (work_dir / ".approval_manifest.json").write_text('{"ok": true}', encoding="utf-8")

            with patch("scripts.schedule_task_dag.sign_manifest_with_user_confirmation", side_effect=fake_sign), patch(
                "scripts.run_orchestrated_plan.run_orchestrated_plan",
                return_value={"success": True, "terminal_status": "READY_FOR_SEQUENTIAL_EXECUTION", "exit_code": 0},
            ) as mock_run:
                res_ok = coordinate_chat_approval(root, "feat-chat", "Approved, proceed with implementation.")
                self.assertTrue(res_ok["success"])
                self.assertTrue((work_dir / ".approval_manifest.json").exists())
                self.assertEqual(mock_run.call_count, 1)

                res_dup = coordinate_approved_execution(root, "feat-chat", trigger_source="callback")
                self.assertTrue(res_dup["success"])
                self.assertTrue(res_dup.get("deduplicated"))
                self.assertEqual(mock_run.call_count, 1)

    def test_34_stale_execution_lock_recovery_and_active_lock_protection(self) -> None:
        """Dead-PID lock is recovered safely; active-PID lock is never removed and deduplicates."""
        import os
        from scripts.run_orchestrated_plan import coordinate_approved_execution
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_dir = root / "ai" / "work" / "feat-lock"
            work_dir.mkdir(parents=True)
            (work_dir / "plan.md").write_text("# Plan\nselected_strategy: DIRECT_SEQUENTIAL\n", encoding="utf-8")
            (work_dir / ".approval_manifest.json").write_text('{"ok": true}', encoding="utf-8")
            lock_path = work_dir / ".execution_trigger.lock"

            # 1. Active PID lock -> preserved and deduplicated
            lock_path.write_text(json.dumps({"pid": os.getpid(), "ts": 0}), encoding="utf-8")
            res_active = coordinate_approved_execution(root, "feat-lock", trigger_source="callback")
            self.assertTrue(res_active["success"])
            self.assertTrue(res_active.get("deduplicated"))
            self.assertEqual(res_active.get("terminal_status"), "IN_PROGRESS")
            self.assertTrue(lock_path.exists())

            # 1b. Corrupt/partial lock -> treated as IN_PROGRESS and never removed
            lock_path.write_text("{partial", encoding="utf-8")
            res_corrupt = coordinate_approved_execution(root, "feat-lock", trigger_source="callback")
            self.assertTrue(res_corrupt["success"])
            self.assertTrue(res_corrupt.get("deduplicated"))
            self.assertEqual(res_corrupt.get("terminal_status"), "IN_PROGRESS")
            self.assertTrue(lock_path.exists())

            # 2. Dead PID lock -> recovered and executed
            lock_path.write_text(json.dumps({"pid": 99999999, "ts": 0}), encoding="utf-8")
            with patch(
                "scripts.run_orchestrated_plan.run_orchestrated_plan",
                return_value={"success": True, "terminal_status": "READY_FOR_SEQUENTIAL_EXECUTION", "exit_code": 0},
            ) as mock_run:
                res_rec = coordinate_approved_execution(root, "feat-lock", trigger_source="callback")
                self.assertTrue(res_rec["success"])
                self.assertFalse(res_rec.get("deduplicated", False))
                self.assertEqual(mock_run.call_count, 1)
                self.assertFalse(lock_path.exists())

    def test_35_uncertain_pid_liveness_never_removes_lock(self) -> None:
        """Uncertain PID liveness (e.g. PermissionError or unexpected OS error) fails closed."""
        from scripts.run_orchestrated_plan import _is_pid_alive, coordinate_approved_execution
        from unittest.mock import patch

        with patch("os.kill", side_effect=PermissionError("denied")):
            if os.name != "nt":
                self.assertTrue(_is_pid_alive(12345))

        with patch("scripts.run_orchestrated_plan._is_pid_alive", return_value=True):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                work_dir = root / "ai" / "work" / "feat-lock-uncertain"
                work_dir.mkdir(parents=True)
                (work_dir / "plan.md").write_text("# Plan\nselected_strategy: DIRECT_SEQUENTIAL\n", encoding="utf-8")
                (work_dir / ".approval_manifest.json").write_text('{"ok": true}', encoding="utf-8")
                lock_path = work_dir / ".execution_trigger.lock"
                lock_path.write_text(json.dumps({"pid": 12345, "ts": 0}), encoding="utf-8")

                res = coordinate_approved_execution(root, "feat-lock-uncertain", trigger_source="callback")
                self.assertTrue(res["success"])
                self.assertTrue(res.get("deduplicated"))
                self.assertEqual(res.get("terminal_status"), "IN_PROGRESS")
                self.assertTrue(lock_path.exists())


if __name__ == "__main__":
    main()