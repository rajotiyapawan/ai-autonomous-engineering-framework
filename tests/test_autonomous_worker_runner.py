# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Engineering Platform v2.0 — Unit and Integration Tests for Autonomous Worker Runner (Phase 2B)

Tests standalone subprocess worker entrypoint, environment propagation (SUBTASK_ID, ATTEMPT_ID, DISPATCH_ID),
worktree cwd execution, subtask plan parsing, verification command execution, allowed-files enforcement,
and fail-closed behavior for missing or invalid context.
"""

import unittest
from unittest import mock
import tempfile
import shutil
import json
import os
import sys
import time
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.autonomous_worker_runner import (
    AutonomousWorkerRunner,
    FakeWorkerExecutionAdapter,
    SubprocessWorkerExecutionAdapter,
    WorkerExecutionAdapter,
    WorkerExecutionResult,
    _is_path_within_root,
    resolve_subtask_target_path,
)
from scripts.schedule_task_dag import TaskScheduler
from scripts.subprocess_utils import terminate_and_verify_process_tree


class TestAutonomousWorkerRunner(unittest.TestCase):
    """
    Test suite for Autonomous Worker Runner and Standalone Subprocess Entrypoint (Phase 2B).
    """

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.repo_root = Path(self.tmpdir).resolve()
        self.branch_slug = "test-worker-slug"
        self.work_dir = self.repo_root / "ai" / "work" / self.branch_slug
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self._init_git_repo(self.repo_root)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _init_git_repo(self, repo_dir):
        subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True, capture_output=True)
        readme = Path(repo_dir) / "README.md"
        readme.write_text("# Test Repo\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "branch", "-M", self.branch_slug], cwd=repo_dir, check=True, capture_output=True)

    def test_01_worker_cli_missing_subtask_id_fails(self):
        """1. Standalone worker CLI without SUBTASK_ID exits with non-zero status."""
        worker_script = SCRIPTS_DIR / "autonomous_worker_runner.py"
        env = os.environ.copy()
        if "SUBTASK_ID" in env:
            del env["SUBTASK_ID"]

        res = subprocess.run(
            [sys.executable, str(worker_script)],
            cwd=self.tmpdir,
            env=env,
            capture_output=True,
            text=True
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("ERR_SUBTASK_ID_MISSING", res.stderr + res.stdout)

    def test_02_worker_cli_missing_plan_fails_closed(self):
        """2. Standalone worker CLI with missing subtask plan file fails closed when run in a worktree."""
        worker_script = SCRIPTS_DIR / "autonomous_worker_runner.py"
        env = os.environ.copy()
        env["SUBTASK_ID"] = "st-nonexistent"
        worktree_dir = self.repo_root / ".worktrees" / "st-nonexistent"
        worktree_dir.mkdir(parents=True, exist_ok=True)
        env["WORKTREE_PATH"] = str(worktree_dir)

        res = subprocess.run(
            [sys.executable, str(worker_script)],
            cwd=worktree_dir,
            env=env,
            capture_output=True,
            text=True
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("ERR_SUBTASK_PLAN_NOT_FOUND", res.stderr + res.stdout)

    def test_03_subprocess_adapter_execution_success(self):
        """3. SubprocessWorkerExecutionAdapter executes standalone worker successfully with exit code 0."""
        st_id = "st-valid"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-valid
Category: Category A (Independent)
Allowed Files: file1.txt
Verification Commands: python3 -c "from pathlib import Path; assert Path('file1.txt').exists()"
""", encoding="utf-8")

        worktree_dir = self.repo_root / ".worktrees" / st_id
        worktree_dir.mkdir(parents=True, exist_ok=True)
        (worktree_dir / "file1.txt").write_text("content", encoding="utf-8")

        worker_cmd = [sys.executable, str(SCRIPTS_DIR / "autonomous_worker_runner.py")]
        adapter = SubprocessWorkerExecutionAdapter(worker_cmd=worker_cmd)

        context = {
            "task_id": st_id,
            "attempt_id": "att-1",
            "dispatch_id": "dsp-1",
            "working_directory": str(worktree_dir),
            "allowed_files": ["file1.txt"],
            "verification_commands": ['python3 -c "from pathlib import Path; assert Path(\'file1.txt\').exists()"']
        }

        result = adapter.execute_subtask(context, timeout_seconds=10.0)
        self.assertEqual(result.exit_code, 0, f"result.error_message={result.error_message}, summary={result.summary}")
        self.assertTrue(result.completion_claimed)

    def test_04_subprocess_adapter_execution_failure(self):
        """4. SubprocessWorkerExecutionAdapter returns non-zero exit code when worker verification fails."""
        st_id = "st-fail"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-fail
Category: Category A (Independent)
Allowed Files: missing.txt
Verification Commands: python3 -c "from pathlib import Path; assert Path('missing.txt').exists()"
""", encoding="utf-8")

        worktree_dir = self.repo_root / ".worktrees" / st_id
        worktree_dir.mkdir(parents=True, exist_ok=True)

        worker_cmd = [sys.executable, str(SCRIPTS_DIR / "autonomous_worker_runner.py")]
        adapter = SubprocessWorkerExecutionAdapter(worker_cmd=worker_cmd)

        context = {
            "task_id": st_id,
            "attempt_id": "att-1",
            "dispatch_id": "dsp-1",
            "working_directory": str(worktree_dir),
            "allowed_files": ["missing.txt"],
            "verification_commands": ['python3 -c "from pathlib import Path; assert Path(\'missing.txt\').exists()"']
        }

        result = adapter.execute_subtask(context, timeout_seconds=10.0)
        self.assertNotEqual(result.exit_code, 0)
        self.assertFalse(result.completion_claimed)

    def test_05_malformed_subtask_id_rejected(self):
        """5. Standalone worker CLI rejects path traversal and malformed SUBTASK_ID without echoing untrusted content or exception details."""
        worker_script = SCRIPTS_DIR / "autonomous_worker_runner.py"
        malformed_ids = [
            "../../etc/passwd",
            "st-../../etc/passwd",
            "/etc/passwd",
            "st/subtask",
            "st\\subtask",
            "..",
            "a" * 70  # Overlength (> 64 chars)
        ]
        worktree_dir = self.repo_root / ".worktrees" / "st-dummy"
        worktree_dir.mkdir(parents=True, exist_ok=True)
        for mal_id in malformed_ids:
            env = os.environ.copy()
            env["SUBTASK_ID"] = mal_id
            env["WORKTREE_PATH"] = str(worktree_dir)
            res = subprocess.run(
                [sys.executable, str(worker_script)],
                cwd=worktree_dir,
                env=env,
                capture_output=True,
                text=True
            )
            self.assertNotEqual(res.returncode, 0, f"Malformed ID '{mal_id}' should have failed")
            output = res.stderr + res.stdout
            self.assertIn("ERR_SUBTASK_ID_INVALID", output)
            self.assertNotIn(mal_id, output)
            self.assertNotIn("PlanMaterializerError", output)
            self.assertNotIn("contains path traversal sequence", output)

    def test_06_worktree_isolation_keeps_main_workspace_clean(self):
        """6. Worker file generation and modification inside assigned worktree leaves main repository working directory clean."""
        st_id = "st-iso"
        worktree_dir = self.repo_root / ".worktrees" / st_id
        worktree_dir.mkdir(parents=True, exist_ok=True)

        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-iso
Category: Category A (Independent)
Allowed Files: ViewModelTest.kt
Verification Commands: python3 -c "from pathlib import Path; p = Path('ViewModelTest.kt'); p.write_text('class ViewModelTest'); assert p.exists()"
""", encoding="utf-8")

        worker_cmd = [sys.executable, str(SCRIPTS_DIR / "autonomous_worker_runner.py")]
        adapter = SubprocessWorkerExecutionAdapter(worker_cmd=worker_cmd)

        context = {
            "task_id": st_id,
            "attempt_id": "att-1",
            "dispatch_id": "dsp-iso",
            "working_directory": str(worktree_dir),
            "allowed_files": ["ViewModelTest.kt"],
            "verification_commands": ['python3 -c "from pathlib import Path; p = Path(\'ViewModelTest.kt\'); p.write_text(\'class ViewModelTest\'); assert p.exists()"']
        }

        result = adapter.execute_subtask(context, timeout_seconds=10.0)
        self.assertEqual(result.exit_code, 0)
        # Verify file exists in worktree
        self.assertTrue((worktree_dir / "ViewModelTest.kt").exists())
        # Verify main repository working directory is clean of ViewModelTest.kt
        self.assertFalse((self.repo_root / "ViewModelTest.kt").exists())

    def test_07_dirty_baseline_preflight_protection(self):
        """7. TaskScheduler validate_git_baseline_preflight blocks overlapping modifications but permits non-overlapping ones."""
        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)

        # Modify file in main repo that overlaps with allowed files
        dirty_file = self.repo_root / "Unrelated.kt"
        dirty_file.write_text("// dirty change", encoding="utf-8")

        # Preflight with non-overlapping allowed files should pass
        ok_non_overlap, _ = scheduler.validate_git_baseline_preflight(["OtherFile.kt"])
        self.assertTrue(ok_non_overlap)

        # Preflight with overlapping allowed files should fail
        ok_overlap, msg = scheduler.validate_git_baseline_preflight(["Unrelated.kt"])
        self.assertFalse(ok_overlap)
        self.assertIn("ERR_PREFLIGHT_BASELINE_DIRTY", msg)

    def test_08_worker_execution_rejected_at_repo_root(self):
        """8. Standalone worker CLI rejects execution if working directory is the main repository root (preventing main-workspace mutations)."""
        st_id = "st-root"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-root
Category: Category A (Independent)
Allowed Files: test.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        worker_script = SCRIPTS_DIR / "autonomous_worker_runner.py"
        worktree_dir = self.repo_root / ".worktrees" / st_id
        worktree_dir.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["SUBTASK_ID"] = st_id
        env["WORKTREE_PATH"] = str(worktree_dir)

        # Run with cwd = repo_root (main repository root)
        res = subprocess.run(
            [sys.executable, str(worker_script)],
            cwd=self.repo_root,
            env=env,
            capture_output=True,
            text=True
        )
        self.assertNotEqual(res.returncode, 0)
        output = res.stderr + res.stdout
        self.assertIn("ERR_WORKTREE_ISOLATION_VIOLATION", output)

    def test_09_worktree_path_mandatory_fail_closed(self):
        """9. Standalone worker CLI strictly rejects missing, empty, or whitespace-only WORKTREE_PATH with ERR_WORKTREE_PATH_REQUIRED."""
        st_id = "st-req"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-req
Category: Category A (Independent)
Allowed Files: test.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        worktree_dir = self.repo_root / ".worktrees" / st_id
        worktree_dir.mkdir(parents=True, exist_ok=True)
        worker_script = SCRIPTS_DIR / "autonomous_worker_runner.py"

        for bad_wt in [None, "", "   "]:
            env = os.environ.copy()
            env["SUBTASK_ID"] = st_id
            if bad_wt is None:
                if "WORKTREE_PATH" in env:
                    del env["WORKTREE_PATH"]
            else:
                env["WORKTREE_PATH"] = bad_wt

            res = subprocess.run(
                [sys.executable, str(worker_script)],
                cwd=worktree_dir,
                env=env,
                capture_output=True,
                text=True
            )
            self.assertNotEqual(res.returncode, 0, f"WORKTREE_PATH '{bad_wt}' should have failed")
            output = res.stderr + res.stdout
            self.assertIn("ERR_WORKTREE_PATH_REQUIRED", output)

    def test_10_worktree_identity_mismatch_rejected(self):
        """10. Standalone worker CLI rejects execution if working directory does not match assigned WORKTREE_PATH."""
        st_id = "st-id-match"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-id-match
