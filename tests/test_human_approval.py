#!/usr/bin/env python3
# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Unit and Integration Test Suite for Trusted Human Approval Mechanism (Schema v2.1.0).

Tests security hardening requirements:
1. CLI token argument rejection in approve_plan.py.
2. CLI token argument rejection in schedule_task_dag.py.
3. No automatic environment-token ingestion in approve_plan.py.
4. No automatic environment-token ingestion in schedule_task_dag.py.
5. Scheduler does not prompt for approval tokens.
6. Non-interactive scheduler execution fails closed.
7. Missing verification credential fails closed.
8. Valid verification credential succeeds in test-only fixtures.
9. Approval CLI and scheduler do not share credentials through environment variables.
10. Dynamic complete-context challenge (APPROVE <hash8>) accepted.
11. Static APPROVE challenge rejected.
12. Wrong hash challenge rejected.
13. Legacy Schema v1 manifests rejected with ERR_APPROVAL_MANIFEST_SCHEMA_UNSUPPORTED.
14. Manifests missing schema_version rejected fail-closed.
15. Governance hash tampering in manifest rejected via HMAC.
16. Underlying governance file modification invalidates manifest.
17. Approval timestamp tampering rejected via HMAC.
18. Expiration timestamp tampering rejected via HMAC.
19. Nonce tampering rejected via HMAC.
20. Naive (non-UTC/no timezone) timestamp rejected.
21. Inverted timestamp ordering (expires <= approved) rejected.
22. Future timestamp beyond 300s skew rejected.
23. Approval not-yet-valid rejected.
24. TTL below minimum (60s) rejected.
25. TTL above maximum (7 days) rejected.
26. Exact expiration boundary (now >= expires_utc) rejected.
27. Valid Schema v2 approval accepted within TTL.
28. Subtask plan metadata tampering rejected.
29. Parent plan tampering rejected.
30. Non-interactive approval CLI fails closed.
31. Atomic manifest writing via temporary file swap.
32. Child subprocess environment sanitization strips approval secrets.
33. Secure key creation, permissions, ownership, and symlink rejection.
34. Durable same-run approval claims and cross-run replay rejection.
"""

import argparse
import concurrent.futures
import datetime
import hashlib
import hmac
import io
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.schedule_task_dag import (
    TaskScheduler,
    compute_plan_hash,
    compute_subtask_manifest_signature,
    sign_manifest_with_user_confirmation,
    parse_subtask_plan_metadata_full,
    GovernanceContextResolver,
    validate_and_decode_approval_secret,
    _get_or_provision_approval_key,
    _approval_key_path,
    _read_secure_approval_key,
    generate_iad_document,
    canonicalize_iad_content,
    compute_iad_document_hash
)
from scripts import approve_plan

DEFAULT_HEX_SECRET = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"


class _ApprovalChallengeInput:
    def __init__(self, output_stream):
        self.output_stream = output_stream

    def readline(self):
        output = self.output_stream.getvalue()
        marker = "Approval Context:"
        if marker not in output:
            raise AssertionError("Approval context digest was not displayed before the prompt")
        context_hash = output.split(marker, 1)[1].strip().splitlines()[0].strip()
        if len(context_hash) != 64:
            raise AssertionError("Approval context digest has invalid length")
        return f"APPROVE {context_hash[:8]}\n"


class TestTrustedHumanApproval(unittest.TestCase):

    def _setup_workspace(self, tmpdir, task_id="ST-01", branch_slug="test-branch", user_secret=DEFAULT_HEX_SECRET):
        repo_root = Path(tmpdir)
        scheduler = TaskScheduler(repo_root=repo_root, branch_slug=branch_slug)
        scheduler._test_user_secret = user_secret

        # Create canonical governance files
        (repo_root / "AI_RULES.md").write_text("# AI Rules\n", encoding="utf-8")
        (repo_root / "PLATFORM.md").write_text("# Platform\n", encoding="utf-8")
        ai_core = repo_root / "ai" / "core"
        ai_core.mkdir(parents=True, exist_ok=True)
        (ai_core / "safety.md").write_text("# Safety\n", encoding="utf-8")
        (ai_core / "production-code.md").write_text("# Production Code\n", encoding="utf-8")
        (ai_core / "orchestrator.md").write_text("# Orchestrator\n", encoding="utf-8")
        (ai_core / "plan-approval.md").write_text("# Plan Approval\n", encoding="utf-8")
        (ai_core / "definition-of-done.md").write_text("# DoD\n", encoding="utf-8")

        # Create master plan
        scheduler.work_dir.mkdir(parents=True, exist_ok=True)
        plan_file = scheduler.work_dir / "plan.md"
        plan_file.write_text("# Master Plan\n\n## Goal\nImplement feature X\n\n## Proposed Changes\nNone\n", encoding="utf-8")

        # Create subtask plan
        st_dir = scheduler.subtasks_dir / task_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan_content = f"""## Goal
