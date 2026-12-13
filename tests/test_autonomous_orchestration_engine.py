# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Engineering Platform v2.0 — Phase 5 Autonomous Orchestration Engine Unit Tests

Tests AutonomousOrchestrationEngine pipeline execution, multi-wave dependency ordering,
worker dispatch, integration failures, verified-HEAD drift, idempotency, and recovery.
"""

import unittest
import tempfile
import shutil
import json
import sys
import os
import io
import hashlib
import hmac
import datetime
import uuid
from pathlib import Path

from scripts.schedule_task_dag import (
    TaskScheduler,
    init_baseline_manifest,
    compute_plan_hash,
    compute_subtask_manifest_signature,
    validate_and_decode_approval_secret,
    sign_manifest_with_user_confirmation,
    generate_iad_document,
    compute_iad_document_hash,
    _get_repo_head
)
from scripts.autonomous_worker_runner import FakeWorkerExecutionAdapter, WorkerExecutionResult
from scripts.coordinate_integration import CoordinatorVerifier
from scripts.autonomous_orchestration_engine import AutonomousOrchestrationEngine
from scripts.workspace_cleanup import WorkspaceCleanupEvaluator, WorkspaceCleaner

DEFAULT_TEST_SECRET = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"


class TestAutonomousOrchestrationEngine(unittest.TestCase):
    """
    Comprehensive test suite for AutonomousOrchestrationEngine.
    """

    def _init_git_repo(self, repo_dir, write_config=True):
        import subprocess
        subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True, capture_output=True)
        readme = Path(repo_dir) / "README.md"
        readme.write_text("# Test Repo\n", encoding="utf-8")
        files_to_add = ["README.md"]
        if write_config:
            self._write_project_config(repo_dir)
            files_to_add.append("ai/project/config.json")
        subprocess.run(["git", "add", *files_to_add], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=repo_dir, check=True, capture_output=True)
        res = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True)
        return res.stdout.strip()

    def _init_git_repo_with_target(self, repo_dir, write_config=True):
        import subprocess
        subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True, capture_output=True)
        readme = Path(repo_dir) / "README.md"
        readme.write_text("# Test Repo\n", encoding="utf-8")
        target = Path(repo_dir) / "target1.txt"
        target.write_text("Baseline target1 content\n", encoding="utf-8")
        files_to_add = ["README.md", "target1.txt"]
        if write_config:
            self._write_project_config(repo_dir)
            files_to_add.append("ai/project/config.json")
        subprocess.run(["git", "add", *files_to_add], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Initial commit with target1.txt"], cwd=repo_dir, check=True, capture_output=True)
        res = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True)
        return res.stdout.strip()

    def _write_project_config(self, repo_dir):
        cfg_dir = Path(repo_dir) / "ai" / "project"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "project": {
                "name": "sample-project",
                "default_branch": "main",
                "primary_languages": ["python"],
                "build_system": "python",
            },
            "paths": {
                "production_paths": ["src/"],
                "test_paths": ["tests/"],
                "non_production_paths": ["ai/project/", "ai/work/", "README.md"],
                "production_config_files": ["ai/project/config.json"],
                "default_forbidden_paths": [],
            },
            "verification": {
                "post_integration_commands": [
                    {
                        "name": "verify",
                        "command": [sys.executable, "-c", "import sys; sys.exit(0)"],
                        "timeout_seconds": 60,
                    }
                ],
                "build_serialization": {"enabled": False, "lock_name": "test_suite"},
            },
            "documentation": {
                "required_paths": ["README.md"],
                "optional_paths": [],
                "testing_guide_path": None,
                "decisions_dir": "ai/project/decisions/",
            },
            "cleanup": {
                "ignored_build_paths": [".build/", "build/"],
                "ignored_file_extensions": [".log", ".tmp"],
                "path_extension_allowlists": {},
                "always_ignored_files": [".DS_Store"],
            },
            "worktree": {
                "strategy": "sibling",
                "nested_dir": ".worktrees",
                "branch_prefix": "worktree",
                "max_workers": 2,
                "cleanup_require_operator_auth": True,
            },
        }
        (cfg_dir / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    def _setup_subtask(self, tmpdir, task_id="st-01", allowed_file="outline.md", depends_on="None"):
        repo_root = Path(tmpdir)
        scheduler = TaskScheduler(repo_root=repo_root, branch_slug="test-slug")
        scheduler._test_user_secret = DEFAULT_TEST_SECRET
        scheduler.subtasks_dir.mkdir(parents=True, exist_ok=True)
        st_dir = scheduler.subtasks_dir / task_id
        st_dir.mkdir(parents=True, exist_ok=True)

        plan_content = f"""# Subtask Plan - {task_id}