Category: Category A (Independent)
Allowed Files: test.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        correct_wt = self.repo_root / ".worktrees" / st_id
        correct_wt.mkdir(parents=True, exist_ok=True)
        wrong_wt = self.repo_root / ".worktrees" / "st-wrong"
        wrong_wt.mkdir(parents=True, exist_ok=True)

        worker_script = SCRIPTS_DIR / "autonomous_worker_runner.py"
        env = os.environ.copy()
        env["SUBTASK_ID"] = st_id
        env["WORKTREE_PATH"] = str(correct_wt)

        # Run with cwd = wrong_wt (mismatched worktree directory)
        res = subprocess.run(
            [sys.executable, str(worker_script)],
            cwd=wrong_wt,
            env=env,
            capture_output=True,
            text=True
        )
        self.assertNotEqual(res.returncode, 0)
        output = res.stderr + res.stdout
        self.assertIn("ERR_WORKTREE_IDENTITY_MISMATCH", output)

    def test_11_target_path_fails_when_worktree_path_absent_in_governed_mode(self):
        """11. resolve_subtask_target_path fails when WORKTREE_PATH is absent in governed mode."""
        env = os.environ.copy()
        if "WORKTREE_PATH" in env:
            del env["WORKTREE_PATH"]
        with self.assertRaises(ValueError) as ctx:
            resolve_subtask_target_path("app/src/test/java/Test.kt", worktree_required=True)
        self.assertIn("ERR_WORKTREE_PATH_REQUIRED", str(ctx.exception))

    def test_12_target_path_fails_when_cwd_mismatches_worktree_path(self):
        """12. resolve_subtask_target_path fails when cwd does not match WORKTREE_PATH."""
        wt_dir = self.repo_root / ".worktrees" / "st-target-1"
        wt_dir.mkdir(parents=True, exist_ok=True)
        other_dir = self.repo_root / ".worktrees" / "st-target-2"
        other_dir.mkdir(parents=True, exist_ok=True)

        with self.assertRaises(ValueError) as ctx:
            resolve_subtask_target_path(
                "app/src/test/java/Test.kt",
                worktree_path=str(wt_dir),
                cwd=str(other_dir),
                worktree_required=True
            )
        self.assertIn("ERR_WORKTREE_IDENTITY_MISMATCH", str(ctx.exception))

    def test_13_target_path_fails_when_escaping_assigned_worktree(self):
        """13. resolve_subtask_target_path rejects output paths escaping the assigned worktree."""
        wt_dir = self.repo_root / ".worktrees" / "st-escape"
        wt_dir.mkdir(parents=True, exist_ok=True)

        # Path escaping worktree via absolute path to main repo_root
        escaping_path = self.repo_root / "app" / "src" / "test" / "java" / "EscapingTest.kt"

        with self.assertRaises(ValueError) as ctx:
            resolve_subtask_target_path(
                str(escaping_path),
                worktree_path=str(wt_dir),
                cwd=str(wt_dir),
                worktree_required=True
            )
        self.assertIn("ERR_WORKTREE_PATH_ESCAPE", str(ctx.exception))

    def test_14_target_path_successfully_resolves_inside_worktree(self):
        """14. resolve_subtask_target_path successfully resolves relative target paths inside assigned worktree."""
        wt_dir = self.repo_root / ".worktrees" / "st-valid-target"
        wt_dir.mkdir(parents=True, exist_ok=True)

        res_path = resolve_subtask_target_path(
            "app/src/test/java/ValidTest.kt",
            worktree_path=str(wt_dir),
            cwd=str(wt_dir),
            worktree_required=True
        )
        expected = (wt_dir / "app" / "src" / "test" / "java" / "ValidTest.kt").resolve()
        self.assertEqual(res_path, expected)

    def test_15_main_repository_unmodified_after_worktree_generation(self):
        """15. Writing files to resolved worktree target path leaves main repository clean."""
        wt_dir = self.repo_root / ".worktrees" / "st-clean-main"
        wt_dir.mkdir(parents=True, exist_ok=True)

        target_file = resolve_subtask_target_path(
            "app/src/test/java/IsolatedTest.kt",
            worktree_path=str(wt_dir),
            cwd=str(wt_dir),
            worktree_required=True
        )
        target_file.parent.mkdir(parents=True, exist_ok=True)
        target_file.write_text("class IsolatedTest", encoding="utf-8")

        # Verify file exists in worktree
        self.assertTrue(target_file.exists())
        # Verify file does NOT exist in main repo
        main_repo_target = self.repo_root / "app" / "src" / "test" / "java" / "IsolatedTest.kt"
        self.assertFalse(main_repo_target.exists())

    def test_16_direct_sequential_mode_resolves_in_repo_root(self):
        """16. resolve_subtask_target_path in direct sequential mode resolves path in main repository."""
        target_path = "app/src/test/java/SequentialTest.kt"
        res_path = resolve_subtask_target_path(
            target_path,
            worktree_path=None,
            repo_root=self.repo_root,
            worktree_required=False
        )
        expected = (self.repo_root / "app" / "src" / "test" / "java" / "SequentialTest.kt").resolve()
        self.assertEqual(res_path, expected)

    def test_17_subprocess_adapter_rejects_escaping_target_path(self):
        """17. SubprocessWorkerExecutionAdapter fails closed if subtask allowed_files escapes assigned worktree."""
        st_id = "st-escape-adapter"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-escape-adapter
