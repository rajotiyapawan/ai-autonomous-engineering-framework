# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Engineering Platform v2.0 — Unit and Integration Tests for CoordinatorIntegrationRunner

Tests Phase 2 & Phase 3 Coordinator-Owned Integration, Post-Integration Gradle Verification,
and Coordinator-Level Verified-HEAD Gate enforcement:
1. Discovery of committed worker tasks (task_commit_status == 'COMMITTED').
2. Independent delivery validation (commit SHA, commit object existence, branch ownership, Gate 1-4 pass).
3. Commit identity and ancestry validation (branch reachability, merge-base check).
4. Dependency-aware integration (DAG prerequisite readiness, fail closed if dependency unmet).
5. Coordinator-owned integration execution (orchestrate_coordinator_integration, --no-ff merge, HEAD advance).
6. Integration state and event recording (COORDINATOR_INTEGRATED, INTEGRATION_FAILED).
7. Interruption recovery and idempotency (already-ancestor handling, crash recovery).
8. Structured integration report generation.
9. Post-integration Gradle regression verification (CoordinatorGradleVerifier, HEAD consistency).
10. Transactional verification: failed verification aborts the merge and never marks INTEGRATED.
11. Coordinator-level verified-HEAD gate enforcement across HEAD advancements.
"""

import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import uuid
from pathlib import Path

from scripts.coordinate_integration import (
    CoordinatorVerifier,
    CoordinatorIntegrationReport,
    CoordinatorIntegrationRunner,
    PostIntegrationVerificationResult,
)
from scripts.schedule_task_dag import (
    TaskScheduler,
    compute_event_id,
    compute_payload_hash,
    generate_iad_document,
    compute_iad_document_hash,
    validate_and_decode_approval_secret,
    _get_repo_head
)


class TestCoordinatorIntegrationRunner(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="test_coord_integration_")
        self.repo_root = Path(self.test_dir).resolve()
        self.branch_slug = "test_branch_coord"
        self.work_dir = self.repo_root / "ai" / "work" / self.branch_slug
        self.subtasks_dir = self.work_dir / "subtasks"
        self.subtasks_dir.mkdir(parents=True, exist_ok=True)

        # Initialize Git repository
        import subprocess
        subprocess.run(["git", "init"], cwd=self.repo_root, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.name", "Test Coordinator"], cwd=self.repo_root, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.email", "coord@example.com"], cwd=self.repo_root, capture_output=True, check=True)

        # Initial commit on main branch
        readme = self.repo_root / "README.md"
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
            target = self.repo_root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                target.write_text(f"# {target.name}\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md", *gov_files], cwd=self.repo_root, capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=self.repo_root, capture_output=True, check=True)

        self.plan_path = self.work_dir / "plan.md"
        self._write_parent_plan()

        self.verification_token = "b" * 64
        self.scheduler = TaskScheduler(repo_root=str(self.repo_root), branch_slug=self.branch_slug)
        self.scheduler.set_verification_token(self.verification_token)

    def tearDown(self):
        if hasattr(self, "scheduler") and self.scheduler:
            self.scheduler.close()
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def _write_parent_plan(self):
        content = """# Parent Plan
## Goal
Test Integration Goal

## Requirements & Constraints
- [REQ-001] Requirement 1

## Out of Scope
None

## Baseline (pre-existing changes)
None

## Proposed Changes
None

## Task Decomposition & Parallelization Strategy
| Subtask ID | Category | Target Scope / Files | Depends On | Isolation Strategy | Rationale & Independence Evidence |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `st-01` | Category A (Independent) | `target1.txt` | None | Git worktree | Independent file |
| `st-02` | Category B (Independent) | `target2.txt` | None | Git worktree | Independent file |
| `st-03` | Category C (Dependent) | `target3.txt` | `st-01` | Git worktree | Consumes st-01 |

## Production Changes
None

## Found, Not Changed
None

## Ask-First Items
None

## Testing Plan & Proof-of-Failure Log
None

## Risks & Open Questions
None

## Phased Execution Plan
### Phase 1: Execution

## Approval Log
- Approved
"""
        self.plan_path.write_text(content, encoding="utf-8")

    def _write_subtask_plan(self, task_id="st-01", allowed_file="target1.txt", depends_on="None"):
        st_dir = self.subtasks_dir / task_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"
        ver_cmd = f"python3 -c \"from pathlib import Path; assert Path('{allowed_file}').exists()\""

        content = f"""# Subtask Plan - {task_id}

