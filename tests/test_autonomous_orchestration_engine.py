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


class TestAutonomousOrchestrationEngine(unittest.TestCase):
    """
    Comprehensive test suite for AutonomousOrchestrationEngine.
    """

    def _seed_canonical_governance_files(self, repo_dir):
        root = Path(repo_dir)
        rel_paths = [
            "AI_RULES.md",
            "PLATFORM.md",
            "ai/core/orchestrator.md",
            "ai/core/context.md",
            "ai/core/safety.md",
            "ai/core/production-code.md",
            "ai/core/definition-of-done.md",
        ]
        for rel in rel_paths:
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                target.write_text(f"# {target.name}\n", encoding="utf-8")
        return rel_paths

    def _init_git_repo(self, repo_dir, write_config=True):
        import subprocess
        subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True, capture_output=True)
        readme = Path(repo_dir) / "README.md"
        readme.write_text("# Test Repo\n", encoding="utf-8")
        files_to_add = ["README.md"] + self._seed_canonical_governance_files(repo_dir)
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
        files_to_add = ["README.md", "target1.txt"] + self._seed_canonical_governance_files(repo_dir)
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

    def _approve_subtask(self, scheduler, run_id=None):
        from scripts.review_plan import init_plan_review
        from scripts.schedule_task_dag import generate_iad_document
        generate_iad_document(scheduler.work_dir)
        review_path = scheduler.work_dir / "plan_review.md"
        if review_path.exists():
            review_path.unlink()
        review_path, review_err = init_plan_review(scheduler.work_dir, scheduler.repo_root, reviewer="Test Reviewer")
        self.assertIsNone(review_err)
        review_path.write_text(
            review_path.read_text(encoding="utf-8").replace("`PENDING`", "`READY_FOR_APPROVAL`", 1),
            encoding="utf-8",
        )
        output_stream = io.StringIO()
        sign_manifest_with_user_confirmation(
            work_dir=scheduler.work_dir,
            user_secret=DEFAULT_TEST_SECRET,
            interactive=True,
            input_stream=_ApprovalChallengeInput(output_stream),
            output_stream=output_stream,
            repo_root=scheduler.repo_root,
            overwrite=True,
            branch_slug=scheduler.branch_slug,
            max_workers=scheduler.max_workers,
            run_id=run_id or scheduler.run_id,
        )
        return output_stream.getvalue()

    def test_01_empty_dag_completes(self):
        """1. Empty DAG terminates successfully."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            scheduler = TaskScheduler(repo_root=tmpdir, branch_slug="test-slug")
            adapter = FakeWorkerExecutionAdapter()
            engine = AutonomousOrchestrationEngine(scheduler=scheduler, worker_adapter=adapter)

            res = engine.run_orchestration_cycle(max_waves=5)
            self.assertTrue(res["success"], res)
            self.assertEqual(res["terminal_status"], "COMPLETED_OR_BLOCKED")

    def test_01b_wave_exhaustion_fails_for_every_incomplete_state(self):
        """Wave exhaustion is unsuccessful when any task remains incomplete or unverified."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline.md")
            state = scheduler.load_state()
            state["task_states"] = {
                "st-pending": {"internal_state": "PENDING", "verification_passed": False},
                "st-ready": {"internal_state": "READY", "verification_passed": False},
                "st-active": {"internal_state": "IN_PROGRESS", "verification_passed": False},
                "st-failed": {"internal_state": "FAILED", "verification_passed": False},
                "st-unverified": {
                    "internal_state": "SUCCEEDED",
                    "verification_passed": True,
                    "integration_status": "INTEGRATED",
                    "post_integration_verification_status": "VERIFICATION_FAILED",
                },
            }
            state["ready_queue"] = []
            scheduler.save_state_atomic(state)

            engine = AutonomousOrchestrationEngine(
                scheduler=scheduler,
                worker_adapter=FakeWorkerExecutionAdapter(),
            )
            res = engine.run_orchestration_cycle(max_waves=0)

            self.assertFalse(res["success"])
            self.assertEqual(res["terminal_status"], "MAX_WAVES_REACHED")
            self.assertIn("ERR_MAX_WAVES_REACHED_INCOMPLETE_DELIVERY", res["error"])
            for task_id in state["task_states"]:
                self.assertIn(task_id, res["incomplete_task_ids"])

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
        """7. Post-integration verification failure aborts the merge, sets NEEDS_REVIEW, and blocks downstream tasks."""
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
                self.assertEqual(state["task_states"]["st-01"]["integration_status"], "NEEDS_REVIEW")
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
                self.assertTrue(res["success"], res)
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

            approval_output = self._approve_subtask(scheduler)
            manifest, claim_error = scheduler.claim_approval_manifest()
            self.assertIsNotNone(manifest)
            self.assertIsNone(claim_error)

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
            self.assertTrue(approval_manifest.exists())
            self.assertEqual(approval_output.count("to authorize this plan and sign the manifest:"), 1)
            state = scheduler.load_state()
            self.assertEqual(state["task_states"]["st-01"]["internal_state"], "VERIFIED_INTEGRATED")

    def test_15_missing_approval_claim_fails_closed(self):
        """15. Orchestration without an approval manifest cannot claim authorization."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline.md")
            approval_manifest = scheduler.work_dir / ".approval_manifest.json"
            if approval_manifest.exists():
                approval_manifest.unlink()

            manifest, err = scheduler.claim_approval_manifest()
            self.assertIsNone(manifest)
            self.assertIn("ERR_APPROVAL_MANIFEST_MISSING", err)

    def test_16_single_approval_invalid_confirmation(self):
        """16. Incorrect confirmation phrase raises ERR_APPROVAL_REJECTED."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline.md")
            approval_manifest = scheduler.work_dir / ".approval_manifest.json"
            if approval_manifest.exists():
                approval_manifest.unlink()

            output_stream = io.StringIO()
            from scripts.review_plan import init_plan_review
            from scripts.schedule_task_dag import generate_iad_document
            generate_iad_document(scheduler.work_dir)
            rp, rerr = init_plan_review(scheduler.work_dir, scheduler.repo_root, reviewer="Test Reviewer")
            self.assertIsNone(rerr)
            rp.write_text(
                rp.read_text(encoding="utf-8").replace("`PENDING`", "`READY_FOR_APPROVAL`", 1),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError) as ctx:
                sign_manifest_with_user_confirmation(
                    work_dir=scheduler.work_dir,
                    user_secret=DEFAULT_TEST_SECRET,
                    interactive=True,
                    input_stream=io.StringIO("WRONG_CHALLENGE\n"),
                    output_stream=output_stream,
                    repo_root=Path(tmpdir),
                    overwrite=True,
                    branch_slug=scheduler.branch_slug,
                    max_workers=scheduler.max_workers,
                    run_id=scheduler.run_id,
                )
            self.assertIn("ERR_APPROVAL_REJECTED", str(ctx.exception))

    def test_17_approval_binding_branch_mismatch(self):
        """17. Changing branch slug between approval manifest and scheduler rejects approval validation."""
        with tempfile.TemporaryDirectory() as tmpdir:
            head = self._init_git_repo(tmpdir)
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline.md")
            self._approve_subtask(scheduler)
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
            self._approve_subtask(scheduler)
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
            self._approve_subtask(scheduler)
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

            self._approve_subtask(scheduler)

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
            self._approve_subtask(scheduler1)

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
            self._approve_subtask(scheduler1)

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
            self.assertFalse(res["success"])
            self.assertEqual(res["terminal_status"], "COMPLETED_OR_BLOCKED")
            self.assertIn("st-01", res["incomplete_task_ids"])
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
            self._approve_subtask(scheduler)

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
            self._approve_subtask(scheduler)

            executed_dirs = []
            def fake_worker(ctx, timeout):
                executed_dirs.append(ctx["working_directory"])
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

            adapter = FakeWorkerExecutionAdapter(behavior_map={"st-01": fake_worker})
            engine = AutonomousOrchestrationEngine(scheduler=scheduler, worker_adapter=adapter)

            res = engine.run_orchestration_cycle(max_waves=2)
            self.assertFalse(res["success"])
            self.assertIn("st-01", res["incomplete_task_ids"])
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

    def _update_worktree_config(self, repo_dir, updates):
        import subprocess
        cfg_path = Path(repo_dir) / "ai" / "project" / "config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["worktree"].update(updates)
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        st = subprocess.run(["git", "status", "--porcelain"], cwd=repo_dir, check=True, capture_output=True, text=True)
        if st.stdout.strip():
            subprocess.run(["git", "add", "ai/project/config.json"], cwd=repo_dir, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "Update worktree policy"], cwd=repo_dir, check=True, capture_output=True)

    def test_75_auto_cleanup_and_branch_retirement_when_auth_not_required(self):
        """75. Automatic cleanup and conservative git branch -d retirement run on completion when auth is not required."""
        import subprocess
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            self._update_worktree_config(tmpdir, {"cleanup_require_operator_auth": False})
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline.md")
            exp_branch = scheduler._get_expected_branch_name("st-01")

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
            t_state = res["task_states"]["st-01"]
            self.assertEqual(t_state["internal_state"], "VERIFIED_INTEGRATED")
            self.assertEqual(t_state["cleanup_status"], "CLEANUP_COMPLETED")
            self.assertEqual(t_state["branch_retirement_status"], "BRANCH_RETIRED")
            self.assertFalse(Path(t_state["worktree_path"]).exists())

            ref_proc = subprocess.run(
                ["git", "show-ref", "--verify", f"refs/heads/{exp_branch}"],
                cwd=tmpdir,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(ref_proc.returncode, 0, f"Verified integrated branch {exp_branch} should be retired!")

            report = json.loads((scheduler.work_dir / "execution_report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["tasks_summary"][0]["cleanup_status"], "CLEANUP_COMPLETED")
            self.assertEqual(report["tasks_summary"][0]["branch_retirement_status"], "BRANCH_RETIRED")

    def test_76_auto_cleanup_disabled_preserves_worktree_and_branch(self):
        """76. Setting worktree.auto_cleanup_on_completion=false skips automatic cleanup and preserves worktree & branch."""
        import subprocess
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            self._update_worktree_config(
                tmpdir,
                {"cleanup_require_operator_auth": False, "auto_cleanup_on_completion": False},
            )
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline.md")
            exp_branch = scheduler._get_expected_branch_name("st-01")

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
            t_state = res["task_states"]["st-01"]
            self.assertEqual(t_state["cleanup_status"], "CLEANUP_PENDING")
            self.assertTrue(Path(t_state["worktree_path"]).exists())

            ref_proc = subprocess.run(
                ["git", "show-ref", "--verify", f"refs/heads/{exp_branch}"],
                cwd=tmpdir,
                capture_output=True,
                text=True,
            )
            self.assertEqual(ref_proc.returncode, 0)

    def test_77_interactive_and_noninteractive_respect_cleanup_require_operator_auth(self):
        """77. Both interactive and non-interactive approval flows respect configured cleanup_require_operator_auth."""
        for require_auth in (False, True):
            with tempfile.TemporaryDirectory() as tmpdir:
                self._init_git_repo(tmpdir)
                self._update_worktree_config(tmpdir, {"cleanup_require_operator_auth": require_auth})
                scheduler = self._setup_subtask(tmpdir, "st-01", "outline.md")
                scheduler.load_state()
                approval_manifest = scheduler.work_dir / ".approval_manifest.json"
                if approval_manifest.exists():
                    approval_manifest.unlink()

                self._approve_subtask(scheduler)
                manifest, claim_error = scheduler.claim_approval_manifest()
                self.assertIsNotNone(manifest)
                self.assertIsNone(claim_error)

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
                t_state = res["task_states"]["st-01"]
                if require_auth:
                    self.assertEqual(t_state["cleanup_status"], "CLEANUP_PENDING")
                    self.assertTrue(Path(t_state["worktree_path"]).exists())
                else:
                    self.assertEqual(t_state["cleanup_status"], "CLEANUP_COMPLETED")
                    self.assertEqual(t_state["branch_retirement_status"], "BRANCH_RETIRED")
                    self.assertFalse(Path(t_state["worktree_path"]).exists())

    def test_78_crashed_worker_recovery_quarantines_dirty_worktree_and_blocks_dependents(self):
        """78. Crashed IN_PROGRESS task with dead host PID recovers to UNKNOWN_TERMINATION, blocks dependents, and quarantines dirty worktree."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline1.md")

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

            generate_iad_document(scheduler.work_dir)
            iad_hash = compute_iad_document_hash(scheduler.work_dir)
            coord_head, _ = _get_repo_head(Path(tmpdir))
            p_hash = compute_plan_hash(scheduler.work_dir / "plan.md")
            st_manifests = {
                "st-01": compute_subtask_manifest_signature(scheduler.subtasks_dir / "st-01" / "plan.md", "st-01"),
                "st-02": compute_subtask_manifest_signature(st_dir2 / "plan.md", "st-02"),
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
                "run_id": scheduler.run_id, "subtask_manifests": st_manifests,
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
                "approval_record": {
                    "status": "APPROVED", "approver": "User", "user_approval_signature": sig,
                    "approved_utc": app_utc, "expires_utc": exp_utc, "nonce": n,
                },
            }
            (scheduler.work_dir / ".approval_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

            # Provision st-01 worktree and simulate mid-execution crash with dirty evidence and dead host PID
            scheduler.schedule_next_wave()
            state = scheduler.load_state()
            wt1 = Path(state["task_states"]["st-01"]["worktree_path"]).resolve()
            (wt1 / "crashed_partial.txt").write_text("partial crash output\n", encoding="utf-8")
            state["task_states"]["st-01"]["internal_state"] = "IN_PROGRESS"
            state["task_states"]["st-01"]["coordinator_host_pid"] = 999999999
            scheduler.save_state_atomic(state)

            adapter = FakeWorkerExecutionAdapter()
            verifier = CoordinatorVerifier(repo_root=Path(tmpdir), override_commands=[[sys.executable, "-c", "import sys; sys.exit(0)"]])
            engine = AutonomousOrchestrationEngine(scheduler=scheduler, worker_adapter=adapter, verifier=verifier)
            engine.cleaner.grant_operator_authorization("st-01")

            res = engine.run_orchestration_cycle(max_waves=5)
            self.assertFalse(res["success"])
            self.assertIn("st-01", res["incomplete_task_ids"])
            self.assertIn("st-02", res["incomplete_task_ids"])
            t1 = res["task_states"]["st-01"]
            t2 = res["task_states"]["st-02"]
            self.assertEqual(t1["internal_state"], "UNKNOWN_TERMINATION")
            self.assertEqual(t2["internal_state"], "BLOCKED")
            self.assertEqual(t1["cleanup_status"], "CLEANUP_NEEDS_REVIEW")
            self.assertTrue((wt1 / "crashed_partial.txt").exists())

    def test_79_post_integration_verification_failure_quarantines_worktree_and_preserves_branch(self):
        """79. Verification failure with auto-cleanup enabled quarantines NEEDS_REVIEW worktree and retains its branch."""
        import subprocess
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline.md")
            exp_branch = scheduler._get_expected_branch_name("st-01")

            def fake_worker(ctx, timeout):
                wt_path = Path(ctx["working_directory"])
                wt_path.parent.mkdir(parents=True, exist_ok=True)
                (wt_path / "outline.md").write_text("# Outline Content\n", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

            adapter = FakeWorkerExecutionAdapter(behavior_map={"st-01": fake_worker})
            verifier = CoordinatorVerifier(repo_root=Path(tmpdir), override_commands=[[sys.executable, "-c", "import sys; sys.exit(1)"]])
            engine = AutonomousOrchestrationEngine(scheduler=scheduler, worker_adapter=adapter, verifier=verifier)
            engine.cleaner.grant_operator_authorization("st-01")

            res = engine.run_orchestration_cycle(max_waves=5)
            self.assertFalse(res["success"])
            self.assertEqual(res["terminal_status"], "NEEDS_REVIEW")
            t1 = res["task_states"]["st-01"]
            self.assertEqual(t1["internal_state"], "NEEDS_REVIEW")
            self.assertEqual(t1["cleanup_status"], "CLEANUP_NEEDS_REVIEW")
            self.assertTrue(Path(t1["worktree_path"]).exists())

            ref_proc = subprocess.run(
                ["git", "show-ref", "--verify", f"refs/heads/{exp_branch}"],
                cwd=tmpdir,
                capture_output=True,
                text=True,
            )
            self.assertEqual(ref_proc.returncode, 0, "Quarantined NEEDS_REVIEW branch must remain intact!")

    def test_80_mid_wave_exception_recovers_cleans_verified_quarantines_uncertain_and_persists_reports(self):
        """80. Unexpected mid-wave exception runs recovery, cleanup/quarantine, and report persistence without masking the error."""
        import subprocess
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            self._update_worktree_config(
                tmpdir,
                {"auto_cleanup_on_completion": True, "retire_integrated_branches": True},
            )
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline1.md")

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

            generate_iad_document(scheduler.work_dir)
            iad_hash = compute_iad_document_hash(scheduler.work_dir)
            coord_head, _ = _get_repo_head(Path(tmpdir))
            p_hash = compute_plan_hash(scheduler.work_dir / "plan.md")
            st_manifests = {
                "st-01": compute_subtask_manifest_signature(scheduler.subtasks_dir / "st-01" / "plan.md", "st-01"),
                "st-02": compute_subtask_manifest_signature(st_dir2 / "plan.md", "st-02"),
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
                "run_id": scheduler.run_id, "subtask_manifests": st_manifests,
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
                "approval_record": {
                    "status": "APPROVED", "approver": "User", "user_approval_signature": sig,
                    "approved_utc": app_utc, "expires_utc": exp_utc, "nonce": n,
                },
            }
            (scheduler.work_dir / ".approval_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

            def fake_worker(ctx, timeout):
                wt_path = Path(ctx["working_directory"])
                wt_path.parent.mkdir(parents=True, exist_ok=True)
                if ctx["task_id"] == "st-01":
                    (wt_path / "outline1.md").write_text("# Outline 1\n", encoding="utf-8")
                    return WorkerExecutionResult(exit_code=0, completion_claimed=True)
                (wt_path / "outline2.md").write_text("# Partial Outline 2\n", encoding="utf-8")
                raise RuntimeError("Unexpected mid-wave worker explosion")

            adapter = FakeWorkerExecutionAdapter(behavior_map={"st-01": fake_worker, "st-02": fake_worker})
            verifier = CoordinatorVerifier(repo_root=Path(tmpdir), override_commands=[[sys.executable, "-c", "import sys; sys.exit(0)"]])
            engine = AutonomousOrchestrationEngine(scheduler=scheduler, worker_adapter=adapter, verifier=verifier)
            engine.cleaner.grant_operator_authorization("st-01")
            engine.cleaner.grant_operator_authorization("st-02")

            with self.assertRaises(RuntimeError) as ctx_err:
                engine.run_orchestration_cycle(max_waves=5)
            self.assertIn("Unexpected mid-wave worker explosion", str(ctx_err.exception))

            post_state = scheduler.load_state()["task_states"]
            t1, t2 = post_state["st-01"], post_state["st-02"]
            self.assertEqual(t1["internal_state"], "VERIFIED_INTEGRATED")
            self.assertEqual(t1["cleanup_status"], "CLEANUP_COMPLETED")
            self.assertEqual(t1["branch_retirement_status"], "BRANCH_RETIRED")
            self.assertFalse(Path(t1["worktree_path"]).exists())

            self.assertEqual(t2["internal_state"], "UNKNOWN_TERMINATION")
            self.assertEqual(t2["cleanup_status"], "CLEANUP_NEEDS_REVIEW")
            self.assertTrue((Path(t2["worktree_path"]) / "outline2.md").exists())

            branch2 = scheduler._get_expected_branch_name("st-02")
            ref2 = subprocess.run(
                ["git", "show-ref", "--verify", f"refs/heads/{branch2}"],
                cwd=tmpdir, capture_output=True, text=True,
            )
            self.assertEqual(ref2.returncode, 0, "Uncertain quarantined branch must remain intact")

            report_json = json.loads((scheduler.work_dir / "execution_report.json").read_text(encoding="utf-8"))
            by_id = {item["task_id"]: item for item in report_json["tasks_summary"]}
            self.assertEqual(by_id["st-01"]["cleanup_status"], "CLEANUP_COMPLETED")
            self.assertEqual(by_id["st-01"]["branch_retirement_status"], "BRANCH_RETIRED")
            self.assertEqual(by_id["st-02"]["cleanup_status"], "CLEANUP_NEEDS_REVIEW")

    def test_81_cleanup_and_report_failures_stay_visible_and_fail_closed(self):
        """81. Secondary cleanup and report errors fail closed into CLEANUP_NEEDS_REVIEW and remain visible without masking original error."""
        import subprocess
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline.md")
            exp_branch = scheduler._get_expected_branch_name("st-01")

            # Authorize and provision st-01; simulate st-01 entering IN_PROGRESS during wave 1 before crash
            scheduler.schedule_next_wave()
            state_pre = scheduler.load_state()
            wt1 = Path(state_pre["task_states"]["st-01"]["worktree_path"]).resolve()
            (wt1 / "outline.md").write_text("# Unsaved work\n", encoding="utf-8")

            adapter = FakeWorkerExecutionAdapter()
            verifier = CoordinatorVerifier(repo_root=Path(tmpdir), override_commands=[[sys.executable, "-c", "import sys; sys.exit(0)"]])
            engine = AutonomousOrchestrationEngine(scheduler=scheduler, worker_adapter=adapter, verifier=verifier)
            engine.cleaner.grant_operator_authorization("st-01")

            def crash_mid_run_cycle():
                st_doc = scheduler.load_state()
                st_doc["task_states"]["st-01"]["internal_state"] = "IN_PROGRESS"
                st_doc["task_states"]["st-01"]["coordinator_host_pid"] = os.getpid()
                scheduler.save_state_atomic(st_doc)
                raise RuntimeError("Original wave boom")

            with unittest.mock.patch.object(
                engine.worker_runner, "run_cycle", side_effect=crash_mid_run_cycle
            ), unittest.mock.patch.object(
                engine.cleaner, "cleanup_or_quarantine_terminal_worktree", side_effect=RuntimeError("Cleanup adapter crash")
            ), unittest.mock.patch.object(
                engine.reporter, "generate_and_persist_reports", side_effect=OSError("Report disk full")
            ), self.assertLogs("scripts.autonomous_orchestration_engine", level="ERROR") as log_ctx:
                with self.assertRaises(RuntimeError) as err_ctx:
                    engine.run_orchestration_cycle(max_waves=5)

            self.assertIn("Original wave boom", str(err_ctx.exception))
            joined_logs = "\n".join(log_ctx.output)
            self.assertIn("Cleanup adapter crash", joined_logs)
            self.assertIn("Report disk full", joined_logs)

            t1 = scheduler.load_state()["task_states"]["st-01"]
            self.assertEqual(t1["internal_state"], "UNKNOWN_TERMINATION")
            self.assertEqual(t1["cleanup_status"], "CLEANUP_NEEDS_REVIEW")
            self.assertIn("ERR_WORKTREE_CLEANUP_EXCEPTION", t1.get("cleanup_error_summary", ""))
            self.assertTrue((wt1 / "outline.md").exists(), "Worktree evidence must never be removed on cleanup exception")

            ref_proc = subprocess.run(
                ["git", "show-ref", "--verify", f"refs/heads/{exp_branch}"],
                cwd=tmpdir, capture_output=True, text=True,
            )
            self.assertEqual(ref_proc.returncode, 0, "Branch must never be retired on cleanup exception")

    def _sign_multi_subtask_manifest(self, scheduler, task_ids):
        generate_iad_document(scheduler.work_dir)
        iad_hash = compute_iad_document_hash(scheduler.work_dir)
        coord_head, _ = _get_repo_head(scheduler.repo_root)
        p_hash = compute_plan_hash(scheduler.work_dir / "plan.md")
        st_manifests = {
            tid: compute_subtask_manifest_signature(scheduler.subtasks_dir / tid / "plan.md", tid)
            for tid in task_ids
        }
        now = datetime.datetime.now(datetime.timezone.utc)
        app_utc = now.isoformat()
        exp_utc = (now + datetime.timedelta(seconds=86400)).isoformat()
        n = uuid.uuid4().hex
        can_man = {
            "approver": "User",
            "approved_utc": app_utc,
            "expires_utc": exp_utc,
            "nonce": n,
            "parent_plan_hash": p_hash,
            "schema_version": "2.1.0",
            "iad_document_hash": iad_hash,
            "branch_slug": scheduler.branch_slug,
            "coordinator_head": coord_head or "",
            "max_workers": scheduler.max_workers,
            "run_id": scheduler.run_id,
            "subtask_manifests": st_manifests,
        }
        can_bytes = json.dumps(can_man, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        m_hash = hashlib.sha256(can_bytes).hexdigest()
        secret_bytes = validate_and_decode_approval_secret(DEFAULT_TEST_SECRET)
        sig = hmac.new(secret_bytes, m_hash.encode("utf-8"), hashlib.sha256).hexdigest()
        manifest = {
            "schema_version": "2.1.0",
            "parent_plan_hash": p_hash,
            "branch_slug": scheduler.branch_slug,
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
                "nonce": n,
            },
        }
        (scheduler.work_dir / ".approval_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    def test_82_cancelled_subtask_reclaims_clean_and_quarantines_dirty_worktree(self):
        """82. Engine cycle reclaims clean CANCELLED worktrees (retaining branch) and quarantines dirty CANCELLED worktrees."""
        import subprocess
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            self._update_worktree_config(tmpdir, {"auto_cleanup_on_completion": True})
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline1.md")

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
            self._sign_multi_subtask_manifest(scheduler, ["st-01", "st-02"])

            scheduler.schedule_next_wave()
            state = scheduler.load_state()
            wt1 = Path(state["task_states"]["st-01"]["worktree_path"]).resolve()
            wt2 = Path(state["task_states"]["st-02"]["worktree_path"]).resolve()
            (wt2 / "cancelled_wip.txt").write_text("WIP before cancel\n", encoding="utf-8")

            for tid in ("st-01", "st-02"):
                state["task_states"][tid]["internal_state"] = "CANCELLED"
                state["task_states"][tid]["worker_process_termination"] = {
                    "containment_status": "CONTAINED",
                    "exit_code": -15,
                    "process_tree_reaped": True,
                }
            state["ready_queue"] = []
            scheduler.save_state_atomic(state)

            adapter = FakeWorkerExecutionAdapter()
            verifier = CoordinatorVerifier(repo_root=Path(tmpdir), override_commands=[[sys.executable, "-c", "import sys; sys.exit(0)"]])
            engine = AutonomousOrchestrationEngine(scheduler=scheduler, worker_adapter=adapter, verifier=verifier)
            engine.cleaner.grant_operator_authorization("st-01")
            engine.cleaner.grant_operator_authorization("st-02")

            res = engine.run_orchestration_cycle(max_waves=5)
            self.assertFalse(res["success"])
            self.assertIn("st-01", res["incomplete_task_ids"])
            self.assertIn("st-02", res["incomplete_task_ids"])
            t1 = res["task_states"]["st-01"]
            t2 = res["task_states"]["st-02"]

            self.assertEqual(t1["cleanup_status"], "CLEANUP_COMPLETED")
            self.assertEqual(t1["branch_retirement_status"], "RETAINED_NOT_INTEGRATED")
            self.assertFalse(wt1.exists())

            self.assertEqual(t2["cleanup_status"], "CLEANUP_NEEDS_REVIEW")
            self.assertTrue((wt2 / "cancelled_wip.txt").exists())

            for tid in ("st-01", "st-02"):
                br = scheduler._get_expected_branch_name(tid)
                ref_proc = subprocess.run(["git", "show-ref", "--verify", f"refs/heads/{br}"], cwd=tmpdir, capture_output=True)
                self.assertEqual(ref_proc.returncode, 0, f"Cancelled non-integrated branch {br} must remain intact")

            report = json.loads((scheduler.work_dir / "execution_report.json").read_text(encoding="utf-8"))
            by_id = {item["task_id"]: item for item in report["tasks_summary"]}
            self.assertEqual(by_id["st-01"]["cleanup_status"], "CLEANUP_COMPLETED")
            self.assertEqual(by_id["st-02"]["cleanup_status"], "CLEANUP_NEEDS_REVIEW")

    def test_83_timed_out_worker_quarantines_dirty_and_uncertain_reclaims_clean(self):
        """83. Timed-out workers preserve dirty or uncertain worktrees, block dependents, and reclaim clean contained timeouts."""
        import subprocess
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            self._update_worktree_config(tmpdir, {"auto_cleanup_on_completion": True, "max_workers": 3})
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline1.md")

            for tid, deps, af in (
                ("st-02", "st-01", "outline2.md"),
                ("st-03", "None", "outline3.md"),
                ("st-04", "None", "outline4.md"),
            ):
                st_dir = scheduler.subtasks_dir / tid
                st_dir.mkdir(parents=True, exist_ok=True)
                (st_dir / "plan.md").write_text(f"""# Subtask Plan - {tid}
## Goal
Create {af}
## Category
Category A (Independent)
## Depends On
- {deps}
## Allowed Files
- {af}
## Forbidden Files
- None
## Workspace Isolation Strategy
Git worktree
## Verification Commands
- `python3 -c "import pathlib; assert pathlib.Path('{af}').exists()"`
""", encoding="utf-8")

            self._sign_multi_subtask_manifest(scheduler, ["st-01", "st-02", "st-03", "st-04"])

            def timeout_dirty(ctx, timeout):
                wt = Path(ctx["working_directory"])
                (wt / "partial_timeout.txt").write_text("partial work before timeout\n", encoding="utf-8")
                return WorkerExecutionResult(
                    exit_code=124,
                    timed_out=True,
                    terminated_confirmed=True,
                    terminated_uncertain=False,
                    error_message="Timed out with partial output",
                )

            def timeout_clean_contained(ctx, timeout):
                return WorkerExecutionResult(
                    exit_code=124,
                    timed_out=True,
                    terminated_confirmed=True,
                    terminated_uncertain=False,
                    error_message="Clean contained timeout",
                )

            def timeout_clean_uncertain(ctx, timeout):
                return WorkerExecutionResult(
                    exit_code=124,
                    timed_out=True,
                    terminated_confirmed=False,
                    terminated_uncertain=True,
                    error_message="Uncertain process termination on timeout",
                )

            adapter = FakeWorkerExecutionAdapter(behavior_map={
                "st-01": timeout_dirty,
                "st-03": timeout_clean_contained,
                "st-04": timeout_clean_uncertain,
            })
            verifier = CoordinatorVerifier(repo_root=Path(tmpdir), override_commands=[[sys.executable, "-c", "import sys; sys.exit(0)"]])
            engine = AutonomousOrchestrationEngine(scheduler=scheduler, worker_adapter=adapter, verifier=verifier)
            for tid in ("st-01", "st-02", "st-03", "st-04"):
                engine.cleaner.grant_operator_authorization(tid)

            res = engine.run_orchestration_cycle(max_waves=5)
            self.assertFalse(res["success"])
            self.assertIn("st-01", res["incomplete_task_ids"])
            self.assertIn("st-02", res["incomplete_task_ids"])
            self.assertIn("st-03", res["incomplete_task_ids"])
            self.assertIn("st-04", res["incomplete_task_ids"])
            t1 = res["task_states"]["st-01"]
            t2 = res["task_states"]["st-02"]
            t3 = res["task_states"]["st-03"]
            t4 = res["task_states"]["st-04"]

            # Dirty timed-out worktree quarantined; dependent blocked
            self.assertEqual(t1["internal_state"], "UNKNOWN_TERMINATION")
            self.assertEqual(t1["cleanup_status"], "CLEANUP_NEEDS_REVIEW")
            self.assertTrue((Path(t1["worktree_path"]) / "partial_timeout.txt").exists())
            self.assertEqual(t2["internal_state"], "BLOCKED")

            # Clean contained timeout reclaimed, branch retained
            self.assertEqual(t3["internal_state"], "UNKNOWN_TERMINATION")
            self.assertEqual(t3["cleanup_status"], "CLEANUP_COMPLETED")
            self.assertEqual(t3["branch_retirement_status"], "RETAINED_NOT_INTEGRATED")
            self.assertFalse(Path(t3["worktree_path"]).exists())

            # Clean uncertain-termination timeout quarantined, worktree preserved
            self.assertEqual(t4["internal_state"], "UNKNOWN_TERMINATION")
            self.assertEqual(t4["cleanup_status"], "CLEANUP_NEEDS_REVIEW")
            self.assertTrue(Path(t4["worktree_path"]).exists())

            for tid in ("st-01", "st-03", "st-04"):
                br = scheduler._get_expected_branch_name(tid)
                ref_proc = subprocess.run(["git", "show-ref", "--verify", f"refs/heads/{br}"], cwd=tmpdir, capture_output=True)
                self.assertEqual(ref_proc.returncode, 0, f"Timed-out non-integrated branch {br} must be retained")

    def test_84_concurrent_multi_worker_auto_cleanup_and_atomic_reporting(self):
        """84. Concurrent multi-worker subtasks integrate, auto-clean, retire branches via -d, and write atomic execution_report."""
        import subprocess
        import threading
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            self._update_worktree_config(
                tmpdir,
                {"auto_cleanup_on_completion": True, "retire_integrated_branches": True, "max_workers": 2},
            )
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline1.md")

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
            self._sign_multi_subtask_manifest(scheduler, ["st-01", "st-02"])

            seen_threads = set()
            def parallel_worker(ctx, timeout):
                seen_threads.add(threading.get_ident())
                wt = Path(ctx["working_directory"])
                target_name = "outline1.md" if ctx["task_id"] == "st-01" else "outline2.md"
                (wt / target_name).write_text(f"# {ctx['task_id']}\n", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

            adapter = FakeWorkerExecutionAdapter(behavior_map={"st-01": parallel_worker, "st-02": parallel_worker})
            verifier = CoordinatorVerifier(repo_root=Path(tmpdir), override_commands=[[sys.executable, "-c", "import sys; sys.exit(0)"]])
            engine = AutonomousOrchestrationEngine(scheduler=scheduler, worker_adapter=adapter, verifier=verifier)
            engine.cleaner.grant_operator_authorization("st-01")
            engine.cleaner.grant_operator_authorization("st-02")

            res = engine.run_orchestration_cycle(max_waves=5)
            self.assertTrue(res["success"])
            self.assertEqual(len(seen_threads), 2)

            for tid, fname in (("st-01", "outline1.md"), ("st-02", "outline2.md")):
                t_state = res["task_states"][tid]
                self.assertEqual(t_state["internal_state"], "VERIFIED_INTEGRATED")
                self.assertEqual(t_state["cleanup_status"], "CLEANUP_COMPLETED")
                self.assertEqual(t_state["branch_retirement_status"], "BRANCH_RETIRED")
                self.assertFalse(Path(t_state["worktree_path"]).exists())
                self.assertTrue((Path(tmpdir) / fname).exists())
                br = scheduler._get_expected_branch_name(tid)
                ref_proc = subprocess.run(["git", "show-ref", "--verify", f"refs/heads/{br}"], cwd=tmpdir, capture_output=True)
                self.assertNotEqual(ref_proc.returncode, 0, f"Verified integrated branch {br} should be retired")

            report = json.loads((scheduler.work_dir / "execution_report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["final_verdict"], "PASS_OPERATIONAL_WORKFLOW")
            self.assertEqual([t["cleanup_status"] for t in report["tasks_summary"]], ["CLEANUP_COMPLETED", "CLEANUP_COMPLETED"])
            self.assertEqual([t["branch_retirement_status"] for t in report["tasks_summary"]], ["BRANCH_RETIRED", "BRANCH_RETIRED"])
            self.assertEqual(list(scheduler.work_dir.glob(".execution_report.*.tmp")), [])

    def test_85_engine_startup_recovers_interrupted_cleanup_in_progress_and_pending(self):
        """85. Engine startup reconciles interrupted CLEANUP_IN_PROGRESS and executes eligible CLEANUP_PENDING safely."""
        import subprocess
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            self._update_worktree_config(
                tmpdir,
                {"auto_cleanup_on_completion": True, "retire_integrated_branches": True, "max_workers": 3},
            )
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline1.md")

            for tid, af in (("st-02", "outline2.md"), ("st-03", "outline3.md")):
                st_dir = scheduler.subtasks_dir / tid
                st_dir.mkdir(parents=True, exist_ok=True)
                (st_dir / "plan.md").write_text(f"""# Subtask Plan - {tid}
## Goal
Create {af}
## Category
Category A (Independent)
## Depends On
- None
## Allowed Files
- {af}
## Forbidden Files
- None
## Workspace Isolation Strategy
Git worktree
## Verification Commands
- `python3 -c "import pathlib; assert pathlib.Path('{af}').exists()"`
""", encoding="utf-8")
            self._sign_multi_subtask_manifest(scheduler, ["st-01", "st-02", "st-03"])

            def ok_worker(ctx, timeout):
                wt = Path(ctx["working_directory"])
                idx = ctx["task_id"].split("-")[-1].lstrip("0") or "1"
                (wt / f"outline{idx}.md").write_text(f"# {ctx['task_id']}\n", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

            # Run first engine cycle with auto_cleanup disabled in-memory so all 3 tasks verify-integrate cleanly
            from dataclasses import replace as dc_replace
            scheduler.project_config = dc_replace(
                scheduler.project_config,
                worktree=dc_replace(scheduler.project_config.worktree, auto_cleanup_on_completion=False),
            )
            adapter = FakeWorkerExecutionAdapter(behavior_map={"st-01": ok_worker, "st-02": ok_worker, "st-03": ok_worker})
            verifier = CoordinatorVerifier(repo_root=Path(tmpdir), override_commands=[[sys.executable, "-c", "import sys; sys.exit(0)"]])
            engine1 = AutonomousOrchestrationEngine(scheduler=scheduler, worker_adapter=adapter, verifier=verifier)
            res1 = engine1.run_orchestration_cycle(max_waves=5)
            self.assertTrue(res1["success"])

            # Simulate crash states:
            # st-01: CLEANUP_IN_PROGRESS where worktree was already removed from disk
            # st-02: CLEANUP_IN_PROGRESS where worktree is still on disk and has unpreserved dirty file
            # st-03: CLEANUP_PENDING clean verified worktree
            st_doc = scheduler.load_state()
            wt1 = Path(st_doc["task_states"]["st-01"]["worktree_path"]).resolve()
            wt2 = Path(st_doc["task_states"]["st-02"]["worktree_path"]).resolve()
            wt3 = Path(st_doc["task_states"]["st-03"]["worktree_path"]).resolve()
            subprocess.run(["git", "worktree", "remove", str(wt1)], cwd=tmpdir, capture_output=True, check=True)
            (wt2 / "dirty_evidence.txt").write_text("must not lose\n", encoding="utf-8")
            st_doc["task_states"]["st-01"]["cleanup_status"] = "CLEANUP_IN_PROGRESS"
            st_doc["task_states"]["st-02"]["cleanup_status"] = "CLEANUP_IN_PROGRESS"
            st_doc["task_states"]["st-03"]["cleanup_status"] = "CLEANUP_PENDING"
            scheduler.save_state_atomic(st_doc)

            # Fresh engine recovery reads committed config (auto_cleanup_on_completion=True) without changing HEAD
            scheduler2 = TaskScheduler(repo_root=tmpdir, branch_slug="test-slug", run_id=scheduler.run_id)
            scheduler2._test_user_secret = DEFAULT_TEST_SECRET
            engine2 = AutonomousOrchestrationEngine(scheduler=scheduler2, worker_adapter=adapter, verifier=verifier)

            for tid in ("st-01", "st-02", "st-03"):
                engine2.cleaner.grant_operator_authorization(tid)

            res2 = engine2.run_orchestration_cycle(max_waves=5)
            self.assertTrue(res2["success"])

            t1 = res2["task_states"]["st-01"]
            t2 = res2["task_states"]["st-02"]
            t3 = res2["task_states"]["st-03"]
            self.assertEqual(t1["cleanup_status"], "CLEANUP_COMPLETED")
            self.assertFalse(wt1.exists())
            self.assertEqual(t2["cleanup_status"], "CLEANUP_NEEDS_REVIEW")
            self.assertTrue((wt2 / "dirty_evidence.txt").exists())
            self.assertEqual(t3["cleanup_status"], "CLEANUP_COMPLETED")
            self.assertEqual(t3["branch_retirement_status"], "BRANCH_RETIRED")
            self.assertFalse(wt3.exists())

    def test_operator_cleanup_authorization_contract(self):
        """Regression test: Production policy defaults to cleanup_require_operator_auth=True; unauthorized cleanup is blocked and authorized cleanup succeeds."""
        import subprocess
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            self._update_worktree_config(tmpdir, {"auto_cleanup_on_completion": True, "retire_integrated_branches": True})
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline.md")

            # Verify production policy default is enabled
            self.assertTrue(scheduler.project_config.worktree.cleanup_require_operator_auth)

            def ok_worker(ctx, timeout):
                wt = Path(ctx["working_directory"])
                (wt / "outline.md").write_text("# Authorized Cleanup Test\n", encoding="utf-8")
                return WorkerExecutionResult(exit_code=0, completion_claimed=True)

            adapter = FakeWorkerExecutionAdapter(behavior_map={"st-01": ok_worker})
            verifier = CoordinatorVerifier(repo_root=Path(tmpdir), override_commands=[[sys.executable, "-c", "import sys; sys.exit(0)"]])
            engine = AutonomousOrchestrationEngine(scheduler=scheduler, worker_adapter=adapter, verifier=verifier)

            # Cycle 1: Unauthorized -> Cleanup blocked in CLEANUP_PENDING
            res1 = engine.run_orchestration_cycle(max_waves=5)
            self.assertTrue(res1["success"])
            t1 = res1["task_states"]["st-01"]
            self.assertEqual(t1["cleanup_status"], "CLEANUP_PENDING")
            self.assertTrue(Path(t1["worktree_path"]).exists())

            # Grant explicit operator authorization
            auth_rec = engine.cleaner.grant_operator_authorization("st-01")
            self.assertEqual(auth_rec["status"], "AUTHORIZED")

            # Cycle 2: Authorized -> Cleanup succeeds and retires branch
            cln_res = engine.cleaner.cleanup_or_quarantine_terminal_worktree("st-01")
            self.assertTrue(cln_res["success"])
            self.assertEqual(cln_res["cleanup_status"], "CLEANUP_COMPLETED")
            self.assertFalse(Path(t1["worktree_path"]).exists())

    def test_post_integration_verification_status_strict_gate(self):
        """Regression test: Cleanup is strictly rejected unless post_integration_verification_status is exactly 'VERIFIED_INTEGRATED'."""
        import subprocess
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            scheduler = self._setup_subtask(tmpdir, "st-01", "outline.md")
            ok_wt, wt_path = scheduler.setup_worktree("st-01")
            self.assertTrue(ok_wt)

            (Path(tmpdir) / "outline.md").write_text("# Outline\n", encoding="utf-8")
            subprocess.run(["git", "add", "outline.md"], cwd=tmpdir, check=True)
            subprocess.run(["git", "commit", "-m", "add outline"], cwd=tmpdir, check=True)
            coord_head, _ = _get_repo_head(Path(tmpdir))
            state = scheduler.load_state()
            state["coordinator_verified_head"] = coord_head
            t_info = state.setdefault("task_states", {}).setdefault("st-01", {})
            t_info["internal_state"] = "VERIFIED_INTEGRATED"
            t_info["integration_status"] = "INTEGRATED"
            t_info["task_commit_sha"] = coord_head
            t_info["verification_passed"] = True
            t_info["coordinator_verified_head"] = coord_head
            t_info["worktree_path"] = wt_path
            t_info["operator_cleanup_authorization"] = {"status": "AUTHORIZED"}
            t_info["dispatch_timestamp_utc"] = "2026-12-15T12:00:00.000000+00:00"
            t_info["task_commit_files"] = ["outline.md"]
            h = hashlib.sha256((Path(tmpdir) / "outline.md").read_bytes().replace(b"\r\n", b"\n")).hexdigest()
            t_info["task_commit_output_hashes"] = {"outline.md": h}
            t_info["agent_reported"] = {"completion_claimed": True}
            t_info["runtime_observed"] = {"verification_passed": True, "exit_code": 0}
            t_info["worker_process_termination"] = {
                "containment_status": "CONTAINED",
                "process_tree_reaped": True,
                "exit_code": 0,
            }

            from scripts.workspace_cleanup import WorkspaceCleanupEvaluator
            cleaner_eval = WorkspaceCleanupEvaluator(scheduler=scheduler)

            invalid_statuses = [None, "NOT_STARTED", "VERIFICATION_IN_PROGRESS", "SKIPPED", "VERIFICATION_FAILED", "VERIFICATION_ERROR", "UNKNOWN"]
            for st in invalid_statuses:
                t_info["post_integration_verification_status"] = st
                can_clean, reason = cleaner_eval.can_cleanup_worktree("st-01", state=state, require_operator_auth=True)
                self.assertFalse(can_clean, f"Cleanup should be rejected for post_integration_verification_status='{st}'")
                self.assertIn("Condition 4 Violation", reason)

            t_info["post_integration_verification_status"] = "VERIFIED_INTEGRATED"
            can_clean, reason = cleaner_eval.can_cleanup_worktree("st-01", state=state, require_operator_auth=True)
            self.assertTrue(can_clean, f"Cleanup should be allowed for VERIFIED_INTEGRATED: {reason}")

            # Regression: CRLF vs LF normalization validation for Condition 5 hash contract
            (Path(tmpdir) / "outline.md").write_bytes(b"# Outline\r\n")
            h_crlf = hashlib.sha256((Path(tmpdir) / "outline.md").read_bytes().replace(b"\r\n", b"\n")).hexdigest()
            t_info["task_commit_output_hashes"] = {"outline.md": h_crlf}
            can_clean_crlf, reason_crlf = cleaner_eval.can_cleanup_worktree("st-01", state=state, require_operator_auth=True)
            self.assertTrue(can_clean_crlf, f"Cleanup should succeed with CRLF input on outline.md due to normalization: {reason_crlf}")