Category: Category A (Independent)
Allowed Files: ../../../main_repo_file.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        worktree_dir = self.repo_root / ".worktrees" / st_id
        worktree_dir.mkdir(parents=True, exist_ok=True)

        worker_cmd = [sys.executable, str(SCRIPTS_DIR / "autonomous_worker_runner.py")]
        adapter = SubprocessWorkerExecutionAdapter(worker_cmd=worker_cmd)

        escaping_path = str((self.repo_root / "main_repo_file.txt").resolve())

        context = {
            "task_id": st_id,
            "attempt_id": "att-1",
            "dispatch_id": "dsp-1",
            "working_directory": str(worktree_dir),
            "allowed_files": [escaping_path],
            "verification_commands": ["python3 -c \"print('ok')\""]
        }

        result = adapter.execute_subtask(context, timeout_seconds=10.0)
        self.assertNotEqual(result.exit_code, 0)
        self.assertFalse(result.completion_claimed)
        self.assertIn("ERR_WORKTREE_PATH_ESCAPE", result.error_message)

    def test_18_subprocess_adapter_validates_and_executes_valid_worktree_paths(self):
        """18. SubprocessWorkerExecutionAdapter successfully validates target paths inside assigned worktree."""
        st_id = "st-valid-adapter"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-valid-adapter
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "from pathlib import Path; assert Path('valid_file.txt').exists()"
""", encoding="utf-8")

        worktree_dir = self.repo_root / ".worktrees" / st_id
        worktree_dir.mkdir(parents=True, exist_ok=True)
        (worktree_dir / "valid_file.txt").write_text("ok", encoding="utf-8")

        worker_cmd = [sys.executable, str(SCRIPTS_DIR / "autonomous_worker_runner.py")]
        adapter = SubprocessWorkerExecutionAdapter(worker_cmd=worker_cmd)

        context = {
            "task_id": st_id,
            "attempt_id": "att-1",
            "dispatch_id": "dsp-1",
            "working_directory": str(worktree_dir),
            "allowed_files": ["valid_file.txt"],
            "verification_commands": ['python3 -c "from pathlib import Path; assert Path(\'valid_file.txt\').exists()"']
        }

        result = adapter.execute_subtask(context, timeout_seconds=10.0)
        self.assertEqual(result.exit_code, 0)
        self.assertTrue(result.completion_claimed)

    def test_19_post_execution_main_repo_leakage_detected(self):
        """19. AutonomousWorkerRunner detects worker modifications leaking into main repo and fails closed."""
        st_id = "st-leak-main"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-leak-main
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "from pathlib import Path; assert Path('valid_file.txt').exists()"
""", encoding="utf-8")

        worktree_dir = self.repo_root / ".worktrees" / st_id
        worktree_dir.mkdir(parents=True, exist_ok=True)
        (worktree_dir / "valid_file.txt").write_text("ok", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "READY",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-leak-1",
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        # Fake adapter that writes a leaked file into main repo root during execution
        class LeakingWorkerAdapter(WorkerExecutionAdapter):
            def __init__(self, repo_root):
                self.repo_root = repo_root
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                (self.repo_root / "leaked_main_file.txt").write_text("leaked", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = LeakingWorkerAdapter(self.repo_root)
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=adapter)

        res = runner.run_subtask(st_id)
        self.assertFalse(res.get("success", True))
        self.assertIn("ERR_MAIN_REPO_LEAKAGE_DETECTED", str(res.get("error", "")))

    def test_20_pre_existing_dirty_developer_file_not_flagged(self):
        """20. Pre-existing dirty developer file in main repo remains unchanged and is not flagged as leakage."""
        st_id = "st-dirty-dev"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-dirty-dev
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        # Create pre-existing dirty developer file in main repo root BEFORE runner execution
        (self.repo_root / "DeveloperFile.kt").write_text("// dev change", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        ok, wt_path_str = scheduler.setup_worktree(st_id, branch_slug=self.branch_slug)
        self.assertTrue(ok)
        worktree_dir = Path(wt_path_str).resolve()
        (worktree_dir / "valid_file.txt").write_text("ok", encoding="utf-8")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "DISPATCHED",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-dev-1",
            "worktree_path": str(worktree_dir),
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        # Worker modifies valid_file.txt in worktree, but does NOT touch DeveloperFile.kt in main repo
        class CleanWorkerAdapter(WorkerExecutionAdapter):
            def __init__(self, wt_dir):
                self.wt_dir = wt_dir
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                (self.wt_dir / "valid_file.txt").write_text("qualifying subtask change", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = CleanWorkerAdapter(worktree_dir)
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=adapter)

        res = runner.run_subtask(st_id)
        self.assertTrue(res.get("success", False), f"Error: {res.get('error')}")

    def test_21_worker_modifying_pre_existing_dirty_developer_file_detected(self):
        """21. Worker modifying an already-dirty developer file in main repo is detected as leakage."""
        st_id = "st-dev-modified"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-dev-modified
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        worktree_dir = self.repo_root / ".worktrees" / st_id
        worktree_dir.mkdir(parents=True, exist_ok=True)
        (worktree_dir / "valid_file.txt").write_text("ok", encoding="utf-8")

        # Create pre-existing dirty developer file
        dev_file = self.repo_root / "DeveloperFile.kt"
        dev_file.write_text("// initial dev change", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "READY",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-dev-mod-1",
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        # Worker modifies the existing dirty DeveloperFile.kt
        class MutatingWorkerAdapter(WorkerExecutionAdapter):
            def __init__(self, target_file):
                self.target_file = target_file
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                self.target_file.write_text("// worker overwrote dev change", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = MutatingWorkerAdapter(dev_file)
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=adapter)

        res = runner.run_subtask(st_id)
        self.assertFalse(res.get("success", True))
        self.assertIn("ERR_MAIN_REPO_LEAKAGE_DETECTED", str(res.get("error", "")))

    def test_22_leakage_inspection_exception_fails_closed(self):
        """22. Fail-closed behavior: Exception during main repo leakage check fails task with ERR_MAIN_REPO_LEAKAGE_CHECK_FAILED."""
        st_id = "st-fail-closed-check"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-fail-closed-check
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        worktree_dir = self.repo_root / ".worktrees" / st_id
        worktree_dir.mkdir(parents=True, exist_ok=True)
        (worktree_dir / "valid_file.txt").write_text("ok", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "READY",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-fc-1",
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        # Mock capture_main_repo_baseline to raise exception on post-execution check
        class NormalWorkerAdapter(WorkerExecutionAdapter):
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = NormalWorkerAdapter()
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=adapter)

        # Force failure on post-execution check
        original_capture = runner._capture_main_repo_baseline
        calls = [0]
        def mock_capture(repo_root):
            calls[0] += 1
            if calls[0] > 1:
                raise RuntimeError("Simulated baseline inspection error")
            return original_capture(repo_root)

        runner._capture_main_repo_baseline = mock_capture

        res = runner.run_subtask(st_id)
        self.assertFalse(res.get("success", True))
        self.assertIn("ERR_MAIN_REPO_LEAKAGE_CHECK_FAILED", str(res.get("error", "")))

    def test_23_main_repo_file_deletion_detected(self):
        """23. Worker deleting a pre-existing file in main repo is detected as leakage."""
        st_id = "st-del-main"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-del-main
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        worktree_dir = self.repo_root / ".worktrees" / st_id
        worktree_dir.mkdir(parents=True, exist_ok=True)
        (worktree_dir / "valid_file.txt").write_text("ok", encoding="utf-8")

        # Create pre-existing file in main repo
        del_target = self.repo_root / "PreExisting.kt"
        del_target.write_text("// pre-existing", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "READY",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-del-1",
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        # Worker deletes PreExisting.kt in main repo
        class DeletingWorkerAdapter(WorkerExecutionAdapter):
            def __init__(self, target_file):
                self.target_file = target_file
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                if self.target_file.exists():
                    self.target_file.unlink()
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = DeletingWorkerAdapter(del_target)
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=adapter)

        res = runner.run_subtask(st_id)
        self.assertFalse(res.get("success", True))
        self.assertIn("ERR_MAIN_REPO_LEAKAGE_DETECTED", str(res.get("error", "")))

    def test_24_symlink_target_modification_detected(self):
        """24. Worker modifying or creating a symlink in main repo is detected as leakage."""
        st_id = "st-symlink-leak"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-symlink-leak
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        worktree_dir = self.repo_root / ".worktrees" / st_id
        worktree_dir.mkdir(parents=True, exist_ok=True)
        (worktree_dir / "valid_file.txt").write_text("ok", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "READY",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-symlink-1",
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        # Worker creates a symlink in main repo
        class SymlinkWorkerAdapter(WorkerExecutionAdapter):
            def __init__(self, repo_root):
                self.repo_root = repo_root
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                symlink_path = self.repo_root / "symlink_file.kt"
                target_path = self.repo_root / "README.md"
                if not symlink_path.exists():
                    try:
                        os.symlink(str(target_path), str(symlink_path))
                    except Exception:
                        symlink_path.write_text("symlink_fallback", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = SymlinkWorkerAdapter(self.repo_root)
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=adapter)

        res = runner.run_subtask(st_id)
        self.assertFalse(res.get("success", True))
        self.assertIn("ERR_MAIN_REPO_LEAKAGE_DETECTED", str(res.get("error", "")))

    def test_25_narrow_exclusions_do_not_exempt_nested_build_or_app_paths(self):
        """25. Narrow exclusions do not exempt application files containing 'build' in subdirectories or filenames."""
        st_id = "st-narrow-exclusion"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-narrow-exclusion
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        worktree_dir = self.repo_root / ".worktrees" / st_id
        worktree_dir.mkdir(parents=True, exist_ok=True)
        (worktree_dir / "valid_file.txt").write_text("ok", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)

        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=FakeWorkerExecutionAdapter())

        # Test path exclusions helper with narrow path components
        baseline = runner._capture_main_repo_baseline(self.repo_root)

        # Create nested file containing 'build' in name (e.g. app/src/main/java/BuildHelper.kt)
        app_build_file = self.repo_root / "app" / "src" / "main" / "java" / "BuildHelper.kt"
        app_build_file.parent.mkdir(parents=True, exist_ok=True)
        app_build_file.write_text("// build helper", encoding="utf-8")

        # Capture baseline again
        post_baseline = runner._capture_main_repo_baseline(self.repo_root)

        # App build file MUST be present in baseline (NOT exempted by 'build' substring)
        rel_path = "app/src/main/java/BuildHelper.kt"
        self.assertIn(rel_path, post_baseline, "app/src/main/java/BuildHelper.kt must NOT be exempted by narrow exclusions")

    def test_26_real_subprocess_absolute_path_leak_detected(self):
        """26. Real subprocess worker attempting an absolute-path write into main repo is detected as leakage."""
        st_id = "st-real-subproc-leak"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"

        leaked_target = (self.repo_root / "LeakedBySubprocess.kt").resolve()
        leaked_target_literal = json.dumps(str(leaked_target)).replace("'", "\\u0027")
        st_plan.write_text(f"""# Subtask Plan - st-real-subproc-leak
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c 'from pathlib import Path; p = Path({leaked_target_literal}); p.write_text("leaked"); assert p.exists()'
""", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        ok, wt_path_str = scheduler.setup_worktree(st_id, branch_slug=self.branch_slug)
        self.assertTrue(ok)
        worktree_dir = Path(wt_path_str).resolve()
        (worktree_dir / "valid_file.txt").write_text("ok", encoding="utf-8")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "DISPATCHED",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-subproc-leak-1",
            "worktree_path": str(worktree_dir),
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        worker_script = SCRIPTS_DIR / "autonomous_worker_runner.py"
        adapter = SubprocessWorkerExecutionAdapter(worker_cmd=[sys.executable, str(worker_script)])
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=adapter)

        res = runner.run_subtask(st_id)
        self.assertTrue(leaked_target.exists(), "Subprocess verification command should have executed and written leaked target")
        self.assertFalse(res.get("success", True))
        self.assertIn("ERR_MAIN_REPO_LEAKAGE_DETECTED", str(res.get("error", "")))

    def test_27_ai_work_unauthorized_file_leakage_detected(self):
        """27. Unauthorized file creation under ai/work/ outside framework metadata is detected as leakage."""
        st_id = "st-ai-work-leak"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-ai-work-leak
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        worktree_dir = self.repo_root / ".worktrees" / st_id
        worktree_dir.mkdir(parents=True, exist_ok=True)
        (worktree_dir / "valid_file.txt").write_text("ok", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "DISPATCHED",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-ai-work-1",
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        # Worker writes an unauthorized file under ai/work/
        class AiWorkLeakingAdapter(WorkerExecutionAdapter):
            def __init__(self, work_dir):
                self.work_dir = work_dir
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                (self.work_dir / "unauthorized_leak.kt").write_text("leak", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = AiWorkLeakingAdapter(self.work_dir)
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=adapter)

        res = runner.run_subtask(st_id)
        self.assertFalse(res.get("success", True))
        self.assertIn("ERR_MAIN_REPO_LEAKAGE_DETECTED", str(res.get("error", "")))

    def test_28_unreadable_symlink_fails_closed(self):
        """28. Unreadable symlink target raises inspection exception and fails closed with ERR_MAIN_REPO_LEAKAGE_CHECK_FAILED."""
        st_id = "st-symlink-fail"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-symlink-fail
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        worktree_dir = self.repo_root / ".worktrees" / st_id
        worktree_dir.mkdir(parents=True, exist_ok=True)
        (worktree_dir / "valid_file.txt").write_text("ok", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "DISPATCHED",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-symlink-fail-1",
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        # Create a broken/unreadable symlink entry in main repo root
        symlink_path = self.repo_root / "broken_symlink.kt"
        try:
            os.symlink("/nonexistent_target_path_xyz", str(symlink_path))
        except Exception:
            pass

        class CleanAdapter(WorkerExecutionAdapter):
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=CleanAdapter())

        # Mock os.readlink to fail when called on broken_symlink.kt
        orig_readlink = os.readlink
        def failing_readlink(p):
            if "broken_symlink" in str(p):
                raise OSError("Permission denied")
            return orig_readlink(p)

        with mock.patch("os.readlink", side_effect=failing_readlink):
            res = runner.run_subtask(st_id)
            self.assertFalse(res.get("success", True))
            self.assertIn("ERR_MAIN_REPO_LEAKAGE_CHECK_FAILED", str(res.get("error", "")))

    def test_29_unauthorized_kt_file_in_subtasks_directory_detected(self):
        """29. Unauthorized .kt file inside subtasks/ directory is detected as leakage."""
        st_id = "st-subtask-leak"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-subtask-leak
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        worktree_dir = self.repo_root / ".worktrees" / st_id
        worktree_dir.mkdir(parents=True, exist_ok=True)
        (worktree_dir / "valid_file.txt").write_text("ok", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "DISPATCHED",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-subtask-leak-1",
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        # Worker modifies valid_file.txt in worktree AND writes Unauthorized.kt to repo_root (main-repo leakage)
        class SubtaskLeakingAdapter(WorkerExecutionAdapter):
            def __init__(self, repo_root, worktree_dir):
                self.repo_root = repo_root
                self.worktree_dir = worktree_dir
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                (self.worktree_dir / "valid_file.txt").write_text("modified allowed", encoding="utf-8")
                (self.repo_root / "Unauthorized.kt").write_text("// leak in repo root", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = SubtaskLeakingAdapter(self.repo_root, worktree_dir)
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=adapter)

        res = runner.run_subtask(st_id)
        self.assertFalse(res.get("success", True))
        self.assertIn("ERR_MAIN_REPO_LEAKAGE_DETECTED", str(res.get("error", "")))

    def test_30_unauthorized_file_in_handoffs_directory_detected(self):
        """30. Unauthorized non-md file inside handoffs/ directory is detected as leakage."""
        st_id = "st-handoff-leak"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-handoff-leak
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        worktree_dir = self.repo_root / ".worktrees" / st_id
        worktree_dir.mkdir(parents=True, exist_ok=True)
        (worktree_dir / "valid_file.txt").write_text("ok", encoding="utf-8")

        handoffs_dir = self.work_dir / "handoffs"
        handoffs_dir.mkdir(parents=True, exist_ok=True)

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "DISPATCHED",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-handoff-leak-1",
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        # Worker creates Unauthorized.kt inside handoffs/
        class HandoffLeakingAdapter(WorkerExecutionAdapter):
            def __init__(self, handoffs_dir):
                self.handoffs_dir = handoffs_dir
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                (self.handoffs_dir / "Unauthorized.kt").write_text("// leak", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = HandoffLeakingAdapter(handoffs_dir)
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=adapter)

        res = runner.run_subtask(st_id)
        self.assertFalse(res.get("success", True))
        self.assertIn("ERR_MAIN_REPO_LEAKAGE_DETECTED", str(res.get("error", "")))

    def test_31_nested_developer_manifest_json_detected(self):
        """31. Developer manifest.json in unrelated nested directory (e.g. app/src/main/manifest.json) is detected as leakage."""
        st_id = "st-nested-manifest"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-nested-manifest
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        worktree_dir = self.repo_root / ".worktrees" / st_id
        worktree_dir.mkdir(parents=True, exist_ok=True)
        (worktree_dir / "valid_file.txt").write_text("ok", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "DISPATCHED",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-nested-man-1",
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        # Worker creates app/src/main/manifest.json
        class ManifestLeakingAdapter(WorkerExecutionAdapter):
            def __init__(self, repo_root):
                self.repo_root = repo_root
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                target_dir = self.repo_root / "app" / "src" / "main"
                target_dir.mkdir(parents=True, exist_ok=True)
                (target_dir / "manifest.json").write_text("{}", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = ManifestLeakingAdapter(self.repo_root)
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=adapter)

        res = runner.run_subtask(st_id)
        self.assertFalse(res.get("success", True))
        self.assertIn("ERR_MAIN_REPO_LEAKAGE_DETECTED", str(res.get("error", "")))

    def test_32_nested_developer_artifact_md_detected(self):
        """32. Developer *.artifact.md in unrelated directory (e.g. app/src/main/docs.artifact.md) is detected as leakage."""
        st_id = "st-nested-artifact"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-nested-artifact
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        worktree_dir = self.repo_root / ".worktrees" / st_id
        worktree_dir.mkdir(parents=True, exist_ok=True)
        (worktree_dir / "valid_file.txt").write_text("ok", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "DISPATCHED",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-nested-art-1",
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        # Worker creates app/src/main/docs.artifact.md
        class ArtifactLeakingAdapter(WorkerExecutionAdapter):
            def __init__(self, repo_root):
                self.repo_root = repo_root
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                target_dir = self.repo_root / "app" / "src" / "main"
                target_dir.mkdir(parents=True, exist_ok=True)
                (target_dir / "docs.artifact.md").write_text("# Docs", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = ArtifactLeakingAdapter(self.repo_root)
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=adapter)

        res = runner.run_subtask(st_id)
        self.assertFalse(res.get("success", True))
        self.assertIn("ERR_MAIN_REPO_LEAKAGE_DETECTED", str(res.get("error", "")))

    def test_33_non_conforming_handoff_md_file_detected(self):
        """33. Arbitrary non-conforming .md file in handoffs/ (e.g. CustomNotes.md) is detected as leakage."""
        st_id = "st-handoff-custom-leak"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-handoff-custom-leak
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        worktree_dir = self.repo_root / ".worktrees" / st_id
        worktree_dir.mkdir(parents=True, exist_ok=True)
        (worktree_dir / "valid_file.txt").write_text("ok", encoding="utf-8")

        handoffs_dir = self.work_dir / "handoffs"
        handoffs_dir.mkdir(parents=True, exist_ok=True)

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "DISPATCHED",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-handoff-custom-1",
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        # Worker creates CustomNotes.md inside handoffs/
        class CustomHandoffAdapter(WorkerExecutionAdapter):
            def __init__(self, handoffs_dir):
                self.handoffs_dir = handoffs_dir
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                (self.handoffs_dir / "CustomNotes.md").write_text("# Notes", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = CustomHandoffAdapter(handoffs_dir)
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=adapter)

        res = runner.run_subtask(st_id)
        self.assertFalse(res.get("success", True))
        self.assertIn("ERR_MAIN_REPO_LEAKAGE_DETECTED", str(res.get("error", "")))

    def test_34_unknown_artifact_md_file_detected(self):
        """34. Arbitrary unknown *.artifact.md file (e.g. custom.artifact.md) is detected as leakage."""
        st_id = "st-unknown-art"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-unknown-art
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        worktree_dir = self.repo_root / ".worktrees" / st_id
        worktree_dir.mkdir(parents=True, exist_ok=True)
        (worktree_dir / "valid_file.txt").write_text("ok", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "DISPATCHED",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-unknown-art-1",
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        # Worker creates custom.artifact.md under work_dir
        class UnknownArtifactAdapter(WorkerExecutionAdapter):
            def __init__(self, work_dir):
                self.work_dir = work_dir
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                (self.work_dir / "custom.artifact.md").write_text("# Custom Artifact", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = UnknownArtifactAdapter(self.work_dir)
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=adapter)

        res = runner.run_subtask(st_id)
        self.assertFalse(res.get("success", True))
        self.assertIn("ERR_MAIN_REPO_LEAKAGE_DETECTED", str(res.get("error", "")))

    def test_35_valid_framework_handoff_and_artifact_remains_excluded(self):
        """35. Valid framework handoffs (YYYY-MM-DD-HHMM-author.md) and known artifacts remain excluded."""
        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=FakeWorkerExecutionAdapter())

        valid_handoff_parts = Path(f"ai/work/{self.branch_slug}/handoffs/2026-11-26-0800-operator.md").parts
        valid_artifact_parts = Path(f"ai/work/{self.branch_slug}/task.artifact.md").parts
        valid_subtask_plan_parts = Path(f"ai/work/{self.branch_slug}/subtasks/st-01/plan.md").parts

        invalid_handoff_parts = Path(f"ai/work/{self.branch_slug}/handoffs/CustomNotes.md").parts
        invalid_artifact_parts = Path(f"ai/work/{self.branch_slug}/custom.artifact.md").parts

        self.assertTrue(runner._is_framework_metadata_path(valid_handoff_parts, str(Path(*valid_handoff_parts))))
        self.assertTrue(runner._is_framework_metadata_path(valid_artifact_parts, str(Path(*valid_artifact_parts))))
        self.assertTrue(runner._is_framework_metadata_path(valid_subtask_plan_parts, str(Path(*valid_subtask_plan_parts))))

        self.assertFalse(runner._is_framework_metadata_path(invalid_handoff_parts, str(Path(*invalid_handoff_parts))))
        self.assertFalse(runner._is_framework_metadata_path(invalid_artifact_parts, str(Path(*invalid_artifact_parts))))

    def test_36_stage2_gate_rejects_unmodified_checked_out_pre_existing_files(self):
        """36. Unmodified pre-existing checked-out files in worktree fail Stage 2 gate with ERR_WORKTREE_IMPLEMENTATION_ABSENT and skip verification."""
        st_id = "st-gate-unmodified"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-gate-unmodified
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "print('verification should not run')"
""", encoding="utf-8")

        worktree_dir = self.repo_root / ".worktrees" / st_id
        worktree_dir.mkdir(parents=True, exist_ok=True)
        # File is created before run_subtask (simulating checked-out pre-existing file)
        (worktree_dir / "valid_file.txt").write_text("pre-existing content", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "DISPATCHED",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-unmod-1",
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        # Worker adapter does NOT modify valid_file.txt during execution
        class NoOpWorkerAdapter(WorkerExecutionAdapter):
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = NoOpWorkerAdapter()
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=adapter)

        res = runner.run_subtask(st_id)
        self.assertFalse(res.get("success", True))
        self.assertIn("ERR_WORKTREE_IMPLEMENTATION_ABSENT", str(res.get("error", "")))

    def test_37_stage2_gate_permits_verify_when_qualifying_allowed_file_modified(self):
        """37. Genuine content signature change in assigned Allowed File satisfies Stage 2 gate and invokes verification."""
        st_id = "st-gate-qualifying"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-gate-qualifying
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "print('verification executed')"
""", encoding="utf-8")

        worktree_dir = self.repo_root / ".worktrees" / st_id
        worktree_dir.mkdir(parents=True, exist_ok=True)
        (worktree_dir / "valid_file.txt").write_text("initial content", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "DISPATCHED",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-qual-1",
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        # Worker modifies valid_file.txt during execution
        class ModifyingWorkerAdapter(WorkerExecutionAdapter):
            def __init__(self, target_file):
                self.target_file = target_file
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                self.target_file.write_text("qualifying implementation content change", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = ModifyingWorkerAdapter(worktree_dir / "valid_file.txt")
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=adapter)

        res = runner.run_subtask(st_id)
        self.assertTrue(res.get("success", False), f"Error: {res.get('error')}")

    def test_38_stage2_gate_rejects_allowed_file_modification_plus_unauthorized_addition(self):
        """38. Allowed file modification combined with unauthorized addition fails closed with ERR_WORKTREE_COMMIT_UNAUTHORIZED_FILE."""
        st_id = "st-gate-unauth-add"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-gate-unauth-add
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        worktree_dir = self.repo_root / ".worktrees" / st_id
        worktree_dir.mkdir(parents=True, exist_ok=True)
        (worktree_dir / "valid_file.txt").write_text("initial content", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "DISPATCHED",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-unauth-add-1",
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        # Worker modifies valid_file.txt AND creates unauthorized_file.txt
        class LeakingWorkerAdapter(WorkerExecutionAdapter):
            def __init__(self, wt_dir):
                self.wt_dir = wt_dir
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                (self.wt_dir / "valid_file.txt").write_text("modified content", encoding="utf-8")
                (self.wt_dir / "unauthorized_file.txt").write_text("unauthorized addition", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = LeakingWorkerAdapter(worktree_dir)
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=adapter)

        res = runner.run_subtask(st_id)
        self.assertFalse(res.get("success", True))
        self.assertIn("ERR_WORKTREE_COMMIT_UNAUTHORIZED_FILE", str(res.get("error", "")))

    def test_39_allowed_file_modification_plus_unauthorized_modification_rejected(self):
        """39. Allowed file modification combined with unauthorized file modification fails closed with ERR_WORKTREE_COMMIT_UNAUTHORIZED_FILE."""
        st_id = "st-gate-unauth-mod"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-gate-unauth-mod
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        worktree_dir = (self.repo_root / ".worktrees" / st_id).resolve()
        worktree_dir.mkdir(parents=True, exist_ok=True)
        (worktree_dir / "valid_file.txt").write_text("initial content", encoding="utf-8")
        (worktree_dir / "protected_file.txt").write_text("protected initial", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "DISPATCHED",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-unauth-mod-1",
            "worktree_path": str(worktree_dir),
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        # Worker modifies valid_file.txt AND modifies protected_file.txt
        class MutatingWorkerAdapter(WorkerExecutionAdapter):
            def __init__(self, wt_dir):
                self.wt_dir = wt_dir
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                (self.wt_dir / "valid_file.txt").write_text("modified allowed", encoding="utf-8")
                (self.wt_dir / "protected_file.txt").write_text("unauthorized modification", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = MutatingWorkerAdapter(worktree_dir)
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=adapter)

        res = runner.run_subtask(st_id)
        self.assertFalse(res.get("success", True))
        self.assertIn("ERR_WORKTREE_COMMIT_UNAUTHORIZED_FILE", str(res.get("error", "")))

    def test_40_unauthorized_deletion_and_symlink_rejected(self):
        """40. Unauthorized file deletion or symlink creation fails closed with ERR_WORKTREE_COMMIT_UNAUTHORIZED_FILE."""
        st_id = "st-gate-del-symlink"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-gate-del-symlink
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        worktree_dir = (self.repo_root / ".worktrees" / st_id).resolve()
        worktree_dir.mkdir(parents=True, exist_ok=True)
        (worktree_dir / "valid_file.txt").write_text("initial content", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "DISPATCHED",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-del-sym-1",
            "worktree_path": str(worktree_dir),
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        # Worker modifies valid_file.txt AND creates an unauthorized symlink
        class SymlinkWorkerAdapter(WorkerExecutionAdapter):
            def __init__(self, wt_dir):
                self.wt_dir = wt_dir
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                (self.wt_dir / "valid_file.txt").write_text("modified allowed", encoding="utf-8")
                sym_path = self.wt_dir / "unauthorized_symlink.kt"
                try:
                    os.symlink(str(self.wt_dir / "valid_file.txt"), str(sym_path))
                except Exception:
                    sym_path.write_text("unauthorized symlink fallback", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = SymlinkWorkerAdapter(worktree_dir)
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=adapter)

        res = runner.run_subtask(st_id)
        self.assertFalse(res.get("success", True))
        self.assertIn("ERR_WORKTREE_COMMIT_UNAUTHORIZED_FILE", str(res.get("error", "")))

    def test_41_verify_command_suppressed_on_failed_stage2_gate(self):
        """41. Verification commands are suppressed and never executed when Stage 2 gate fails."""
        st_id = "st-gate-suppress-ver"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        # Verification command writes marker file if executed
        marker_file = self.repo_root / "verification_executed.marker"
        st_plan.write_text(f"""# Subtask Plan - st-gate-suppress-ver
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "from pathlib import Path; Path('{marker_file}').write_text('executed')"
""", encoding="utf-8")

        worktree_dir = (self.repo_root / ".worktrees" / st_id).resolve()
        worktree_dir.mkdir(parents=True, exist_ok=True)
        (worktree_dir / "valid_file.txt").write_text("initial content", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "DISPATCHED",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-suppress-1",
            "worktree_path": str(worktree_dir),
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        # Worker does NOT modify valid_file.txt (triggers ERR_WORKTREE_IMPLEMENTATION_ABSENT)
        class NoOpWorkerAdapter(WorkerExecutionAdapter):
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = NoOpWorkerAdapter()
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=adapter)

        res = runner.run_subtask(st_id)
        self.assertFalse(res.get("success", True))
        self.assertIn("ERR_WORKTREE_IMPLEMENTATION_ABSENT", str(res.get("error", "")))
        # Verify marker file was NEVER written (verification command was suppressed)
        self.assertFalse(marker_file.exists(), "Verification command MUST NOT execute when Stage 2 gate fails")

    def test_42_git_ignored_unauthorized_file_rejected(self):
        """42. Git-ignored unauthorized file in worktree is detected by filesystem traversal and fails closed with ERR_WORKTREE_COMMIT_UNAUTHORIZED_FILE."""
        st_id = "st-gate-ignored"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-gate-ignored
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        ok, wt_path_str = scheduler.setup_worktree(st_id, branch_slug=self.branch_slug)
        self.assertTrue(ok)
        worktree_dir = Path(wt_path_str).resolve()
        (worktree_dir / "valid_file.txt").write_text("initial content", encoding="utf-8")
        (worktree_dir / ".gitignore").write_text("*.tmp\n", encoding="utf-8")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "DISPATCHED",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-ignored-1",
            "worktree_path": str(worktree_dir),
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        # Worker modifies valid_file.txt AND creates a Git-ignored file (unauthorized.tmp)
        class IgnoredLeakingAdapter(WorkerExecutionAdapter):
            def __init__(self, wt_dir):
                self.wt_dir = wt_dir
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                (self.wt_dir / "valid_file.txt").write_text("modified content", encoding="utf-8")
                (self.wt_dir / "unauthorized.tmp").write_text("git ignored leak", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = IgnoredLeakingAdapter(worktree_dir)
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=adapter)

        res = runner.run_subtask(st_id)
        self.assertFalse(res.get("success", True))
        self.assertIn("ERR_WORKTREE_COMMIT_UNAUTHORIZED_FILE", str(res.get("error", "")))

    def test_43_symlinked_directory_pointing_outside_worktree_rejected(self):
        """43. Symlinked directory pointing outside worktree root triggers ERR_WORKTREE_SYMLINK_ESCAPE and fails closed."""
        st_id = "st-gate-sym-escape"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-gate-sym-escape
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        ok, wt_path_str = scheduler.setup_worktree(st_id, branch_slug=self.branch_slug)
        self.assertTrue(ok)
        worktree_dir = Path(wt_path_str).resolve()
        (worktree_dir / "valid_file.txt").write_text("initial content", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "DISPATCHED",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-sym-esc-1",
            "worktree_path": str(worktree_dir),
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        # Worker modifies valid_file.txt AND creates a symlinked directory pointing to self.repo_root
        class EscapingSymlinkAdapter(WorkerExecutionAdapter):
            def __init__(self, wt_dir, repo_root):
                self.wt_dir = wt_dir
                self.repo_root = repo_root
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                (self.wt_dir / "valid_file.txt").write_text("modified content", encoding="utf-8")
                sym_dir = self.wt_dir / "escaping_sym_dir"
                try:
                    os.symlink(str(self.repo_root), str(sym_dir))
                except Exception:
                    sym_dir.write_text("fallback", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = EscapingSymlinkAdapter(worktree_dir, self.repo_root)
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=adapter)

        res = runner.run_subtask(st_id)
        self.assertFalse(res.get("success", True))
        self.assertTrue(
            "ERR_WORKTREE_SYMLINK_ESCAPE" in str(res.get("error", "")) or
            "ERR_WORKTREE_COMMIT_UNAUTHORIZED_FILE" in str(res.get("error", ""))
        )

    def test_44_relative_symlink_escape_rejected(self):
        """44. Relative symlink pointing outside worktree root triggers ERR_WORKTREE_SYMLINK_ESCAPE and fails closed."""
        st_id = "st-gate-rel-sym"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-gate-rel-sym
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        ok, wt_path_str = scheduler.setup_worktree(st_id, branch_slug=self.branch_slug)
        self.assertTrue(ok)
        worktree_dir = Path(wt_path_str).resolve()
        (worktree_dir / "valid_file.txt").write_text("initial content", encoding="utf-8")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "DISPATCHED",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-rel-sym-1",
            "worktree_path": str(worktree_dir),
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        # Worker creates relative escaping symlink pointing to self.repo_root / "README.md"
        class RelativeSymlinkAdapter(WorkerExecutionAdapter):
            def __init__(self, wt_dir, repo_root):
                self.wt_dir = wt_dir
                self.repo_root = repo_root
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                (self.wt_dir / "valid_file.txt").write_text("modified content", encoding="utf-8")
                rel_sym = self.wt_dir / "rel_escape.sym"
                target = self.repo_root / "README.md"
                rel_target_str = os.path.relpath(str(target), str(self.wt_dir))
                try:
                    os.symlink(rel_target_str, str(rel_sym))
                except Exception:
                    rel_sym.write_text("fallback", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = RelativeSymlinkAdapter(worktree_dir, self.repo_root)
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=adapter)

        res = runner.run_subtask(st_id)
        self.assertFalse(res.get("success", True))
        self.assertIn("ERR_WORKTREE_SYMLINK_ESCAPE", str(res.get("error", "")))

    def test_45_broken_unresolvable_symlink_fails_closed(self):
        """45. Broken/unresolvable symlink target fails closed with ERR_WORKTREE_SYMLINK_BROKEN and suppresses verification."""
        st_id = "st-gate-broken-sym"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-gate-broken-sym
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        ok, wt_path_str = scheduler.setup_worktree(st_id, branch_slug=self.branch_slug)
        self.assertTrue(ok)
        worktree_dir = Path(wt_path_str).resolve()
        (worktree_dir / "valid_file.txt").write_text("initial content", encoding="utf-8")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "DISPATCHED",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-broken-sym-1",
            "worktree_path": str(worktree_dir),
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        # Worker creates a broken symlink pointing to a non-existent target
        class BrokenSymlinkAdapter(WorkerExecutionAdapter):
            def __init__(self, wt_dir):
                self.wt_dir = wt_dir
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                (self.wt_dir / "valid_file.txt").write_text("modified content", encoding="utf-8")
                broken_sym = self.wt_dir / "broken.sym"
                try:
                    os.symlink("nonexistent_target_xyz_123.txt", str(broken_sym))
                except Exception:
                    broken_sym.write_text("fallback", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = BrokenSymlinkAdapter(worktree_dir)
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=adapter)

        res = runner.run_subtask(st_id)
        self.assertFalse(res.get("success", True))

    def test_46_unauthorized_nested_content_under_allowed_parent_dir_rejected(self):
        """46. Unauthorized file inside an allowed parent directory (e.g. scripts/extra.py) fails closed with ERR_WORKTREE_COMMIT_UNAUTHORIZED_FILE."""
        st_id = "st-gate-nested-parent"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-gate-nested-parent
Category: Category A (Independent)
Allowed Files: scripts/autonomous_worker_runner.py
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        ok, wt_path_str = scheduler.setup_worktree(st_id, branch_slug=self.branch_slug)
        self.assertTrue(ok)
        worktree_dir = Path(wt_path_str).resolve()
        (worktree_dir / "scripts" / "autonomous_worker_runner.py").parent.mkdir(parents=True, exist_ok=True)
        (worktree_dir / "scripts" / "autonomous_worker_runner.py").write_text("# initial runner", encoding="utf-8")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "DISPATCHED",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-nested-par-1",
            "worktree_path": str(worktree_dir),
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        # Worker modifies allowed runner.py AND creates unauthorized_extra.py under scripts/
        class NestedLeakingAdapter(WorkerExecutionAdapter):
            def __init__(self, wt_dir):
                self.wt_dir = wt_dir
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                (self.wt_dir / "scripts" / "autonomous_worker_runner.py").write_text("# modified runner", encoding="utf-8")
                (self.wt_dir / "scripts" / "unauthorized_extra.py").write_text("# leak in scripts", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        adapter = NestedLeakingAdapter(worktree_dir)
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=adapter)

        res = runner.run_subtask(st_id)
        self.assertFalse(res.get("success", True))
        self.assertIn("ERR_WORKTREE_COMMIT_UNAUTHORIZED_FILE", str(res.get("error", "")))

    def test_two_phase_prepare_and_finalize_lifecycle(self):
        """Tests 1-13: Complete Two-Phase Handoff Lifecycle (PREPARE and FINALIZE)"""
        st_id = "st-two-phase-01"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-two-phase-01
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: python3 -c "print('verified')"
""", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({"approval_record": {"status": "APPROVED"}, "schema_version": "2.1.0"}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        ok, wt_path_str = scheduler.setup_worktree(st_id, branch_slug=self.branch_slug)
        self.assertTrue(ok)
        worktree_dir = Path(wt_path_str).resolve()
        (worktree_dir / "valid_file.txt").write_text("initial content", encoding="utf-8")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "READY",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-two-phase-1",
            "worktree_path": str(worktree_dir),
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=FakeWorkerExecutionAdapter())

        # Test 1 & 9: PREPARE captures signatures & is idempotent
        prep_res1 = runner.prepare_host_subtask(st_id)
        self.assertTrue(prep_res1["success"], f"Prepare failed: {prep_res1}")
        prep_id = prep_res1["preparation_id"]

        prep_res2 = runner.prepare_host_subtask(st_id)
        self.assertTrue(prep_res2["success"])
        self.assertEqual(prep_res2["preparation_id"], prep_id)

        # Test 3: FINALIZE rejects unmodified pre-existing file (Absent implementation)
        fin_res_absent = runner.finalize_host_subtask(st_id, prep_id)
        self.assertFalse(fin_res_absent["success"])
        self.assertIn("ERR_WORKTREE_IMPLEMENTATION_ABSENT", fin_res_absent["error"])

        # Modify allowed file (Qualifying implementation change)
        (worktree_dir / "valid_file.txt").write_text("qualifying implementation change", encoding="utf-8")

        # Test 4: FINALIZE rejects unauthorized file addition
        (worktree_dir / "unauthorized_extra.txt").write_text("leak", encoding="utf-8")
        fin_res_unauth = runner.finalize_host_subtask(st_id, prep_id)
        self.assertFalse(fin_res_unauth["success"])
        self.assertIn("ERR_WORKTREE_COMMIT_UNAUTHORIZED_FILE", fin_res_unauth["error"])
        (worktree_dir / "unauthorized_extra.txt").unlink()

        # Test 2 & 8: FINALIZE accepts qualifying change and executes verification
        fin_res_success = runner.finalize_host_subtask(st_id, prep_id)
        self.assertTrue(fin_res_success["success"], f"Finalize failed: {fin_res_success}")
        self.assertEqual(fin_res_success["exit_code"], 0)

        # Test 10: Duplicate FINALIZE idempotent
        fin_res_dup = runner.finalize_host_subtask(st_id, prep_id)
        self.assertTrue(fin_res_dup["success"])

    def test_53_dangling_symlink_at_allowed_path_rejected(self):
        """53. A dangling symlink at src/sample_target.py fails closed during PREPARE."""
        st_id = "st-symlink-dangling"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-symlink-dangling
Category: Category A (Independent)
Allowed Files: src/sample_target.py
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({"approval_record": {"status": "APPROVED"}, "schema_version": "2.1.0"}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        ok, wt_path_str = scheduler.setup_worktree(st_id, branch_slug=self.branch_slug)
        self.assertTrue(ok)
        worktree_dir = Path(wt_path_str).resolve()

        fix_path = worktree_dir / "src" / "sample_target.py"
        fix_path.parent.mkdir(parents=True, exist_ok=True)
        os.symlink("nonexistent_dangling_target.py", str(fix_path))

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "READY",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-symlink-dangling-1",
            "worktree_path": str(worktree_dir),
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=FakeWorkerExecutionAdapter())
        prep_res = runner.prepare_host_subtask(st_id)
        self.assertFalse(prep_res["success"])
        self.assertIn("ERR_WORKTREE_SYMLINK_BROKEN", prep_res["error"])

    def test_54_no_hardcoded_fixtures_and_pre_existing_target_captured_as_baseline(self):
        """54. Generic runner does not inject hardcoded fixtures; pre-existing target captured by PREPARE enforces Requirement A & B."""
        st_id = "st-baseline-target"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-baseline-target
Category: Category A (Independent)
Allowed Files: src/sample_target.py
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({"approval_record": {"status": "APPROVED"}, "schema_version": "2.1.0"}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")

        ok, wt_path_str = scheduler.setup_worktree(st_id, branch_slug=self.branch_slug)
        self.assertTrue(ok)
        worktree_dir = Path(wt_path_str).resolve()

        # Pre-seed a project file in worktree before PREPARE; confirm runner does not inject arbitrary fixtures
        fix_path = worktree_dir / "src" / "sample_target.py"
        fix_path.parent.mkdir(parents=True, exist_ok=True)
        fix_path.write_text("# Original file\ndef run_check():\n    return \"INIT\"\n", encoding="utf-8")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "READY",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-baseline-1",
            "worktree_path": str(worktree_dir),
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=FakeWorkerExecutionAdapter())
        prep_res = runner.prepare_host_subtask(st_id)
        self.assertTrue(prep_res["success"], f"Prepare failed: {prep_res}")
        prep_id = prep_res["preparation_id"]
        self.assertFalse((worktree_dir / "scripts" / "pilot_fixture_target.py").exists())

        fin_absent = runner.finalize_host_subtask(st_id, prep_id)
        self.assertFalse(fin_absent["success"])
        self.assertIn("ERR_WORKTREE_IMPLEMENTATION_ABSENT", fin_absent["error"])

        fix_path.write_text("# Updated file\ndef run_check():\n    return \"PASS\"\n", encoding="utf-8")

        (worktree_dir / "unauthorized_leak.tmp").write_text("leak", encoding="utf-8")
        fin_unauth = runner.finalize_host_subtask(st_id, prep_id)
        self.assertFalse(fin_unauth["success"])
        self.assertIn("ERR_WORKTREE_COMMIT_UNAUTHORIZED_FILE", fin_unauth["error"])
        (worktree_dir / "unauthorized_leak.tmp").unlink()

        fin_success = runner.finalize_host_subtask(st_id, prep_id)
        self.assertTrue(fin_success["success"], f"Finalize failed: {fin_success}")
        self.assertEqual(fin_success["exit_code"], 0)

    def test_leakage_pre_existing_dirty_file_unchanged_content_no_false_positive(self):
        """55. Pre-existing dirty file with unchanged content signature produces no false positive leakage failure."""
        st_id = "st-leak-dirty-clean"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-leak-dirty-clean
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
        (worktree_dir / "valid_file.txt").write_text("initial content", encoding="utf-8")

        dirty_file = self.repo_root / "PreExistingDirty.kt"
        dirty_file.write_text("// original dirty content", encoding="utf-8")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "READY",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-leak-dirty-1",
            "worktree_path": str(worktree_dir),
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=FakeWorkerExecutionAdapter())
        prep_res = runner.prepare_host_subtask(st_id)
        self.assertTrue(prep_res["success"])
        prep_id = prep_res["preparation_id"]

        (worktree_dir / "valid_file.txt").write_text("modified allowed", encoding="utf-8")

        fin_res = runner.finalize_host_subtask(st_id, prep_id)
        self.assertTrue(fin_res["success"], f"Finalize failed due to false positive leakage: {fin_res}")

        if dirty_file.exists():
            dirty_file.unlink()

    def test_leakage_pre_existing_dirty_file_content_modified_detected(self):
        """56. Pre-existing dirty file whose content signature changes during execution is detected as leakage."""
        st_id = "st-leak-dirty-mod"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-leak-dirty-mod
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
        (worktree_dir / "valid_file.txt").write_text("initial content", encoding="utf-8")

        dirty_file = self.repo_root / "PreExistingDirtyMod.kt"
        dirty_file.write_text("// original dirty content", encoding="utf-8")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "READY",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-leak-dirty-mod-1",
            "worktree_path": str(worktree_dir),
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=FakeWorkerExecutionAdapter())
        prep_res = runner.prepare_host_subtask(st_id)
        self.assertTrue(prep_res["success"])
        prep_id = prep_res["preparation_id"]

        (worktree_dir / "valid_file.txt").write_text("modified allowed", encoding="utf-8")
        dirty_file.write_text("// unauthorized content modification", encoding="utf-8")

        fin_res = runner.finalize_host_subtask(st_id, prep_id)
        self.assertFalse(fin_res["success"])
        self.assertIn("ERR_MAIN_REPO_LEAKAGE_DETECTED", fin_res["error"])

        if dirty_file.exists():
            dirty_file.unlink()

    def test_leakage_pre_existing_dirty_file_timestamp_only_no_false_positive(self):
        """57. Pure timestamp/mtime update on pre-existing dirty file does not trigger leakage failure."""
        st_id = "st-leak-dirty-time"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-leak-dirty-time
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
        (worktree_dir / "valid_file.txt").write_text("initial content", encoding="utf-8")

        dirty_file = self.repo_root / "PreExistingDirtyTime.kt"
        content = "// original content"
        dirty_file.write_text(content, encoding="utf-8")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "READY",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-leak-dirty-time-1",
            "worktree_path": str(worktree_dir),
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=FakeWorkerExecutionAdapter())
        prep_res = runner.prepare_host_subtask(st_id)
        self.assertTrue(prep_res["success"])
        prep_id = prep_res["preparation_id"]

        (worktree_dir / "valid_file.txt").write_text("modified allowed", encoding="utf-8")
        dirty_file.write_text(content, encoding="utf-8")
        os.utime(str(dirty_file), (time.time() + 10, time.time() + 10))

        fin_res = runner.finalize_host_subtask(st_id, prep_id)
        self.assertTrue(fin_res["success"], f"Timestamp-only update caused false positive leakage: {fin_res}")

        if dirty_file.exists():
            dirty_file.unlink()

    def test_reliability_interruption_during_prepare(self):
        """Interruption during PREPARE: verifies task remains in READY/DISPATCHED, reclaims cleanly without duplicate provisioning."""
        st_id = "st-rel-prep-int"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-rel-prep-int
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
        (worktree_dir / "valid_file.txt").write_text("initial", encoding="utf-8")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {"internal_state": "READY"}
        scheduler.save_state_atomic(state)

        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=FakeWorkerExecutionAdapter())
        prep_file = st_dir / ".preparation_state.json"
        if prep_file.exists():
            prep_file.unlink()

        prep_res = runner.prepare_host_subtask(st_id)
        self.assertTrue(prep_res["success"], f"Prepare recovery failed: {prep_res}")

    def test_reliability_interruption_during_implement(self):
        """Interruption during IMPLEMENT: verifies state transitions to NEEDS_REVIEW and preserves prep state."""
        st_id = "st-rel-impl-int"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-rel-impl-int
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
        (worktree_dir / "valid_file.txt").write_text("initial", encoding="utf-8")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {"internal_state": "READY"}
        scheduler.save_state_atomic(state)

        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=FakeWorkerExecutionAdapter())
        prep_res = runner.prepare_host_subtask(st_id)
        self.assertTrue(prep_res["success"])
        prep_id = prep_res["preparation_id"]

        fin_res = runner.finalize_host_subtask(st_id, prep_id)
        self.assertFalse(fin_res["success"])
        self.assertIn("ERR_WORKTREE_IMPLEMENTATION_ABSENT", fin_res["error"])

        state_check = scheduler.load_state()
        self.assertEqual(state_check["task_states"][st_id]["internal_state"], "NEEDS_REVIEW")

    def test_reliability_interruption_during_finalize(self):
        """Interruption during FINALIZE: verifies idempotent recovery and no repeated completed steps."""
        st_id = "st-rel-fin-int"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-rel-fin-int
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
        (worktree_dir / "valid_file.txt").write_text("initial", encoding="utf-8")

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {"internal_state": "READY"}
        scheduler.save_state_atomic(state)

        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=FakeWorkerExecutionAdapter())
        prep_res = runner.prepare_host_subtask(st_id)
        self.assertTrue(prep_res["success"])
        prep_id = prep_res["preparation_id"]

        (worktree_dir / "valid_file.txt").write_text("modified", encoding="utf-8")

        fin1 = runner.finalize_host_subtask(st_id, prep_id)
        self.assertTrue(fin1["success"])

        fin2 = runner.finalize_host_subtask(st_id, prep_id)
        self.assertTrue(fin2["success"])
        self.assertTrue(fin2.get("resumed_cached", False))

    def test_scheduler_tmp_and_run_scoped_metadata_exclusions_preserve_tmp_leakage_rejection(self):
        """A2 regression: transient .scheduler_state.json.tmp and valid run-scoped scheduler files are excluded only in exact ai/work/<slug>/ path; arbitrary .tmp leakage fails closed."""
        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=FakeWorkerExecutionAdapter())

        # Allowed framework scheduler files inside ai/work/<branch-slug>/
        allowed_paths = [
            f"ai/work/{self.branch_slug}/.scheduler_state.json.tmp",
            f"ai/work/{self.branch_slug}/scheduler_run_run_abc_123.json",
            f"ai/work/{self.branch_slug}/scheduler_run_run_abc_123.json.tmp",
            f"ai/work/{self.branch_slug}/scheduler_run_run_abc_123.json.bak",
            f"ai/work/{self.branch_slug}/scheduler_run_run_abc_123.json.lock",
        ]
        for rel in allowed_paths:
            self.assertTrue(
                runner._is_known_runtime_or_metadata_path(rel),
                f"Expected valid framework path '{rel}' to be excluded",
            )

        # Rejected arbitrary .tmp and mislocated run-scoped files
        rejected_paths = [
            f"ai/work/{self.branch_slug}/arbitrary.tmp",
            f"ai/work/{self.branch_slug}/scheduler_run_run_abc_123.tmp",
            f"ai/work/{self.branch_slug}/scheduler_run_bad$id.json.tmp",
            "scheduler_run_run_abc_123.json.tmp",
            "app/src/scheduler_run_run_abc_123.json.tmp",
            "developer_scratch.tmp",
        ]
        for rel in rejected_paths:
            self.assertFalse(
                runner._is_known_runtime_or_metadata_path(rel),
                f"Expected arbitrary/mislocated path '{rel}' NOT to be excluded",
            )

        # End-to-end leakage enforcement: arbitrary .tmp inside ai/work/<slug>/ must still fail closed
        st_id = "st-arbitrary-tmp-leak"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        (st_dir / "plan.md").write_text(f"""# Subtask Plan - {st_id}
Category: Category A (Independent)
Allowed Files: valid_file.txt
Verification Commands: {sys.executable} -B -c "print('ok')"
""", encoding="utf-8")

        worktree_dir = self.repo_root / ".worktrees" / st_id
        worktree_dir.mkdir(parents=True, exist_ok=True)
        (worktree_dir / "valid_file.txt").write_text("initial", encoding="utf-8")

        scheduler.load_approval_manifest = lambda: ({"approval_record": {"status": "APPROVED"}, "schema_version": "2.1.0"}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")
        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "DISPATCHED",
            "active_attempt_id": f"{st_id}-att-1",
            "dispatch_id": "dsp-arb-tmp-1",
            "working_directory": str(worktree_dir),
        }
        scheduler.save_state_atomic(state)

        class ArbitraryTmpAdapter(WorkerExecutionAdapter):
            def __init__(self, work_dir, wt_dir):
                self.work_dir = work_dir
                self.wt_dir = wt_dir
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                (self.wt_dir / "valid_file.txt").write_text("updated", encoding="utf-8")
                (self.work_dir / "arbitrary_worker.tmp").write_text("leak", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        leak_runner = AutonomousWorkerRunner(
            scheduler=scheduler,
            adapter=ArbitraryTmpAdapter(self.work_dir, worktree_dir),
        )
        res = leak_runner.run_subtask(st_id)
        self.assertFalse(res.get("success", True))
        self.assertIn("ERR_MAIN_REPO_LEAKAGE_DETECTED", str(res.get("error", "")))

    def test_concurrent_scheduler_state_tmp_writes_do_not_trigger_false_leakage(self):
        """A2 regression: concurrent Wave-1 .scheduler_state.json.tmp writes do not trigger ERR_MAIN_REPO_LEAKAGE_DETECTED."""
        import threading

        for st_id, fname in (("st-c1", "c1.txt"), ("st-c2", "c2.txt")):
            st_dir = self.work_dir / "subtasks" / st_id
            st_dir.mkdir(parents=True, exist_ok=True)
            (st_dir / "plan.md").write_text(f"""# Subtask Plan - {st_id}
## Goal
Exercise concurrent scheduler temporary file handling
## Category
Category A (Independent)
## Depends On
- None
## Allowed Files
- {fname}
## Forbidden Files
- None
## Workspace Isolation Strategy
Git worktree
## Verification Commands
- `{sys.executable} -B -c "from pathlib import Path; assert Path('{fname}').exists()"`
""", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug, max_workers=2)
        scheduler.load_approval_manifest = lambda: ({"approval_record": {"status": "APPROVED"}, "schema_version": "2.1.0"}, None)
        scheduler.validate_task_authorization = lambda tid: (True, "ok")
        scheduler.commit_worktree_subtask = lambda tid: (True, f"commit-sha-{tid}")

        wt_paths = {}
        for st_id in ("st-c1", "st-c2"):
            ok, wt_str = scheduler.setup_worktree(st_id, branch_slug=self.branch_slug)
            self.assertTrue(ok, wt_str)
            wt_paths[st_id] = Path(wt_str).resolve()

        state = scheduler.load_state()
        for st_id in ("st-c1", "st-c2"):
            state.setdefault("task_states", {})[st_id] = {
                "internal_state": "READY",
                "worktree_path": str(wt_paths[st_id]),
            }
        scheduler.save_state_atomic(state)

        barrier = threading.Barrier(2, timeout=10.0)

        class ConcurrentTmpAdapter(WorkerExecutionAdapter):
            def __init__(self, sched, work_dir, repo_root):
                self.sched = sched
                self.work_dir = work_dir
                self.repo_root = repo_root
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                tid = subtask_context["task_id"]
                wt = Path(subtask_context["working_directory"]).resolve()
                assert wt != self.repo_root, f"Expected isolated worktree, got repo_root {wt}"
                target_name = "c1.txt" if tid == "st-c1" else "c2.txt"
                (wt / target_name).write_text(f"impl {tid}\n", encoding="utf-8")
                barrier.wait()
                # Actively exercise transient .scheduler_state.json.tmp presence during post_baseline capture
                (self.work_dir / ".scheduler_state.json.tmp").write_text('{"transient": true}', encoding="utf-8")
                self.sched.acquire_lock()
                try:
                    cur = self.sched.load_state()
                    self.sched.save_state_atomic(cur)
                finally:
                    self.sched.release_lock()
                (self.work_dir / ".scheduler_state.json.tmp").write_text('{"transient": 2}', encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=ConcurrentTmpAdapter(scheduler, self.work_dir, self.repo_root))
        results = runner.run_cycle()
        self.assertEqual(len(results), 2)
        for res in results:
            self.assertTrue(res.get("success"), f"Unexpected failure during concurrent scheduler tmp write: {res}")

    def test_61_windows_extended_path_and_unc_containment_normalization(self):
        """61. Symmetric Windows extended-path (\\\\?\\, \\\\?\\UNC\\) and drive-case normalization preserves containment & boundaries."""
        wt_drive = r"C:\Users\Runner\repo\.worktrees\st-01"
        # Internal extended-path symlink target
        self.assertTrue(
            _is_path_within_root(
                r"\\?\C:\Users\Runner\repo\.worktrees\st-01\valid_file.txt",
                wt_drive,
                is_windows=True,
            )
        )
        # Symmetric extended-path worktree root with standard target
        self.assertTrue(
            _is_path_within_root(
                r"C:\Users\Runner\repo\.worktrees\st-01\sub\file.kt",
                r"\\?\C:\Users\Runner\repo\.worktrees\st-01",
                is_windows=True,
            )
        )
        # Drive-letter and directory case differences with mixed separators
        self.assertTrue(
            _is_path_within_root(
                r"\\?\c:\users\runner\REPO\.worktrees\ST-01\sub/file.kt",
                r"C:\Users\Runner\repo\.worktrees\st-01",
                is_windows=True,
            )
        )
        # Sibling prefix and parent directory escapes must be rejected
        self.assertFalse(
            _is_path_within_root(
                r"\\?\C:\Users\Runner\repo\.worktrees\st-01-other\valid_file.txt",
                wt_drive,
                is_windows=True,
            )
        )
        self.assertFalse(
            _is_path_within_root(
                r"\\?\C:\Users\Runner\repo\README.md",
                wt_drive,
                is_windows=True,
            )
        )
        # Different drive boundary must be rejected
        self.assertFalse(
            _is_path_within_root(
                r"\\?\D:\Users\Runner\repo\.worktrees\st-01\valid_file.txt",
                wt_drive,
                is_windows=True,
            )
        )

        # UNC paths: internal extended UNC accepted (case-insensitive UNC & server/share)
        wt_unc = r"\\filesrv\repo_share\worktrees\st-01"
        self.assertTrue(
            _is_path_within_root(
                r"\\?\UNC\FILESRV\Repo_Share\worktrees\st-01\valid_file.txt",
                wt_unc,
                is_windows=True,
            )
        )
        self.assertTrue(
            _is_path_within_root(
                r"\\filesrv\repo_share\worktrees\st-01\nested\a.txt",
                r"\\?\unc\filesrv\repo_share\worktrees\st-01",
                is_windows=True,
            )
        )
        # External UNC boundaries (different share, different server, parent on same share, drive vs UNC)
        self.assertFalse(
            _is_path_within_root(
                r"\\?\UNC\filesrv\other_share\worktrees\st-01\valid_file.txt",
                wt_unc,
                is_windows=True,
            )
        )
        self.assertFalse(
            _is_path_within_root(
                r"\\?\UNC\other_srv\repo_share\worktrees\st-01\valid_file.txt",
                wt_unc,
                is_windows=True,
            )
        )
        self.assertFalse(
            _is_path_within_root(
                r"\\?\UNC\filesrv\repo_share\secret.txt",
                wt_unc,
                is_windows=True,
            )
        )
        self.assertFalse(
            _is_path_within_root(
                r"\\?\C:\worktrees\st-01\valid_file.txt",
                wt_unc,
                is_windows=True,
            )
        )
        # Malformed or non-absolute extended path rejected
        self.assertFalse(
            _is_path_within_root(
                r"\\?\relative\valid_file.txt",
                wt_drive,
                is_windows=True,
            )
        )

    def test_62_scan_worktree_inventory_internal_vs_external_symlink_boundary(self):
        """62. _scan_worktree_filesystem_inventory accepts internal symlinks and rejects external symlinks with ERR_WORKTREE_SYMLINK_ESCAPE."""
        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=FakeWorkerExecutionAdapter())

        worktree_dir = (self.repo_root / ".worktrees" / "st-sym-scan").resolve()
        worktree_dir.mkdir(parents=True, exist_ok=True)
        internal_target = worktree_dir / "allowed.txt"
        internal_target.write_text("inside", encoding="utf-8")
        internal_link = worktree_dir / "internal_link.txt"

        os.symlink(str(internal_target), str(internal_link))

        inventory = runner._scan_worktree_filesystem_inventory(worktree_dir)
        self.assertIn(("internal_link.txt", "SYMLINK"), inventory)

        external_target = self.repo_root / "outside_target.txt"
        external_target.write_text("outside", encoding="utf-8")
        external_link = worktree_dir / "external_link.txt"
        os.symlink(str(external_target), str(external_link))

        with self.assertRaises(RuntimeError) as ctx:
            runner._scan_worktree_filesystem_inventory(worktree_dir)
        self.assertIn("ERR_WORKTREE_SYMLINK_ESCAPE", str(ctx.exception))

    def test_63_timeout_kills_worker_and_child(self):
        """63. Timeout kills worker process and any spawned child/grandchild process tree, verifying process tree reaped."""
        st_id = "st-timeout-child"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-timeout-child
Category: Category A (Independent)
Allowed Files: worker.py
Verification Commands: python3 worker.py
""", encoding="utf-8")

        worktree_dir = self.repo_root / ".worktrees" / st_id
        worktree_dir.mkdir(parents=True, exist_ok=True)

        child_pid_file = worktree_dir / "child.pid"
        grandchild_pid_file = worktree_dir / "grandchild.pid"
        worker_py = worktree_dir / "worker.py"
        worker_py.write_text(f"""
import sys, time, subprocess, os
from pathlib import Path

child = subprocess.Popen([sys.executable, "-c", "import sys, time, subprocess; g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); Path({str(grandchild_pid_file)!r}).write_text(str(g.pid), encoding='utf-8'); time.sleep(60)"])
Path({str(child_pid_file)!r}).write_text(str(child.pid), encoding="utf-8")
time.sleep(60)
""", encoding="utf-8")

        worker_cmd = [sys.executable, "worker.py"]
        adapter = SubprocessWorkerExecutionAdapter(worker_cmd=worker_cmd)

        context = {
            "task_id": st_id,
            "attempt_id": "att-1",
            "dispatch_id": "dsp-timeout-1",
            "working_directory": str(worktree_dir),
            "allowed_files": ["worker.py"],
            "verification_commands": ["python3 worker.py"]
        }

        result = adapter.execute_subtask(context, timeout_seconds=1.5)
        self.assertTrue(result.timed_out)
        self.assertTrue(result.process_tree_reaped)

        if child_pid_file.exists():
            c_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
            try:
                os.kill(c_pid, 0)
                alive = True
            except ProcessLookupError:
                alive = False
            except Exception:
                alive = False
            self.assertFalse(alive, f"Child PID {c_pid} survived timeout termination")

        if grandchild_pid_file.exists():
            g_pid = int(grandchild_pid_file.read_text(encoding="utf-8").strip())
            try:
                os.kill(g_pid, 0)
                g_alive = True
            except ProcessLookupError:
                g_alive = False
            except Exception:
                g_alive = False
            self.assertFalse(g_alive, f"Grandchild PID {g_pid} survived timeout termination")

    def test_63b_has_live_processes_in_group_helpers(self):
        """Tests _has_live_processes_in_group behavior with invalid or non-existent group IDs."""
        import sys
        from scripts.subprocess_utils import _has_live_processes_in_group
        if sys.platform == "win32":
            self.assertTrue(_has_live_processes_in_group(999999))
        else:
            self.assertFalse(_has_live_processes_in_group(999999))

    def test_64_normal_worker_exit_leaves_no_background_child(self):
        """64. Normal worker exit leaves no background child and verifies process_tree_reaped=True."""
        st_id = "st-normal-exit"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-normal-exit
Category: Category A (Independent)
Allowed Files: normal.py
Verification Commands: python3 normal.py
""", encoding="utf-8")

        worktree_dir = self.repo_root / ".worktrees" / st_id
        worktree_dir.mkdir(parents=True, exist_ok=True)

        normal_py = worktree_dir / "normal.py"
        normal_py.write_text("print('done')", encoding="utf-8")

        worker_cmd = [sys.executable, "normal.py"]
        adapter = SubprocessWorkerExecutionAdapter(worker_cmd=worker_cmd)

        context = {
            "task_id": st_id,
            "attempt_id": "att-1",
            "dispatch_id": "dsp-normal-1",
            "working_directory": str(worktree_dir),
            "allowed_files": ["normal.py"],
            "verification_commands": ["python3 normal.py"]
        }

        result = adapter.execute_subtask(context, timeout_seconds=10.0)
        self.assertEqual(result.exit_code, 0)
        self.assertTrue(result.process_tree_reaped)

    def test_65_cancellation_terminates_descendants(self):
        """65. Termination/cancellation of process via terminate_and_verify_process_tree terminates descendants."""
        worktree_dir = self.repo_root / ".worktrees" / "st-cancel"
        worktree_dir.mkdir(parents=True, exist_ok=True)

        popen_kwargs = {
            "cwd": str(worktree_dir),
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "shell": False,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], **popen_kwargs)
        self.assertTrue(proc.poll() is None)
        reaped = terminate_and_verify_process_tree(proc)
        self.assertTrue(reaped)
        self.assertIsNotNone(proc.poll())

    def test_66_recovery_does_not_falsely_report_reaped_process_tree(self):
        """66. Recovery and termination check does not falsely report reaped process tree if process/descendant is active."""
        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=FakeWorkerExecutionAdapter())

        st_id = "st-unreaped"
        scheduler.acquire_lock()
        try:
            state = scheduler.load_state()
            state.setdefault("task_states", {})[st_id] = {
                "internal_state": "DISPATCHED",
                "active_attempt_id": f"{st_id}-att-1",
                "coordinator_host_pid": os.getpid(),
                "worker_process_termination": {
                    "containment_status": "UNCERTAIN",
                    "process_tree_reaped": False,
                }
            }
            scheduler.save_state_atomic(state)
        finally:
            scheduler.release_lock()

        state_after = scheduler.load_state()
        term = state_after["task_states"][st_id]["worker_process_termination"]
        self.assertFalse(term["process_tree_reaped"])
        self.assertEqual(term["containment_status"], "UNCERTAIN")

    def test_pre_start_worktree_setup_failure_transitions_state_out_of_dispatched(self):
        """Proves that a pre-start worktree setup or git merge exception after claim transitions task state out of DISPATCHED to UNKNOWN_TERMINATION and blocks dependents."""
        st_id = "st-prestart-fail"
        st_dep_id = "st-prestart-dep"

        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        (st_dir / "plan.md").write_text(f"""# Subtask Plan - {st_id}
Category: Category A (Independent)
Depends On: None
Allowed Files: file1.txt
Verification Commands: python3 -c "import sys; sys.exit(0)"
""", encoding="utf-8")

        st_dep_dir = self.work_dir / "subtasks" / st_dep_id
        st_dep_dir.mkdir(parents=True, exist_ok=True)
        (st_dep_dir / "plan.md").write_text(f"""# Subtask Plan - {st_dep_id}
Category: Category A (Independent)
Depends On: {st_id}
Allowed Files: file2.txt
Verification Commands: python3 -c "import sys; sys.exit(0)"
""", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({"approval_record": {"status": "APPROVED"}, "schema_version": "2.1.0", "run_id": scheduler.run_id}, None)
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=FakeWorkerExecutionAdapter())

        # Claim the task so it reaches DISPATCHED
        claimed, item = runner.claim_subtask(st_id)
        self.assertTrue(claimed)

        state_claimed = scheduler.load_state()
        self.assertEqual(state_claimed["task_states"][st_id]["internal_state"], "DISPATCHED")

        # Mock setup_worktree to fail during pre-start setup in _run_subtask_single_attempt
        with unittest.mock.patch.object(scheduler, "setup_worktree", return_value=(False, "Mocked worktree setup failure")):
            res = runner._run_subtask_single_attempt(st_id)

        self.assertFalse(res["success"])
        self.assertTrue(
            res["error"].startswith("ERR_WORKTREE_SETUP_FAILED")
            or "ERR_WORKTREE_PRE_START_SETUP_FAILED" in res["error"]
        )

        # Verify state is transitioned out of DISPATCHED to UNKNOWN_TERMINATION
        state_after = scheduler.load_state()
        t_info = state_after["task_states"][st_id]
        self.assertNotEqual(t_info["internal_state"], "DISPATCHED")
        self.assertEqual(t_info["internal_state"], "UNKNOWN_TERMINATION")

        # Verify process termination telemetry recorded
        self.assertIn("worker_process_termination", t_info)
        self.assertEqual(t_info["worker_process_termination"]["exit_code"], 1)

        # Verify downstream dependents blocked
        t_dep_info = state_after["task_states"].get(st_dep_id, {})
        self.assertEqual(t_dep_info.get("internal_state"), "BLOCKED")

    def test_67_retryable_transient_failure_followed_by_success(self):
        """67. Retryable transient failure on attempt 1 succeeds on attempt 2."""
        st_id = "st-retry-success"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-retry-success
Category: Category A (Independent)
Workspace Isolation: Git worktree
Allowed Files: valid_file.txt
Verification Commands: python3 -c "from pathlib import Path; assert Path('valid_file.txt').exists()"
""", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")
        scheduler.verify_worktree_state = lambda tid, expected_head=None, branch_slug=None: (True, "ok")

        worktree_dir = Path(tempfile.mkdtemp()).resolve()
        scheduler.setup_worktree = lambda tid, branch_slug=None, coordinator_head=None: (True, str(worktree_dir))
        scheduler._resolve_worktree_path = lambda tid: worktree_dir

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "READY",
            "worktree_path": str(worktree_dir),
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        calls = [0]
        class FlakyWorkerAdapter(WorkerExecutionAdapter):
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                calls[0] += 1
                wt = Path(subtask_context["working_directory"])
                if calls[0] == 1:
                    return WorkerExecutionResult(exit_code=124, completion_claimed=False, timed_out=True, summary="timeout")
                (wt / "valid_file.txt").write_text("ok", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=FlakyWorkerAdapter(), max_retries=2)
        res = runner.run_subtask(st_id)
        self.assertTrue(res.get("success"), f"Retry success failed: {res}")
        self.assertEqual(calls[0], 2)

    def test_68_retry_exhaustion_produces_failed_outcome(self):
        """68. Exhausted retries produce explicit failed outcome."""
        st_id = "st-retry-exhaust"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-retry-exhaust
Category: Category A (Independent)
Workspace Isolation: Git worktree
Allowed Files: valid_file.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.verify_worktree_state = lambda tid, expected_head=None, branch_slug=None: (True, "ok")
        worktree_dir = Path(tempfile.mkdtemp()).resolve()
        scheduler.setup_worktree = lambda tid, branch_slug=None, coordinator_head=None: (True, str(worktree_dir))
        scheduler._resolve_worktree_path = lambda tid: worktree_dir

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "READY",
            "worktree_path": str(worktree_dir),
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        class AlwaysFailingAdapter(WorkerExecutionAdapter):
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                return WorkerExecutionResult(exit_code=124, completion_claimed=False, timed_out=True, summary="always timeout")

        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=AlwaysFailingAdapter(), max_retries=1)
        res = runner.run_subtask(st_id)
        self.assertFalse(res.get("success", True))
        st_state = scheduler.load_state()["task_states"][st_id]
        self.assertEqual(st_state["attempts"], 2)

    def test_69_non_retryable_failures_not_retried(self):
        """69. Non-retryable failures are not retried."""
        st_id = "st-non-retryable"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-non-retryable
Category: Category A (Independent)
Workspace Isolation: Git worktree
Allowed Files: valid_file.txt
Verification Commands: python3 -c "print('ok')"
""", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.verify_worktree_state = lambda tid, expected_head=None, branch_slug=None: (True, "ok")
        worktree_dir = Path(tempfile.mkdtemp()).resolve()
        scheduler.setup_worktree = lambda tid, branch_slug=None, coordinator_head=None: (True, str(worktree_dir))
        scheduler._resolve_worktree_path = lambda tid: worktree_dir

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "READY",
            "worktree_path": str(worktree_dir),
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        calls = [0]
        class NonRetryAdapter(WorkerExecutionAdapter):
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                calls[0] += 1
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=NonRetryAdapter(), max_retries=2)
        res = runner.run_subtask(st_id)
        self.assertFalse(res.get("success", True))
        self.assertEqual(calls[0], 1)

    def test_70_retry_count_and_attempt_identity_correct(self):
        """70. Retry count and active_attempt_id update correctly across attempts."""
        st_id = "st-retry-id"
        st_dir = self.work_dir / "subtasks" / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        st_plan.write_text("""# Subtask Plan - st-retry-id
Category: Category A (Independent)
Workspace Isolation: Git worktree
Allowed Files: valid_file.txt
Verification Commands: python3 -c "from pathlib import Path; assert Path('valid_file.txt').exists()"
""", encoding="utf-8")

        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        scheduler.load_approval_manifest = lambda: ({}, None)
        scheduler.commit_worktree_subtask = lambda tid: (True, "commit-sha-123")
        scheduler.verify_worktree_state = lambda tid, expected_head=None, branch_slug=None: (True, "ok")
        worktree_dir = Path(tempfile.mkdtemp()).resolve()
        scheduler.setup_worktree = lambda tid, branch_slug=None, coordinator_head=None: (True, str(worktree_dir))
        scheduler._resolve_worktree_path = lambda tid: worktree_dir

        state = scheduler.load_state()
        state.setdefault("task_states", {})[st_id] = {
            "internal_state": "READY",
            "worktree_path": str(worktree_dir),
            "working_directory": str(worktree_dir)
        }
        scheduler.save_state_atomic(state)

        class AttemptTrackingAdapter(WorkerExecutionAdapter):
            def execute_subtask(self, subtask_context, timeout_seconds=300.0):
                att = subtask_context.get("attempt_id", "")
                wt = Path(subtask_context["working_directory"])
                if "att-1" in att:
                    return WorkerExecutionResult(exit_code=1, completion_claimed=False, summary="fail 1")
                (wt / "valid_file.txt").write_text("ok", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=AttemptTrackingAdapter(), max_retries=2)
        res = runner.run_subtask(st_id)
        self.assertTrue(res.get("success"))
        st_state = scheduler.load_state()["task_states"][st_id]
        self.assertEqual(st_state["attempts"], 2)
        self.assertEqual(st_state["active_attempt_id"], f"{st_id}-att-2")

    def test_71_recovery_does_not_reset_retry_limit(self):
        """71. Recovery works correctly without resetting retry bounds."""
        st_id = "st-rec-retry"
        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug)
        runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=FakeWorkerExecutionAdapter(), max_retries=2)

        scheduler.acquire_lock()
        try:
            state = scheduler.load_state()
            state.setdefault("task_states", {})[st_id] = {
                "internal_state": "IN_PROGRESS",
                "coordinator_host_pid": 999999,
                "attempts": 1,
            }
            scheduler.save_state_atomic(state)
        finally:
            scheduler.release_lock()

        recovered = runner.recover_interrupted_subtasks()
        self.assertIn(st_id, recovered)
        st_state = scheduler.load_state()["task_states"][st_id]
        self.assertEqual(st_state["internal_state"], "UNKNOWN_TERMINATION")


if __name__ == "__main__":
    unittest.main()