Category: Category A (Independent)
Depends On: {depends_on}
Allowed Files: {allowed_file}
Forbidden Files: README.md
Workspace Isolation: Git worktree
Verification Commands: {ver_cmd}

## Goal
Subtask goal for {task_id}
"""
        st_plan.write_text(content, encoding="utf-8")

    def _write_approval_manifest(self, max_workers=None):
        import hashlib, hmac, datetime
        parent_hash = self.scheduler._compute_plan_hash(self.plan_path)

        generate_iad_document(self.work_dir)
        iad_hash = compute_iad_document_hash(self.work_dir)
        coord_head, _ = _get_repo_head(self.repo_root)

        subtask_manifests = {}
        for st_dir in self.subtasks_dir.iterdir():
            if st_dir.is_dir() and not st_dir.name.startswith("."):
                st_plan = st_dir / "plan.md"
                if st_plan.exists():
                    subtask_manifests[st_dir.name] = self.scheduler._compute_subtask_manifest_signature(st_plan, task_id=st_dir.name)

        now = datetime.datetime.now(datetime.timezone.utc)
        app_utc = now.isoformat()
        exp_utc = (now + datetime.timedelta(days=1)).isoformat()
        nonce = "abcdef1234567890abcdef1234567890"
        workers_val = max_workers if max_workers is not None else self.scheduler.max_workers

        canonical = {
            "approver": "User",
            "approved_utc": app_utc,
            "branch_slug": self.scheduler.branch_slug,
            "coordinator_head": coord_head or "",
            "expires_utc": exp_utc,
            "iad_document_hash": iad_hash,
            "max_workers": int(workers_val),
            "nonce": nonce,
            "parent_plan_hash": parent_hash,
            "run_id": self.scheduler.run_id,
            "schema_version": "2.1.0",
            "subtask_manifests": subtask_manifests
        }
        manifest_bytes = json.dumps(canonical, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode("utf-8")
        manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()

        secret_bytes = validate_and_decode_approval_secret(self.verification_token)
        sig = hmac.new(secret_bytes, manifest_hash.encode("utf-8"), hashlib.sha256).hexdigest()

        data = {
            "schema_version": "2.1.0",
            "parent_plan_hash": parent_hash,
            "branch_slug": self.scheduler.branch_slug,
            "coordinator_head": coord_head or "",
            "iad_document_hash": iad_hash,
            "max_workers": int(workers_val),
            "run_id": self.scheduler.run_id,
            "subtask_manifests": subtask_manifests,
            "approval_record": {
                "status": "APPROVED",
                "approver": "User",
                "user_approval_signature": sig,
                "approved_utc": app_utc,
                "expires_utc": exp_utc,
                "nonce": nonce
            }
        }
        manifest_path = self.work_dir / ".approval_manifest.json"
        manifest_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def _setup_and_commit_worker_subtask(self, task_id="st-01", allowed_file="target1.txt", depends_on="None"):
        """Helper to create, execute, and commit a valid worker subtask in its worktree."""
        self._write_subtask_plan(task_id, allowed_file, depends_on=depends_on)
        self._write_approval_manifest()

        # Provision worktree
        state = self.scheduler.schedule_next_wave()
        t_info = state.get("task_states", {}).get(task_id, {})
        wt_path_str = t_info.get("worktree_path")
        if not wt_path_str or not Path(wt_path_str).exists():
            wt_ok, wt_msg = self.scheduler.setup_worktree(task_id)
            state = self.scheduler.load_state()
            t_info = state.get("task_states", {}).get(task_id, {})
            wt_path_str = t_info.get("worktree_path")

        if wt_path_str and Path(wt_path_str).exists():
            wt_dir = Path(wt_path_str).resolve()
        else:
            wt_dir = self.scheduler._resolve_worktree_path(task_id).resolve()
            wt_dir.mkdir(parents=True, exist_ok=True)
            wt_path_str = os.path.normpath(str(wt_dir)).replace("\\", "/")
            t_info["worktree_path"] = wt_path_str

        # Simulate worker creating allowed file
        (wt_dir / allowed_file).write_text(f"Content for {allowed_file}\n", encoding="utf-8")

        run_id = self.scheduler.run_id or state.get("run_id") or f"run_{uuid.uuid4().hex[:16]}"
        self.scheduler.run_id = run_id
        state["run_id"] = run_id

        dispatch_id = t_info.get("dispatch_id") or f"dsp-{task_id}"
        attempt_id = t_info.get("active_attempt_id") or f"{task_id}-att-1"

        if not t_info.get("dispatch_id"):
            t_info["dispatch_id"] = dispatch_id
        if not t_info.get("active_attempt_id"):
            t_info["active_attempt_id"] = attempt_id
        if t_info.get("internal_state") not in ["DISPATCHED", "IN_PROGRESS", "COMMITTED"]:
            t_info["internal_state"] = "READY"
        self.scheduler.save_state_atomic(state)

        def _ingest(evt_type, payload):
            ph = compute_payload_hash(payload)
            evt = {
                "domain": "ENGINEERING_PLATFORM_V2",
                "protocol_version": "v2.0.0",
                "event_type": evt_type,
                "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "run_id": run_id,
                "task_id": task_id,
                "attempt_id": attempt_id,
                "payload": payload,
                "payload_hash": ph,
                "prev_event_hash": "0" * 64,
            }
            evt["event_id"] = compute_event_id(evt)
            self.scheduler.ingest_event(evt)

        _ingest("DISPATCH_ACK", {"dispatch_id": dispatch_id})
        _ingest("WORKER_START", {"dispatch_id": dispatch_id})

        ver_res = self.scheduler.execute_subtask_verification(task_id)
        _ingest("WORKER_COMPLETED", {
            "dispatch_id": dispatch_id,
            "agent_reported": {"summary": "Done", "completion_claimed": True},
            "runtime_observed": {
                "evidence_observed": True,
                "verification_passed": True,
                "exit_code": 0,
                "executed_commands": ver_res["executed_commands"],
                "execution_directory": ver_res["execution_directory"],
            }
        })

        ok, commit_sha_msg = self.scheduler.commit_worktree_subtask(task_id)
        if not ok:
            gates_ok, is_c, reason = self.scheduler._verify_task_completion_gates(task_id, t_info, {})
            self.assertTrue(ok, f"commit_worktree_subtask failed for {task_id}: {commit_sha_msg} (Gates reason: {reason})")

        state = self.scheduler.load_state()
        commit_sha = state["task_states"][task_id]["task_commit_sha"]
        return commit_sha

    def _create_fake_gradle_script(self, exit_code=0, sleep_seconds=0):
        """Creates a cross-platform fake Python script for verification testing."""
        temp_dir = Path(tempfile.mkdtemp())
        script_path = temp_dir / "fake_gradle.py"
        lines = [
            "import sys, time",
            f"if {float(sleep_seconds)} > 0:",
            f"    time.sleep({float(sleep_seconds)})",
            f"print('Fake Gradle Output exit={int(exit_code)}')",
            f"sys.exit({int(exit_code)})",
        ]
        with open(script_path, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(lines) + "\n")
        return [sys.executable, str(script_path)]

    # --- Discovery & Validation Tests ---

    def test_01_discover_committed_subtasks(self):
        """1. Finds committed tasks with task_commit_status == 'COMMITTED'."""
        commit_sha = self._setup_and_commit_worker_subtask("st-01", "target1.txt")

        runner = CoordinatorIntegrationRunner(scheduler=self.scheduler)
        committed_tasks = runner.discover_committed_subtasks()

        self.assertEqual(len(committed_tasks), 1)
        self.assertEqual(committed_tasks[0]["task_id"], "st-01")
        self.assertEqual(committed_tasks[0]["task_commit_sha"], commit_sha)

    def test_02_ignore_uncommitted_or_integrated_tasks(self):
        """2. Ignores uncommitted tasks or already integrated tasks."""
        self._write_subtask_plan("st-01", "target1.txt")
        self._write_approval_manifest()

        runner = CoordinatorIntegrationRunner(scheduler=self.scheduler)
        committed_tasks = runner.discover_committed_subtasks()
        self.assertEqual(len(committed_tasks), 0)

    def test_03_validate_candidate_eligibility_success(self):
        """3. Valid candidate eligibility passes validation."""
        self._setup_and_commit_worker_subtask("st-01", "target1.txt")

        runner = CoordinatorIntegrationRunner(scheduler=self.scheduler)
        is_eligible, reason = runner.validate_candidate_eligibility("st-01")
        self.assertTrue(is_eligible)

    def test_04_reject_missing_or_invalid_commit_object(self):
        """4. Rejects candidate if commit SHA is missing or invalid."""
        self._write_subtask_plan("st-01", "target1.txt")
        self._write_approval_manifest()

        state = self.scheduler.load_state()
        state["task_states"]["st-01"] = {
            "internal_state": "SUCCEEDED",
            "task_commit_status": "COMMITTED",
            "task_commit_sha": "0000000000000000000000000000000000000000"
        }
        self.scheduler.save_state_atomic(state)

        runner = CoordinatorIntegrationRunner(scheduler=self.scheduler)
        is_eligible, reason = runner.validate_candidate_eligibility("st-01")
        self.assertFalse(is_eligible)
        self.assertIn("ERR_INTEGRATION_INVALID_COMMIT_OBJECT", reason)

    def test_05_reject_unsatisfied_dependencies(self):
        """5. Rejects integration if DAG dependencies are not yet VERIFIED_INTEGRATED."""
        self._write_subtask_plan("st-01", "target1.txt")
        self._write_subtask_plan("st-02", "target2.txt", depends_on="st-01")
        self._write_approval_manifest()

        commit_sha1 = self._setup_and_commit_worker_subtask("st-01", "target1.txt")

        # Create COMMITTED state for st-02 (st-01 is Git merged, but NOT yet VERIFIED_INTEGRATED)
        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
            state["task_states"]["st-01"]["integration_status"] = "INTEGRATED"
            state["task_states"]["st-01"]["post_integration_verification_status"] = "NOT_STARTED"

            state["task_states"]["st-02"] = {
                "internal_state": "SUCCEEDED",
                "task_commit_status": "COMMITTED",
                "task_commit_sha": commit_sha1,
                "verification_passed": True,
                "worktree_branch": f"worktree/{self.branch_slug}/st-01"
            }
            self.scheduler.save_state_atomic(state)
        finally:
            self.scheduler.release_lock()

        runner = CoordinatorIntegrationRunner(scheduler=self.scheduler)
        is_eligible, reason = runner.validate_candidate_eligibility("st-02")
        self.assertFalse(is_eligible)
        self.assertIn("ERR_INTEGRATION_PREREQUISITE_UNMET", reason)

    # --- Coordinator-Owned Integration Tests ---

    def test_06_integrate_valid_worker_commit_stages_pending_merge(self):
        """6. A valid worker commit stages a no-commit merge without advancing HEAD."""
        commit_sha = self._setup_and_commit_worker_subtask("st-01", "target1.txt")

        head_before = self.scheduler.get_coordinator_head()
        runner = CoordinatorIntegrationRunner(scheduler=self.scheduler)

        res = runner.integrate_candidate("st-01")
        self.assertTrue(res["success"])

        head_after = self.scheduler.get_coordinator_head()
        self.assertEqual(head_before, head_after)
        self.assertTrue((self.repo_root / "target1.txt").exists())

        state = self.scheduler.load_state()
        self.assertEqual(state["task_states"]["st-01"]["integration_status"], "INTEGRATION_IN_PROGRESS")
        merge_head = subprocess.run(
            ["git", "rev-parse", "--verify", "MERGE_HEAD"],
            cwd=self.repo_root,
            capture_output=True,
            text=True,
        )
        self.assertEqual(merge_head.returncode, 0)

    def test_07_idempotent_already_integrated_commit(self):
        """7. Handles already integrated commit idempotently without duplicate merge."""
        self._setup_and_commit_worker_subtask("st-01", "target1.txt")

        runner = CoordinatorIntegrationRunner(scheduler=self.scheduler)
        fake_cmd = self._create_fake_gradle_script(exit_code=0)
        verifier = CoordinatorVerifier(repo_root=self.repo_root, override_commands=[fake_cmd])
        res1 = runner.integrate_candidate("st-01", verifier=verifier)
        self.assertTrue(res1["success"])

        head_after_first = self.scheduler.get_coordinator_head()

        res2 = runner.integrate_candidate("st-01")
        self.assertTrue(res2["success"])
        self.assertTrue(res2.get("already_integrated", True))

        head_after_second = self.scheduler.get_coordinator_head()
        self.assertEqual(head_after_first, head_after_second)

    def test_08_merge_conflict_handling_preserves_worktree(self):
        """8. Merge conflict sets integration_status to NEEDS_REVIEW and preserves worktree."""
        commit_sha = self._setup_and_commit_worker_subtask("st-01", "target1.txt")

        # Create conflicting commit on coordinator main branch for target1.txt
        (self.repo_root / "target1.txt").write_text("Conflicting main content\n", encoding="utf-8")
        subprocess.run(["git", "add", "target1.txt"], cwd=self.repo_root, capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "Conflicting main commit"], cwd=self.repo_root, capture_output=True, check=True)

        runner = CoordinatorIntegrationRunner(scheduler=self.scheduler)
        res = runner.integrate_candidate("st-01")
        self.assertFalse(res["success"])

        state = self.scheduler.load_state()
        t_info = state["task_states"]["st-01"]
        self.assertEqual(t_info["integration_status"], "NEEDS_REVIEW")
        merge_head = subprocess.run(
            ["git", "rev-parse", "--verify", "MERGE_HEAD"],
            cwd=self.repo_root,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(merge_head.returncode, 0)
        self.assertTrue(Path(t_info["worktree_path"]).exists())
        self.assertTrue(
            subprocess.run(
                ["git", "show-ref", "--verify", f"refs/heads/{t_info['worktree_branch']}"],
                cwd=self.repo_root,
                capture_output=True,
            ).returncode == 0
        )

    def test_09_run_integration_cycle(self):
        """9. Executes full integration cycle and produces structured report."""
        self._setup_and_commit_worker_subtask("st-01", "target1.txt")

        runner = CoordinatorIntegrationRunner(scheduler=self.scheduler)
        fake_cmd = self._create_fake_gradle_script(exit_code=0)
        verifier = CoordinatorVerifier(repo_root=self.repo_root, override_commands=[fake_cmd])
        report = runner.run_integration_cycle(verifier=verifier)

        self.assertIsInstance(report, CoordinatorIntegrationReport)
        self.assertEqual(len(report.candidates_integrated), 1)
        self.assertIn("st-01", report.candidates_integrated)

    def test_10_interrupted_integration_recovery(self):
        """10. Recovers interrupted integration (INTEGRATION_IN_PROGRESS)."""
        self._setup_and_commit_worker_subtask("st-01", "target1.txt")

        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
            state["task_states"]["st-01"]["integration_status"] = "INTEGRATION_IN_PROGRESS"
            state["task_states"]["st-01"]["internal_state"] = "INTEGRATION_IN_PROGRESS"
            self.scheduler.save_state_atomic(state)
        finally:
            self.scheduler.release_lock()

        runner = CoordinatorIntegrationRunner(scheduler=self.scheduler)
        recovered = runner.recover_interrupted_integrations()
        self.assertIn("st-01", recovered)

    # --- Phase 3 Post-Integration Gradle Verification Tests ---

    def test_11_post_integration_verification_passed(self):
        """11. Merged commit passes post-integration verification (exit 0) -> VERIFIED_INTEGRATED."""
        self._setup_and_commit_worker_subtask("st-01", "target1.txt")
        runner = CoordinatorIntegrationRunner(scheduler=self.scheduler)
        fake_cmd = self._create_fake_gradle_script(exit_code=0)
        verifier = CoordinatorVerifier(repo_root=self.repo_root, override_commands=[fake_cmd])

        res = runner.integrate_candidate("st-01", verifier=verifier)
        self.assertTrue(res["success"])
        self.assertEqual(res["post_integration_verification_status"], "VERIFIED_INTEGRATED")
        self.assertEqual(res["post_integration_verification_status"], "VERIFIED_INTEGRATED")

        state = self.scheduler.load_state()
        t_info = state["task_states"]["st-01"]
        self.assertEqual(t_info["integration_status"], "INTEGRATED")  # Preserves Git merge truth
        self.assertEqual(t_info["post_integration_verification_status"], "VERIFIED_INTEGRATED")
        self.assertEqual(t_info["internal_state"], "VERIFIED_INTEGRATED")
        self.assertEqual(state.get("coordinator_verified_head"), self.scheduler.get_coordinator_head())
        head_parents = subprocess.run(
            ["git", "rev-list", "--parents", "-n", "1", "HEAD"],
            cwd=self.repo_root,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()
        self.assertEqual(len(head_parents), 3)

    def test_12_post_integration_verification_failed_aborts_merge(self):
        """12. Failed verification aborts the merge and preserves the worker workspace."""
        self._setup_and_commit_worker_subtask("st-01", "target1.txt")
        runner = CoordinatorIntegrationRunner(scheduler=self.scheduler)
        fake_cmd = self._create_fake_gradle_script(exit_code=1)
        verifier = CoordinatorVerifier(repo_root=self.repo_root, override_commands=[fake_cmd])

        head_before = self.scheduler.get_coordinator_head()
        res = runner.integrate_candidate("st-01", verifier=verifier)
        self.assertFalse(res["success"])
        self.assertEqual(res["post_integration_verification_status"], "VERIFICATION_FAILED")

        state = self.scheduler.load_state()
        t_info = state["task_states"]["st-01"]
        self.assertEqual(t_info["integration_status"], "NEEDS_REVIEW")
        self.assertEqual(t_info["post_integration_verification_status"], "VERIFICATION_FAILED")
        self.assertEqual(t_info["internal_state"], "NEEDS_REVIEW")
        self.assertEqual(self.scheduler.get_coordinator_head(), head_before)
        self.assertTrue(Path(t_info["worktree_path"]).exists())
        self.assertNotEqual(
            subprocess.run(
                ["git", "rev-parse", "--verify", "MERGE_HEAD"],
                cwd=self.repo_root,
                capture_output=True,
            ).returncode,
            0,
        )

    def test_13_post_integration_verification_timeout(self):
        """13. Process timeout sets VERIFICATION_TIMEOUT & NEEDS_REVIEW and kills process tree."""
        self._setup_and_commit_worker_subtask("st-01", "target1.txt")
        runner = CoordinatorIntegrationRunner(scheduler=self.scheduler)
        fake_cmd = self._create_fake_gradle_script(exit_code=0, sleep_seconds=5)
        verifier = CoordinatorVerifier(repo_root=self.repo_root, override_commands=[fake_cmd], timeout_seconds=1)

        head_before = self.scheduler.get_coordinator_head()
        res = runner.integrate_candidate("st-01", verifier=verifier)
        self.assertFalse(res["success"])
        self.assertEqual(res["post_integration_verification_status"], "VERIFICATION_TIMEOUT")

        state = self.scheduler.load_state()
        t_info = state["task_states"]["st-01"]
        self.assertEqual(t_info["integration_status"], "NEEDS_REVIEW")
        self.assertEqual(t_info["post_integration_verification_status"], "VERIFICATION_TIMEOUT")
        self.assertEqual(t_info["internal_state"], "NEEDS_REVIEW")
        self.assertEqual(self.scheduler.get_coordinator_head(), head_before)

    def test_14_post_integration_verification_head_drift(self):
        """14. Head drift during verification fails closed with ERR_COORDINATOR_HEAD_DRIFT."""
        self._setup_and_commit_worker_subtask("st-01", "target1.txt")
        runner = CoordinatorIntegrationRunner(scheduler=self.scheduler)
        runner.integrate_candidate("st-01")
        fake_cmd = self._create_fake_gradle_script(exit_code=0)
        verifier = CoordinatorVerifier(repo_root=self.repo_root, override_commands=[fake_cmd])

        res = runner.verify_integrated_candidate(
            "st-01",
            verifier=verifier,
            pre_captured_head="0000000000000000000000000000000000000000",
        )
        self.assertFalse(res["success"])
        self.assertIn("ERR_COORDINATOR_HEAD_DRIFT", res["error"])
        state = self.scheduler.load_state()
        self.assertEqual(state["task_states"]["st-01"]["integration_status"], "NEEDS_REVIEW")
        self.assertNotEqual(
            subprocess.run(
                ["git", "rev-parse", "--verify", "MERGE_HEAD"],
                cwd=self.repo_root,
                capture_output=True,
            ).returncode,
            0,
        )

    def test_15_post_integration_verification_missing_config(self):
        """15. Missing/empty verification configuration fails closed (ERR_PROJECT_CONFIG_MISSING / ERR_VERIFICATION_COMMANDS_MISSING)."""
        self._setup_and_commit_worker_subtask("st-01", "target1.txt")
        runner = CoordinatorIntegrationRunner(scheduler=self.scheduler)
        verifier_empty = CoordinatorVerifier(repo_root=self.repo_root, override_commands=[])
        res_empty = runner.integrate_candidate("st-01", verifier=verifier_empty)
        self.assertFalse(res_empty["success"])
        self.assertIn("ERR_VERIFICATION_COMMANDS_MISSING", res_empty["error"])

        self._setup_and_commit_worker_subtask("st-02", "target2.txt")
        verifier_no_cfg = CoordinatorVerifier(repo_root=self.repo_root)
        res_no_cfg = runner.integrate_candidate("st-02", verifier=verifier_no_cfg)
        self.assertFalse(res_no_cfg["success"])
        self.assertIn("ERR_PROJECT_CONFIG_MISSING", res_no_cfg["error"])

    def test_16_post_integration_verification_idempotency(self):
        """16. Already VERIFIED_INTEGRATED task returns no-op success."""
        self._setup_and_commit_worker_subtask("st-01", "target1.txt")
        runner = CoordinatorIntegrationRunner(scheduler=self.scheduler)
        fake_cmd = self._create_fake_gradle_script(exit_code=0)
        verifier = CoordinatorVerifier(repo_root=self.repo_root, override_commands=[fake_cmd])

        res1 = runner.integrate_candidate("st-01", verifier=verifier)
        self.assertTrue(res1["success"])

        res2 = runner.verify_integrated_candidate("st-01", verifier=verifier)
        self.assertTrue(res2["success"])
        self.assertTrue(res2.get("already_verified", True))

    def test_17_schedule_next_wave_blocks_downstream_until_prereq_verified_integrated(self):
        """17. schedule_next_wave() blocks downstream task until prerequisite is VERIFIED_INTEGRATED."""
        self._write_subtask_plan("st-01", "target1.txt")
        self._write_subtask_plan("st-03", "target3.txt", depends_on="st-01")
        self._write_approval_manifest()

        commit_sha1 = self._setup_and_commit_worker_subtask("st-01", "target1.txt")
        runner = CoordinatorIntegrationRunner(scheduler=self.scheduler)
        runner.integrate_candidate("st-01")

        # st-01 is INTEGRATED, but NOT VERIFIED_INTEGRATED
        state = self.scheduler.schedule_next_wave()
        st03_info = state["task_states"].get("st-03", {})
        self.assertNotEqual(st03_info.get("internal_state"), "READY")

        # Now verify st-01
        fake_cmd = self._create_fake_gradle_script(exit_code=0)
        verifier = CoordinatorVerifier(repo_root=self.repo_root, override_commands=[fake_cmd])
        runner.integrate_candidate("st-01", verifier=verifier)

        # Now st-03 becomes READY for scheduling!
        state2 = self.scheduler.schedule_next_wave()
        st03_info_after = state2["task_states"].get("st-03", {})
        self.assertEqual(st03_info_after.get("internal_state"), "READY")

    def test_18_coordinator_verified_head_gate_blocks_downstream_when_head_advances(self):
        """
        18. [CRITICAL BEHAVIORAL GATE]
        Integrates st-01 at HEAD A, verifies HEAD A.
        Integrates st-02, advancing coordinator to HEAD B.
        st-01 retains historical VERIFIED_INTEGRATED task status.
        Downstream st-03 (depends on st-01) MUST BE BLOCKED until coordinator HEAD B is verified.
        Verifying HEAD B unblocks st-03 scheduling.
        """
        # Write plans and approval manifest upfront for st-01, st-02, st-03
        self._write_subtask_plan("st-01", "target1.txt")
        self._write_subtask_plan("st-02", "target2.txt")
        self._write_subtask_plan("st-03", "target3.txt", depends_on="st-01")
        self._write_approval_manifest()

        # Step 1: Integrate st-01
        self._setup_and_commit_worker_subtask("st-01", "target1.txt")
        runner = CoordinatorIntegrationRunner(scheduler=self.scheduler)
        fake_cmd = self._create_fake_gradle_script(exit_code=0)
        verifier = CoordinatorVerifier(repo_root=self.repo_root, override_commands=[fake_cmd])
        res_v1 = runner.integrate_candidate("st-01", verifier=verifier)
        self.assertTrue(res_v1["success"])
        head_A = self.scheduler.get_coordinator_head()

        # Step 3: Confirm Task st-01 historical status is VERIFIED_INTEGRATED and coordinator_verified_head == head_A
        state_A = self.scheduler.load_state()
        self.assertEqual(state_A["task_states"]["st-01"]["post_integration_verification_status"], "VERIFIED_INTEGRATED")
        self.assertEqual(state_A.get("coordinator_verified_head"), head_A)

        # Step 4: Integrate st-02, advancing coordinator HEAD to head_B
        self.scheduler.schedule_next_wave()
        self._setup_and_commit_worker_subtask("st-02", "target2.txt")
        runner.integrate_candidate("st-02")
        head_B_pending = self.scheduler.get_coordinator_head()
        self.assertEqual(head_A, head_B_pending)

        # Step 5: Confirm st-01 historical status remains intact
        state_B = self.scheduler.load_state()
        self.assertEqual(state_B["task_states"]["st-01"]["post_integration_verification_status"], "VERIFIED_INTEGRATED")

        # Step 6 & 7: Attempt to schedule st-03. MUST BE BLOCKED because current HEAD B is NOT verified!
        state_sched = self.scheduler.schedule_next_wave()
        st03_info = state_sched["task_states"].get("st-03", {})
        self.assertNotEqual(st03_info.get("internal_state"), "READY", "st-03 MUST be blocked when coordinator HEAD B is unverified!")

        # Step 8: Verify HEAD B (by verifying st-02 or running verification on current HEAD B)
        res_v2 = runner.integrate_candidate("st-02", verifier=verifier)
        self.assertTrue(res_v2["success"])
        head_B = self.scheduler.get_coordinator_head()
        self.assertNotEqual(head_A, head_B)

        state_B2 = self.scheduler.load_state()
        self.assertEqual(state_B2.get("coordinator_verified_head"), head_B)

        # Step 9: Downstream scheduling for st-03 MUST now succeed!
        state_sched2 = self.scheduler.schedule_next_wave()
        st03_info_after = state_sched2["task_states"].get("st-03", {})
        self.assertEqual(st03_info_after.get("internal_state"), "READY", "st-03 MUST become READY once coordinator HEAD B is verified!")

    @staticmethod
    def _is_pid_running(pid: int) -> bool:
        if os.name == "nt":
            import ctypes
            PROCESS_QUERY_INFORMATION = 0x0400
            SYNCHRONIZE = 0x00100000
            STILL_ACTIVE = 259
            handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_INFORMATION | SYNCHRONIZE, False, pid)
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == STILL_ACTIVE
                return False
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def test_19_post_integration_verification_timeout_terminates_process_tree(self):
        """19. Process timeout terminates spawned child processes without hanging on inherited stdio pipes."""
        self._setup_and_commit_worker_subtask("st-01", "target1.txt")
        runner = CoordinatorIntegrationRunner(scheduler=self.scheduler)
        runner.integrate_candidate("st-01")

        temp_dir = Path(tempfile.mkdtemp())
        child_pid_file = temp_dir / "child.pid"
        parent_script = temp_dir / "spawn_child_and_sleep.py"
        with open(parent_script, "w", encoding="utf-8", newline="\n") as f:
            f.write(
                "import os, subprocess, sys, time\n"
                "from pathlib import Path\n"
                f"pid_file = Path({json.dumps(str(child_pid_file))})\n"
                "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                "pid_file.write_text(str(child.pid), encoding='utf-8')\n"
                "time.sleep(30)\n"
            )

        verifier = CoordinatorVerifier(
            repo_root=self.repo_root,
            override_commands=[[sys.executable, str(parent_script)]],
            timeout_seconds=1,
        )

        start = time.monotonic()
        res = runner.verify_integrated_candidate("st-01", verifier=verifier)
        elapsed = time.monotonic() - start

        self.assertFalse(res["success"])
        self.assertEqual(res["post_integration_verification_status"], "VERIFICATION_TIMEOUT")
        self.assertLess(elapsed, 10.0, f"Timeout cleanup hung waiting on child process ({elapsed:.2f}s)")

        self.assertTrue(child_pid_file.exists(), "Parent verification process did not spawn child before timeout")
        child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and self._is_pid_running(child_pid):
            time.sleep(0.05)
        self.assertFalse(self._is_pid_running(child_pid), f"Child PID {child_pid} survived verification timeout")

    def test_20_windows_terminate_process_tree_invokes_taskkill(self):
        """20. On Windows, _terminate_process_tree invokes taskkill /F /T /PID and falls back to proc.kill()."""
        fake_proc = mock.MagicMock()
        fake_proc.pid = 43210
        fake_proc.poll.return_value = None

        with mock.patch("os.name", "nt"), mock.patch("scripts.coordinate_integration.subprocess.run") as mock_run:
            CoordinatorVerifier._terminate_process_tree(fake_proc)

        mock_run.assert_called_once()
        cmd = mock_run.call_args[0][0]
        self.assertEqual(cmd, ["taskkill", "/F", "/T", "/PID", "43210"])
        fake_proc.kill.assert_called_once()


if __name__ == "__main__":
    unittest.main()