## Goal
Create {allowed_file}
## Category
Category A (Independent)
## Depends On
- {depends_on}
## Allowed Files
- {allowed_file}
## Forbidden Files
- None
## Workspace Isolation Strategy
Git worktree
## Verification Commands
- `python3 -c "import pathlib; assert pathlib.Path('{allowed_file}').exists()"`
"""
        (st_dir / "plan.md").write_text(plan_content, encoding="utf-8")

        parent_plan = scheduler.work_dir / "plan.md"
        parent_plan.parent.mkdir(parents=True, exist_ok=True)
        parent_plan.write_text("# Parent Plan\n", encoding="utf-8")

        init_baseline_manifest(scheduler.work_dir, repo_root)

        # Generate run-scoped IAD document and compute SHA-256 hash
        generate_iad_document(scheduler.work_dir)
        iad_hash = compute_iad_document_hash(scheduler.work_dir)
        coord_head, _ = _get_repo_head(repo_root)

        # Create signed approval manifest
        p_hash = compute_plan_hash(parent_plan)
        subtask_ids = [task_id]
        st_manifests = {
            task_id: compute_subtask_manifest_signature(st_dir / "plan.md", task_id)
        }

        now = datetime.datetime.now(datetime.timezone.utc)
        app_utc = now.isoformat()
        exp_utc = (now + datetime.timedelta(seconds=86400)).isoformat()
        n = uuid.uuid4().hex

        can_man = {
            "approver": "User",
            "approved_utc": app_utc,
            "branch_slug": "test-slug",
            "coordinator_head": coord_head or "",
            "expires_utc": exp_utc,
            "iad_document_hash": iad_hash,
            "max_workers": scheduler.max_workers,
            "nonce": n,
            "parent_plan_hash": p_hash,
            "run_id": scheduler.run_id,
            "schema_version": "2.1.0",
            "subtask_manifests": st_manifests
        }
        can_bytes = json.dumps(can_man, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode("utf-8")
        m_hash = hashlib.sha256(can_bytes).hexdigest()
        secret_bytes = validate_and_decode_approval_secret(DEFAULT_TEST_SECRET)
        sig = hmac.new(secret_bytes, m_hash.encode("utf-8"), hashlib.sha256).hexdigest()

        manifest = {
            "schema_version": "2.1.0",
            "parent_plan_hash": p_hash,
            "branch_slug": "test-slug",
            "coordinator_head": coord_head or "",
            "iad_document_hash": iad_hash,
            "max_workers": scheduler.max_workers,
            "run_id": scheduler.run_id,
            "subtask_manifests": st_manifests,
            "approval_record": {
                "status": "APPROVED",
                "approver": "User",
                "user_approval_signature": sig,
                "approved_utc": app_utc,
                "expires_utc": exp_utc,
                "nonce": n
            }
        }
        (scheduler.work_dir / ".approval_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

        return scheduler

    def test_01_empty_dag_completes(self):
        """1. Empty DAG terminates successfully."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            scheduler = TaskScheduler(repo_root=tmpdir, branch_slug="test-slug")
            adapter = FakeWorkerExecutionAdapter()
            engine = AutonomousOrchestrationEngine(scheduler=scheduler, worker_adapter=adapter)

            res = engine.run_orchestration_cycle(max_waves=5)
            self.assertTrue(res["success"])
            self.assertEqual(res["terminal_status"], "COMPLETED_OR_BLOCKED")

    def test_02_single_task_end_to_end_orchestration(self):
        """2. Single ready task is dispatched, integrated, and verified successfully."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline.md")

            def fake_worker(ctx, timeout):
                wt_path = Path(ctx["working_directory"])
                wt_path.parent.mkdir(parents=True, exist_ok=True)
                (wt_path / "outline.md").write_text("# Outline Content\n", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

            adapter = FakeWorkerExecutionAdapter(behavior_map={"st-01": fake_worker})
            verifier = CoordinatorVerifier(repo_root=Path(tmpdir), override_commands=[[sys.executable, "-c", "import sys; sys.exit(0)"]])
            engine = AutonomousOrchestrationEngine(scheduler=scheduler, worker_adapter=adapter, verifier=verifier)

            res = engine.run_orchestration_cycle(max_waves=5)
            self.assertTrue(res["success"])
            state = scheduler.load_state()
            self.assertEqual(state["task_states"]["st-01"]["internal_state"], "VERIFIED_INTEGRATED")

    def test_03_multiple_independent_tasks_orchestration(self):
        """3. Multiple independent tasks are dispatched and integrated across waves."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline1.md")
            # Add second independent task
            st_dir2 = scheduler.subtasks_dir / "st-02"
            st_dir2.mkdir(parents=True, exist_ok=True)
            (st_dir2 / "plan.md").write_text("""# Subtask Plan - st-02
## Goal
Create outline2.md
## Category
Category A (Independent)
## Depends On
- None
## Allowed Files
- outline2.md
## Forbidden Files
- None
## Workspace Isolation Strategy
Git worktree
## Verification Commands
- `python3 -c "import pathlib; assert pathlib.Path('outline2.md').exists()"`
""", encoding="utf-8")

            # Re-sign manifest for both tasks
            generate_iad_document(scheduler.work_dir)
            iad_hash = compute_iad_document_hash(scheduler.work_dir)
            coord_head, _ = _get_repo_head(Path(tmpdir))

            parent_plan = scheduler.work_dir / "plan.md"
            p_hash = compute_plan_hash(parent_plan)
            st_manifests = {
                "st-01": compute_subtask_manifest_signature(scheduler.subtasks_dir / "st-01" / "plan.md", "st-01"),
                "st-02": compute_subtask_manifest_signature(st_dir2 / "plan.md", "st-02")
            }
            now = datetime.datetime.now(datetime.timezone.utc)
            app_utc = now.isoformat()
            exp_utc = (now + datetime.timedelta(seconds=86400)).isoformat()
            n = uuid.uuid4().hex
            can_man = {
                "approver": "User", "approved_utc": app_utc, "expires_utc": exp_utc,
                "nonce": n, "parent_plan_hash": p_hash, "schema_version": "2.1.0",
                "iad_document_hash": iad_hash, "branch_slug": "test-slug",
                "coordinator_head": coord_head or "", "max_workers": scheduler.max_workers,
                "run_id": scheduler.run_id, "subtask_manifests": st_manifests
            }
            can_bytes = json.dumps(can_man, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode("utf-8")
            m_hash = hashlib.sha256(can_bytes).hexdigest()
            secret_bytes = validate_and_decode_approval_secret(DEFAULT_TEST_SECRET)
            sig = hmac.new(secret_bytes, m_hash.encode("utf-8"), hashlib.sha256).hexdigest()
            manifest = {
                "schema_version": "2.1.0", "parent_plan_hash": p_hash, "branch_slug": "test-slug",
                "coordinator_head": coord_head or "", "iad_document_hash": iad_hash,
                "max_workers": scheduler.max_workers, "run_id": scheduler.run_id,
                "subtask_manifests": st_manifests,
                "approval_record": {"status": "APPROVED", "approver": "User", "user_approval_signature": sig, "approved_utc": app_utc, "expires_utc": exp_utc, "nonce": n}
            }
            (scheduler.work_dir / ".approval_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

            def fake_worker(ctx, timeout):
                wt_path = Path(ctx["working_directory"])
                wt_path.parent.mkdir(parents=True, exist_ok=True)
                tid = ctx["task_id"]
                fname = "outline1.md" if tid == "st-01" else "outline2.md"
                (wt_path / fname).write_text(f"# Content for {tid}\n", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

            adapter = FakeWorkerExecutionAdapter(behavior_map={"st-01": fake_worker, "st-02": fake_worker})
            verifier = CoordinatorVerifier(repo_root=Path(tmpdir), override_commands=[[sys.executable, "-c", "import sys; sys.exit(0)"]])
            engine = AutonomousOrchestrationEngine(scheduler=scheduler, worker_adapter=adapter, verifier=verifier)

            res = engine.run_orchestration_cycle(max_waves=10)
            self.assertTrue(res["success"])
            state = scheduler.load_state()
            self.assertEqual(state["task_states"]["st-01"]["internal_state"], "VERIFIED_INTEGRATED")
            self.assertEqual(state["task_states"]["st-02"]["internal_state"], "VERIFIED_INTEGRATED")

    def test_04_worker_failure_stops_pipeline(self):
        """4. Worker failure stops pipeline and preserves failed task state."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline.md")

            def failing_worker(ctx, timeout):
                return WorkerExecutionResult(exit_code=1, completion_claimed=False, error_message="Worker build failed")

            adapter = FakeWorkerExecutionAdapter(behavior_map={"st-01": failing_worker})
            engine = AutonomousOrchestrationEngine(scheduler=scheduler, worker_adapter=adapter)

            res = engine.run_orchestration_cycle(max_waves=5)
            state = scheduler.load_state()
            self.assertIn(state["task_states"]["st-01"]["internal_state"], ["FAILED", "UNKNOWN_TERMINATION"])

    def test_05_multi_wave_dependency_ordering(self):
        """5. Dependency ordering across multiple waves: A -> B."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            repo_root = Path(tmpdir)
            scheduler = TaskScheduler(repo_root=repo_root, branch_slug="test-slug")
            scheduler._test_user_secret = DEFAULT_TEST_SECRET
            scheduler.subtasks_dir.mkdir(parents=True, exist_ok=True)

            # st-01 (Task A)
            st_dir1 = scheduler.subtasks_dir / "st-01"
            st_dir1.mkdir(parents=True, exist_ok=True)
            (st_dir1 / "plan.md").write_text("""# Subtask Plan - st-01
## Goal
Create outline1.md
## Category
Category A (Independent)
## Depends On
- None
## Allowed Files
- outline1.md
## Forbidden Files
- None
## Workspace Isolation Strategy
Git worktree
## Verification Commands
- `python3 -c "import pathlib; assert pathlib.Path('outline1.md').exists()"`
""", encoding="utf-8")

            # st-02 (Task B depends on st-01)
            st_dir2 = scheduler.subtasks_dir / "st-02"
            st_dir2.mkdir(parents=True, exist_ok=True)
            (st_dir2 / "plan.md").write_text("""# Subtask Plan - st-02
## Goal
Create outline2.md
## Category
Category B (Dependent)
## Depends On
- st-01
## Allowed Files
- outline2.md
## Forbidden Files
- None
## Workspace Isolation Strategy
Git worktree
## Verification Commands
- `python3 -c "import pathlib; assert pathlib.Path('outline2.md').exists()"`
""", encoding="utf-8")

            parent_plan = scheduler.work_dir / "plan.md"
            parent_plan.parent.mkdir(parents=True, exist_ok=True)
            parent_plan.write_text("# Parent Plan\n", encoding="utf-8")

            init_baseline_manifest(scheduler.work_dir, repo_root)

            generate_iad_document(scheduler.work_dir)
            iad_hash = compute_iad_document_hash(scheduler.work_dir)
            coord_head, _ = _get_repo_head(repo_root)

            p_hash = compute_plan_hash(parent_plan)
            st_manifests = {
                "st-01": compute_subtask_manifest_signature(st_dir1 / "plan.md", "st-01"),
                "st-02": compute_subtask_manifest_signature(st_dir2 / "plan.md", "st-02")
            }

            now = datetime.datetime.now(datetime.timezone.utc)
            app_utc = now.isoformat()
            exp_utc = (now + datetime.timedelta(seconds=86400)).isoformat()
            n = uuid.uuid4().hex

            can_man = {
                "approver": "User", "approved_utc": app_utc, "expires_utc": exp_utc,
                "nonce": n, "parent_plan_hash": p_hash, "schema_version": "2.1.0",
                "iad_document_hash": iad_hash, "branch_slug": "test-slug",
                "coordinator_head": coord_head or "", "max_workers": scheduler.max_workers,
                "run_id": scheduler.run_id, "subtask_manifests": st_manifests
            }
            can_bytes = json.dumps(can_man, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode("utf-8")
            m_hash = hashlib.sha256(can_bytes).hexdigest()
            secret_bytes = validate_and_decode_approval_secret(DEFAULT_TEST_SECRET)
            sig = hmac.new(secret_bytes, m_hash.encode("utf-8"), hashlib.sha256).hexdigest()

            manifest = {
                "schema_version": "2.1.0", "parent_plan_hash": p_hash, "branch_slug": "test-slug",
                "coordinator_head": coord_head or "", "iad_document_hash": iad_hash,
                "max_workers": scheduler.max_workers, "run_id": scheduler.run_id,
                "subtask_manifests": st_manifests,
                "approval_record": {"status": "APPROVED", "approver": "User", "user_approval_signature": sig, "approved_utc": app_utc, "expires_utc": exp_utc, "nonce": n}
            }
            (scheduler.work_dir / ".approval_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

            def fake_worker(ctx, timeout):
                wt_path = Path(ctx["working_directory"])
                wt_path.parent.mkdir(parents=True, exist_ok=True)
                tid = ctx["task_id"]
                fname = "outline1.md" if tid == "st-01" else "outline2.md"
                (wt_path / fname).write_text(f"# Content for {tid}\n", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

            adapter = FakeWorkerExecutionAdapter(behavior_map={"st-01": fake_worker, "st-02": fake_worker})
            verifier = CoordinatorVerifier(repo_root=Path(tmpdir), override_commands=[[sys.executable, "-c", "import sys; sys.exit(0)"]])
            engine = AutonomousOrchestrationEngine(scheduler=scheduler, worker_adapter=adapter, verifier=verifier)

            res = engine.run_orchestration_cycle(max_waves=10)
            self.assertTrue(res["success"])
            state = scheduler.load_state()
            self.assertEqual(state["task_states"]["st-01"]["internal_state"], "VERIFIED_INTEGRATED")
            self.assertEqual(state["task_states"]["st-02"]["internal_state"], "VERIFIED_INTEGRATED")

    def test_06_integration_failure_conflict_preservation(self):
        """6. Integration merge conflict sets NEEDS_REVIEW, blocks pipeline, and preserves worktree."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo_with_target(tmpdir)
            scheduler = self._setup_subtask(tmpdir, "st-01", allowed_file="target1.txt")

            def fake_worker(ctx, timeout):
                wt_path = Path(ctx["working_directory"])
                wt_path.parent.mkdir(parents=True, exist_ok=True)
                (wt_path / "target1.txt").write_text("Worker content for target1\n", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

            adapter = FakeWorkerExecutionAdapter(behavior_map={"st-01": fake_worker})
            engine = AutonomousOrchestrationEngine(scheduler=scheduler, worker_adapter=adapter)

            # Schedule and run worker to commit st-01 without integrating yet
            scheduler.schedule_next_wave()
            engine.worker_runner.run_cycle()

            # Create conflicting change in coordinator root before integration
            import subprocess
            (Path(tmpdir) / "target1.txt").write_text("Conflict main\n", encoding="utf-8")
            subprocess.run(["git", "add", "target1.txt"], cwd=tmpdir, check=True)
            subprocess.run(["git", "commit", "-m", "conflict"], cwd=tmpdir, check=True)

            # Run integration cycle
            res = engine.integration_runner.run_integration_cycle()
            state = scheduler.load_state()
            self.assertEqual(state["task_states"]["st-01"]["integration_status"], "NEEDS_REVIEW")

    def test_07_post_integration_verification_failure(self):
        """7. Post-integration verification failure preserves integration_status==INTEGRATED, sets VERIFICATION_FAILED & NEEDS_REVIEW, and blocks downstream tasks."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline1.md")

            # Add dependent task st-02
            st_dir2 = scheduler.subtasks_dir / "st-02"
            st_dir2.mkdir(parents=True, exist_ok=True)
            (st_dir2 / "plan.md").write_text("""# Subtask Plan - st-02
## Goal
Create outline2.md
## Category
Category B (Dependent)
## Depends On
- st-01
## Allowed Files
- outline2.md
## Forbidden Files
- None
## Workspace Isolation Strategy
Git worktree
## Verification Commands
- `python3 -c "import pathlib; assert pathlib.Path('outline2.md').exists()"`
""", encoding="utf-8")

            parent_plan = scheduler.work_dir / "plan.md"
            parent_plan.parent.mkdir(parents=True, exist_ok=True)
            parent_plan.write_text("# Parent Plan\n", encoding="utf-8")

            init_baseline_manifest(scheduler.work_dir, Path(tmpdir))

            generate_iad_document(scheduler.work_dir)
            iad_hash = compute_iad_document_hash(scheduler.work_dir)
            coord_head, _ = _get_repo_head(Path(tmpdir))

            p_hash = compute_plan_hash(parent_plan)
            st_manifests = {
                "st-01": compute_subtask_manifest_signature(scheduler.subtasks_dir / "st-01" / "plan.md", "st-01"),
                "st-02": compute_subtask_manifest_signature(st_dir2 / "plan.md", "st-02")
            }

            now = datetime.datetime.now(datetime.timezone.utc)
            app_utc = now.isoformat()
            exp_utc = (now + datetime.timedelta(seconds=86400)).isoformat()
            n = uuid.uuid4().hex

            can_man = {
                "approver": "User", "approved_utc": app_utc, "expires_utc": exp_utc,
                "nonce": n, "parent_plan_hash": p_hash, "schema_version": "2.1.0",
                "iad_document_hash": iad_hash, "branch_slug": "test-slug",
                "coordinator_head": coord_head or "", "max_workers": scheduler.max_workers,
                "run_id": scheduler.run_id, "subtask_manifests": st_manifests
            }
            can_bytes = json.dumps(can_man, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode("utf-8")
            m_hash = hashlib.sha256(can_bytes).hexdigest()
            secret_bytes = validate_and_decode_approval_secret(DEFAULT_TEST_SECRET)
            sig = hmac.new(secret_bytes, m_hash.encode("utf-8"), hashlib.sha256).hexdigest()

            manifest = {
                "schema_version": "2.1.0", "parent_plan_hash": p_hash, "branch_slug": "test-slug",
                "coordinator_head": coord_head or "", "iad_document_hash": iad_hash,
                "max_workers": scheduler.max_workers, "run_id": scheduler.run_id,
                "subtask_manifests": st_manifests,
                "approval_record": {"status": "APPROVED", "approver": "User", "user_approval_signature": sig, "approved_utc": app_utc, "expires_utc": exp_utc, "nonce": n}
            }
            (scheduler.work_dir / ".approval_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

            def fake_worker(ctx, timeout):
                wt_path = Path(ctx["working_directory"])
                wt_path.parent.mkdir(parents=True, exist_ok=True)
                tid = ctx["task_id"]
                fname = "outline1.md" if tid == "st-01" else "outline2.md"
                (wt_path / fname).write_text(f"# Content for {tid}\n", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

            adapter = FakeWorkerExecutionAdapter(behavior_map={"st-01": fake_worker, "st-02": fake_worker})

            # Create failing verification script (exit code 1) in external temp dir
            temp_script_dir = tempfile.mkdtemp()
            try:
                if os.name == "nt":
                    script_path = Path(temp_script_dir) / "fake_verify.bat"
                    script_path.write_text("@echo off\necho Verification failed\nexit /b 1\n", encoding="utf-8")
                    verify_cmd = [str(script_path)]
                else:
                    script_path = Path(temp_script_dir) / "fake_verify.sh"
                    script_path.write_text("#!/bin/sh\necho Verification failed\nexit 1\n", encoding="utf-8")
                    script_path.chmod(0o755)
                    verify_cmd = [str(script_path)]

                verifier = CoordinatorVerifier(repo_root=Path(tmpdir), override_commands=[verify_cmd])
                engine = AutonomousOrchestrationEngine(scheduler=scheduler, worker_adapter=adapter, verifier=verifier)

                res = engine.run_orchestration_cycle(max_waves=5)
                self.assertFalse(res["success"])
                self.assertEqual(res["terminal_status"], "NEEDS_REVIEW")
                state = scheduler.load_state()
                self.assertEqual(state["task_states"]["st-01"]["integration_status"], "INTEGRATED")
                self.assertEqual(state["task_states"]["st-01"]["post_integration_verification_status"], "VERIFICATION_FAILED")
                self.assertEqual(state["task_states"]["st-01"]["internal_state"], "NEEDS_REVIEW")
                self.assertEqual(state["task_states"]["st-02"]["internal_state"], "BLOCKED")
            finally:
                shutil.rmtree(temp_script_dir, ignore_errors=True)

    def test_08_coordinator_head_drift(self):
        """8. Coordinator HEAD drift during verification fails closed with ERR_COORDINATOR_HEAD_DRIFT."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline.md")

            def fake_worker(ctx, timeout):
                wt_path = Path(ctx["working_directory"])
                wt_path.parent.mkdir(parents=True, exist_ok=True)
                (wt_path / "outline.md").write_text("# Outline Content\n", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

            adapter = FakeWorkerExecutionAdapter(behavior_map={"st-01": fake_worker})
            verifier = CoordinatorVerifier(repo_root=Path(tmpdir), override_commands=[[sys.executable, "-c", "import sys; sys.exit(0)"]])
            engine = AutonomousOrchestrationEngine(scheduler=scheduler, worker_adapter=adapter, verifier=verifier)

            # Schedule and run worker to commit st-01
            scheduler.schedule_next_wave()
            engine.worker_runner.run_cycle()

            # Integrate candidate
            engine.integration_runner.integrate_candidate("st-01")

            # Verify with forced HEAD drift (mismatched pre_captured_head)
            v_res = engine.integration_runner.verify_integrated_candidate(
                "st-01", verifier=verifier, pre_captured_head="0000000000000000000000000000000000000000"
            )
            self.assertFalse(v_res["success"])
            self.assertIn("ERR_COORDINATOR_HEAD_DRIFT", v_res["error"])
            state = scheduler.load_state()
            self.assertEqual(state["task_states"]["st-01"]["internal_state"], "NEEDS_REVIEW")

    def test_09_repeated_invocation_idempotency(self):
        """9. Re-invoking AutonomousOrchestrationEngine on completed or integrated state is idempotent and does not duplicate dispatch or integration."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline.md")

            execution_count = [0]
            def fake_worker(ctx, timeout):
                execution_count[0] += 1
                wt_path = Path(ctx["working_directory"])
                wt_path.parent.mkdir(parents=True, exist_ok=True)
                (wt_path / "outline.md").write_text("# Outline Content\n", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

            adapter = FakeWorkerExecutionAdapter(behavior_map={"st-01": fake_worker})
            verifier = CoordinatorVerifier(repo_root=Path(tmpdir), override_commands=[[sys.executable, "-c", "import sys; sys.exit(0)"]])
            engine = AutonomousOrchestrationEngine(scheduler=scheduler, worker_adapter=adapter, verifier=verifier)

            # First invocation
            res1 = engine.run_orchestration_cycle(max_waves=5)
            self.assertTrue(res1["success"])
            self.assertEqual(execution_count[0], 1)
            state1 = scheduler.load_state()
            self.assertEqual(state1["task_states"]["st-01"]["internal_state"], "VERIFIED_INTEGRATED")
            head1 = scheduler.get_coordinator_head()

            # Second invocation on same completed state
            res2 = engine.run_orchestration_cycle(max_waves=5)
            self.assertTrue(res2["success"])
            self.assertEqual(res2["terminal_status"], "COMPLETED_OR_BLOCKED")
            self.assertEqual(execution_count[0], 1)
            state2 = scheduler.load_state()
            self.assertEqual(state2["task_states"]["st-01"]["internal_state"], "VERIFIED_INTEGRATED")
            head2 = scheduler.get_coordinator_head()
            self.assertEqual(head1, head2)

    def test_10_interrupted_orchestration_recovery(self):
        """10. Interrupted orchestration state (e.g. INTEGRATION_IN_PROGRESS) is recovered on engine execution."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline.md")

            def fake_worker(ctx, timeout):
                wt_path = Path(ctx["working_directory"])
                wt_path.parent.mkdir(parents=True, exist_ok=True)
                (wt_path / "outline.md").write_text("# Outline Content\n", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

            adapter = FakeWorkerExecutionAdapter(behavior_map={"st-01": fake_worker})
            temp_script_dir = tempfile.mkdtemp()
            try:
                if os.name == "nt":
                    script_path = Path(temp_script_dir) / "fake_verify.bat"
                    script_path.write_text("@echo off\necho Verify ok\nexit /b 0\n", encoding="utf-8")
                    verify_cmd = [str(script_path)]
                else:
                    script_path = Path(temp_script_dir) / "fake_verify.sh"
                    script_path.write_text("#!/bin/sh\necho Verify ok\nexit 0\n", encoding="utf-8")
                    script_path.chmod(0o755)
                    verify_cmd = [str(script_path)]

                verifier = CoordinatorVerifier(repo_root=Path(tmpdir), override_commands=[verify_cmd])
                engine = AutonomousOrchestrationEngine(scheduler=scheduler, worker_adapter=adapter, verifier=verifier)

                # Schedule and commit subtask, and perform integration merge
                scheduler.schedule_next_wave()
                engine.worker_runner.run_cycle()
                engine.integration_runner.integrate_candidate("st-01")

                # Simulate interrupted integration state (INTEGRATION_IN_PROGRESS with completed merge)
                state = scheduler.load_state()
                state["task_states"]["st-01"]["internal_state"] = "INTEGRATION_IN_PROGRESS"
                state["task_states"]["st-01"]["integration_status"] = "INTEGRATION_IN_PROGRESS"
                state["task_states"]["st-01"]["post_integration_verification_status"] = "NOT_STARTED"
                scheduler.save_state_atomic(state)

                # Run engine orchestration cycle (should recover interrupted integration and complete to VERIFIED_INTEGRATED)
                res = engine.run_orchestration_cycle(max_waves=5)
                self.assertTrue(res["success"])
                state_after = scheduler.load_state()
                self.assertEqual(state_after["task_states"]["st-01"]["internal_state"], "VERIFIED_INTEGRATED")
            finally:
                shutil.rmtree(temp_script_dir, ignore_errors=True)

    def test_11_cli_dry_run_bootstrap(self):
        """11. CLI dry-run bootstrap invokes main() successfully with run-scoped state."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            state_file = Path(tmpdir) / "ai" / "work" / "test-slug" / "custom_state.json"
            from scripts.autonomous_orchestration_engine import main
            sys_argv_backup = sys.argv
            try:
                sys.argv = [
                    "autonomous_orchestration_engine.py",
                    "--repo-root", tmpdir,
                    "--branch", "test-slug",
                    "--run-id", "run_6d_test_01",
                    "--state-file", str(state_file),
                    "--dry-run"
                ]
                # main should execute successfully without errors
                main()
                self.assertTrue(state_file.exists())
                data = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertEqual(data.get("run_id"), "run_6d_test_01")
            finally:
                sys.argv = sys_argv_backup

    def test_12_run_scoped_state_isolation(self):
        """12. Two distinct run IDs with separate state files remain fully isolated."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            state1 = Path(tmpdir) / "state1.json"
            state2 = Path(tmpdir) / "state2.json"

            sched1 = TaskScheduler(repo_root=tmpdir, branch_slug="slug", run_id="run_id_one", state_file=state1)
            sched2 = TaskScheduler(repo_root=tmpdir, branch_slug="slug", run_id="run_id_two", state_file=state2)

            st1 = sched1.load_state()
            st2 = sched2.load_state()

            self.assertEqual(st1.get("run_id"), "run_id_one")
            self.assertEqual(st2.get("run_id"), "run_id_two")
            self.assertTrue(state1.exists())
            self.assertTrue(state2.exists())

    def test_13_run_state_conflict_rejection(self):
        """13. Explicit request for conflicting run_id against existing state file raises ERR_STATE_CONTEXT_MISMATCH."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            state_file = Path(tmpdir) / "shared_state.json"

            # Initialize state with run_alpha
            sched_alpha = TaskScheduler(repo_root=tmpdir, branch_slug="slug", run_id="run_alpha", state_file=state_file)
            sched_alpha.load_state()

            # Attempt to load with explicit conflicting run_beta
            sched_beta = TaskScheduler(repo_root=tmpdir, branch_slug="slug", run_id="run_beta", state_file=state_file)
            with self.assertRaises(RuntimeError) as ctx:
                sched_beta.load_state()
            self.assertIn("ERR_STATE_CONTEXT_MISMATCH", str(ctx.exception))

    def test_14_single_approval_interactive_success(self):
        """14. Single-approval interactive flow successfully signs manifest and runs orchestration when TTY input is provided."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline.md")
            scheduler.load_state()
            # Remove pre-existing .approval_manifest.json to test interactive signing flow
            approval_manifest = scheduler.work_dir / ".approval_manifest.json"
            if approval_manifest.exists():
                approval_manifest.unlink()

            parent_plan = scheduler.work_dir / "plan.md"
            from scripts.schedule_task_dag import compute_plan_hash
            p_hash = compute_plan_hash(parent_plan)
            challenge = f"APPROVE {p_hash[:8]}"

            # Mock input stream: secret token + confirmation challenge
            input_data = f"{DEFAULT_TEST_SECRET}\n{challenge}\n"
            import io
            inp = io.StringIO(input_data)
            out = io.StringIO()

            def fake_worker(ctx, timeout):
                wt_path = Path(ctx["working_directory"])
                wt_path.parent.mkdir(parents=True, exist_ok=True)
                (wt_path / "outline.md").write_text("# Outline Content\n", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

            adapter = FakeWorkerExecutionAdapter(behavior_map={"st-01": fake_worker})
            verifier = CoordinatorVerifier(repo_root=Path(tmpdir), override_commands=[[sys.executable, "-c", "import sys; sys.exit(0)"]])
            engine = AutonomousOrchestrationEngine(scheduler=scheduler, worker_adapter=adapter, verifier=verifier)

            # Run engine with interactive approval enabled
            res = engine.run_orchestration_cycle_with_interactive_approval(max_waves=5, input_stream=inp, output_stream=out)
            self.assertTrue(res["success"])
            self.assertTrue(approval_manifest.exists())
            state = scheduler.load_state()
            self.assertEqual(state["task_states"]["st-01"]["internal_state"], "VERIFIED_INTEGRATED")

    def test_15_single_approval_non_interactive_fails_closed(self):
        """15. Non-interactive orchestration without approval manifest fails closed with ERR_TRUSTED_HUMAN_APPROVAL_UNAVAILABLE."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline.md")
            approval_manifest = scheduler.work_dir / ".approval_manifest.json"
            if approval_manifest.exists():
                approval_manifest.unlink()

            adapter = FakeWorkerExecutionAdapter()
            engine = AutonomousOrchestrationEngine(scheduler=scheduler, worker_adapter=adapter)

            with self.assertRaises(RuntimeError) as ctx:
                engine.run_orchestration_cycle_with_interactive_approval(max_waves=5, interactive=False)
            self.assertIn("ERR_TRUSTED_HUMAN_APPROVAL_UNAVAILABLE", str(ctx.exception))

    def test_16_single_approval_invalid_confirmation(self):
        """16. Incorrect confirmation phrase raises ERR_APPROVAL_REJECTED."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline.md")
            approval_manifest = scheduler.work_dir / ".approval_manifest.json"
            if approval_manifest.exists():
                approval_manifest.unlink()

            input_data = f"{DEFAULT_TEST_SECRET}\nWRONG_CHALLENGE\n"
            import io
            inp = io.StringIO(input_data)
            out = io.StringIO()

            adapter = FakeWorkerExecutionAdapter()
            engine = AutonomousOrchestrationEngine(scheduler=scheduler, worker_adapter=adapter)

            with self.assertRaises(RuntimeError) as ctx:
                engine.run_orchestration_cycle_with_interactive_approval(max_waves=5, input_stream=inp, output_stream=out)
            self.assertIn("ERR_APPROVAL_REJECTED", str(ctx.exception))

    def test_17_approval_binding_branch_mismatch(self):
        """17. Changing branch slug between approval manifest and scheduler rejects approval validation."""
        with tempfile.TemporaryDirectory() as tmpdir:
            head = self._init_git_repo(tmpdir)
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline.md")
            sign_manifest_with_user_confirmation(
                work_dir=scheduler.work_dir,
                user_secret=DEFAULT_TEST_SECRET,
                interactive=True,
                input_stream=io.StringIO(f"APPROVE {compute_plan_hash(scheduler.work_dir / 'plan.md')[:8]}\n"),
                output_stream=io.StringIO(),
                repo_root=Path(tmpdir),
                overwrite=True,
                branch_slug=scheduler.branch_slug,
                max_workers=scheduler.max_workers,
                run_id=scheduler.run_id
            )
            manifest_path = scheduler.work_dir / ".approval_manifest.json"
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            data["branch_slug"] = "different-branch"
            manifest_path.write_text(json.dumps(data), encoding="utf-8")

            state, err = scheduler.validate_approval_manifest()
            self.assertIsNone(state)
            self.assertIn("ERR_APPROVAL_BRANCH_MISMATCH", err)

    def test_18_approval_binding_max_workers_mismatch(self):
        """18. Changing max_workers between approval manifest and scheduler rejects approval validation."""
        with tempfile.TemporaryDirectory() as tmpdir:
            head = self._init_git_repo(tmpdir)
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline.md")
            parent_plan = scheduler.work_dir / "plan.md"
            parent_plan.write_text("# Parent Plan\nMax Workers: 2\n", encoding="utf-8")
            sign_manifest_with_user_confirmation(
                work_dir=scheduler.work_dir,
                user_secret=DEFAULT_TEST_SECRET,
                interactive=True,
                input_stream=io.StringIO(f"APPROVE {compute_plan_hash(parent_plan)[:8]}\n"),
                output_stream=io.StringIO(),
                repo_root=Path(tmpdir),
                overwrite=True,
                branch_slug=scheduler.branch_slug,
                max_workers=2,
                run_id=scheduler.run_id
            )
            scheduler.load_state()
            scheduler2 = TaskScheduler(repo_root=tmpdir, branch_slug="test-slug", run_id=scheduler.run_id, max_workers=4)
            scheduler2._test_user_secret = DEFAULT_TEST_SECRET
            state, err = scheduler2.load_approval_manifest()
            self.assertIsNone(state)
            self.assertIn("ERR_APPROVAL_CONFIG_MISMATCH", err)

    def test_19_approval_binding_head_mismatch(self):
        """19. Changing coordinator HEAD between approval manifest and scheduler rejects approval validation."""
        with tempfile.TemporaryDirectory() as tmpdir:
            head = self._init_git_repo(tmpdir)
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline.md")
            sign_manifest_with_user_confirmation(
                work_dir=scheduler.work_dir,
                user_secret=DEFAULT_TEST_SECRET,
                interactive=True,
                input_stream=io.StringIO(f"APPROVE {compute_plan_hash(scheduler.work_dir / 'plan.md')[:8]}\n"),
                output_stream=io.StringIO(),
                repo_root=Path(tmpdir),
                overwrite=True,
                branch_slug=scheduler.branch_slug,
                max_workers=scheduler.max_workers,
                run_id=scheduler.run_id
            )
            manifest_path = scheduler.work_dir / ".approval_manifest.json"
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            data["coordinator_head"] = "deadbeef" * 10
            manifest_path.write_text(json.dumps(data), encoding="utf-8")

            state, err = scheduler.validate_approval_manifest()
            self.assertIsNone(state)
            self.assertIn("ERR_APPROVAL_HEAD_DRIFT", err)

    def test_20_preflight_blocked_transitions_to_blocked(self):
        """20. Persistent preflight failure transitions task state to BLOCKED and prevents retry loops."""
        with tempfile.TemporaryDirectory() as tmpdir:
            head = self._init_git_repo(tmpdir)
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline.md")
            (Path(tmpdir) / "outline.md").write_text("Dirty content\n", encoding="utf-8")

            sign_manifest_with_user_confirmation(
                work_dir=scheduler.work_dir,
                user_secret=DEFAULT_TEST_SECRET,
                interactive=True,
                input_stream=io.StringIO(f"APPROVE {compute_plan_hash(scheduler.work_dir / 'plan.md')[:8]}\n"),
                output_stream=io.StringIO(),
                repo_root=Path(tmpdir),
                overwrite=True,
                branch_slug=scheduler.branch_slug,
                max_workers=scheduler.max_workers,
                run_id=scheduler.run_id
            )

            state1 = scheduler.schedule_next_wave()
            self.assertEqual(state1["task_states"]["st-01"]["internal_state"], "BLOCKED")
            self.assertIn("ERR_PREFLIGHT_BASELINE_DIRTY", state1["task_states"]["st-01"]["preflight_blocked_reason"])

            state2 = scheduler.schedule_next_wave()
            self.assertEqual(state2["task_states"]["st-01"]["internal_state"], "BLOCKED")
            self.assertEqual(len(state2["ready_queue"]), 0)

    def test_21_preflight_blocked_persists_across_scheduler_reload(self):
        """21. Persisted BLOCKED state survives scheduler reload and excludes task from dispatch."""
        with tempfile.TemporaryDirectory() as tmpdir:
            head = self._init_git_repo(tmpdir)
            scheduler1 = self._setup_subtask(tmpdir, "st-01", "outline.md")
            (Path(tmpdir) / "outline.md").write_text("Dirty content\n", encoding="utf-8")

            parent_plan = scheduler1.work_dir / "plan.md"
            sign_manifest_with_user_confirmation(
                work_dir=scheduler1.work_dir,
                user_secret=DEFAULT_TEST_SECRET,
                interactive=True,
                input_stream=io.StringIO(f"APPROVE {compute_plan_hash(parent_plan)[:8]}\n"),
                output_stream=io.StringIO(),
                repo_root=Path(tmpdir),
                overwrite=True,
                branch_slug=scheduler1.branch_slug,
                max_workers=scheduler1.max_workers,
                run_id=scheduler1.run_id
            )

            state1 = scheduler1.schedule_next_wave()
            self.assertEqual(state1["task_states"]["st-01"]["internal_state"], "BLOCKED")

            scheduler2 = TaskScheduler(
                repo_root=Path(tmpdir),
                branch_slug="test-slug",
                state_file=scheduler1.state_file
            )
            scheduler2._test_user_secret = DEFAULT_TEST_SECRET
            state2 = scheduler2.load_state()
            self.assertEqual(state2["task_states"]["st-01"]["internal_state"], "BLOCKED")

            wave_state = scheduler2.schedule_next_wave()
            self.assertEqual(wave_state["task_states"]["st-01"]["internal_state"], "BLOCKED")
            self.assertEqual(len(wave_state["ready_queue"]), 0)

    def test_22_preflight_blocked_fresh_engine_does_not_dispatch(self):
        """22. Fresh engine invocation on BLOCKED state does not dispatch or retry the task."""
        with tempfile.TemporaryDirectory() as tmpdir:
            head = self._init_git_repo(tmpdir)
            scheduler1 = self._setup_subtask(tmpdir, "st-01", "outline.md")
            (Path(tmpdir) / "outline.md").write_text("Dirty content\n", encoding="utf-8")

            parent_plan = scheduler1.work_dir / "plan.md"
            sign_manifest_with_user_confirmation(
                work_dir=scheduler1.work_dir,
                user_secret=DEFAULT_TEST_SECRET,
                interactive=True,
                input_stream=io.StringIO(f"APPROVE {compute_plan_hash(parent_plan)[:8]}\n"),
                output_stream=io.StringIO(),
                repo_root=Path(tmpdir),
                overwrite=True,
                branch_slug=scheduler1.branch_slug,
                max_workers=scheduler1.max_workers,
                run_id=scheduler1.run_id
            )

            scheduler1.schedule_next_wave()

            scheduler2 = TaskScheduler(
                repo_root=Path(tmpdir),
                branch_slug="test-slug",
                state_file=scheduler1.state_file
            )
            scheduler2._test_user_secret = DEFAULT_TEST_SECRET

            executed_tasks = []
            def fake_worker(ctx, timeout):
                executed_tasks.append(ctx["task_id"])
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

            adapter = FakeWorkerExecutionAdapter(behavior_map={"st-01": fake_worker})
            verifier = CoordinatorVerifier(repo_root=Path(tmpdir), override_commands=[[sys.executable, "-c", "import sys; sys.exit(0)"]])
            engine2 = AutonomousOrchestrationEngine(scheduler=scheduler2, worker_adapter=adapter, verifier=verifier)

            res = engine2.run_orchestration_cycle(max_waves=3)
            self.assertTrue(res["success"])
            self.assertEqual(len(executed_tasks), 0)
            state_final = scheduler2.load_state()
            self.assertEqual(state_final["task_states"]["st-01"]["internal_state"], "BLOCKED")

    def test_23_preflight_blocked_independent_task_isolation_and_downstream_blocking(self):
        """23. Blocked preflight isolates independent tasks and blocks downstream dependents."""
        with tempfile.TemporaryDirectory() as tmpdir:
            head = self._init_git_repo(tmpdir)
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline1.md")

            st_dir2 = scheduler.subtasks_dir / "st-02"
            st_dir2.mkdir(parents=True, exist_ok=True)
            (st_dir2 / "plan.md").write_text("""# Subtask Plan - st-02
## Category
Category A (Independent)
## Depends On
- None
## Allowed Files
- outline2.md
## Workspace Isolation Strategy
Git worktree
## Verification Commands
- `python3 -c "import pathlib; assert pathlib.Path('outline2.md').exists()"`
""", encoding="utf-8")

            st_dir3 = scheduler.subtasks_dir / "st-03"
            st_dir3.mkdir(parents=True, exist_ok=True)
            (st_dir3 / "plan.md").write_text("""# Subtask Plan - st-03
## Category
Category B (Dependent)
## Depends On
- st-01
## Allowed Files
- outline3.md
## Workspace Isolation Strategy
Git worktree
## Verification Commands
- `python3 -c "import pathlib; assert pathlib.Path('outline3.md').exists()"`
""", encoding="utf-8")

            (Path(tmpdir) / "outline1.md").write_text("Dirty content 1\n", encoding="utf-8")

            parent_plan = scheduler.work_dir / "plan.md"
            sign_manifest_with_user_confirmation(
                work_dir=scheduler.work_dir,
                user_secret=DEFAULT_TEST_SECRET,
                interactive=True,
                input_stream=io.StringIO(f"APPROVE {compute_plan_hash(parent_plan)[:8]}\n"),
                output_stream=io.StringIO(),
                repo_root=Path(tmpdir),
                overwrite=True,
                branch_slug=scheduler.branch_slug,
                max_workers=scheduler.max_workers,
                run_id=scheduler.run_id
            )

            state = scheduler.schedule_next_wave()
            self.assertEqual(state["task_states"]["st-01"]["internal_state"], "BLOCKED")
            self.assertEqual(state["task_states"]["st-03"]["internal_state"], "BLOCKED")
            self.assertEqual(state["task_states"]["st-02"]["internal_state"], "READY")

            ready_task_ids = [item["task_id"] for item in state["ready_queue"]]
            self.assertIn("st-02", ready_task_ids)
            self.assertNotIn("st-01", ready_task_ids)
            self.assertNotIn("st-03", ready_task_ids)

    def test_24_no_coordinator_root_fallback_on_worktree_preflight_failure(self):
        """24. Worktree setup or preflight failure never falls back to running against coordinator root."""
        with tempfile.TemporaryDirectory() as tmpdir:
            head = self._init_git_repo(tmpdir)
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline.md")
            (Path(tmpdir) / "outline.md").write_text("Dirty content\n", encoding="utf-8")

            parent_plan = scheduler.work_dir / "plan.md"
            sign_manifest_with_user_confirmation(
                work_dir=scheduler.work_dir,
                user_secret=DEFAULT_TEST_SECRET,
                interactive=True,
                input_stream=io.StringIO(f"APPROVE {compute_plan_hash(parent_plan)[:8]}\n"),
                output_stream=io.StringIO(),
                repo_root=Path(tmpdir),
                overwrite=True,
                branch_slug=scheduler.branch_slug,
                max_workers=scheduler.max_workers,
                run_id=scheduler.run_id
            )

            executed_dirs = []
            def fake_worker(ctx, timeout):
                executed_dirs.append(ctx["working_directory"])
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

            adapter = FakeWorkerExecutionAdapter(behavior_map={"st-01": fake_worker})
            engine = AutonomousOrchestrationEngine(scheduler=scheduler, worker_adapter=adapter)

            res = engine.run_orchestration_cycle(max_waves=2)
            self.assertTrue(res["success"])
            self.assertEqual(len(executed_dirs), 0)
            coord_root_str = os.path.normpath(str(Path(tmpdir).resolve())).replace("\\", "/")
            self.assertNotIn(coord_root_str, executed_dirs)

    def test_65_invalid_branch_slug_in_signer_rejected(self):
        """65. Calling sign_manifest_with_user_confirmation with unsafe/invalid branch_slug raises ValueError."""
        from scripts.schedule_task_dag import sign_manifest_with_user_confirmation

        with tempfile.TemporaryDirectory() as tmpdir:
            repo_path = Path(tmpdir)
            head = self._init_git_repo(tmpdir)

            source_work = repo_path / "ai" / "work" / "feature-demo"
            source_work.mkdir(parents=True, exist_ok=True)
            plan_file = source_work / "plan.md"
            plan_file.write_text("# Feature Plan\n", encoding="utf-8")

            valid_secret = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
            p_hash = compute_plan_hash(plan_file)
            challenge = f"APPROVE {p_hash[:8]}"

            unsafe_branches = ["../traversal", "branch space", "branch/slash", "b@d_slug", "a" * 129]
            for bad_branch in unsafe_branches:
                with self.assertRaises(ValueError) as cm:
                    sign_manifest_with_user_confirmation(
                        work_dir=source_work,
                        user_secret=valid_secret,
                        interactive=True,
                        input_stream=io.StringIO(f"{challenge}\n"),
                        output_stream=io.StringIO(),
                        confirmation_phrase=challenge,
                        repo_root=repo_path,
                        run_id="run_65_test",
                        max_workers=2,
                        branch_slug=bad_branch
                    )
                self.assertIn("ERR_APPROVAL_BRANCH_INVALID", str(cm.exception))

    def test_66_missing_and_invalid_workers_in_signer_rejected(self):
        """66. Calling sign_manifest_with_user_confirmation with invalid max_workers raises ValueError."""
        from scripts.schedule_task_dag import sign_manifest_with_user_confirmation

        with tempfile.TemporaryDirectory() as tmpdir:
            repo_path = Path(tmpdir)
            head = self._init_git_repo(tmpdir)

            source_work = repo_path / "ai" / "work" / "feature-demo"
            source_work.mkdir(parents=True, exist_ok=True)
            plan_file = source_work / "plan.md"
            plan_file.write_text("# Feature Plan\n", encoding="utf-8")

            valid_secret = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
            p_hash = compute_plan_hash(plan_file)
            challenge = f"APPROVE {p_hash[:8]}"

            invalid_workers = [0, -1, True, False, "2"]
            for bad_w in invalid_workers:
                with self.assertRaises(ValueError) as cm:
                    sign_manifest_with_user_confirmation(
                        work_dir=source_work,
                        user_secret=valid_secret,
                        interactive=True,
                        input_stream=io.StringIO(f"{challenge}\n"),
                        output_stream=io.StringIO(),
                        confirmation_phrase=challenge,
                        repo_root=repo_path,
                        run_id="run_66_test",
                        max_workers=bad_w,
                        branch_slug="branch_66_test"
                    )
                self.assertIn("ERR_APPROVAL_WORKERS_INVALID", str(cm.exception))

    def test_69_signer_fails_before_prompt_on_missing_branch(self):
        """69. sign_manifest_with_user_confirmation raises ValueError on missing branch_slug before checking or prompting."""
        from scripts.schedule_task_dag import sign_manifest_with_user_confirmation

        with tempfile.TemporaryDirectory() as tmpdir:
            repo_path = Path(tmpdir)
            head = self._init_git_repo(tmpdir)
            source_work = repo_path / "ai" / "work" / "feature-demo"
            source_work.mkdir(parents=True, exist_ok=True)
            plan_file = source_work / "plan.md"
            plan_file.write_text("# Feature Plan\n", encoding="utf-8")

            manifest_path = source_work / ".approval_manifest.json"
            orig_manifest_text = '{"original": true}'
            manifest_path.write_text(orig_manifest_text, encoding="utf-8")

            valid_secret = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

            with self.assertRaises(ValueError) as cm:
                sign_manifest_with_user_confirmation(
                    work_dir=source_work,
                    user_secret=valid_secret,
                    interactive=False,
                    repo_root=repo_path,
                    run_id="run_69_test",
                    max_workers=2,
                    branch_slug=None
                )
            self.assertIn("ERR_APPROVAL_BRANCH_MISSING", str(cm.exception))
            self.assertEqual(manifest_path.read_text(encoding="utf-8"), orig_manifest_text)

    def test_70_signer_fails_before_prompt_on_missing_workers(self):
        """70. sign_manifest_with_user_confirmation raises ValueError on missing max_workers before prompting."""
        from scripts.schedule_task_dag import sign_manifest_with_user_confirmation

        with tempfile.TemporaryDirectory() as tmpdir:
            repo_path = Path(tmpdir)
            head = self._init_git_repo(tmpdir)
            source_work = repo_path / "ai" / "work" / "feature-demo"
            source_work.mkdir(parents=True, exist_ok=True)
            plan_file = source_work / "plan.md"
            plan_file.write_text("# Feature Plan\n", encoding="utf-8")

            manifest_path = source_work / ".approval_manifest.json"
            orig_manifest_text = '{"original": true}'
            manifest_path.write_text(orig_manifest_text, encoding="utf-8")

            valid_secret = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

            with self.assertRaises(ValueError) as cm:
                sign_manifest_with_user_confirmation(
                    work_dir=source_work,
                    user_secret=valid_secret,
                    interactive=False,
                    repo_root=repo_path,
                    run_id="run_70_test",
                    max_workers=None,
                    branch_slug="branch_70_test"
                )
            self.assertIn("ERR_APPROVAL_WORKERS_MISSING", str(cm.exception))
            self.assertEqual(manifest_path.read_text(encoding="utf-8"), orig_manifest_text)

    def test_73_cli_worker_adapter_constructor_wiring(self):
        """73. CLI entrypoint constructs SubprocessWorkerExecutionAdapter with worker_cmd list using python -m scripts.autonomous_worker_runner."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            state_file = Path(tmpdir) / "state.json"
            from unittest.mock import patch, MagicMock
            from scripts.autonomous_orchestration_engine import main
            from scripts.autonomous_worker_runner import SubprocessWorkerExecutionAdapter

            mock_engine_class = MagicMock()
            mock_engine_instance = MagicMock()
            mock_engine_instance.run_orchestration_cycle.return_value = {
                "success": True,
                "terminal_status": "COMPLETED_OR_BLOCKED",
            }
            mock_engine_class.return_value = mock_engine_instance

            with patch("scripts.autonomous_orchestration_engine.AutonomousOrchestrationEngine", mock_engine_class):
                main([
                    "--repo-root", tmpdir,
                    "--branch", "test-slug",
                    "--run-id", "run_cli_test",
                    "--state-file", str(state_file),
                ])

            mock_engine_class.assert_called_once()
            _, kwargs = mock_engine_class.call_args
            adapter = kwargs.get("worker_adapter")
            self.assertIsInstance(adapter, SubprocessWorkerExecutionAdapter)
            self.assertIsInstance(adapter.worker_cmd, list)
            self.assertEqual(adapter.worker_cmd, [sys.executable, "-m", "scripts.autonomous_worker_runner"])

    def test_74_cli_missing_project_config_fails_closed(self):
        """74. CLI entrypoint without --dry-run fails closed when ai/project/config.json is missing."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir, write_config=False)
            state_file = Path(tmpdir) / "state.json"
            from scripts.autonomous_orchestration_engine import main

            with self.assertRaises(SystemExit) as cm:
                main([
                    "--repo-root", tmpdir,
                    "--branch", "test-slug",
                    "--run-id", "run_missing_cfg",
                    "--state-file", str(state_file),
                ])
            self.assertEqual(cm.exception.code, 1)
