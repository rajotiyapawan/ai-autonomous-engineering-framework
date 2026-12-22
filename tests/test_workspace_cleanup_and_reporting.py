# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Engineering Platform v2.0 — Behavioral Unit and Integration Tests for Phase 4 Workspace Cleanup and Execution Reporting

Tests Phase 4 capabilities:
1. 9-Condition Cleanup Eligibility Predicate (Operator Authorization, Process Termination, Verified HEAD Match, etc.).
2. Ignored-file inventory and framework artifact allowlist policy.
3. Safe worktree removal with branch retention (refs/heads/worktree/<slug>/<task-id> preserved).
4. Crash-safe 7-step report and cleanup sequence.
5. Consolidated execution report generation (JSON & Markdown, schema v1.0.0 compliance).
6. Post-crash recovery and reconciliation for interrupted cleanup attempts.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scripts.coordinate_integration import (
    CoordinatorVerifier,
    CoordinatorIntegrationRunner,
)
from scripts.schedule_task_dag import (
    TaskScheduler,
    compute_event_id,
    compute_payload_hash,
    generate_iad_document,
    compute_iad_document_hash,
)
from scripts.workspace_cleanup import (
    ExecutionReporter,
    WorkspaceCleaner,
    WorkspaceCleanupEvaluator,
)