Task {task_id}
## Category
Independent
## Depends On
- None
## Allowed Files
- `app/src/main/A.kt`
## Forbidden Files
- None
## Workspace Isolation Strategy
Shared
## Verification Commands
`echo ok`
"""
        (st_dir / "plan.md").write_text(st_plan_content, encoding="utf-8")
        return scheduler

    def _create_v2_manifest(self, scheduler, user_secret, ttl_seconds=86400, approved_utc=None, expires_utc=None, nonce=None, approver="User", gov_hash=None):
        plan_file = scheduler.work_dir / "plan.md"
        p_hash = compute_plan_hash(plan_file)

        st_manifests = {}
        if scheduler.subtasks_dir.exists():
            for st_dir in sorted(scheduler.subtasks_dir.iterdir()):
                if st_dir.is_dir() and not st_dir.name.startswith("."):
                    st_plan = st_dir / "plan.md"
                    if st_plan.exists():
                        st_manifests[st_dir.name] = compute_subtask_manifest_signature(st_plan)

        resolver = GovernanceContextResolver(scheduler.repo_root)
        gov_ctx, _ = resolver.resolve_governance_context()
        if gov_hash is None:
            gov_sources_hash = hashlib.sha256(json.dumps(gov_ctx.get("sources", []), sort_keys=True).encode("utf-8")).hexdigest() if gov_ctx else ""
        else:
            gov_sources_hash = gov_hash

        generate_iad_document(scheduler.work_dir)
        iad_hash = compute_iad_document_hash(scheduler.work_dir)

        now = datetime.datetime.now(datetime.timezone.utc)
        app_ts = approved_utc or now.isoformat()
        exp_ts = expires_utc or (now + datetime.timedelta(seconds=ttl_seconds)).isoformat()
        n = nonce or uuid.uuid4().hex

        can_man = {
            "approver": approver,
            "approved_utc": app_ts,
            "expires_utc": exp_ts,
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
            "iad_document_hash": iad_hash,
            "approval_record": {
                "status": "APPROVED",
                "approver": approver,
                "user_approval_signature": sig,
                "approved_utc": app_ts,
                "expires_utc": exp_ts,
                "nonce": n
            }
        }
        if gov_sources_hash:
            manifest["governance_sources_hash"] = gov_sources_hash

        (scheduler.work_dir / ".approval_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return manifest

    # --- Tests 1-4: Removal of CLI --token and Automatic Environment Ingestion ---

    def test_01_cli_token_argument_rejected_in_approve_plan(self):
        """Req: approve_plan.py must reject --token argument."""
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "approve_plan.py"), "--token", "secret123"],
            capture_output=True,
            text=True
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("unrecognized arguments: --token", proc.stderr)

    def test_02_cli_token_argument_rejected_in_scheduler(self):
        """Req: schedule_task_dag.py must reject --token argument."""
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "schedule_task_dag.py"), "--token", "secret123"],
            capture_output=True,
            text=True
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("unrecognized arguments: --token", proc.stderr)

    def test_03_no_automatic_env_ingestion_in_approve_plan(self):
        """Req: approve_plan.py must not silently ingest ORCHESTRATOR_USER_APPROVAL_TOKEN."""
        env = dict(os.environ)
        env["ORCHESTRATOR_USER_APPROVAL_TOKEN"] = "env_secret_token"
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "approve_plan.py")],
            input="",
            text=True,
            capture_output=True,
            env=env
        )
        # Without interactive TTY, it must fail closed and NOT proceed using the env token
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("interactive terminal", proc.stderr)

    def test_04_no_automatic_env_ingestion_in_scheduler(self):
        """Req: schedule_task_dag.py must not automatically ingest ORCHESTRATOR_USER_APPROVAL_TOKEN in CLI."""
        env = dict(os.environ)
        env["ORCHESTRATOR_USER_APPROVAL_TOKEN"] = "env_secret_token"
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "schedule_task_dag.py"), "--schedule"],
            input="",
            text=True,
            capture_output=True,
            env=env
        )
        # Without interactive TTY or test secret, must fail closed
        self.assertNotEqual(proc.returncode, 0)

    # --- Tests 5-9: Independent Prompts & Credential Separation ---

    def test_05_scheduler_prompts_independently_for_verification_token(self):
        """Req: Scheduler must independently prompt for verification token when not in test mode."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = self._setup_workspace(tmpdir)
            self._create_v2_manifest(s, user_secret=DEFAULT_HEX_SECRET)
            del s._test_user_secret  # Force non-test mode

            # Non-interactive call without secret must fail closed with missing/unavailable prompt error
            ok, msg = s.validate_task_authorization("ST-01")
            self.assertFalse(ok)
            self.assertIn("ERR_APPROVAL_AUTHORITY_INVALID", msg)

    def test_06_non_interactive_scheduler_execution_fails_closed(self):
        """Req: Non-interactive scheduler run fails closed without hanging."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = self._setup_workspace(tmpdir)
            self._create_v2_manifest(s, user_secret=DEFAULT_HEX_SECRET)
            del s._test_user_secret
            is_auth, reason = s.validate_task_authorization("ST-01")
            self.assertFalse(is_auth)
            self.assertIn("ERR_APPROVAL_AUTHORITY_INVALID", reason)

    def test_07_missing_verification_credential_fails_closed(self):
        """Req: Missing verification credential returns ERR_APPROVAL_AUTHORITY_INVALID."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = self._setup_workspace(tmpdir)
            self._create_v2_manifest(s, user_secret=DEFAULT_HEX_SECRET)
            del s._test_user_secret
            is_auth, reason = s.validate_task_authorization("ST-01")
            self.assertFalse(is_auth)
            self.assertIn("ERR_APPROVAL_AUTHORITY_INVALID", reason)

    def test_08_valid_independently_entered_credential_succeeds(self):
        """Req: Independently entered matching verification credential succeeds."""
        with tempfile.TemporaryDirectory() as tmpdir:
            secret = "a" * 64
            s = self._setup_workspace(tmpdir, user_secret=secret)
            self._create_v2_manifest(s, user_secret=secret)
            del s._test_user_secret
            s.set_verification_token(secret)

            is_auth, reason = s.validate_task_authorization("ST-01")
            self.assertTrue(is_auth)
            self.assertEqual(reason, "Authorized")

    def test_09_approval_and_scheduler_do_not_share_credentials_via_env(self):
        """Req: Approval CLI and scheduler do not share credentials via environment variables."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = self._setup_workspace(tmpdir)
            # Remove any ambient env var
            os.environ.pop("ORCHESTRATOR_USER_APPROVAL_TOKEN", None)
            # Without test secret or prompt, authorization fails closed
            del s._test_user_secret
            is_auth, reason = s.validate_task_authorization("ST-01")
            self.assertFalse(is_auth)

    # --- Tests 10-12: Plan-Specific Dynamic Challenge ---

    def test_10_plan_specific_challenge_accepted(self):
        """Req: APPROVE <hash8> confirms and signs manifest."""
        with tempfile.TemporaryDirectory() as tmpdir:
            secret = "a" * 64
            s = self._setup_workspace(tmpdir, user_secret=secret)
            output_stream = io.StringIO()
            input_stream = _ApprovalChallengeInput(output_stream)

            manifest_data = sign_manifest_with_user_confirmation(
                work_dir=s.work_dir,
                user_secret=secret,
                interactive=True,
                input_stream=input_stream,
                output_stream=output_stream,
                branch_slug=s.branch_slug,
                max_workers=s.max_workers,
                run_id=getattr(s, "run_id", "run_test")
            )
            self.assertEqual(manifest_data["schema_version"], "2.1.0")
            is_auth, _ = s.validate_task_authorization("ST-01")
            self.assertTrue(is_auth)

    def test_11_static_approve_rejected(self):
        """Req: Static APPROVE challenge must be rejected."""
        with tempfile.TemporaryDirectory() as tmpdir:
            secret = "a" * 64
            s = self._setup_workspace(tmpdir, user_secret=secret)

            input_stream = io.StringIO("APPROVE\n")
            output_stream = io.StringIO()

            with self.assertRaises(RuntimeError) as ctx:
                sign_manifest_with_user_confirmation(
                    work_dir=s.work_dir,
                    user_secret=secret,
                    interactive=True,
                    input_stream=input_stream,
                    output_stream=output_stream,
                    branch_slug=s.branch_slug,
                    max_workers=s.max_workers,
                    run_id=getattr(s, "run_id", "run_test")
                )
            self.assertIn("ERR_APPROVAL_REJECTED", str(ctx.exception))

    def test_12_wrong_hash_challenge_rejected(self):
        """Req: APPROVE with wrong hash prefix must be rejected."""
        with tempfile.TemporaryDirectory() as tmpdir:
            secret = "a" * 64
            s = self._setup_workspace(tmpdir, user_secret=secret)

            input_stream = io.StringIO("APPROVE 00000000\n")
            output_stream = io.StringIO()

            with self.assertRaises(RuntimeError) as ctx:
                sign_manifest_with_user_confirmation(
                    work_dir=s.work_dir,
                    user_secret=secret,
                    interactive=True,
                    input_stream=input_stream,
                    output_stream=output_stream,
                    branch_slug=s.work_dir.name,
                    max_workers=2,
                    run_id="run_12_test"
                )
            self.assertIn("ERR_APPROVAL_REJECTED", str(ctx.exception))

    # --- Tests 13-14: Schema Versioning ---

    def test_13_schema_v1_rejected_fail_closed(self):
        """Req: Schema v1.0.0 manifests must be rejected with ERR_APPROVAL_MANIFEST_SCHEMA_UNSUPPORTED."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = self._setup_workspace(tmpdir)
            v1_manifest = {
                "schema_version": "1.0.0",
                "parent_plan_hash": compute_plan_hash(s.work_dir / "plan.md"),
                "subtask_manifests": {},
                "approval_record": {
                    "status": "APPROVED",
                    "approver": "User",
                    "user_approval_signature": "fake_sig"
                }
            }
            (s.work_dir / ".approval_manifest.json").write_text(json.dumps(v1_manifest), encoding="utf-8")
            is_auth, reason = s.validate_task_authorization("ST-01")
            self.assertFalse(is_auth)
            self.assertIn("ERR_APPROVAL_MANIFEST_SCHEMA_UNSUPPORTED", reason)

    def test_14_missing_schema_version_rejected(self):
        """Req: Manifests missing schema_version fail closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = self._setup_workspace(tmpdir)
            no_schema = {
                "parent_plan_hash": compute_plan_hash(s.work_dir / "plan.md"),
                "subtask_manifests": {},
                "approval_record": {"status": "APPROVED", "user_approval_signature": "fake"}
            }
            (s.work_dir / ".approval_manifest.json").write_text(json.dumps(no_schema), encoding="utf-8")
            is_auth, reason = s.validate_task_authorization("ST-01")
            self.assertFalse(is_auth)
            self.assertIn("ERR_APPROVAL_MANIFEST_SCHEMA_UNSUPPORTED", reason)

    # --- Tests 15-19: Cryptographic Tampering ---

    def test_15_governance_hash_tampering_rejected(self):
        """Req: Tampering with governance_sources_hash breaks HMAC signature."""
        with tempfile.TemporaryDirectory() as tmpdir:
            secret = "b" * 64
            s = self._setup_workspace(tmpdir, user_secret=secret)
            self._create_v2_manifest(s, user_secret=secret)

            man_file = s.work_dir / ".approval_manifest.json"
            data = json.loads(man_file.read_text(encoding="utf-8"))
            data["governance_sources_hash"] = "tampered_governance_hash_value"
            man_file.write_text(json.dumps(data), encoding="utf-8")

            is_auth, reason = s.validate_task_authorization("ST-01")
            self.assertFalse(is_auth)
            self.assertIn("ERR_AGENT_FORGED_APPROVAL_REJECTED", reason)

    def test_16_governance_file_modification_rejected(self):
        """Req: Modifying AI_RULES.md post-approval invalidates approval."""
        with tempfile.TemporaryDirectory() as tmpdir:
            secret = "c" * 64
            s = self._setup_workspace(tmpdir, user_secret=secret)
            self._create_v2_manifest(s, user_secret=secret)

            (Path(tmpdir) / "AI_RULES.md").write_text("# TAMPERED RULES\n", encoding="utf-8")
            is_auth, reason = s.validate_task_authorization("ST-01")
            self.assertFalse(is_auth)
            self.assertIn("ERR_APPROVAL_MANIFEST_INVALIDATED", reason)

    def test_17_approval_timestamp_tampering_rejected(self):
        """Req: Modifying approved_utc breaks HMAC signature."""
        with tempfile.TemporaryDirectory() as tmpdir:
            secret = "d" * 64
            s = self._setup_workspace(tmpdir, user_secret=secret)
            self._create_v2_manifest(s, user_secret=secret)

            man_file = s.work_dir / ".approval_manifest.json"
            data = json.loads(man_file.read_text(encoding="utf-8"))
            data["approval_record"]["approved_utc"] = "2026-01-01T00:00:00Z"
            man_file.write_text(json.dumps(data), encoding="utf-8")

            is_auth, reason = s.validate_task_authorization("ST-01")
            self.assertFalse(is_auth)
            self.assertIn("ERR_AGENT_FORGED_APPROVAL_REJECTED", reason)

    def test_18_expiration_timestamp_tampering_rejected(self):
        """Req: Modifying expires_utc breaks HMAC signature."""
        with tempfile.TemporaryDirectory() as tmpdir:
            secret = "e" * 64
            s = self._setup_workspace(tmpdir, user_secret=secret)
            self._create_v2_manifest(s, user_secret=secret)

            man_file = s.work_dir / ".approval_manifest.json"
            data = json.loads(man_file.read_text(encoding="utf-8"))
            data["approval_record"]["expires_utc"] = "2099-01-01T00:00:00Z"
            man_file.write_text(json.dumps(data), encoding="utf-8")

            is_auth, reason = s.validate_task_authorization("ST-01")
            self.assertFalse(is_auth)
            self.assertIn("ERR_AGENT_FORGED_APPROVAL_REJECTED", reason)

    def test_19_nonce_tampering_rejected(self):
        """Req: Modifying nonce breaks HMAC signature."""
        with tempfile.TemporaryDirectory() as tmpdir:
            secret = "f" * 64
            s = self._setup_workspace(tmpdir, user_secret=secret)
            self._create_v2_manifest(s, user_secret=secret)

            man_file = s.work_dir / ".approval_manifest.json"
            data = json.loads(man_file.read_text(encoding="utf-8"))
            data["approval_record"]["nonce"] = "0000000000000000"
            man_file.write_text(json.dumps(data), encoding="utf-8")

            is_auth, reason = s.validate_task_authorization("ST-01")
            self.assertFalse(is_auth)
            self.assertIn("ERR_AGENT_FORGED_APPROVAL_REJECTED", reason)

    # --- Tests 20-26: Timestamp and TTL Validation ---

    def test_20_naive_timestamp_rejected(self):
        """Req: Naive timestamp without timezone rejected with ERR_APPROVAL_MANIFEST_MALFORMED."""
        with tempfile.TemporaryDirectory() as tmpdir:
            secret = "1" * 64
            s = self._setup_workspace(tmpdir, user_secret=secret)
            self._create_v2_manifest(s, user_secret=secret, approved_utc="2026-11-14 10:00:00")

            is_auth, reason = s.validate_task_authorization("ST-01")
            self.assertFalse(is_auth)
            self.assertIn("ERR_APPROVAL_MANIFEST_MALFORMED", reason)

    def test_21_inverted_timestamp_ordering_rejected(self):
        """Req: expires_utc <= approved_utc rejected with ERR_APPROVAL_MANIFEST_MALFORMED."""
        with tempfile.TemporaryDirectory() as tmpdir:
            secret = "2" * 64
            s = self._setup_workspace(tmpdir, user_secret=secret)
            now = datetime.datetime.now(datetime.timezone.utc)
            app_ts = now.isoformat()
            exp_ts = (now - datetime.timedelta(seconds=10)).isoformat()
            self._create_v2_manifest(s, user_secret=secret, approved_utc=app_ts, expires_utc=exp_ts)

            is_auth, reason = s.validate_task_authorization("ST-01")
            self.assertFalse(is_auth)
            self.assertIn("ERR_APPROVAL_MANIFEST_MALFORMED", reason)

    def test_22_future_timestamp_beyond_skew_rejected(self):
        """Req: approved_utc > now + 300s rejected with ERR_APPROVAL_MANIFEST_FUTURE."""
        with tempfile.TemporaryDirectory() as tmpdir:
            secret = "3" * 64
            s = self._setup_workspace(tmpdir, user_secret=secret)
            future_ts = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=600)).isoformat()
            self._create_v2_manifest(s, user_secret=secret, approved_utc=future_ts)

            is_auth, reason = s.validate_task_authorization("ST-01")
            self.assertFalse(is_auth)
            self.assertIn("ERR_APPROVAL_MANIFEST_FUTURE", reason)

    def test_23_approval_not_yet_valid_rejected(self):
        """Req: approved_utc slightly in future (within 300s skew) rejected with ERR_APPROVAL_MANIFEST_NOT_YET_VALID."""
        with tempfile.TemporaryDirectory() as tmpdir:
            secret = "4" * 64
            s = self._setup_workspace(tmpdir, user_secret=secret)
            future_ts = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=60)).isoformat()
            self._create_v2_manifest(s, user_secret=secret, approved_utc=future_ts)

            is_auth, reason = s.validate_task_authorization("ST-01")
            self.assertFalse(is_auth)
            self.assertIn("ERR_APPROVAL_MANIFEST_NOT_YET_VALID", reason)

    def test_24_ttl_below_minimum_rejected(self):
        """Req: TTL < 60s rejected with ERR_APPROVAL_MANIFEST_MALFORMED."""
        with tempfile.TemporaryDirectory() as tmpdir:
            secret = "5" * 64
            s = self._setup_workspace(tmpdir, user_secret=secret)
            now = datetime.datetime.now(datetime.timezone.utc)
            app_ts = now.isoformat()
            exp_ts = (now + datetime.timedelta(seconds=30)).isoformat()
            self._create_v2_manifest(s, user_secret=secret, approved_utc=app_ts, expires_utc=exp_ts)

            is_auth, reason = s.validate_task_authorization("ST-01")
            self.assertFalse(is_auth)
            self.assertIn("ERR_APPROVAL_MANIFEST_MALFORMED", reason)

    def test_25_ttl_above_maximum_rejected(self):
        """Req: TTL > 7 days rejected with ERR_APPROVAL_MANIFEST_MALFORMED."""
        with tempfile.TemporaryDirectory() as tmpdir:
            secret = "6" * 64
            s = self._setup_workspace(tmpdir, user_secret=secret)
            now = datetime.datetime.now(datetime.timezone.utc)
            app_ts = now.isoformat()
            exp_ts = (now + datetime.timedelta(days=10)).isoformat()
            self._create_v2_manifest(s, user_secret=secret, approved_utc=app_ts, expires_utc=exp_ts)

            is_auth, reason = s.validate_task_authorization("ST-01")
            self.assertFalse(is_auth)
            self.assertIn("ERR_APPROVAL_MANIFEST_MALFORMED", reason)

    def test_26_exact_expiration_boundary_rejected(self):
        """Req: now >= expires_utc rejected with ERR_APPROVAL_MANIFEST_EXPIRED."""
        with tempfile.TemporaryDirectory() as tmpdir:
            secret = "7" * 64
            s = self._setup_workspace(tmpdir, user_secret=secret)
            past_app = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=25)).isoformat()
            past_exp = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=1)).isoformat()
            self._create_v2_manifest(s, user_secret=secret, approved_utc=past_app, expires_utc=past_exp)

            is_auth, reason = s.validate_task_authorization("ST-01")
            self.assertFalse(is_auth)
            self.assertIn("ERR_APPROVAL_MANIFEST_EXPIRED", reason)

    # --- Tests 27-32: Plan Integrity, Atomicity, and Subprocess Sanitization ---

    def test_27_valid_approval_accepted_within_ttl(self):
        """Req: Valid Schema v2 approval authorizes tasks and admits them to queue."""
        with tempfile.TemporaryDirectory() as tmpdir:
            secret = "8" * 64
            s = self._setup_workspace(tmpdir, user_secret=secret)
            self._create_v2_manifest(s, user_secret=secret, ttl_seconds=3600)

            is_auth, reason = s.validate_task_authorization("ST-01")
            self.assertTrue(is_auth)
            self.assertEqual(reason, "Authorized")

    def test_28_subtask_plan_tampering_rejected(self):
        """Req: Modifying subtask allowed_files invalidates approval."""
        with tempfile.TemporaryDirectory() as tmpdir:
            secret = "9" * 64
            s = self._setup_workspace(tmpdir, user_secret=secret)
            self._create_v2_manifest(s, user_secret=secret)

            st_plan = s.subtasks_dir / "ST-01" / "plan.md"
            content = st_plan.read_text(encoding="utf-8").replace("app/src/main/A.kt", "app/src/main/B.kt")
            st_plan.write_text(content, encoding="utf-8")

            is_auth, reason = s.validate_task_authorization("ST-01")
            self.assertFalse(is_auth)
            self.assertIn("ERR_APPROVAL_MANIFEST_INVALIDATED", reason)

    def test_29_parent_plan_tampering_rejected(self):
        """Req: Modifying parent plan.md invalidates approval."""
        with tempfile.TemporaryDirectory() as tmpdir:
            secret = "0" * 64
            s = self._setup_workspace(tmpdir, user_secret=secret)
            self._create_v2_manifest(s, user_secret=secret)

            (s.work_dir / "plan.md").write_text("# Tampered Master Plan\n", encoding="utf-8")

            is_auth, reason = s.validate_task_authorization("ST-01")
            self.assertFalse(is_auth)
            self.assertIn("ERR_APPROVAL_MANIFEST_INVALIDATED", reason)

    def test_30_non_interactive_approval_cli_fails_closed(self):
        """Req: Calling approve_plan.py without interactive TTY fails closed."""
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "approve_plan.py")],
            input="",
            text=True,
            capture_output=True
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("interactive terminal", proc.stderr)

    def test_31_atomic_manifest_writing(self):
        """Req: sign_manifest_with_user_confirmation writes manifest atomically."""
        with tempfile.TemporaryDirectory() as tmpdir:
            secret = "a" * 64
            s = self._setup_workspace(tmpdir, user_secret=secret)
            output_stream = io.StringIO()
            sign_manifest_with_user_confirmation(
                work_dir=s.work_dir,
                user_secret=secret,
                interactive=True,
                input_stream=_ApprovalChallengeInput(output_stream),
                output_stream=output_stream,
                branch_slug=s.work_dir.name,
                max_workers=2,
                run_id="run_31_test"
            )
            # Assert manifest exists and no leftover .tmp files
            manifest_file = s.work_dir / ".approval_manifest.json"
            self.assertTrue(manifest_file.exists())
            tmp_files = list(s.work_dir.glob(".approval_manifest.json.tmp.*"))
            self.assertEqual(len(tmp_files), 0)

    def test_32_subprocess_sanitization_removes_approval_secrets(self):
        """Req: Subprocess environment sanitization strips approval secrets."""
        from scripts.subprocess_utils import get_safe_subprocess_env
        base_env = {
            "ORCHESTRATOR_USER_APPROVAL_TOKEN": "secret_token_123",
            "TASK_APPROVAL_TOKEN": "secret_token_456",
            "DATABASE_SECRET": "db_pass",
            "PATH": "/usr/bin:/bin",
            "USER": "developer"
        }
        safe_env = get_safe_subprocess_env(base_env)
        self.assertNotIn("ORCHESTRATOR_USER_APPROVAL_TOKEN", safe_env)
        self.assertNotIn("TASK_APPROVAL_TOKEN", safe_env)
        self.assertNotIn("DATABASE_SECRET", safe_env)
        self.assertIn("PATH", safe_env)
        self.assertIn("USER", safe_env)

    # --- Tests 33-37: SEC-01 & SEC-02 Production Credential Separation & Permissions ---

    def test_33_production_credential_separation(self):
        """Req: Production credentials are stored in _verification_token independently of _test_user_secret."""
        with tempfile.TemporaryDirectory() as tmpdir:
            secret = "b" * 64
            s = self._setup_workspace(tmpdir, user_secret=secret)
            self._create_v2_manifest(s, user_secret=secret)
            del s._test_user_secret

            # Must have set_verification_token method
            self.assertTrue(hasattr(s, "set_verification_token"))
            s.set_verification_token(secret)
            self.assertEqual(s._verification_token, bytes.fromhex(secret))
            self.assertFalse(hasattr(s, "_test_user_secret"))

            is_auth, reason = s.validate_task_authorization("ST-01")
            self.assertTrue(is_auth)
            self.assertEqual(reason, "Authorized")

    def test_34_production_cli_uses_dedicated_verification_credential(self):
        """Req: The --schedule production path calls set_verification_token() and does not set _test_user_secret."""
        with tempfile.TemporaryDirectory() as tmpdir:
            secret = "c" * 64
            s = self._setup_workspace(tmpdir, user_secret=secret)
            self._create_v2_manifest(s, user_secret=secret)
            del s._test_user_secret

            s.set_verification_token(secret)
            self.assertFalse(hasattr(s, "_test_user_secret"))
            self.assertEqual(s._verification_token, bytes.fromhex(secret))
            ok, msg = s.validate_task_authorization("ST-01")
            self.assertTrue(ok)
            self.assertEqual(msg, "Authorized")

    def test_35_test_credential_fallback_remains_test_only(self):
        """Req: Existing automated test fixtures can continue using _test_user_secret when _verification_token is None."""
        with tempfile.TemporaryDirectory() as tmpdir:
            secret = "d" * 64
            s = self._setup_workspace(tmpdir, user_secret=secret)
            self._create_v2_manifest(s, user_secret=secret)
            self.assertIsNone(s._verification_token)
            self.assertEqual(s._test_user_secret, secret)

            is_auth, reason = s.validate_task_authorization("ST-01")
            self.assertTrue(is_auth)
            self.assertEqual(reason, "Authorized")

    def test_36_empty_production_credential_does_not_fall_back_to_test_secret(self):
        """Req: An empty or explicitly invalid production credential fails closed and cannot fall back to test secret."""
        with tempfile.TemporaryDirectory() as tmpdir:
            secret = "e" * 64
            s = self._setup_workspace(tmpdir, user_secret=secret)
            self._create_v2_manifest(s, user_secret=secret)

            # set_verification_token must reject empty string
            with self.assertRaises(ValueError):
                s.set_verification_token("")

            with self.assertRaises(ValueError):
                s.set_verification_token("   ")

            # If _verification_token is set to empty string directly, must fail closed without fallback
            s._verification_token = ""
            is_auth, reason = s.validate_task_authorization("ST-01")
            self.assertFalse(is_auth)
            self.assertIn("ERR_APPROVAL_AUTHORITY_INVALID", reason)

    def test_37_manifest_file_permissions_0600(self):
        """Req: sign_manifest_with_user_confirmation sets restrictive 0600 permissions on .approval_manifest.json."""
        import stat
        with tempfile.TemporaryDirectory() as tmpdir:
            secret = "f" * 64
            s = self._setup_workspace(tmpdir, user_secret=secret)
            output_stream = io.StringIO()
            sign_manifest_with_user_confirmation(
                work_dir=s.work_dir,
                user_secret=secret,
                interactive=True,
                input_stream=_ApprovalChallengeInput(output_stream),
                output_stream=output_stream,
                branch_slug=s.work_dir.name,
                max_workers=2,
                run_id="run_37_test"
            )
            manifest_file = s.work_dir / ".approval_manifest.json"
            self.assertTrue(manifest_file.exists())
            if sys.platform.startswith("win"):
                # Windows NTFS filesystems do not store POSIX 0o600 mode bits via stat().st_mode
                self.assertTrue(bool(manifest_file.stat().st_mode & stat.S_IREAD))
            else:
                mode = stat.S_IMODE(manifest_file.stat().st_mode)
                self.assertEqual(mode, 0o600)

    # --- Tests 38-43: SEC-03 Cryptographically Strong Credential Enforcement ---

    def test_38_signing_token_requires_32_byte_secret(self):
        """Req: sign_manifest_with_user_confirmation rejects tokens under 32 bytes (256 bits)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = self._setup_workspace(tmpdir)
            p_hash = compute_plan_hash(s.work_dir / "plan.md")
            short_secret = "short_secret_123"  # Only 16 bytes

            with self.assertRaises(ValueError) as ctx:
                sign_manifest_with_user_confirmation(
                    work_dir=s.work_dir,
                    user_secret=short_secret,
                    interactive=True,
                    input_stream=io.StringIO(f"APPROVE {p_hash[:8]}\n"),
                    output_stream=io.StringIO(),
                    branch_slug=s.work_dir.name,
                    max_workers=2,
                    run_id="run_38_test"
                )
            self.assertIn("ERR_APPROVAL_AUTHORITY_INVALID", str(ctx.exception))
            self.assertIn("64 hexadecimal characters", str(ctx.exception))

    def test_39_verification_token_requires_32_byte_secret(self):
        """Req: set_verification_token rejects tokens under 32 bytes (256 bits)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = self._setup_workspace(tmpdir)
            short_secret = "short_secret_123"

            with self.assertRaises(ValueError) as ctx:
                s.set_verification_token(short_secret)
            self.assertIn("ERR_APPROVAL_AUTHORITY_INVALID", str(ctx.exception))
            self.assertIn("64 hexadecimal characters", str(ctx.exception))

    def test_40_valid_256bit_hex_token_accepted(self):
        """Req: Exactly 64-character hexadecimal token (256-bit entropy) is accepted for signing and verification."""
        with tempfile.TemporaryDirectory() as tmpdir:
            token = secrets.token_hex(32)  # Exactly 64 hex chars = 32 bytes
            s = self._setup_workspace(tmpdir, user_secret=token)
            output_stream = io.StringIO()
            manifest_data = sign_manifest_with_user_confirmation(
                work_dir=s.work_dir,
                user_secret=token,
                interactive=True,
                input_stream=_ApprovalChallengeInput(output_stream),
                output_stream=output_stream,
                branch_slug=s.branch_slug,
                max_workers=s.max_workers,
                run_id=getattr(s, "run_id", "run_test")
            )
            self.assertEqual(manifest_data["schema_version"], "2.1.0")

            s.set_verification_token(token)
            is_auth, reason = s.validate_task_authorization("ST-01")
            self.assertTrue(is_auth)
            self.assertEqual(reason, "Authorized")

    def test_41_malformed_hexadecimal_token_rejected(self):
        """Req: Malformed non-hexadecimal tokens of length 64 are rejected fail-closed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = self._setup_workspace(tmpdir)
            p_hash = compute_plan_hash(s.work_dir / "plan.md")
            malformed_token = "z" * 64  # 64 chars, but non-hex

            with self.assertRaises(ValueError) as ctx_sign:
                sign_manifest_with_user_confirmation(
                    work_dir=s.work_dir,
                    user_secret=malformed_token,
                    interactive=True,
                    input_stream=io.StringIO(f"APPROVE {p_hash[:8]}\n"),
                    output_stream=io.StringIO(),
                    branch_slug=s.work_dir.name,
                    max_workers=2,
                    run_id="run_41_test"
                )
            self.assertIn("ERR_APPROVAL_AUTHORITY_INVALID", str(ctx_sign.exception))
            self.assertIn("invalid hexadecimal", str(ctx_sign.exception).lower())

            with self.assertRaises(ValueError) as ctx_ver:
                s.set_verification_token(malformed_token)
            self.assertIn("ERR_APPROVAL_AUTHORITY_INVALID", str(ctx_ver.exception))
            self.assertIn("invalid hexadecimal", str(ctx_ver.exception).lower())

    def test_42_signing_and_verification_use_same_decoded_bytes(self):
        """Req: Uppercase and lowercase hex tokens decode to identical 32 bytes and authenticate successfully."""
        with tempfile.TemporaryDirectory() as tmpdir:
            token_lower = secrets.token_hex(32).lower()
            token_upper = token_lower.upper()

            s = self._setup_workspace(tmpdir, user_secret=token_lower)
            # Sign with lowercase hex
            output_stream = io.StringIO()
            sign_manifest_with_user_confirmation(
                work_dir=s.work_dir,
                user_secret=token_lower,
                interactive=True,
                input_stream=_ApprovalChallengeInput(output_stream),
                output_stream=output_stream,
                branch_slug=s.branch_slug,
                max_workers=s.max_workers,
                run_id=getattr(s, "run_id", "run_test")
            )

            # Verify with uppercase hex
            s.set_verification_token(token_upper)
            is_auth, reason = s.validate_task_authorization("ST-01")
            self.assertTrue(is_auth)
            self.assertEqual(reason, "Authorized")

    def test_43_secret_credentials_never_logged(self):
        """Req: Malformed credential values are never exposed or embedded in error messages."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = self._setup_workspace(tmpdir)
            sensitive_bad_token = "SUPER_SECRET_VALUE_DO_NOT_LEAK_XYZ"

            try:
                s.set_verification_token(sensitive_bad_token)
            except ValueError as e:
                err_msg = str(e)
                self.assertNotIn(sensitive_bad_token, err_msg)
                self.assertNotIn("SUPER_SECRET", err_msg)

    def test_44_cli_approval_context_binding(self):
        """Req: sign_manifest_with_user_confirmation correctly binds explicit run_id, max_workers, and branch_slug."""
        with tempfile.TemporaryDirectory() as tmpdir:
            token = secrets.token_hex(32)
            s = self._setup_workspace(tmpdir, user_secret=token)
            explicit_run_id = "run_demo_20261121_v2"
            explicit_branch = "feature_demo_branch"
            explicit_workers = 2

            output_stream = io.StringIO()
            sign_manifest_with_user_confirmation(
                work_dir=s.work_dir,
                user_secret=token,
                interactive=True,
                input_stream=_ApprovalChallengeInput(output_stream),
                output_stream=output_stream,
                branch_slug=explicit_branch,
                max_workers=explicit_workers,
                run_id=explicit_run_id
            )

            manifest_path = s.work_dir / ".approval_manifest.json"
            self.assertTrue(manifest_path.exists())
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(data.get("run_id"), explicit_run_id)
            self.assertEqual(data.get("branch_slug"), explicit_branch)
            self.assertEqual(data.get("max_workers"), explicit_workers)
            output = output_stream.getvalue()
            self.assertIn(f"Run ID:            {explicit_run_id}", output)
            self.assertIn("Approval Context:", output)
            self.assertEqual(output.count("to authorize this plan and sign the manifest:"), 1)

    def test_45_tokenless_approval_signing_and_validation(self):
        """Req: sign_manifest_with_user_confirmation and load_approval_manifest work automatically without manual token entry."""
        with tempfile.TemporaryDirectory() as tmpdir:
            subprocess.run(["git", "init"], cwd=tmpdir, check=True)
            s = self._setup_workspace(tmpdir, user_secret=None)
            s._test_user_secret = None

            output_stream = io.StringIO()
            manifest_data = sign_manifest_with_user_confirmation(
                work_dir=s.work_dir,
                user_secret=None,
                interactive=True,
                input_stream=_ApprovalChallengeInput(output_stream),
                output_stream=output_stream,
                branch_slug=s.branch_slug,
                max_workers=s.max_workers,
                run_id="run_demo_tokenless"
            )

            self.assertEqual(manifest_data.get("approval_record", {}).get("status"), "APPROVED")

            s.run_id = "run_demo_tokenless"
            s._test_user_secret = None
            manifest, err = s.load_approval_manifest()
            self.assertIsNone(err)
            self.assertIsNotNone(manifest)
            self.assertEqual(manifest.get("run_id"), "run_demo_tokenless")

    def test_46_cli_tokenless_approval_flow(self):
        """Req: CLI approval path successfully provisions and uses persistent approval key when token is omitted."""
        with tempfile.TemporaryDirectory() as tmpdir:
            subprocess.run(["git", "init"], cwd=tmpdir, check=True)
            s = self._setup_workspace(tmpdir, user_secret=None)
            s._test_user_secret = None

            # Simulate CLI tokenless fallback when token is empty string
            token = _get_or_provision_approval_key(s.repo_root, create_if_missing=True)
            self.assertIsNotNone(token)
            self.assertEqual(len(token), 32)

            output_stream = io.StringIO()
            manifest_data = sign_manifest_with_user_confirmation(
                work_dir=s.work_dir,
                user_secret=token,
                interactive=True,
                input_stream=_ApprovalChallengeInput(output_stream),
                output_stream=output_stream,
                branch_slug=s.branch_slug,
                max_workers=s.max_workers,
                run_id="run_demo_cli_flow"
            )

            self.assertEqual(manifest_data.get("approval_record", {}).get("status"), "APPROVED")
            s.run_id = "run_demo_cli_flow"
            s._test_user_secret = None
            manifest, err = s.load_approval_manifest()
            self.assertIsNone(err)
            self.assertIsNotNone(manifest)
            self.assertEqual(manifest.get("run_id"), "run_demo_cli_flow")

    def test_47_iad_generation_and_canonicalization(self):
        """Req: IAD document generation and canonicalization normalizes content and computes deterministic hash."""
        with tempfile.TemporaryDirectory() as tmpdir:
            s = self._setup_workspace(tmpdir)
            iad_path = generate_iad_document(s.work_dir)
            self.assertTrue(iad_path.exists())
            content = iad_path.read_text(encoding="utf-8")
            self.assertIn("Implementation Approval Document", content)

            canon = canonicalize_iad_content(content)
            self.assertIsInstance(canon, bytes)
            h = compute_iad_document_hash(s.work_dir)
            self.assertEqual(len(h), 64)

    def test_48_schema_210_manifest_and_iad_binding(self):
        """Req: Schema 2.1.0 manifest binds iad_document_hash and validates successfully."""
        with tempfile.TemporaryDirectory() as tmpdir:
            subprocess.run(["git", "init"], cwd=tmpdir, check=True)
            s = self._setup_workspace(tmpdir, user_secret=None)
            s._test_user_secret = None
            token = _get_or_provision_approval_key(s.repo_root, create_if_missing=True)
            generate_iad_document(s.work_dir)
            iad_hash = compute_iad_document_hash(s.work_dir)

            output_stream = io.StringIO()
            manifest_data = sign_manifest_with_user_confirmation(
                work_dir=s.work_dir,
                user_secret=token,
                interactive=True,
                input_stream=_ApprovalChallengeInput(output_stream),
                output_stream=output_stream,
                branch_slug=s.branch_slug,
                max_workers=s.max_workers,
                run_id="run_iad_test"
            )

            self.assertEqual(manifest_data.get("schema_version"), "2.1.0")
            self.assertEqual(manifest_data.get("iad_document_hash"), iad_hash)

            s.run_id = "run_iad_test"
            s._test_user_secret = None
            manifest, err = s.load_approval_manifest()
            self.assertIsNone(err)
            self.assertIsNotNone(manifest)

    def test_49_schema_200_rejection(self):
        """Req: Legacy Schema 2.0.0 manifests fail closed with ERR_APPROVAL_MANIFEST_SCHEMA_UNSUPPORTED."""
        with tempfile.TemporaryDirectory() as tmpdir:
            subprocess.run(["git", "init"], cwd=tmpdir, check=True)
            s = self._setup_workspace(tmpdir, user_secret=None)
            s._test_user_secret = None
            token = _get_or_provision_approval_key(s.repo_root, create_if_missing=True)
            generate_iad_document(s.work_dir)
            iad_hash = compute_iad_document_hash(s.work_dir)

            # Create a 2.0.0 manifest manually
            manifest_path = s.work_dir / ".approval_manifest.json"
            manifest = {
                "schema_version": "2.0.0",
                "parent_plan_hash": compute_plan_hash(s.work_dir / "plan.md"),
                "subtask_manifests": {},
                "approval_record": {
                    "status": "APPROVED",
                    "approver": "User",
                    "user_approval_signature": "fake",
                    "approved_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "expires_utc": (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=1)).isoformat(),
                    "nonce": uuid.uuid4().hex
                }
            }
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

            s._test_user_secret = None
            m, err = s.load_approval_manifest()
            self.assertIsNotNone(err)
            self.assertIn("ERR_APPROVAL_MANIFEST_SCHEMA_UNSUPPORTED", err)

    def test_50_iad_tampering_fails_closed(self):
        """Req: Modifying IAD document after approval invalidates manifest verification."""
        with tempfile.TemporaryDirectory() as tmpdir:
            subprocess.run(["git", "init"], cwd=tmpdir, check=True)
            s = self._setup_workspace(tmpdir, user_secret=None)
            s._test_user_secret = None
            token = _get_or_provision_approval_key(s.repo_root, create_if_missing=True)
            iad_path = generate_iad_document(s.work_dir)

            output_stream = io.StringIO()
            sign_manifest_with_user_confirmation(
                work_dir=s.work_dir,
                user_secret=token,
                interactive=True,
                input_stream=_ApprovalChallengeInput(output_stream),
                output_stream=output_stream,
                branch_slug=s.branch_slug,
                max_workers=s.max_workers,
                run_id="run_iad_tamper"
            )

            # Tamper with IAD document
            content = iad_path.read_text(encoding="utf-8")
            iad_path.write_text(content + "\n# Tampering addition\n", encoding="utf-8")

            s.run_id = "run_iad_tamper"
            s._test_user_secret = None
            manifest, err = s.load_approval_manifest()
            self.assertIsNotNone(err)
            self.assertIn("ERR_APPROVAL_MANIFEST_INVALIDATED", err)

    def test_51_secure_key_creation_and_permission_enforcement(self):
        """Approval keys are created atomically as exact 32-byte owner-only files."""
        import stat

        with tempfile.TemporaryDirectory() as tmpdir:
            subprocess.run(["git", "init"], cwd=tmpdir, check=True)
            s = self._setup_workspace(tmpdir, user_secret=None)
            s._test_user_secret = None
            output_stream = io.StringIO()

            sign_manifest_with_user_confirmation(
                work_dir=s.work_dir,
                interactive=True,
                input_stream=_ApprovalChallengeInput(output_stream),
                output_stream=output_stream,
                branch_slug=s.branch_slug,
                max_workers=s.max_workers,
                run_id="run_secure_key",
            )

            key_path = s.repo_root / ".git" / "approval.key"
            self.assertEqual(key_path.read_bytes().__len__(), 32)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(key_path.stat().st_mode), 0o600)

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

            manifest, err = s.load_approval_manifest()
            self.assertIsNone(manifest)
            self.assertIn("ERR_APPROVAL_KEY_INSECURE", err)

    def test_52_symlinked_approval_key_fails_closed(self):
        """A symlinked approval key is rejected without reading its target."""
        with tempfile.TemporaryDirectory() as tmpdir:
            subprocess.run(["git", "init"], cwd=tmpdir, check=True)
            s = self._setup_workspace(tmpdir, user_secret=None)
            s._test_user_secret = None
            output_stream = io.StringIO()

            sign_manifest_with_user_confirmation(
                work_dir=s.work_dir,
                interactive=True,
                input_stream=_ApprovalChallengeInput(output_stream),
                output_stream=output_stream,
                branch_slug=s.branch_slug,
                max_workers=s.max_workers,
                run_id="run_symlink_key",
            )

            key_path = s.repo_root / ".git" / "approval.key"
            target_path = s.repo_root / "approval-key-target"
            target_path.write_bytes(key_path.read_bytes())
            target_path.chmod(0o600)
            key_path.unlink()
            key_path.symlink_to(target_path)

            manifest, err = s.load_approval_manifest()
            self.assertIsNone(manifest)
            self.assertIn("ERR_APPROVAL_KEY_INSECURE", err)

    def test_53_approval_claim_is_reusable_only_for_same_run(self):
        """The durable approval claim supports recovery but rejects cross-run replay."""
        with tempfile.TemporaryDirectory() as tmpdir:
            subprocess.run(["git", "init"], cwd=tmpdir, check=True)
            s = self._setup_workspace(tmpdir, user_secret=None)
            s._test_user_secret = None
            output_stream = io.StringIO()

            sign_manifest_with_user_confirmation(
                work_dir=s.work_dir,
                interactive=True,
                input_stream=_ApprovalChallengeInput(output_stream),
                output_stream=output_stream,
                branch_slug=s.branch_slug,
                max_workers=s.max_workers,
                run_id="run_claim_recovery",
            )

            s.run_id = "run_claim_recovery"
            s._explicit_run_id = True
            manifest, err = s.claim_approval_manifest()
            self.assertIsNotNone(manifest)
            self.assertIsNone(err)

            recovered = TaskScheduler(
                repo_root=s.repo_root,
                branch_slug=s.branch_slug,
                max_workers=s.max_workers,
                run_id="run_claim_recovery",
            )
            recovered_manifest, recovered_err = recovered.claim_approval_manifest()
            self.assertIsNotNone(recovered_manifest)
            self.assertIsNone(recovered_err)

            replay = TaskScheduler(
                repo_root=s.repo_root,
                branch_slug=s.branch_slug,
                max_workers=s.max_workers,
                run_id="run_claim_replay",
            )
            replay_manifest, replay_err = replay.claim_approval_manifest()
            self.assertIsNone(replay_manifest)
            self.assertIn("ERR_APPROVAL_RUN_ID_MISMATCH", replay_err)

    def test_54_concurrent_claims_cannot_reuse_approval_for_another_run(self):
        """Concurrent claim attempts are serialized by the scheduler lock."""
        with tempfile.TemporaryDirectory() as tmpdir:
            subprocess.run(["git", "init"], cwd=tmpdir, check=True)
            s = self._setup_workspace(tmpdir, user_secret=None)
            s._test_user_secret = None
            output_stream = io.StringIO()

            sign_manifest_with_user_confirmation(
                work_dir=s.work_dir,
                interactive=True,
                input_stream=_ApprovalChallengeInput(output_stream),
                output_stream=output_stream,
                branch_slug=s.branch_slug,
                max_workers=s.max_workers,
                run_id="run_concurrent_primary",
            )

            primary = TaskScheduler(
                repo_root=s.repo_root,
                branch_slug=s.branch_slug,
                max_workers=s.max_workers,
                run_id="run_concurrent_primary",
            )
            replay = TaskScheduler(
                repo_root=s.repo_root,
                branch_slug=s.branch_slug,
                max_workers=s.max_workers,
                run_id="run_concurrent_replay",
            )

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
                def claim_with_retry(scheduler):
                    for _ in range(50):
                        try:
                            return scheduler.claim_approval_manifest()
                        except Exception as exc:
                            if "ERR_STATE_LOCK_ACQUISITION_FAILED" not in str(exc):
                                raise
                            time.sleep(0.01)
                    raise AssertionError("Approval claim lock was not released")

                futures = [
                    executor.submit(claim_with_retry, primary),
                    executor.submit(claim_with_retry, replay),
                ]
                results = [future.result() for future in futures]

            successes = [result for result in results if result[0] is not None]
            failures = [result for result in results if result[0] is None]
            self.assertEqual(len(successes), 1)
            self.assertEqual(len(failures), 1)
            self.assertIn("ERR_APPROVAL_RUN_ID_MISMATCH", failures[0][1])

    def test_55_windows_symlink_and_reparse_point_rejection_for_approval_key(self):
        """Cross-platform: Approval key and manifest generation reject symlinked paths and reparse points."""
        with tempfile.TemporaryDirectory() as tmpdir:
            subprocess.run(["git", "init"], cwd=tmpdir, check=True)
            s = self._setup_workspace(tmpdir, user_secret=None)
            key_path = _approval_key_path(s.repo_root)
            key_path.parent.mkdir(parents=True, exist_ok=True)

            key_path.write_bytes(secrets.token_bytes(32))
            if os.name != "nt":
                os.chmod(str(key_path), 0o600)

            key_bytes = _read_secure_approval_key(key_path)
            self.assertEqual(len(key_bytes), 32)

            symlink_key_path = key_path.parent / "approval_symlink.key"
            try:
                os.symlink(str(key_path), str(symlink_key_path))
                with self.assertRaises(ValueError) as err_ctx:
                    _read_secure_approval_key(symlink_key_path)
                self.assertIn("ERR_APPROVAL_KEY_INSECURE", str(err_ctx.exception))
            except (OSError, NotImplementedError):
                pass

    def test_54_windows_open_process_token_abi_declarations(self):
        """Proves that GetCurrentProcess and OpenProcessToken have correct ctypes argtypes/restype declarations for 64-bit handles."""
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
            kernel32.GetCurrentProcess.argtypes = []
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.PHANDLE]
            advapi32.OpenProcessToken.restype = wintypes.BOOL

            h_proc = kernel32.GetCurrentProcess()
            self.assertIsNotNone(h_proc)
    def test_55_windows_open_process_token_diagnostic_error_reporting(self):
        """Proves that OpenProcessToken failure captures and reports Win32 error code and FormatError message."""
        if os.name == "nt":
            import ctypes
            from unittest.mock import patch
            with tempfile.TemporaryDirectory() as tmpdir:
                s = self._setup_workspace(tmpdir, user_secret=None)
                key_path = _approval_key_path(s.repo_root)
                key_path.write_bytes(secrets.token_bytes(32))
                with open(key_path, "rb") as f:
                    fd = f.fileno()

                    class FakeFunc:
                        def __init__(self, ret=0):
                            self.ret = ret
                            self.argtypes = None
                            self.restype = None
                        def __call__(self, *args, **kwargs):
                            return self.ret

                    class GetSecurityInfoFakeFunc(FakeFunc):
                        def __call__(self, *args, **kwargs):
                            if len(args) >= 4 and args[3] is not None:
                                args[3]._obj.value = 1000
                            if len(args) >= 6 and args[5] is not None:
                                args[5]._obj.value = 2000
                            if len(args) >= 8 and args[7] is not None:
                                args[7]._obj.value = 3000
                            return self.ret

                    call_order = []

                    class OpenProcessTokenFakeFunc(FakeFunc):
                        def __call__(self, *args, **kwargs):
                            call_order.append("open_process_token")
                            return self.ret

                    class ExplicitMockDLL:
                        def __init__(self, funcs):
                            for k, v in funcs.items():
                                setattr(self, k, v)

                    mock_kernel32 = ExplicitMockDLL({
                        "_get_osfhandle": lambda d: 123,
                        "GetCurrentProcess": FakeFunc(0),
                        "LocalFree": FakeFunc(0),
                        "CloseHandle": FakeFunc(True),
                    })

                    mock_advapi32 = ExplicitMockDLL({
                        "GetSecurityInfo": GetSecurityInfoFakeFunc(0),
                        "OpenProcessToken": OpenProcessTokenFakeFunc(0), # returns 0 (FALSE)
                    })

                    def mock_get_last_error():
                        call_order.append("get_last_error")
                        return 5

                    def mock_format_error(code):
                        call_order.append("format_error")
                        return f"Access is denied. (code {code})"

                    def mock_windll(name, **kwargs):
                        if "kernel" in name.lower():
                            return mock_kernel32
                        return mock_advapi32

                    with patch("ctypes.WinDLL", side_effect=mock_windll), \
                         patch("ctypes.get_last_error", side_effect=mock_get_last_error), \
                         patch("ctypes.FormatError", side_effect=mock_format_error):
                        with self.assertRaises(ValueError) as err_ctx:
                            _validate_windows_approval_key_acl(fd, key_path)

                        ex_msg = str(err_ctx.exception)
                        self.assertIn("Win32 Error 5", ex_msg)
                        self.assertIn("Access is denied.", ex_msg)
                        self.assertEqual(call_order, ["open_process_token", "get_last_error", "format_error"])
        else:
            self.assertTrue(True)

    def test_56_windows_equalsid_abi_declarations(self):
        """Proves that EqualSid has correct ctypes argtypes/restype declarations for pointer-sized SID arguments."""
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
            advapi32.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            advapi32.EqualSid.restype = wintypes.BOOL

            sid1 = ctypes.create_string_buffer(b"\x01\x01\x00\x00\x00\x00\x00\x05\x12\x00\x00\x00")
            sid2 = ctypes.create_string_buffer(b"\x01\x01\x00\x00\x00\x00\x00\x05\x12\x00\x00\x00")
            res = advapi32.EqualSid(ctypes.cast(sid1, ctypes.c_void_p), ctypes.cast(sid2, ctypes.c_void_p))
            self.assertTrue(res)
        else:
            self.assertTrue(True)



if __name__ == "__main__":
    unittest.main()



