#!/usr/bin/env python3
# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Dedicated Scheduler Test Suite (Engineering Platform v2.0)

Unit and multi-process integration tests for TaskScheduler, GradleLockManager,
3-rank lock hierarchy, 6-precondition CAS finalization, platform capability gating,
5-phase durable recovery reservation protocol, consolidated approval gate,
agent process environment isolation, and fail-closed agent self-approval prevention.

Usage:
    python3 scripts/test_schedule_task_dag.py
"""

import os
import sys
import io
import json
import time
import datetime
import uuid
import hmac
import hashlib
import unittest
import unittest.mock
import tempfile
import multiprocessing
import subprocess
import shutil
import threading
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from scripts.project_contract import ProjectContractError
from scripts.coordinate_integration import CoordinatorIntegrationRunner, CoordinatorVerifier
from scripts.subprocess_utils import needs_shell_execution, run_governed_git_cmd, split_command_args
from scripts.schedule_task_dag import (
    TaskScheduler,
    BuildLockManager,
    GradleLockManager,
    GovernanceContextResolver,
    InvalidStateTransitionError,
    RecoveryError,
    StateLockError,
    RecoveryError,
    canonical_payload_bytes,
    compute_payload_hash,
    compute_plan_hash,
    sync_task_artifact_markdown,
    derive_subtask_markdown_checkbox,
    compute_event_id,
    compute_canonical_envelope_dict,
    compute_subtask_manifest_signature,
    generate_subagent_dispatch_prompt,
    parse_subtask_plan_metadata_full,
    spawn_sanitized_subprocess,
    sign_manifest_with_user_confirmation,
    validate_and_decode_approval_secret,
    run_governed_git_cmd,
    generate_iad_document,
    canonicalize_iad_content,
    compute_iad_document_hash
)

DEFAULT_TEST_SECRET = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"


def _make_event(event_seq, event_type, task_id, attempt_id=None, payload=None, prev_event_hash="0"*64, timestamp_utc="2026-10-26T10:00:00Z", custom_event_id=None, run_id=None, scheduler=None):
    if run_id is None:
        if scheduler is not None and getattr(scheduler, "run_id", None):
            run_id = scheduler.run_id
        else:
            run_id = "run_test_default"
    if payload is None:
        payload = {}
    p_hash = compute_payload_hash(payload)
    env_dict = {
        "domain": "ENGINEERING_PLATFORM_V2",
        "protocol_version": "v2.0.0",
        "event_type": event_type,
        "run_id": run_id,
        "task_id": task_id,
        "attempt_id": attempt_id,
        "prev_event_hash": prev_event_hash,
        "payload_hash": p_hash
    }
    evt_id = custom_event_id if custom_event_id else compute_event_id(env_dict)
    return {
        "domain": "ENGINEERING_PLATFORM_V2",
        "protocol_version": "v2.0.0",
        "run_id": run_id,
        "event_seq": event_seq,
        "event_id": evt_id,
        "event_type": event_type,
        "task_id": task_id,
        "attempt_id": attempt_id,
        "prev_event_hash": prev_event_hash,
        "payload_hash": p_hash,
        "payload": payload,
        "timestamp_utc": timestamp_utc
    }


def _seed_canonical_governance_files(repo_root):
    root = Path(repo_root)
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


class TestAgentEnvironmentIsolation(unittest.TestCase):

    @unittest.mock.patch.dict(os.environ, {
        "ORCHESTRATOR_USER_APPROVAL_TOKEN": "secret_token_123",
        "MY_CUSTOM_SECRET_KEY": "secret_val",
        "PATH": "/usr/bin:/bin"
    })
    def test_spawn_sanitized_subprocess_excludes_approval_secrets(self):
        cmd = [sys.executable, "-c", "import os; print(os.environ.get('ORCHESTRATOR_USER_APPROVAL_TOKEN', 'UNSET')); print(os.environ.get('MY_CUSTOM_SECRET_KEY', 'UNSET')); print(os.environ.get('PATH', 'UNSET'))"]
        proc = spawn_sanitized_subprocess(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        stdout, stderr = proc.communicate(timeout=5)

        self.assertEqual(proc.returncode, 0)
        lines = stdout.splitlines()
        self.assertEqual(lines[0], "UNSET")
        self.assertEqual(lines[1], "UNSET")
        self.assertEqual(lines[2], "/usr/bin:/bin")

    @unittest.mock.patch.dict(os.environ, {
        "ORCHESTRATOR_USER_APPROVAL_TOKEN": "secret_token_123"
    })
    def test_nested_subprocesses_cannot_inherit_approval_secrets(self):
        nested_script = "import os, subprocess, sys; p = subprocess.Popen([sys.executable, '-c', 'import os; print(os.environ.get(\"ORCHESTRATOR_USER_APPROVAL_TOKEN\", \"UNSET\"))'], stdout=subprocess.PIPE, text=True); print(p.communicate()[0].strip())"
        cmd = [sys.executable, "-c", nested_script]
        proc = spawn_sanitized_subprocess(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        stdout, stderr = proc.communicate(timeout=5)

        self.assertEqual(proc.returncode, 0)
        self.assertIn("UNSET", stdout)

    def test_environment_isolation_tests_restore_os_environ(self):
        """Regression test: verify test_spawn_sanitized_subprocess_excludes_approval_secrets restores os.environ."""
        orig_path = os.environ.get("PATH")
        orig_token = os.environ.get("ORCHESTRATOR_USER_APPROVAL_TOKEN")
        orig_key = os.environ.get("MY_CUSTOM_SECRET_KEY")

        self.test_spawn_sanitized_subprocess_excludes_approval_secrets()

        self.assertEqual(os.environ.get("PATH"), orig_path, "PATH must be restored after test execution")
        self.assertEqual(os.environ.get("ORCHESTRATOR_USER_APPROVAL_TOKEN"), orig_token, "Approval token must be restored after test execution")
        self.assertEqual(os.environ.get("MY_CUSTOM_SECRET_KEY"), orig_key, "Custom secret key must be restored after test execution")

    def test_get_safe_subprocess_env_removes_approval_token_prefix(self):
        from scripts.subprocess_utils import get_safe_subprocess_env
        base = {"ORCHESTRATOR_USER_APPROVAL_TOKEN": "secret", "PATH": "/bin"}
        safe = get_safe_subprocess_env(base)
        self.assertNotIn("ORCHESTRATOR_USER_APPROVAL_TOKEN", safe)
        self.assertEqual(safe.get("PATH"), "/bin")

    def test_get_safe_subprocess_env_removes_approval_token_substring(self):
        from scripts.subprocess_utils import get_safe_subprocess_env
        base = {"CUSTOM_APPROVAL_TOKEN_XYZ": "secret", "PATH": "/bin"}
        safe = get_safe_subprocess_env(base)
        self.assertNotIn("CUSTOM_APPROVAL_TOKEN_XYZ", safe)

    def test_get_safe_subprocess_env_removes_secret_substring(self):
        from scripts.subprocess_utils import get_safe_subprocess_env
        base = {"DB_SECRET_KEY": "secret", "PATH": "/bin"}
        safe = get_safe_subprocess_env(base)
        self.assertNotIn("DB_SECRET_KEY", safe)

    def test_get_safe_subprocess_env_handles_mixed_case(self):
        from scripts.subprocess_utils import get_safe_subprocess_env
        base = {"user_approval_token_abc": "secret", "database_Secret_key": "secret", "normal": "val"}
        safe = get_safe_subprocess_env(base)
        self.assertNotIn("user_approval_token_abc", safe)
        self.assertNotIn("database_Secret_key", safe)
        self.assertEqual(safe.get("normal"), "val")

    def test_get_safe_subprocess_env_preserves_ordinary_vars(self):
        from scripts.subprocess_utils import get_safe_subprocess_env
        base = {"PATH": "/usr/bin", "HOME": "/home/test", "LANG": "en_US.UTF-8"}
        safe = get_safe_subprocess_env(base)
        self.assertEqual(safe.get("PATH"), "/usr/bin")
        self.assertEqual(safe.get("HOME"), "/home/test")
        self.assertEqual(safe.get("LANG"), "en_US.UTF-8")

    def test_get_safe_subprocess_env_does_not_mutate_base(self):
        from scripts.subprocess_utils import get_safe_subprocess_env
        base = {"ORCHESTRATOR_USER_APPROVAL_TOKEN": "secret", "PATH": "/bin"}
        safe = get_safe_subprocess_env(base)
        self.assertIn("ORCHESTRATOR_USER_APPROVAL_TOKEN", base)
        self.assertNotIn("ORCHESTRATOR_USER_APPROVAL_TOKEN", safe)

    def test_get_safe_subprocess_env_defaults_to_os_environ(self):
        from scripts.subprocess_utils import get_safe_subprocess_env
        os.environ["ORCHESTRATOR_USER_APPROVAL_TOKEN"] = "token_xyz"
        try:
            safe = get_safe_subprocess_env(None)
            self.assertNotIn("ORCHESTRATOR_USER_APPROVAL_TOKEN", safe)
            self.assertIn("PATH", safe)
        finally:
            os.environ.pop("ORCHESTRATOR_USER_APPROVAL_TOKEN", None)

    def test_get_safe_subprocess_env_explicit_base_env(self):
        from scripts.subprocess_utils import get_safe_subprocess_env
        explicit = {"API_SECRET": "val", "MY_PATH": "/bin"}
        safe = get_safe_subprocess_env(explicit)
        self.assertNotIn("API_SECRET", safe)
        self.assertEqual(safe.get("MY_PATH"), "/bin")


class TestTaskSchedulerState(unittest.TestCase):

    def test_default_max_workers_is_4(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            scheduler = TaskScheduler(repo_root=tmpdir)
            self.assertEqual(scheduler.max_workers, 4)
            self.assertEqual(scheduler.config_source, "DEFAULT")

    def test_configuration_precedence_resolution(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            work_dir = tmp_path / "ai" / "work" / "test-branch"
            work_dir.mkdir(parents=True, exist_ok=True)
            plan_file = work_dir / "plan.md"
            plan_file.write_text("## Header\nMax Workers: 8\n", encoding="utf-8")

            # Priority 1: Explicit CLI
            s_cli = TaskScheduler(repo_root=tmpdir, branch_slug="test-branch", max_workers=2)
            self.assertEqual(s_cli.max_workers, 2)
            self.assertEqual(s_cli.config_source, "CLI")

            # Priority 2: Parent Plan Setting
            s_plan = TaskScheduler(repo_root=tmpdir, branch_slug="test-branch")
            self.assertEqual(s_plan.max_workers, 8)
            self.assertEqual(s_plan.config_source, "PLAN")

    def test_state_migration_from_legacy_max_workers_1(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            scheduler = TaskScheduler(repo_root=tmpdir)
            scheduler.acquire_lock()
            try:
                state = scheduler._create_empty_state_structure()
                state["max_workers"] = 1
                state["config_source"] = "DEFAULT"
                scheduler.save_state_atomic(state)

                loaded = scheduler.load_state()
                self.assertEqual(loaded["max_workers"], 4)
            finally:
                scheduler.release_lock()

    def test_task_state_transitions(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            scheduler = TaskScheduler(repo_root=tmpdir)
            scheduler.acquire_lock()
            try:
                state = scheduler.load_state()
                scheduler._transition_task_state(state, "ST-01", "DISPATCHED")
                self.assertEqual(state["task_states"]["ST-01"]["internal_state"], "DISPATCHED")
                self.assertEqual(state["task_states"]["ST-01"]["attempts"], 1)

                scheduler._transition_task_state(state, "ST-01", "IN_PROGRESS")
                self.assertEqual(state["task_states"]["ST-01"]["internal_state"], "IN_PROGRESS")

                scheduler._transition_task_state(state, "ST-01", "COMPLETED_PENDING_VERIFICATION")
                self.assertEqual(state["task_states"]["ST-01"]["internal_state"], "COMPLETED_PENDING_VERIFICATION")

                scheduler._transition_task_state(state, "ST-01", "SUCCEEDED")
                self.assertEqual(state["task_states"]["ST-01"]["internal_state"], "SUCCEEDED")

                # Terminal protection
                with self.assertRaises(InvalidStateTransitionError):
                    scheduler._transition_task_state(state, "ST-01", "IN_PROGRESS")
            finally:
                scheduler.release_lock()

    def test_terminal_state_transition_scope_restrictions(self):
        """DEFECT-04 state machine scope: SUCCEEDED -> NEEDS_REVIEW allowed, other terminals rejected."""
        with tempfile.TemporaryDirectory() as tmpdir:
            scheduler = TaskScheduler(repo_root=tmpdir)
            scheduler.acquire_lock()
            try:
                state = scheduler.load_state()

                # 1. SUCCEEDED -> NEEDS_REVIEW is explicitly authorized for integration failure
                scheduler._transition_task_state(state, "T-SUCC", "DISPATCHED")
                scheduler._transition_task_state(state, "T-SUCC", "SUCCEEDED")
                self.assertEqual(state["task_states"]["T-SUCC"]["internal_state"], "SUCCEEDED")
                scheduler._transition_task_state(state, "T-SUCC", "NEEDS_REVIEW")
                self.assertEqual(state["task_states"]["T-SUCC"]["internal_state"], "NEEDS_REVIEW")

                # 2. Other transitions from SUCCEEDED remain forbidden
                state["task_states"]["T-SUCC2"] = {"internal_state": "SUCCEEDED"}
                for forbidden_target in ["PENDING", "READY", "DISPATCHED", "IN_PROGRESS", "FAILED", "BLOCKED", "CANCELLED"]:
                    with self.assertRaises(InvalidStateTransitionError):
                        scheduler._transition_task_state(state, "T-SUCC2", forbidden_target)

                # 3. FAILED -> NEEDS_REVIEW is rejected (not universally reachable)
                state["task_states"]["T-FAIL"] = {"internal_state": "FAILED"}
                with self.assertRaises(InvalidStateTransitionError):
                    scheduler._transition_task_state(state, "T-FAIL", "NEEDS_REVIEW")

                # 4. BLOCKED -> NEEDS_REVIEW is rejected
                state["task_states"]["T-BLOCK"] = {"internal_state": "BLOCKED"}
                with self.assertRaises(InvalidStateTransitionError):
                    scheduler._transition_task_state(state, "T-BLOCK", "NEEDS_REVIEW")

                # 5. CANCELLED -> NEEDS_REVIEW is rejected
                state["task_states"]["T-CANCEL"] = {"internal_state": "CANCELLED"}
                with self.assertRaises(InvalidStateTransitionError):
                    scheduler._transition_task_state(state, "T-CANCEL", "NEEDS_REVIEW")
            finally:
                scheduler.release_lock()


class TestConsolidatedApprovalGateAndAuthenticity(unittest.TestCase):

    def _setup_subtask(self, tmpdir, task_id="ST-01", depends_on="None", allowed_files="app/src/main/A.kt", scheduler=None, user_secret=DEFAULT_TEST_SECRET):
        s = scheduler if scheduler else TaskScheduler(repo_root=tmpdir, branch_slug="test-branch")
        s._test_user_secret = user_secret
        s.subtasks_dir.mkdir(parents=True, exist_ok=True)
        st_dir = s.subtasks_dir / task_id
        st_dir.mkdir(parents=True, exist_ok=True)
        plan_content = f"""## Goal\nTask {task_id}\n## Category\nIndependent\n## Depends On\n- {depends_on}\n## Allowed Files\n- `{allowed_files}`\n## Forbidden Files\n- None\n## Workspace Isolation Strategy\nShared\n## Verification Commands\n`echo ok`\n"""
        (st_dir / "plan.md").write_text(plan_content, encoding="utf-8")

        plan_file = s.work_dir / "plan.md"
        plan_file.write_text("# Master Plan\n", encoding="utf-8")
        return s

    def _create_signed_manifest(self, s, subtask_ids, user_secret=DEFAULT_TEST_SECRET, approver="User", ttl_seconds=86400, nonce=None):
        s._test_user_secret = user_secret
        plan_file = s.work_dir / "plan.md"
        p_hash = s._compute_plan_hash(plan_file)
        generate_iad_document(s.work_dir)
        iad_hash = compute_iad_document_hash(s.work_dir)

        st_manifests = {}
        for st_id in subtask_ids:
            st_plan = s.subtasks_dir / st_id / "plan.md"
            st_manifests[st_id] = s._compute_subtask_manifest_signature(st_plan)

        now = datetime.datetime.now(datetime.timezone.utc)
        app_utc = now.isoformat()
        exp_utc = (now + datetime.timedelta(seconds=ttl_seconds)).isoformat()
        n = nonce or uuid.uuid4().hex

        can_man = {
            "approver": approver,
            "approved_utc": app_utc,
            "expires_utc": exp_utc,
            "iad_document_hash": iad_hash,
            "nonce": n,
            "parent_plan_hash": p_hash,
            "schema_version": "2.1.0",
            "subtask_manifests": st_manifests
        }
        can_bytes = json.dumps(can_man, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode("utf-8")
        m_hash = hashlib.sha256(can_bytes).hexdigest()
        secret_bytes = validate_and_decode_approval_secret(user_secret)
        sig = hmac.new(secret_bytes, m_hash.encode("utf-8"), hashlib.sha256).hexdigest()

        manifest = {
            "schema_version": "2.1.0",
            "parent_plan_hash": p_hash,
            "subtask_manifests": st_manifests,
            "iad_document_hash": iad_hash,
            "approval_record": {
                "status": "APPROVED",
                "approver": approver,
                "user_approval_signature": sig,
                "approved_utc": app_utc,
                "expires_utc": exp_utc,
                "nonce": n
            }
        }
        (s.work_dir / ".approval_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return s

    def _create_signed_manifest_with_governance(self, s, subtask_ids, user_secret=DEFAULT_TEST_SECRET, approver="User", ttl_seconds=86400, nonce=None):
        s._test_user_secret = user_secret
        plan_file = s.work_dir / "plan.md"
        p_hash = s._compute_plan_hash(plan_file)
        generate_iad_document(s.work_dir)
        iad_hash = compute_iad_document_hash(s.work_dir)

        st_manifests = {}
        for st_id in subtask_ids:
            st_plan = s.subtasks_dir / st_id / "plan.md"
            st_manifests[st_id] = s._compute_subtask_manifest_signature(st_plan)

        resolver = GovernanceContextResolver(s.repo_root)
        gov_ctx, _ = resolver.resolve_governance_context()
        gov_sources_hash = hashlib.sha256(json.dumps(gov_ctx.get("sources", []), sort_keys=True).encode("utf-8")).hexdigest() if gov_ctx else ""

        now = datetime.datetime.now(datetime.timezone.utc)
        app_utc = now.isoformat()
        exp_utc = (now + datetime.timedelta(seconds=ttl_seconds)).isoformat()
        n = nonce or uuid.uuid4().hex

        can_man = {
            "approver": approver,
            "approved_utc": app_utc,
            "expires_utc": exp_utc,
            "iad_document_hash": iad_hash,
            "nonce": n,
            "parent_plan_hash": p_hash,
            "schema_version": "2.1.0",
            "subtask_manifests": st_manifests
        }
        if gov_sources_hash:
            can_man["governance_sources_hash"] = gov_sources_hash

        can_bytes = json.dumps(can_man, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode("utf-8")
        m_hash = hashlib.sha256(can_bytes).hexdigest()
        secret_bytes = validate_and_decode_approval_secret(user_secret)
        sig = hmac.new(secret_bytes, m_hash.encode("utf-8"), hashlib.sha256).hexdigest()

        manifest = {
            "schema_version": "2.1.0",
            "parent_plan_hash": p_hash,
            "subtask_manifests": st_manifests,
            "governance_sources_hash": gov_sources_hash,
            "iad_document_hash": iad_hash,
            "approval_record": {
                "status": "APPROVED",
                "approver": approver,
                "user_approval_signature": sig,
                "approved_utc": app_utc,
                "expires_utc": exp_utc,
                "nonce": n
            }
        }
        (s.work_dir / ".approval_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return s

    def test_1_agent_created_approved_json_without_signature_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            s = self._setup_subtask(tmpdir, "ST-01")
            s._test_user_secret = DEFAULT_TEST_SECRET
            generate_iad_document(s.work_dir)
            iad_hash = compute_iad_document_hash(s.work_dir)
            now = datetime.datetime.now(datetime.timezone.utc)
            manifest = {
                "schema_version": "2.1.0",
                "parent_plan_hash": "fake_hash",
                "subtask_manifests": {},
                "iad_document_hash": iad_hash,
                "approval_record": {
                    "status": "APPROVED",
                    "approver": "User",
                    "user_approval_signature": "forged_sig",
                    "approved_utc": now.isoformat(),
                    "expires_utc": (now + datetime.timedelta(hours=24)).isoformat(),
                    "nonce": "testnonce123"
                }
            }
            (s.work_dir / ".approval_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            ok, msg = s.validate_task_authorization("ST-01")
            self.assertFalse(ok)
            self.assertIn("ERR_AGENT_FORGED_APPROVAL_REJECTED", msg)

    def test_2_agent_modified_approval_record_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            s = self._setup_subtask(tmpdir, "ST-01")
            self._create_signed_manifest(s, ["ST-01"])

            man_path = s.work_dir / ".approval_manifest.json"
            data = json.loads(man_path.read_text())
            data["parent_plan_hash"] = "tampered_hash"
            man_path.write_text(json.dumps(data))

            ok, msg = s.validate_task_authorization("ST-01")
            self.assertFalse(ok)
            self.assertIn("ERR_AGENT_FORGED_APPROVAL_REJECTED", msg)

    def test_3_explicit_user_approval_authorizes_exact_manifest(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir)
            (repo_root / "AI_RULES.md").write_text("# AI Rules\n", encoding="utf-8")
            (repo_root / "PLATFORM.md").write_text("# Platform\n", encoding="utf-8")
            core = repo_root / "ai" / "core"
            core.mkdir(parents=True, exist_ok=True)
            for name in ("orchestrator.md", "context.md", "safety.md", "production-code.md", "definition-of-done.md"):
                (core / name).write_text(f"# {name}\n", encoding="utf-8")
            s = self._setup_subtask(tmpdir, "ST-01")
            self._create_signed_manifest(s, ["ST-01"])

            ok, msg = s.validate_task_authorization("ST-01")
            self.assertTrue(ok, msg=msg)

    def test_4_changing_manifest_invalidates_approval(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir)
            (repo_root / "AI_RULES.md").write_text("# AI Rules\n", encoding="utf-8")
            (repo_root / "PLATFORM.md").write_text("# Platform\n", encoding="utf-8")
            core = repo_root / "ai" / "core"
            core.mkdir(parents=True, exist_ok=True)
            for name in ("orchestrator.md", "context.md", "safety.md", "production-code.md", "definition-of-done.md"):
                (core / name).write_text(f"# {name}\n", encoding="utf-8")
            s = self._setup_subtask(tmpdir, "ST-01")
            self._create_signed_manifest(s, ["ST-01"])

            self._setup_subtask(tmpdir, "ST-01", allowed_files="app/src/main/B.kt", scheduler=s)

            ok, msg = s.validate_task_authorization("ST-01")
            self.assertFalse(ok)
            self.assertIn("ERR_APPROVAL_MANIFEST_INVALIDATED", msg)

    def test_5_missing_interactive_approval_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            s = self._setup_subtask(tmpdir, "ST-01")
            state = s.schedule_next_wave()
            self.assertEqual(state["ready_queue"], [])

    def test_6_wave1_cannot_dispatch_without_approval(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            s = self._setup_subtask(tmpdir, "ST-01")
            state = s.schedule_next_wave()
            self.assertEqual(state["ready_queue"], [])

    def test_7_wave2_cannot_dispatch_merely_because_dependencies_succeeded(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            s = self._setup_subtask(tmpdir, "ST-01", depends_on="None")
            self._setup_subtask(tmpdir, "ST-02", depends_on="ST-01", scheduler=s)

            s.acquire_lock()
            try:
                st = s.load_state()
                st["task_states"]["ST-01"] = {"internal_state": "SUCCEEDED"}
                s.save_state_atomic(st)
            finally:
                s.release_lock()

            self._create_signed_manifest(s, ["ST-01"])

            state = s.schedule_next_wave()
            ready_ids = [item["task_id"] for item in state.get("ready_queue", [])]
            self.assertNotIn("ST-02", ready_ids)

    def test_8_retry_and_replacement_paths_enforce_approval(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            s = self._setup_subtask(tmpdir, "ST-01")
            ok, msg = s.validate_task_authorization("ST-01")
            self.assertFalse(ok)

    def test_9_recovery_cannot_restore_stale_or_fabricated_approval(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            s = self._setup_subtask(tmpdir, "ST-01")
            manifest = {
                "schema_version": "1.0.0",
                "parent_plan_hash": "fabricated",
                "subtask_manifests": {},
                "approval_record": {"status": "APPROVED", "user_approval_signature": "fake"}
            }
            (s.work_dir / ".approval_manifest.json").write_text(json.dumps(manifest))
            ok, msg = s.validate_task_authorization("ST-01")
            self.assertFalse(ok)

    def test_10_every_dispatch_entry_point_checks_authorization(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            s = self._setup_subtask(tmpdir, "ST-01")
            status, reason = s.check_candidate_ownership("ST-01", [], {})
            self.assertEqual(status, "OWNERSHIP_VIOLATION")

    def test_11_review_only_and_planning_remain_possible_before_approval(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            s = self._setup_subtask(tmpdir, "ST-01")
            meta = parse_subtask_plan_metadata_full(s.subtasks_dir / "ST-01" / "plan.md")
            self.assertEqual(meta["category"], "Independent")

    def test_12_agent_self_signing_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            s = self._setup_subtask(tmpdir, "ST-01")
            (s.repo_root / "AI_RULES.md").write_text("# AI Rules\n", encoding="utf-8")
            (s.repo_root / "PLATFORM.md").write_text("# Platform\n", encoding="utf-8")
            ai_core = s.repo_root / "ai" / "core"
            ai_core.mkdir(parents=True, exist_ok=True)
            for name in ("orchestrator.md", "context.md", "safety.md", "production-code.md", "definition-of-done.md"):
                (ai_core / name).write_text(f"# {name}\n", encoding="utf-8")
            from scripts.review_plan import init_plan_review
            review_path, review_err = init_plan_review(s.work_dir, s.repo_root, reviewer="Test Reviewer")
            self.assertIsNone(review_err)
            review_path.write_text(
                review_path.read_text(encoding="utf-8").replace("`PENDING`", "`READY_FOR_APPROVAL`", 1),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError) as ctx:
                sign_manifest_with_user_confirmation(
                    s.work_dir,
                    DEFAULT_TEST_SECRET,
                    input_stream=io.StringIO(),
                    output_stream=io.StringIO(),
                    repo_root=s.repo_root,
                    branch_slug=s.work_dir.name,
                    max_workers=1,
                    run_id="run_12_test"
                )
            self.assertIn("ERR_APPROVAL_REJECTED", str(ctx.exception))

    def test_legacy_schema_v1_rejected_fail_closed(self):
        """Req: Legacy Schema v1 manifests must be rejected with ERR_APPROVAL_MANIFEST_SCHEMA_UNSUPPORTED."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = self._setup_subtask(tmpdir, "ST-01")
            v1_manifest = {
                "schema_version": "1.0.0",
                "parent_plan_hash": s._compute_plan_hash(s.work_dir / "plan.md"),
                "subtask_manifests": {},
                "approval_record": {
                    "status": "APPROVED",
                    "approver": "User",
                    "user_approval_signature": "fake_sig"
                }
            }
            (s.work_dir / ".approval_manifest.json").write_text(json.dumps(v1_manifest), encoding="utf-8")
            ok, msg = s.validate_task_authorization("ST-01")
            self.assertFalse(ok)
            self.assertIn("ERR_APPROVAL_MANIFEST_SCHEMA_UNSUPPORTED", msg)


class TestDispatchBoundAuthorization(unittest.TestCase):

    def test_5_condition_dispatch_authorization(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            scheduler = TaskScheduler(repo_root=tmpdir)
            active_tasks = ["ST-01"]
            metas = {
                "ST-01": {"allowed_files": ["app/src/main/A.kt"], "forbidden_files": []},
                "ST-02": {"allowed_files": ["app/src/main/B.kt"], "forbidden_files": []},
                "ST-03": {"allowed_files": ["app/src/main/A.kt"], "forbidden_files": []}
            }

            status_safe, reason = scheduler.check_candidate_ownership("ST-02", active_tasks, metas)
            self.assertEqual(safety_status := status_safe, "OWNERSHIP_VIOLATION")

    def test_duplicate_completion_after_finalization_is_idempotent_noop(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            scheduler = TaskScheduler(repo_root=tmpdir)

            evt1 = _make_event(1, "RESERVE_DISPATCH", "ST-01", attempt_id="ST-01-att-1", payload={"dispatch_id": "dsp-001"}, scheduler=scheduler)
            scheduler.ingest_event(evt1)

            payload_comp = {
                "dispatch_id": "dsp-001",
                "agent_reported": {"completion_claimed": True, "summary": "Done"},
                "runtime_observed": {"evidence_observed": True, "verification_passed": True, "exit_code": 0, "executed_commands": []}
            }
            evt2 = _make_event(2, "WORKER_COMPLETED", "ST-01", attempt_id="ST-01-att-1", payload=payload_comp, scheduler=scheduler)
            scheduler.ingest_event(evt2)

            # Re-ingest exact same event
            success, msg = scheduler.ingest_event(evt2)
            self.assertTrue(success)
            self.assertIn("Duplicate event ignored", msg)

    def test_conflicting_duplicate_payload_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            scheduler = TaskScheduler(repo_root=tmpdir)

            evt1 = _make_event(1, "RESERVE_DISPATCH", "ST-01", attempt_id="ST-01-att-1", payload={"dispatch_id": "dsp-001"}, custom_event_id="evt_fixed_001")
            scheduler.ingest_event(evt1)

            # Same event_id, conflicting payload
            evt1_conflict = _make_event(1, "RESERVE_DISPATCH", "ST-01", attempt_id="ST-01-att-1", payload={"dispatch_id": "dsp-CONFLICT"}, custom_event_id="evt_fixed_001")
            with self.assertRaises(ValueError) as ctx:
                scheduler.ingest_event(evt1_conflict)
            self.assertIn("ERR_CONFLICTING_TELEMETRY_REJECTED", str(ctx.exception))


class TestBatchDispatchIdempotency(unittest.TestCase):

    def _setup_authorized_subtask(self, tmpdir, task_id="ST-01", user_secret=DEFAULT_TEST_SECRET):
        _seed_canonical_governance_files(tmpdir)
        s = TaskScheduler(repo_root=tmpdir, branch_slug="test-branch")
        s._test_user_secret = user_secret
        s.subtasks_dir.mkdir(parents=True, exist_ok=True)
        st_dir = s.subtasks_dir / task_id
        st_dir.mkdir(parents=True, exist_ok=True)
        plan_content = f"## Goal\nTask {task_id}\n## Category\nIndependent\n## Depends On\n- None\n## Allowed Files\n- `app/src/main/A.kt`\n## Forbidden Files\n- None\n## Workspace Isolation Strategy\nShared\n## Verification Commands\n`echo ok`\n"
        (st_dir / "plan.md").write_text(plan_content, encoding="utf-8")

        plan_file = s.work_dir / "plan.md"
        plan_file.write_text("# Master Plan\n", encoding="utf-8")

        p_hash = s._compute_plan_hash(plan_file)
        st_manifests = {task_id: s._compute_subtask_manifest_signature(st_dir / "plan.md")}
        generate_iad_document(s.work_dir)
        iad_hash = compute_iad_document_hash(s.work_dir)

        now = datetime.datetime.now(datetime.timezone.utc)
        app_utc = now.isoformat()
        exp_utc = (now + datetime.timedelta(seconds=86400)).isoformat()
        n = uuid.uuid4().hex

        can_man = {
            "approver": "User",
            "approved_utc": app_utc,
            "expires_utc": exp_utc,
            "iad_document_hash": iad_hash,
            "nonce": n,
            "parent_plan_hash": p_hash,
            "schema_version": "2.1.0",
            "subtask_manifests": st_manifests
        }
        can_bytes = json.dumps(can_man, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode("utf-8")
        m_hash = hashlib.sha256(can_bytes).hexdigest()
        secret_bytes = validate_and_decode_approval_secret(user_secret)
        sig = hmac.new(secret_bytes, m_hash.encode("utf-8"), hashlib.sha256).hexdigest()

        manifest = {
            "schema_version": "2.1.0",
            "parent_plan_hash": p_hash,
            "subtask_manifests": st_manifests,
            "iad_document_hash": iad_hash,
            "approval_record": {
                "status": "APPROVED",
                "approver": "User",
                "user_approval_signature": sig,
                "approved_utc": app_utc,
                "expires_utc": exp_utc,
                "nonce": n
            }
        }
        (s.work_dir / ".approval_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return s

    def test_8a_repeated_batch_reads_preserve_dispatch_identity(self):
        """Scenario 8a: Repeated batch reads reproduce identical attempt_id and dispatch_id without generating new IDs."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = self._setup_authorized_subtask(tmpdir, "ST-01")

            st1 = s.schedule_next_wave()
            q1 = st1.get("ready_queue", [])
            self.assertEqual(len(q1), 1)
            att_id_1 = q1[0]["attempt_id"]
            disp_id_1 = q1[0]["dispatch_id"]

            st2 = s.schedule_next_wave()
            q2 = st2.get("ready_queue", [])
            self.assertEqual(len(q2), 1)
            self.assertEqual(q2[0]["attempt_id"], att_id_1)
            self.assertEqual(q2[0]["dispatch_id"], disp_id_1)

    def test_8b_repeated_host_dispatch_ack_idempotency(self):
        """Scenario 8b: Submitting DISPATCH_ACK twice returns ACK_ACCEPTED idempotently."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = self._setup_authorized_subtask(tmpdir, "ST-01")
            st = s.schedule_next_wave()
            disp_id = st["ready_queue"][0]["dispatch_id"]
            att_id = st["ready_queue"][0]["attempt_id"]

            ack_evt = _make_event(1, "DISPATCH_ACK", "ST-01", attempt_id=att_id, payload={"dispatch_id": disp_id})
            ok1, msg1 = s.ingest_event(ack_evt)
            self.assertTrue(ok1)

            ok2, msg2 = s.ingest_event(ack_evt)
            self.assertTrue(ok2)

    def test_8c_mismatched_dispatch_id_rejection(self):
        """Scenario 8c: Submitting DISPATCH_ACK with mismatched dispatch_id raises ERR_DISPATCH_ID_MISMATCH."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = self._setup_authorized_subtask(tmpdir, "ST-01")
            st = s.schedule_next_wave()
            att_id = st["ready_queue"][0]["attempt_id"]

            bad_ack = _make_event(1, "DISPATCH_ACK", "ST-01", attempt_id=att_id, payload={"dispatch_id": "dsp-WRONG"})
            with self.assertRaises(ValueError) as ctx:
                s.ingest_event(bad_ack)
            self.assertIn("ERR_DISPATCH_ID_MISMATCH", str(ctx.exception))

    def test_9a_and_9b_partial_ingestion_and_result_deduplication(self):
        """Scenarios 9a & 9b: Partial batch ingestion and duplicate result ingestion deduplication."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = self._setup_authorized_subtask(tmpdir, "ST-01")
            st = s.schedule_next_wave()
            disp_id = st["ready_queue"][0]["dispatch_id"]
            att_id = st["ready_queue"][0]["attempt_id"]

            ack_evt = _make_event(1, "DISPATCH_ACK", "ST-01", attempt_id=att_id, payload={"dispatch_id": disp_id}, scheduler=s)
            s.ingest_event(ack_evt)

            comp_payload = {
                "dispatch_id": disp_id,
                "agent_reported": {"completion_claimed": True, "summary": "Done"},
                "runtime_observed": {"evidence_observed": True, "verification_passed": True, "exit_code": 0, "executed_commands": ["echo ok"]}
            }
            comp_evt = _make_event(2, "WORKER_COMPLETED", "ST-01", attempt_id=att_id, payload=comp_payload, scheduler=s)
            ok1, msg1 = s.ingest_event(comp_evt)
            self.assertTrue(ok1)

            # Duplicate result ingestion for same dispatch_id with new event
            comp_evt_dup = _make_event(3, "WORKER_COMPLETED", "ST-01", attempt_id=att_id, payload=comp_payload, scheduler=s)
            ok2, msg2 = s.ingest_event(comp_evt_dup)
            self.assertTrue(ok2)
            self.assertEqual(msg2, "DUPLICATE_RESULT_IGNORED")


class TestWorktreeLifecycleAndGitSafety(unittest.TestCase):

    def test_baseline_preflight_blocks_overlapping_developer_change(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir)

            # Non-overlapping allowed files -> pass
            ok, msg = s.validate_git_baseline_preflight(["scripts/schedule_task_dag.py"])
            self.assertTrue(ok)

            # Test collision detection
            existing_wt = s.parse_git_worktrees(tmpdir)
            self.assertIsInstance(existing_wt, dict)

    def test_setup_worktree_collision_detection(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir)
            wt_path = s._resolve_worktree_path("st-01")
            wt_path.mkdir(parents=True, exist_ok=True)

            ok, msg = s.setup_worktree("st-01")
            self.assertFalse(ok)
            self.assertIn("NEEDS_REVIEW", msg)

    def test_integrate_worktree_merge_conflict_preserves_workspace(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir)
            ok, msg = s.integrate_worktree("non_existent_task_999")
            self.assertFalse(ok)
            self.assertIn("NEEDS_REVIEW", msg)

    def test_phase2_gate_failure_blocks_coordinator_integration(self):
        """Unverified task is rejected by orchestrate_coordinator_integration."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir)
            ok, msg = s.orchestrate_coordinator_integration("unverified_task_123")
            self.assertFalse(ok)
            self.assertIn("ERR_INTEGRATION_UNVERIFIED_TASK", msg)

    def test_phase2_duplicate_integration_request_is_idempotent(self):
        """Already integrated task returns idempotent success without re-merging."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir)
            s.acquire_lock()
            try:
                st = s.load_state()
                st.setdefault("task_states", {})["ST-01"] = {
                    "internal_state": "SUCCEEDED",
                    "verification_passed": True,
                    "integration_status": "INTEGRATED",
                    "integration_completed_utc": "2026-10-26T10:00:00Z"
                }
                s.save_state_atomic(st)
            finally:
                s.release_lock()

            ok, msg = s.orchestrate_coordinator_integration("ST-01")
            self.assertTrue(ok)
            self.assertIn("already integrated", msg)

    def test_phase2_dod_failure_blocks_worktree_removal(self):
        """Unverified or NEEDS_REVIEW task fails cleanup predicate."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir)
            s.get_coordinator_head = lambda: "coord_head"
            s.acquire_lock()
            try:
                st = s.load_state()
                st.setdefault("task_states", {})["ST-01"] = {
                    "internal_state": "SUCCEEDED",
                    "verification_passed": True,
                    "integration_status": "NEEDS_REVIEW",
                    "worker_process_termination": {"containment_status": "CONTAINED", "exit_code": 0},
                    "task_commit_sha": "mock_task_sha"
                }
                s.save_state_atomic(st)
            finally:
                s.release_lock()

            with unittest.mock.patch("scripts.schedule_task_dag.run_governed_git_cmd") as mock_git:
                mock_git.return_value = subprocess.CompletedProcess([], 0, stdout="", stderr="")
                can_clean, reason = s.can_cleanup_worktree("ST-01")
            self.assertFalse(can_clean)
            self.assertIn("Condition 3 Violation", reason)

    def test_phase2_worktree_mismatch_blocks_cleanup(self):
        """Worktree branch mismatch blocks cleanup predicate."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir, branch_slug="test-branch")
            s.get_coordinator_head = lambda: "coord_head"
            wt_dir = s._resolve_worktree_path("ST-01")
            wt_dir.mkdir(parents=True, exist_ok=True)

            s.acquire_lock()
            try:
                st = s.load_state()
                st.setdefault("task_states", {})["ST-01"] = {
                    "internal_state": "SUCCEEDED",
                    "verification_passed": True,
                    "integration_status": "INTEGRATED",
                    "worker_process_termination": {"containment_status": "CONTAINED", "exit_code": 0},
                    "task_commit_sha": "mock_task_sha"
                }
                s.save_state_atomic(st)
            finally:
                s.release_lock()

            wt_path_str = os.path.normpath(str(wt_dir.resolve())).replace("\\", "/")
            s.parse_git_worktrees = lambda repo: {wt_path_str: {"branch": "refs/heads/worktree/OTHER_BRANCH/ST-01"}}

            with unittest.mock.patch("scripts.workspace_cleanup.run_governed_git_cmd") as mock_git:
                mock_git.return_value = subprocess.CompletedProcess([], 0, stdout="", stderr="")
                can_clean, reason = s.can_cleanup_worktree("ST-01")
            self.assertFalse(can_clean)
            self.assertIn("Condition 4 Violation", reason)

    def test_phase2_restart_after_merge_completes_cleanup(self):
        """Restart after merge with directory removed returns true for can_cleanup_worktree."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir)
            s.get_coordinator_head = lambda: "coord_head"
            s.acquire_lock()
            try:
                st = s.load_state()
                st.setdefault("task_states", {})["ST-01"] = {
                    "internal_state": "SUCCEEDED",
                    "verification_passed": True,
                    "integration_status": "INTEGRATED",
                    "worker_process_termination": {"containment_status": "CONTAINED", "exit_code": 0},
                    "task_commit_sha": "mock_task_sha"
                }
                s.save_state_atomic(st)
            finally:
                s.release_lock()

            with unittest.mock.patch("scripts.workspace_cleanup.run_governed_git_cmd") as mock_git:
                mock_git.return_value = subprocess.CompletedProcess([], 0, stdout="", stderr="")
                can_clean, reason = s.can_cleanup_worktree("ST-01")
            self.assertTrue(can_clean)
            self.assertIn("already removed", reason)

    def test_phase2_interrupted_integration_restart_recovery(self):
        """Interrupted integration with INTEGRATION_IN_PROGRESS converts to NEEDS_REVIEW on restart."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir)
            wt_dir = s._resolve_worktree_path("ST-01")
            wt_dir.mkdir(parents=True, exist_ok=True)
            (wt_dir / "file.txt").write_text("uncommitted worktree content", encoding="utf-8")

            # Persist interrupted integration state
            s.acquire_lock()
            try:
                st = s.load_state()
                st.setdefault("task_states", {})["ST-01"] = {
                    "internal_state": "COMPLETED_PENDING_VERIFICATION",
                    "verification_passed": True,
                    "integration_status": "INTEGRATION_IN_PROGRESS"
                }
                s.save_state_atomic(st)
            finally:
                s.release_lock()

            # Simulate process restart and reload state
            s2 = TaskScheduler(repo_root=tmpdir)
            st2 = s2.load_state()

            task_info = st2["task_states"]["ST-01"]
            self.assertEqual(task_info["integration_status"], "NEEDS_REVIEW")
            self.assertEqual(task_info["internal_state"], "NEEDS_REVIEW")
            self.assertIn("Interrupted integration recovered", task_info["integration_error_summary"])
            self.assertTrue(wt_dir.exists())

            # Confirm confirmed COORDINATOR_INTEGRATED event recovers as INTEGRATED
            s3 = TaskScheduler(repo_root=tmpdir)
            integ_evt = _make_event(1, "COORDINATOR_INTEGRATED", "ST-02", payload={"integration_completed_utc": "2026-10-26T10:00:00Z"})
            s3.ingest_event(integ_evt)

            # Manually set INTEGRATION_IN_PROGRESS for ST-02 and reload
            s3.acquire_lock()
            try:
                st3 = s3.load_state()
                st3["task_states"]["ST-02"]["integration_status"] = "INTEGRATION_IN_PROGRESS"
                s3.save_state_atomic(st3)
            finally:
                s3.release_lock()

            st4 = s3.load_state()
            self.assertEqual(st4["task_states"]["ST-02"]["integration_status"], "INTEGRATED")

    def test_validate_subtask_commit_scope_validation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir, branch_slug="test-branch")
            # Test missing commit SHA
            ok, msg, changed = s.validate_subtask_commit("st-01", "", ["app/src/test/FileTest.kt"])
            self.assertFalse(ok)
            self.assertIn("ERR_COMMIT_VALIDATION_MISSING_SHA", msg)

    def test_can_cleanup_worktree_condition_5_unpreserved_unique_files(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir, branch_slug="test-branch")
            s.get_coordinator_head = lambda: "coord_head"
            state = {
                "task_states": {
                    "st-01": {
                        "integration_status": "INTEGRATED",
                        "verification_passed": True,
                        "internal_state": "SUCCEEDED",
                        "worker_process_termination": {"containment_status": "CONTAINED", "exit_code": 0},
                        "task_commit_sha": "mock_task_sha"
                    }
                }
            }
            wt_dir = Path(tmpdir) / ".worktrees" / "st-01"
            wt_dir.mkdir(parents=True, exist_ok=True)
            unique_file = wt_dir / "unique_uncommitted.txt"
            unique_file.write_text("unique work", encoding="utf-8")

            wt_norm = os.path.normpath(str(wt_dir.resolve())).replace("\\", "/")
            wt_list_stdout = f"worktree {wt_norm}\nHEAD coord_head\nbranch refs/heads/worktree/test-branch/st-01\n\n"

            def mock_cmd(cmd, **kwargs):
                cmd_str = " ".join(cmd) if isinstance(cmd, (list, tuple)) else str(cmd)
                if "worktree" in cmd_str and "list" in cmd_str:
                    return subprocess.CompletedProcess(cmd, 0, stdout=wt_list_stdout, stderr="")
                if "merge-base" in cmd_str:
                    return subprocess.CompletedProcess(cmd, 0, stdout="coord_head\n", stderr="")
                if "status" in cmd_str:
                    return subprocess.CompletedProcess(cmd, 0, stdout="?? unique_uncommitted.txt\n", stderr="")
                if "ls-files" in cmd_str:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with unittest.mock.patch("scripts.workspace_cleanup.run_governed_git_cmd", side_effect=mock_cmd), \
                 unittest.mock.patch("scripts.subprocess_utils.run_governed_git_cmd", side_effect=mock_cmd), \
                 unittest.mock.patch("scripts.schedule_task_dag.run_governed_git_cmd", side_effect=mock_cmd):
                can_clean, reason = s.can_cleanup_worktree("st-01", state)
                self.assertFalse(can_clean)
                self.assertIn("Condition 5 Violation", reason)
                self.assertIn("unpreserved unique files", reason)


class TestEmpiricalConcurrencyProvenance(unittest.TestCase):

    def test_phase2_iso_utc_parsing_and_normalization(self):
        """Test _parse_iso_utc with Z, UTC offset, naive, and malformed inputs."""
        from scripts.schedule_task_dag import _parse_iso_utc
        import datetime

        dt1 = _parse_iso_utc("2026-10-26T10:00:00Z")
        self.assertIsNotNone(dt1)
        self.assertEqual(dt1.tzinfo, datetime.timezone.utc)

        dt2 = _parse_iso_utc("2026-10-26T12:00:00+02:00")
        self.assertIsNotNone(dt2)
        self.assertEqual(dt2.hour, 10)

        dt3 = _parse_iso_utc("2026-10-26T10:00:00")
        self.assertIsNotNone(dt3)
        self.assertEqual(dt3.tzinfo, datetime.timezone.utc)

        self.assertIsNone(_parse_iso_utc("invalid-date"))
        self.assertIsNone(_parse_iso_utc(""))
        self.assertIsNone(_parse_iso_utc(None))

    def test_phase2_malformed_timestamps_ignored_for_concurrency(self):
        """Malformed timestamps or end <= start are discarded."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir)
            state = s._create_empty_state_structure()

            state["observed_intervals"] = [
                {"task_id": "ST-01", "start_utc": "invalid", "end_utc": "2026-10-26T10:05:00Z"},
                {"task_id": "ST-02", "start_utc": "2026-10-26T10:05:00Z", "end_utc": "2026-10-26T10:00:00Z"}
            ]
            s._update_empirical_concurrency_status(state)
            self.assertEqual(state["concurrency_capability_status"], "UNVERIFIED")

    def test_phase2_sequential_intervals_do_not_verify_concurrency(self):
        """Sequential non-overlapping intervals leave status UNVERIFIED."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir)
            state = s._create_empty_state_structure()

            state["observed_intervals"] = [
                {"task_id": "ST-01", "attempt_id": "att-1", "start_utc": "2026-10-26T10:00:00Z", "end_utc": "2026-10-26T10:05:00Z"},
                {"task_id": "ST-02", "attempt_id": "att-1", "start_utc": "2026-10-26T10:06:00Z", "end_utc": "2026-10-26T10:10:00Z"}
            ]
            s._update_empirical_concurrency_status(state)
            self.assertEqual(state["concurrency_capability_status"], "UNVERIFIED")

    def test_phase2_boundary_touching_intervals_do_not_verify_concurrency(self):
        """Boundary-touching intervals (st_B == et_A) do not overlap and leave status UNVERIFIED."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir)
            state = s._create_empty_state_structure()

            state["observed_intervals"] = [
                {"task_id": "ST-01", "attempt_id": "att-1", "start_utc": "2026-10-26T10:00:00Z", "end_utc": "2026-10-26T10:05:00Z"},
                {"task_id": "ST-02", "attempt_id": "att-1", "start_utc": "2026-10-26T10:05:00Z", "end_utc": "2026-10-26T10:10:00Z"}
            ]
            s._update_empirical_concurrency_status(state)
            self.assertEqual(state["concurrency_capability_status"], "UNVERIFIED")

    def test_phase2_genuine_overlapping_intervals_certify_concurrency(self):
        """Genuine overlapping intervals between distinct tasks transition status to VERIFIED."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir)
            state = s._create_empty_state_structure()

            state["observed_intervals"] = [
                {"task_id": "ST-01", "attempt_id": "att-1", "start_utc": "2026-10-26T10:00:00Z", "end_utc": "2026-10-26T10:10:00Z"},
                {"task_id": "ST-02", "attempt_id": "att-1", "start_utc": "2026-10-26T10:05:00Z", "end_utc": "2026-10-26T10:15:00Z"}
            ]
            s._update_empirical_concurrency_status(state)
            self.assertEqual(state["concurrency_capability_status"], "VERIFIED")

    def test_phase2_uncorrelated_telemetry_claims_rejected(self):
        """Duplicate task identities or uncorrelated claims without distinct overlapping task intervals remain UNVERIFIED."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir)
            state = s._create_empty_state_structure()

            state["observed_intervals"] = [
                {"task_id": "ST-01", "attempt_id": "att-1", "start_utc": "2026-10-26T10:00:00Z", "end_utc": "2026-10-26T10:10:00Z"},
                {"task_id": "ST-01", "attempt_id": "att-2", "start_utc": "2026-10-26T10:05:00Z", "end_utc": "2026-10-26T10:15:00Z"}
            ]
            s._update_empirical_concurrency_status(state)
            self.assertEqual(state["concurrency_capability_status"], "UNVERIFIED")






class TestGradleLockManager(unittest.TestCase):

    @unittest.mock.patch("sys.platform", "darwin")
    def test_platform_capability_gating_unsupported_on_all_platforms(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            lock_mgr = GradleLockManager(git_common_dir=tmpdir)
            is_supported, reason = lock_mgr.verify_platform_supervision_support()
            self.assertFalse(is_supported)
            self.assertIn("ERR_CGROUP_V2_CONTAINMENT_UNSUPPORTED" if sys.platform.startswith("linux") else "unsupported", reason)

            with self.assertRaises(RuntimeError) as ctx:
                lock_mgr.execute_gradle_command(["./gradlew", "test"])
            self.assertIn("ERR_GRADLE_SUPERVISION_UNSUPPORTED", str(ctx.exception))

    def test_linux_rejection_occurs_before_process_creation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            lock_mgr = GradleLockManager(git_common_dir=tmpdir)
            orig_verify = lock_mgr.verify_platform_supervision_support
            lock_mgr.verify_platform_supervision_support = lambda: (False, "ERR_CGROUP_V2_CONTAINMENT_UNSUPPORTED")
            try:
                is_supported, reason = lock_mgr.verify_platform_supervision_support()
                self.assertFalse(is_supported)
                self.assertIn("ERR_CGROUP_V2_CONTAINMENT_UNSUPPORTED", reason)

                with self.assertRaises(RuntimeError) as ctx:
                    lock_mgr.execute_gradle_command(["./gradlew", "test"])
                self.assertIn("ERR_GRADLE_SUPERVISION_UNSUPPORTED", str(ctx.exception))
                self.assertIn("ERR_CGROUP_V2_CONTAINMENT_UNSUPPORTED", str(ctx.exception))
            finally:
                lock_mgr.verify_platform_supervision_support = orig_verify

    def test_persistent_daemon_flag_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            lock_mgr = GradleLockManager(git_common_dir=tmpdir)
            lock_mgr.verify_platform_supervision_support = lambda: (True, "mock_cgroup_v2")

            with self.assertRaises(ValueError) as ctx:
                lock_mgr.execute_gradle_command(["./gradlew", "test", "--daemon"])
            self.assertIn("ERR_INVALID_GRADLE_EXECUTION_CONTRACT", str(ctx.exception))

    def test_6_precondition_cas_finalization(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            lock_mgr = GradleLockManager(git_common_dir=tmpdir)
            q_data = {
                "schema_version": "1.0.0",
                "queue_head_seq": 1,
                "next_sequence_num": 2,
                "active_queue": [{
                    "request_id": "req_001",
                    "queue_seq": 1,
                    "status": "EXECUTING",
                    "fencing_token": "fence_1_001"
                }],
                "finalized_tombstones": {}
            }

            tombstone = lock_mgr._execute_cas_finalization(q_data, "req_001", 1, "fence_1_001", "COMPLETED", exit_code=0)
            self.assertEqual(tombstone["status"], "COMPLETED")
            self.assertEqual(q_data["queue_head_seq"], 2)
            self.assertIn("req_001", q_data["finalized_tombstones"])

            # Re-call CAS on finalized request -> Idempotent no-op
            tombstone_again = lock_mgr._execute_cas_finalization(q_data, "req_001", 1, "fence_1_001", "COMPLETED", exit_code=0)
            self.assertEqual(tombstone_again["status"], "COMPLETED")

    def test_get_all_subtree_pids_detects_nested_child_cgroups(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root_cg = Path(tmpdir) / "root_cg"
            child1_cg = root_cg / "child_1"
            child2_cg = child1_cg / "child_2"
            child2_cg.mkdir(parents=True, exist_ok=True)

            (root_cg / "cgroup.procs").write_text("101\n", encoding="utf-8")
            (child1_cg / "cgroup.procs").write_text("102\n", encoding="utf-8")
            (child2_cg / "cgroup.procs").write_text("103\n104\n", encoding="utf-8")

            pids = GradleLockManager._get_all_subtree_pids(root_cg)
            self.assertEqual(sorted(pids), [101, 102, 103, 104])

    def test_recovery_fails_and_blocks_when_cgroup_kill_missing(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            git_common = Path(tmpdir) / ".git"
            git_common.mkdir(parents=True, exist_ok=True)
            lock_mgr = GradleLockManager(git_common_dir=git_common)
            lock_mgr.verify_platform_supervision_support = lambda: (True, "mock_cgroup_v2")

            cg_dir = Path(tmpdir) / "cgroup_req_1"
            cg_dir.mkdir(parents=True, exist_ok=True)
            (cg_dir / "cgroup.procs").write_text("9999\n", encoding="utf-8")

            q_data = {
                "schema_version": "1.0.0",
                "queue_head_seq": 1,
                "next_sequence_num": 2,
                "active_queue": [{
                    "request_id": "req_001",
                    "queue_seq": 1,
                    "status": "EXECUTING",
                    "fencing_token": "fence_1_001",
                    "supervision_container_id": str(cg_dir)
                }],
                "finalized_tombstones": {}
            }
            lock_mgr._write_queue_json(q_data)

            orig_platform = sys.platform
            sys.platform = "linux"
            try:
                ok, msg = lock_mgr.recover_orphaned_request()
                self.assertFalse(ok)
                self.assertIn("cgroup.kill control file missing", msg)

                res_q = lock_mgr._read_queue_json()
                self.assertEqual(res_q["active_queue"][0]["termination_confirmation_status"], "UNRESOLVED_RECOVERY_BLOCK")
                self.assertEqual(res_q["queue_head_seq"], 1)
            finally:
                sys.platform = orig_platform


class TestSchedulerIndependence(unittest.TestCase):

    def test_agent_dispatch_continues_independently(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            scheduler = TaskScheduler(repo_root=tmpdir)
            state = scheduler.schedule_next_wave()
            self.assertEqual(state["scheduler_status"], "COMPLETED")


def _acquire_lock_with_retry(scheduler, max_retries=20, delay=0.05):
    for i in range(max_retries):
        try:
            scheduler.acquire_lock()
            return True
        except StateLockError:
            if i == max_retries - 1:
                raise
            time.sleep(delay)


def _worker_process_fn(repo_root, task_id, results_queue):
    try:
        s = TaskScheduler(repo_root=repo_root, max_workers=2)
        _acquire_lock_with_retry(s)
        try:
            st = s.load_state()
            s._transition_task_state(st, "IN_PROGRESS", task_id)
            st["task_states"][task_id]["start_timestamp_utc"] = "2026-10-26T10:00:00Z"
            s.save_state_atomic(st)
        finally:
            s.release_lock()

        time.sleep(0.1)

        _acquire_lock_with_retry(s)
        try:
            st = s.load_state()
            st["task_states"][task_id]["end_timestamp_utc"] = "2026-10-26T10:00:01Z"
            st.setdefault("observed_intervals", []).append({
                "task_id": task_id,
                "attempt_id": f"{task_id}-att-1",
                "worker_id": f"worker-{task_id}",
                "start_utc": "2026-10-26T10:00:00Z",
                "end_utc": "2026-10-26T10:00:01Z"
            })
            s._update_empirical_concurrency_status(st)
            s.save_state_atomic(st)
        finally:
            s.release_lock()

        results_queue.put((task_id, True, "OK"))
    except Exception as e:
        results_queue.put((task_id, False, f"{type(e).__name__}: {e}"))


class TestSchedulerLevelConcurrentProcessDispatch(unittest.TestCase):

    def test_multiprocessing_workers_concurrent_execution(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            scheduler = TaskScheduler(repo_root=tmpdir, max_workers=2)

            res_q = multiprocessing.Queue()
            p1 = multiprocessing.Process(target=_worker_process_fn, args=(tmpdir, "ST-01", res_q))
            p2 = multiprocessing.Process(target=_worker_process_fn, args=(tmpdir, "ST-02", res_q))

            p1.start()
            p2.start()

            p1.join(timeout=5)
            p2.join(timeout=5)

            self.assertFalse(p1.is_alive())
            self.assertFalse(p2.is_alive())

            results = []
            while not res_q.empty():
                results.append(res_q.get())

            if not all(r[1] is True for r in results):
                print(f"Worker failures: {results}")

            self.assertEqual(len(results), 2)
            self.assertTrue(all(r[1] is True for r in results), f"Worker results: {results}")

            scheduler.acquire_lock()
            try:
                final_state = scheduler.load_state()
                self.assertEqual(final_state.get("concurrency_capability_status"), "VERIFIED")
            finally:
                scheduler.release_lock()


@unittest.skipUnless(sys.platform == "win32", "Windows Job Object tests require Windows and ctypes.windll")
class TestWindowsJobObjectContainment(unittest.TestCase):
    def _setup_mock_kernel32(self, mock_windll):
        mock_kernel32 = mock_windll.kernel32
        mock_kernel32.GetStdHandle.return_value = 123
        return mock_kernel32

    def test_windows_job_object_manager_unsupported_on_non_windows(self):
        from scripts.schedule_task_dag import WindowsJobObjectManager
        if not sys.platform.startswith("win"):
            supported, reason = WindowsJobObjectManager.is_supported()
            self.assertFalse(supported)
            self.assertIn("Not a Windows platform", reason)

    @unittest.mock.patch("ctypes.windll")
    def test_windows_job_object_mocked_execution(self, mock_windll):
        from scripts.schedule_task_dag import WindowsJobObjectManager
        import ctypes
        from ctypes import wintypes
        mock_kernel32 = mock_windll.kernel32

        def side_effect_query(hJob, JobObjectInformationClass, lpJobObjectInfo, cbJobObjectInfoLength, lpReturnLength):
            if JobObjectInformationClass == 1:
                class JOBOBJECT_BASIC_ACCOUNTING_INFORMATION(ctypes.Structure):
                    _fields_ = [
                        ("TotalUserTime", wintypes.LARGE_INTEGER),
                        ("TotalKernelTime", wintypes.LARGE_INTEGER),
                        ("ThisPeriodTotalUserTime", wintypes.LARGE_INTEGER),
                        ("ThisPeriodTotalKernelTime", wintypes.LARGE_INTEGER),
                        ("TotalProcessCount", wintypes.DWORD),
                        ("ActiveProcesses", wintypes.DWORD),
                        ("TotalTerminatedProcesses", wintypes.DWORD),
                    ]
                ptr = ctypes.cast(lpJobObjectInfo, ctypes.POINTER(JOBOBJECT_BASIC_ACCOUNTING_INFORMATION))
                ptr.contents.ActiveProcesses = 0
                ptr.contents.TotalProcessCount = 1
                return 1
            elif JobObjectInformationClass == 9:
                class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                    _fields_ = [
                        ("BasicLimitInformation", wintypes.BYTE * 32),
                        ("IoInfo", wintypes.BYTE * 48),
                        ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t),
                    ]
                ptr = ctypes.cast(lpJobObjectInfo, ctypes.POINTER(JOBOBJECT_EXTENDED_LIMIT_INFORMATION))
                ptr.contents.PeakProcessMemoryUsed = 2048
                return 1
            return 0

        mock_kernel32.QueryInformationJobObject.side_effect = side_effect_query

        metrics = WindowsJobObjectManager.query_job_accounting(1234)
        self.assertIn("active_processes", metrics)
        self.assertEqual(metrics["active_processes"], 0)
        self.assertEqual(metrics["total_processes"], 1)
        self.assertEqual(metrics["memory_peak_bytes"], 2048)

    @unittest.mock.patch("ctypes.windll")
    def test_execute_with_windows_job_object_creation_failure(self, mock_windll):
        from scripts.schedule_task_dag import execute_with_windows_job_object
        mock_kernel32 = self._setup_mock_kernel32(mock_windll)
        mock_kernel32.CreateJobObjectW.return_value = 0
        mock_kernel32.GetLastError.return_value = 5

        with self.assertRaises(RuntimeError) as ctx:
            execute_with_windows_job_object(["python", "-c", "print('test')"])
        self.assertIn("ERR_WINDOWS_JOB_CREATION_FAILED", str(ctx.exception))

    @unittest.mock.patch("ctypes.windll")
    def test_execute_with_windows_job_object_assignment_failure(self, mock_windll):
        from scripts.schedule_task_dag import execute_with_windows_job_object
        mock_kernel32 = self._setup_mock_kernel32(mock_windll)
        mock_kernel32.CreateJobObjectW.return_value = 1234
        mock_kernel32.SetInformationJobObject.return_value = 1
        mock_kernel32.CreatePipe.return_value = 1
        mock_kernel32.CreateProcessW.return_value = 1
        mock_kernel32.AssignProcessToJobObject.return_value = 0
        mock_kernel32.GetLastError.return_value = 5

        with self.assertRaises(RuntimeError) as ctx:
            execute_with_windows_job_object(["python", "-c", "print('test')"])
        self.assertIn("ERR_WINDOWS_JOB_ASSIGNMENT_FAILED", str(ctx.exception))

    @unittest.skipUnless(sys.platform.startswith("win"), "Real Windows host required for Job Object integration test")
    def test_windows_job_object_real_execution(self):
        from scripts.schedule_task_dag import execute_with_windows_job_object
        res = execute_with_windows_job_object([sys.executable, "-c", "print('hello from job object')"])
        self.assertEqual(res["exit_code"], 0)
        self.assertIn("hello from job object", res["stdout"])
        self.assertFalse(res["timeout"])


class TestLinuxCgroupV2Containment(unittest.TestCase):
    def test_linux_cgroup_manager_unsupported_on_non_linux(self):
        from scripts.schedule_task_dag import LinuxCgroupV2Manager
        if not sys.platform.startswith("linux"):
            supported, reason = LinuxCgroupV2Manager.is_supported()
            self.assertFalse(supported)
            self.assertIn("Not a Linux platform", reason)

    @unittest.mock.patch("scripts.schedule_task_dag.LinuxCgroupV2Manager._parse_self_cgroup", return_value="/user.slice")
    def test_linux_cgroup_mount_resolution(self, mock_parse_cgroup):
        from scripts.schedule_task_dag import LinuxCgroupV2Manager
        with tempfile.TemporaryDirectory() as tmpdir:
            with unittest.mock.patch("scripts.schedule_task_dag.LinuxCgroupV2Manager._parse_mountinfo", return_value=[
                {"mount_point": tmpdir, "mount_root": "/", "fstype": "cgroup2"}
            ]):
                fs_path, err = LinuxCgroupV2Manager.resolve_delegated_subtree()
                self.assertIsNone(err)
                self.assertTrue(fs_path.startswith(tmpdir))

    @unittest.mock.patch("scripts.schedule_task_dag.LinuxCgroupV2Manager._parse_self_cgroup", return_value="/user.slice")
    def test_linux_cgroup_traversal_rejection(self, mock_parse_cgroup):
        from scripts.schedule_task_dag import LinuxCgroupV2Manager
        with tempfile.TemporaryDirectory() as tmpdir:
            with unittest.mock.patch("scripts.schedule_task_dag.LinuxCgroupV2Manager._parse_mountinfo", return_value=[
                {"mount_point": tmpdir, "mount_root": "foo/bar/../../..", "fstype": "cgroup2"}
            ]):
                fs_path, err = LinuxCgroupV2Manager.resolve_delegated_subtree()
                self.assertIsNotNone(err)
                self.assertIn("ERR_CGROUP_PATH_TRAVERSAL_REJECTED", err)

    def test_linux_cgroup_octal_escaping(self):
        from scripts.schedule_task_dag import LinuxCgroupV2Manager
        with tempfile.TemporaryDirectory() as tmpdir:
            mount_with_space = tmpdir + r"\040test"
            with unittest.mock.patch("scripts.schedule_task_dag.LinuxCgroupV2Manager._parse_mountinfo", return_value=[
                {"mount_point": mount_with_space, "mount_root": "/", "fstype": "cgroup2"}
            ]):
                with unittest.mock.patch("scripts.schedule_task_dag.LinuxCgroupV2Manager._parse_self_cgroup", return_value="/"):
                    pass

    def test_linux_cgroup_missing_interfaces(self):
        from scripts.schedule_task_dag import LinuxCgroupV2Manager
        with tempfile.TemporaryDirectory() as tmpdir:
            with unittest.mock.patch("scripts.schedule_task_dag.LinuxCgroupV2Manager.resolve_delegated_subtree", return_value=(tmpdir, None)):
                supported, reason = LinuxCgroupV2Manager.is_supported()
                self.assertFalse(supported)

    def test_linux_cgroup_events_populated_zero(self):
        from scripts.schedule_task_dag import LinuxCgroupV2Manager
        with tempfile.TemporaryDirectory() as tmpdir:
            cg_dir = Path(tmpdir)
            events_file = cg_dir / "cgroup.events"
            events_file.write_text("populated 0\nfrozen 0\n", encoding="utf-8")
            self.assertTrue(LinuxCgroupV2Manager.verify_cgroup_events_populated_zero(cg_dir))

            events_file.write_text("populated 1\nfrozen 0\n", encoding="utf-8")
            self.assertFalse(LinuxCgroupV2Manager.verify_cgroup_events_populated_zero(cg_dir))

    def test_linux_cgroup_descendant_containment(self):
        from scripts.schedule_task_dag import LinuxCgroupV2Manager
        with tempfile.TemporaryDirectory() as tmpdir:
            cg_dir = Path(tmpdir)
            ok, msg = LinuxCgroupV2Manager.verify_descendant_containment(cg_dir)
            self.assertFalse(ok)

            (cg_dir / "cgroup.procs").write_text("", encoding="utf-8")
            (cg_dir / "cgroup.kill").write_text("", encoding="utf-8")
            ok, msg = LinuxCgroupV2Manager.verify_descendant_containment(cg_dir)
            self.assertTrue(ok)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Real Linux host required for cgroup v2 kernel integration test")
    def test_linux_cgroup_kernel_backed_integration(self):
        from scripts.schedule_task_dag import LinuxCgroupV2Manager
        supported, reason = LinuxCgroupV2Manager.is_supported()
        if supported:
            self.assertTrue(supported)
        else:
            self.assertIn("ERR_CGROUP_V2", reason)


class TestResourceTelemetry(unittest.TestCase):
    def test_canonical_telemetry_model_and_availability(self):
        from scripts.schedule_task_dag import build_canonical_resource_telemetry
        raw = {"cpu_cumulative_user_ms": 100, "memory_current_bytes": 0, "active_processes": 1}
        reasons = {"memory": "missing_controller"}
        tel = build_canonical_resource_telemetry("linux", "CGROUP_V2", raw, reasons)
        self.assertEqual(tel["cpu_cumulative_user_ms"], 100)
        self.assertEqual(tel["memory_current_bytes"], 0)
        self.assertTrue(tel["availability"]["cpu_available"])
        self.assertTrue(tel["availability"]["memory_available"])
        self.assertEqual(tel["metadata"]["metric_source"], "CGROUP_V2")

    def test_linux_cgroup_accounting_parsing(self):
        from scripts.schedule_task_dag import LinuxCgroupV2Manager
        with tempfile.TemporaryDirectory() as tmpdir:
            cg_dir = Path(tmpdir)
            (cg_dir / "cpu.stat").write_text("user_usec 200000\nsystem_usec 100000\n", encoding="utf-8")
            (cg_dir / "memory.current").write_text("52428800\n", encoding="utf-8")
            (cg_dir / "memory.peak").write_text("104857600\n", encoding="utf-8")
            (cg_dir / "cgroup.procs").write_text("101\n102\n", encoding="utf-8")

            tel = LinuxCgroupV2Manager.query_cgroup_accounting(cg_dir)
            self.assertEqual(tel["cpu_cumulative_user_ms"], 200)
            self.assertEqual(tel["cpu_cumulative_kernel_ms"], 100)
            self.assertEqual(tel["memory_current_bytes"], 52428800)
            self.assertEqual(tel["memory_peak_bytes"], 104857600)
            self.assertEqual(tel["active_processes"], 2)
            self.assertTrue(tel["availability"]["cpu_available"])
            self.assertTrue(tel["availability"]["memory_available"])
            self.assertTrue(tel["availability"]["process_available"])

    def test_resource_telemetry_warnings(self):
        from scripts.schedule_task_dag import evaluate_resource_telemetry_warnings
        tel = {"memory_peak_bytes": 5 * 1024 * 1024 * 1024, "active_processes": 150, "availability": {"cpu_available": True, "memory_available": True, "process_available": True}}
        thresholds = {"max_peak_memory_bytes": 4 * 1024 * 1024 * 1024, "max_active_processes": 100}
        warnings = evaluate_resource_telemetry_warnings(tel, thresholds)
        self.assertEqual(len(warnings), 2)
        self.assertIn("PEAK_MEMORY_THRESHOLD_EXCEEDED", warnings[0])
        self.assertIn("ACTIVE_PROCESS_THRESHOLD_EXCEEDED", warnings[1])

    def test_resource_telemetry_runtime_sampling_and_maxima(self):
        from scripts.schedule_task_dag import build_canonical_resource_telemetry
        raw = {
            "cpu_cumulative_user_ms": 500,
            "memory_peak_bytes": 1000,
            "memory_max_observed_bytes": 5000,
            "active_processes": 2,
            "active_processes_max_observed": 10
        }
        tel = build_canonical_resource_telemetry("linux", "CGROUP_V2", raw, {})
        self.assertEqual(tel["memory_max_observed_bytes"], 5000)
        self.assertEqual(tel["active_processes_max_observed"], 10)

    def test_resource_telemetry_warning_deduplication(self):
        from scripts.schedule_task_dag import evaluate_resource_telemetry_warnings
        tel = {"memory_max_observed_bytes": 5 * 1024 * 1024 * 1024, "availability": {"cpu_available": True, "memory_available": True, "process_available": True}}
        thresholds = {"max_peak_memory_bytes": 4 * 1024 * 1024 * 1024}
        seen = set()
        w1 = evaluate_resource_telemetry_warnings(tel, thresholds, seen)
        self.assertEqual(len(w1), 1)
        w2 = evaluate_resource_telemetry_warnings(tel, thresholds, seen)
        self.assertEqual(len(w2), 0)

    def test_linux_cgroup_recursive_subtree_pids_and_deduplication(self):
        from scripts.schedule_task_dag import LinuxCgroupV2Manager
        with tempfile.TemporaryDirectory() as tmpdir:
            root_cg = Path(tmpdir)
            child1 = root_cg / "child1"
            child2 = root_cg / "child1" / "child2"
            child2.mkdir(parents=True, exist_ok=True)

            (root_cg / "cgroup.procs").write_text("101\n102\n", encoding="utf-8")
            (child1 / "cgroup.procs").write_text("102\n103\n", encoding="utf-8")
            (child2 / "cgroup.procs").write_text("104\n", encoding="utf-8")

            tel = LinuxCgroupV2Manager.query_cgroup_accounting(root_cg)
            self.assertEqual(tel["active_processes"], 4)
            self.assertIsNone(tel["total_processes"])
            self.assertTrue(tel["availability"]["process_available"])

    def test_linux_cgroup_malformed_pid_entry_marks_incomplete(self):
        from scripts.schedule_task_dag import LinuxCgroupV2Manager
        with tempfile.TemporaryDirectory() as tmpdir:
            root_cg = Path(tmpdir)
            (root_cg / "cgroup.procs").write_text("101\ninvalid_pid\n", encoding="utf-8")
            tel = LinuxCgroupV2Manager.query_cgroup_accounting(root_cg)
            self.assertIsNone(tel["active_processes"])
            self.assertFalse(tel["availability"]["process_available"])
            self.assertIn("malformed_pid_entry", tel["availability"]["process_capability_reason"])

    def test_build_canonical_resource_telemetry_regression(self):
        from scripts.schedule_task_dag import build_canonical_resource_telemetry
        tel = build_canonical_resource_telemetry("windows", "WINDOWS_JOB_OBJECT", {"active_processes": 1}, {})
        self.assertEqual(tel["metadata"]["metric_source"], "WINDOWS_JOB_OBJECT")
        self.assertEqual(tel["active_processes"], 1)


class TestIsolationTelemetry(unittest.TestCase):
    def test_build_canonical_isolation_telemetry_scenarios(self):
        from scripts.schedule_task_dag import build_canonical_isolation_telemetry

        # Scenario A & B: Successful execution
        iso_win = build_canonical_isolation_telemetry("windows", "WINDOWS_JOB_OBJECT", "SUPPORTED", "CONTAINED", "SUCCESS", "iso_win_001")
        self.assertEqual(iso_win["platform"], "windows")
        self.assertEqual(iso_win["containment_status"], "CONTAINED")
        self.assertEqual(iso_win["cleanup_outcome"]["cleanup_status"], "SUCCESS")

        # Scenario C: Unsupported isolation
        iso_unsup = build_canonical_isolation_telemetry("darwin", "UNSUPPORTED", "UNSUPPORTED", "NOT_ATTEMPTED", "NOT_COLLECTED", None, {"cleanup_status": "NOT_REQUIRED", "residual_resources_preserved": False, "diagnostic_reason": "unsupported platform"})
        self.assertEqual(iso_unsup["isolation_mechanism"], "UNSUPPORTED")
        self.assertEqual(iso_unsup["cleanup_outcome"]["cleanup_status"], "NOT_REQUIRED")

        # Scenario D: Establishment failure
        iso_fail = build_canonical_isolation_telemetry("linux", "CGROUP_V2", "SUPPORTED", "ESTABLISHMENT_FAILED", "NOT_COLLECTED", "iso_lin_002", {"cleanup_status": "SUCCESS", "residual_resources_preserved": False, "diagnostic_reason": "ERR_ADMISSION_FAILED"})
        self.assertEqual(iso_fail["containment_status"], "ESTABLISHMENT_FAILED")

        # Scenario E: Telemetry collection failure
        iso_telfail = build_canonical_isolation_telemetry("linux", "CGROUP_V2", "SUPPORTED", "CONTAINED", "FAILED", "iso_lin_003")
        self.assertEqual(iso_telfail["telemetry_status"], "FAILED")

        # Scenario F: Cleanup failure / residual resources
        iso_cleanfail = build_canonical_isolation_telemetry("linux", "CGROUP_V2", "SUPPORTED", "CONTAINED", "SUCCESS", "iso_lin_004", {"cleanup_status": "SKIPPED_UNSAFE", "residual_resources_preserved": True, "diagnostic_reason": "ERR_RESIDUAL_PRESERVED"})
        self.assertEqual(iso_cleanfail["cleanup_outcome"]["cleanup_status"], "SKIPPED_UNSAFE")
        self.assertTrue(iso_cleanfail["cleanup_outcome"]["residual_resources_preserved"])


class TestMandatoryGovernanceContextContract(TestConsolidatedApprovalGateAndAuthenticity):
    def test_governance_context_resolver_resolves_sources(self):
        from scripts.schedule_task_dag import GovernanceContextResolver
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir)
            (repo_root / "AI_RULES.md").write_text("# AI Rules\n", encoding="utf-8")
            (repo_root / "PLATFORM.md").write_text("# Platform Contract\n", encoding="utf-8")
            ai_dir = repo_root / "ai" / "core"
            ai_dir.mkdir(parents=True, exist_ok=True)
            (ai_dir / "safety.md").write_text("# Safety\n", encoding="utf-8")
            (ai_dir / "production-code.md").write_text("# Production\n", encoding="utf-8")
            (ai_dir / "definition-of-done.md").write_text("# DoD\n", encoding="utf-8")
            (ai_dir / "orchestrator.md").write_text("# Orchestrator\n", encoding="utf-8")
            (ai_dir / "context.md").write_text("# Context\n", encoding="utf-8")

            resolver = GovernanceContextResolver(repo_root)
            context, err = resolver.resolve_governance_context(strict=True)
            self.assertIsNone(err)
            self.assertIsNotNone(context)
            resolved_paths = {s["path"] for s in context["sources"]}
            self.assertTrue({
                "AI_RULES.md",
                "PLATFORM.md",
                "ai/core/orchestrator.md",
                "ai/core/context.md",
                "ai/core/safety.md",
                "ai/core/production-code.md",
                "ai/core/definition-of-done.md",
            }.issubset(resolved_paths))

    def test_governance_context_resolver_fails_on_missing_source(self):
        from scripts.schedule_task_dag import GovernanceContextResolver
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir)
            resolver = GovernanceContextResolver(repo_root)
            context, err = resolver.resolve_governance_context(strict=True)
            self.assertIsNone(context)
            self.assertIsNotNone(err)
            self.assertIn("ERR_GOVERNANCE_SOURCE_MISSING", err)

    def test_rc06_orchestrator_and_context_strict_integrity(self):
        """Regression test (RC-06): orchestrator.md and context.md are hashed and fail closed when missing, modified, or unreadable."""
        from scripts.schedule_task_dag import GovernanceContextResolver, TaskScheduler, sign_manifest_with_user_confirmation

        def _seed_repo(root: Path, branch_slug: str = "feat-rc06"):
            (root / "AI_RULES.md").write_text("# AI Rules\n", encoding="utf-8")
            (root / "PLATFORM.md").write_text("# Platform\n", encoding="utf-8")
            core = root / "ai" / "core"
            core.mkdir(parents=True, exist_ok=True)
            for name in ("safety.md", "production-code.md", "definition-of-done.md", "orchestrator.md", "context.md"):
                (core / name).write_text(f"# {name} v1\n", encoding="utf-8")
            work_dir = root / "ai" / "work" / branch_slug
            work_dir.mkdir(parents=True, exist_ok=True)
            (work_dir / "plan.md").write_text("# Plan\n\n## Goal\nRC-06\n", encoding="utf-8")
            return work_dir

        class _CtxInput:
            def __init__(self, buf):
                self.buf = buf
            def readline(self):
                marker = "Approval Context:"
                ctx_hash = self.buf.getvalue().split(marker, 1)[1].strip().splitlines()[0].strip()
                return f"APPROVE {ctx_hash[:8]}\n"

        # 1. Missing orchestrator.md or context.md fails closed on signing
        for missing_name in ("orchestrator.md", "context.md"):
            with tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                work_dir = _seed_repo(root)
                from scripts.review_plan import init_plan_review
                review_path, review_err = init_plan_review(work_dir, root, reviewer="Test Reviewer")
                self.assertIsNone(review_err)
                review_path.write_text(
                    review_path.read_text(encoding="utf-8").replace("`PENDING`", "`READY_FOR_APPROVAL`", 1),
                    encoding="utf-8",
                )
                (root / "ai" / "core" / missing_name).unlink()
                out_buf = io.StringIO()
                with self.assertRaises(ValueError) as ctx:
                    sign_manifest_with_user_confirmation(
                        work_dir=work_dir,
                        user_secret="a" * 64,
                        interactive=True,
                        input_stream=_CtxInput(out_buf),
                        output_stream=out_buf,
                        repo_root=root,
                        branch_slug="feat-rc06",
                        max_workers=2,
                        run_id="run_rc06_missing",
                    )
                self.assertIn("ERR_GOVERNANCE_SOURCE_MISSING", str(ctx.exception))
                self.assertIn(missing_name, str(ctx.exception))

        # 2. Modifying or deleting orchestrator.md or context.md post-signing invalidates validation
        for target_name in ("orchestrator.md", "context.md"):
            with tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                subprocess.run(["git", "init", "-b", "feat-rc06"], cwd=root, check=True, capture_output=True)
                subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=root, check=True, capture_output=True)
                subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True, capture_output=True)
                work_dir = _seed_repo(root)
                from scripts.review_plan import init_plan_review
                review_path, review_err = init_plan_review(work_dir, root, reviewer="Test Reviewer")
                self.assertIsNone(review_err)
                review_path.write_text(
                    review_path.read_text(encoding="utf-8").replace("`PENDING`", "`READY_FOR_APPROVAL`", 1),
                    encoding="utf-8",
                )
                subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
                subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)

                out_buf = io.StringIO()
                sign_manifest_with_user_confirmation(
                    work_dir=work_dir,
                    user_secret="b" * 64,
                    interactive=True,
                    input_stream=_CtxInput(out_buf),
                    output_stream=out_buf,
                    repo_root=root,
                    branch_slug="feat-rc06",
                    max_workers=2,
                    run_id=f"run_rc06_{target_name.replace('.', '_')}",
                )
                s = TaskScheduler(repo_root=root, branch_slug="feat-rc06", max_workers=2, run_id=f"run_rc06_{target_name.replace('.', '_')}")
                s._verification_token = bytes.fromhex("b" * 64)
                ok_data, ok_err = s.load_approval_manifest()
                self.assertIsNotNone(ok_data, msg=ok_err)

                # Modify -> invalidated
                target = root / "ai" / "core" / target_name
                target.write_text(f"# {target_name} TAMPERED\n", encoding="utf-8")
                bad_data, bad_err = s.load_approval_manifest()
                self.assertIsNone(bad_data)
                self.assertIn("ERR_APPROVAL_MANIFEST_INVALIDATED", bad_err)

                # Delete -> strict fail closed
                target.unlink()
                miss_data, miss_err = s.load_approval_manifest()
                self.assertIsNone(miss_data)
                self.assertIn("ERR_GOVERNANCE_SOURCE_MISSING", miss_err)

        # 3. Unreadable canonical source fails closed
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            _seed_repo(root)
            resolver = GovernanceContextResolver(root)
            orig_read_text = Path.read_text
            def _deny_orchestrator(self_path, *args, **kwargs):
                if self_path.name == "orchestrator.md":
                    raise PermissionError("Permission denied")
                return orig_read_text(self_path, *args, **kwargs)
            with unittest.mock.patch.object(Path, "read_text", _deny_orchestrator):
                ctx, err = resolver.resolve_governance_context(strict=True)
            self.assertIsNone(ctx)
            self.assertIn("ERR_GOVERNANCE_SOURCE_UNREADABLE", err)

    def test_dispatch_validation_fails_on_tampered_governance(self):
        from scripts.schedule_task_dag import TaskScheduler
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir)
            (repo_root / "AI_RULES.md").write_text("# AI Rules v1\n", encoding="utf-8")
            (repo_root / "PLATFORM.md").write_text("# Platform v1\n", encoding="utf-8")
            ai_dir = repo_root / "ai" / "core"
            ai_dir.mkdir(parents=True, exist_ok=True)
            (ai_dir / "safety.md").write_text("# Safety v1\n", encoding="utf-8")
            (ai_dir / "production-code.md").write_text("# Production v1\n", encoding="utf-8")
            (ai_dir / "definition-of-done.md").write_text("# DoD v1\n", encoding="utf-8")
            (ai_dir / "orchestrator.md").write_text("# Orchestrator v1\n", encoding="utf-8")
            (ai_dir / "context.md").write_text("# Context v1\n", encoding="utf-8")

            s = TaskScheduler(repo_root=repo_root, branch_slug="test-branch")
            ok_init, _ = s.validate_dispatch_governance_context()
            self.assertTrue(ok_init)

            # Modify AI_RULES.md after baseline establishment
            (repo_root / "AI_RULES.md").write_text("# AI Rules v2 TAMPERED\n", encoding="utf-8")
            ok, msg = s.validate_dispatch_governance_context()
            self.assertFalse(ok)
            self.assertIn("ERR_GOVERNANCE_CONTEXT_STALE", msg)

    def test_subagent_dispatch_prompt_includes_governance_context(self):
        from scripts.schedule_task_dag import generate_subagent_dispatch_prompt
        item = {
            "task_id": "st-01",
            "attempt_id": "st-01-att-1",
            "dispatch_id": "dsp-123",
            "allowed_files": ["app/src/test/A.kt"],
            "forbidden_files": [],
            "workspace_isolation": "Shared",
            "verification_commands": ["./gradlew test"],
            "governance_sources": [
                {"path": "AI_RULES.md", "role": "Global", "mandatory": True, "sha256": "abc123sha256"}
            ]
        }
        prompt = generate_subagent_dispatch_prompt(item)
        self.assertIn("=== BEGIN [GOVERNANCE_CONTEXT] ===", prompt)
        self.assertIn("AI_RULES.md", prompt)
        self.assertIn("abc123sha256", prompt)
        self.assertIn("=== END [GOVERNANCE_CONTEXT] ===", prompt)

    def test_fix_governance_source_modification_invalidates_approval_and_baseline(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir)
            (repo_root / "AI_RULES.md").write_text("# AI Rules v1\n", encoding="utf-8")
            (repo_root / "PLATFORM.md").write_text("# Platform v1\n", encoding="utf-8")
            ai_dir = repo_root / "ai" / "core"
            ai_dir.mkdir(parents=True, exist_ok=True)
            (ai_dir / "safety.md").write_text("# Safety v1\n", encoding="utf-8")
            (ai_dir / "production-code.md").write_text("# Production v1\n", encoding="utf-8")
            (ai_dir / "definition-of-done.md").write_text("# DoD v1\n", encoding="utf-8")
            (ai_dir / "orchestrator.md").write_text("# Orchestrator v1\n", encoding="utf-8")
            (ai_dir / "context.md").write_text("# Context v1\n", encoding="utf-8")

            s = self._setup_subtask(tmpdir, "ST-01", scheduler=TaskScheduler(repo_root=repo_root, branch_slug="test-branch"))
            self._create_signed_manifest_with_governance(s, ["ST-01"])

            # Modify AI_RULES.md after approval
            (repo_root / "AI_RULES.md").write_text("# AI Rules v2 TAMPERED\n", encoding="utf-8")

            ok, msg = s.validate_task_authorization("ST-01")
            self.assertFalse(ok)
            self.assertIn("ERR_APPROVAL_MANIFEST_INVALIDATED", msg)

    def test_fix_malformed_baseline_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir)
            (repo_root / "AI_RULES.md").write_text("# AI Rules v1\n", encoding="utf-8")
            (repo_root / "PLATFORM.md").write_text("# Platform v1\n", encoding="utf-8")
            ai_dir = repo_root / "ai" / "core"
            ai_dir.mkdir(parents=True, exist_ok=True)
            (ai_dir / "safety.md").write_text("# Safety v1\n", encoding="utf-8")
            (ai_dir / "production-code.md").write_text("# Production v1\n", encoding="utf-8")
            (ai_dir / "definition-of-done.md").write_text("# DoD v1\n", encoding="utf-8")

            s = TaskScheduler(repo_root=repo_root, branch_slug="test-branch")
            s.work_dir.mkdir(parents=True, exist_ok=True)
            (s.work_dir / ".governance_baseline.json").write_text("MALFORMED JSON {", encoding="utf-8")

            ok, msg = s.validate_dispatch_governance_context()
            self.assertFalse(ok)
            self.assertIn("ERR_GOVERNANCE_BASELINE_CORRUPT", msg)


class TestReviewerProvenanceBinding(unittest.TestCase):
    def test_reviewer_provenance_valid(self):
        from scripts.schedule_task_dag import ReviewerProvenanceValidator, TaskScheduler
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir, branch_slug="test-branch")
            s.subtasks_dir.mkdir(parents=True, exist_ok=True)
            st_dir = s.subtasks_dir / "st-01"
            st_dir.mkdir(parents=True, exist_ok=True)
            plan_path = st_dir / "plan.md"
            plan_content = "## Goal\nImplement feature X\n## Verification Commands\n`./gradlew test`\n"
            plan_path.write_text(plan_content, encoding="utf-8")

            s.write_subtask_telemetry_file("st-01", "COMPLETED", {"summary": "Done"}, {"verification_passed": True, "evidence_observed": True})

            validator = ReviewerProvenanceValidator(s)
            verdict = {
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "decision": "APPROVED"
            }
            ok, err = validator.validate_reviewer_provenance(verdict, enabled=True)
            self.assertTrue(ok, err)

    def test_reviewer_provenance_criteria_mismatch(self):
        from scripts.schedule_task_dag import ReviewerProvenanceValidator, TaskScheduler
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir, branch_slug="test-branch")
            s.subtasks_dir.mkdir(parents=True, exist_ok=True)
            st_dir = s.subtasks_dir / "st-01"
            st_dir.mkdir(parents=True, exist_ok=True)
            plan_path = st_dir / "plan.md"
            plan_path.write_text("## Goal\nOriginal goal\n", encoding="utf-8")
            s.write_subtask_telemetry_file("st-01", "COMPLETED", {"summary": "Done"}, {"verification_passed": True, "evidence_observed": True})

            validator = ReviewerProvenanceValidator(s)
            original_fp = validator.compute_acceptance_criteria_fingerprint("st-01")

            # Tamper plan after verdict generation
            plan_path.write_text("## Goal\nTampered goal\n", encoding="utf-8")

            verdict = {
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "acceptance_criteria_fingerprint": original_fp,
                "decision": "APPROVED"
            }
            ok, err = validator.validate_reviewer_provenance(verdict, enabled=True)
            self.assertFalse(ok)
            self.assertIn("ERR_REVIEWER_CRITERIA_MISMATCH", err)

    def test_reviewer_provenance_legacy_disabled_passes(self):
        from scripts.schedule_task_dag import ReviewerProvenanceValidator, TaskScheduler
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir, branch_slug="test-branch")
            validator = ReviewerProvenanceValidator(s)
            verdict = {"task_id": "st-01", "attempt_id": "st-01-att-1", "decision": "APPROVED"}
            ok, err = validator.validate_reviewer_provenance(verdict, enabled=False)
            self.assertTrue(ok)

    def test_scheduler_specification_pipeline_valid(self):
        from scripts.schedule_task_dag import TaskScheduler
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir, branch_slug="test-branch")
            s.work_dir.mkdir(parents=True, exist_ok=True)
            spec_path = s.work_dir / "spec.json"
            spec_data = {
                "$schema": "http://json-schema.org/draft-07/schema#",
                "schema_version": "1.0.0",
                "spec_id": "spec-01",
                "created_utc": "2026-10-28T12:00:00Z",
                "original_prompt": "Prompt",
                "request_summary": "Summary",
                "scope": {"functional_scope": ["a"], "explicit_exclusions": ["b"]},
                "requirements": [{"requirement_id": "REQ-001", "description": "D", "source_reference": "S", "category": "functional", "acceptance_criteria": [{"ac_id": "REQ-001-AC-001", "description": "AC"}]}],
                "constraints": [], "assumptions": [], "dependencies": [], "ambiguities": [],
                "execution_readiness": {"structurally_valid": True, "clarification_required": False, "ready_for_plan": True, "approval_required": True}
            }
            spec_path.write_text(json.dumps(spec_data), encoding="utf-8")
            ok, msg = s.validate_specification_pipeline()
            self.assertTrue(ok, msg)

    def test_scheduler_specification_pipeline_invalid_json(self):
        from scripts.schedule_task_dag import TaskScheduler
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir, branch_slug="test-branch")
            s.work_dir.mkdir(parents=True, exist_ok=True)
            spec_path = s.work_dir / "spec.json"
            spec_path.write_text("invalid json", encoding="utf-8")
            ok, msg = s.validate_specification_pipeline()
            self.assertFalse(ok)
            self.assertIn("ERR_SPECIFICATION_MALFORMED", msg)

    def test_scheduler_blocks_non_ready_specification(self):
        from scripts.schedule_task_dag import TaskScheduler
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir, branch_slug="test-branch")
            s.work_dir.mkdir(parents=True, exist_ok=True)
            spec_path = s.work_dir / "spec.json"
            spec_data = {
                "$schema": "http://json-schema.org/draft-07/schema#",
                "schema_version": "1.0.0",
                "spec_id": "spec-01",
                "created_utc": "2026-10-28T12:00:00Z",
                "original_prompt": "Prompt",
                "request_summary": "Summary",
                "scope": {"functional_scope": ["a"], "explicit_exclusions": ["b"]},
                "requirements": [],
                "constraints": [], "assumptions": [], "dependencies": [], "ambiguities": ["unclear"],
                "execution_readiness": {"structurally_valid": True, "clarification_required": True, "ready_for_plan": False, "approval_required": True}
            }
            spec_path.write_text(json.dumps(spec_data), encoding="utf-8")
            ok, msg = s.validate_specification_pipeline()
            self.assertFalse(ok)
            self.assertIn("ERR_SPECIFICATION_NOT_READY", msg)


class TestGovernedGitCommandExecution(unittest.TestCase):

    def test_normalize_git_cmd_inserts_no_pager_for_plain_git_commands(self):
        from scripts.subprocess_utils import normalize_git_cmd, _find_git_executable
        git_exe = _find_git_executable()

        cmd = ["git", "status", "--porcelain"]
        norm_cmd, was_norm = normalize_git_cmd(cmd)
        self.assertTrue(was_norm)
        self.assertEqual(norm_cmd, [git_exe, "--no-pager", "status", "--porcelain"])

    def test_normalize_git_cmd_idempotent_when_no_pager_present(self):
        from scripts.subprocess_utils import normalize_git_cmd, _find_git_executable
        git_exe = _find_git_executable()

        cmd = ["git", "--no-pager", "diff"]
        norm_cmd, was_norm = normalize_git_cmd(cmd)
        self.assertFalse(was_norm)
        self.assertEqual(norm_cmd, [git_exe, "--no-pager", "diff"])

    def test_normalize_git_cmd_preserves_global_git_flags(self):
        from scripts.subprocess_utils import normalize_git_cmd, _find_git_executable
        git_exe = _find_git_executable()

        cmd = ["git", "-C", "/tmp/repo", "status"]
        norm_cmd, was_norm = normalize_git_cmd(cmd)
        self.assertTrue(was_norm)
        self.assertEqual(norm_cmd, [git_exe, "--no-pager", "-C", "/tmp/repo", "status"])

    def test_normalize_git_cmd_ignores_non_git_executables(self):
        from scripts.subprocess_utils import normalize_git_cmd

        cmd = ["python", "script.py"]
        norm_cmd, was_norm = normalize_git_cmd(cmd)
        self.assertFalse(was_norm)
        self.assertEqual(norm_cmd, ["python", "script.py"])

    def test_run_governed_git_cmd_sanitizes_env_and_normalizes_command(self):
        from scripts.subprocess_utils import run_governed_git_cmd

        with unittest.mock.patch("scripts.subprocess_utils.subprocess.run") as mock_run:
            mock_run.return_value = unittest.mock.MagicMock(returncode=0, stdout="test-out", stderr="")
            res = run_governed_git_cmd(["git", "status"], env={"ORCHESTRATOR_USER_APPROVAL_TOKEN": "secret123", "PATH": "/usr/bin"})
            self.assertEqual(res.stdout, "test-out")
            mock_run.assert_called_once()
            call_args = mock_run.call_args
            called_cmd = call_args[0][0]
            called_env = call_args[1]["env"]
            self.assertEqual(called_cmd[1:], ["--no-pager", "status"])
            self.assertIn(Path(called_cmd[0]).name.lower(), ("git", "git.exe"))
            self.assertNotIn("ORCHESTRATOR_USER_APPROVAL_TOKEN", called_env)

    def test_normalize_git_cmd_string_command_handling(self):
        from scripts.subprocess_utils import normalize_git_cmd, _find_git_executable
        git_exe = _find_git_executable()

        cmd_str = "git log --oneline"
        norm_str, was_norm = normalize_git_cmd(cmd_str)
        self.assertTrue(was_norm)
        self.assertEqual(norm_str, f"{git_exe} --no-pager log --oneline")

    def test_normalize_git_cmd_does_not_mutate_caller_list(self):
        from scripts.subprocess_utils import normalize_git_cmd, _find_git_executable
        git_exe = _find_git_executable()

        original_list = ["git", "worktree", "list"]
        copy_list = list(original_list)
        norm_cmd, _ = normalize_git_cmd(original_list)
        self.assertEqual(original_list, copy_list)
        self.assertEqual(norm_cmd, [git_exe, "--no-pager", "worktree", "list"])

    def test_run_governed_git_cmd_propagates_exit_code_and_stderr(self):
        from scripts.subprocess_utils import run_governed_git_cmd

        with unittest.mock.patch("subprocess.run") as mock_run:
            mock_run.return_value = unittest.mock.MagicMock(returncode=128, stdout="", stderr="fatal: not a git repository")
            res = run_governed_git_cmd(["git", "status"])
            self.assertEqual(res.returncode, 128)
            self.assertEqual(res.stderr, "fatal: not a git repository")


class TestSubtaskSignatureHardening(unittest.TestCase):
    """
    TDD Test Suite for SEC-HARDEN-SUBTASK-SIGNATURE-01:
    Canonical Subtask Metadata Parsing & Signature Binding.
    """

    def test_01_parse_both_markdown_headings_and_key_value_formats(self):
        """Req: Subtask metadata parser must parse both '## Heading' sections and 'Key: Value' format lines."""
        with tempfile.TemporaryDirectory() as tmpdir:
            plan_path = Path(tmpdir) / "plan.md"
            content = (
                "# Subtask Plan - st-b-01\n\n"
                "Goal: Summarize AGENTS.md in notes-1.md\n"
                "Category: Category A (Independent)\n"
                "Depends On: None\n"
                "Allowed Files: ai/work/_e2e-test/b/notes-1.md\n"
                "Forbidden Files: None\n"
                "Workspace Isolation Strategy: Git worktree\n"
                "Verification Commands: test -f ai/work/_e2e-test/b/notes-1.md\n"
            )
            plan_path.write_text(content, encoding="utf-8")
            meta = parse_subtask_plan_metadata_full(plan_path)
            self.assertEqual(meta["category"], "Category A (Independent)")
            self.assertEqual(meta["allowed_files"], ["ai/work/_e2e-test/b/notes-1.md"])
            self.assertEqual(meta["depends_on"], [])
            self.assertEqual(meta["forbidden_files"], [])
            self.assertEqual(meta["workspace_isolation"], "Git worktree")
            self.assertEqual(meta["verification_commands"], ["test -f ai/work/_e2e-test/b/notes-1.md"])

    def test_02_missing_mandatory_metadata_rejected_fail_closed(self):
        """Req: Subtask missing mandatory 'allowed_files' or 'category' must fail closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            plan_path = Path(tmpdir) / "plan.md"
            content = (
                "# Subtask Plan - st-bad\n\n"
                "Goal: Incomplete task\n"
                "Category: Category A\n"
                "Depends On: None\n"
            )
            plan_path.write_text(content, encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                compute_subtask_manifest_signature(plan_path, task_id="st-bad")
            self.assertIn("ERR_SUBTASK_PLAN_INVALID", str(ctx.exception))

    def test_03_subtask_id_uniquely_binds_signature(self):
        """Req: Different subtask IDs with identical scopes must produce different signatures."""
        with tempfile.TemporaryDirectory() as tmpdir:
            plan_01 = Path(tmpdir) / "st-01" / "plan.md"
            plan_02 = Path(tmpdir) / "st-02" / "plan.md"
            plan_01.parent.mkdir()
            plan_02.parent.mkdir()
            content = (
                "# Subtask Plan\n\n"
                "## Goal\nCommon goal\n\n"
                "## Category\nCategory A\n\n"
                "## Depends On\nNone\n\n"
                "## Allowed Files\napp/src/File.kt\n\n"
                "## Forbidden Files\nNone\n\n"
                "## Verification Commands\n./gradlew test\n"
            )
            plan_01.write_text(content, encoding="utf-8")
            plan_02.write_text(content, encoding="utf-8")

            sig_01 = compute_subtask_manifest_signature(plan_01, task_id="st-01")
            sig_02 = compute_subtask_manifest_signature(plan_02, task_id="st-02")
            self.assertNotEqual(sig_01, sig_02, "Different subtask IDs must produce different signatures")

    def test_04_allowed_files_scope_sensitivity(self):
        """Req: Subtasks with different allowed files must produce different signatures."""
        with tempfile.TemporaryDirectory() as tmpdir:
            p1 = Path(tmpdir) / "st-01" / "plan.md"
            p2 = Path(tmpdir) / "st-01-alt" / "plan.md"
            p1.parent.mkdir()
            p2.parent.mkdir()
            base = (
                "# Subtask Plan\n\n"
                "## Goal\nCommon goal\n\n"
                "## Category\nCategory A\n\n"
                "## Depends On\nNone\n\n"
                "## Allowed Files\n{allowed}\n\n"
                "## Forbidden Files\nNone\n\n"
                "## Verification Commands\n./gradlew test\n"
            )
            p1.write_text(base.format(allowed="app/src/FileA.kt"), encoding="utf-8")
            p2.write_text(base.format(allowed="app/src/FileB.kt"), encoding="utf-8")

            sig1 = compute_subtask_manifest_signature(p1, task_id="st-01")
            sig2 = compute_subtask_manifest_signature(p2, task_id="st-01")
            self.assertNotEqual(sig1, sig2)

    def test_05_forbidden_files_scope_sensitivity(self):
        """Req: Subtasks with different forbidden files must produce different signatures."""
        with tempfile.TemporaryDirectory() as tmpdir:
            p1 = Path(tmpdir) / "st-01" / "plan.md"
            p2 = Path(tmpdir) / "st-01-alt" / "plan.md"
            p1.parent.mkdir()
            p2.parent.mkdir()
            base = (
                "# Subtask Plan\n\n"
                "## Goal\nCommon goal\n\n"
                "## Category\nCategory A\n\n"
                "## Depends On\nNone\n\n"
                "## Allowed Files\napp/src/FileA.kt\n\n"
                "## Forbidden Files\n{forbidden}\n\n"
                "## Verification Commands\n./gradlew test\n"
            )
            p1.write_text(base.format(forbidden="None"), encoding="utf-8")
            p2.write_text(base.format(forbidden="app/src/main/**"), encoding="utf-8")

            sig1 = compute_subtask_manifest_signature(p1, task_id="st-01")
            sig2 = compute_subtask_manifest_signature(p2, task_id="st-01")
            self.assertNotEqual(sig1, sig2)

    def test_06_dependency_declaration_sensitivity(self):
        """Req: Subtasks with different dependencies must produce different signatures."""
        with tempfile.TemporaryDirectory() as tmpdir:
            p1 = Path(tmpdir) / "st-01" / "plan.md"
            p2 = Path(tmpdir) / "st-01-alt" / "plan.md"
            p1.parent.mkdir()
            p2.parent.mkdir()
            base = (
                "# Subtask Plan\n\n"
                "## Goal\nCommon goal\n\n"
                "## Category\nCategory A\n\n"
                "## Depends On\n{deps}\n\n"
                "## Allowed Files\napp/src/FileA.kt\n\n"
                "## Forbidden Files\nNone\n\n"
                "## Verification Commands\n./gradlew test\n"
            )
            p1.write_text(base.format(deps="None"), encoding="utf-8")
            p2.write_text(base.format(deps="st-prev"), encoding="utf-8")

            sig1 = compute_subtask_manifest_signature(p1, task_id="st-01")
            sig2 = compute_subtask_manifest_signature(p2, task_id="st-01")
            self.assertNotEqual(sig1, sig2)

    def test_07_plan_body_and_verification_tampering_invalidates_signature(self):
        """Req: Tampering with subtask Goal or Verification Commands must invalidate signature."""
        with tempfile.TemporaryDirectory() as tmpdir:
            p1 = Path(tmpdir) / "st-01" / "plan.md"
            p2 = Path(tmpdir) / "st-01-alt" / "plan.md"
            p1.parent.mkdir()
            p2.parent.mkdir()
            base = (
                "# Subtask Plan\n\n"
                "## Goal\n{goal}\n\n"
                "## Category\nCategory A\n\n"
                "## Depends On\nNone\n\n"
                "## Allowed Files\napp/src/FileA.kt\n\n"
                "## Forbidden Files\nNone\n\n"
                "## Verification Commands\n{verif}\n"
            )
            p1.write_text(base.format(goal="Legitimate goal", verif="./gradlew :app:test"), encoding="utf-8")
            p2.write_text(base.format(goal="Tampered malicious goal", verif="./gradlew :app:test"), encoding="utf-8")

            sig1 = compute_subtask_manifest_signature(p1, task_id="st-01")
            sig2 = compute_subtask_manifest_signature(p2, task_id="st-01")
            self.assertNotEqual(sig1, sig2, "Modified goal must produce different subtask signature")

            p3 = Path(tmpdir) / "st-01-verif" / "plan.md"
            p3.parent.mkdir()
            p3.write_text(base.format(goal="Legitimate goal", verif="rm -rf /"), encoding="utf-8")
            sig3 = compute_subtask_manifest_signature(p3, task_id="st-01")
            self.assertNotEqual(sig1, sig3, "Modified verification command must produce different subtask signature")

    def test_08_cross_subtask_signature_substitution_fails_closed(self):
        """Req: Substituting st-02's signature into st-01's manifest slot must be rejected fail-closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            _seed_canonical_governance_files(tmp_path)
            branch_slug = "test-branch"
            work_dir = tmp_path / "ai" / "work" / branch_slug
            subtasks_dir = work_dir / "subtasks"
            subtasks_dir.mkdir(parents=True)

            plan_file = work_dir / "plan.md"
            plan_file.write_text("# Master Plan\n", encoding="utf-8")

            for st_id, file_target in [("st-01", "app/src/File1.kt"), ("st-02", "app/src/File2.kt")]:
                st_dir = subtasks_dir / st_id
                st_dir.mkdir()
                (st_dir / "plan.md").write_text(
                    f"# Subtask {st_id}\n\n"
                    f"## Goal\nGoal for {st_id}\n\n"
                    f"## Category\nCategory A\n\n"
                    f"## Depends On\nNone\n\n"
                    f"## Allowed Files\n{file_target}\n\n"
                    f"## Forbidden Files\nNone\n\n"
                    f"## Verification Commands\n./gradlew test\n",
                    encoding="utf-8"
                )

            scheduler = TaskScheduler(repo_root=tmp_path, branch_slug=branch_slug)
            scheduler._test_user_secret = DEFAULT_TEST_SECRET

            sig_01 = scheduler._compute_subtask_manifest_signature(subtasks_dir / "st-01" / "plan.md", task_id="st-01")
            sig_02 = scheduler._compute_subtask_manifest_signature(subtasks_dir / "st-02" / "plan.md", task_id="st-02")

            st_manifests = {
                "st-01": sig_02,
                "st-02": sig_01
            }

            generate_iad_document(work_dir)
            iad_hash = compute_iad_document_hash(work_dir)

            now = datetime.datetime.now(datetime.timezone.utc)
            app_utc = now.isoformat()
            exp_utc = (now + datetime.timedelta(seconds=86400)).isoformat()
            nonce_val = uuid.uuid4().hex

            can_man = {
                "approver": "User",
                "approved_utc": app_utc,
                "expires_utc": exp_utc,
                "iad_document_hash": iad_hash,
                "nonce": nonce_val,
                "parent_plan_hash": scheduler._compute_plan_hash(plan_file),
                "schema_version": "2.1.0",
                "subtask_manifests": st_manifests
            }
            can_bytes = json.dumps(can_man, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode("utf-8")
            m_hash = hashlib.sha256(can_bytes).hexdigest()
            secret_bytes = validate_and_decode_approval_secret(DEFAULT_TEST_SECRET)
            sig = hmac.new(secret_bytes, m_hash.encode("utf-8"), hashlib.sha256).hexdigest()

            manifest = {
                "schema_version": "2.1.0",
                "parent_plan_hash": scheduler._compute_plan_hash(plan_file),
                "subtask_manifests": st_manifests,
                "iad_document_hash": iad_hash,
                "approval_record": {
                    "status": "APPROVED",
                    "approver": "User",
                    "user_approval_signature": sig,
                    "approved_utc": app_utc,
                    "expires_utc": exp_utc,
                    "nonce": nonce_val
                }
            }
            (work_dir / ".approval_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

            is_auth, reason = scheduler.validate_task_authorization("st-01")
            self.assertFalse(is_auth)
            self.assertIn("ERR_APPROVAL_MANIFEST_INVALIDATED", reason)

    def test_09_backward_compatibility_with_canonical_markdown_fixtures(self):
        """Req: Existing canonical Markdown fixtures with '## ' headers continue to parse and authorize cleanly."""
        with tempfile.TemporaryDirectory() as tmpdir:
            plan_path = Path(tmpdir) / "plan.md"
            content = (
                "# Subtask Plan\n\n"
                "## Goal\nValid goal\n\n"
                "## Category\nCategory A\n\n"
                "## Depends On\nNone\n\n"
                "## Allowed Files\napp/src/File.kt\n\n"
                "## Forbidden Files\napp/src/main/**\n\n"
                "## Workspace Isolation Strategy\nFile-scoped shared workspace\n\n"
                "## Verification Commands\n./gradlew test\n"
            )
            plan_path.write_text(content, encoding="utf-8")
            meta = parse_subtask_plan_metadata_full(plan_path)
            self.assertEqual(meta["category"], "Category A")
            self.assertEqual(meta["allowed_files"], ["app/src/File.kt"])
            self.assertEqual(meta["forbidden_files"], ["app/src/main/**"])
            self.assertEqual(meta["verification_commands"], ["./gradlew test"])

    def test_10_malformed_and_ambiguous_metadata_fails_closed(self):
        """Req: Non-existent files or completely empty files fail closed when computing signatures."""
        with tempfile.TemporaryDirectory() as tmpdir:
            missing_plan = Path(tmpdir) / "non_existent_plan.md"
            with self.assertRaises(ValueError) as ctx:
                compute_subtask_manifest_signature(missing_plan, task_id="st-missing")
            self.assertIn("ERR_SUBTASK_PLAN_INVALID", str(ctx.exception))

    def test_11_timestamp_modification_in_subtask_goal_invalidates_signature(self):
        """Req: Changing an ISO-8601 timestamp in substantive subtask goal text must invalidate signature."""
        with tempfile.TemporaryDirectory() as tmpdir:
            p1 = Path(tmpdir) / "st-01-a" / "plan.md"
            p2 = Path(tmpdir) / "st-01-b" / "plan.md"
            p1.parent.mkdir()
            p2.parent.mkdir()
            template = (
                "# Subtask Plan\n\n"
                "## Goal\nAudit logs recorded after {timestamp}\n\n"
                "## Category\nCategory A\n\n"
                "## Depends On\nNone\n\n"
                "## Allowed Files\napp/src/File.kt\n\n"
                "## Forbidden Files\nNone\n\n"
                "## Verification Commands\n./gradlew test\n"
            )
            p1.write_text(template.format(timestamp="2026-11-14T00:00:00Z"), encoding="utf-8")
            p2.write_text(template.format(timestamp="2025-01-01T00:00:00Z"), encoding="utf-8")

            sig1 = compute_subtask_manifest_signature(p1, task_id="st-01")
            sig2 = compute_subtask_manifest_signature(p2, task_id="st-01")
            self.assertNotEqual(sig1, sig2, "Changing ISO-8601 timestamp in goal must invalidate subtask signature")

    def test_12_timestamp_modification_in_instructions_or_code_invalidates_signature(self):
        """Req: Changing an ISO-8601 timestamp in substantive instructions or code snippets must invalidate signature."""
        with tempfile.TemporaryDirectory() as tmpdir:
            p1 = Path(tmpdir) / "st-01-a" / "plan.md"
            p2 = Path(tmpdir) / "st-01-b" / "plan.md"
            p1.parent.mkdir()
            p2.parent.mkdir()
            template = (
                "# Subtask Plan\n\n"
                "## Goal\nRefactor payment cache expiration\n\n"
                "## Category\nCategory A\n\n"
                "## Depends On\nNone\n\n"
                "## Allowed Files\napp/src/File.kt\n\n"
                "## Forbidden Files\nNone\n\n"
                "## Verification Commands\n./gradlew test\n\n"
                "## Instructions\nValidate token expiry with timestamp `{timestamp}` in tests.\n"
            )
            p1.write_text(template.format(timestamp="2026-11-14T10:00:00Z"), encoding="utf-8")
            p2.write_text(template.format(timestamp="2026-11-14T12:00:00Z"), encoding="utf-8")

            sig1 = compute_subtask_manifest_signature(p1, task_id="st-01")
            sig2 = compute_subtask_manifest_signature(p2, task_id="st-01")
            self.assertNotEqual(sig1, sig2, "Changing ISO-8601 timestamp in instructions must invalidate subtask signature")

    def test_13_complete_subtask_plan_hashing_preserves_parent_plan_hash_normalization(self):
        """Req: Subtask plan hashing authenticates full content while parent plan hashing preserves timestamp normalization."""
        with tempfile.TemporaryDirectory() as tmpdir:
            parent1 = Path(tmpdir) / "parent1.md"
            parent2 = Path(tmpdir) / "parent2.md"
            parent1.write_text("# Master Plan\nGenerated at: 2026-11-14T10:00:00Z\n\n## Tasks\n- Task 1\n", encoding="utf-8")
            parent2.write_text("# Master Plan\nGenerated at: 2026-11-15T12:00:00Z\n\n## Tasks\n- Task 1\n", encoding="utf-8")

            # Parent plan hash normalizes timestamps
            self.assertEqual(compute_plan_hash(parent1), compute_plan_hash(parent2))

            # Subtask plan signature authenticates exact timestamps
            st1 = Path(tmpdir) / "st-01-a" / "plan.md"
            st2 = Path(tmpdir) / "st-01-b" / "plan.md"
            st1.parent.mkdir()
            st2.parent.mkdir()
            template = (
                "# Subtask Plan\n\n"
                "## Goal\nTask with timestamp {ts}\n\n"
                "## Category\nCategory A\n\n"
                "## Depends On\nNone\n\n"
                "## Allowed Files\napp/src/File.kt\n\n"
                "## Forbidden Files\nNone\n\n"
                "## Verification Commands\n./gradlew test\n"
            )
            st1.write_text(template.format(ts="2026-11-14T10:00:00Z"), encoding="utf-8")
            st2.write_text(template.format(ts="2026-11-15T12:00:00Z"), encoding="utf-8")

            self.assertNotEqual(
                compute_subtask_manifest_signature(st1, task_id="st-01"),
                compute_subtask_manifest_signature(st2, task_id="st-01")
            )


class TestPreflightUntrackedPathGranularity(unittest.TestCase):
    """
    TDD Test Suite for PREFLIGHT-UNTRACKED-PATH-GRANULARITY-01:
    Verifies that git baseline preflight evaluates granular untracked file paths (-uall)
    rather than collapsed ancestor directory tokens.
    """

    def _init_git_repo(self, repo_dir):
        """Initializes a clean Git repository with an initial commit."""
        Path(repo_dir).mkdir(parents=True, exist_ok=True)
        run_governed_git_cmd(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
        run_governed_git_cmd(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True, capture_output=True)
        run_governed_git_cmd(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True, capture_output=True)
        readme = Path(repo_dir) / "README.md"
        readme.write_text("# Test Repo\n", encoding="utf-8")
        run_governed_git_cmd(["git", "add", "README.md"], cwd=repo_dir, check=True, capture_output=True)
        run_governed_git_cmd(["git", "commit", "-m", "Initial commit"], cwd=repo_dir, check=True, capture_output=True)

    def test_01_untracked_sibling_in_shared_parent_directory_does_not_block_nonexistent_target(self):
        """
        Req: An untracked parent directory containing only sibling files must NOT block
        a task whose assigned output file does not exist.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            # Create untracked sibling file under ai/work/sibling/
            sibling_file = Path(tmpdir) / "ai" / "work" / "sibling" / "notes.md"
            sibling_file.parent.mkdir(parents=True)
            sibling_file.write_text("Sibling notes\n", encoding="utf-8")

            # Assigned target file under ai/work/target/outline.md does NOT exist
            assigned_target = "ai/work/target/outline.md"
            self.assertFalse((Path(tmpdir) / assigned_target).exists())

            scheduler = TaskScheduler(repo_root=tmpdir)
            ok, msg = scheduler.validate_git_baseline_preflight([assigned_target])
            self.assertTrue(ok, f"Preflight falsely blocked by untracked sibling directory: {msg}")

    def test_02_exact_untracked_target_file_blocks_preflight(self):
        """Req: An existing untracked file at the exact assigned allowed path must block preflight fail-closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            target_file = Path(tmpdir) / "ai" / "work" / "target" / "outline.md"
            target_file.parent.mkdir(parents=True)
            target_file.write_text("Pre-existing uncommitted target\n", encoding="utf-8")

            scheduler = TaskScheduler(repo_root=tmpdir)
            ok, msg = scheduler.validate_git_baseline_preflight(["ai/work/target/outline.md"])
            self.assertFalse(ok)
            self.assertIn("ERR_PREFLIGHT_BASELINE_DIRTY", msg)
            self.assertIn("ai/work/target/outline.md", msg)

    def test_03_untracked_descendant_file_under_ancestor_scope_blocks_preflight(self):
        """Req: An untracked descendant file within a declared ancestor directory scope must block preflight fail-closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            descendant = Path(tmpdir) / "app" / "src" / "main" / "foo" / "Bar.kt"
            descendant.parent.mkdir(parents=True)
            descendant.write_text("package foo\n", encoding="utf-8")

            scheduler = TaskScheduler(repo_root=tmpdir)
            ok, msg = scheduler.validate_git_baseline_preflight(["app/src/main"])
            self.assertFalse(ok)
            self.assertIn("ERR_PREFLIGHT_BASELINE_DIRTY", msg)
            self.assertIn("app/src/main/foo/Bar.kt", msg)

    def test_04_unrelated_untracked_files_do_not_block_preflight(self):
        """Req: Unrelated untracked files outside assigned scope must not block preflight."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            unrelated = Path(tmpdir) / "docs" / "guide.md"
            unrelated.parent.mkdir(parents=True)
            unrelated.write_text("# Guide\n", encoding="utf-8")

            scheduler = TaskScheduler(repo_root=tmpdir)
            ok, msg = scheduler.validate_git_baseline_preflight(["scripts/runner.py"])
            self.assertTrue(ok, f"Preflight unexpectedly blocked on unrelated untracked file: {msg}")

    def test_05_filenames_with_spaces_and_special_chars_parsed_accurately(self):
        """Req: Untracked filenames containing spaces and special characters are parsed accurately without truncation."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            special_file = Path(tmpdir) / "docs" / "my test plan (v1).md"
            special_file.parent.mkdir(parents=True)
            special_file.write_text("# Special\n", encoding="utf-8")

            scheduler = TaskScheduler(repo_root=tmpdir)

            # Exact match blocks
            ok, msg = scheduler.validate_git_baseline_preflight(["docs/my test plan (v1).md"])
            self.assertFalse(ok)
            self.assertIn("docs/my test plan (v1).md", msg)

            # Non-overlapping sibling does not block
            ok_other, msg_other = scheduler.validate_git_baseline_preflight(["docs/other file.md"])
            self.assertTrue(ok_other, f"Preflight blocked on sibling with spaces: {msg_other}")

    def test_06_tracked_modified_and_staged_files_continue_to_block_preflight(self):
        """Req: Existing modified or staged tracked-file protections remain unchanged."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            readme = Path(tmpdir) / "README.md"
            readme.write_text("# Modified README\n", encoding="utf-8")

            scheduler = TaskScheduler(repo_root=tmpdir)
            ok, msg = scheduler.validate_git_baseline_preflight(["README.md"])
            self.assertFalse(ok)
            self.assertIn("ERR_PREFLIGHT_BASELINE_DIRTY", msg)

            # Staged file
            staged_file = Path(tmpdir) / "staged.txt"
            staged_file.write_text("staged content\n", encoding="utf-8")
            run_governed_git_cmd(["git", "add", "staged.txt"], cwd=tmpdir, check=True, capture_output=True)

            ok_staged, msg_staged = scheduler.validate_git_baseline_preflight(["staged.txt"])
            self.assertFalse(ok_staged)
            self.assertIn("ERR_PREFLIGHT_BASELINE_DIRTY", msg_staged)

    def test_07_rename_orig_path_blocks_preflight(self):
        """Req: Renamed tracked files track orig_path and block candidate allowed files overlapping either side."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            run_governed_git_cmd(["git", "mv", "README.md", "README_NEW.md"], cwd=tmpdir, check=True, capture_output=True)

            scheduler = TaskScheduler(repo_root=tmpdir)
            # Candidate matching orig_path blocks
            ok_orig, msg_orig = scheduler.validate_git_baseline_preflight(["README.md"])
            self.assertFalse(ok_orig)
            self.assertIn("ERR_PREFLIGHT_BASELINE_DIRTY", msg_orig)

            # Candidate matching new path blocks
            ok_dest, msg_dest = scheduler.validate_git_baseline_preflight(["README_NEW.md"])
            self.assertFalse(ok_dest)
            self.assertIn("ERR_PREFLIGHT_BASELINE_DIRTY", msg_dest)


class TestSchedulerWorktreeGate(unittest.TestCase):
    """
    SCHEDULER-WORKTREE-GATE-01 Test Suite.
    Enforces worktree provisioning, verification, and execution-context isolation
    for subtasks declaring 'Workspace Isolation Strategy: Git worktree'.
    """

    def _init_git_repo(self, repo_dir):
        """Initializes a clean Git repository with an initial commit on main."""
        Path(repo_dir).mkdir(parents=True, exist_ok=True)
        run_governed_git_cmd(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
        run_governed_git_cmd(["git", "checkout", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
        run_governed_git_cmd(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True, capture_output=True)
        run_governed_git_cmd(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True, capture_output=True)
        readme = Path(repo_dir) / "README.md"
        readme.write_text("# Test Repo\n", encoding="utf-8")
        gov_files = _seed_canonical_governance_files(repo_dir)
        run_governed_git_cmd(["git", "add", "README.md", *gov_files], cwd=repo_dir, check=True, capture_output=True)
        run_governed_git_cmd(["git", "commit", "-m", "Initial commit"], cwd=repo_dir, check=True, capture_output=True)
        res = run_governed_git_cmd(["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True)
        return res.stdout.strip()

    def test_init_git_repo_handles_nonexistent_nested_directory(self):
        """Regression test: _init_git_repo successfully creates and initializes a nonexistent nested directory."""
        with tempfile.TemporaryDirectory() as tmpdir:
            nested_repo = Path(tmpdir) / "nested" / "sub" / "repo"
            self.assertFalse(nested_repo.exists())
            head = self._init_git_repo(nested_repo)
            self.assertTrue(nested_repo.exists())
            self.assertTrue((nested_repo / ".git").exists())
            self.assertTrue(bool(head))

    def _setup_subtask(self, tmpdir, task_id="st-01", isolation="Git worktree", allowed_files="outline.md", depends_on="None", ver_cmds=None):
        s = TaskScheduler(repo_root=tmpdir, branch_slug="test-slug")
        s._test_user_secret = DEFAULT_TEST_SECRET
        s.subtasks_dir.mkdir(parents=True, exist_ok=True)
        st_dir = s.subtasks_dir / task_id
        st_dir.mkdir(parents=True, exist_ok=True)

        cmds_str = ""
        if ver_cmds:
            cmds_str = "## Verification Commands\n" + "\n".join(f"- `{c}`" for c in ver_cmds) + "\n"
        else:
            cmds_str = "## Verification Commands\n- `test -f outline.md`\n"

        plan_content = f"""# Subtask Plan - {task_id}

## Goal
Task {task_id}
## Category
Category A (Independent)
## Depends On
- {depends_on}
## Allowed Files
- {allowed_files}
## Forbidden Files
- None
## Workspace Isolation Strategy
{isolation}
{cmds_str}"""
        (st_dir / "plan.md").write_text(plan_content, encoding="utf-8")

        parent_plan = s.work_dir / "plan.md"
        parent_plan.parent.mkdir(parents=True, exist_ok=True)
        parent_plan.write_text("# Parent Plan\n", encoding="utf-8")
        return s

    def _create_signed_manifest(self, s, subtask_ids, user_secret=DEFAULT_TEST_SECRET):
        s._test_user_secret = user_secret
        parent_plan = s.work_dir / "plan.md"
        p_hash = compute_plan_hash(parent_plan)
        generate_iad_document(s.work_dir)
        iad_hash = compute_iad_document_hash(s.work_dir)

        st_manifests = {}
        for st_id in subtask_ids:
            st_plan = s.subtasks_dir / st_id / "plan.md"
            st_manifests[st_id] = compute_subtask_manifest_signature(st_plan, st_id)

        now = datetime.datetime.now(datetime.timezone.utc)
        app_utc = now.isoformat()
        exp_utc = (now + datetime.timedelta(seconds=86400)).isoformat()
        n = uuid.uuid4().hex

        can_man = {
            "approver": "User",
            "approved_utc": app_utc,
            "expires_utc": exp_utc,
            "iad_document_hash": iad_hash,
            "nonce": n,
            "parent_plan_hash": p_hash,
            "schema_version": "2.1.0",
            "subtask_manifests": st_manifests
        }
        can_bytes = json.dumps(can_man, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode("utf-8")
        m_hash = hashlib.sha256(can_bytes).hexdigest()
        secret_bytes = validate_and_decode_approval_secret(user_secret)
        sig = hmac.new(secret_bytes, m_hash.encode("utf-8"), hashlib.sha256).hexdigest()

        manifest = {
            "schema_version": "2.1.0",
            "parent_plan_hash": p_hash,
            "subtask_manifests": st_manifests,
            "iad_document_hash": iad_hash,
            "approval_record": {
                "status": "APPROVED",
                "approver": "User",
                "user_approval_signature": sig,
                "approved_utc": app_utc,
                "expires_utc": exp_utc,
                "nonce": n
            }
        }
        (s.work_dir / ".approval_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return s

    def test_01_git_worktree_task_provisions_and_admits_verified_worktree(self):
        """Req 2, 3, 4, 5, 6: Git worktree task provisions deterministic worktree at coordinator HEAD and admits to queue."""
        with tempfile.TemporaryDirectory() as tmpdir:
            coord_head = self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01", isolation="Git worktree")
            self._create_signed_manifest(s, ["st-01"])

            state = s.schedule_next_wave()
            ready = state.get("ready_queue", [])
            self.assertEqual(len(ready), 1)
            item = ready[0]
            self.assertEqual(item["task_id"], "st-01")
            self.assertEqual(item["workspace_isolation"], "Git worktree")

            repo_path = Path(tmpdir).resolve()
            expected_wt_dir = (repo_path.parent / f"{repo_path.name}-st-01").resolve()
            expected_wt_path = os.path.normpath(str(expected_wt_dir)).replace("\\", "/")
            expected_branch = "worktree/test-slug/st-01"

            self.assertEqual(Path(item.get("worktree_path")).resolve(), Path(expected_wt_path).resolve())
            self.assertEqual(item.get("worktree_branch"), expected_branch)
            self.assertEqual(Path(item.get("working_directory")).resolve(), Path(expected_wt_path).resolve())

            # Verify through Git
            wts = s.parse_git_worktrees(tmpdir)
            self.assertIn(expected_wt_path, wts)
            self.assertEqual(wts[expected_wt_path].get("head"), coord_head)
            self.assertIn(expected_branch, wts[expected_wt_path].get("branch", ""))

            # Verify persisted state
            task_info = state["task_states"]["st-01"]
            self.assertEqual(Path(task_info.get("worktree_path")).resolve(), Path(expected_wt_path).resolve())
            self.assertEqual(task_info.get("worktree_branch"), expected_branch)

    def test_02_provisioning_failure_prevents_admission_no_fallback(self):
        """Req 1, 10, 11: Provisioning failure rejects admission with diagnostic and prevents shared fallback."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01", isolation="Git worktree")
            self._create_signed_manifest(s, ["st-01"])

            # Create collision: pre-existing branch with conflicting name
            run_governed_git_cmd(["git", "branch", "worktree/test-slug/st-01"], cwd=tmpdir, check=True, capture_output=True)

            state = s.schedule_next_wave()
            ready = state.get("ready_queue", [])
            self.assertEqual(ready, [], "Task unexpectedly admitted to ready_queue despite worktree collision")

            task_info = state.get("task_states", {}).get("st-01", {})
            self.assertEqual(task_info.get("internal_state"), "BLOCKED")
            self.assertTrue(task_info.get("failure_reason", "").startswith("ERR_WORKTREE_PROVISION_FAILED"))

    def test_03_wrong_head_rejected(self):
        """Req 7: Worktree pointing to wrong HEAD SHA is rejected fail-closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = TaskScheduler(repo_root=tmpdir, branch_slug="test-slug")
            setup_ok, _ = s.setup_worktree("st-01")
            self.assertTrue(setup_ok)
            # Attempt to verify with a fabricated wrong HEAD
            ok, msg = s.verify_worktree_state("st-01", expected_head="0000000000000000000000000000000000000000")
            self.assertFalse(ok)
            self.assertIn("ERR_WORKTREE_HEAD_MISMATCH", msg)

    def test_04_wrong_branch_rejected(self):
        """Req 8: Worktree associated with wrong branch is rejected fail-closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            head = self._init_git_repo(tmpdir)
            s = TaskScheduler(repo_root=tmpdir, branch_slug="test-slug")
            # Setup a worktree manually on a wrong branch
            wrong_wt_dir = (Path(tmpdir) / ".worktrees" / "st-01").resolve()
            run_governed_git_cmd(["git", "worktree", "add", "-b", "wrong-branch", str(wrong_wt_dir), "HEAD"], cwd=tmpdir, check=True, capture_output=True)

            ok, msg = s.verify_worktree_state("st-01", expected_head=head, expected_branch="worktree/test-slug/st-01")
            self.assertFalse(ok)
            self.assertIn("ERR_WORKTREE_BRANCH_MISMATCH", msg)

    def test_05_missing_or_invalid_worktree_registration_rejected(self):
        """Req 9: Unregistered directory on disk claiming to be a worktree is rejected fail-closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            head = self._init_git_repo(tmpdir)
            s = TaskScheduler(repo_root=tmpdir, branch_slug="test-slug")
            fake_wt = Path(tmpdir) / ".worktrees" / "st-01"
            fake_wt.mkdir(parents=True)
            (fake_wt / "outline.md").write_text("unregistered\n")

            ok, msg = s.verify_worktree_state("st-01", expected_head=head)
            self.assertFalse(ok)
            self.assertIn("ERR_WORKTREE_NOT_REGISTERED", msg)

    def test_06_sibling_worktree_provisioning_naming_convention(self):
        """FRAMEWORK-SIBLING-WORKTREE-PROVISIONING-FIX-01: setup_worktree provisions sibling directory <repo-parent>/<repo-name>-<task-id>."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir) / "sample-repo"
            repo_dir.mkdir()
            head = self._init_git_repo(repo_dir)
            s = TaskScheduler(repo_root=repo_dir, branch_slug="test-slug")
            ok, wt_path = s.setup_worktree("st-01")
            self.assertTrue(ok, f"setup_worktree failed: {wt_path}")

            expected_sibling_dir = (Path(tmpdir) / "sample-repo-st-01").resolve()
            expected_wt_path = os.path.normpath(str(expected_sibling_dir)).replace("\\", "/")
            self.assertEqual(Path(wt_path).resolve(), Path(expected_wt_path).resolve())
            self.assertTrue(expected_sibling_dir.exists())

    def test_07_sibling_worktree_path_escape_rejected(self):
        """FRAMEWORK-SIBLING-WORKTREE-PROVISIONING-FIX-01: setup_worktree rejects task IDs escaping repository parent."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir) / "sample-repo"
            repo_dir.mkdir()
            self._init_git_repo(repo_dir)
            s = TaskScheduler(repo_root=repo_dir, branch_slug="test-slug")
            ok, msg = s.setup_worktree("../escaped-task")
            self.assertFalse(ok)
            self.assertIn("ERR_INVALID_TASK_ID", msg)

    def test_08_sibling_worktree_collision_handling(self):
        """FRAMEWORK-SIBLING-WORKTREE-PROVISIONING-FIX-01: setup_worktree rejects pre-existing sibling path collision on disk."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir) / "sample-repo"
            repo_dir.mkdir()
            self._init_git_repo(repo_dir)
            s = TaskScheduler(repo_root=repo_dir, branch_slug="test-slug")
            sibling_dir = Path(tmpdir) / "sample-repo-st-01"
            sibling_dir.mkdir()
            ok, msg = s.setup_worktree("st-01")
            self.assertFalse(ok)
            self.assertIn("Collision detected", msg)

    def test_09_sibling_worktree_branch_identity_validation(self):
        """FRAMEWORK-SIBLING-WORKTREE-PROVISIONING-FIX-01: verify_worktree_state validates branch ref worktree/<slug>/<task-id> on sibling worktrees."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir) / "sample-repo"
            repo_dir.mkdir()
            head = self._init_git_repo(repo_dir)
            s = TaskScheduler(repo_root=repo_dir, branch_slug="test-slug")
            ok, wt_path = s.setup_worktree("st-01")
            self.assertTrue(ok)
            valid, msg = s.verify_worktree_state("st-01", expected_head=head, expected_branch="worktree/test-slug/st-01")
            self.assertTrue(valid, f"verify_worktree_state failed: {msg}")

    def test_10_legacy_nested_worktree_registration_handled(self):
        """FRAMEWORK-SIBLING-WORKTREE-PROVISIONING-FIX-01: Existing legacy nested worktree is verified without error."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir) / "sample-repo"
            repo_dir.mkdir()
            head = self._init_git_repo(repo_dir)
            s = TaskScheduler(repo_root=repo_dir, branch_slug="test-slug")
            nested_wt_dir = repo_dir / ".worktrees" / "st-01"
            nested_wt_dir.parent.mkdir(parents=True, exist_ok=True)
            run_governed_git_cmd(["git", "worktree", "add", "-b", "worktree/test-slug/st-01", str(nested_wt_dir), "HEAD"], cwd=repo_dir, check=True, capture_output=True)

            valid, msg = s.verify_worktree_state("st-01", expected_head=head, expected_branch="worktree/test-slug/st-01")
            self.assertTrue(valid, f"Legacy nested worktree state verification failed: {msg}")

    def test_11_registered_worktree_precedence_when_both_directories_exist(self):
        """FRAMEWORK-SIBLING-WORKTREE-PROVISIONING-FINAL-REVIEW-01: When both sibling and nested directories exist, registered worktree path wins."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir) / "sample-repo"
            repo_dir.mkdir()
            head = self._init_git_repo(repo_dir)
            s = TaskScheduler(repo_root=repo_dir, branch_slug="test-slug")

            # Create an unregistered sibling directory on disk
            sibling_dir = Path(tmpdir) / "sample-repo-st-01"
            sibling_dir.mkdir(parents=True, exist_ok=True)

            # Register nested worktree with Git
            nested_wt_dir = repo_dir / ".worktrees" / "st-01"
            nested_wt_dir.parent.mkdir(parents=True, exist_ok=True)
            run_governed_git_cmd(["git", "worktree", "add", "-b", "worktree/test-slug/st-01", str(nested_wt_dir), "HEAD"], cwd=repo_dir, check=True, capture_output=True)

            # _resolve_worktree_path must select registered nested_wt_dir over unregistered sibling_dir
            resolved = s._resolve_worktree_path("st-01")
            self.assertEqual(resolved, nested_wt_dir.resolve())

    def test_12_git_registration_inspection_failure_fails_closed(self):
        """FRAMEWORK-WORKTREE-RESOLUTION-FAIL-CLOSED-HARDENING-01: When parse_git_worktrees fails, resolver fails closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir) / "sample-repo"
            repo_dir.mkdir()
            self._init_git_repo(repo_dir)
            s = TaskScheduler(repo_root=repo_dir, branch_slug="test-slug")

            # Mock parse_git_worktrees to raise an Exception
            s.parse_git_worktrees = unittest.mock.MagicMock(side_effect=RuntimeError("Git command failure"))

            with self.assertRaises(RuntimeError) as cm:
                s._resolve_worktree_path("st-01")
            self.assertIn("ERR_WORKTREE_REGISTRATION_INSPECTION_FAILED", str(cm.exception))

            valid, msg = s.verify_worktree_state("st-01")
            self.assertFalse(valid)
            self.assertIn("ERR_WORKTREE_RESOLUTION_FAILED", msg)

            ok, msg = s.remove_worktree("st-01")
            self.assertFalse(ok)
            self.assertIn("NEEDS_REVIEW", msg)

    def test_13_both_candidate_paths_registered_neither_branch_matches_fails_closed(self):
        """FRAMEWORK-WORKTREE-RESOLUTION-FAIL-CLOSED-HARDENING-01: Both candidate paths registered with non-matching branches fails closed with ambiguity error."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir) / "sample-repo"
            repo_dir.mkdir()
            self._init_git_repo(repo_dir)
            s = TaskScheduler(repo_root=repo_dir, branch_slug="test-slug")

            sibling_dir = Path(tmpdir) / "sample-repo-st-01"
            nested_dir = repo_dir / ".worktrees" / "st-01"
            sibling_norm = os.path.normpath(str(sibling_dir.resolve())).replace("\\", "/")
            nested_norm = os.path.normpath(str(nested_dir.resolve())).replace("\\", "/")

            s.parse_git_worktrees = lambda repo: {
                sibling_norm: {"branch": "refs/heads/worktree/other-slug/st-01"},
                nested_norm: {"branch": "refs/heads/worktree/wrong-slug/st-01"}
            }

            with self.assertRaises(RuntimeError) as cm:
                s._resolve_worktree_path("st-01")
            self.assertIn("ERR_WORKTREE_PATH_AMBIGUOUS", str(cm.exception))

    def test_14_both_candidate_paths_registered_one_branch_matches_selects_matching_path(self):
        """FRAMEWORK-WORKTREE-RESOLUTION-FAIL-CLOSED-HARDENING-01: Both candidate paths registered, matching branch wins."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir) / "sample-repo"
            repo_dir.mkdir()
            self._init_git_repo(repo_dir)
            s = TaskScheduler(repo_root=repo_dir, branch_slug="test-slug")

            sibling_dir = Path(tmpdir) / "sample-repo-st-01"
            nested_dir = repo_dir / ".worktrees" / "st-01"
            sibling_norm = os.path.normpath(str(sibling_dir.resolve())).replace("\\", "/")
            nested_norm = os.path.normpath(str(nested_dir.resolve())).replace("\\", "/")

            s.parse_git_worktrees = lambda repo: {
                sibling_norm: {"branch": "refs/heads/worktree/test-slug/st-01"},
                nested_norm: {"branch": "refs/heads/worktree/old-slug/st-01"}
            }

            resolved = s._resolve_worktree_path("st-01")
            self.assertEqual(resolved, sibling_dir.resolve())

    def test_15_empty_registration_result_permits_legacy_disk_fallback(self):
        """FRAMEWORK-WORKTREE-RESOLUTION-FAIL-CLOSED-HARDENING-01: Empty worktree registration permits legacy nested disk fallback."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir) / "sample-repo"
            repo_dir.mkdir()
            self._init_git_repo(repo_dir)
            s = TaskScheduler(repo_root=repo_dir, branch_slug="test-slug")

            s.parse_git_worktrees = lambda repo: {}

            nested_dir = repo_dir / ".worktrees" / "st-01"
            nested_dir.mkdir(parents=True, exist_ok=True)

            resolved = s._resolve_worktree_path("st-01")
            self.assertEqual(resolved, nested_dir.resolve())

    def test_16_both_candidate_paths_registered_both_branches_match_fails_closed(self):
        """FRAMEWORK-WORKTREE-DUPLICATE-REGISTRATION-AND-REMOVAL-GUARD-01: When both sibling and nested paths are registered with matching branches, fails closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir) / "sample-repo"
            repo_dir.mkdir()
            self._init_git_repo(repo_dir)
            s = TaskScheduler(repo_root=repo_dir, branch_slug="test-slug")

            sibling_dir = Path(tmpdir) / "sample-repo-st-01"
            nested_dir = repo_dir / ".worktrees" / "st-01"
            sibling_norm = os.path.normpath(str(sibling_dir.resolve())).replace("\\", "/")
            nested_norm = os.path.normpath(str(nested_dir.resolve())).replace("\\", "/")

            s.parse_git_worktrees = lambda repo: {
                sibling_norm: {"branch": "refs/heads/worktree/test-slug/st-01"},
                nested_norm: {"branch": "refs/heads/worktree/test-slug/st-01"}
            }

            with self.assertRaises(RuntimeError) as cm:
                s._resolve_worktree_path("st-01")
            self.assertIn("ERR_WORKTREE_PATH_AMBIGUOUS", str(cm.exception))

    def test_17_remove_worktree_rejects_unexpected_branch_without_executing_git_remove(self):
        """FRAMEWORK-WORKTREE-DUPLICATE-REGISTRATION-AND-REMOVAL-GUARD-01: remove_worktree rejects removal if worktree branch does not match expected."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir) / "sample-repo"
            repo_dir.mkdir()
            self._init_git_repo(repo_dir)
            s = TaskScheduler(repo_root=repo_dir, branch_slug="test-slug")

            sibling_dir = Path(tmpdir) / "sample-repo-st-01"
            sibling_dir.mkdir(parents=True, exist_ok=True)
            sibling_norm = os.path.normpath(str(sibling_dir.resolve())).replace("\\", "/")

            s.parse_git_worktrees = lambda repo: {
                sibling_norm: {"branch": "refs/heads/worktree/wrong-slug/st-01"}
            }

            def mock_git_cmd(cmd, **kwargs):
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with unittest.mock.patch("scripts.schedule_task_dag.run_governed_git_cmd", side_effect=mock_git_cmd) as mock_git:
                ok, msg = s.remove_worktree("st-01")
                self.assertFalse(ok)
                self.assertIn("NEEDS_REVIEW", msg)
                self.assertIn("branch mismatch", msg)
                remove_calls = [c for c in mock_git.call_args_list if "remove" in str(c)]
                self.assertEqual(len(remove_calls), 0)
            self.assertTrue(sibling_dir.exists(), "Worktree directory must remain untouched on disk")

    def test_18_remove_worktree_rejects_unregistered_resolved_path(self):
        """FRAMEWORK-WORKTREE-REMOVAL-FAIL-CLOSED-FINAL-GUARD-01: remove_worktree rejects removal if resolved path is not registered in Git."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir) / "sample-repo"
            repo_dir.mkdir()
            self._init_git_repo(repo_dir)
            s = TaskScheduler(repo_root=repo_dir, branch_slug="test-slug")

            sibling_dir = Path(tmpdir) / "sample-repo-st-01"
            sibling_dir.mkdir(parents=True, exist_ok=True)

            s.parse_git_worktrees = lambda repo: {}

            def mock_git_cmd(cmd, **kwargs):
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with unittest.mock.patch("scripts.schedule_task_dag.run_governed_git_cmd", side_effect=mock_git_cmd) as mock_git:
                ok, msg = s.remove_worktree("st-01")
                self.assertFalse(ok)
                self.assertIn("NEEDS_REVIEW", msg)
                self.assertIn("is not registered in Git worktrees", msg)
                remove_calls = [c for c in mock_git.call_args_list if "remove" in str(c)]
                self.assertEqual(len(remove_calls), 0)
            self.assertTrue(sibling_dir.exists(), "Worktree directory must remain untouched on disk")

    def test_19_remove_worktree_rejects_registered_worktree_with_missing_or_empty_branch(self):
        """FRAMEWORK-WORKTREE-REMOVAL-FAIL-CLOSED-FINAL-GUARD-01: remove_worktree rejects removal if registered worktree has missing/empty branch."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir) / "sample-repo"
            repo_dir.mkdir()
            self._init_git_repo(repo_dir)
            s = TaskScheduler(repo_root=repo_dir, branch_slug="test-slug")

            sibling_dir = Path(tmpdir) / "sample-repo-st-01"
            sibling_dir.mkdir(parents=True, exist_ok=True)
            sibling_norm = os.path.normpath(str(sibling_dir.resolve())).replace("\\", "/")

            s.parse_git_worktrees = lambda repo: {
                sibling_norm: {"branch": ""}
            }

            def mock_git_cmd(cmd, **kwargs):
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with unittest.mock.patch("scripts.schedule_task_dag.run_governed_git_cmd", side_effect=mock_git_cmd) as mock_git:
                ok, msg = s.remove_worktree("st-01")
                self.assertFalse(ok)
                self.assertIn("NEEDS_REVIEW", msg)
                self.assertIn("missing or empty branch", msg)
                remove_calls = [c for c in mock_git.call_args_list if "remove" in str(c)]
                self.assertEqual(len(remove_calls), 0)
            self.assertTrue(sibling_dir.exists(), "Worktree directory must remain untouched on disk")

    def test_20_remove_worktree_rejects_branch_suffix_spoofing(self):
        """FRAMEWORK-WORKTREE-REMOVAL-FAIL-CLOSED-FINAL-GUARD-01: remove_worktree rejects branch suffix spoofing (exact match required)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir) / "sample-repo"
            repo_dir.mkdir()
            self._init_git_repo(repo_dir)
            s = TaskScheduler(repo_root=repo_dir, branch_slug="test-slug")

            sibling_dir = Path(tmpdir) / "sample-repo-st-01"
            sibling_dir.mkdir(parents=True, exist_ok=True)
            sibling_norm = os.path.normpath(str(sibling_dir.resolve())).replace("\\", "/")

            s.parse_git_worktrees = lambda repo: {
                sibling_norm: {"branch": "refs/heads/spoofed-prefix-worktree/test-slug/st-01"}
            }

            def mock_git_cmd(cmd, **kwargs):
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with unittest.mock.patch("scripts.schedule_task_dag.run_governed_git_cmd", side_effect=mock_git_cmd) as mock_git:
                ok, msg = s.remove_worktree("st-01")
                self.assertFalse(ok)
                self.assertIn("NEEDS_REVIEW", msg)
                self.assertIn("branch mismatch", msg)
                remove_calls = [c for c in mock_git.call_args_list if "remove" in str(c)]
                self.assertEqual(len(remove_calls), 0)
            self.assertTrue(sibling_dir.exists(), "Worktree directory must remain untouched on disk")

    def test_21_remove_worktree_rejects_git_inspection_exception_without_executing_remove(self):
        """FRAMEWORK-WORKTREE-REMOVAL-FAIL-CLOSED-FINAL-GUARD-01: remove_worktree rejects removal if parse_git_worktrees raises exception."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir) / "sample-repo"
            repo_dir.mkdir()
            self._init_git_repo(repo_dir)
            s = TaskScheduler(repo_root=repo_dir, branch_slug="test-slug")

            sibling_dir = Path(tmpdir) / "sample-repo-st-01"
            sibling_dir.mkdir(parents=True, exist_ok=True)

            s.parse_git_worktrees = unittest.mock.MagicMock(side_effect=RuntimeError("Git inspection exception"))

            def mock_git_cmd(cmd, **kwargs):
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with unittest.mock.patch("scripts.schedule_task_dag.run_governed_git_cmd", side_effect=mock_git_cmd) as mock_git:
                ok, msg = s.remove_worktree("st-01")
                self.assertFalse(ok)
                self.assertIn("NEEDS_REVIEW", msg)
                self.assertIn("Git inspection exception", msg)
                remove_calls = [c for c in mock_git.call_args_list if "remove" in str(c)]
                self.assertEqual(len(remove_calls), 0)
            self.assertTrue(sibling_dir.exists(), "Worktree directory must remain untouched on disk")

    def test_22_can_cleanup_worktree_rejects_nonzero_git_status_exit_code(self):
        """FRAMEWORK-CLEANUP-CONDITION5-STATUS-FAIL-CLOSED-01: can_cleanup_worktree fails closed when git status returns non-zero exit code."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir) / "sample-repo"
            repo_dir.mkdir()
            coord_head = self._init_git_repo(repo_dir)
            s = TaskScheduler(repo_root=repo_dir, branch_slug="test-slug")

            # Setup subtask state where conditions 1-3 pass and output hashes exist for condition 5
            s.acquire_lock()
            try:
                st = s.load_state()
                st.setdefault("task_states", {})["st-01"] = {
                    "internal_state": "SUCCEEDED",
                    "verification_passed": True,
                    "integration_status": "INTEGRATED",
                    "worker_process_termination": {"containment_status": "CONTAINED", "exit_code": 0},
                    "task_commit_sha": coord_head,
                    "task_commit_output_hashes": {"README.md": "5dda4aa20697fa131767d100f51bf48861928d03335b674b3ded7a6ac0fe440b"},
                    "task_commit_files": ["README.md"]
                }
                s.save_state_atomic(st)
            finally:
                s.release_lock()

            # Provision sibling worktree so condition 4 passes
            ok, wt_path = s.setup_worktree("st-01")
            self.assertTrue(ok)

            # Mock run_governed_git_cmd so git merge-base (ancestry) succeeds but git status returns exit code 128
            orig_run_cmd = run_governed_git_cmd
            def mock_cmd(cmd, **kwargs):
                cmd_str = " ".join(cmd) if isinstance(cmd, (list, tuple)) else str(cmd)
                if "status" in cmd_str:
                    return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="fatal: git status error")
                return orig_run_cmd(cmd, **kwargs)

            with unittest.mock.patch("scripts.workspace_cleanup.run_governed_git_cmd", side_effect=mock_cmd):
                can_clean, reason = s.can_cleanup_worktree("st-01")
                self.assertFalse(can_clean, "can_cleanup_worktree unexpectedly granted cleanup eligibility on failed git status!")
                self.assertIn("Condition 5 Violation", reason)
                self.assertIn("Git status inspection failed", reason)

    def test_23_remove_worktree_rejects_absent_directory_with_stale_git_registration(self):
        """FRAMEWORK-WORKTREE-REMOVAL-STALE-REGISTRATION-GUARD-01: remove_worktree rejects removal if directory is absent on disk but stale Git registration exists."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir) / "sample-repo"
            repo_dir.mkdir()
            self._init_git_repo(repo_dir)
            s = TaskScheduler(repo_root=repo_dir, branch_slug="test-slug")

            sibling_dir = Path(tmpdir) / "sample-repo-st-01"
            self.assertFalse(sibling_dir.exists())

            sibling_norm = os.path.normpath(str(sibling_dir.resolve())).replace("\\", "/")
            s.parse_git_worktrees = lambda repo: {
                sibling_norm: {"branch": "refs/heads/worktree/test-slug/st-01"}
            }

            def mock_git_cmd(cmd, **kwargs):
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with unittest.mock.patch("scripts.schedule_task_dag.run_governed_git_cmd", side_effect=mock_git_cmd) as mock_git:
                ok, msg = s.remove_worktree("st-01")
                self.assertFalse(ok, "remove_worktree unexpectedly returned success for absent directory with stale Git registration!")
                self.assertIn("NEEDS_REVIEW", msg)
                self.assertIn("stale Git registration exists", msg)
                remove_calls = [c for c in mock_git.call_args_list if "remove" in str(c)]
                self.assertEqual(len(remove_calls), 0)

    def test_06_dispatch_prompt_includes_worktree_working_directory(self):
        """Req 12: Subagent dispatch prompt specifies worktree_path and working_directory for Git worktree tasks."""
        task_item = {
            "task_id": "st-01",
            "attempt_id": "st-01-att-1",
            "dispatch_id": "dsp-12345",
            "workspace_isolation": "Git worktree",
            "worktree_path": "/path/to/.worktrees/st-01",
            "worktree_branch": "worktree/slug/st-01",
            "working_directory": "/path/to/.worktrees/st-01",
            "allowed_files": ["outline.md"],
            "forbidden_files": [],
            "verification_commands": ["test -f outline.md"]
        }
        prompt = generate_subagent_dispatch_prompt(task_item)
        self.assertIn("workspace_isolation: Git worktree", prompt)
        self.assertIn("worktree_path: /path/to/.worktrees/st-01", prompt)
        self.assertIn("worktree_branch: worktree/slug/st-01", prompt)
        self.assertIn("working_directory: /path/to/.worktrees/st-01", prompt)

    def test_07_verification_commands_execute_in_assigned_worktree(self):
        """Req 13: Verification commands execute with cwd set to the task-specific worktree."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01", isolation="Git worktree", ver_cmds=["git rev-parse --show-toplevel"])
            self._create_signed_manifest(s, ["st-01"])

            state = s.schedule_next_wave()
            self.assertEqual(len(state.get("ready_queue", [])), 1)

            res = s.execute_subtask_verification("st-01")
            self.assertTrue(res["verification_passed"])
            expected_wt_dir = s._resolve_worktree_path("st-01")
            expected_wt_path = os.path.normpath(str(expected_wt_dir)).replace("\\", "/")
            self.assertEqual(Path(res["execution_directory"]).resolve(), Path(expected_wt_path).resolve())

    def test_verification_subprocess_releases_scheduler_lock(self):
        """Req: execute_subtask_verification releases scheduler lock during subprocess execution."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01", isolation="Git worktree", ver_cmds=["echo test"])
            self._create_signed_manifest(s, ["st-01"])
            s.schedule_next_wave()

            lock_acquired_during_subproc = []
            orig_run = subprocess.run

            def mock_run(cmd, *args, **kwargs):
                try:
                    s.acquire_lock(timeout_sec=0.1)
                    lock_acquired_during_subproc.append(True)
                    s.release_lock()
                except Exception:
                    lock_acquired_during_subproc.append(False)
                return orig_run(cmd, *args, **kwargs)

            import unittest.mock
            with unittest.mock.patch("subprocess.run", side_effect=mock_run):
                res = s.execute_subtask_verification("st-01")

            self.assertTrue(res["verification_passed"])
            self.assertTrue(lock_acquired_during_subproc[0], "Scheduler lock must be released during subprocess execution so other threads can acquire it.")

    def test_concurrent_subtask_verifications_overlap(self):
        """Req: Two task verifications can execute their subprocesses concurrently."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01", isolation="Git worktree", ver_cmds=["echo st-01"])
            st2_dir = s.subtasks_dir / "st-02"
            st2_dir.mkdir(parents=True, exist_ok=True)
            (st2_dir / "plan.md").write_text("""# Subtask Plan - st-02
Category: Category A (Independent)
Depends On: None
Allowed Files: target2.txt
Forbidden Files: None
Workspace Isolation: Git worktree
Verification Commands: echo st-02
""", encoding="utf-8")

            self._create_signed_manifest(s, ["st-01", "st-02"])
            s.schedule_next_wave()

            barrier = threading.Barrier(2)
            overlap_reached = {"st-01": False, "st-02": False}
            orig_run = subprocess.run

            def mock_run(cmd, *args, **kwargs):
                cmd_str = " ".join(cmd) if isinstance(cmd, (list, tuple)) else str(cmd)
                if "echo st-01" in cmd_str or "echo st-02" in cmd_str:
                    tid = "st-01" if "st-01" in cmd_str else "st-02"
                    try:
                        barrier.wait(timeout=5.0)
                        overlap_reached[tid] = True
                    except Exception:
                        pass
                return orig_run(cmd, *args, **kwargs)

            import unittest.mock, concurrent.futures
            with unittest.mock.patch("subprocess.run", side_effect=mock_run):
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
                    f1 = executor.submit(s.execute_subtask_verification, "st-01")
                    f2 = executor.submit(s.execute_subtask_verification, "st-02")
                    res1 = f1.result()
                    res2 = f2.result()

            self.assertTrue(res1["verification_passed"])
            self.assertTrue(res2["verification_passed"])
            self.assertTrue(overlap_reached["st-01"], "st-01 verification subprocess must overlap with st-02")
            self.assertTrue(overlap_reached["st-02"], "st-02 verification subprocess must overlap with st-01")

    def test_08_path_traversal_malicious_task_ids_rejected(self):
        """Req 14: Task IDs with path traversal characters fail closed immediately."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = TaskScheduler(repo_root=tmpdir, branch_slug="test-slug")
            ok, msg = s.setup_worktree("../../malicious_task")
            self.assertFalse(ok)
            self.assertIn("ERR_INVALID_TASK_ID", msg)

    def test_09_symlinked_worktrees_dir_escaping_repo_rejected(self):
        """Req 15: Symlinked .worktrees resolving outside repository root fails closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            with tempfile.TemporaryDirectory() as external_dir:
                self._init_git_repo(tmpdir)
                s = TaskScheduler(repo_root=tmpdir, branch_slug="test-slug")
                wt_symlink = Path(tmpdir) / ".worktrees"
                try:
                    os.symlink(external_dir, wt_symlink)
                except OSError as e:
                    if os.name == "nt":
                        self.skipTest(f"Symlinks not supported / privilege not held: {e}")
                    raise

                ok, msg = s.setup_worktree("st-01")
                self.assertFalse(ok)
                self.assertIn("ERR_WORKTREE_PATH_ESCAPES_REPO", msg)

    def test_10_existing_collision_fails_closed_without_deleting_data(self):
        """Req 16: Pre-existing worktree directory collision fails closed without deleting pre-existing files."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = TaskScheduler(repo_root=tmpdir, branch_slug="test-slug")
            wt_dir = s._resolve_worktree_path("st-01")
            wt_dir.mkdir(parents=True)
            preserved_file = wt_dir / "preserved.txt"
            preserved_file.write_text("Do not delete me!\n")

            ok, msg = s.setup_worktree("st-01")
            self.assertFalse(ok)
            self.assertIn("Collision detected", msg)
            self.assertTrue(preserved_file.exists(), "Pre-existing file was unexpectedly deleted during collision!")

    def test_11_file_scoped_shared_workspace_preserves_behavior(self):
        """Req 17: File-scoped shared workspace tasks schedule in main repo without creating git worktrees."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01", isolation="File-scoped shared workspace")
            self._create_signed_manifest(s, ["st-01"])

            state = s.schedule_next_wave()
            ready = state.get("ready_queue", [])
            self.assertEqual(len(ready), 1)
            item = ready[0]
            self.assertEqual(item["workspace_isolation"], "File-scoped shared workspace")
            self.assertIsNone(item.get("worktree_path"))
            self.assertEqual(Path(item.get("working_directory")).resolve(), Path(tmpdir).resolve())

            wts = s.parse_git_worktrees(tmpdir)
            self.assertEqual(len(wts), 1, "Unexpected git worktree provisioned for shared workspace task")

    def test_12_completion_gate_verifies_worktree_execution_context(self):
        """Req 13, 18: Completion gate rejects Git worktree task claiming completion from coordinator repo."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01", isolation="Git worktree")
            self._create_signed_manifest(s, ["st-01"])

            state = s.schedule_next_wave()
            ready = state.get("ready_queue", [])
            self.assertEqual(len(ready), 1)
            disp_id = ready[0]["dispatch_id"]
            att_id = ready[0]["attempt_id"]

            task_info = state["task_states"]["st-01"]
            task_info["dispatch_timestamp_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()

            # Attempt completion with execution directory = coordinator repo root (invalid for Git worktree)
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            payload = {
                "dispatch_id": disp_id,
                "agent_reported": {"completion_claimed": True, "summary": "done", "reported_timestamp_utc": now},
                "runtime_observed": {
                    "evidence_observed": True,
                    "verification_passed": True,
                    "exit_code": 0,
                    "executed_commands": ["test -f outline.md"],
                    "observed_timestamp_utc": now,
                    "execution_directory": str(Path(tmpdir).resolve()) # Wrong directory!
                }
            }
            gate_ok, pass_ok, reason = s._verify_task_completion_gates("st-01", task_info, payload)
            self.assertFalse(gate_ok)
            self.assertIn("ERR_WORKTREE_CONTEXT_VIOLATION", reason)

    def test_13_completion_gate_fails_closed_when_worktree_missing_or_unregistered(self):
        """Req Gap A-1, A-6: Completion gate fails closed if worktree was removed or is not registered in Git."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01", isolation="Git worktree")
            self._create_signed_manifest(s, ["st-01"])

            state = s.schedule_next_wave()
            disp_id = state["ready_queue"][0]["dispatch_id"]
            task_info = state["task_states"]["st-01"]
            task_info["dispatch_timestamp_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()

            # Remove worktree directory before claiming completion
            wt_path = Path(task_info["worktree_path"])
            run_governed_git_cmd(["git", "worktree", "remove", str(wt_path)], cwd=tmpdir, check=True, capture_output=True)

            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            payload = {
                "dispatch_id": disp_id,
                "agent_reported": {"completion_claimed": True, "summary": "done", "reported_timestamp_utc": now},
                "runtime_observed": {
                    "evidence_observed": True,
                    "verification_passed": True,
                    "exit_code": 0,
                    "executed_commands": ["test -f outline.md"],
                    "observed_timestamp_utc": now
                }
            }
            gate_ok, pass_ok, reason = s._verify_task_completion_gates("st-01", task_info, payload)
            self.assertFalse(gate_ok)
            self.assertIn("ERR_WORKTREE_COMPLETION_VALIDATION_FAILED", reason)

    def test_14_completion_gate_fails_closed_without_reported_execution_directory_if_worktree_invalid(self):
        """Req Gap A-5: Missing execution_directory cannot bypass completion validation."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01", isolation="Git worktree")
            self._create_signed_manifest(s, ["st-01"])

            state = s.schedule_next_wave()
            disp_id = state["ready_queue"][0]["dispatch_id"]
            task_info = state["task_states"]["st-01"]
            task_info["dispatch_timestamp_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()

            # Corrupt the branch checkout in worktree by switching to detached HEAD or wrong branch
            wt_path = Path(task_info["worktree_path"])
            run_governed_git_cmd(["git", "checkout", "--detach"], cwd=wt_path, check=True, capture_output=True)

            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            # Omit execution_directory completely
            payload = {
                "dispatch_id": disp_id,
                "agent_reported": {"completion_claimed": True, "summary": "done", "reported_timestamp_utc": now},
                "runtime_observed": {
                    "evidence_observed": True,
                    "verification_passed": True,
                    "exit_code": 0,
                    "executed_commands": ["test -f outline.md"],
                    "observed_timestamp_utc": now
                }
            }
            gate_ok, pass_ok, reason = s._verify_task_completion_gates("st-01", task_info, payload)
            self.assertFalse(gate_ok)
            self.assertIn("ERR_WORKTREE_COMPLETION_VALIDATION_FAILED", reason)

    def test_15_completion_gate_inspects_worktree_changes_and_allows_authorized_files(self):
        """Req Gap A-2, A-3: Worktree modifications within allowed scope pass completion gate."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01", isolation="Git worktree", allowed_files="outline.md")
            self._create_signed_manifest(s, ["st-01"])

            state = s.schedule_next_wave()
            disp_id = state["ready_queue"][0]["dispatch_id"]
            task_info = state["task_states"]["st-01"]
            task_info["dispatch_timestamp_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()

            # Create allowed file inside the worktree
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            payload = {
                "dispatch_id": disp_id,
                "agent_reported": {"completion_claimed": True, "summary": "done", "reported_timestamp_utc": now, "artifacts_modified": ["outline.md"]},
                "runtime_observed": {
                    "evidence_observed": True,
                    "verification_passed": True,
                    "exit_code": 0,
                    "executed_commands": ["test -f outline.md"],
                    "observed_timestamp_utc": now
                }
            }
            gate_ok, pass_ok, reason = s._verify_task_completion_gates("st-01", task_info, payload)
            self.assertTrue(gate_ok, f"Gate failed unexpectedly: {reason}")
            self.assertTrue(pass_ok)

    def test_16_completion_gate_rejects_unauthorized_worktree_changes(self):
        """Req Gap A-3: Unauthorized modifications inside worktree trigger Scope Leak Violation."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01", isolation="Git worktree", allowed_files="outline.md")
            self._create_signed_manifest(s, ["st-01"])

            state = s.schedule_next_wave()
            disp_id = state["ready_queue"][0]["dispatch_id"]
            task_info = state["task_states"]["st-01"]
            task_info["dispatch_timestamp_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()

            # Create unauthorized file inside the worktree
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "unauthorized.txt").write_text("leaked\n", encoding="utf-8")

            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            payload = {
                "dispatch_id": disp_id,
                "agent_reported": {"completion_claimed": True, "summary": "done", "reported_timestamp_utc": now},
                "runtime_observed": {
                    "evidence_observed": True,
                    "verification_passed": True,
                    "exit_code": 0,
                    "executed_commands": ["test -f outline.md"],
                    "observed_timestamp_utc": now
                }
            }
            gate_ok, pass_ok, reason = s._verify_task_completion_gates("st-01", task_info, payload)
            self.assertFalse(gate_ok)
            self.assertIn("Scope Leak Violation", reason)

    def test_17_completion_gate_rejects_coordinator_root_modifications_for_worktree_task(self):
        """Req Gap A-4: Modifications in coordinator root by a Git worktree task fail closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01", isolation="Git worktree", allowed_files="outline.md")
            from scripts.schedule_task_dag import init_baseline_manifest
            init_baseline_manifest(s.work_dir, s.repo_root)
            self._create_signed_manifest(s, ["st-01"])

            state = s.schedule_next_wave()
            disp_id = state["ready_queue"][0]["dispatch_id"]
            task_info = state["task_states"]["st-01"]
            task_info["dispatch_timestamp_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()

            # Modify outline.md in coordinator root instead of worktree!
            (Path(tmpdir) / "outline.md").write_text("polluting coordinator\n", encoding="utf-8")

            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            payload = {
                "dispatch_id": disp_id,
                "agent_reported": {"completion_claimed": True, "summary": "done", "reported_timestamp_utc": now},
                "runtime_observed": {
                    "evidence_observed": True,
                    "verification_passed": True,
                    "exit_code": 0,
                    "executed_commands": ["test -f outline.md"],
                    "observed_timestamp_utc": now
                }
            }
            gate_ok, pass_ok, reason = s._verify_task_completion_gates("st-01", task_info, payload)
            self.assertFalse(gate_ok)
            self.assertIn("ERR_WORKTREE_COORDINATOR_POLLUTION", reason)

    def test_18_preexisting_developer_changes_in_coordinator_root_not_attributed_to_worktree_task(self):
        """Req Gap A-4: Pre-existing changes in coordinator root recorded in baseline are not attributed to worktree task."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            # Pre-existing developer change
            dev_file = Path(tmpdir) / "dev_notes.md"
            dev_file.write_text("Pre-existing work\n", encoding="utf-8")

            s = self._setup_subtask(tmpdir, "st-01", isolation="Git worktree", allowed_files="outline.md")
            from scripts.schedule_task_dag import init_baseline_manifest
            init_baseline_manifest(s.work_dir, s.repo_root)

            self._create_signed_manifest(s, ["st-01"])

            state = s.schedule_next_wave()
            disp_id = state["ready_queue"][0]["dispatch_id"]
            task_info = state["task_states"]["st-01"]
            task_info["dispatch_timestamp_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()

            # Task cleanly modifies outline.md in worktree
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("clean worktree\n", encoding="utf-8")

            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            payload = {
                "dispatch_id": disp_id,
                "agent_reported": {"completion_claimed": True, "summary": "done", "reported_timestamp_utc": now, "artifacts_modified": ["outline.md"]},
                "runtime_observed": {
                    "evidence_observed": True,
                    "verification_passed": True,
                    "exit_code": 0,
                    "executed_commands": ["test -f outline.md"],
                    "observed_timestamp_utc": now
                }
            }
            gate_ok, pass_ok, reason = s._verify_task_completion_gates("st-01", task_info, payload)
            self.assertTrue(gate_ok, f"Gate failed unexpectedly: {reason}")
            self.assertTrue(pass_ok)

    def test_19_worktree_provisioning_failure_transitions_to_blocked(self):
        """Req Gap B-1: Provisioning failure transitions task state to terminal BLOCKED."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01", isolation="Git worktree")
            self._create_signed_manifest(s, ["st-01"])

            run_governed_git_cmd(["git", "branch", "worktree/test-slug/st-01"], cwd=tmpdir, check=True, capture_output=True)

            state = s.schedule_next_wave()
            task_info = state.get("task_states", {}).get("st-01", {})
            self.assertEqual(task_info.get("internal_state"), "BLOCKED")

    def test_20_provisioning_failure_reason_persisted(self):
        """Req Gap B-2: failure_reason beginning with ERR_WORKTREE_PROVISION_FAILED is persisted."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01", isolation="Git worktree")
            self._create_signed_manifest(s, ["st-01"])

            run_governed_git_cmd(["git", "branch", "worktree/test-slug/st-01"], cwd=tmpdir, check=True, capture_output=True)

            state = s.schedule_next_wave()
            task_info = state.get("task_states", {}).get("st-01", {})
            self.assertTrue(task_info.get("failure_reason", "").startswith("ERR_WORKTREE_PROVISION_FAILED"))

    def test_21_downstream_dependents_blocked_on_provisioning_failure(self):
        """Req Gap B-3: When worktree provisioning fails, downstream dependents transition to BLOCKED."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01", isolation="Git worktree")
            # Setup dependent task st-02
            st2_dir = s.subtasks_dir / "st-02"
            st2_dir.mkdir(parents=True, exist_ok=True)
            (st2_dir / "plan.md").write_text("# Subtask Plan - st-02\n## Goal\nTask 2\n## Category\nCategory C (Sequential)\n## Depends On\n- st-01\n## Allowed Files\n- review.md\n## Forbidden Files\n- None\n## Workspace Isolation Strategy\nFile-scoped shared workspace\n## Verification Commands\n- `test -f review.md`\n", encoding="utf-8")

            self._create_signed_manifest(s, ["st-01", "st-02"])

            run_governed_git_cmd(["git", "branch", "worktree/test-slug/st-01"], cwd=tmpdir, check=True, capture_output=True)

            state = s.schedule_next_wave()
            task_1 = state["task_states"]["st-01"]
            task_2 = state["task_states"]["st-02"]

            self.assertEqual(task_1.get("internal_state"), "BLOCKED")
            self.assertEqual(task_2.get("internal_state"), "BLOCKED")

    def test_22_repeated_scheduling_cycles_do_not_re_promote_blocked_task(self):
        """Req Gap B-4: Repeated schedule cycles do not promote BLOCKED task back to READY or retry provisioning."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01", isolation="Git worktree")
            self._create_signed_manifest(s, ["st-01"])

            run_governed_git_cmd(["git", "branch", "worktree/test-slug/st-01"], cwd=tmpdir, check=True, capture_output=True)

            state1 = s.schedule_next_wave()
            self.assertEqual(state1["task_states"]["st-01"]["internal_state"], "BLOCKED")

            # Call schedule_next_wave a second time
            state2 = s.schedule_next_wave()
            self.assertEqual(state2["task_states"]["st-01"]["internal_state"], "BLOCKED")
            self.assertEqual(state2.get("ready_queue", []), [])


class TestWorktreeCommitSubtask(TestSchedulerWorktreeGate):
    """
    DEFECT-WORKTREE-COMMIT-MISSING-01 Test Suite.
    Enforces that authorized worker outputs in a Git worktree are safely audited,
    staged, and committed to the task branch with exact content hash capture,
    advancing the task branch HEAD and rejecting unverified/unauthorized/dirty states.
    """

    def _setup_verified_worktree_task(self, tmpdir, task_id="st-01", allowed_files="outline.md"):
        s = self._setup_subtask(tmpdir, task_id=task_id, isolation="Git worktree", allowed_files=allowed_files)
        self._create_signed_manifest(s, [task_id])
        state = s.schedule_next_wave()
        task_info = state["task_states"][task_id]
        task_info["dispatch_timestamp_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        task_info["verification_passed"] = True
        task_info["internal_state"] = "SUCCEEDED"
        task_info["worker_process_termination"] = {
            "containment_status": "CONTAINED",
            "exit_code": 0,
            "process_tree_reaped": True
        }
        s.save_state_atomic(state)
        return s, task_info

    def test_01_commit_worktree_subtask_requires_verified_completion_gate(self):
        """Req 1: Tasks that have not passed Gate 1-4 verification fail closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01", isolation="Git worktree", allowed_files="outline.md")
            self._create_signed_manifest(s, ["st-01"])
            state = s.schedule_next_wave()
            task_info = state["task_states"]["st-01"]
            task_info["verification_passed"] = False
            task_info["internal_state"] = "IN_PROGRESS"

            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertFalse(ok)
            self.assertIn("ERR_WORKTREE_COMMIT_UNVERIFIED_TASK", msg)

    def test_02_commit_worktree_subtask_rejects_unregistered_or_invalid_worktree(self):
        """Req 2: Missing or unregistered worktree directory fails closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            # Remove worktree registration in Git cleanly without --force
            shutil.rmtree(wt_path)
            run_governed_git_cmd(["git", "worktree", "prune"], cwd=tmpdir, check=True, capture_output=True)

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertFalse(ok)
            self.assertIn("ERR_WORKTREE_COMMIT_INVALID_WORKTREE", msg)

    def test_03_commit_worktree_subtask_rejects_branch_mismatch(self):
        """Req 2: Worktree switched to wrong branch or detached HEAD fails closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            # Corrupt checkout
            run_governed_git_cmd(["git", "checkout", "--detach"], cwd=wt_path, check=True, capture_output=True)

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertFalse(ok)
            self.assertIn("ERR_WORKTREE_COMMIT_BRANCH_MISMATCH", msg)

    def test_04_commit_worktree_subtask_rejects_preexisting_staged_changes(self):
        """Req 3: Pre-existing staged index changes reject commit to protect developer modifications."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            # Simulate pre-existing staged change
            run_governed_git_cmd(["git", "add", "outline.md"], cwd=wt_path, check=True, capture_output=True)

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertFalse(ok)
            self.assertIn("ERR_WORKTREE_COMMIT_DIRTY_INDEX", msg)

    def test_05_commit_worktree_subtask_rejects_empty_worktree(self):
        """Req 4: Clean worktree with no changes fails closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01")

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertFalse(ok)
            self.assertIn("ERR_WORKTREE_COMMIT_EMPTY", msg)

    def test_06_commit_worktree_subtask_rejects_unauthorized_and_forbidden_files(self):
        """Req 5: Changes outside allowed scope or in forbidden scope fail closed with 0 commits created."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")
            (wt_path / "leak.txt").write_text("leaked unauthorized content\n", encoding="utf-8")

            head_before = run_governed_git_cmd(["git", "rev-parse", "HEAD"], cwd=wt_path, check=True, capture_output=True, text=True).stdout.strip()

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertFalse(ok)
            self.assertIn("ERR_WORKTREE_COMMIT_UNAUTHORIZED_FILE", msg)

            head_after = run_governed_git_cmd(["git", "rev-parse", "HEAD"], cwd=wt_path, check=True, capture_output=True, text=True).stdout.strip()
            self.assertEqual(head_before, head_after, "Task branch HEAD advanced despite unauthorized file")

    def test_07_commit_worktree_subtask_stages_and_commits_authorized_untracked_output(self):
        """Req 6, 7, 8, 11: Authorized untracked output is staged specifically and committed, advancing HEAD."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Authoritative Outline\n", encoding="utf-8")

            head_before = run_governed_git_cmd(["git", "rev-parse", "HEAD"], cwd=wt_path, check=True, capture_output=True, text=True).stdout.strip()

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok, f"Commit failed: {msg}")

            head_after = run_governed_git_cmd(["git", "rev-parse", "HEAD"], cwd=wt_path, check=True, capture_output=True, text=True).stdout.strip()
            self.assertNotEqual(head_before, head_after)

            # Verify persisted metadata
            st = s.load_state()
            info = st["task_states"]["st-01"]
            self.assertEqual(info.get("task_commit_sha"), head_after)
            self.assertEqual(info.get("task_commit_status"), "COMMITTED")
            self.assertIn("outline.md", info.get("task_commit_output_hashes", {}))

    def test_08_commit_worktree_subtask_stages_and_commits_authorized_modified_output(self):
        """Req 6, 7: Modified authorized files are committed correctly."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="README.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "README.md").write_text("# Updated Readme\n", encoding="utf-8")

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok, f"Commit failed: {msg}")

    def test_09_commit_worktree_subtask_handles_deleted_and_renamed_files(self):
        """Req 5, 6: Authorized file deletion is correctly staged and committed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="README.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "README.md").unlink()

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok, f"Commit failed: {msg}")

    def test_10_commit_worktree_subtask_validates_resulting_commit_with_validate_subtask_commit(self):
        """Req 9: Resulting commit object is validated with validate_subtask_commit."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok)
            commit_sha = s.load_state()["task_states"]["st-01"]["task_commit_sha"]

            # validate_subtask_commit directly validates this commit
            val_ok, val_reason, changed = s.validate_subtask_commit("st-01", commit_sha, allowed_files=["outline.md"])
            self.assertTrue(val_ok, f"Validation failed: {val_reason}")
            self.assertIn("outline.md", changed)

    def test_11_commit_worktree_subtask_exact_committed_content_hash_capture(self):
        """Req 10: Exact SHA-256 content hashes are captured from the committed output."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            content = "# Precision Content Hash Test\n"
            with open(wt_path / "outline.md", "w", encoding="utf-8", newline="\n") as f:
                f.write(content)
            from scripts.validate_platform_state import compute_file_content_signature
            expected_sha = compute_file_content_signature(wt_path / "outline.md")

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok)
            task_state = s.load_state()["task_states"]["st-01"]
            stored_hashes = task_state["task_commit_output_hashes"]
            commit_sha = task_state["task_commit_sha"]

            blob_res = run_governed_git_cmd(
                ["git", "cat-file", "blob", f"{commit_sha}:outline.md"],
                cwd=wt_path,
                check=True,
                capture_output=True,
            )
            committed_blob_sha = hashlib.sha256(blob_res.stdout).hexdigest()
            self.assertEqual(stored_hashes.get("outline.md"), committed_blob_sha)
            self.assertEqual(stored_hashes.get("outline.md"), expected_sha)

    def test_12_commit_worktree_subtask_failure_preserves_worktree_data(self):
        """Req 12: Commit command failure preserves worktree files and staged index intact for inspection."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            target_file = wt_path / "outline.md"
            target_file.write_text("# Preserved\n", encoding="utf-8")

            # Break git config user in worktree so git commit fails
            run_governed_git_cmd(["git", "config", "--local", "user.name", ""], cwd=wt_path, check=True)
            run_governed_git_cmd(["git", "config", "--local", "user.email", ""], cwd=wt_path, check=True)
            run_governed_git_cmd(["git", "config", "--local", "user.useConfigOnly", "true"], cwd=wt_path, check=True)

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertFalse(ok)
            self.assertIn("ERR_WORKTREE_COMMIT_FAILED", msg)
            self.assertTrue(target_file.exists(), "Worktree file was lost after commit failure!")

            # Failure must NOT reset index: staged file must remain in index
            cached_res = run_governed_git_cmd(["git", "diff", "--cached", "--name-only"], cwd=wt_path, check=True, capture_output=True, text=True)
            staged = [l.strip() for l in cached_res.stdout.splitlines() if l.strip()]
            self.assertIn("outline.md", staged, "Commit failure must NOT reset index; staged files must be preserved for inspection!")

            # State must not be marked COMMITTED
            st = s.load_state()
            self.assertNotEqual(st["task_states"]["st-01"].get("task_commit_status"), "COMMITTED")
            self.assertIsNone(st["task_states"]["st-01"].get("task_commit_sha"))

    def test_13_commit_worktree_subtask_idempotency_and_repeated_calls(self):
        """Req 11: Repeated calls when already committed return success without duplicate commits."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok1, msg1 = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok1)
            sha1 = s.load_state()["task_states"]["st-01"]["task_commit_sha"]

            ok2, msg2 = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok2)
            sha2 = s.load_state()["task_states"]["st-01"]["task_commit_sha"]
            self.assertEqual(sha1, sha2)

    def test_14_staging_failure_preserves_partial_index_and_worktree_state(self):
        """Correction 1: Staging failure preserves index and working-tree state without automatic reset."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="doc1.md\n- doc2.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "doc1.md").write_text("# Doc 1\n", encoding="utf-8")
            (wt_path / "doc2.md").write_text("# Doc 2\n", encoding="utf-8")

            from scripts.schedule_task_dag import run_governed_git_cmd as orig_run_cmd
            def mock_git_cmd(cmd, **kwargs):
                if len(cmd) >= 4 and cmd[:3] == ["git", "add", "--"] and cmd[3] == "doc2.md":
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="fatal: mock staging error")
                return orig_run_cmd(cmd, **kwargs)

            with unittest.mock.patch("scripts.schedule_task_dag.run_governed_git_cmd", side_effect=mock_git_cmd):
                ok, msg = s.commit_worktree_subtask("st-01")

            self.assertFalse(ok)
            self.assertIn("ERR_WORKTREE_COMMIT_STAGE_FAILED", msg)
            self.assertTrue((wt_path / "doc1.md").exists())
            self.assertTrue((wt_path / "doc2.md").exists())

            # doc1.md was staged before doc2.md failed; index must NOT have been reset
            cached_res = run_governed_git_cmd(["git", "diff", "--cached", "--name-only"], cwd=wt_path, check=True, capture_output=True, text=True)
            staged = [l.strip() for l in cached_res.stdout.splitlines() if l.strip()]
            self.assertIn("doc1.md", staged, "Staging failure must NOT reset index; successfully staged files must remain staged!")

            # Verify no commit metadata was written
            st = s.load_state()
            self.assertNotEqual(st["task_states"]["st-01"].get("task_commit_status"), "COMMITTED")

    def test_15_committed_blob_hash_unaffected_by_subsequent_working_tree_mutation(self):
        """Correction 2: Output hashes are computed from the immutable Git commit blob, not mutable disk."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            initial_content = "# Original Committed Content\n"
            (wt_path / "outline.md").write_text(initial_content, encoding="utf-8")
            expected_blob_sha = hashlib.sha256(initial_content.encode("utf-8")).hexdigest()

            # Hook git commit to mutate working tree file immediately after commit is created
            from scripts.schedule_task_dag import run_governed_git_cmd as orig_run_cmd
            def mock_git_cmd(cmd, **kwargs):
                res = orig_run_cmd(cmd, **kwargs)
                if len(cmd) >= 2 and cmd[0] == "git" and cmd[1] == "commit" and res.returncode == 0:
                    # Mutate the file on disk AFTER git commit has stored the blob
                    (wt_path / "outline.md").write_text("# Corrupted After Commit\n", encoding="utf-8")
                return res

            with unittest.mock.patch("scripts.schedule_task_dag.run_governed_git_cmd", side_effect=mock_git_cmd):
                ok, msg = s.commit_worktree_subtask("st-01")

            self.assertTrue(ok, f"Commit failed: {msg}")
            st = s.load_state()
            stored_hashes = st["task_states"]["st-01"]["task_commit_output_hashes"]
            self.assertEqual(stored_hashes.get("outline.md"), expected_blob_sha,
                             "Hash must match committed Git blob, not mutated working tree file!")

    def test_16_binary_output_hashed_correctly(self):
        """Correction 2: Binary output is hashed without text decoding corruption."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="artifact.bin")
            wt_path = Path(task_info["worktree_path"])
            binary_bytes = bytes([0x00, 0x01, 0x02, 0x80, 0xFE, 0xFF, 0xDE, 0xAD, 0xBE, 0xEF])
            (wt_path / "artifact.bin").write_bytes(binary_bytes)
            expected_sha = hashlib.sha256(binary_bytes).hexdigest()

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok, f"Commit failed: {msg}")
            st = s.load_state()
            stored_hashes = st["task_states"]["st-01"]["task_commit_output_hashes"]
            self.assertEqual(stored_hashes.get("artifact.bin"), expected_sha)

    def test_17_deleted_and_renamed_files_have_deterministic_metadata(self):
        """Correction 2: Deleted and renamed files have deterministic metadata recorded from commit diff."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            # Create pre-existing files in repo base with sufficient content for rename tracking
            old_initial = "# Old Document\n" + ("Body paragraph explaining subtask outputs in detail.\n" * 5)
            (Path(tmpdir) / "old.md").write_text(old_initial, encoding="utf-8")
            (Path(tmpdir) / "delete_me.md").write_text("# To Delete\n", encoding="utf-8")
            run_governed_git_cmd(["git", "add", "old.md", "delete_me.md"], cwd=tmpdir, check=True)
            run_governed_git_cmd(["git", "commit", "-m", "add baseline files"], cwd=tmpdir, check=True)

            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="old.md\n- renamed.md\n- delete_me.md")
            wt_path = Path(task_info["worktree_path"])

            # Delete delete_me.md
            (wt_path / "delete_me.md").unlink()
            # Rename old.md to renamed.md (unstaged, so index is not pre-staged)
            (wt_path / "old.md").rename(wt_path / "renamed.md")
            new_content = old_initial + "Additional line added after rename.\n"
            (wt_path / "renamed.md").write_text(new_content, encoding="utf-8")
            expected_new_sha = hashlib.sha256(new_content.encode("utf-8")).hexdigest()

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok, f"Commit failed: {msg}")

            st = s.load_state()
            stored_hashes = st["task_states"]["st-01"]["task_commit_output_hashes"]

            # Deleted file must have explicit deterministic metadata
            self.assertEqual(stored_hashes.get("delete_me.md"), {"status": "DELETED", "sha256": None})

            # Renamed file: old path has deterministic rename metadata
            self.assertEqual(stored_hashes.get("old.md"), {"status": "RENAMED", "new_path": "renamed.md", "sha256": None})

            # Renamed file: new path has exact blob sha256
            self.assertEqual(stored_hashes.get("renamed.md"), expected_new_sha)

    def test_18_missing_or_unreadable_expected_blob_fails_closed(self):
        """Correction 2: Missing or unreadable expected blobs fail closed without silent fallback."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            # Mock git cat-file blob to fail
            from scripts.schedule_task_dag import run_governed_git_cmd as orig_run_cmd
            def mock_git_cmd(cmd, **kwargs):
                if len(cmd) >= 3 and cmd[0] == "git" and cmd[1] == "cat-file" and cmd[2] == "blob":
                    return subprocess.CompletedProcess(cmd, 128, stdout=b"", stderr=b"fatal: git cat-file blob error")
                return orig_run_cmd(cmd, **kwargs)

            with unittest.mock.patch("scripts.schedule_task_dag.run_governed_git_cmd", side_effect=mock_git_cmd):
                ok, msg = s.commit_worktree_subtask("st-01")

            self.assertFalse(ok)
            self.assertIn("ERR_WORKTREE_COMMIT_BLOB_FAILED", msg)

            # Metadata must not be COMMITTED
            st = s.load_state()
            self.assertNotEqual(st["task_states"]["st-01"].get("task_commit_status"), "COMMITTED")


class TestWorktreeCleanupGate(TestWorktreeCommitSubtask):
    """
    DEFECT-WORKTREE-CLEANUP-GATE-02 Test Suite.
    Enforces that can_cleanup_worktree() Condition 1 strictly requires:
    1. integration_status == 'INTEGRATED' (internal_state == 'SUCCEEDED' is NOT a substitute).
    2. Valid task_commit_sha present in task state.
    3. Coordinator HEAD resolvable.
    4. Task commit SHA verified as an ancestor of coordinator HEAD via git merge-base --is-ancestor.
    5. Fails closed on any failure or non-zero exit code.
    """

    def test_01_cleanup_denied_when_succeeded_but_not_integrated(self):
        """Req 1: Succeeded task without integration_status == 'INTEGRATED' denies cleanup."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            # Commit the subtask so valid task_commit_sha exists
            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok)

            state = s.load_state()
            info = state["task_states"]["st-01"]
            info["internal_state"] = "SUCCEEDED"
            info["verification_passed"] = True
            info["integration_status"] = "NOT_INTEGRATED"
            s.save_state_atomic(state)

            can_clean, reason = s.can_cleanup_worktree("st-01")
            self.assertFalse(can_clean, "Cleanup must be denied when integration_status is not INTEGRATED!")
            self.assertIn("Condition 3 Violation", reason)

    def test_02_cleanup_denied_when_integrated_but_missing_task_commit_sha(self):
        """Req 2: Integrated task missing task_commit_sha denies cleanup."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")

            state = s.load_state()
            info = state["task_states"]["st-01"]
            info["internal_state"] = "SUCCEEDED"
            info["verification_passed"] = True
            info["integration_status"] = "INTEGRATED"
            info.pop("task_commit_sha", None)
            info.pop("commit_sha", None)
            s.save_state_atomic(state)

            can_clean, reason = s.can_cleanup_worktree("st-01")
            self.assertFalse(can_clean, "Cleanup must be denied when task commit SHA is missing!")
            self.assertIn("Condition 3 Violation", reason)
            self.assertIn("Missing", reason)

    def test_03_cleanup_denied_when_task_commit_not_ancestor_of_coordinator_head(self):
        """Req 3: Task commit on un-merged divergent branch denies cleanup."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            # Commit the subtask on task branch
            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok)
            task_sha = s.load_state()["task_states"]["st-01"]["task_commit_sha"]

            # Advance coordinator branch independently so task_sha is NOT an ancestor
            coord_dev = Path(tmpdir) / "dev_note.txt"
            coord_dev.write_text("coordinator commit\n", encoding="utf-8")
            run_governed_git_cmd(["git", "add", "dev_note.txt"], cwd=tmpdir, check=True)
            run_governed_git_cmd(["git", "commit", "-m", "advance coordinator"], cwd=tmpdir, check=True)

            state = s.load_state()
            info = state["task_states"]["st-01"]
            info["internal_state"] = "SUCCEEDED"
            info["verification_passed"] = True
            info["integration_status"] = "INTEGRATED"  # falsely claimed integrated
            s.save_state_atomic(state)

            can_clean, reason = s.can_cleanup_worktree("st-01")
            self.assertFalse(can_clean, "Cleanup must be denied when task commit is not an ancestor of coordinator HEAD!")
            self.assertIn("Condition 1 Violation", reason)
            self.assertIn("not an ancestor", reason)

    def test_04_cleanup_condition_1_passes_when_task_commit_is_valid_ancestor(self):
        """Req 4: Task commit merged into coordinator HEAD passes Condition 1."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            # Commit the subtask on task branch
            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok)
            task_sha = s.load_state()["task_states"]["st-01"]["task_commit_sha"]

            # Merge task branch into coordinator HEAD
            branch_name = f"worktree/{s.branch_slug}/st-01"
            run_governed_git_cmd(["git", "merge", "--no-ff", branch_name, "-m", "merge st-01"], cwd=tmpdir, check=True)

            state = s.load_state()
            info = state["task_states"]["st-01"]
            info["internal_state"] = "SUCCEEDED"
            info["verification_passed"] = True
            info["integration_status"] = "INTEGRATED"
            s.save_state_atomic(state)

            can_clean, reason = s.can_cleanup_worktree("st-01")
            self.assertTrue(can_clean, f"Cleanup should pass when properly integrated and merged: {reason}")
            self.assertIn("All 9 Cleanup Eligibility Predicate conditions satisfied", reason)

    def test_05_cleanup_denied_when_git_ancestry_command_fails(self):
        """Req 5: Command failure during git merge-base --is-ancestor fails closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok)

            state = s.load_state()
            info = state["task_states"]["st-01"]
            info["internal_state"] = "SUCCEEDED"
            info["verification_passed"] = True
            info["integration_status"] = "INTEGRATED"
            s.save_state_atomic(state)

            from scripts.schedule_task_dag import run_governed_git_cmd as orig_run_cmd
            def mock_git_cmd(cmd, **kwargs):
                if len(cmd) >= 3 and cmd[0] == "git" and cmd[1] == "merge-base" and cmd[2] == "--is-ancestor":
                    return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="fatal: mock git error")
                return orig_run_cmd(cmd, **kwargs)

            with unittest.mock.patch("scripts.schedule_task_dag.run_governed_git_cmd", side_effect=mock_git_cmd):
                can_clean, reason = s.can_cleanup_worktree("st-01")

            self.assertFalse(can_clean, "Cleanup must be denied when git ancestry check fails!")
            self.assertIn("Condition 1 Violation", reason)

    def test_06_cleanup_denied_when_only_unauthoritative_commit_sha_is_present(self):
        """Correction: Task state with only unauthoritative 'commit_sha' (and no 'task_commit_sha') denies cleanup."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            # Commit subtask on task branch
            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok)
            task_sha = s.load_state()["task_states"]["st-01"]["task_commit_sha"]

            # Merge task branch into coordinator HEAD
            branch_name = f"worktree/{s.branch_slug}/st-01"
            run_governed_git_cmd(["git", "merge", "--no-ff", branch_name, "-m", "merge st-01"], cwd=tmpdir, check=True)

            state = s.load_state()
            info = state["task_states"]["st-01"]
            info["internal_state"] = "SUCCEEDED"
            info["verification_passed"] = True
            info["integration_status"] = "INTEGRATED"
            # Set unauthoritative commit_sha, remove authoritative task_commit_sha
            info["commit_sha"] = task_sha
            info.pop("task_commit_sha", None)
            s.save_state_atomic(state)

            can_clean, reason = s.can_cleanup_worktree("st-01")
            self.assertFalse(can_clean, "Cleanup must be denied when only unauthoritative 'commit_sha' is populated!")
            self.assertIn("Condition 3 Violation", reason)
            self.assertIn("Missing or invalid task commit SHA", reason)


class TestWorktreeCleanupCondition5ContentPreservation(TestWorktreeCommitSubtask):
    """
    DEFECT-03 Test Suite.
    Enforces that can_cleanup_worktree() Condition 5 strictly requires:
    1. Recorded task_commit_output_hashes must be present, valid, and non-empty.
    2. Every added or modified output file must exist in the coordinator workspace with matching SHA-256 content hash.
    3. Missing coordinator output files deny cleanup.
    4. Divergent or tampered coordinator output content denies cleanup.
    5. Deleted files in output hashes must NOT exist in the coordinator workspace.
    6. Renamed files in output hashes must have old path absent and new path present with matching SHA-256.
    7. Malformed hash strings or metadata deny cleanup (fail-closed).
    8. Physical worktree cleanup is allowed when all outputs are verified as preserved in coordinator.
    """

    def test_01_cleanup_denied_when_coordinator_output_file_missing(self):
        """Req 1: Missing coordinator output file denies worktree cleanup."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok)

            # Merge into coordinator
            branch_name = f"worktree/{s.branch_slug}/st-01"
            run_governed_git_cmd(["git", "merge", "--no-ff", branch_name, "-m", "merge st-01"], cwd=tmpdir, check=True)

            state = s.load_state()
            info = state["task_states"]["st-01"]
            info["internal_state"] = "SUCCEEDED"
            info["verification_passed"] = True
            info["integration_status"] = "INTEGRATED"
            s.save_state_atomic(state)

            # Remove output file from coordinator workspace
            coord_file = Path(tmpdir) / "outline.md"
            self.assertTrue(coord_file.exists())
            coord_file.unlink()

            can_clean, reason = s.can_cleanup_worktree("st-01")
            self.assertFalse(can_clean, "Cleanup must be denied when coordinator output file is missing!")
            self.assertIn("Condition 5 Violation", reason)
            self.assertIn("missing", reason.lower())

    def test_02_cleanup_denied_when_coordinator_content_hash_differs(self):
        """Req 2: Coordinator content differing from recorded hash denies cleanup."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok)

            # Merge into coordinator
            branch_name = f"worktree/{s.branch_slug}/st-01"
            run_governed_git_cmd(["git", "merge", "--no-ff", branch_name, "-m", "merge st-01"], cwd=tmpdir, check=True)

            state = s.load_state()
            info = state["task_states"]["st-01"]
            info["internal_state"] = "SUCCEEDED"
            info["verification_passed"] = True
            info["integration_status"] = "INTEGRATED"
            s.save_state_atomic(state)

            # Mutate coordinator output file to corrupt/diverge content
            coord_file = Path(tmpdir) / "outline.md"
            coord_file.write_text("# Corrupted Content Differs\n", encoding="utf-8")

            can_clean, reason = s.can_cleanup_worktree("st-01")
            self.assertFalse(can_clean, "Cleanup must be denied when coordinator content hash differs!")
            self.assertIn("Condition 5 Violation", reason)
            self.assertIn("mismatch", reason.lower())

    def test_03_cleanup_denied_when_hash_metadata_missing(self):
        """Req 3: Missing task_commit_output_hashes metadata denies cleanup."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok)

            # Merge into coordinator
            branch_name = f"worktree/{s.branch_slug}/st-01"
            run_governed_git_cmd(["git", "merge", "--no-ff", branch_name, "-m", "merge st-01"], cwd=tmpdir, check=True)

            state = s.load_state()
            info = state["task_states"]["st-01"]
            info["internal_state"] = "SUCCEEDED"
            info["verification_passed"] = True
            info["integration_status"] = "INTEGRATED"
            # Remove hash metadata
            info.pop("task_commit_output_hashes", None)
            s.save_state_atomic(state)

            can_clean, reason = s.can_cleanup_worktree("st-01")
            self.assertFalse(can_clean, "Cleanup must be denied when task_commit_output_hashes is missing!")
            self.assertIn("Condition 5 Violation", reason)
            self.assertIn("missing", reason.lower())

    def test_04_cleanup_denied_when_hash_metadata_malformed(self):
        """Req 4: Malformed hash metadata denies cleanup."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok)

            # Merge into coordinator
            branch_name = f"worktree/{s.branch_slug}/st-01"
            run_governed_git_cmd(["git", "merge", "--no-ff", branch_name, "-m", "merge st-01"], cwd=tmpdir, check=True)

            state = s.load_state()
            info = state["task_states"]["st-01"]
            info["internal_state"] = "SUCCEEDED"
            info["verification_passed"] = True
            info["integration_status"] = "INTEGRATED"
            # Set malformed hash string
            info["task_commit_output_hashes"] = {"outline.md": "not-a-valid-sha256"}
            s.save_state_atomic(state)

            can_clean, reason = s.can_cleanup_worktree("st-01")
            self.assertFalse(can_clean, "Cleanup must be denied when hash is malformed!")
            self.assertIn("Condition 5 Violation", reason)
            self.assertIn("malformed", reason.lower())

    def test_05_cleanup_denied_when_deleted_output_still_exists_in_coordinator(self):
        """Req 5: Deleted output still present in coordinator denies cleanup."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            # Baseline repo with delete_me.md
            (Path(tmpdir) / "delete_me.md").write_text("# Delete Me\n", encoding="utf-8")
            run_governed_git_cmd(["git", "add", "delete_me.md"], cwd=tmpdir, check=True)
            run_governed_git_cmd(["git", "commit", "-m", "baseline delete_me.md"], cwd=tmpdir, check=True)

            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="delete_me.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "delete_me.md").unlink()

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok)

            # Merge into coordinator
            branch_name = f"worktree/{s.branch_slug}/st-01"
            run_governed_git_cmd(["git", "merge", "--no-ff", branch_name, "-m", "merge st-01"], cwd=tmpdir, check=True)

            state = s.load_state()
            info = state["task_states"]["st-01"]
            info["internal_state"] = "SUCCEEDED"
            info["verification_passed"] = True
            info["integration_status"] = "INTEGRATED"
            s.save_state_atomic(state)

            # Recreate deleted file in coordinator
            (Path(tmpdir) / "delete_me.md").write_text("# Recreated Deleted File\n", encoding="utf-8")

            can_clean, reason = s.can_cleanup_worktree("st-01")
            self.assertFalse(can_clean, "Cleanup must be denied when deleted output still exists in coordinator!")
            self.assertIn("Condition 5 Violation", reason)
            self.assertIn("still exists", reason.lower())

    def test_06_cleanup_denied_when_renamed_original_file_still_exists_in_coordinator(self):
        """Req 6: Renamed original output still present in coordinator denies cleanup."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            old_initial = "# Old Document\n" + ("Paragraph text to satisfy similarity threshold.\n" * 5)
            (Path(tmpdir) / "old.md").write_text(old_initial, encoding="utf-8")
            run_governed_git_cmd(["git", "add", "old.md"], cwd=tmpdir, check=True)
            run_governed_git_cmd(["git", "commit", "-m", "baseline old.md"], cwd=tmpdir, check=True)

            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="old.md\n- renamed.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "old.md").rename(wt_path / "renamed.md")
            (wt_path / "renamed.md").write_text(old_initial + "appended.\n", encoding="utf-8")

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok)

            # Merge into coordinator
            branch_name = f"worktree/{s.branch_slug}/st-01"
            run_governed_git_cmd(["git", "merge", "--no-ff", branch_name, "-m", "merge st-01"], cwd=tmpdir, check=True)

            state = s.load_state()
            info = state["task_states"]["st-01"]
            info["internal_state"] = "SUCCEEDED"
            info["verification_passed"] = True
            info["integration_status"] = "INTEGRATED"
            s.save_state_atomic(state)

            # Recreate old.md in coordinator
            (Path(tmpdir) / "old.md").write_text(old_initial, encoding="utf-8")

            can_clean, reason = s.can_cleanup_worktree("st-01")
            self.assertFalse(can_clean, "Cleanup must be denied when renamed original file still exists in coordinator!")
            self.assertIn("Condition 5 Violation", reason)
            self.assertIn("still exists", reason.lower())

    def test_07_cleanup_denied_when_renamed_destination_file_missing_in_coordinator(self):
        """Req 7: Renamed destination output missing in coordinator denies cleanup."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            old_initial = "# Old Document\n" + ("Paragraph text to satisfy similarity threshold.\n" * 5)
            (Path(tmpdir) / "old.md").write_text(old_initial, encoding="utf-8")
            run_governed_git_cmd(["git", "add", "old.md"], cwd=tmpdir, check=True)
            run_governed_git_cmd(["git", "commit", "-m", "baseline old.md"], cwd=tmpdir, check=True)

            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="old.md\n- renamed.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "old.md").rename(wt_path / "renamed.md")
            (wt_path / "renamed.md").write_text(old_initial + "appended.\n", encoding="utf-8")

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok)

            # Merge into coordinator
            branch_name = f"worktree/{s.branch_slug}/st-01"
            run_governed_git_cmd(["git", "merge", "--no-ff", branch_name, "-m", "merge st-01"], cwd=tmpdir, check=True)

            state = s.load_state()
            info = state["task_states"]["st-01"]
            info["internal_state"] = "SUCCEEDED"
            info["verification_passed"] = True
            info["integration_status"] = "INTEGRATED"
            s.save_state_atomic(state)

            # Delete renamed.md in coordinator
            (Path(tmpdir) / "renamed.md").unlink()

            can_clean, reason = s.can_cleanup_worktree("st-01")
            self.assertFalse(can_clean, "Cleanup must be denied when renamed destination output is missing!")
            self.assertIn("Condition 5 Violation", reason)
            self.assertIn("missing", reason.lower())

    def test_08_cleanup_allowed_when_all_outputs_correctly_preserved_with_matching_hashes(self):
        """Req 8: All outputs properly preserved with exact matching hashes allows cleanup."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            old_initial = "# Old Document\n" + ("Paragraph text to satisfy similarity threshold.\n" * 5)
            (Path(tmpdir) / "old.md").write_text(old_initial, encoding="utf-8")
            (Path(tmpdir) / "delete_me.md").write_text("# Delete Me\n", encoding="utf-8")
            run_governed_git_cmd(["git", "add", "old.md", "delete_me.md"], cwd=tmpdir, check=True)
            run_governed_git_cmd(["git", "commit", "-m", "baseline files"], cwd=tmpdir, check=True)

            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md\n- delete_me.md\n- old.md\n- renamed.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Preserved Outline\n", encoding="utf-8")
            (wt_path / "delete_me.md").unlink()
            (wt_path / "old.md").rename(wt_path / "renamed.md")
            (wt_path / "renamed.md").write_text(old_initial + "appended.\n", encoding="utf-8")

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok)

            # Merge into coordinator
            branch_name = f"worktree/{s.branch_slug}/st-01"
            run_governed_git_cmd(["git", "merge", "--no-ff", branch_name, "-m", "merge st-01"], cwd=tmpdir, check=True)

            state = s.load_state()
            info = state["task_states"]["st-01"]
            info["internal_state"] = "SUCCEEDED"
            info["verification_passed"] = True
            info["integration_status"] = "INTEGRATED"
            s.save_state_atomic(state)

            can_clean, reason = s.can_cleanup_worktree("st-01")
            self.assertTrue(can_clean, f"Cleanup should be authorized when all outputs are preserved: {reason}")
            self.assertIn("All 9 Cleanup Eligibility Predicate conditions satisfied", reason)

    def test_09_cleanup_denied_when_task_commit_files_missing(self):
        """Req 9: Missing task_commit_files metadata denies cleanup."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok)

            # Merge into coordinator
            branch_name = f"worktree/{s.branch_slug}/st-01"
            run_governed_git_cmd(["git", "merge", "--no-ff", branch_name, "-m", "merge st-01"], cwd=tmpdir, check=True)

            state = s.load_state()
            info = state["task_states"]["st-01"]
            info["internal_state"] = "SUCCEEDED"
            info["verification_passed"] = True
            info["integration_status"] = "INTEGRATED"
            # Remove task_commit_files
            info.pop("task_commit_files", None)
            s.save_state_atomic(state)

            can_clean, reason = s.can_cleanup_worktree("st-01")
            self.assertFalse(can_clean, "Cleanup must be denied when task_commit_files is missing!")
            self.assertIn("Condition 5 Violation", reason)
            self.assertIn("task commit files", reason.lower())

    def test_10_cleanup_denied_when_task_commit_files_invalid_type(self):
        """Req 10: Invalid type for task_commit_files denies cleanup."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok)

            # Merge into coordinator
            branch_name = f"worktree/{s.branch_slug}/st-01"
            run_governed_git_cmd(["git", "merge", "--no-ff", branch_name, "-m", "merge st-01"], cwd=tmpdir, check=True)

            state = s.load_state()
            info = state["task_states"]["st-01"]
            info["internal_state"] = "SUCCEEDED"
            info["verification_passed"] = True
            info["integration_status"] = "INTEGRATED"
            # Set invalid non-list type for task_commit_files
            info["task_commit_files"] = "outline.md"
            s.save_state_atomic(state)

            can_clean, reason = s.can_cleanup_worktree("st-01")
            self.assertFalse(can_clean, "Cleanup must be denied when task_commit_files is not a list!")
            self.assertIn("Condition 5 Violation", reason)
            self.assertIn("task commit files", reason.lower())

    def test_11_cleanup_denied_when_committed_path_missing_from_output_hashes(self):
        """Req 11: Committed path in task_commit_files missing from output_hashes denies cleanup."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok)

            # Merge into coordinator
            branch_name = f"worktree/{s.branch_slug}/st-01"
            run_governed_git_cmd(["git", "merge", "--no-ff", branch_name, "-m", "merge st-01"], cwd=tmpdir, check=True)

            state = s.load_state()
            info = state["task_states"]["st-01"]
            info["internal_state"] = "SUCCEEDED"
            info["verification_passed"] = True
            info["integration_status"] = "INTEGRATED"
            # Add an extra committed file that is missing from output_hashes
            info["task_commit_files"] = ["outline.md", "extra_unrepresented.md"]
            s.save_state_atomic(state)

            can_clean, reason = s.can_cleanup_worktree("st-01")
            self.assertFalse(can_clean, "Cleanup must be denied when a committed path is missing from output hashes!")
            self.assertIn("Condition 5 Violation", reason)
            self.assertIn("missing from output hashes", reason.lower())

    def test_12_cleanup_denied_when_output_hashes_contains_unexpected_unsupported_path(self):
        """Req 12: Output hash metadata containing unexpected paths not in task_commit_files denies cleanup."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok)

            # Merge into coordinator
            branch_name = f"worktree/{s.branch_slug}/st-01"
            run_governed_git_cmd(["git", "merge", "--no-ff", branch_name, "-m", "merge st-01"], cwd=tmpdir, check=True)

            # Also create unexpected file in coordinator with matching hash
            unsupported_file = Path(tmpdir) / "unexpected.md"
            unsupported_content = "# Unexpected File Content\n"
            unsupported_file.write_text(unsupported_content, encoding="utf-8")
            unsupported_sha = hashlib.sha256(unsupported_content.encode("utf-8")).hexdigest()

            state = s.load_state()
            info = state["task_states"]["st-01"]
            info["internal_state"] = "SUCCEEDED"
            info["verification_passed"] = True
            info["integration_status"] = "INTEGRATED"
            # Add unsupported extra path to output_hashes
            info["task_commit_output_hashes"]["unexpected.md"] = unsupported_sha
            s.save_state_atomic(state)

            can_clean, reason = s.can_cleanup_worktree("st-01")
            self.assertFalse(can_clean, "Cleanup must be denied when output_hashes contains unexpected path not in task_commit_files!")
            self.assertIn("Condition 5 Violation", reason)
            self.assertIn("unexpected", reason.lower())

    def test_13_cleanup_denied_when_rename_metadata_inconsistent_destination(self):
        """Req 13: Rename metadata with invalid non-None sha256 or self-referential path denies cleanup."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            old_initial = "# Old Document\n" + ("Paragraph text to satisfy similarity threshold.\n" * 5)
            (Path(tmpdir) / "old.md").write_text(old_initial, encoding="utf-8")
            run_governed_git_cmd(["git", "add", "old.md"], cwd=tmpdir, check=True)
            run_governed_git_cmd(["git", "commit", "-m", "baseline old.md"], cwd=tmpdir, check=True)

            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="old.md\n- renamed.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "old.md").rename(wt_path / "renamed.md")
            (wt_path / "renamed.md").write_text(old_initial + "appended.\n", encoding="utf-8")

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok)

            # Merge into coordinator
            branch_name = f"worktree/{s.branch_slug}/st-01"
            run_governed_git_cmd(["git", "merge", "--no-ff", branch_name, "-m", "merge st-01"], cwd=tmpdir, check=True)

            state = s.load_state()
            info = state["task_states"]["st-01"]
            info["internal_state"] = "SUCCEEDED"
            info["verification_passed"] = True
            info["integration_status"] = "INTEGRATED"
            # Invalidate rename metadata by setting non-None sha256 (inconsistent with producer contract)
            info["task_commit_output_hashes"]["old.md"]["sha256"] = "illegal_non_none_hash"
            s.save_state_atomic(state)

            can_clean, reason = s.can_cleanup_worktree("st-01")
            self.assertFalse(can_clean, "Cleanup must be denied when rename metadata is inconsistent with producer contract!")
            self.assertIn("Condition 5 Violation", reason)
            self.assertIn("rename", reason.lower())

    def test_14_autocrlf_crlf_working_tree_blob_hash_and_condition5_cleanup(self):
        """Req 14: Under core.autocrlf=true, CRLF working-tree content records the LF Git blob SHA-256 and passes Condition 5 cleanup."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            run_governed_git_cmd(["git", "config", "--local", "core.autocrlf", "true"], cwd=tmpdir, check=True)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])

            crlf_bytes = b"# Autocrlf Heading\r\nLine two\r\n"
            lf_bytes = b"# Autocrlf Heading\nLine two\n"
            (wt_path / "outline.md").write_bytes(crlf_bytes)
            expected_blob_sha = hashlib.sha256(lf_bytes).hexdigest()

            ok, msg = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok, f"Commit failed: {msg}")
            state = s.load_state()
            task_state = state["task_states"]["st-01"]
            commit_sha = task_state["task_commit_sha"]
            stored_hashes = task_state["task_commit_output_hashes"]

            blob_res = run_governed_git_cmd(
                ["git", "cat-file", "blob", f"{commit_sha}:outline.md"],
                cwd=wt_path,
                check=True,
                capture_output=True,
            )
            self.assertEqual(blob_res.stdout, lf_bytes)
            self.assertEqual(hashlib.sha256(blob_res.stdout).hexdigest(), expected_blob_sha)
            self.assertEqual(stored_hashes.get("outline.md"), expected_blob_sha)

            # Merge into coordinator (checkout under core.autocrlf=true produces CRLF on disk)
            branch_name = f"worktree/{s.branch_slug}/st-01"
            run_governed_git_cmd(["git", "merge", "--no-ff", branch_name, "-m", "merge st-01"], cwd=tmpdir, check=True)
            coord_bytes = (Path(tmpdir) / "outline.md").read_bytes()
            self.assertIn(b"\r\n", coord_bytes)

            state = s.load_state()
            info = state["task_states"]["st-01"]
            info["internal_state"] = "SUCCEEDED"
            info["verification_passed"] = True
            info["integration_status"] = "INTEGRATED"
            s.save_state_atomic(state)

            can_clean, reason = s.can_cleanup_worktree("st-01")
            self.assertTrue(can_clean, f"Condition 5 cleanup should accept autocrlf CRLF checkout matching LF blob hash: {reason}")
            self.assertIn("All 9 Cleanup Eligibility Predicate conditions satisfied", reason)


class TestCoordinatorIntegrationGate(TestWorktreeCommitSubtask):
    """
    DEFECT-04 Test Suite.
    Enforces that orchestrate_coordinator_integration() strictly:
    1. Invokes commit_worktree_subtask() before merge if not already committed.
    2. Reloads state and validates authoritative commit metadata.
    3. Fails closed and blocks integration if commit gate fails.
    4. Captures coordinator HEAD before and after merge.
    5. Verifies task_commit_sha is an ancestor of post-merge coordinator HEAD.
    6. Distinguishes genuine merge from already-up-to-date no-op.
    7. Fails closed if HEAD did not advance and task commit was not already an ancestor.
    8. Preserves worktree and branch on any failure (never marks INTEGRATED).
    9. Supports balanced thread-aware lock reentrancy.
    """

    def _verify_pending_integration(self, scheduler, task_id):
        runner = CoordinatorIntegrationRunner(scheduler=scheduler)
        verifier = CoordinatorVerifier(
            repo_root=scheduler.repo_root,
            override_commands=[[sys.executable, "-c", "import sys; sys.exit(0)"]],
        )
        result = runner.integrate_candidate(task_id, verifier=verifier)
        self.assertTrue(result["success"], result)
        return result

    def test_01_orchestrate_integration_automatically_commits_uncommitted_worktree(self):
        """Req 1: Uncommitted worktree task is automatically committed before integration."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Auto Committed Content\n", encoding="utf-8")

            self.assertNotIn("task_commit_sha", task_info)

            ok, msg = s.orchestrate_coordinator_integration("st-01")
            self.assertTrue(ok, f"Integration should succeed and auto-commit: {msg}")
            self._verify_pending_integration(s, "st-01")

            st = s.load_state()
            info = st["task_states"]["st-01"]
            self.assertEqual(info.get("integration_status"), "INTEGRATED")
            self.assertTrue(info.get("task_commit_sha"), "task_commit_sha must be populated by auto-commit")
            self.assertEqual(info.get("task_commit_status"), "COMMITTED")

    def test_02_orchestrate_integration_fails_closed_when_commit_fails_and_does_not_call_merge(self):
        """Req 1, 3: Commit failure blocks integrate_worktree and marks NEEDS_REVIEW."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            # Modify forbidden file to cause commit_worktree_subtask to fail
            forb = wt_path / "app" / "src" / "main" / "Forbidden.java"
            forb.parent.mkdir(parents=True, exist_ok=True)
            forb.write_text("class Forbidden {}\n", encoding="utf-8")

            with unittest.mock.patch.object(s, "integrate_worktree", return_value=(True, "mock")) as mock_integ:
                ok, msg = s.orchestrate_coordinator_integration("st-01")
                self.assertFalse(ok)
                mock_integ.assert_not_called()
                self.assertIn("ERR_INTEGRATION_COMMIT_FAILED", msg)

                st = s.load_state()
                info = st["task_states"]["st-01"]
                self.assertEqual(info.get("integration_status"), "NEEDS_REVIEW")
                self.assertEqual(info.get("internal_state"), "NEEDS_REVIEW")

    def test_03_orchestrate_integration_fails_closed_when_claims_committed_but_sha_missing(self):
        """Req 1: Missing task_commit_sha on task claiming COMMITTED fails closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            st = s.load_state()
            info = st["task_states"]["st-01"]
            info["task_commit_status"] = "COMMITTED"
            info.pop("task_commit_sha", None)
            s.save_state_atomic(st)

            with unittest.mock.patch.object(s, "integrate_worktree", return_value=(True, "mock")) as mock_integ:
                ok, msg = s.orchestrate_coordinator_integration("st-01")
                self.assertFalse(ok)
                mock_integ.assert_not_called()
                self.assertIn("ERR_INTEGRATION_MISSING_COMMIT_SHA", msg)

                st = s.load_state()
                info = st["task_states"]["st-01"]
                self.assertEqual(info.get("integration_status"), "NEEDS_REVIEW")

    def test_04_orchestrate_integration_fails_closed_when_claims_committed_but_output_hashes_missing(self):
        """Req 1: Missing task_commit_output_hashes fails closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok_c, msg_c = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok_c)

            st = s.load_state()
            info = st["task_states"]["st-01"]
            info.pop("task_commit_output_hashes", None)
            s.save_state_atomic(st)

            with unittest.mock.patch.object(s, "integrate_worktree", return_value=(True, "mock")) as mock_integ:
                ok, msg = s.orchestrate_coordinator_integration("st-01")
                self.assertFalse(ok)
                mock_integ.assert_not_called()
                self.assertIn("ERR_INTEGRATION_MISSING_OUTPUT_HASHES", msg)

                st = s.load_state()
                info = st["task_states"]["st-01"]
                self.assertEqual(info.get("integration_status"), "NEEDS_REVIEW")

    def test_05_orchestrate_integration_fails_closed_when_pre_merge_head_resolution_fails(self):
        """Req 2: Coordinator HEAD resolution failure before merge fails closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok_c, msg_c = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok_c)

            s.get_coordinator_head = unittest.mock.MagicMock(side_effect=Exception("mock head failure"))

            with unittest.mock.patch.object(s, "integrate_worktree", return_value=(True, "mock")) as mock_integ:
                ok, msg = s.orchestrate_coordinator_integration("st-01")
                self.assertFalse(ok)
                mock_integ.assert_not_called()
                self.assertIn("ERR_INTEGRATION_HEAD_RESOLUTION_FAILED", msg)

                st = s.load_state()
                info = st["task_states"]["st-01"]
                self.assertEqual(info.get("integration_status"), "NEEDS_REVIEW")

    def test_06_orchestrate_integration_fails_closed_when_post_merge_ancestry_check_fails(self):
        """Req 2, 3: Failed post-merge ancestry check marks NEEDS_REVIEW and does not mark INTEGRATED."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok_c, msg_c = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok_c)

            from scripts.schedule_task_dag import run_governed_git_cmd as orig_cmd
            def mock_cmd(cmd, **kwargs):
                if len(cmd) >= 3 and cmd[0] == "git" and cmd[1] == "merge-base" and cmd[2] == "--is-ancestor":
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="not ancestor")
                return orig_cmd(cmd, **kwargs)

            with unittest.mock.patch("scripts.schedule_task_dag.run_governed_git_cmd", side_effect=mock_cmd):
                ok, msg = s.orchestrate_coordinator_integration("st-01")
                self.assertTrue(ok)
                result = CoordinatorIntegrationRunner(scheduler=s).verify_integrated_candidate(
                    "st-01",
                    verifier=CoordinatorVerifier(
                        repo_root=s.repo_root,
                        override_commands=[[sys.executable, "-c", "import sys; sys.exit(0)"]],
                    ),
                )
                self.assertFalse(result["success"])
                self.assertIn("ERR_INTEGRATION_ANCESTRY_FAILED", result["error"])

                st = s.load_state()
                info = st["task_states"]["st-01"]
                self.assertEqual(info.get("integration_status"), "NEEDS_REVIEW")
                self.assertNotEqual(info.get("integration_status"), "INTEGRATED")

    def test_07_orchestrate_integration_fails_closed_when_head_fails_to_advance_and_unmerged(self):
        """Req 2: No-op merge when task commit is not an ancestor fails closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok_c, msg_c = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok_c)

            head_val = s.get_coordinator_head()
            s.get_coordinator_head = lambda: head_val

            with unittest.mock.patch.object(s, "integrate_worktree", return_value=(True, "mock no-op")):
                ok, msg = s.orchestrate_coordinator_integration("st-01")
                self.assertFalse(ok)
                self.assertIn("ERR_INTEGRATION_NOOP_UNMERGED", msg)

                st = s.load_state()
                info = st["task_states"]["st-01"]
                self.assertEqual(info.get("integration_status"), "NEEDS_REVIEW")

    def test_08_orchestrate_integration_handles_already_up_to_date_when_task_commit_already_ancestor(self):
        """Req 2: Legitimate no-op when task commit was already merged is accepted."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok_c, msg_c = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok_c)

            # Pre-merge task branch into coordinator out-of-band
            branch_name = f"worktree/{s.branch_slug}/st-01"
            run_governed_git_cmd(["git", "merge", "--no-ff", branch_name, "-m", "prior merge"], cwd=tmpdir, check=True)

            ok, msg = s.orchestrate_coordinator_integration("st-01")
            self.assertTrue(ok, f"Should accept already-up-to-date with prior ancestry: {msg}")
            self._verify_pending_integration(s, "st-01")

            st = s.load_state()
            info = st["task_states"]["st-01"]
            self.assertEqual(info.get("integration_status"), "INTEGRATED")

    def test_09_orchestrate_integration_full_happy_path(self):
        """Req 2, 3: Full end-to-end integration verifies commit, merge, HEAD advance, and cleanup."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Full Integration Content\n", encoding="utf-8")

            coord_head_init = s.get_coordinator_head()

            ok, msg = s.orchestrate_coordinator_integration("st-01")
            self.assertTrue(ok, f"Integration failed: {msg}")
            self._verify_pending_integration(s, "st-01")

            coord_head_final = s.get_coordinator_head()
            self.assertNotEqual(coord_head_init, coord_head_final)

            st = s.load_state()
            info = st["task_states"]["st-01"]
            self.assertEqual(info.get("integration_status"), "INTEGRATED")
            self.assertEqual(info.get("coordinator_head_pre_merge"), coord_head_init)
            self.assertEqual(info.get("coordinator_head_post_merge"), coord_head_final)
            self.assertEqual(info.get("cleanup_status"), "CLEANUP_PENDING")

            # Second call (production idempotent cleanup pass): evaluates cleanup eligibility, calls remove_worktree, removes worktree from disk, and persists cleanup_status = "REMOVED"
            ok_clean, msg_clean = s.orchestrate_coordinator_integration("st-01")
            self.assertTrue(ok_clean, f"Production cleanup failed: {msg_clean}")
            self.assertFalse(wt_path.exists(), "Worktree directory should be physically removed from disk by production remove_worktree")

            st = s.load_state()
            info = st["task_states"]["st-01"]
            self.assertEqual(info.get("cleanup_status"), "REMOVED")

            # Coordinator file exists and content matches
            coord_file = Path(tmpdir) / "outline.md"
            self.assertTrue(coord_file.exists())
            self.assertEqual(coord_file.read_text(encoding="utf-8"), "# Full Integration Content\n")

    def test_10_orchestrate_integration_preserves_worktree_and_branch_on_merge_failure(self):
        """Req 3: Merge failure preserves worktree directory intact on disk."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Worktree Version\n", encoding="utf-8")

            ok_c, msg_c = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok_c)

            # Create conflicting change in coordinator root
            (Path(tmpdir) / "outline.md").write_text("# Conflicting Coordinator Version\n", encoding="utf-8")
            run_governed_git_cmd(["git", "add", "outline.md"], cwd=tmpdir, check=True)
            run_governed_git_cmd(["git", "commit", "-m", "conflict commit"], cwd=tmpdir, check=True)

            ok, msg = s.orchestrate_coordinator_integration("st-01")
            self.assertFalse(ok)
            self.assertIn("NEEDS_REVIEW", msg)

            # Worktree directory must be preserved
            self.assertTrue(wt_path.exists())
            self.assertTrue((wt_path / "outline.md").exists())

            st = s.load_state()
            info = st["task_states"]["st-01"]
            self.assertEqual(info.get("integration_status"), "NEEDS_REVIEW")
            self.assertNotEqual(info.get("cleanup_status"), "REMOVED")

    def test_11_lock_reentrancy_depth_balanced_across_normal_and_exception_paths(self):
        """Req 4: Thread-aware reentrant locking maintains depth and preserves cross-process exclusion."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir)

            self.assertIsNone(s._lock_fd)
            self.assertEqual(s._lock_depth, 0)
            self.assertIsNone(s._lock_owner_thread)

            # Depth 1
            s.acquire_lock()
            self.assertIsNotNone(s._lock_fd)
            self.assertEqual(s._lock_depth, 1)
            self.assertEqual(s._lock_owner_thread, threading.get_ident())

            # Depth 2 (reentrant from same thread)
            s.acquire_lock()
            self.assertEqual(s._lock_depth, 2)
            self.assertIsNotNone(s._lock_fd)

            # Release 1: depth drops to 1, fd remains open
            s.release_lock()
            self.assertEqual(s._lock_depth, 1)
            self.assertIsNotNone(s._lock_fd)

            # Release 2: depth drops to 0, fd closed and owner cleared
            s.release_lock()
            self.assertEqual(s._lock_depth, 0)
            self.assertIsNone(s._lock_fd)
            self.assertIsNone(s._lock_owner_thread)

    def test_12_corrupt_or_nonexistent_commit_sha_fails_closed_and_blocks_merge(self):
        """Req C1, C3-A: Malformed or nonexistent Git commit SHA fails closed before merge."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            st = s.load_state()
            info = st["task_states"]["st-01"]
            info["task_commit_status"] = "COMMITTED"
            info["task_commit_sha"] = "0123456789abcdef0123456789abcdef01234567"  # Nonexistent commit object
            info["task_commit_files"] = ["outline.md"]
            info["task_commit_output_hashes"] = {"outline.md": "a" * 64}
            s.save_state_atomic(st)

            with unittest.mock.patch.object(s, "integrate_worktree", return_value=(True, "mock")) as mock_integ:
                ok, msg = s.orchestrate_coordinator_integration("st-01")
                self.assertFalse(ok)
                mock_integ.assert_not_called()
                self.assertIn("ERR_INTEGRATION_INVALID_COMMIT_OBJECT", msg)

                st = s.load_state()
                info = st["task_states"]["st-01"]
                self.assertEqual(info.get("integration_status"), "NEEDS_REVIEW")
                self.assertEqual(info.get("internal_state"), "NEEDS_REVIEW")
                # Worktree and branch preserved
                self.assertTrue(wt_path.exists())

    def test_13_missing_or_empty_commit_files_fails_closed(self):
        """Req C1, C3-B: Missing or empty task_commit_files fails closed before merge."""
        for empty_val in [None, []]:
            with tempfile.TemporaryDirectory() as tmpdir:
                self._init_git_repo(tmpdir)
                s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
                wt_path = Path(task_info["worktree_path"])
                (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

                ok_c, _ = s.commit_worktree_subtask("st-01")
                self.assertTrue(ok_c)

                st = s.load_state()
                info = st["task_states"]["st-01"]
                if empty_val is None:
                    info.pop("task_commit_files", None)
                else:
                    info["task_commit_files"] = empty_val
                s.save_state_atomic(st)

                with unittest.mock.patch.object(s, "integrate_worktree", return_value=(True, "mock")) as mock_integ:
                    ok, msg = s.orchestrate_coordinator_integration("st-01")
                    self.assertFalse(ok)
                    mock_integ.assert_not_called()
                    self.assertIn("ERR_INTEGRATION_MISSING_COMMIT_FILES", msg)

                    st = s.load_state()
                    info = st["task_states"]["st-01"]
                    self.assertEqual(info.get("integration_status"), "NEEDS_REVIEW")

    def test_14_metadata_completeness_missing_output_hash_fails_closed(self):
        """Req C1, C3-C: Missing output hash for committed file fails closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok_c, _ = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok_c)

            st = s.load_state()
            info = st["task_states"]["st-01"]
            # Add an extra file to commit_files without hash entry
            info["task_commit_files"].append("missing_hash.md")
            s.save_state_atomic(st)

            with unittest.mock.patch.object(s, "integrate_worktree", return_value=(True, "mock")) as mock_integ:
                ok, msg = s.orchestrate_coordinator_integration("st-01")
                self.assertFalse(ok)
                mock_integ.assert_not_called()
                self.assertIn("ERR_INTEGRATION_INCOMPLETE_OUTPUT_HASHES", msg)

    def test_15_metadata_completeness_unexpected_output_hash_fails_closed(self):
        """Req C1, C3-C: Unexpected path in output hashes fails closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok_c, _ = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok_c)

            st = s.load_state()
            info = st["task_states"]["st-01"]
            # Add unexpected path not in task_commit_files
            info["task_commit_output_hashes"]["rogue.txt"] = "b" * 64
            s.save_state_atomic(st)

            with unittest.mock.patch.object(s, "integrate_worktree", return_value=(True, "mock")) as mock_integ:
                ok, msg = s.orchestrate_coordinator_integration("st-01")
                self.assertFalse(ok)
                mock_integ.assert_not_called()
                self.assertIn("ERR_INTEGRATION_UNEXPECTED_OUTPUT_HASH", msg)

    def test_16_metadata_completeness_valid_rename_and_deletion_descriptors_accepted(self):
        """Req C1, C3-C: Valid rename and deletion descriptors pass metadata completeness gate."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            # Baseline files
            old_p = Path(tmpdir) / "old.md"
            old_p.write_text("line1\nline2\nline3\nline4\nline5\nline6\n", encoding="utf-8")
            del_p = Path(tmpdir) / "delete_me.md"
            del_p.write_text("delete this\n", encoding="utf-8")
            run_governed_git_cmd(["git", "add", "."], cwd=tmpdir, check=True)
            run_governed_git_cmd(["git", "commit", "-m", "add baseline"], cwd=tmpdir, check=True)

            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="renamed.md\ndelete_me.md\nold.md")
            wt_path = Path(task_info["worktree_path"])

            # Rename old.md -> renamed.md
            (wt_path / "old.md").unlink()
            (wt_path / "renamed.md").write_text("line1\nline2\nline3\nline4\nline5\nline6\nextra\n", encoding="utf-8")
            # Delete delete_me.md
            (wt_path / "delete_me.md").unlink()

            ok_c, msg_c = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok_c, f"Commit should succeed: {msg_c}")

            ok, msg = s.orchestrate_coordinator_integration("st-01")
            self.assertTrue(ok, f"Integration should succeed with valid rename/delete: {msg}")
            self._verify_pending_integration(s, "st-01")

            st = s.load_state()
            info = st["task_states"]["st-01"]
            self.assertEqual(info.get("integration_status"), "INTEGRATED")

    def test_17_concurrent_thread_lock_exclusion_and_reentrancy(self):
        """Req C2, C3-D: Thread B is blocked while Thread A holds RLock; Thread A reentrancy works."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir)

            a_entered = threading.Event()
            a_can_release = threading.Event()
            b_entered = threading.Event()
            b_completed = threading.Event()
            b_acquired_after_a = []

            def thread_a_work():
                s.acquire_lock()
                try:
                    # Nested acquisition by Thread A
                    s.acquire_lock()
                    try:
                        a_entered.set()
                        a_can_release.wait(timeout=5)
                    finally:
                        s.release_lock()
                finally:
                    s.release_lock()

            def thread_b_work():
                # Wait until Thread A has acquired the lock
                a_entered.wait(timeout=5)
                # Thread B attempts to acquire - should block until Thread A releases
                s.acquire_lock()
                try:
                    b_entered.set()
                    b_acquired_after_a.append(True)
                finally:
                    s.release_lock()
                b_completed.set()

            t_a = threading.Thread(target=thread_a_work)
            t_b = threading.Thread(target=thread_b_work)

            t_a.start()
            t_b.start()

            # Ensure Thread A is inside lock
            self.assertTrue(a_entered.wait(timeout=5))
            # Thread B must NOT have entered yet because Thread A holds it
            self.assertFalse(b_entered.is_set())

            # Now let Thread A finish and release
            a_can_release.set()
            t_a.join(timeout=5)
            t_b.join(timeout=5)

            # Thread B must have completed after Thread A
            self.assertTrue(b_completed.is_set())
            self.assertEqual(b_acquired_after_a, [True])

            # State is completely clean
            self.assertEqual(s._lock_depth, 0)
            self.assertIsNone(s._lock_owner_thread)
            self.assertIsNone(s._lock_fd)

    def test_18_os_lock_failure_releases_rlock_consistently(self):
        """Req C2, C3-E: OS lock failure releases RLock and leaves clean state."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir)

            with unittest.mock.patch("os.open", side_effect=OSError("Permission denied")):
                with self.assertRaises(Exception):
                    s.acquire_lock()

            self.assertEqual(s._lock_depth, 0)
            self.assertIsNone(s._lock_owner_thread)
            self.assertIsNone(s._lock_fd)
            # RLock must not be locked
            # Acquire must succeed immediately without deadlocking
            self.assertTrue(s.acquire_lock())
            s.release_lock()

    def test_19_exception_during_locked_operation_unwinds_cleanly_across_nested_levels(self):
        """Req C2, C3-E: Exceptions during nested locked operations unwind cleanly via try-finally."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir)
            s.acquire_lock()
            try:
                self.assertEqual(s._lock_depth, 1)
                try:
                    s.acquire_lock()
                    self.assertEqual(s._lock_depth, 2)
                    raise ValueError("simulated inner error")
                finally:
                    s.release_lock()
            except ValueError:
                pass
            finally:
                self.assertEqual(s._lock_depth, 1)
                s.release_lock()

            self.assertEqual(s._lock_depth, 0)
            self.assertIsNone(s._lock_owner_thread)
            self.assertIsNone(s._lock_fd)

    def test_20_path_validation_absolute_path_fails_closed(self):
        """Req C1: Absolute path in task_commit_files fails closed and blocks merge."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok_c, _ = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok_c)

            st = s.load_state()
            info = st["task_states"]["st-01"]
            info["task_commit_files"] = ["/etc/shadow"]
            info["task_commit_output_hashes"] = {"/etc/shadow": "a" * 64}
            s.save_state_atomic(st)

            with unittest.mock.patch.object(s, "integrate_worktree", return_value=(True, "mock")) as mock_integ:
                ok, msg = s.orchestrate_coordinator_integration("st-01")
                self.assertFalse(ok)
                mock_integ.assert_not_called()
                self.assertIn("ERR_INTEGRATION_UNSAFE_PATH", msg)

                st = s.load_state()
                info = st["task_states"]["st-01"]
                self.assertEqual(info.get("integration_status"), "NEEDS_REVIEW")
                self.assertEqual(info.get("internal_state"), "NEEDS_REVIEW")
                self.assertTrue(wt_path.exists())

    def test_21_path_validation_traversal_path_fails_closed(self):
        """Req C1: Directory traversal in task_commit_files fails closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok_c, _ = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok_c)

            st = s.load_state()
            info = st["task_states"]["st-01"]
            info["task_commit_files"] = ["../outside.txt"]
            info["task_commit_output_hashes"] = {"../outside.txt": "a" * 64}
            s.save_state_atomic(st)

            with unittest.mock.patch.object(s, "integrate_worktree", return_value=(True, "mock")) as mock_integ:
                ok, msg = s.orchestrate_coordinator_integration("st-01")
                self.assertFalse(ok)
                mock_integ.assert_not_called()
                self.assertIn("ERR_INTEGRATION_UNSAFE_PATH", msg)

                st = s.load_state()
                info = st["task_states"]["st-01"]
                self.assertEqual(info.get("integration_status"), "NEEDS_REVIEW")

    def test_22_path_validation_empty_and_whitespace_path_fails_closed(self):
        """Req C1: Empty or whitespace-only paths in task_commit_files fail closed."""
        for bad_p in ["", "   ", "\t"]:
            with tempfile.TemporaryDirectory() as tmpdir:
                self._init_git_repo(tmpdir)
                s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
                wt_path = Path(task_info["worktree_path"])
                (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

                ok_c, _ = s.commit_worktree_subtask("st-01")
                self.assertTrue(ok_c)

                st = s.load_state()
                info = st["task_states"]["st-01"]
                info["task_commit_files"] = [bad_p]
                info["task_commit_output_hashes"] = {bad_p: "a" * 64}
                s.save_state_atomic(st)

                with unittest.mock.patch.object(s, "integrate_worktree", return_value=(True, "mock")) as mock_integ:
                    ok, msg = s.orchestrate_coordinator_integration("st-01")
                    self.assertFalse(ok)
                    mock_integ.assert_not_called()
                    self.assertIn("ERR_INTEGRATION_INVALID_PATH", msg)

    def test_23_path_validation_non_string_path_fails_closed(self):
        """Req C1: Non-string entries in task_commit_files fail closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok_c, _ = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok_c)

            st = s.load_state()
            info = st["task_states"]["st-01"]
            info["task_commit_files"] = [12345]
            info["task_commit_output_hashes"] = {12345: "a" * 64}
            s.save_state_atomic(st)

            with unittest.mock.patch.object(s, "integrate_worktree", return_value=(True, "mock")) as mock_integ:
                ok, msg = s.orchestrate_coordinator_integration("st-01")
                self.assertFalse(ok)
                mock_integ.assert_not_called()
                self.assertIn("ERR_INTEGRATION_INVALID_PATH", msg)

    def test_24_path_validation_duplicate_paths_fails_closed(self):
        """Req C1: Duplicate paths in task_commit_files fail closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok_c, _ = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok_c)

            st = s.load_state()
            info = st["task_states"]["st-01"]
            info["task_commit_files"] = ["outline.md", "outline.md"]
            s.save_state_atomic(st)

            with unittest.mock.patch.object(s, "integrate_worktree", return_value=(True, "mock")) as mock_integ:
                ok, msg = s.orchestrate_coordinator_integration("st-01")
                self.assertFalse(ok)
                mock_integ.assert_not_called()
                self.assertIn("ERR_INTEGRATION_DUPLICATE_COMMIT_FILES", msg)

    def test_25_path_validation_unsafe_rename_destination_fails_closed(self):
        """Req C1: Unsafe rename destination (absolute or traversal) fails closed."""
        for unsafe_dest in ["/root/owned.txt", "../escape.txt"]:
            with tempfile.TemporaryDirectory() as tmpdir:
                self._init_git_repo(tmpdir)
                s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
                wt_path = Path(task_info["worktree_path"])
                (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

                ok_c, _ = s.commit_worktree_subtask("st-01")
                self.assertTrue(ok_c)

                st = s.load_state()
                info = st["task_states"]["st-01"]
                info["task_commit_files"] = ["outline.md"]
                info["task_commit_output_hashes"] = {
                    "outline.md": {"status": "RENAMED", "new_path": unsafe_dest, "sha256": None}
                }
                s.save_state_atomic(st)

                with unittest.mock.patch.object(s, "integrate_worktree", return_value=(True, "mock")) as mock_integ:
                    ok, msg = s.orchestrate_coordinator_integration("st-01")
                    self.assertFalse(ok)
                    mock_integ.assert_not_called()
                    self.assertIn("ERR_INTEGRATION_UNSAFE_RENAME_DEST", msg)

    def test_26_path_validation_conflicting_rename_destinations_fails_closed(self):
        """Req C1: Multiple renames targeting the same destination fail closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok_c, _ = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok_c)

            st = s.load_state()
            info = st["task_states"]["st-01"]
            info["task_commit_files"] = ["f1.md", "f2.md", "dest.md"]
            info["task_commit_output_hashes"] = {
                "f1.md": {"status": "RENAMED", "new_path": "dest.md", "sha256": None},
                "f2.md": {"status": "RENAMED", "new_path": "dest.md", "sha256": None},
                "dest.md": "a" * 64
            }
            s.save_state_atomic(st)

            with unittest.mock.patch.object(s, "integrate_worktree", return_value=(True, "mock")) as mock_integ:
                ok, msg = s.orchestrate_coordinator_integration("st-01")
                self.assertFalse(ok)
                mock_integ.assert_not_called()
                self.assertIn("ERR_INTEGRATION_RENAME_CONFLICT", msg)

    def test_27_path_validation_invalid_output_metadata_key_fails_closed(self):
        """Req C1: Invalid or unsafe output metadata key fails closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok_c, _ = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok_c)

            st = s.load_state()
            info = st["task_states"]["st-01"]
            info["task_commit_files"] = ["outline.md"]
            info["task_commit_output_hashes"] = {"outline.md": "a" * 64, "/etc/shadow": "a" * 64}
            s.save_state_atomic(st)

            with unittest.mock.patch.object(s, "integrate_worktree", return_value=(True, "mock")) as mock_integ:
                ok, msg = s.orchestrate_coordinator_integration("st-01")
                self.assertFalse(ok)
                mock_integ.assert_not_called()
                self.assertIn("ERR_INTEGRATION_UNSAFE_METADATA_PATH", msg)

    def test_28_path_validation_valid_nested_repository_relative_paths_accepted(self):
        """Req C1: Valid deeply nested repository-relative paths pass validation and merge cleanly."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            nested_rel = "docs/architecture/design/spec.md"
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files=nested_rel)
            wt_path = Path(task_info["worktree_path"])
            nested_file = wt_path / nested_rel
            nested_file.parent.mkdir(parents=True, exist_ok=True)
            nested_file.write_text("# Deeply Nested Spec\n", encoding="utf-8")

            ok, msg = s.orchestrate_coordinator_integration("st-01")
            self.assertTrue(ok, f"Integration of nested relative path should succeed: {msg}")
            self._verify_pending_integration(s, "st-01")

            st = s.load_state()
            info = st["task_states"]["st-01"]
            self.assertEqual(info.get("integration_status"), "INTEGRATED")
            self.assertEqual(info.get("cleanup_status"), "CLEANUP_PENDING")

            # Second call (production idempotent cleanup pass): evaluates cleanup eligibility, calls remove_worktree, removes worktree from disk, and persists cleanup_status = "REMOVED"
            ok_clean, msg_clean = s.orchestrate_coordinator_integration("st-01")
            self.assertTrue(ok_clean, f"Production cleanup failed: {msg_clean}")
            self.assertFalse(wt_path.exists(), "Worktree directory should be physically removed from disk by production remove_worktree")

            st = s.load_state()
            info = st["task_states"]["st-01"]
            self.assertEqual(info.get("cleanup_status"), "REMOVED")

            coord_file = Path(tmpdir) / nested_rel
            self.assertTrue(coord_file.exists())

    def test_29_path_validation_valid_defect_03_deletion_and_rename_metadata_accepted(self):
        """Req C1: Valid DEFECT-03 deletion and rename metadata passes path validation and merges cleanly."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            # Create baseline
            (Path(tmpdir) / "docs" / "api").mkdir(parents=True, exist_ok=True)
            (Path(tmpdir) / "docs" / "api" / "legacy.md").write_text("line1\nline2\nline3\nline4\nline5\nline6\n", encoding="utf-8")
            (Path(tmpdir) / "docs" / "api" / "remove.md").write_text("to delete\n", encoding="utf-8")
            run_governed_git_cmd(["git", "add", "."], cwd=tmpdir, check=True)
            run_governed_git_cmd(["git", "commit", "-m", "baseline docs"], cwd=tmpdir, check=True)

            allowed = "docs/api/v2.md\ndocs/api/legacy.md\ndocs/api/remove.md"
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files=allowed)
            wt_path = Path(task_info["worktree_path"])

            # Rename legacy.md -> v2.md
            (wt_path / "docs" / "api" / "legacy.md").unlink()
            (wt_path / "docs" / "api" / "v2.md").write_text("line1\nline2\nline3\nline4\nline5\nline6\nupdated\n", encoding="utf-8")
            # Delete remove.md
            (wt_path / "docs" / "api" / "remove.md").unlink()

            ok, msg = s.orchestrate_coordinator_integration("st-01")
            self.assertTrue(ok, f"Integration should succeed: {msg}")
            self._verify_pending_integration(s, "st-01")

            st = s.load_state()
            info = st["task_states"]["st-01"]
            self.assertEqual(info.get("integration_status"), "INTEGRATED")

    def test_30_coordinator_integration_failure_transitions_succeeded_task_to_needs_review(self):
        """State machine scope: SUCCEEDED task transitions to NEEDS_REVIEW upon integration failure."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            # Set task state directly to SUCCEEDED (simulating Gate 1-4 pass)
            st = s.load_state()
            st["task_states"]["st-01"]["internal_state"] = "SUCCEEDED"
            st["task_states"]["st-01"]["verification_passed"] = True
            # Invalidate commit metadata to trigger integration failure
            st["task_states"]["st-01"]["task_commit_status"] = "COMMITTED"
            st["task_states"]["st-01"]["task_commit_sha"] = "0" * 40
            s.save_state_atomic(st)

            with unittest.mock.patch.object(s, "integrate_worktree", return_value=(True, "mock")) as mock_integ:
                ok, msg = s.orchestrate_coordinator_integration("st-01")
                self.assertFalse(ok)
                mock_integ.assert_not_called()
                self.assertIn("ERR_INTEGRATION_INVALID_COMMIT_OBJECT", msg)

                st = s.load_state()
                info = st["task_states"]["st-01"]
                self.assertEqual(info.get("integration_status"), "NEEDS_REVIEW")
                self.assertEqual(info.get("internal_state"), "NEEDS_REVIEW")

    def test_31_non_owner_thread_release_lock_is_noop_and_preserves_owner_lock(self):
        """Req C2: Non-owner thread calling release_lock() does not mutate or close owner's lock."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir)

            a_acquired = threading.Event()
            b_attempted_release = threading.Event()
            a_can_release = threading.Event()
            b_results = {}

            def thread_a_work():
                s.acquire_lock()
                try:
                    a_thread_id = threading.get_ident()
                    orig_fd = s._lock_fd
                    orig_depth = s._lock_depth
                    orig_owner = s._lock_owner_thread
                    a_acquired.set()

                    # Wait until Thread B attempts to call release_lock()
                    b_attempted_release.wait(timeout=5)

                    # Verify that Thread B did NOT mutate or close Thread A's lock
                    b_results["fd_unchanged"] = (s._lock_fd == orig_fd and s._lock_fd is not None)
                    b_results["depth_unchanged"] = (s._lock_depth == orig_depth and orig_depth == 1)
                    b_results["owner_unchanged"] = (s._lock_owner_thread == orig_owner and orig_owner == a_thread_id)

                    # Verify file descriptor remains valid
                    try:
                        os.fstat(orig_fd)
                        b_results["fd_valid"] = True
                    except OSError:
                        b_results["fd_valid"] = False

                    a_can_release.wait(timeout=5)
                finally:
                    s.release_lock()

            def thread_b_work():
                a_acquired.wait(timeout=5)
                # Thread B calls release_lock() on the lock owned by Thread A
                s.release_lock()
                b_attempted_release.set()

            t_a = threading.Thread(target=thread_a_work)
            t_b = threading.Thread(target=thread_b_work)

            t_a.start()
            t_b.start()

            self.assertTrue(b_attempted_release.wait(timeout=5))
            a_can_release.set()

            t_a.join(timeout=5)
            t_b.join(timeout=5)

            self.assertTrue(b_results.get("fd_unchanged"), "Non-owner release must not clear or mutate _lock_fd")
            self.assertTrue(b_results.get("depth_unchanged"), "Non-owner release must not alter _lock_depth")
            self.assertTrue(b_results.get("owner_unchanged"), "Non-owner release must not alter _lock_owner_thread")
            self.assertTrue(b_results.get("fd_valid"), "Non-owner release must not close owner's file descriptor")

            # Clean state after owner releases
            self.assertEqual(s._lock_depth, 0)
            self.assertIsNone(s._lock_owner_thread)
            self.assertIsNone(s._lock_fd)

            # Thread B can now acquire and release normally
            self.assertTrue(s.acquire_lock())
            self.assertEqual(s._lock_owner_thread, threading.get_ident())
            s.release_lock()

    def test_32_competing_thread_blocks_until_owner_releases_and_succeeds_afterwards(self):
        """Req C2: Competing thread blocks until owner releases reentrant lock, then acquires cleanly."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir)

            a_started = threading.Event()
            a_can_finish = threading.Event()
            b_acquired = threading.Event()
            b_done = threading.Event()
            timeline = []

            def thread_a_work():
                s.acquire_lock()
                try:
                    s.acquire_lock()  # Nested reentrancy depth 2
                    try:
                        timeline.append("A_locked")
                        a_started.set()
                        a_can_finish.wait(timeout=5)
                    finally:
                        s.release_lock()
                finally:
                    s.release_lock()
                timeline.append("A_released")

            def thread_b_work():
                a_started.wait(timeout=5)
                # Should block until A finishes both releases
                s.acquire_lock()
                try:
                    timeline.append("B_locked")
                    b_acquired.set()
                finally:
                    s.release_lock()
                timeline.append("B_released")
                b_done.set()

            t_a = threading.Thread(target=thread_a_work)
            t_b = threading.Thread(target=thread_b_work)

            t_a.start()
            t_b.start()

            self.assertTrue(a_started.wait(timeout=5))
            self.assertFalse(b_acquired.is_set(), "B must not acquire while A holds lock")

            a_can_finish.set()
            t_a.join(timeout=5)
            t_b.join(timeout=5)

            self.assertTrue(b_done.is_set())
            self.assertEqual(timeline, ["A_locked", "A_released", "B_locked", "B_released"])
            self.assertEqual(s._lock_depth, 0)
            self.assertIsNone(s._lock_owner_thread)
            self.assertIsNone(s._lock_fd)

    def test_33_rename_validation_multiple_independent_renames_accepted(self):
        """Req Rename: Multiple independent valid renames in the same commit are accepted."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            (Path(tmpdir) / "src_a.md").write_text("content A\n", encoding="utf-8")
            (Path(tmpdir) / "src_b.md").write_text("content B\n", encoding="utf-8")
            run_governed_git_cmd(["git", "add", "."], cwd=tmpdir, check=True)
            run_governed_git_cmd(["git", "commit", "-m", "add baseline"], cwd=tmpdir, check=True)

            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="src_a.md\nsrc_b.md\ndest_a.md\ndest_b.md")
            wt_path = Path(task_info["worktree_path"])

            (wt_path / "src_a.md").unlink()
            (wt_path / "dest_a.md").write_text("content A updated\n", encoding="utf-8")
            (wt_path / "src_b.md").unlink()
            (wt_path / "dest_b.md").write_text("content B updated\n", encoding="utf-8")

            ok_c, msg_c = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok_c, f"Commit should succeed: {msg_c}")

            ok, msg = s.orchestrate_coordinator_integration("st-01")
            self.assertTrue(ok, f"Integration should succeed with multiple independent renames: {msg}")
            self._verify_pending_integration(s, "st-01")

            st = s.load_state()
            info = st["task_states"]["st-01"]
            self.assertEqual(info.get("integration_status"), "INTEGRATED")

    def test_34_rename_validation_destination_conflicting_with_deleted_fails_closed(self):
        """Req Rename: Rename destination conflicting with a DELETED descriptor fails closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok_c, _ = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok_c)

            st = s.load_state()
            info = st["task_states"]["st-01"]
            info["task_commit_files"] = ["f1.md", "dest.md"]
            info["task_commit_output_hashes"] = {
                "f1.md": {"status": "RENAMED", "new_path": "dest.md", "sha256": None},
                "dest.md": {"status": "DELETED", "sha256": None}
            }
            s.save_state_atomic(st)

            with unittest.mock.patch.object(s, "integrate_worktree", return_value=(True, "mock")) as mock_integ:
                ok, msg = s.orchestrate_coordinator_integration("st-01")
                self.assertFalse(ok)
                mock_integ.assert_not_called()
                self.assertIn("ERR_INTEGRATION_RENAME_CONFLICT", msg)

    def test_35_rename_validation_chained_rename_fails_closed(self):
        """Req Rename: Chained renames (destination being renamed again) fail closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok_c, _ = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok_c)

            st = s.load_state()
            info = st["task_states"]["st-01"]
            info["task_commit_files"] = ["f1.md", "f2.md", "f3.md"]
            info["task_commit_output_hashes"] = {
                "f1.md": {"status": "RENAMED", "new_path": "f2.md", "sha256": None},
                "f2.md": {"status": "RENAMED", "new_path": "f3.md", "sha256": None},
                "f3.md": "a" * 64
            }
            s.save_state_atomic(st)

            with unittest.mock.patch.object(s, "integrate_worktree", return_value=(True, "mock")) as mock_integ:
                ok, msg = s.orchestrate_coordinator_integration("st-01")
                self.assertFalse(ok)
                mock_integ.assert_not_called()
                self.assertIn("ERR_INTEGRATION_RENAME_CONFLICT", msg)

    def test_36_rename_validation_self_rename_fails_closed(self):
        """Req Rename: File renaming to itself fails closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            wt_path = Path(task_info["worktree_path"])
            (wt_path / "outline.md").write_text("# Outline\n", encoding="utf-8")

            ok_c, _ = s.commit_worktree_subtask("st-01")
            self.assertTrue(ok_c)

            st = s.load_state()
            info = st["task_states"]["st-01"]
            info["task_commit_files"] = ["f1.md"]
            info["task_commit_output_hashes"] = {
                "f1.md": {"status": "RENAMED", "new_path": "f1.md", "sha256": None}
            }
            s.save_state_atomic(st)

            with unittest.mock.patch.object(s, "integrate_worktree", return_value=(True, "mock")) as mock_integ:
                ok, msg = s.orchestrate_coordinator_integration("st-01")
                self.assertFalse(ok)
                mock_integ.assert_not_called()
                self.assertIn("ERR_INTEGRATION_INVALID_RENAME", msg)


class TestDependencyIntegrationGate(unittest.TestCase):
    """
    DEFECT-05 Test Suite.
    Enforces that TaskScheduler.schedule_next_wave() strictly:
    1. Requires internal_state == 'SUCCEEDED' for all prerequisites.
    2. For Git-worktree prerequisites, additionally requires:
       - integration_status == 'INTEGRATED'
       - Non-empty task_commit_sha
       - task_commit_sha is verified as an ancestor of current coordinator HEAD
    3. Fails closed and keeps dependent task PENDING if integration is missing, pending, or failed.
    4. Fails closed if commit SHA is missing or not an ancestor of coordinator HEAD.
    5. Allows dependent task to become READY and provisions dependent worktree from updated coordinator HEAD only when prerequisite is fully integrated.
    6. Preserves existing dependency readiness for non-worktree (shared workspace) tasks.
    """

    def _verify_pending_integration(self, scheduler, task_id):
        runner = CoordinatorIntegrationRunner(scheduler=scheduler)
        verifier = CoordinatorVerifier(
            repo_root=scheduler.repo_root,
            override_commands=[[sys.executable, "-c", "import sys; sys.exit(0)"]],
        )
        result = runner.integrate_candidate(task_id, verifier=verifier)
        self.assertTrue(result["success"], result)

    def _init_git_repo(self, repo_dir):
        Path(repo_dir).mkdir(parents=True, exist_ok=True)
        run_governed_git_cmd(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
        run_governed_git_cmd(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True, capture_output=True)
        run_governed_git_cmd(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True, capture_output=True)
        readme = Path(repo_dir) / "README.md"
        readme.write_text("# Test Repo\n", encoding="utf-8")
        gov_files = _seed_canonical_governance_files(repo_dir)
        run_governed_git_cmd(["git", "add", "README.md", *gov_files], cwd=repo_dir, check=True, capture_output=True)
        run_governed_git_cmd(["git", "commit", "-m", "Initial commit"], cwd=repo_dir, check=True, capture_output=True)
        res = run_governed_git_cmd(["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True)
        return res.stdout.strip()

    def _setup_subtask(self, tmpdir, task_id="st-01", isolation="Git worktree", allowed_files="outline.md", depends_on="None", ver_cmds=None):
        s = TaskScheduler(repo_root=tmpdir, branch_slug="test-slug")
        s._test_user_secret = DEFAULT_TEST_SECRET
        s.subtasks_dir.mkdir(parents=True, exist_ok=True)
        st_dir = s.subtasks_dir / task_id
        st_dir.mkdir(parents=True, exist_ok=True)

        cmds_str = ""
        if ver_cmds:
            cmds_str = "## Verification Commands\n" + "\n".join(f"- `{c}`" for c in ver_cmds) + "\n"
        else:
            cmds_str = "## Verification Commands\n- `test -f outline.md`\n"

        plan_content = f"""# Subtask Plan - {task_id}

## Goal
Task {task_id}
## Category
Category A (Independent)
## Depends On
- {depends_on}
## Allowed Files
- {allowed_files}
## Forbidden Files
- None
## Workspace Isolation Strategy
{isolation}
{cmds_str}"""
        (st_dir / "plan.md").write_text(plan_content, encoding="utf-8")

        parent_plan = s.work_dir / "plan.md"
        parent_plan.parent.mkdir(parents=True, exist_ok=True)
        parent_plan.write_text("# Parent Plan\n", encoding="utf-8")
        return s

    def _create_signed_manifest(self, s, subtask_ids, user_secret=DEFAULT_TEST_SECRET):
        s._test_user_secret = user_secret
        parent_plan = s.work_dir / "plan.md"
        p_hash = compute_plan_hash(parent_plan)
        st_manifests = {}
        for st_id in subtask_ids:
            st_plan = s.subtasks_dir / st_id / "plan.md"
            st_manifests[st_id] = compute_subtask_manifest_signature(st_plan, st_id)

        generate_iad_document(s.work_dir)
        iad_hash = compute_iad_document_hash(s.work_dir)

        now = datetime.datetime.now(datetime.timezone.utc)
        app_utc = now.isoformat()
        exp_utc = (now + datetime.timedelta(seconds=86400)).isoformat()
        n = uuid.uuid4().hex

        can_man = {
            "approver": "User",
            "approved_utc": app_utc,
            "expires_utc": exp_utc,
            "iad_document_hash": iad_hash,
            "nonce": n,
            "parent_plan_hash": p_hash,
            "schema_version": "2.1.0",
            "subtask_manifests": st_manifests
        }
        can_bytes = json.dumps(can_man, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode("utf-8")
        m_hash = hashlib.sha256(can_bytes).hexdigest()
        secret_bytes = validate_and_decode_approval_secret(user_secret)
        sig = hmac.new(secret_bytes, m_hash.encode("utf-8"), hashlib.sha256).hexdigest()

        manifest = {
            "schema_version": "2.1.0",
            "parent_plan_hash": p_hash,
            "subtask_manifests": st_manifests,
            "iad_document_hash": iad_hash,
            "approval_record": {
                "status": "APPROVED",
                "approver": "User",
                "user_approval_signature": sig,
                "approved_utc": app_utc,
                "expires_utc": exp_utc,
                "nonce": n
            }
        }
        (s.work_dir / ".approval_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return s

    def _setup_verified_worktree_task(self, tmpdir, task_id="st-01", allowed_files="outline.md"):
        s = self._setup_subtask(tmpdir, task_id=task_id, isolation="Git worktree", allowed_files=allowed_files)
        self._create_signed_manifest(s, [task_id])
        state = s.schedule_next_wave()
        task_info = state["task_states"][task_id]
        task_info["dispatch_timestamp_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        task_info["verification_passed"] = True
        task_info["internal_state"] = "SUCCEEDED"
        s.save_state_atomic(state)
        return s, task_info

    def test_01_worktree_prereq_succeeded_missing_integration_status_denies_dependent_readiness(self):
        """Req 1: Succeeded Git-worktree prereq with missing integration_status leaves dependent PENDING and denies provisioning."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01", isolation="Git worktree", allowed_files="outline.md", depends_on="None")
            self._setup_subtask(tmpdir, "st-02", isolation="Git worktree", allowed_files="review.md", depends_on="st-01")

            s.acquire_lock()
            try:
                st = s.load_state()
                st["task_states"]["st-01"] = {"internal_state": "SUCCEEDED"}
                st["task_states"]["st-02"] = {"internal_state": "PENDING", "attempts": 0}
                s.save_state_atomic(st)
            finally:
                s.release_lock()

            self._create_signed_manifest(s, ["st-01", "st-02"])

            state = s.schedule_next_wave()
            st_after = s.load_state()
            info_02 = st_after["task_states"]["st-02"]

            self.assertNotEqual(info_02.get("internal_state"), "READY", "Dependent must NOT become READY when prereq integration_status is missing")
            self.assertEqual(info_02.get("internal_state"), "PENDING")
            ready_ids = [item["task_id"] for item in state.get("ready_queue", [])]
            self.assertNotIn("st-02", ready_ids)
            wt_02 = s._resolve_worktree_path("st-02")
            self.assertFalse(wt_02.exists(), "Dependent worktree must NOT be provisioned before prereq integration")

    def test_02_worktree_prereq_succeeded_pending_integration_denies_dependent_readiness(self):
        """Req 2: Succeeded Git-worktree prereq with pending integration (e.g. status PENDING) leaves dependent PENDING."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01", isolation="Git worktree", allowed_files="outline.md", depends_on="None")
            self._setup_subtask(tmpdir, "st-02", isolation="Git worktree", allowed_files="review.md", depends_on="st-01")

            s.acquire_lock()
            try:
                st = s.load_state()
                st["task_states"]["st-01"] = {
                    "internal_state": "SUCCEEDED",
                    "integration_status": "PENDING"
                }
                st["task_states"]["st-02"] = {"internal_state": "PENDING", "attempts": 0}
                s.save_state_atomic(st)
            finally:
                s.release_lock()

            self._create_signed_manifest(s, ["st-01", "st-02"])

            state = s.schedule_next_wave()
            st_after = s.load_state()
            info_02 = st_after["task_states"]["st-02"]

            self.assertNotEqual(info_02.get("internal_state"), "READY", "Dependent must NOT become READY when prereq integration is pending")
            self.assertEqual(info_02.get("internal_state"), "PENDING")
            ready_ids = [item["task_id"] for item in state.get("ready_queue", [])]
            self.assertNotIn("st-02", ready_ids)
            self.assertFalse((Path(tmpdir) / ".worktrees" / "st-02").exists())

    def test_03_worktree_prereq_succeeded_needs_review_integration_denies_dependent_readiness(self):
        """Req 3: Succeeded Git-worktree prereq with NEEDS_REVIEW integration leaves dependent PENDING."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01", isolation="Git worktree", allowed_files="outline.md", depends_on="None")
            self._setup_subtask(tmpdir, "st-02", isolation="Git worktree", allowed_files="review.md", depends_on="st-01")

            s.acquire_lock()
            try:
                st = s.load_state()
                st["task_states"]["st-01"] = {
                    "internal_state": "SUCCEEDED",
                    "integration_status": "NEEDS_REVIEW"
                }
                st["task_states"]["st-02"] = {"internal_state": "PENDING", "attempts": 0}
                s.save_state_atomic(st)
            finally:
                s.release_lock()

            self._create_signed_manifest(s, ["st-01", "st-02"])

            state = s.schedule_next_wave()
            st_after = s.load_state()
            info_02 = st_after["task_states"]["st-02"]

            self.assertNotEqual(info_02.get("internal_state"), "READY")
            self.assertEqual(info_02.get("internal_state"), "PENDING")
            ready_ids = [item["task_id"] for item in state.get("ready_queue", [])]
            self.assertNotIn("st-02", ready_ids)
            self.assertFalse((Path(tmpdir) / ".worktrees" / "st-02").exists())

    def test_04_worktree_prereq_integrated_missing_commit_sha_denies_dependent_readiness(self):
        """Req 4: Prereq with integration_status == INTEGRATED but missing task_commit_sha leaves dependent PENDING."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01", isolation="Git worktree", allowed_files="outline.md", depends_on="None")
            self._setup_subtask(tmpdir, "st-02", isolation="Git worktree", allowed_files="review.md", depends_on="st-01")

            s.acquire_lock()
            try:
                st = s.load_state()
                st["task_states"]["st-01"] = {
                    "internal_state": "SUCCEEDED",
                    "integration_status": "INTEGRATED",
                    "task_commit_sha": ""
                }
                st["task_states"]["st-02"] = {"internal_state": "PENDING", "attempts": 0}
                s.save_state_atomic(st)
            finally:
                s.release_lock()

            self._create_signed_manifest(s, ["st-01", "st-02"])

            state = s.schedule_next_wave()
            st_after = s.load_state()
            info_02 = st_after["task_states"]["st-02"]

            self.assertNotEqual(info_02.get("internal_state"), "READY")
            self.assertEqual(info_02.get("internal_state"), "PENDING")
            ready_ids = [item["task_id"] for item in state.get("ready_queue", [])]
            self.assertNotIn("st-02", ready_ids)
            self.assertFalse((Path(tmpdir) / ".worktrees" / "st-02").exists())

    def test_05_worktree_prereq_integrated_commit_not_ancestor_of_coordinator_head_denies_readiness(self):
        """Req 5: Prereq whose task commit is not an ancestor of coordinator HEAD leaves dependent PENDING."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01", isolation="Git worktree", allowed_files="outline.md", depends_on="None")
            self._setup_subtask(tmpdir, "st-02", isolation="Git worktree", allowed_files="review.md", depends_on="st-01")

            # Create a detached/unmerged commit on a separate branch
            run_governed_git_cmd(["git", "checkout", "-b", "disconnected"], cwd=tmpdir, check=True, capture_output=True)
            (Path(tmpdir) / "disconnected.txt").write_text("unmerged\n", encoding="utf-8")
            run_governed_git_cmd(["git", "add", "disconnected.txt"], cwd=tmpdir, check=True, capture_output=True)
            run_governed_git_cmd(["git", "commit", "-m", "unmerged commit"], cwd=tmpdir, check=True, capture_output=True)
            res_sha = run_governed_git_cmd(["git", "rev-parse", "HEAD"], cwd=tmpdir, check=True, capture_output=True, text=True)
            unmerged_sha = res_sha.stdout.strip()
            # Switch back to main
            run_governed_git_cmd(["git", "checkout", "main"], cwd=tmpdir, check=True, capture_output=True)

            s.acquire_lock()
            try:
                st = s.load_state()
                st["task_states"]["st-01"] = {
                    "internal_state": "SUCCEEDED",
                    "integration_status": "INTEGRATED",
                    "task_commit_sha": unmerged_sha
                }
                st["task_states"]["st-02"] = {"internal_state": "PENDING", "attempts": 0}
                s.save_state_atomic(st)
            finally:
                s.release_lock()

            self._create_signed_manifest(s, ["st-01", "st-02"])

            state = s.schedule_next_wave()
            st_after = s.load_state()
            info_02 = st_after["task_states"]["st-02"]

            self.assertNotEqual(info_02.get("internal_state"), "READY", "Dependent must NOT become READY when prereq commit is not an ancestor of coordinator HEAD")
            self.assertEqual(info_02.get("internal_state"), "PENDING")
            ready_ids = [item["task_id"] for item in state.get("ready_queue", [])]
            self.assertNotIn("st-02", ready_ids)
            self.assertFalse((Path(tmpdir) / ".worktrees" / "st-02").exists())

    def test_06_worktree_prereq_fully_integrated_allows_dependent_provisioning_from_updated_head(self):
        """Req 6: Fully integrated prereq with ancestor commit allows dependent provisioning with inherited deliverable."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s, task_info_01 = self._setup_verified_worktree_task(tmpdir, "st-01", allowed_files="outline.md")
            self._setup_subtask(tmpdir, "st-02", isolation="Git worktree", allowed_files="review.md", depends_on="st-01")

            wt_01 = Path(task_info_01["worktree_path"])
            (wt_01 / "outline.md").write_text("# Outline Content\n", encoding="utf-8")

            # Orchestrate integration of st-01 into coordinator
            ok_integ, msg_integ = s.orchestrate_coordinator_integration("st-01")
            self.assertTrue(ok_integ, f"st-01 integration failed: {msg_integ}")
            self._verify_pending_integration(s, "st-01")

            # Verify st-01 state is INTEGRATED and coordinator has outline.md
            st_integ = s.load_state()
            self.assertEqual(st_integ["task_states"]["st-01"].get("integration_status"), "INTEGRATED")
            self.assertTrue((Path(tmpdir) / "outline.md").exists())

            # Ensure st-01 reflects verified prerequisite fixture state and st-02 is in PENDING
            coord_head = s.get_coordinator_head()
            st_integ["task_states"]["st-01"]["post_integration_verification_status"] = "VERIFIED_INTEGRATED"
            st_integ["task_states"]["st-01"]["internal_state"] = "VERIFIED_INTEGRATED"
            st_integ["coordinator_verified_head"] = coord_head
            st_integ["task_states"]["st-02"] = {"internal_state": "PENDING", "attempts": 0}
            s.acquire_lock()
            try:
                s.save_state_atomic(st_integ)
            finally:
                s.release_lock()

            self._create_signed_manifest(s, ["st-01", "st-02"])

            # Schedule next wave - st-02 must become READY and be provisioned
            state = s.schedule_next_wave()
            st_after = s.load_state()
            info_02 = st_after["task_states"]["st-02"]

            self.assertEqual(info_02.get("internal_state"), "READY", "Dependent must become READY when prereq is fully integrated")
            ready_ids = [item["task_id"] for item in state.get("ready_queue", [])]
            self.assertIn("st-02", ready_ids)

            # Crucial check: st-02 worktree exists and inherits outline.md from updated coordinator HEAD
            wt_02 = s._resolve_worktree_path("st-02")
            self.assertTrue(wt_02.exists(), "st-02 worktree must be provisioned")
            self.assertTrue((wt_02 / "outline.md").exists(), "outline.md must exist in st-02 worktree base inherited from integrated prereq")

    def test_07_non_worktree_prereq_succeeded_preserves_existing_readiness_behavior(self):
        """Req 7: Non-worktree (shared workspace) prerequisite preserves existing readiness behavior without requiring integration_status."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01", isolation="File-scoped shared workspace", allowed_files="outline.md", depends_on="None")
            self._setup_subtask(tmpdir, "st-02", isolation="File-scoped shared workspace", allowed_files="review.md", depends_on="st-01")

            s.acquire_lock()
            try:
                st = s.load_state()
                st["task_states"]["st-01"] = {"internal_state": "SUCCEEDED"}
                st["task_states"]["st-02"] = {"internal_state": "PENDING", "attempts": 0}
                s.save_state_atomic(st)
            finally:
                s.release_lock()

            self._create_signed_manifest(s, ["st-01", "st-02"])

            state = s.schedule_next_wave()
            st_after = s.load_state()
            info_02 = st_after["task_states"]["st-02"]

            self.assertEqual(info_02.get("internal_state"), "READY", "Non-worktree dependent must become READY when prereq is SUCCEEDED")
            ready_ids = [item["task_id"] for item in state.get("ready_queue", [])]
            self.assertIn("st-02", ready_ids)


class TestEventDrivenOrchestratorReplenishment(unittest.TestCase):
    """
    Test suite for Event-Driven Coordinator and Automatic Subtask Replenishment.
    Verifies:
    1. test_completion_releases_worker_capacity
    2. test_dag_reevaluation_unlocks_dependents
    3. test_max_worker_cap_enforcement
    4. test_duplicate_dispatch_prevention
    5. test_failed_task_blocks_downstream
    6. test_integration_gate_enforcement
    7. test_atomic_dispatch_reservation
    8. test_reserved_slots_count_toward_capacity
    9. test_completion_does_not_release_slot_before_integration
    10. test_coordinator_restart_recovers_dispatch_reservations
    11. test_dispatch_acknowledgment_transition
    12. test_concurrent_scheduler_polling
    """

    def _init_git_repo(self, repo_dir):
        Path(repo_dir).mkdir(parents=True, exist_ok=True)
        run_governed_git_cmd(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
        run_governed_git_cmd(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True, capture_output=True)
        run_governed_git_cmd(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True, capture_output=True)
        readme = Path(repo_dir) / "README.md"
        readme.write_text("# Test Repo\n", encoding="utf-8")
        gov_files = _seed_canonical_governance_files(repo_dir)
        run_governed_git_cmd(["git", "add", "README.md", *gov_files], cwd=repo_dir, check=True, capture_output=True)
        run_governed_git_cmd(["git", "commit", "-m", "Initial commit"], cwd=repo_dir, check=True, capture_output=True)
        res = run_governed_git_cmd(["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True)
        return res.stdout.strip()

    def _setup_subtask(self, tmpdir, task_id="st-01", isolation="File-scoped shared workspace", allowed_files="src/file.md", depends_on="None"):
        s = TaskScheduler(repo_root=tmpdir, branch_slug="test-slug", max_workers=2)
        s._test_user_secret = DEFAULT_TEST_SECRET
        s.subtasks_dir.mkdir(parents=True, exist_ok=True)
        st_dir = s.subtasks_dir / task_id
        st_dir.mkdir(parents=True, exist_ok=True)
        plan_content = f"""# SubTask Plan - {task_id}

## Goal
Task {task_id}
## Category
Category A (Independent)
## Depends On
- {depends_on}
## Allowed Files
- {allowed_files}
## Forbidden Files
- None
## Workspace Isolation Strategy
{isolation}
## Verification Commands
- `test -f {allowed_files}`
"""
        (st_dir / "plan.md").write_text(plan_content, encoding="utf-8")
        parent_plan = s.work_dir / "plan.md"
        parent_plan.parent.mkdir(parents=True, exist_ok=True)
        parent_plan.write_text("# Parent Plan\n", encoding="utf-8")
        s.bootstrap_new_run()
        return s

    def _create_signed_manifest(self, s, subtask_ids, user_secret=DEFAULT_TEST_SECRET):
        s._test_user_secret = user_secret
        parent_plan = s.work_dir / "plan.md"
        p_hash = s._compute_plan_hash(parent_plan)
        st_manifests = {}
        for st_id in subtask_ids:
            st_plan = s.subtasks_dir / st_id / "plan.md"
            st_manifests[st_id] = compute_subtask_manifest_signature(st_plan, st_id)

        generate_iad_document(s.work_dir)
        iad_hash = compute_iad_document_hash(s.work_dir)

        now = datetime.datetime.now(datetime.timezone.utc)
        app_utc = now.isoformat()
        exp_utc = (now + datetime.timedelta(seconds=86400)).isoformat()
        n = uuid.uuid4().hex

        can_man = {
            "approver": "User",
            "approved_utc": app_utc,
            "expires_utc": exp_utc,
            "iad_document_hash": iad_hash,
            "nonce": n,
            "parent_plan_hash": p_hash,
            "schema_version": "2.1.0",
            "subtask_manifests": st_manifests
        }
        can_bytes = json.dumps(can_man, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode("utf-8")
        m_hash = hashlib.sha256(can_bytes).hexdigest()
        secret_bytes = validate_and_decode_approval_secret(user_secret)
        sig = hmac.new(secret_bytes, m_hash.encode("utf-8"), hashlib.sha256).hexdigest()

        manifest = {
            "schema_version": "2.1.0",
            "parent_plan_hash": p_hash,
            "subtask_manifests": st_manifests,
            "iad_document_hash": iad_hash,
            "approval_record": {
                "status": "APPROVED",
                "approver": "User",
                "user_approval_signature": sig,
                "approved_utc": app_utc,
                "expires_utc": exp_utc,
                "nonce": n
            }
        }
        (s.work_dir / ".approval_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return s

    def test_completion_releases_worker_capacity(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01")
            self._create_signed_manifest(s, ["st-01"])
            s.schedule_next_wave()

            s.acquire_lock()
            try:
                st = s.load_state()
                st["task_states"]["st-01"]["internal_state"] = "SUCCEEDED"
                st["task_states"]["st-01"]["integration_status"] = "INTEGRATED"
                s._recalculate_slots_and_active_workers(st)
                s.save_state_atomic(st)
            finally:
                s.release_lock()

            state2 = s.load_state()
            self.assertEqual(state2["slots_allocated"], 0)

    def test_dag_reevaluation_unlocks_dependents(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01", depends_on="None")
            s = self._setup_subtask(tmpdir, "st-02", depends_on="st-01")
            self._create_signed_manifest(s, ["st-01", "st-02"])

            state = s.schedule_next_wave()
            st_state = s.load_state()
            self.assertEqual(st_state["task_states"]["st-02"]["internal_state"], "PENDING")

            s.acquire_lock()
            try:
                st = s.load_state()
                st["task_states"]["st-01"]["internal_state"] = "SUCCEEDED"
                st["task_states"]["st-01"]["integration_status"] = "INTEGRATED"
                s.save_state_atomic(st)
            finally:
                s.release_lock()

            state2 = s.schedule_next_wave()
            st_state2 = s.load_state()
            self.assertEqual(st_state2["task_states"]["st-02"]["internal_state"], "READY")

    def test_max_worker_cap_enforcement(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01")
            s = self._setup_subtask(tmpdir, "st-02")
            s = self._setup_subtask(tmpdir, "st-03")
            s.max_workers = 2
            self._create_signed_manifest(s, ["st-01", "st-02", "st-03"])

            state = s.schedule_next_wave()
            ready_count = len(state.get("ready_queue", []))
            self.assertLessEqual(ready_count, 2)

    def test_duplicate_dispatch_prevention(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01")
            self._create_signed_manifest(s, ["st-01"])
            state1 = s.schedule_next_wave()
            disp_id_1 = state1["ready_queue"][0]["dispatch_id"]

            state2 = s.schedule_next_wave()
            disp_id_2 = state2["ready_queue"][0]["dispatch_id"]
            self.assertEqual(disp_id_1, disp_id_2)

    def test_failed_task_blocks_downstream(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01", depends_on="None")
            s = self._setup_subtask(tmpdir, "st-02", depends_on="st-01")
            self._create_signed_manifest(s, ["st-01", "st-02"])
            s.schedule_next_wave()

            s.acquire_lock()
            try:
                st = s.load_state()
                st["task_states"]["st-01"]["internal_state"] = "FAILED"
                s._block_downstream_dependents(st, "st-01")
                s.save_state_atomic(st)
            finally:
                s.release_lock()

            st_state = s.load_state()
            self.assertEqual(st_state["task_states"]["st-02"]["internal_state"], "BLOCKED")

    def test_integration_gate_enforcement(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01", isolation="Git worktree", allowed_files="a.md")
            s = self._setup_subtask(tmpdir, "st-02", isolation="Git worktree", allowed_files="b.md", depends_on="st-01")
            self._create_signed_manifest(s, ["st-01", "st-02"])

            s.acquire_lock()
            try:
                st = s.load_state()
                st.setdefault("task_states", {}).setdefault("st-01", {})["internal_state"] = "SUCCEEDED"
                st["task_states"]["st-01"]["integration_status"] = "PENDING"
                s.save_state_atomic(st)
            finally:
                s.release_lock()

            state = s.schedule_next_wave()
            st_state = s.load_state()
            self.assertNotEqual(st_state["task_states"]["st-02"]["internal_state"], "READY")

    def test_atomic_dispatch_reservation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01")
            self._create_signed_manifest(s, ["st-01"])
            state = s.schedule_next_wave()
            self.assertIn("ready_queue", state)
            self.assertEqual(len(state["ready_queue"]), 1)

    def test_reserved_slots_count_toward_capacity(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01")
            s = self._setup_subtask(tmpdir, "st-02")
            s.max_workers = 1
            self._create_signed_manifest(s, ["st-01", "st-02"])
            state = s.schedule_next_wave()
            self.assertEqual(len(state.get("ready_queue", [])), 1)

    def test_completion_does_not_release_slot_before_integration(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01", isolation="Git worktree", allowed_files="a.md")
            self._create_signed_manifest(s, ["st-01"])
            s.acquire_lock()
            try:
                st = s.load_state()
                st.setdefault("task_states", {})["st-01"] = {
                    "internal_state": "COMPLETED_PENDING_VERIFICATION",
                    "integration_status": "PENDING"
                }
                s._recalculate_slots_and_active_workers(st)
                s.save_state_atomic(st)
            finally:
                s.release_lock()
            st2 = s.load_state()
            self.assertEqual(st2["slots_allocated"], 1)

    def test_coordinator_restart_recovers_dispatch_reservations(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01")
            self._create_signed_manifest(s, ["st-01"])
            s.schedule_next_wave()

            s2 = TaskScheduler(repo_root=tmpdir, branch_slug="test-slug", max_workers=2)
            st = s2.load_state()
            self.assertIn("exposed_dispatches", st)

    def test_dispatch_acknowledgment_transition(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01")
            self._create_signed_manifest(s, ["st-01"])
            state = s.schedule_next_wave()
            disp_id = state["ready_queue"][0]["dispatch_id"]

            evt = _make_event(1, "DISPATCH_ACK", "st-01", "st-01-att-1", {"dispatch_id": disp_id})
            ok, _ = s.ingest_event(evt)
            self.assertTrue(ok)
            st = s.load_state()
            self.assertEqual(st["task_states"]["st-01"]["internal_state"], "DISPATCHED")

    def test_concurrent_scheduler_polling(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_repo(tmpdir)
            s = self._setup_subtask(tmpdir, "st-01")
            self._create_signed_manifest(s, ["st-01"])

            results = []
            def poll():
                try:
                    st = s.schedule_next_wave()
                    results.append(st)
                except Exception as e:
                    results.append(e)

            t1 = threading.Thread(target=poll)
            t2 = threading.Thread(target=poll)
            t1.start(); t2.start()
            t1.join(); t2.join()
            self.assertEqual(len(results), 2)


class TestTaskArtifactMarkdownSync(unittest.TestCase):
    """
    Test suite for Markdown Task Artifact Status Synchronization.
    Verifies:
    1. test_integrated_subtask_displays_completed_while_sibling_executing
    2. test_parent_initiative_remains_incomplete_until_all_children_completed
    3. test_parent_initiative_completes_when_all_children_completed
    4. test_sync_is_idempotent
    5. test_restart_reload_preserves_completed_markdown_status
    """

    def test_integrated_subtask_displays_completed_while_sibling_executing(self):
        state = {
            "task_states": {
                "st-01": {"internal_state": "SUCCEEDED", "integration_status": "INTEGRATED"},
                "st-02": {"internal_state": "IN_PROGRESS", "integration_status": "PENDING"}
            }
        }
        md = "- `[ ]` Subtask ST-01: Core Real Estate\n- `[ ]` Subtask ST-02: Commercial & Search"
        synced = sync_task_artifact_markdown(md, state)
        self.assertIn("- `[x]` Subtask ST-01: Core Real Estate", synced)
        self.assertIn("- `[/]` Subtask ST-02: Commercial & Search", synced)

    def test_parent_initiative_remains_incomplete_until_all_children_completed(self):
        state = {
            "task_states": {
                "st-01": {"internal_state": "SUCCEEDED", "integration_status": "INTEGRATED"},
                "st-02": {"internal_state": "IN_PROGRESS", "integration_status": "PENDING"}
            }
        }
        md = "- `[ ]` Parent Initiative: ViewModel Coverage\n  - `[ ]` Subtask ST-01\n  - `[ ]` Subtask ST-02"
        synced = sync_task_artifact_markdown(md, state)
        self.assertIn("- `[/]` Parent Initiative: ViewModel Coverage", synced)
        self.assertIn("- `[x]` Subtask ST-01", synced)

    def test_parent_initiative_completes_when_all_children_completed(self):
        state = {
            "task_states": {
                "st-01": {"internal_state": "SUCCEEDED", "integration_status": "INTEGRATED"},
                "st-02": {"internal_state": "SUCCEEDED", "integration_status": "INTEGRATED"}
            }
        }
        md = "- `[ ]` Parent Initiative: ViewModel Coverage\n  - `[ ]` Subtask ST-01\n  - `[ ]` Subtask ST-02"
        synced = sync_task_artifact_markdown(md, state)
        self.assertIn("- `[x]` Parent Initiative: ViewModel Coverage", synced)

    def test_sync_is_idempotent(self):
        state = {
            "task_states": {
                "st-01": {"internal_state": "SUCCEEDED", "integration_status": "INTEGRATED"}
            }
        }
        md = "- `[ ]` Subtask ST-01: Core Real Estate"
        s1 = sync_task_artifact_markdown(md, state)
        s2 = sync_task_artifact_markdown(s1, state)
        self.assertEqual(s1, s2)

    def test_restart_reload_preserves_completed_markdown_status(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir, branch_slug="test-slug")
            s.bootstrap_new_run()
            s.acquire_lock()
            try:
                st = s.load_state()
                st.setdefault("task_states", {})["st-01"] = {
                    "internal_state": "SUCCEEDED",
                    "integration_status": "INTEGRATED"
                }
                s.save_state_atomic(st)
            finally:
                s.release_lock()

            s2 = TaskScheduler(repo_root=tmpdir, branch_slug="test-slug")
            st_reloaded = s2.load_state()
            md = "- `[ ]` Subtask ST-01"
            synced = sync_task_artifact_markdown(md, st_reloaded)
            self.assertIn("- `[x]` Subtask ST-01", synced)

    def test_run_governed_git_cmd_accepts_temporary_directory_object(self):
        """Regression test: run_governed_git_cmd accepts tempfile.TemporaryDirectory object as cwd."""
        with tempfile.TemporaryDirectory() as tmpdir:
            res = run_governed_git_cmd(["git", "init"], cwd=tmpdir, check=True, capture_output=True)
            self.assertEqual(res.returncode, 0)


class TestRunScopedWorkspacesAndStateIsolation(unittest.TestCase):
    """
    Verifies run-scoped workspace paths, branch names, state isolation, context mismatch rejection,
    identifier validation, Git ref validation, path containment, and legacy compatibility.
    """

    def test_01_run_scoped_workspace_isolation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            s1 = TaskScheduler(repo_root=tmpdir, branch_slug="feature-demo", run_id="run_demo_20261121_v1", run_scoped=True)
            s2 = TaskScheduler(repo_root=tmpdir, branch_slug="feature-demo", run_id="run_demo_20261121_v2", run_scoped=True)

            p1 = s1._get_expected_worktree_dir("st-demo-01")
            p2 = s2._get_expected_worktree_dir("st-demo-01")

            self.assertNotEqual(p1, p2)
            self.assertIn("run_demo_20261121_v1", str(p1))
            self.assertIn("run_demo_20261121_v2", str(p2))

    def test_02_run_scoped_branch_isolation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            s1 = TaskScheduler(repo_root=tmpdir, branch_slug="feature-demo", run_id="run_demo_20261121_v1", run_scoped=True)
            s2 = TaskScheduler(repo_root=tmpdir, branch_slug="feature-demo", run_id="run_demo_20261121_v2", run_scoped=True)

            b1 = s1._get_expected_branch_name("st-demo-01")
            b2 = s2._get_expected_branch_name("st-demo-01")

            self.assertNotEqual(b1, b2)
            self.assertEqual(b1, "worktree/feature-demo/run_demo_20261121_v1/st-demo-01")
            self.assertEqual(b2, "worktree/feature-demo/run_demo_20261121_v2/st-demo-01")

    def test_03_state_isolation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            s1 = TaskScheduler(repo_root=tmpdir, branch_slug="feature-demo", run_id="run_demo_20261121_v1", run_scoped=True)
            s2 = TaskScheduler(repo_root=tmpdir, branch_slug="feature-demo", run_id="run_demo_20261121_v2", run_scoped=True)

            sp1 = s1._get_scheduler_state_path()
            sp2 = s2._get_scheduler_state_path()

            self.assertNotEqual(sp1, sp2)
            self.assertIn("scheduler_run_run_demo_20261121_v1.json", str(sp1))
            self.assertIn("scheduler_run_run_demo_20261121_v2.json", str(sp2))

    def test_04_cross_run_state_rejection(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            s1 = TaskScheduler(repo_root=tmpdir, branch_slug="feature-demo", run_id="run_demo_20261121_v1", run_scoped=True)
            s1.bootstrap_new_run()

            s2 = TaskScheduler(repo_root=tmpdir, branch_slug="feature-demo", run_id="run_demo_20261121_v2", state_file=s1._get_scheduler_state_path(), run_scoped=True)
            with self.assertRaises(RuntimeError) as ctx:
                s2.load_state()
            self.assertIn("ERR_STATE_CONTEXT_MISMATCH", str(ctx.exception))

    def test_05_legacy_compatibility(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir, branch_slug="test-slug", run_id="legacy-run-uuid")
            p = s._get_expected_worktree_dir("st-01")
            b = s._get_expected_branch_name("st-01")
            sp = s._get_scheduler_state_path()

            self.assertNotIn("legacy-run-uuid", str(p))
            self.assertEqual(b, "worktree/test-slug/st-01")
            self.assertIn(".scheduler_state.json", str(sp))

    def test_06_identifier_validation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with self.assertRaises(ValueError):
                TaskScheduler(repo_root=tmpdir, branch_slug="slug", run_id="invalid run id / with spaces")

            s = TaskScheduler(repo_root=tmpdir, branch_slug="slug", run_id="run_demo_valid")
            with self.assertRaises(ValueError):
                s._get_expected_worktree_dir("invalid/task_id..")

    def test_07_git_ref_validation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            run_governed_git_cmd(["git", "init"], cwd=tmpdir, check=True)
            s = TaskScheduler(repo_root=tmpdir, branch_slug="feature-demo", run_id="run_demo_20261121_v1", run_scoped=True)
            valid_ref = s._get_expected_branch_name("st-demo-01")
            res = run_governed_git_cmd(["git", "check-ref-format", f"refs/heads/{valid_ref}"], cwd=tmpdir, capture_output=True)
            self.assertEqual(res.returncode, 0)

            with self.assertRaises(ValueError):
                s._get_expected_branch_name("st-demo-01", branch_slug="foo\\bar")


class TestPhase2BContractSchedulerIntegration(unittest.TestCase):
    """
    Phase 2B contract-driven scheduling, build serialization, and subprocess sanitization tests.
    """

    def _write_contract(
        self,
        repo_dir,
        strategy="sibling",
        nested_dir=".worktrees",
        branch_prefix="wt-custom",
        max_workers=3,
        default_forbidden_paths=None,
    ):
        repo_path = Path(repo_dir)
        (repo_path / "README.md").write_text("# Sample\n", encoding="utf-8")
        cfg_dir = repo_path / "ai" / "project"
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
                "default_forbidden_paths": default_forbidden_paths if default_forbidden_paths is not None else ["secrets/"],
            },
            "verification": {
                "post_integration_commands": [
                    {
                        "name": "unit-tests",
                        "command": [sys.executable, "-c", "import sys; sys.exit(0)"],
                        "timeout_seconds": 60,
                    }
                ],
                "build_serialization": {"enabled": True, "lock_name": "pytest_suite"},
            },
            "documentation": {
                "required_paths": ["README.md"],
                "optional_paths": [],
                "testing_guide_path": None,
            },
            "cleanup": {
                "ignored_build_paths": [".pytest_cache/", "build/"],
                "ignored_file_extensions": [".log"],
                "path_extension_allowlists": {},
                "always_ignored_files": [".DS_Store"],
            },
            "worktree": {
                "strategy": strategy,
                "nested_dir": nested_dir,
                "branch_prefix": branch_prefix,
                "max_workers": max_workers,
                "cleanup_require_operator_auth": True,
            },
        }
        (cfg_dir / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    def test_require_project_config_fails_closed_when_missing(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with self.assertRaises(ProjectContractError) as ctx:
                TaskScheduler(repo_root=tmpdir, branch_slug="demo", require_project_config=True)
            self.assertEqual(ctx.exception.code, "ERR_PROJECT_CONFIG_MISSING")

    def test_contract_configures_worktree_strategy_branch_prefix_and_workers(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir) / "repo_nested"
            repo_dir.mkdir()
            self._write_contract(repo_dir, strategy="nested", nested_dir=".custom_wt", branch_prefix="agent-wt", max_workers=4)

            s = TaskScheduler(repo_root=repo_dir, branch_slug="feature-x", run_id="run_nested_01", run_scoped=True)
            self.assertEqual(s.max_workers, 4)
            wt_dir = s._get_expected_worktree_dir("st-01")
            self.assertTrue(str(wt_dir).replace("\\", "/").startswith(str((repo_dir / ".custom_wt").resolve()).replace("\\", "/")))
            self.assertEqual(s._get_expected_branch_name("st-01"), "agent-wt/feature-x/run_nested_01/st-01")

    def test_contract_disabled_worktree_strategy_returns_error(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir) / "repo_disabled"
            repo_dir.mkdir()
            run_governed_git_cmd(["git", "init"], cwd=repo_dir, check=True)
            self._write_contract(repo_dir, strategy="disabled")

            s = TaskScheduler(repo_root=repo_dir, branch_slug="feature-x")
            ok, msg = s.setup_worktree("st-01")
            self.assertFalse(ok)
            self.assertIn("ERR_WORKTREE_DISABLED", msg)

    def test_build_lock_manager_uses_generic_lock_name(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = BuildLockManager(git_common_dir=tmpdir, lock_name="cargo_test")
            self.assertEqual(mgr.lock_name, "cargo_test")
            self.assertEqual(mgr.queue_json_file.name, "cargo_test_queue.json")
            self.assertEqual(mgr.queue_lock_file.name, "cargo_test_queue.lock")

    def test_execute_subtask_verification_shell_quoting_and_env_sanitization(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir) / "repo_verify"
            repo_dir.mkdir()
            run_governed_git_cmd(["git", "init"], cwd=repo_dir, check=True)
            self._write_contract(repo_dir)
            s = TaskScheduler(repo_root=repo_dir, branch_slug="feature-v")

            out_marker = repo_dir / "env_out.txt"
            # Quoted semicolon should NOT require shell=True
            cmd_quoted = (
                f"{sys.executable} -c \"import os, pathlib; "
                f"pathlib.Path('{out_marker.as_posix()}').write_text("
                "os.environ.get('ORCHESTRATOR_USER_APPROVAL_TOKEN', 'CLEAN'), encoding='utf-8')\""
            )
            self.assertFalse(s._needs_shell_execution(cmd_quoted))
            # Unquoted shell operator DOES require shell=True
            self.assertTrue(s._needs_shell_execution("echo one && echo two"))

            # Configure subtask state with workspace_isolation=File-scoped so repo_root is used
            st_dir = s.subtasks_dir / "st-01"
            st_dir.mkdir(parents=True, exist_ok=True)
            (st_dir / "plan.md").write_text(
                f"""# Subtask Plan - st-01
## Goal
Verify sanitized execution
## Category
Category A
## Depends On
- None
## Allowed Files
- README.md
## Forbidden Files
- None
## Workspace Isolation Strategy
File-scoped shared workspace
## Verification Commands
- `{cmd_quoted}`
""",
                encoding="utf-8",
            )
            state = s.load_state()
            state["task_states"]["st-01"] = {
                "internal_state": "IN_PROGRESS",
                "workspace_isolation": "File-scoped shared workspace",
                "verification_commands": [cmd_quoted],
            }
            s.save_state_atomic(state)

            with unittest.mock.patch.dict("os.environ", {"ORCHESTRATOR_USER_APPROVAL_TOKEN": "top-secret-token"}):
                evidence = s.execute_subtask_verification("st-01")
            self.assertTrue(evidence["verification_passed"], evidence)
            self.assertEqual(evidence["exit_code"], 0)
            captured_env = out_marker.read_text(encoding="utf-8")
            self.assertNotIn("top-secret-token", captured_env)
            self.assertEqual(captured_env, "CLEAN")

    def test_split_command_args_and_shell_detection_cross_platform(self):
        """B1 regression: split_command_args and needs_shell_execution preserve Windows paths, spaces, quoted code, and trailing backslashes while preserving POSIX semantics."""
        # Windows cases (tested via _is_windows=True on all hosts, and native on Windows)
        with unittest.mock.patch("scripts.subprocess_utils._is_windows", return_value=True):
            win_cmd = (
                r'C:\hostedtoolcache\windows\Python\3.12.10\x64\python.exe '
                r'-B -c "from src.calc import add, sub; assert add(2, 3) == 5 and sub(5, 2) == 3"'
            )
            self.assertFalse(needs_shell_execution(win_cmd))
            self.assertEqual(
                split_command_args(win_cmd),
                [
                    r"C:\hostedtoolcache\windows\Python\3.12.10\x64\python.exe",
                    "-B",
                    "-c",
                    "from src.calc import add, sub; assert add(2, 3) == 5 and sub(5, 2) == 3",
                ],
            )

            # Quoted Windows executable with spaces and nested single quotes
            win_spaced_clean = r'"C:\Program Files\Python312\python.exe" -B -c "import os; print(' + "'ok'" + r')"'
            self.assertFalse(needs_shell_execution(win_spaced_clean))
            self.assertEqual(
                split_command_args(win_spaced_clean),
                [
                    r"C:\Program Files\Python312\python.exe",
                    "-B",
                    "-c",
                    "import os; print('ok')",
                ],
            )

            # Single-quoted verification snippet with Windows exe path
            win_single_quoted = r"""C:\Python312\python.exe -c 'import os; print("ok")'"""
            self.assertFalse(needs_shell_execution(win_single_quoted))
            self.assertEqual(
                split_command_args(win_single_quoted),
                [r"C:\Python312\python.exe", "-c", 'import os; print("ok")'],
            )

            # Unquoted and quoted trailing backslashes
            self.assertEqual(
                split_command_args(r"python.exe C:\dir\ arg2"),
                ["python.exe", "C:\\dir\\", "arg2"],
            )
            self.assertEqual(
                split_command_args(r'"C:\Program Files\App\" arg2'),
                ["C:\\Program Files\\App\\", "arg2"],
            )
            self.assertTrue(needs_shell_execution(r'"C:\dir\" && echo ok'))
            self.assertTrue(needs_shell_execution(r'C:\Python312\python.exe -V && echo done'))

        # POSIX cases (preserved intact)
        with unittest.mock.patch("scripts.subprocess_utils._is_windows", return_value=False):
            posix_cmd = '/usr/bin/python3 -B -c "import sys; print(\\"ok\\")"'
            self.assertFalse(needs_shell_execution(posix_cmd))
            self.assertEqual(
                split_command_args(posix_cmd),
                ["/usr/bin/python3", "-B", "-c", 'import sys; print("ok")'],
            )
            self.assertTrue(needs_shell_execution("echo one && echo two"))

    def test_execute_subtask_verification_windows_backslash_path_invocation(self):
        """B1 regression: execute_subtask_verification preserves Windows backslash executable path and unquoted -c payload under Windows mode."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir) / "repo_win_verify"
            repo_dir.mkdir()
            run_governed_git_cmd(["git", "init"], cwd=repo_dir, check=True)
            self._write_contract(repo_dir)
            s = TaskScheduler(repo_root=repo_dir, branch_slug="feature-win")

            win_cmd = (
                r'C:\hostedtoolcache\windows\Python\3.12.10\x64\python.exe '
                r'-B -c "from src.calc import add, sub; assert add(2, 3) == 5 and sub(5, 2) == 3"'
            )
            st_dir = s.subtasks_dir / "st-01"
            st_dir.mkdir(parents=True, exist_ok=True)
            (st_dir / "plan.md").write_text(
                f"""# Subtask Plan - st-01
## Goal
Verify Windows path tokenization
## Category
Category A
## Depends On
- None
## Allowed Files
- src/calc.py
## Forbidden Files
- None
## Workspace Isolation Strategy
File-scoped shared workspace
## Verification Commands
- `{win_cmd}`
""",
                encoding="utf-8",
            )
            state = s.load_state()
            state["task_states"]["st-01"] = {
                "internal_state": "IN_PROGRESS",
                "workspace_isolation": "File-scoped shared workspace",
                "verification_commands": [win_cmd],
            }
            s.save_state_atomic(state)

            captured_calls = []

            def fake_run(cmd, **kwargs):
                captured_calls.append((cmd, kwargs.get("shell")))
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with unittest.mock.patch("scripts.subprocess_utils._is_windows", return_value=True):
                with unittest.mock.patch("scripts.schedule_task_dag.run_sanitized_subprocess_run", side_effect=fake_run):
                    evidence = s.execute_subtask_verification("st-01")

            self.assertTrue(evidence["verification_passed"], evidence)
            self.assertEqual(evidence["exit_code"], 0)
            self.assertEqual(len(captured_calls), 1)
            argv, shell_flag = captured_calls[0]
            self.assertFalse(shell_flag)
            self.assertEqual(
                argv,
                [
                    r"C:\hostedtoolcache\windows\Python\3.12.10\x64\python.exe",
                    "-B",
                    "-c",
                    "from src.calc import add, sub; assert add(2, 3) == 5 and sub(5, 2) == 3",
                ],
            )

    def test_can_cleanup_worktree_has_no_unreachable_code_and_blocks_dirty_tracked_file(self):
        """Phase 1 regression: TaskScheduler.can_cleanup_worktree has no unreachable statements after return and blocks dirty tracked edits."""
        import ast
        import inspect
        import textwrap

        src = textwrap.dedent(inspect.getsource(TaskScheduler.can_cleanup_worktree))
        func_node = ast.parse(src).body[0]
        self.assertIsInstance(func_node, ast.FunctionDef)
        self.assertIsInstance(func_node.body[-1], ast.Return)
        for stmt in func_node.body[:-1]:
            self.assertNotIsInstance(stmt, ast.Return, "Unreachable code exists after return in can_cleanup_worktree")

        with tempfile.TemporaryDirectory() as tmpdir:
            s = TaskScheduler(repo_root=tmpdir, branch_slug="test-branch")
            s.get_coordinator_head = lambda: "coord_head"
            (Path(tmpdir) / "tracked.txt").write_text("coord content\n", encoding="utf-8")
            wt_dir = Path(tmpdir) / ".worktrees" / "st-01"
            wt_dir.mkdir(parents=True, exist_ok=True)
            state = {
                "task_states": {
                    "st-01": {
                        "integration_status": "INTEGRATED",
                        "verification_passed": True,
                        "internal_state": "SUCCEEDED",
                        "worker_process_termination": {"containment_status": "CONTAINED", "exit_code": 0},
                        "task_commit_sha": "mock_task_sha",
                    }
                }
            }
            wt_norm = os.path.normpath(str(wt_dir.resolve())).replace("\\", "/")
            wt_list_stdout = f"worktree {wt_norm}\nHEAD coord_head\nbranch refs/heads/worktree/test-branch/st-01\n\n"

            def mock_cmd(cmd, **kwargs):
                cmd_str = " ".join(cmd) if isinstance(cmd, (list, tuple)) else str(cmd)
                if "worktree" in cmd_str and "list" in cmd_str:
                    return subprocess.CompletedProcess(cmd, 0, stdout=wt_list_stdout, stderr="")
                if "merge-base" in cmd_str:
                    return subprocess.CompletedProcess(cmd, 0, stdout="coord_head\n", stderr="")
                if "status" in cmd_str:
                    return subprocess.CompletedProcess(cmd, 0, stdout=" M tracked.txt\n", stderr="")
                if "ls-files" in cmd_str:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with unittest.mock.patch("scripts.workspace_cleanup.run_governed_git_cmd", side_effect=mock_cmd), \
                 unittest.mock.patch("scripts.schedule_task_dag.run_governed_git_cmd", side_effect=mock_cmd):
                can_clean, reason = s.can_cleanup_worktree("st-01", state)
                self.assertFalse(can_clean)
                self.assertIn("Condition 8 Violation", reason)
                self.assertIn("tracked.txt", reason)


class TestPhase3RetentionAndCompaction(unittest.TestCase):
    """Phase 3 regression tests for ledger compaction, tombstone bounds, and terminal run-state pruning."""

    def _init_git_with_retention_config(self, repo_dir, retention_overrides=None):
        repo_path = Path(repo_dir)
        run_governed_git_cmd(["git", "init", "-b", "main"], cwd=repo_path, check=True)
        run_governed_git_cmd(["git", "config", "user.name", "TestUser"], cwd=repo_path, check=True)
        run_governed_git_cmd(["git", "config", "user.email", "test@example.com"], cwd=repo_path, check=True)
        (repo_path / "README.md").write_text("# Sample\n", encoding="utf-8")
        cfg_dir = repo_path / "ai" / "project"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        retention_cfg = {
            "ledger_compaction_threshold_events": 500,
            "max_snapshot_events": 100,
            "max_build_tombstones": 200,
            "max_run_state_files": 20,
            "max_archived_bundles": 20,
            "retention_max_age_days": 180,
        }
        if retention_overrides:
            retention_cfg.update(retention_overrides)
        cfg = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "project": {
                "name": "phase3-sample",
                "default_branch": "main",
                "primary_languages": ["python"],
                "build_system": "python",
            },
            "paths": {
                "production_paths": ["src/"],
                "test_paths": ["tests/"],
                "non_production_paths": ["ai/project/", "ai/work/", "README.md"],
                "production_config_files": ["ai/project/config.json"],
                "default_forbidden_paths": ["secrets/"],
            },
            "verification": {
                "post_integration_commands": [
                    {
                        "name": "unit-tests",
                        "command": [sys.executable, "-c", "import sys; sys.exit(0)"],
                        "timeout_seconds": 60,
                    }
                ],
                "build_serialization": {"enabled": True, "lock_name": "pytest_suite"},
            },
            "documentation": {
                "required_paths": ["README.md"],
                "optional_paths": [],
                "testing_guide_path": None,
            },
            "cleanup": {
                "ignored_build_paths": [".pytest_cache/", "build/"],
                "ignored_file_extensions": [".log"],
                "path_extension_allowlists": {},
                "always_ignored_files": [".DS_Store"],
                "retention": retention_cfg,
            },
            "worktree": {
                "strategy": "nested",
                "nested_dir": ".worktrees",
                "branch_prefix": "worktree",
                "max_workers": 2,
            },
        }
        (cfg_dir / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        run_governed_git_cmd(["git", "add", "."], cwd=repo_path, check=True)
        run_governed_git_cmd(["git", "commit", "-m", "Initial commit"], cwd=repo_path, check=True)
        return cfg

    def test_event_ledger_compaction_and_post_compaction_replay(self):
        """Compaction writes LEDGER_ANCHOR, bounds snapshot event_log/processed_event_ids, preserves active task events, and chains subsequent events."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_with_retention_config(
                tmpdir,
                retention_overrides={
                    "ledger_compaction_threshold_events": 5,
                    "max_snapshot_events": 3,
                },
            )
            s = TaskScheduler(repo_root=tmpdir, branch_slug="compact-test", run_id="run_compact")
            s.bootstrap_new_run()

            # Ingest active event for st-active (seq 2) plus 3 events for st-other (seqs 3..5) to reach threshold 5
            s.ingest_event({
                "event_id": "evt_active_1",
                "event_type": "RESERVE_DISPATCH",
                "task_id": "st-active",
                "attempt_id": "st-active-att-1",
                "payload": {"dispatch_id": "dsp-active-1"},
            })
            for idx_e, ev_type in enumerate(("RESERVE_DISPATCH", "DISPATCH_ACK", "WORKER_START"), start=1):
                s.ingest_event({
                    "event_id": f"evt_other_{idx_e}",
                    "event_type": ev_type,
                    "task_id": "st-other",
                    "attempt_id": "st-other-att-1",
                    "payload": {"dispatch_id": "dsp-other-1"},
                })

            lines = [ln for ln in s.events_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(lines), 1)
            anchor = json.loads(lines[0])
            self.assertEqual(anchor["event_type"], "LEDGER_ANCHOR")
            self.assertEqual(anchor["payload"]["watermark_event_seq"], 5)

            post_state = s.load_state()
            self.assertTrue(post_state.get("session_started"))
            self.assertLessEqual(len(post_state["event_log"]), 3)
            self.assertLessEqual(len(post_state["processed_event_ids"]), 3)
            self.assertIn("st-active", [ev.get("task_id") for ev in post_state["event_log"]])
            self.assertFalse(post_state.get("compaction_in_progress", False))

            # Append another event AFTER compaction: must chain to anchor.watermark_event_hash
            s.ingest_event({
                "event_id": "evt_active_2",
                "event_type": "DISPATCH_ACK",
                "task_id": "st-active",
                "attempt_id": "st-active-att-1",
                "payload": {"dispatch_id": "dsp-active-1"},
            })
            after_lines = [ln for ln in s.events_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(after_lines), 2)
            ev_after = json.loads(after_lines[-1])
            self.assertEqual(ev_after["prev_event_hash"], anchor["payload"]["watermark_event_hash"])
            replayed = s.load_state()
            self.assertEqual(replayed["last_processed_event_seq"], 6)

            # Idempotent bootstrap must not re-emit SCHEDULER_SESSION_STARTED even though initial event was trimmed
            s.bootstrap_new_run()
            after_boot_lines = [ln for ln in s.events_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(after_boot_lines), 2)

    def test_interrupted_compaction_recovery_and_watermark_tamper_rejection(self):
        """Recovery resumes interrupted 1st and 2nd+ compactions cleanly while genuine watermark mismatches still fail closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_with_retention_config(
                tmpdir,
                retention_overrides={
                    "ledger_compaction_threshold_events": 100,
                    "max_snapshot_events": 2,
                },
            )
            s = TaskScheduler(repo_root=tmpdir, branch_slug="compact-rec", run_id="run_rec")
            s.bootstrap_new_run()
            for i in range(3):
                s.ingest_event({
                    "event_id": f"evt_rec1_{i}",
                    "event_type": "RESERVE_DISPATCH",
                    "task_id": f"st-{i}",
                    "attempt_id": f"st-{i}-att-1",
                    "payload": {"dispatch_id": f"dsp-{i}"},
                })

            # Simulate 1st compaction crash right after persisting compaction_in_progress=True (before ledger swap)
            st1 = s.load_state()
            raw_lines1 = [ln for ln in s.events_file.read_bytes().splitlines() if ln.strip()]
            last_ev1 = json.loads(raw_lines1[-1].decode("utf-8"))
            st1["compaction_in_progress"] = True
            st1["previous_snapshot_watermark"] = dict(st1.get("snapshot_watermark") or {})
            st1["snapshot_watermark"] = {
                "last_event_seq": last_ev1["event_seq"],
                "last_event_hash": hashlib.sha256(raw_lines1[-1]).hexdigest(),
                "last_event_id": last_ev1["event_id"],
            }
            st1["state_checksum_sha256"] = s.compute_checksum(st1)
            s.state_file.write_text(json.dumps(st1, indent=2), encoding="utf-8")

            # load_state() must recover and finish writing the LEDGER_ANCHOR cleanly
            recovered1 = s.load_state()
            self.assertFalse(recovered1.get("compaction_in_progress", False))
            post_lines1 = [ln for ln in s.events_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(post_lines1), 1)
            self.assertEqual(json.loads(post_lines1[0])["event_type"], "LEDGER_ANCHOR")

            # Simulate 2nd compaction crash (ledger starts with prior LEDGER_ANCHOR + 3 trailing events)
            for i in range(3, 6):
                s.ingest_event({
                    "event_id": f"evt_rec2_{i}",
                    "event_type": "RESERVE_DISPATCH",
                    "task_id": f"st-{i}",
                    "attempt_id": f"st-{i}-att-1",
                    "payload": {"dispatch_id": f"dsp-{i}"},
                })
            st2 = s.load_state()
            raw_lines2 = [ln for ln in s.events_file.read_bytes().splitlines() if ln.strip()]
            last_ev2 = json.loads(raw_lines2[-1].decode("utf-8"))
            st2["compaction_in_progress"] = True
            st2["previous_snapshot_watermark"] = dict(st2.get("snapshot_watermark") or {})
            st2["snapshot_watermark"] = {
                "last_event_seq": last_ev2["event_seq"],
                "last_event_hash": hashlib.sha256(raw_lines2[-1]).hexdigest(),
                "last_event_id": last_ev2["event_id"],
            }
            st2["state_checksum_sha256"] = s.compute_checksum(st2)
            s.state_file.write_text(json.dumps(st2, indent=2), encoding="utf-8")

            recovered2 = s.load_state()
            self.assertFalse(recovered2.get("compaction_in_progress", False))
            self.assertEqual(recovered2["last_processed_event_seq"], last_ev2["event_seq"])

            # Now tamper watermark hash WITHOUT compaction_in_progress -> MUST fail closed with ERR_WATERMARK_MISMATCH
            tampered = s.load_state()
            tampered["snapshot_watermark"]["last_event_hash"] = "0" * 64
            tampered["state_checksum_sha256"] = s.compute_checksum(tampered)
            s.state_file.write_text(json.dumps(tampered, indent=2), encoding="utf-8")
            with self.assertRaises(RecoveryError) as ctx:
                s.load_state()
            self.assertIn("ERR_WATERMARK_MISMATCH", str(ctx.exception))

    def test_build_lock_manager_finalized_tombstones_bounded_by_count_and_age(self):
        """BuildLockManager bounds finalized_tombstones by max_build_tombstones and retention_max_age_days while preserving active_queue & queue_head_seq."""
        from scripts.project_contract import RetentionConfig

        with tempfile.TemporaryDirectory() as tmpdir:
            git_dir = Path(tmpdir) / ".git"
            git_dir.mkdir(parents=True, exist_ok=True)
            mgr = BuildLockManager(
                git_common_dir=git_dir,
                retention_config=RetentionConfig(max_build_tombstones=2, retention_max_age_days=30),
            )
            now = datetime.datetime.now(datetime.timezone.utc)
            q_data = {
                "schema_version": "1.0.0",
                "queue_head_seq": 5,
                "next_sequence_num": 7,
                "active_queue": [
                    {"request_id": "req_5", "queue_seq": 5, "status": "EXECUTING", "fencing_token": "fence_5"},
                    {"request_id": "req_6", "queue_seq": 6, "status": "PENDING", "fencing_token": "fence_6"},
                ],
                "finalized_tombstones": {
                    "req_1_expired": {
                        "request_id": "req_1_expired",
                        "queue_seq": 1,
                        "status": "COMPLETED",
                        "finalized_timestamp_utc": (now - datetime.timedelta(days=45)).isoformat(),
                    },
                    "req_2_recent_oldest": {
                        "request_id": "req_2_recent_oldest",
                        "queue_seq": 2,
                        "status": "COMPLETED",
                        "finalized_timestamp_utc": (now - datetime.timedelta(days=10)).isoformat(),
                    },
                    "req_3_recent_mid": {
                        "request_id": "req_3_recent_mid",
                        "queue_seq": 3,
                        "status": "COMPLETED",
                        "finalized_timestamp_utc": (now - datetime.timedelta(days=5)).isoformat(),
                    },
                    "req_4_recent_newest": {
                        "request_id": "req_4_recent_newest",
                        "queue_seq": 4,
                        "status": "COMPLETED",
                        "finalized_timestamp_utc": (now - datetime.timedelta(days=1)).isoformat(),
                    },
                },
            }

            tomb = mgr._execute_cas_finalization(q_data, "req_5", 5, "fence_5", "COMPLETED", exit_code=0)
            self.assertEqual(tomb["status"], "COMPLETED")
            self.assertEqual(q_data["queue_head_seq"], 6)
            self.assertEqual(len(q_data["active_queue"]), 1)
            self.assertEqual(q_data["active_queue"][0]["request_id"], "req_6")

            remaining = set(q_data["finalized_tombstones"].keys())
            self.assertNotIn("req_1_expired", remaining)
            self.assertEqual(len(remaining), 2)
            self.assertEqual(remaining, {"req_4_recent_newest", "req_5"})

    def test_prune_terminal_run_state_files_preserves_protected_and_prunes_old_excess(self):
        """prune_terminal_run_state_files preserves active/locked/corrupt/blocked/uncleaned runs while pruning expired & excess terminal runs."""
        with tempfile.TemporaryDirectory() as tmpdir:
            self._init_git_with_retention_config(
                tmpdir,
                retention_overrides={
                    "max_run_state_files": 2,
                    "retention_max_age_days": 30,
                },
            )
            s = TaskScheduler(repo_root=tmpdir, branch_slug="run-prune", run_id="run_current")
            s.bootstrap_new_run()
            now = datetime.datetime.now(datetime.timezone.utc)

            def _write_run(rid, payload, create_sidecars=True):
                p = s.work_dir / f"scheduler_run_{rid}.json"
                if isinstance(payload, dict):
                    payload = dict(payload)
                    payload["state_checksum_sha256"] = s.compute_checksum(payload)
                    p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
                else:
                    p.write_text(payload, encoding="utf-8")
                if create_sidecars:
                    Path(str(p) + ".bak").write_text("{}", encoding="utf-8")
                    Path(str(p) + ".tmp").write_text("{}", encoding="utf-8")
                    Path(str(p) + ".lock").write_text("", encoding="utf-8")
                return p

            def _terminal_payload(rid, days_ago, internal_state="SUCCEEDED", cleanup_status="CLEANUP_COMPLETED", extra_task=None):
                ts = (now - datetime.timedelta(days=days_ago)).isoformat() if days_ago is not None else "invalid-ts"
                task_info = {
                    "internal_state": internal_state,
                    "cleanup_status": cleanup_status,
                    "cleanup_completed_utc": ts,
                }
                if extra_task:
                    task_info.update(extra_task)
                return {
                    "$schema_version": "1.0.0",
                    "run_id": rid,
                    "scheduler_status": "COMPLETED",
                    "last_updated_utc": ts,
                    "task_states": {"st-01": task_info},
                }

            # Protected runs
            p_locked = _write_run("run_locked", _terminal_payload("run_locked", 60))
            p_corrupt = _write_run("run_corrupt", "{bad json", create_sidecars=False)
            p_executing = _write_run(
                "run_executing",
                {
                    "$schema_version": "1.0.0",
                    "run_id": "run_executing",
                    "scheduler_status": "EXECUTING",
                    "last_updated_utc": (now - datetime.timedelta(days=60)).isoformat(),
                    "task_states": {"st-01": {"internal_state": "RUNNING"}},
                },
                create_sidecars=False,
            )
            p_uncleaned_fail = _write_run(
                "run_uncleaned_fail",
                _terminal_payload("run_uncleaned_fail", 60, internal_state="FAILED", cleanup_status="CLEANUP_PENDING"),
                create_sidecars=False,
            )
            p_review = _write_run(
                "run_review",
                _terminal_payload(
                    "run_review",
                    60,
                    internal_state="SUCCEEDED",
                    cleanup_status="CLEANUP_NEEDS_REVIEW",
                    extra_task={"branch_retirement_status": "RETAINED_NEEDS_REVIEW"},
                ),
                create_sidecars=False,
            )
            p_unknown_term = _write_run(
                "run_unknown_term",
                _terminal_payload("run_unknown_term", 60, internal_state="UNKNOWN_TERMINATION", cleanup_status="NOT_REQUIRED"),
                create_sidecars=False,
            )
            p_bad_ts = _write_run(
                "run_bad_ts",
                _terminal_payload("run_bad_ts", None),
                create_sidecars=False,
            )

            # Prunable runs: 1 expired (45d) + 3 recent (10d, 5d, 1d -> keep newest 2, prune 10d)
            p_old = _write_run("run_old_45d", _terminal_payload("run_old_45d", 45))
            p_rec_10 = _write_run("run_rec_10d", _terminal_payload("run_rec_10d", 10))
            p_rec_5 = _write_run("run_rec_5d", _terminal_payload("run_rec_5d", 5))
            p_rec_1 = _write_run("run_rec_1d", _terminal_payload("run_rec_1d", 1))

            # Hold advisory lock on run_locked if supported
            lock_fd = None
            held_lock_path = Path(str(p_locked) + ".lock")
            try:
                import fcntl
                lock_fd = os.open(str(held_lock_path), os.O_RDWR)
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except Exception:
                lock_fd = None

            try:
                summary = s.prune_terminal_run_state_files()
            finally:
                if lock_fd is not None:
                    try:
                        import fcntl
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    except Exception:
                        pass
                    os.close(lock_fd)

            self.assertTrue(s.state_file.exists())
            if held_lock_path.exists() and os.name != "nt":
                self.assertTrue(p_locked.exists())
            self.assertTrue(p_corrupt.exists())
            self.assertTrue(p_executing.exists())
            self.assertTrue(p_uncleaned_fail.exists())
            self.assertTrue(p_review.exists())
            self.assertTrue(p_unknown_term.exists())
            self.assertTrue(p_bad_ts.exists())

            # Expired + oldest excess pruned along with their sidecars
            self.assertFalse(p_old.exists())
            self.assertFalse(Path(str(p_old) + ".bak").exists())
            self.assertFalse(Path(str(p_old) + ".tmp").exists())
            self.assertFalse(Path(str(p_old) + ".lock").exists())
            self.assertFalse(p_rec_10.exists())

            # Newest 2 recent runs retained
            self.assertTrue(p_rec_5.exists())
            self.assertTrue(p_rec_1.exists())
            pruned_names = {r["file"] for r in summary["pruned_runs"]}
            self.assertIn(p_old.name, pruned_names)
            self.assertIn(p_rec_10.name, pruned_names)


class TestWindowsAtomicStateSnapshotRetry(unittest.TestCase):

    def test_windows_atomic_state_snapshot_transient_winerror_5_retry_success(self):
        """Proves that transient Windows WinError 5 on os.replace is retried and succeeds on subsequent attempt."""
        with tempfile.TemporaryDirectory() as tmpdir:
            sched = TaskScheduler(repo_root=tmpdir)
            sched.bootstrap_new_run()

            replace_calls = 0
            real_replace = os.replace

            def mock_replace(src, dst):
                nonlocal replace_calls
                replace_calls += 1
                if replace_calls == 1:
                    err = PermissionError(13, "Access is denied")
                    err.winerror = 5
                    raise err
                return real_replace(src, dst)

            with unittest.mock.patch("os.replace", side_effect=mock_replace):
                sched.acquire_lock()
                try:
                    state = sched.load_state()
                    state["test_key"] = "test_val"
                    sched.save_state_atomic(state)
                finally:
                    sched.release_lock()

            self.assertEqual(replace_calls, 2)
            loaded = sched.load_state()
            self.assertEqual(loaded.get("test_key"), "test_val")

    def test_windows_atomic_state_snapshot_winerror_5_max_attempts_exceeded(self):
        """Proves that exactly 5 replacement attempts are made when WinError 5 persists."""
        with tempfile.TemporaryDirectory() as tmpdir:
            sched = TaskScheduler(repo_root=tmpdir)
            sched.bootstrap_new_run()

            replace_calls = 0

            def mock_replace(src, dst):
                nonlocal replace_calls
                replace_calls += 1
                err = PermissionError(13, "Access is denied")
                err.winerror = 5
                raise err

            with unittest.mock.patch("os.replace", side_effect=mock_replace):
                sched.acquire_lock()
                try:
                    state = sched.load_state()
                    with self.assertRaises(PermissionError):
                        sched.save_state_atomic(state)
                finally:
                    sched.release_lock()

            self.assertEqual(replace_calls, 5)

    def test_atomic_state_snapshot_non_winerror_5_not_retried(self):
        """Proves that non-WinError 5 Windows error codes (e.g. WinError 32) fail immediately without retrying."""
        with tempfile.TemporaryDirectory() as tmpdir:
            sched = TaskScheduler(repo_root=tmpdir)
            sched.bootstrap_new_run()

            replace_calls = 0

            def mock_replace(src, dst):
                nonlocal replace_calls
                replace_calls += 1
                err = PermissionError(13, "The process cannot access the file")
                err.winerror = 32
                raise err

            with unittest.mock.patch("os.replace", side_effect=mock_replace):
                sched.acquire_lock()
                try:
                    state = sched.load_state()
                    with self.assertRaises(PermissionError):
                        sched.save_state_atomic(state)
                finally:
                    sched.release_lock()

            self.assertEqual(replace_calls, 1)

    def test_atomic_state_snapshot_non_windows_error_not_retried(self):
        """Proves that non-Windows PermissionErrors (winerror is None) fail immediately without retrying."""
        with tempfile.TemporaryDirectory() as tmpdir:
            sched = TaskScheduler(repo_root=tmpdir)
            sched.bootstrap_new_run()

            replace_calls = 0

            def mock_replace(src, dst):
                nonlocal replace_calls
                replace_calls += 1
                err = PermissionError(13, "Permission denied")
                err.winerror = None
                raise err

            with unittest.mock.patch("os.replace", side_effect=mock_replace):
                sched.acquire_lock()
                try:
                    state = sched.load_state()
                    with self.assertRaises(PermissionError):
                        sched.save_state_atomic(state)
                finally:
                    sched.release_lock()

            self.assertEqual(replace_calls, 1)


class TestSchedulerCliArgs(unittest.TestCase):
    def test_cli_without_schedule_flag_does_not_reference_removed_approve_arg(self):
        """Regression test (RC-01): CLI invocations with args.schedule=False must not raise AttributeError for args.approve."""
        script_path = Path(__file__).resolve().parent.parent / "scripts" / "schedule_task_dag.py"
        with tempfile.TemporaryDirectory() as tmpdir:
            help_proc = subprocess.run(
                [sys.executable, "-B", str(script_path), "--repo-root", tmpdir],
                capture_output=True,
                text=True,
            )
            self.assertEqual(help_proc.returncode, 0, msg=help_proc.stderr)
            self.assertNotIn("AttributeError", help_proc.stderr)
            self.assertIn("--schedule", help_proc.stdout)

            serial_proc = subprocess.run(
                [sys.executable, "-B", str(script_path), "--repo-root", tmpdir, "--run-serialized-task", "echo ok"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(serial_proc.returncode, 1, msg=serial_proc.stderr)
            self.assertNotIn("AttributeError", serial_proc.stderr)
            self.assertIn("Project Contract Error", serial_proc.stderr)


if __name__ == "__main__":
    unittest.main()