class TestPhase4WorkspaceCleanupAndReporting(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="test_phase4_cleanup_")
        self.repo_root = Path(self.test_dir).resolve()
        self.branch_slug = "test_branch_phase4"
        self.work_dir = self.repo_root / "ai" / "work" / self.branch_slug
        self.subtasks_dir = self.work_dir / "subtasks"
        self.subtasks_dir.mkdir(parents=True, exist_ok=True)

        # Initialize Git repository
        import subprocess
        subprocess.run(["git", "init"], cwd=self.repo_root, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.name", "Test Coordinator"], cwd=self.repo_root, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.email", "coord@example.com"], cwd=self.repo_root, capture_output=True, check=True)

        # Create valid project contract config (fail-closed cleanup contract)
        project_dir = self.repo_root / "ai" / "project"
        project_dir.mkdir(parents=True, exist_ok=True)
        (project_dir / "config.json").write_text(json.dumps({
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "project": {
                "name": "test-cleanup-project",
                "default_branch": "main",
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
                "ignored_build_paths": [".gradle/", "build/"],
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
        subprocess.run(["git", "add", "README.md", "ai/project/config.json", *gov_files], cwd=self.repo_root, capture_output=True, check=True)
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
Test Phase 4 Goal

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

    def _write_approval_manifest(self):
        import hashlib, hmac, datetime
        parent_hash = self.scheduler._compute_plan_hash(self.plan_path)
        generate_iad_document(self.work_dir)
        iad_hash = compute_iad_document_hash(self.work_dir)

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

        canonical = {
            "approver": "User",
            "approved_utc": app_utc,
            "expires_utc": exp_utc,
            "iad_document_hash": iad_hash,
            "nonce": nonce,
            "parent_plan_hash": parent_hash,
            "schema_version": "2.1.0",
            "subtask_manifests": subtask_manifests
        }
        manifest_bytes = json.dumps(canonical, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode("utf-8")
        manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()

        secret_bytes = bytes.fromhex(self.verification_token)
        sig = hmac.new(secret_bytes, manifest_hash.encode("utf-8"), hashlib.sha256).hexdigest()

        data = {
            "schema_version": "2.1.0",
            "parent_plan_hash": parent_hash,
            "subtask_manifests": subtask_manifests,
            "iad_document_hash": iad_hash,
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

    def _create_fake_gradle_script(self, exit_code=0):
        if os.name == "nt":
            script_path = self.repo_root / "fake_gradle.bat"
            script_path.write_text(f"@echo off\necho Fake Gradle\nexit /b {exit_code}\n", encoding="utf-8")
            return [str(script_path)]
        else:
            script_path = self.repo_root / "fake_gradle.sh"
            script_path.write_text(f"#!/bin/sh\necho Fake Gradle\nexit {exit_code}\n", encoding="utf-8")
            script_path.chmod(0o755)
            return [str(script_path)]

    def _setup_fully_verified_subtask(self, task_id="st-01", allowed_file="target1.txt"):
        """Helper to create, execute, commit, integrate, and verify a subtask through Phases 1-3."""
        self._write_subtask_plan(task_id, allowed_file)
        self._write_approval_manifest()

        self.scheduler.schedule_next_wave()
        self.scheduler.setup_worktree(task_id)

        state = self.scheduler.load_state()
        t_info = state["task_states"][task_id]
        wt_dir = Path(t_info["worktree_path"]).resolve()

        # Configure Git identity in worktree
        import subprocess
        subprocess.run(["git", "config", "user.name", "Test Worker"], cwd=wt_dir, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.email", "worker@example.com"], cwd=wt_dir, capture_output=True, check=True)

        (wt_dir / allowed_file).write_text(f"Content for {allowed_file}\n", encoding="utf-8")

        dispatch_id = t_info.get("dispatch_id") or f"dsp-{task_id}"
        attempt_id = t_info.get("active_attempt_id") or f"{task_id}-att-1"
        t_info["dispatch_id"] = dispatch_id
        t_info["active_attempt_id"] = attempt_id
        t_info["internal_state"] = "READY"
        self.scheduler.save_state_atomic(state)

        def _ingest(evt_type, payload):
            ph = compute_payload_hash(payload)
            evt = {
                "domain": "ENGINEERING_PLATFORM_V2",
                "protocol_version": "v2.0.0",
                "event_type": evt_type,
                "run_id": self.scheduler.run_id,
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
        ok, c_msg = self.scheduler.commit_worktree_subtask(task_id)
        self.assertTrue(ok, f"commit_worktree_subtask failed: {c_msg}")

        # Record process termination evidence
        state = self.scheduler.load_state()
        t_info = state["task_states"][task_id]
        t_info["worker_process_termination"] = {
            "attempt_id": attempt_id,
            "pid": 99999,
            "exit_code": 0,
            "containment_status": "CONTAINED",
            "process_tree_reaped": True,
            "provenance": "HOST_OBSERVED"
        }
        self.scheduler.save_state_atomic(state)

        # Phase 2 Integration
        runner = CoordinatorIntegrationRunner(scheduler=self.scheduler)
        res_int = runner.integrate_candidate(task_id)
        self.assertTrue(res_int["success"], f"integrate_candidate failed: {res_int}")

        # Phase 3 Verification
        fake_cmd = self._create_fake_gradle_script(exit_code=0)
        verifier = CoordinatorVerifier(repo_root=self.repo_root, override_commands=[fake_cmd])
        res_ver = runner.verify_integrated_candidate(task_id, verifier=verifier)
        self.assertTrue(res_ver["success"], f"verify_integrated_candidate failed: {res_ver}")

    # --- 19 Behavioral Test Scenarios ---

    def test_01_missing_operator_cleanup_authorization_fails_closed(self):
        """1. Missing operator cleanup authorization fails closed (ERR_CLEANUP_UNAUTHORIZED)."""
        self._setup_fully_verified_subtask("st-01", "target1.txt")

        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        can_clean, reason = evaluator.can_cleanup_worktree("st-01", require_operator_auth=True)
        self.assertFalse(can_clean)
        self.assertIn("ERR_CLEANUP_UNAUTHORIZED", reason)

    def test_02_explicitly_accepted_workflow_cleans_up_successfully(self):
        """2. Explicitly authorized cleanup removes worktree and retains task branch."""
        self._setup_fully_verified_subtask("st-01", "target1.txt")

        # Grant explicit operator authorization
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-01", authorizer="Operator")

        cleaner = WorkspaceCleaner(scheduler=self.scheduler)
        res = cleaner.cleanup_workspace("st-01")
        self.assertTrue(res["success"])
        self.assertEqual(res["cleanup_status"], "CLEANUP_COMPLETED")

        state = self.scheduler.load_state()
        self.assertEqual(state["task_states"]["st-01"]["cleanup_status"], "CLEANUP_COMPLETED")

    def test_03_running_worker_process_blocks_cleanup(self):
        """3. Active running worker process blocks cleanup."""
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-01")

        state = self.scheduler.load_state()
        state["task_states"]["st-01"]["internal_state"] = "IN_PROGRESS"
        self.scheduler.save_state_atomic(state)

        can_clean, reason = evaluator.can_cleanup_worktree("st-01", require_operator_auth=True)
        self.assertFalse(can_clean)
        self.assertIn("Condition 1 Violation", reason)

    def test_04_uncertain_process_termination_blocks_cleanup(self):
        """4. Uncontained process termination blocks cleanup."""
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-01")

        state = self.scheduler.load_state()
        state["task_states"]["st-01"]["worker_process_termination"]["containment_status"] = "UNCONTAINED"
        self.scheduler.save_state_atomic(state)

        can_clean, reason = evaluator.can_cleanup_worktree("st-01", require_operator_auth=True)
        self.assertFalse(can_clean)
        self.assertIn("Condition 2 Violation", reason)

    def test_05_missing_termination_evidence_blocks_cleanup(self):
        """5. Missing process termination record blocks cleanup."""
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-01")

        state = self.scheduler.load_state()
        state["task_states"]["st-01"].pop("worker_process_termination", None)
        self.scheduler.save_state_atomic(state)

        can_clean, reason = evaluator.can_cleanup_worktree("st-01", require_operator_auth=True)
        self.assertFalse(can_clean)
        self.assertIn("Condition 2 Violation", reason)

    def test_06_ignored_developer_file_blocks_cleanup(self):
        """6. Custom ignored developer file (.env) blocks cleanup."""
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-01")

        state = self.scheduler.load_state()
        wt_dir = Path(state["task_states"]["st-01"]["worktree_path"]).resolve()

        # Add custom ignored file .env and .gitignore
        (wt_dir / ".gitignore").write_text(".env\n", encoding="utf-8")
        (wt_dir / ".env").write_text("SECRET=12345\n", encoding="utf-8")

        can_clean, reason = evaluator.can_cleanup_worktree("st-01", require_operator_auth=True)
        self.assertFalse(can_clean)
        self.assertIn("Condition 8 Violation", reason)
        self.assertIn(".env", reason)

    def test_07_allowlisted_framework_ignored_artifact_allows_cleanup(self):
        """7. Allowlisted framework ignored artifact (build/ directory) allows cleanup."""
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-01")

        state = self.scheduler.load_state()
        wt_dir = Path(state["task_states"]["st-01"]["worktree_path"]).resolve()

        # Allowlisted build/ directory and output.tmp inside build/
        (wt_dir / ".gitignore").write_text("build/\n", encoding="utf-8")
        (wt_dir / "build").mkdir(parents=True, exist_ok=True)
        (wt_dir / "build" / "output.tmp").write_text("temp build output\n", encoding="utf-8")

        can_clean, reason = evaluator.can_cleanup_worktree("st-01", require_operator_auth=True)
        self.assertTrue(can_clean, f"Allowlisted ignored path should allow cleanup, got: {reason}")

    def test_08_unknown_ignored_file_blocks_cleanup(self):
        """8. Unknown ignored file (notes.tmp) blocks cleanup."""
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-01")

        state = self.scheduler.load_state()
        wt_dir = Path(state["task_states"]["st-01"]["worktree_path"]).resolve()

        # Custom ignored file notes.tmp
        (wt_dir / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
        (wt_dir / "notes.tmp").write_text("developer notes\n", encoding="utf-8")

        can_clean, reason = evaluator.can_cleanup_worktree("st-01", require_operator_auth=True)
        self.assertFalse(can_clean)
        self.assertIn("Condition 8 Violation", reason)

    def test_09_conflict_state_blocks_cleanup(self):
        """9. Unresolved conflict state in worktree blocks cleanup."""
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-01")

        state = self.scheduler.load_state()
        state["task_states"]["st-01"]["internal_state"] = "NEEDS_REVIEW"
        self.scheduler.save_state_atomic(state)

        can_clean, reason = evaluator.can_cleanup_worktree("st-01", require_operator_auth=True)
        self.assertFalse(can_clean)
        self.assertIn("Condition 1 Violation", reason)

    def test_10_invalid_or_unregistered_path_fails_closed(self):
        """10. Unregistered worktree path fails closed."""
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-01")

        state = self.scheduler.load_state()
        unreg_dir = self.repo_root / "unregistered_folder"
        unreg_dir.mkdir(parents=True, exist_ok=True)
        state["task_states"]["st-01"]["worktree_path"] = str(unreg_dir)
        self.scheduler.save_state_atomic(state)

        can_clean, reason = evaluator.can_cleanup_worktree("st-01", require_operator_auth=True)
        self.assertFalse(can_clean)
        self.assertIn("Condition 4 Violation", reason)

    def test_11_path_traversal_and_symlink_escape_fails_closed(self):
        """11. Path escaping repo root fails closed (ERR_WORKTREE_PATH_ESCAPES_REPO)."""
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-01")

        state = self.scheduler.load_state()
        state["task_states"]["st-01"]["worktree_path"] = str(self.repo_root.parent.parent / "escaped_folder")
        self.scheduler.save_state_atomic(state)

        can_clean, reason = evaluator.can_cleanup_worktree("st-01", require_operator_auth=True)
        self.assertFalse(can_clean)
        self.assertIn("ERR_WORKTREE_PATH_ESCAPES_REPO", reason)

    def test_12_successful_removal_retains_task_branch(self):
        """12. Worktree removal succeeds while preserving worktree/<slug>/st-01 ref in Git."""
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-01")

        cleaner = WorkspaceCleaner(scheduler=self.scheduler)
        res = cleaner.cleanup_workspace("st-01")
        self.assertTrue(res["success"])

        # Confirm branch ref still exists in git
        import subprocess
        exp_branch = f"worktree/{self.branch_slug}/st-01"
        res = subprocess.run(["git", "show-ref", "--verify", f"refs/heads/{exp_branch}"], cwd=self.repo_root, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"Branch ref {exp_branch} MUST be retained in Git!")

    def test_13_removal_subprocess_failure_preserves_workspace(self):
        """13. Subprocess failure sets CLEANUP_NEEDS_REVIEW and preserves workspace on disk."""
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-01")

        cleaner = WorkspaceCleaner(scheduler=self.scheduler, fake_fail_removal=True)
        res = cleaner.cleanup_workspace("st-01")
        self.assertFalse(res["success"])
        self.assertEqual(res["cleanup_status"], "CLEANUP_NEEDS_REVIEW")

        state = self.scheduler.load_state()
        self.assertEqual(state["task_states"]["st-01"]["cleanup_status"], "CLEANUP_NEEDS_REVIEW")

    def test_14_crash_before_removal_recovery(self):
        """14. Crash in CLEANUP_IN_PROGRESS before removal safely resets to CLEANUP_PENDING."""
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-01")

        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
            state["task_states"]["st-01"]["cleanup_status"] = "CLEANUP_IN_PROGRESS"
            self.scheduler.save_state_atomic(state)
        finally:
            self.scheduler.release_lock()

        cleaner = WorkspaceCleaner(scheduler=self.scheduler)
        recovered = cleaner.recover_interrupted_cleanups()
        self.assertIn("st-01", recovered)

        state = self.scheduler.load_state()
        self.assertEqual(state["task_states"]["st-01"]["cleanup_status"], "CLEANUP_PENDING")

    def test_15_recovery_after_partially_completed_removal(self):
        """15. Crash after directory removal reconciles state to CLEANUP_COMPLETED."""
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-01")

        state = self.scheduler.load_state()
        wt_dir = Path(state["task_states"]["st-01"]["worktree_path"]).resolve()

        # Simulate git worktree remove having executed
        import subprocess
        subprocess.run(["git", "worktree", "remove", str(wt_dir)], cwd=self.repo_root, capture_output=True, check=True)

        state["task_states"]["st-01"]["cleanup_status"] = "CLEANUP_IN_PROGRESS"
        self.scheduler.save_state_atomic(state)

        cleaner = WorkspaceCleaner(scheduler=self.scheduler)
        recovered = cleaner.recover_interrupted_cleanups()
        self.assertIn("st-01", recovered)

        state = self.scheduler.load_state()
        self.assertEqual(state["task_states"]["st-01"]["cleanup_status"], "CLEANUP_COMPLETED")

    def test_16_duplicate_cleanup_attempt_idempotent(self):
        """16. Duplicate cleanup request for CLEANUP_COMPLETED returns no-op success."""
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-01")

        cleaner = WorkspaceCleaner(scheduler=self.scheduler)
        res1 = cleaner.cleanup_workspace("st-01")
        self.assertTrue(res1["success"])

        res2 = cleaner.cleanup_workspace("st-01")
        self.assertTrue(res2["success"])
        self.assertTrue(res2.get("already_cleaned", True))

    def test_17_report_available_before_and_after_cleanup(self):
        """17. Execution reports are available before cleanup and remain readable post-cleanup."""
        self._setup_fully_verified_subtask("st-01", "target1.txt")

        reporter = ExecutionReporter(self.scheduler)
        rep_json, rep_md = reporter.generate_and_persist_reports()

        self.assertTrue(rep_json.exists())
        self.assertTrue(rep_md.exists())

        # Perform cleanup
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-01")
        cleaner = WorkspaceCleaner(scheduler=self.scheduler)
        cleaner.cleanup_workspace("st-01")

        # Confirm reports remain accessible and updated
        self.assertTrue(rep_json.exists())
        self.assertTrue(rep_md.exists())

        content = json.loads(rep_json.read_text(encoding="utf-8"))
        self.assertEqual(content["schema_version"], "1.0.0")

    def test_18_historical_verification_with_coordinator_head_drift_blocks_cleanup(self):
        """18. Coordinator HEAD drift blocks cleanup (Condition 6 violation)."""
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-01")

        # Simulate HEAD drift by committing to main branch
        (self.repo_root / "drift.txt").write_text("drift\n", encoding="utf-8")
        import subprocess
        subprocess.run(["git", "add", "drift.txt"], cwd=self.repo_root, capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "Head drift commit"], cwd=self.repo_root, capture_output=True, check=True)

        can_clean, reason = evaluator.can_cleanup_worktree("st-01", require_operator_auth=True)
        self.assertFalse(can_clean)
        self.assertIn("Condition 6 Violation", reason)

    def test_19_preservation_of_failed_and_developer_owned_workspaces(self):
        """19. Developer asset ai/work/<slug>/spec_draft.json is preserved 100% untouched."""
        spec_draft = self.work_dir / "spec_draft.json"
        spec_draft.write_text("{\"developer_asset\": true}\n", encoding="utf-8")

        self._setup_fully_verified_subtask("st-01", "target1.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-01")

        cleaner = WorkspaceCleaner(scheduler=self.scheduler)
        cleaner.cleanup_workspace("st-01")

        self.assertTrue(spec_draft.exists(), "Developer asset spec_draft.json MUST be preserved 100% untouched!")

    def test_20_ignored_developer_file_inside_gradle_dir_blocks_cleanup(self):
        """20. Ignored developer file (.gradle/secret.key) inside .gradle/ blocks cleanup."""
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-01")

        state = self.scheduler.load_state()
        wt_dir = Path(state["task_states"]["st-01"]["worktree_path"]).resolve()

        # Add .gitignore ignoring .gradle/ and create unallowlisted .gradle/secret.key
        (wt_dir / ".gitignore").write_text(".gradle/\n", encoding="utf-8")
        (wt_dir / ".gradle").mkdir(parents=True, exist_ok=True)
        (wt_dir / ".gradle" / "secret.key").write_text("SECRET_KEY_DATA\n", encoding="utf-8")

        can_clean, reason = evaluator.can_cleanup_worktree("st-01", require_operator_auth=True)
        self.assertFalse(can_clean)
        self.assertIn("Condition 8 Violation", reason)
        self.assertIn(".gradle/secret.key", reason)

    def test_21_ignored_developer_file_inside_build_dir_blocks_cleanup(self):
        """21. Ignored developer file (build/private.pem) inside build/ blocks cleanup."""
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-01")

        state = self.scheduler.load_state()
        wt_dir = Path(state["task_states"]["st-01"]["worktree_path"]).resolve()

        # Add .gitignore ignoring build/ and create unallowlisted build/private.pem
        (wt_dir / ".gitignore").write_text("build/\n", encoding="utf-8")
        (wt_dir / "build").mkdir(parents=True, exist_ok=True)
        (wt_dir / "build" / "private.pem").write_text("PRIVATE_KEY_DATA\n", encoding="utf-8")

        can_clean, reason = evaluator.can_cleanup_worktree("st-01", require_operator_auth=True)
        self.assertFalse(can_clean)
        self.assertIn("Condition 8 Violation", reason)
        self.assertIn("build/private.pem", reason)

    def test_22_ignored_inventory_failure_blocks_cleanup(self):
        """22. Ignored-file inventory execution failure blocks cleanup."""
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-01")

        import scripts.workspace_cleanup
        orig_run = scripts.workspace_cleanup.run_governed_git_cmd
        def side_effect(cmd, **kwargs):
            cmd_str = " ".join(str(c) for c in cmd)
            if "ls-files" in cmd_str and "--ignored" in cmd_str:
                return unittest.mock.MagicMock(returncode=128, stderr="Git ignored inventory error")
            return orig_run(cmd, **kwargs)

        import unittest.mock
        with unittest.mock.patch("scripts.workspace_cleanup.run_governed_git_cmd", side_effect=side_effect):
            can_clean, reason = evaluator.can_cleanup_worktree("st-01", require_operator_auth=True)
            self.assertFalse(can_clean)
            self.assertIn("Condition 8 Violation", reason)

    def test_23_unconditional_process_termination_check_uncontained_fails(self):
        """23. Uncontained worker process fails cleanup evaluation unconditionally (even when require_operator_auth=False)."""
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)

        state = self.scheduler.load_state()
        state["task_states"]["st-01"]["worker_process_termination"]["containment_status"] = "UNCONTAINED"
        self.scheduler.save_state_atomic(state)

        can_clean, reason = evaluator.can_cleanup_worktree("st-01", require_operator_auth=False)
        self.assertFalse(can_clean)
        self.assertIn("Condition 2 Violation", reason)

    def test_24_unconditional_process_termination_check_missing_fails(self):
        """24. Missing worker process termination fails cleanup evaluation unconditionally (require_operator_auth=False)."""
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)

        state = self.scheduler.load_state()
        state["task_states"]["st-01"].pop("worker_process_termination", None)
        self.scheduler.save_state_atomic(state)

        can_clean, reason = evaluator.can_cleanup_worktree("st-01", require_operator_auth=False)
        self.assertFalse(can_clean)
        self.assertIn("Condition 2 Violation", reason)

    def test_25_unconditional_process_termination_check_malformed_fails(self):
        """25. Malformed worker process termination metadata fails cleanup evaluation unconditionally (require_operator_auth=False)."""
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)

        state = self.scheduler.load_state()
        state["task_states"]["st-01"]["worker_process_termination"] = "malformed_string"
        self.scheduler.save_state_atomic(state)

        can_clean, reason = evaluator.can_cleanup_worktree("st-01", require_operator_auth=False)
        self.assertFalse(can_clean)
        self.assertIn("Condition 2 Violation", reason)

    def test_26_cleanup_failure_records_needs_review_and_ledger_event(self):
        """26. Cleanup rejection/failure sets cleanup_status = NEEDS_REVIEW and records WORKTREE_CLEANUP_FAILED."""
        self._setup_fully_verified_subtask("st-01", "target1.txt")

        # Invalidate state by removing worker_process_termination
        state = self.scheduler.load_state()
        state["task_states"]["st-01"].pop("worker_process_termination", None)
        self.scheduler.save_state_atomic(state)

        cleaner = WorkspaceCleaner(scheduler=self.scheduler)
        res = cleaner.cleanup_workspace("st-01")
        self.assertFalse(res["success"])
        self.assertEqual(res["cleanup_status"], "CLEANUP_NEEDS_REVIEW")

        state = self.scheduler.load_state()
        self.assertEqual(state["task_states"]["st-01"]["cleanup_status"], "CLEANUP_NEEDS_REVIEW")

    def test_27_dirty_tracked_file_modification_blocked_by_condition_8(self):
        """27. Uncommitted modification to an existing tracked file fails Condition 8 and preserves worktree."""
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-01")

        state = self.scheduler.load_state()
        wt_dir = Path(state["task_states"]["st-01"]["worktree_path"]).resolve()
        dirty_content = "Uncommitted edit on file that already exists in coordinator\n"
        (wt_dir / "target1.txt").write_text(dirty_content, encoding="utf-8")

        can_clean, reason = evaluator.can_cleanup_worktree("st-01", require_operator_auth=True)
        self.assertFalse(can_clean)
        self.assertIn("Condition 8 Violation", reason)
        self.assertIn("target1.txt", reason)

        cleaner = WorkspaceCleaner(scheduler=self.scheduler)
        res = cleaner.cleanup_workspace("st-01")
        self.assertFalse(res["success"])
        self.assertEqual(res["cleanup_status"], "CLEANUP_NEEDS_REVIEW")
        self.assertTrue(wt_dir.exists())
        self.assertEqual((wt_dir / "target1.txt").read_text(encoding="utf-8"), dirty_content)

    def test_28_staged_deleted_and_same_named_untracked_files_blocked_by_condition_8(self):
        """28. Staged changes, tracked deletions, and untracked files sharing names with main files all fail closed."""
        import subprocess
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-01")

        state = self.scheduler.load_state()
        wt_dir = Path(state["task_states"]["st-01"]["worktree_path"]).resolve()

        # Staged modification on tracked README.md (exists in coordinator root)
        (wt_dir / "README.md").write_text("# Staged edit\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=wt_dir, capture_output=True, check=True)
        can_clean, reason = evaluator.can_cleanup_worktree("st-01", require_operator_auth=True)
        self.assertFalse(can_clean)
        self.assertIn("Condition 8 Violation", reason)
        self.assertIn("README.md", reason)

        # Reset staged change and test tracked deletion of README.md
        subprocess.run(["git", "checkout", "HEAD", "--", "README.md"], cwd=wt_dir, capture_output=True, check=True)
        (wt_dir / "README.md").unlink()
        can_clean, reason = evaluator.can_cleanup_worktree("st-01", require_operator_auth=True)
        self.assertFalse(can_clean)
        self.assertIn("Condition 8 Violation", reason)
        self.assertIn("README.md", reason)

        # Restore README.md, create an untracked file in wt_dir with same relative name as an untracked file in coordinator
        subprocess.run(["git", "checkout", "HEAD", "--", "README.md"], cwd=wt_dir, capture_output=True, check=True)
        (self.repo_root / "shared_name.txt").write_text("main untracked\n", encoding="utf-8")
        (wt_dir / "shared_name.txt").write_text("worktree untracked work\n", encoding="utf-8")
        can_clean, reason = evaluator.can_cleanup_worktree("st-01", require_operator_auth=True)
        self.assertFalse(can_clean)
        self.assertIn("Condition 5 Violation", reason)
        self.assertIn("shared_name.txt", reason)

    def test_29_pre_cleanup_report_failure_avoids_stranded_in_progress(self):
        """29. Step 1 report generation failure transitions task to CLEANUP_NEEDS_REVIEW and preserves worktree."""
        import unittest.mock
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-01")

        state = self.scheduler.load_state()
        wt_dir = Path(state["task_states"]["st-01"]["worktree_path"]).resolve()
        self.assertTrue(wt_dir.exists())

        cleaner = WorkspaceCleaner(scheduler=self.scheduler)
        with unittest.mock.patch(
            "scripts.workspace_cleanup.ExecutionReporter.generate_and_persist_reports",
            side_effect=OSError("Simulated disk full"),
        ):
            res = cleaner.cleanup_workspace("st-01")

        self.assertFalse(res["success"])
        self.assertEqual(res["cleanup_status"], "CLEANUP_NEEDS_REVIEW")
        self.assertIn("ERR_CLEANUP_REPORT_FAILED", res["error"])
        self.assertTrue(wt_dir.exists())

        state_after = self.scheduler.load_state()
        t_after = state_after["task_states"]["st-01"]
        self.assertEqual(t_after["cleanup_status"], "CLEANUP_NEEDS_REVIEW")
        self.assertNotEqual(t_after["cleanup_status"], "CLEANUP_IN_PROGRESS")
        self.assertTrue(
            any(
                e.get("event_type") == "WORKSPACE_CLEANUP_FAILED" and e.get("task_id") == "st-01"
                for e in state_after.get("event_log", [])
            )
        )

    def test_30_post_cleanup_report_failure_preserves_completed_status(self):
        """30. Step 7 post-cleanup report failure keeps CLEANUP_COMPLETED and surfaces warning."""
        import unittest.mock
        from scripts.workspace_cleanup import ExecutionReporter
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-01")

        orig_persist = ExecutionReporter.generate_and_persist_reports
        call_count = [0]

        def flaky_persist(rep_self):
            call_count[0] += 1
            if call_count[0] >= 2:
                raise OSError("Post-cleanup report write failed")
            return orig_persist(rep_self)

        cleaner = WorkspaceCleaner(scheduler=self.scheduler)
        with unittest.mock.patch.object(ExecutionReporter, "generate_and_persist_reports", flaky_persist):
            res = cleaner.cleanup_workspace("st-01")

        self.assertTrue(res["success"])
        self.assertEqual(res["cleanup_status"], "CLEANUP_COMPLETED")
        self.assertIn("ERR_POST_CLEANUP_REPORT_FAILED", res.get("report_update_warning", ""))

        state_after = self.scheduler.load_state()
        self.assertEqual(state_after["task_states"]["st-01"]["cleanup_status"], "CLEANUP_COMPLETED")
        self.assertIn(
            "ERR_POST_CLEANUP_REPORT_FAILED",
            state_after["task_states"]["st-01"].get("post_cleanup_report_error", ""),
        )

    def test_31_atomic_lock_safe_report_generation_and_concurrent_cleanup(self):
        """31. Concurrent report writes and worktree cleanups leave valid atomic reports with no temp-file leaks."""
        import concurrent.futures
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        (self.work_dir / ".baseline_manifest.json").unlink(missing_ok=True)
        self._setup_fully_verified_subtask("st-02", "target2.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-01")
        evaluator.grant_operator_authorization("st-02")

        cleaner = WorkspaceCleaner(scheduler=self.scheduler)
        reporter = ExecutionReporter(self.scheduler)

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futs = [
                pool.submit(cleaner.cleanup_workspace, "st-01"),
                pool.submit(cleaner.cleanup_workspace, "st-02"),
                pool.submit(reporter.generate_and_persist_reports),
                pool.submit(reporter.generate_and_persist_reports),
            ]
            outcomes = [f.result() for f in futs]

        self.assertTrue(outcomes[0]["success"], outcomes[0])
        self.assertTrue(outcomes[1]["success"], outcomes[1])

        json_report = self.work_dir / "execution_report.json"
        md_report = self.work_dir / "execution_report.md"
        self.assertTrue(json_report.exists())
        self.assertTrue(md_report.exists())
        parsed = json.loads(json_report.read_text(encoding="utf-8"))
        summary_map = {item["task_id"]: item for item in parsed["tasks_summary"]}
        self.assertEqual(summary_map["st-01"]["cleanup_status"], "CLEANUP_COMPLETED")
        self.assertEqual(summary_map["st-02"]["cleanup_status"], "CLEANUP_COMPLETED")
        leftover_tmps = [p for p in self.work_dir.glob(".execution_report.*.tmp")]
        self.assertEqual(leftover_tmps, [])

    def test_32_stale_cleanup_pending_recovery(self):
        """32. Stale CLEANUP_PENDING tasks reconcile absent dirs and execute pending cleanups when authorized."""
        import subprocess
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        (self.work_dir / ".baseline_manifest.json").unlink(missing_ok=True)
        self._setup_fully_verified_subtask("st-02", "target2.txt")

        state = self.scheduler.load_state()
        wt1 = Path(state["task_states"]["st-01"]["worktree_path"]).resolve()
        wt2 = Path(state["task_states"]["st-02"]["worktree_path"]).resolve()

        # Simulate st-01 already removed before state updated CLEANUP_PENDING -> CLEANUP_COMPLETED
        subprocess.run(["git", "worktree", "remove", str(wt1)], cwd=self.repo_root, capture_output=True, check=True)
        state["task_states"]["st-01"]["cleanup_status"] = "CLEANUP_PENDING"
        state["task_states"]["st-02"]["cleanup_status"] = "CLEANUP_PENDING"
        self.scheduler.save_state_atomic(state)

        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-02")

        cleaner = WorkspaceCleaner(scheduler=self.scheduler)
        recovered = cleaner.recover_interrupted_cleanups(execute_pending=True)
        self.assertIn("st-01", recovered)
        self.assertIn("st-02", recovered)

        state_after = self.scheduler.load_state()
        self.assertEqual(state_after["task_states"]["st-01"]["cleanup_status"], "CLEANUP_COMPLETED")
        self.assertEqual(state_after["task_states"]["st-02"]["cleanup_status"], "CLEANUP_COMPLETED")
        self.assertFalse(wt2.exists())

    def test_33_retire_worktree_branch_conservative_guards_and_unmerged_preservation(self):
        """33. retire_worktree_branch retires via git branch -d only when removed+verified+merged and refuses unmerged commits."""
        import subprocess
        self._setup_fully_verified_subtask("st-01", "target1.txt")
        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        evaluator.grant_operator_authorization("st-01")
        cleaner = WorkspaceCleaner(scheduler=self.scheduler)
        exp_branch = self.scheduler._get_expected_branch_name("st-01")

        # Refused while worktree still exists
        ok_pre, msg_pre = self.scheduler.retire_worktree_branch("st-01")
        self.assertFalse(ok_pre)
        self.assertIn("ERR_BRANCH_RETIREMENT_BLOCKED", msg_pre)

        # Clean worktree WITHOUT retiring branch first, then add an unmerged commit on the branch
        res_clean = cleaner.cleanup_workspace("st-01", retire_branch=False)
        self.assertTrue(res_clean["success"])
        orig_head = self.scheduler.get_coordinator_head()

        # Create an extra unmerged commit on exp_branch via temporary detached checkout? Easier: update-ref after commit-tree
        unmerged_sha = subprocess.run(
            ["git", "commit-tree", f"{exp_branch}^{{tree}}", "-p", exp_branch, "-m", "Unmerged extra commit"],
            cwd=self.repo_root,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        subprocess.run(
            ["git", "update-ref", f"refs/heads/{exp_branch}", unmerged_sha],
            cwd=self.repo_root,
            capture_output=True,
            check=True,
        )

        ok_unmerged, msg_unmerged = self.scheduler.retire_worktree_branch("st-01")
        self.assertFalse(ok_unmerged)
        self.assertIn("ERR_BRANCH_RETIREMENT_UNMERGED", msg_unmerged)
        state_unmerged = self.scheduler.load_state()
        self.assertEqual(state_unmerged["task_states"]["st-01"]["branch_retirement_status"], "RETAINED_NEEDS_REVIEW")
        ref_check = subprocess.run(
            ["git", "show-ref", "--verify", f"refs/heads/{exp_branch}"],
            cwd=self.repo_root,
            capture_output=True,
            text=True,
        )
        self.assertEqual(ref_check.returncode, 0, "Unmerged branch MUST be preserved!")

        # Reset branch ref back to integrated task_commit_sha and retire safely
        task_sha = state_unmerged["task_states"]["st-01"]["task_commit_sha"]
        subprocess.run(
            ["git", "update-ref", f"refs/heads/{exp_branch}", task_sha],
            cwd=self.repo_root,
            capture_output=True,
            check=True,
        )
        ok_ret, msg_ret = self.scheduler.retire_worktree_branch("st-01")
        self.assertTrue(ok_ret, msg_ret)
        self.assertEqual(self.scheduler.get_coordinator_head(), orig_head)

        state_ret = self.scheduler.load_state()
        self.assertEqual(state_ret["task_states"]["st-01"]["branch_retirement_status"], "BRANCH_RETIRED")
        ref_gone = subprocess.run(
            ["git", "show-ref", "--verify", f"refs/heads/{exp_branch}"],
            cwd=self.repo_root,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(ref_gone.returncode, 0)

        # Idempotent second call
        ok_idem, _ = self.scheduler.retire_worktree_branch("st-01")
        self.assertTrue(ok_idem)

    def test_34_terminal_quarantine_and_clean_reclamation(self):
        """34. Dirty/unmerged terminal worktrees are quarantined; clean empty cancelled/failed worktrees are reclaimed with branch retained."""
        import subprocess

        # Setup st-01 as FAILED with untracked/dirty work -> must quarantine
        self.scheduler.setup_worktree("st-01", branch_slug=self.branch_slug)
        wt1 = self.scheduler._resolve_worktree_path("st-01")
        (wt1 / "recoverable_draft.txt").write_text("WIP work\n", encoding="utf-8")

        # Setup st-02 as FAILED with unmerged commit -> must quarantine
        self.scheduler.setup_worktree("st-02", branch_slug=self.branch_slug)
        wt2 = self.scheduler._resolve_worktree_path("st-02")
        (wt2 / "committed_wip.txt").write_text("Committed WIP\n", encoding="utf-8")
        subprocess.run(["git", "add", "committed_wip.txt"], cwd=wt2, capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "Unmerged WIP"], cwd=wt2, capture_output=True, check=True)

        # Setup st-03 as clean CANCELLED -> must reclaim worktree and retain branch
        self.scheduler.setup_worktree("st-03", branch_slug=self.branch_slug)
        wt3 = self.scheduler._resolve_worktree_path("st-03")

        state = self.scheduler.load_state()
        state["task_states"] = {
            "st-01": {
                "internal_state": "FAILED",
                "worktree_path": str(wt1),
                "worker_process_termination": {"containment_status": "CONTAINED", "pid": os.getpid()},
            },
            "st-02": {
                "internal_state": "FAILED",
                "worktree_path": str(wt2),
                "worker_process_termination": {"containment_status": "CONTAINED", "pid": os.getpid()},
            },
            "st-03": {
                "internal_state": "CANCELLED",
                "worktree_path": str(wt3),
                "worker_process_termination": {"containment_status": "CONTAINED", "pid": os.getpid()},
            },
        }
        self.scheduler.save_state_atomic(state)

        cleaner = WorkspaceCleaner(scheduler=self.scheduler)
        r1 = cleaner.cleanup_or_quarantine_terminal_worktree("st-01", require_operator_auth=False, retire_branch=True)
        r2 = cleaner.cleanup_or_quarantine_terminal_worktree("st-02", require_operator_auth=False, retire_branch=True)
        r3 = cleaner.cleanup_or_quarantine_terminal_worktree("st-03", require_operator_auth=False, retire_branch=True)

        self.assertFalse(r1["success"])
        self.assertTrue(r1.get("quarantined"))
        self.assertEqual(r1["cleanup_status"], "CLEANUP_NEEDS_REVIEW")
        self.assertTrue((wt1 / "recoverable_draft.txt").exists())

        self.assertFalse(r2["success"])
        self.assertTrue(r2.get("quarantined"))
        self.assertEqual(r2["cleanup_status"], "CLEANUP_NEEDS_REVIEW")
        self.assertTrue(wt2.exists())

        self.assertTrue(r3["success"], r3)
        self.assertEqual(r3["cleanup_status"], "CLEANUP_COMPLETED")
        self.assertEqual(r3["branch_retirement_status"], "RETAINED_NOT_INTEGRATED")
        self.assertFalse(wt3.exists())
        br3 = self.scheduler._get_expected_branch_name("st-03")
        ref3 = subprocess.run(["git", "show-ref", "--verify", f"refs/heads/{br3}"], cwd=self.repo_root, capture_output=True)
        self.assertEqual(ref3.returncode, 0, "Non-integrated branch MUST NOT be retired!")

    def test_35_pre_integration_succeeded_task_defers_cleanup_and_preserves_worktree(self):
        """35. Tasks in SUCCEEDED state with pending integration skip cleanup and preserve worktree."""
        ok_wt, wt_path = self.scheduler.setup_worktree("st-01")
        self.assertTrue(ok_wt)
        wt_dir = Path(wt_path)

        (wt_dir / "__pycache__").mkdir(parents=True, exist_ok=True)
        (wt_dir / "__pycache__" / "test.pyc").write_bytes(b"compiled")

        state = self.scheduler.load_state()
        t_info = state.setdefault("task_states", {}).setdefault("st-01", {})
        t_info["internal_state"] = "SUCCEEDED"
        t_info["integration_status"] = "NOT_STARTED"
        t_info["worktree_path"] = wt_path
        t_info["worker_process_termination"] = {
            "containment_status": "CONTAINED",
            "process_tree_reaped": True,
            "exit_code": 0,
        }
        self.scheduler.save_state_atomic(state)

        cleaner = WorkspaceCleaner(scheduler=self.scheduler)
        res = cleaner.cleanup_or_quarantine_terminal_worktree("st-01", require_operator_auth=False)

        self.assertTrue(res["success"])
        self.assertTrue(res.get("skipped_pending_integration"))
        self.assertTrue(wt_dir.exists())

    def test_36_integration_failure_quarantines_and_preserves_worktree(self):
        """36. Tasks with failed integration transition to CLEANUP_NEEDS_REVIEW and preserve worktree."""
        ok_wt, wt_path = self.scheduler.setup_worktree("st-01")
        self.assertTrue(ok_wt)
        wt_dir = Path(wt_path)

        state = self.scheduler.load_state()
        t_info = state.setdefault("task_states", {}).setdefault("st-01", {})
        t_info["internal_state"] = "NEEDS_REVIEW"
        t_info["integration_status"] = "NEEDS_REVIEW"
        t_info["worktree_path"] = wt_path
        t_info["worker_process_termination"] = {
            "containment_status": "CONTAINED",
            "process_tree_reaped": True,
            "exit_code": 1,
        }
        self.scheduler.save_state_atomic(state)

        cleaner = WorkspaceCleaner(scheduler=self.scheduler)
        res = cleaner.cleanup_or_quarantine_terminal_worktree("st-01", require_operator_auth=False)

        self.assertFalse(res["success"])
        self.assertTrue(res.get("quarantined"))
        self.assertEqual(res["cleanup_status"], "CLEANUP_NEEDS_REVIEW")
        self.assertTrue(wt_dir.exists())

    def test_37_repeated_cleanup_is_idempotent(self):
        """37. Repeated cleanup requests on CLEANUP_COMPLETED tasks return idempotent success."""
        state = self.scheduler.load_state()
        state.setdefault("task_states", {}).setdefault("st-01", {})["cleanup_status"] = "CLEANUP_COMPLETED"
        state["task_states"]["st-01"]["internal_state"] = "VERIFIED_INTEGRATED"
        self.scheduler.save_state_atomic(state)

        cleaner = WorkspaceCleaner(scheduler=self.scheduler)
        res1 = cleaner.cleanup_or_quarantine_terminal_worktree("st-01", require_operator_auth=False)
        res2 = cleaner.cleanup_or_quarantine_terminal_worktree("st-01", require_operator_auth=False)

        self.assertTrue(res1["success"])
        self.assertTrue(res1.get("already_cleaned"))
        self.assertTrue(res2["success"])
        self.assertTrue(res2.get("already_cleaned"))

    def test_38_python_multiversion_pycache_does_not_fail_condition_5(self):
        """38. Worktrees containing Python 3.9, 3.10, and 3.12 cpython cache files in __pycache__ do not fail Condition 5."""
        import hashlib
        ok_wt, wt_path = self.scheduler.setup_worktree("st-01")
        self.assertTrue(ok_wt)
        wt_dir = Path(wt_path)

        # Create Python 3.9, 3.10, and 3.12 bytecode cache artifacts inside src/__pycache__ and tests/__pycache__
        (wt_dir / "src" / "__pycache__").mkdir(parents=True, exist_ok=True)
        (wt_dir / "src" / "__pycache__" / "calc.cpython-39.pyc").write_bytes(b"pyc_39")
        (wt_dir / "src" / "__pycache__" / "calc.cpython-310.pyc").write_bytes(b"pyc_310")
        (wt_dir / "src" / "__pycache__" / "calc.cpython-312.pyc").write_bytes(b"pyc_312")

        (wt_dir / "tests" / "__pycache__").mkdir(parents=True, exist_ok=True)
        (wt_dir / "tests" / "__pycache__" / "test_calc.cpython-39.pyc").write_bytes(b"pyc_39")
        (wt_dir / "tests" / "__pycache__" / "test_calc.cpython-310.pyc").write_bytes(b"pyc_310")
        (wt_dir / "tests" / "__pycache__" / "test_calc.cpython-312.pyc").write_bytes(b"pyc_312")

        (wt_dir / ".pytest_cache" / "v" / "cache").mkdir(parents=True, exist_ok=True)
        (wt_dir / ".pytest_cache" / "v" / "cache" / "nodeids").write_text('["test_calc.py::test_add"]', encoding="utf-8")

        coord_head = self.scheduler.get_coordinator_head()
        readme_sha = hashlib.sha256((wt_dir / "README.md").read_bytes().replace(b"\r\n", b"\n")).hexdigest()

        state = self.scheduler.load_state()
        t_info = state.setdefault("task_states", {}).setdefault("st-01", {})
        t_info["internal_state"] = "VERIFIED_INTEGRATED"
        t_info["integration_status"] = "INTEGRATED"
        t_info["post_integration_verification_status"] = "VERIFIED_INTEGRATED"
        t_info["verification_passed"] = True
        t_info["worktree_path"] = wt_path
        t_info["task_commit_status"] = "COMMITTED"
        t_info["task_commit_sha"] = coord_head
        t_info["task_commit_files"] = ["README.md"]
        t_info["task_commit_output_hashes"] = {"README.md": readme_sha}
        t_info["worker_process_termination"] = {
            "containment_status": "CONTAINED",
            "process_tree_reaped": True,
            "exit_code": 0,
        }
        self.scheduler.save_state_atomic(state)

        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        can_clean, reason = evaluator.can_cleanup_worktree("st-01", state=state, require_operator_auth=False)

        self.assertTrue(can_clean, f"Python 3.9/3.10/3.12 __pycache__ files must not fail Condition 5: {reason}")

    def test_39_genuine_untracked_developer_file_blocks_condition_5_cleanup(self):
        """39. Genuine untracked developer files inside worktree still fail Condition 5 and block cleanup."""
        import hashlib
        ok_wt, wt_path = self.scheduler.setup_worktree("st-01")
        self.assertTrue(ok_wt)
        wt_dir = Path(wt_path)

        # Add genuine developer-created untracked file inside worktree
        (wt_dir / "untracked_draft_notes.txt").write_text("untracked developer notes", encoding="utf-8")

        coord_head = self.scheduler.get_coordinator_head()
        readme_sha = hashlib.sha256((wt_dir / "README.md").read_bytes()).hexdigest()

        state = self.scheduler.load_state()
        t_info = state.setdefault("task_states", {}).setdefault("st-01", {})
        t_info["internal_state"] = "VERIFIED_INTEGRATED"
        t_info["integration_status"] = "INTEGRATED"
        t_info["post_integration_verification_status"] = "VERIFIED_INTEGRATED"
        t_info["verification_passed"] = True
        t_info["worktree_path"] = wt_path
        t_info["task_commit_status"] = "COMMITTED"
        t_info["task_commit_sha"] = coord_head
        t_info["task_commit_files"] = ["README.md"]
        t_info["task_commit_output_hashes"] = {"README.md": readme_sha}
        t_info["worker_process_termination"] = {
            "containment_status": "CONTAINED",
            "process_tree_reaped": True,
            "exit_code": 0,
        }
        self.scheduler.save_state_atomic(state)

        evaluator = WorkspaceCleanupEvaluator(scheduler=self.scheduler)
        can_clean, reason = evaluator.can_cleanup_worktree("st-01", state=state, require_operator_auth=False)

        self.assertFalse(can_clean, "Genuine untracked developer file must fail Condition 5")
        self.assertIn("Condition 5 Violation: Worktree contains unpreserved unique files", reason)
        self.assertIn("untracked_draft_notes.txt", reason)


if __name__ == "__main__":
    unittest.main()
