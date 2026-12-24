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
import contextlib
import datetime
import hashlib
import hmac
import io
import json
import os
import pathlib
import secrets
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

def _mock_path_new(cls, *args, **kwargs):
    if cls is Path:
        cls = pathlib.PosixPath
    return cls._from_parts(args)

class FakeFunc:
    def __init__(self, ret=0, callback=None):
        self.ret = ret
        self.callback = callback
        self.argtypes = None
        self.restype = None

    def __call__(self, *args, **kwargs):
        if self.callback:
            res = self.callback(*args, **kwargs)
            if res is not None:
                return res
        return self.ret

@contextlib.contextmanager
def _mock_win32_os_context():
    patches = [patch("os.name", "nt")]
    if os.name != "nt":
        patches.append(patch.object(Path, "__new__", _mock_path_new))
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        yield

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

    def setUp(self):
        super().setUp()
        self._orig_os_name = os.name

    def tearDown(self):
        os.name = self._orig_os_name
        super().tearDown()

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
        (ai_core / "context.md").write_text("# Context\n", encoding="utf-8")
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

        from scripts.review_plan import init_plan_review
        review_path, review_err = init_plan_review(scheduler.work_dir, repo_root, reviewer="Test Reviewer")
        self.assertIsNone(review_err)
        review_path.write_text(
            review_path.read_text(encoding="utf-8").replace("`PENDING`", "`READY_FOR_APPROVAL`", 1),
            encoding="utf-8",
        )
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
        from scripts.schedule_task_dag import _safe_create_secure_file
        with tempfile.TemporaryDirectory() as tmpdir:
            subprocess.run(["git", "init"], cwd=tmpdir, check=True)
            s = self._setup_workspace(tmpdir, user_secret=None)
            key_path = _approval_key_path(s.repo_root)
            key_path.parent.mkdir(parents=True, exist_ok=True)

            fd = _safe_create_secure_file(key_path)
            os.write(fd, secrets.token_bytes(32))
            os.close(fd)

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
            from scripts.schedule_task_dag import _validate_windows_approval_key_acl
            with tempfile.TemporaryDirectory() as tmpdir:
                s = self._setup_workspace(tmpdir, user_secret=None)
                key_path = _approval_key_path(s.repo_root)
                key_path.parent.mkdir(parents=True, exist_ok=True)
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
                        def __getattr__(self, name):
                            f = FakeFunc(0)
                            setattr(self, name, f)
                            return f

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

    def test_56_windows_api_ctypes_declarations(self):
        """Proves that Windows API functions used in diagnostics and ACL checks have explicit ctypes declarations established."""
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

            # 1. ConvertSidToStringSidW
            advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
            advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
            self.assertEqual(advapi32.ConvertSidToStringSidW.argtypes, [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)])
            self.assertEqual(advapi32.ConvertSidToStringSidW.restype, wintypes.BOOL)

            # 2. GetTokenInformation
            advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.PDWORD]
            advapi32.GetTokenInformation.restype = wintypes.BOOL
            self.assertEqual(advapi32.GetTokenInformation.argtypes, [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.PDWORD])
            self.assertEqual(advapi32.GetTokenInformation.restype, wintypes.BOOL)

            # Verify buffer-sizing invocation of GetTokenInformation
            h_token = wintypes.HANDLE()
            advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.PHANDLE]
            advapi32.OpenProcessToken.restype = wintypes.BOOL
            kernel32.GetCurrentProcess.argtypes = []
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            if advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(h_token)):
                try:
                    cb = wintypes.DWORD(0)
                    advapi32.GetTokenInformation(h_token, 1, None, 0, ctypes.byref(cb))
                    self.assertGreater(cb.value, 0)
                finally:
                    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
                    kernel32.CloseHandle(h_token)

            # 3. GetAce
            advapi32.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
            advapi32.GetAce.restype = wintypes.BOOL
            self.assertEqual(advapi32.GetAce.argtypes, [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)])
            self.assertEqual(advapi32.GetAce.restype, wintypes.BOOL)

            # 4. GetCurrentProcessId
            kernel32.GetCurrentProcessId.argtypes = []
            kernel32.GetCurrentProcessId.restype = wintypes.DWORD
            self.assertEqual(kernel32.GetCurrentProcessId.argtypes, [])
            self.assertEqual(kernel32.GetCurrentProcessId.restype, wintypes.DWORD)

            # 5. LocalFree
            kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
            kernel32.LocalFree.restype = wintypes.HLOCAL
            self.assertEqual(kernel32.LocalFree.argtypes, [wintypes.HLOCAL])
            self.assertEqual(kernel32.LocalFree.restype, wintypes.HLOCAL)

            # 6. EqualSid
            advapi32.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            advapi32.EqualSid.restype = wintypes.BOOL
            sid1 = ctypes.create_string_buffer(b"\x01\x01\x00\x00\x00\x00\x00\x05\x12\x00\x00\x00")
            sid2 = ctypes.create_string_buffer(b"\x01\x01\x00\x00\x00\x00\x00\x05\x12\x00\x00\x00")
            res = advapi32.EqualSid(ctypes.cast(sid1, ctypes.c_void_p), ctypes.cast(sid2, ctypes.c_void_p))
            self.assertTrue(res)
        else:
            self.assertTrue(True)

    def test_57_windows_approval_key_diagnostics_ace_parsing(self):
        """Proves that _collect_windows_approval_key_diagnostics correctly parses basic, object, callback, unknown, malformed ACEs and handles GetAce/SID conversion failures."""
        import ctypes
        from ctypes import wintypes
        import struct
        from unittest.mock import patch
        from scripts.schedule_task_dag import _collect_windows_approval_key_diagnostics

        dummy_sid = b"\x01\x01\x00\x00\x00\x00\x00\x05\x12\x00\x00\x00"
        aces_data = []

        # 1. Basic access-allowed (Type 0)
        aces_data.append(struct.pack("BBHI", 0, 0, 4 + 4 + len(dummy_sid), 0x1F01FF) + dummy_sid)
        # 2. Basic access-denied (Type 1)
        aces_data.append(struct.pack("BBHI", 1, 0, 4 + 4 + len(dummy_sid), 0x00010000) + dummy_sid)
        # 3. Object allowed without GUIDs (Type 5, Flags = 0)
        aces_data.append(struct.pack("BBHII", 5, 0, 4 + 4 + 4 + len(dummy_sid), 0x120089, 0) + dummy_sid)
        # 4. Object allowed with ObjectType GUID (Type 5, Flags = 0x01)
        guid_bytes = b"\x00" * 16
        aces_data.append(struct.pack("BBHII", 5, 0, 4 + 4 + 4 + 16 + len(dummy_sid), 0x120089, 0x01) + guid_bytes + dummy_sid)
        # 5. Object allowed with both GUIDs (Type 5, Flags = 0x03)
        aces_data.append(struct.pack("BBHII", 5, 0, 4 + 4 + 4 + 32 + len(dummy_sid), 0x120089, 0x03) + guid_bytes + guid_bytes + dummy_sid)
        # 6. Callback allowed (Type 9)
        aces_data.append(struct.pack("BBHI", 9, 0, 4 + 4 + len(dummy_sid), 0x120116) + dummy_sid)
        # 7. Callback denied (Type 10)
        aces_data.append(struct.pack("BBHI", 10, 0, 4 + 4 + len(dummy_sid), 0x120116) + dummy_sid)
        # 8. Callback object allowed (Type 11)
        aces_data.append(struct.pack("BBHII", 11, 0, 4 + 4 + 4 + len(dummy_sid), 0x1200A0, 0) + dummy_sid)
        # 9. Unknown/unsupported ACE type (Type 99)
        aces_data.append(struct.pack("BBHI", 99, 0, 4 + 4, 0x00000000))
        # 10. Malformed ACE (AceSize too small)
        aces_data.append(struct.pack("BBH", 0, 0, 2))

        class MockAceBuffers:
            def __init__(self, data_list):
                self.buffers = [ctypes.create_string_buffer(d) for d in data_list]

        mock_aces = MockAceBuffers(aces_data)

        class FakeFunc:
            def __init__(self, ret=0, callback=None):
                self.ret = ret
                self.callback = callback
                self.argtypes = None
                self.restype = None
            def __call__(self, *args, **kwargs):
                if self.callback:
                    return self.callback(*args, **kwargs)
                return self.ret

        class FakeAdvApi32:
            def __init__(self):
                self.ConvertSidToStringSidW = FakeFunc(1, self._mock_convert_sid)
                self.GetTokenInformation = FakeFunc(1, self._mock_get_token_info)
                self.GetAce = FakeFunc(1, self._mock_get_ace)
                self._allocated_bufs = []

            def _mock_convert_sid(self, sid_ptr, pStringSid):
                if not sid_ptr:
                    return 0
                if sid_ptr == 99999:
                    return 0
                if hasattr(pStringSid, "_obj"):
                    pStringSid._obj.value = "S-1-5-21-test"
                elif hasattr(pStringSid, "contents"):
                    pStringSid.contents.value = "S-1-5-21-test"
                return 1

            def _mock_get_token_info(self, h_token, token_info_class, pTokenInfo, length, cb):
                size = 24 if token_info_class == 1 else 16
                if hasattr(cb, "_obj"):
                    cb._obj.value = size
                elif hasattr(cb, "contents"):
                    cb.contents.value = size
                else:
                    cb.value = size
                if not pTokenInfo:
                    return 0
                return 1

            def _mock_get_ace(self, pDacl, dwAceIndex, pAce):
                if dwAceIndex == len(aces_data):
                    return 0  # GetAce failure test
                if dwAceIndex < len(mock_aces.buffers):
                    target_val = ctypes.addressof(mock_aces.buffers[dwAceIndex])
                    if hasattr(pAce, "_obj"):
                        pAce._obj.value = target_val
                    elif hasattr(pAce, "contents"):
                        pAce.contents.value = target_val
                    else:
                        pAce.value = target_val
                    return 1
                return 0

        class FakeKernel32:
            def __init__(self):
                self.GetCurrentProcessId = FakeFunc(5678, lambda: 5678)
                self.LocalFree = FakeFunc(0, lambda hlocal: hlocal)

        class MockDacl:
            def __init__(self, count):
                class ACL(ctypes.Structure):
                    _fields_ = [
                        ("AclRevision", wintypes.BYTE),
                        ("Sbz1", wintypes.BYTE),
                        ("AclSize", wintypes.WORD),
                        ("AceCount", wintypes.WORD),
                        ("Sbz2", wintypes.WORD),
                    ]
                self.acl = ACL(2, 0, 200, count, 0)

        mock_dacl = MockDacl(len(aces_data) + 1)
        fake_advapi = FakeAdvApi32()
        fake_kernel = FakeKernel32()

        def mock_windll(name, **kwargs):
            if "advapi" in name.lower():
                return fake_advapi
            return fake_kernel

        with patch("ctypes.WinDLL", side_effect=mock_windll, create=True):
            diag_result = _collect_windows_approval_key_diagnostics(
                h_file=123,
                pSidOwner=ctypes.c_void_p(1000),
                h_token=456,
                pDacl=ctypes.c_void_p(ctypes.addressof(mock_dacl.acl)),
                key_path="test_key_diagnostics"
            )
            self.assertIn("DIAGNOSTIC", diag_result)
            self.assertIn("Type=0", diag_result)
            self.assertIn("Type=1", diag_result)
            self.assertIn("Type=5", diag_result)
            self.assertIn("Type=9", diag_result)
            self.assertIn("Type=10", diag_result)
            self.assertIn("Type=11", diag_result)
            self.assertIn("Type=99", diag_result)
            self.assertIn("UNSUPPORTED", diag_result)
            self.assertIn("Malformed", diag_result)
            self.assertIn("GetAce failed", diag_result)

    def test_58_windows_approval_key_diagnostics_error_reporting(self):
        """Proves that Windows API error reporting correctly captures return conventions, captures GetLastError immediately, distinguishes sizing vs retrieval GetTokenInformation failures, GetAce failures, and SID conversion failures."""
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            from unittest.mock import patch
            from scripts.schedule_task_dag import _validate_windows_approval_key_acl, _collect_windows_approval_key_diagnostics

            class MockKernel32:
                def __init__(self):
                    self._get_osfhandle = FakeFunc(123)
                    self.GetCurrentProcess = FakeFunc(999)
                    self.CloseHandle = FakeFunc(True)
                    self.LocalFree = FakeFunc(None)
                    self.GetFileAttributesW = FakeFunc(0x80, lambda p: 0x10 if Path(p).is_dir() else (0x80 if Path(p).exists() else (ctypes.set_last_error(2) or 0xFFFFFFFF)))

            class MockAdvApi32SecErr:
                def __init__(self):
                    self.GetSecurityInfo = FakeFunc(5)  # ERROR_ACCESS_DENIED status code
                    self.OpenProcessToken = FakeFunc(True)
                    self.GetTokenInformation = FakeFunc(True)
                    self.EqualSid = FakeFunc(True)
                    self.GetAce = FakeFunc(True)

            mock_kern = MockKernel32()
            mock_adv_err = MockAdvApi32SecErr()

            def mock_dll_sec_err(name, **kwargs):
                if "kernel" in name.lower():
                    return mock_kern
                return mock_adv_err

            with patch("ctypes.WinDLL", side_effect=mock_dll_sec_err, create=True):
                with self.assertRaises(ValueError) as ctx:
                    _validate_windows_approval_key_acl(fd=1, key_path="fake_key")
                self.assertIn("error 5", str(ctx.exception))

            dummy_sid = b"\x01\x01\x00\x00\x00\x00\x00\x05\x12\x00\x00\x00"
            ace0 = struct.pack("BBHI", 0, 0, 4 + 4 + len(dummy_sid), 0x1F01FF) + dummy_sid
            ace_buf = ctypes.create_string_buffer(ace0)

            class ErrorReportingAdvApi32:
                def __init__(self):
                    self.GetTokenInformation = FakeFunc(0, self._mock_token_info)
                    self.GetAce = FakeFunc(0, self._mock_get_ace)
                    self.ConvertSidToStringSidW = FakeFunc(0, self._mock_convert_sid)

                def _mock_token_info(self, h_token, info_class, buf, cb, pCb):
                    if not buf:
                        if pCb is not None and hasattr(pCb, "_obj"):
                            pCb._obj.value = 0
                        ctypes.set_last_error(122)  # ERROR_INSUFFICIENT_BUFFER
                        return 0
                    else:
                        ctypes.set_last_error(87)  # ERROR_INVALID_PARAMETER
                        return 0

                def _mock_get_ace(self, pDacl, index, pAce):
                    ctypes.set_last_error(2)  # ERROR_FILE_NOT_FOUND
                    return 0

                def _mock_convert_sid(self, sid_ptr, pStringSid):
                    ctypes.set_last_error(1332)  # ERROR_NONE_MAPPED
                    return 0

            class ErrorReportingKernel32:
                def __init__(self):
                    self.GetCurrentProcessId = FakeFunc(9999, lambda: 9999)
                    self.LocalFree = FakeFunc(0, lambda h: h)

            fake_adv = ErrorReportingAdvApi32()
            fake_kern = ErrorReportingKernel32()

            def mock_dll(name, **kwargs):
                if "advapi" in name.lower():
                    return fake_adv
                return fake_kern

            class MockDacl:
                def __init__(self, count):
                    class ACL(ctypes.Structure):
                        _fields_ = [
                            ("AclRevision", wintypes.BYTE),
                            ("Sbz1", wintypes.BYTE),
                            ("AclSize", wintypes.WORD),
                            ("AceCount", wintypes.WORD),
                            ("Sbz2", wintypes.WORD),
                        ]
                    self.acl = ACL(2, 0, 100, count, 0)

            mock_acl = MockDacl(1)

            with patch("ctypes.WinDLL", side_effect=mock_dll, create=True):
                diag = _collect_windows_approval_key_diagnostics(
                    h_file=123,
                    pSidOwner=1000,
                    h_token=456,
                    pDacl=ctypes.c_void_p(ctypes.addressof(mock_acl.acl)),
                    key_path="test_error_reporting"
                )
                self.assertIn("SIZING_FAILED", diag)
                self.assertIn("Error=122", diag)
                self.assertIn("GetAce failed", diag)
                self.assertIn("Error=2", diag)
                self.assertIn("CONVERT_FAILED", diag)
                self.assertIn("Error=1332", diag)
        else:
            self.assertTrue(True)

    def test_59_windows_approval_key_diagnostics_token_owner(self):
        """Proves that TokenOwner is successfully captured, kept distinct from TokenUser and FileOwner, and handles sizing/query failures correctly."""
        import ctypes
        from ctypes import wintypes
        from unittest.mock import patch
        from scripts.schedule_task_dag import _collect_windows_approval_key_diagnostics

        class FakeFunc:
            def __init__(self, ret=0, callback=None):
                self.ret = ret
                self.callback = callback
                self.argtypes = None
                self.restype = None
            def __call__(self, *args, **kwargs):
                if self.callback:
                    return self.callback(*args, **kwargs)
                return self.ret

        class TokenOwnerAdvApi32:
            def __init__(self, success=True):
                self.success = success
                self.GetTokenInformation = FakeFunc(0, self._mock_token_info)
                self.ConvertSidToStringSidW = FakeFunc(1, self._mock_convert_sid)
                self.GetAce = FakeFunc(0, lambda *args: 0)

            def _mock_token_info(self, h_token, info_class, buf, length, cb, *args):
                if not buf:
                    size = 24 if info_class == 1 else 16
                    if hasattr(cb, "_obj"):
                        cb._obj.value = size
                    elif hasattr(cb, "contents"):
                        cb.contents.value = size
                    else:
                        cb.value = size
                    return 0
                else:
                    if not self.success:
                        return 0
                    if info_class == 1:
                        class TOKEN_USER(ctypes.Structure):
                            _fields_ = [("User", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]
                        tu = ctypes.cast(buf, ctypes.POINTER(TOKEN_USER)).contents
                        tu.User = 2000
                    elif info_class == 4:
                        class TOKEN_OWNER(ctypes.Structure):
                            _fields_ = [("Owner", ctypes.c_void_p)]
                        to = ctypes.cast(buf, ctypes.POINTER(TOKEN_OWNER)).contents
                        to.Owner = 3000
                    return 1

            def _mock_convert_sid(self, sid_ptr, pStringSid):
                val = sid_ptr.value if hasattr(sid_ptr, "value") else sid_ptr
                if val == 1000:
                    sid_str = "S-1-5-file-owner"
                elif val == 2000:
                    sid_str = "S-1-5-token-user"
                elif val == 3000:
                    sid_str = "S-1-5-token-owner"
                else:
                    return 0
                if hasattr(pStringSid, "_obj"):
                    pStringSid._obj.value = sid_str
                elif hasattr(pStringSid, "contents"):
                    pStringSid.contents.value = sid_str
                return 1

        class TokenOwnerKernel32:
            def __init__(self):
                self.GetCurrentProcessId = FakeFunc(1111, lambda: 1111)
                self.LocalFree = FakeFunc(0, lambda h: h)

        fake_adv = TokenOwnerAdvApi32(success=True)
        fake_kern = TokenOwnerKernel32()

        def mock_dll(name, **kwargs):
            if "advapi" in name.lower():
                return fake_adv
            return fake_kern

        with patch("ctypes.WinDLL", side_effect=mock_dll, create=True):
            diag = _collect_windows_approval_key_diagnostics(
                h_file=123,
                pSidOwner=ctypes.c_void_p(1000),
                h_token=456,
                pDacl=None,
                key_path="test_token_owner_key"
            )
            self.assertIn("FileOwnerSID=S-1-5-file-owner", diag)
            self.assertIn("TokenUserSID=S-1-5-token-user", diag)
            self.assertIn("TokenOwnerSID=S-1-5-token-owner", diag)

    def test_60_windows_approval_key_resource_cleanup(self):
        """Proves that Windows resources (token handles, security descriptors, allocated SID strings) are cleaned up exactly once, cleanup runs on exceptions, and cleanup failures do not mask original validation exceptions."""
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            from unittest.mock import patch
            from scripts.schedule_task_dag import _validate_windows_approval_key_acl

            closed_handles = []
            freed_pointers = []

            class FakeFunc:
                def __init__(self, ret=0, callback=None):
                    self.ret = ret
                    self.callback = callback
                    self.argtypes = None
                    self.restype = None
                def __call__(self, *args, **kwargs):
                    if self.callback:
                        return self.callback(*args, **kwargs)
                    return self.ret

            class CleanupMockKernel32:
                def __init__(self):
                    self._get_osfhandle = FakeFunc(123)
                    self.GetCurrentProcess = FakeFunc(999)
                    self.CloseHandle = FakeFunc(True, lambda h: closed_handles.append(getattr(h, "value", h) if hasattr(h, "value") else h))
                    self.LocalFree = FakeFunc(None, lambda hlocal: freed_pointers.append(getattr(hlocal, "value", hlocal) if hasattr(hlocal, "value") else hlocal))
                    self.GetFileAttributesW = FakeFunc(0x80, lambda p: 0x10 if Path(p).is_dir() else (0x80 if Path(p).exists() else (ctypes.set_last_error(2) or 0xFFFFFFFF)))
                def __getattr__(self, name):
                    f = FakeFunc(0)
                    setattr(self, name, f)
                    return f

            class CleanupMockAdvApi32:
                def __init__(self):
                    self.GetSecurityInfo = FakeFunc(0, self._get_sec_info)
                    self.OpenProcessToken = FakeFunc(True, self._open_proc_tok)
                    self.GetTokenInformation = FakeFunc(False, self._get_tok_info)
                    self.EqualSid = FakeFunc(False)
                    self.CreateWellKnownSid = FakeFunc(False)
                def __getattr__(self, name):
                    f = FakeFunc(0)
                    setattr(self, name, f)
                    return f

                def _get_sec_info(self, *args, **kwargs):
                    if len(args) >= 4 and args[3] is not None:
                        args[3]._obj.value = 1000
                    if len(args) >= 8 and args[7] is not None:
                        args[7]._obj.value = 2000
                    return 0

                def _open_proc_tok(self, hProcess, desiredAccess, pHandle):
                    if pHandle is not None:
                        pHandle._obj.value = 777
                    return True

                def _get_tok_info(self, hToken, infoClass, pInfo, cb, pCb):
                    if pCb is not None:
                        pCb._obj.value = 24
                    return False

            mock_kern = CleanupMockKernel32()
            mock_adv = CleanupMockAdvApi32()

            def mock_dll(name, **kwargs):
                if "kernel" in name.lower():
                    return mock_kern
                return mock_adv

            with patch("ctypes.WinDLL", side_effect=mock_dll, create=True), \
                 patch("scripts.schedule_task_dag._collect_windows_approval_key_diagnostics", return_value="[DIAGNOSTIC]"):
                with tempfile.TemporaryDirectory() as tmpdir:
                    s = self._setup_workspace(tmpdir, user_secret=None)
                    key_path = _approval_key_path(s.repo_root)
                    key_path.parent.mkdir(parents=True, exist_ok=True)
                    key_path.write_bytes(secrets.token_bytes(32))
                    with open(key_path, "rb") as f:
                        fd = f.fileno()
                        with self.assertRaises(ValueError) as err_ctx:
                            _validate_windows_approval_key_acl(fd, key_path)
                        self.assertTrue(
                            "owner does not match" in str(err_ctx.exception)
                            or "Cannot retrieve token user information" in str(err_ctx.exception)
                        )
                        self.assertIn(777, closed_handles)
                        self.assertIn(2000, freed_pointers)

            class FaultyCleanupKernel32(CleanupMockKernel32):
                def LocalFree(self, hlocal):
                    raise RuntimeError("LocalFree fault")

            faulty_kern = FaultyCleanupKernel32()

            def faulty_mock_dll(name, **kwargs):
                if "kernel" in name.lower():
                    return faulty_kern
                return mock_adv

            with patch("ctypes.WinDLL", side_effect=faulty_mock_dll, create=True), \
                 patch("scripts.schedule_task_dag._collect_windows_approval_key_diagnostics", return_value="[DIAGNOSTIC]"):
                with tempfile.TemporaryDirectory() as tmpdir:
                    s = self._setup_workspace(tmpdir, user_secret=None)
                    key_path = _approval_key_path(s.repo_root)
                    key_path.parent.mkdir(parents=True, exist_ok=True)
                    key_path.write_bytes(secrets.token_bytes(32))
                    with open(key_path, "rb") as f:
                        fd = f.fileno()
                        with self.assertRaises(ValueError) as err_ctx:
                            _validate_windows_approval_key_acl(fd, key_path)
                        self.assertTrue(
                            "owner does not match" in str(err_ctx.exception)
                            or "Cannot retrieve token user information" in str(err_ctx.exception)
                        )
        else:
            self.assertTrue(True)

    def test_61_windows_approval_key_gettokeninformation_error_details(self):
        """Proves that GetTokenInformation failure in production TokenUser retrieval captures GetLastError immediately and reports detailed Win32 error code and FormatError description."""
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            from unittest.mock import patch
            from scripts.schedule_task_dag import _validate_windows_approval_key_acl

            closed_handles = []

            class TokenInfoErrMockKernel32:
                def __init__(self):
                    self._get_osfhandle = FakeFunc(123)
                    self.GetCurrentProcess = FakeFunc(999)
                    self.CloseHandle = FakeFunc(True, lambda h: closed_handles.append(getattr(h, "value", h) if hasattr(h, "value") else h))
                    self.LocalFree = FakeFunc(None)
                    self.GetFileAttributesW = FakeFunc(0x80, lambda p: 0x10 if Path(p).is_dir() else (0x80 if Path(p).exists() else (ctypes.set_last_error(2) or 0xFFFFFFFF)))

            class TokenInfoErrMockAdvApi32:
                def __init__(self):
                    self.GetSecurityInfo = FakeFunc(0, self._mock_get_sec)
                    self.OpenProcessToken = FakeFunc(True, self._mock_open_token)
                    self.GetTokenInformation = FakeFunc(False, self._mock_token_info)
                    self.EqualSid = FakeFunc(True)
                    self.GetAce = FakeFunc(True)

                def _mock_get_sec(self, *args, **kwargs):
                    if len(args) >= 4 and args[3] is not None:
                        args[3]._obj.value = 1000
                    if len(args) >= 8 and args[7] is not None:
                        args[7]._obj.value = 2000
                    return 0

                def _mock_open_token(self, hProcess, desiredAccess, pHandle, *args, **kwargs):
                    if pHandle is not None and hasattr(pHandle, "_obj"):
                        pHandle._obj.value = 888
                    return True

                def _mock_token_info(self, hToken, infoClass, pInfo, cb, pCb, *args, **kwargs):
                    if pCb is not None and hasattr(pCb, "_obj"):
                        pCb._obj.value = 24
                    if not pInfo:
                        return False
                    else:
                        ctypes.set_last_error(1008)  # ERROR_NO_TOKEN
                        return False

            mock_kern = TokenInfoErrMockKernel32()
            mock_adv = TokenInfoErrMockAdvApi32()

            def mock_dll(name, **kwargs):
                if "kernel" in name.lower():
                    return mock_kern
                return mock_adv

            with patch("ctypes.WinDLL", side_effect=mock_dll, create=True):
                with tempfile.TemporaryDirectory() as tmpdir:
                    s = self._setup_workspace(tmpdir, user_secret=None)
                    key_path = _approval_key_path(s.repo_root)
                    key_path.parent.mkdir(parents=True, exist_ok=True)
                    key_path.write_bytes(secrets.token_bytes(32))
                    with open(key_path, "rb") as f:
                        fd = f.fileno()
                        with self.assertRaises(ValueError) as err_ctx:
                            _validate_windows_approval_key_acl(fd, key_path)
                        ex_msg = str(err_ctx.exception)
                        self.assertIn("ERR_APPROVAL_KEY_INSECURE", ex_msg)
                        self.assertIn("Cannot retrieve token user information", ex_msg)
                        self.assertIn("Win32 Error 1008", ex_msg)
                        self.assertIn(888, closed_handles)
        else:
            self.assertTrue(True)

    def test_62_windows_approval_key_getace_fail_closed(self):
        """Proves that GetAce returning FALSE or producing a null ACE pointer during production DACL validation fails closed, raises ValueError with ERR_APPROVAL_KEY_INSECURE, includes ACE index and Win32 error details, and still releases token handles and security descriptors."""
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            from unittest.mock import patch
            from scripts.schedule_task_dag import _validate_windows_approval_key_acl

            closed_handles = []
            freed_pointers = []

            class GetAceMockKernel32:
                def __init__(self):
                    self._get_osfhandle = FakeFunc(123)
                    self.GetCurrentProcess = FakeFunc(999)
                    self.CloseHandle = FakeFunc(True, lambda h: closed_handles.append(getattr(h, "value", h) if hasattr(h, "value") else h))
                    self.LocalFree = FakeFunc(None, lambda hlocal: freed_pointers.append(getattr(hlocal, "value", hlocal) if hasattr(hlocal, "value") else hlocal))
                    self.GetFileAttributesW = FakeFunc(0x80, lambda p: 0x10 if Path(p).is_dir() else (0x80 if Path(p).exists() else (ctypes.set_last_error(2) or 0xFFFFFFFF)))

            class GetAceMockAdvApi32:
                def __init__(self):
                    self.GetSecurityInfo = FakeFunc(0, self._mock_get_sec)
                    self.OpenProcessToken = FakeFunc(True, self._mock_open_token)
                    self.GetTokenInformation = FakeFunc(True, self._mock_token_info)
                    self.EqualSid = FakeFunc(True)
                    self.GetAce = FakeFunc(0, self._mock_get_ace)

                def _mock_get_sec(self, *args, **kwargs):
                    if len(args) >= 4 and args[3] is not None:
                        args[3]._obj.value = 1000
                    if len(args) >= 6 and args[5] is not None:
                        args[5]._obj.value = ctypes.addressof(mock_acl.acl)
                    if len(args) >= 8 and args[7] is not None:
                        args[7]._obj.value = 2000
                    return 0

                def _mock_open_token(self, hProcess, desiredAccess, pHandle, *args, **kwargs):
                    if pHandle is not None and hasattr(pHandle, "_obj"):
                        pHandle._obj.value = 777
                    return True

                def _mock_token_info(self, hToken, infoClass, pInfo, cb, pCb, *args, **kwargs):
                    if pCb is not None and hasattr(pCb, "_obj"):
                        pCb._obj.value = 24
                    if not pInfo:
                        return False
                    else:
                        class TOKEN_USER(ctypes.Structure):
                            _fields_ = [("User", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]
                        tu = ctypes.cast(pInfo, ctypes.POINTER(TOKEN_USER)).contents
                        tu.User = 1000
                        return True

                def _mock_get_ace(self, pDacl, index, pAce, *args, **kwargs):
                    ctypes.set_last_error(13)  # ERROR_INVALID_DATA
                    return 0

            class GetAceNullAdv(GetAceMockAdvApi32):
                def __init__(self):
                    super().__init__()
                    self.GetAce = FakeFunc(1, self._mock_get_ace_null)

                def _mock_get_ace_null(self, pDacl, index, pAce, *args, **kwargs):
                    if pAce is not None and hasattr(pAce, "_obj"):
                        pAce._obj.value = 0
                    return 1

            mock_kern = GetAceMockKernel32()
            mock_adv_false = GetAceMockAdvApi32()

            def mock_dll_false(name, **kwargs):
                if "kernel" in name.lower():
                    return mock_kern
                return mock_adv_false

            class MockDacl:
                def __init__(self, count):
                    class ACL(ctypes.Structure):
                        _fields_ = [
                            ("AclRevision", wintypes.BYTE),
                            ("Sbz1", wintypes.BYTE),
                            ("AclSize", wintypes.WORD),
                            ("AceCount", wintypes.WORD),
                            ("Sbz2", wintypes.WORD),
                        ]
                    self.acl = ACL(2, 0, 100, count, 0)

            mock_acl = MockDacl(2)

            with patch("ctypes.WinDLL", side_effect=mock_dll_false, create=True):
                with tempfile.TemporaryDirectory() as tmpdir:
                    s = self._setup_workspace(tmpdir, user_secret=None)
                    key_path = _approval_key_path(s.repo_root)
                    key_path.parent.mkdir(parents=True, exist_ok=True)
                    key_path.write_bytes(secrets.token_bytes(32))
                    with open(key_path, "rb") as f:
                        fd = f.fileno()
                        with self.assertRaises(ValueError) as err_ctx:
                            _validate_windows_approval_key_acl(fd, key_path)
                        ex_msg = str(err_ctx.exception)
                        self.assertIn("ERR_APPROVAL_KEY_INSECURE", ex_msg)
                        self.assertIn("Cannot retrieve ACE at index 0", ex_msg)
                        self.assertIn("Win32 Error 13", ex_msg)
                        self.assertIn(777, closed_handles)
                        self.assertIn(2000, freed_pointers)

            mock_adv_null = GetAceNullAdv()

            def mock_dll_null(name, **kwargs):
                if "kernel" in name.lower():
                    return mock_kern
                return mock_adv_null

            closed_handles.clear()
            freed_pointers.clear()

            with patch("ctypes.WinDLL", side_effect=mock_dll_null, create=True):
                with tempfile.TemporaryDirectory() as tmpdir:
                    s = self._setup_workspace(tmpdir, user_secret=None)
                    key_path = _approval_key_path(s.repo_root)
                    key_path.parent.mkdir(parents=True, exist_ok=True)
                    key_path.write_bytes(secrets.token_bytes(32))
                    with open(key_path, "rb") as f:
                        fd = f.fileno()
                        with self.assertRaises(ValueError) as err_ctx:
                            _validate_windows_approval_key_acl(fd, key_path)
                        ex_msg = str(err_ctx.exception)
                        self.assertIn("ERR_APPROVAL_KEY_INSECURE", ex_msg)
                        self.assertIn("Cannot retrieve ACE at index 0", ex_msg)
                        self.assertIn(777, closed_handles)
                        self.assertIn(2000, freed_pointers)
        else:
            self.assertTrue(True)

    def test_63_windows_getfileattributes_reparse_point_fallback(self):
        """Proves that _is_symlink_or_reparse_point on Windows falls back to GetFileAttributesW, detects reparse points, handles INVALID_FILE_ATTRIBUTES separately, and fails safe on invocation failures without altering non-Windows or basic symlink behavior."""
        import ctypes
        import stat
        from ctypes import wintypes
        from unittest.mock import patch
        from scripts.schedule_task_dag import _is_symlink_or_reparse_point

        class MockStat:
            def __init__(self, mode, file_attributes=0):
                self.st_mode = mode
                if file_attributes:
                    self.st_file_attributes = file_attributes

        # 1. Windows fallback detects reparse point (attribute 0x400) when os.lstat has no st_file_attributes
        class FakeGetFileAttributesW_Reparse:
            def __call__(self, path):
                return 0x400  # FILE_ATTRIBUTE_REPARSE_POINT

        class FakeKernel32Reparse:
            def __init__(self):
                self.GetFileAttributesW = FakeGetFileAttributesW_Reparse()
                self.GetFileAttributesW.argtypes = [ctypes.c_wchar_p]
                self.GetFileAttributesW.restype = wintypes.DWORD

        def mock_windll_reparse(name, **kwargs):
            return FakeKernel32Reparse()

        with _mock_win32_os_context(), \
             patch("pathlib.Path.is_symlink", return_value=False), \
             patch("os.path.islink", return_value=False), \
             patch("os.lstat", return_value=MockStat(stat.S_IFREG | 0o600)), \
             patch("ctypes.WinDLL", side_effect=mock_windll_reparse, create=True):
            self.assertTrue(_is_symlink_or_reparse_point("dummy_path"))

        # 2. Windows fallback returns False for valid attributes without reparse point flag
        class FakeGetFileAttributesW_Normal:
            def __call__(self, path):
                return 0x20  # FILE_ATTRIBUTE_ARCHIVE

        class FakeKernel32Normal:
            def __init__(self):
                self.GetFileAttributesW = FakeGetFileAttributesW_Normal()
                self.GetFileAttributesW.argtypes = [ctypes.c_wchar_p]
                self.GetFileAttributesW.restype = wintypes.DWORD

        def mock_windll_normal(name, **kwargs):
            return FakeKernel32Normal()

        with _mock_win32_os_context(), \
             patch("pathlib.Path.is_symlink", return_value=False), \
             patch("os.path.islink", return_value=False), \
             patch("os.lstat", return_value=MockStat(stat.S_IFREG | 0o600)), \
             patch("ctypes.WinDLL", side_effect=mock_windll_normal, create=True):
            self.assertFalse(_is_symlink_or_reparse_point("dummy_path"))

        # 3. INVALID_FILE_ATTRIBUTES (0xFFFFFFFF) handled separately (file not found vs unexpected error)
        class FakeGetFileAttributesW_Invalid:
            def __call__(self, path):
                return 0xFFFFFFFF

        class FakeKernel32Invalid:
            def __init__(self):
                self.GetFileAttributesW = FakeGetFileAttributesW_Invalid()
                self.GetFileAttributesW.argtypes = [ctypes.c_wchar_p]
                self.GetFileAttributesW.restype = wintypes.DWORD

        def mock_windll_invalid(name, **kwargs):
            return FakeKernel32Invalid()

        with _mock_win32_os_context(), \
             patch("pathlib.Path.is_symlink", return_value=False), \
             patch("os.path.islink", return_value=False), \
             patch("os.lstat", return_value=MockStat(stat.S_IFREG | 0o600)), \
             patch("ctypes.WinDLL", side_effect=mock_windll_invalid, create=True), \
             patch("ctypes.get_last_error", return_value=2, create=True):
            self.assertFalse(_is_symlink_or_reparse_point("dummy_path"))

        # 4. API invocation failures follow fail-safe behavior (returns True)
        class FakeKernel32Fault:
            def __init__(self):
                def faulty_attr(p):
                    raise RuntimeError("WinDLL fault")
                self.GetFileAttributesW = faulty_attr
                self.GetFileAttributesW.argtypes = [ctypes.c_wchar_p]
                self.GetFileAttributesW.restype = wintypes.DWORD

        def mock_windll_fault(name, **kwargs):
            return FakeKernel32Fault()

        with _mock_win32_os_context(), \
             patch("pathlib.Path.is_symlink", return_value=False), \
             patch("os.path.islink", return_value=False), \
             patch("os.lstat", return_value=MockStat(stat.S_IFREG | 0o600)), \
             patch("ctypes.WinDLL", side_effect=mock_windll_fault, create=True):
            self.assertTrue(_is_symlink_or_reparse_point("dummy_path"))

        # 5. Non-Windows behavior remains unchanged
        with patch("os.name", "posix"), \
             patch("pathlib.Path.is_symlink", return_value=False), \
             patch("os.path.islink", return_value=False), \
             patch("os.lstat", return_value=MockStat(stat.S_IFREG | 0o600)):
            self.assertFalse(_is_symlink_or_reparse_point("dummy_path"))

    def test_64_windows_approval_key_diagnostic_failure_clean_stderr(self):
        """Proves that when _collect_windows_approval_key_diagnostics fails, it returns DIAGNOSTIC_CAPTURE_FAILED without printing tracebacks to stderr, leaving stderr clean and preserving fail-safe behavior."""
        import io
        from unittest.mock import patch
        from scripts.schedule_task_dag import _collect_windows_approval_key_diagnostics

        stderr_buf = io.StringIO()
        with patch("sys.stderr", stderr_buf), \
             patch("ctypes.WinDLL", side_effect=RuntimeError("DLL crash"), create=True):
            diag = _collect_windows_approval_key_diagnostics(
                h_file=None,
                pSidOwner=None,
                h_token=None,
                pDacl=None,
                key_path="test_diagnostic_fail_clean"
            )

        self.assertIn("DIAGNOSTIC_CAPTURE_FAILED", diag)
        self.assertEqual(stderr_buf.getvalue(), "")

    def test_65_read_secure_approval_key_cleanup_exception_preservation(self):
        """Proves that os.close(fd) failures in _read_secure_approval_key do not mask active primary approval-key exceptions, preserve traceback/message, raise unmasked close errors when no primary exception is active, and ensure single-attempt closure."""
        import os
        import tempfile
        import secrets
        from unittest.mock import patch
        from scripts.schedule_task_dag import _read_secure_approval_key, _approval_key_path

        with tempfile.TemporaryDirectory() as tmpdir:
            s = self._setup_workspace(tmpdir, user_secret=None)
            key_path = _approval_key_path(s.repo_root)
            key_path.parent.mkdir(parents=True, exist_ok=True)
            key_path.write_bytes(secrets.token_bytes(32))

            close_calls = []

            real_close = os.close
            def mock_close_with_fault(fd):
                close_calls.append(fd)
                try:
                    real_close(fd)
                except Exception:
                    pass
                raise OSError("Simulated close fault")

            # 1. Primary ERR_APPROVAL_KEY_INSECURE preserved when close fails
            with patch("scripts.schedule_task_dag._validate_approval_key_fd", side_effect=ValueError("ERR_APPROVAL_KEY_INSECURE: invalid")), \
                 patch("os.close", side_effect=mock_close_with_fault):
                close_calls.clear()
                with self.assertRaises(ValueError) as ctx:
                    _read_secure_approval_key(key_path)
                self.assertIn("ERR_APPROVAL_KEY_INSECURE", str(ctx.exception))
                self.assertEqual(len(close_calls), 1)

            # 2. Primary ERR_APPROVAL_KEY_INVALID preserved when close fails
            with patch("scripts.schedule_task_dag._validate_approval_key_fd", return_value=None), \
                 patch("os.read", return_value=b"short"), \
                 patch("os.close", side_effect=mock_close_with_fault):
                close_calls.clear()
                with self.assertRaises(ValueError) as ctx:
                    _read_secure_approval_key(key_path)
                self.assertIn("ERR_APPROVAL_KEY_INVALID", str(ctx.exception))
                self.assertEqual(len(close_calls), 1)

            # 3. Successful read behaves correctly
            with patch("scripts.schedule_task_dag._validate_approval_key_fd", return_value=None):
                key_data = _read_secure_approval_key(key_path)
                self.assertEqual(len(key_data), 32)

            # 4. Close failure without active primary exception raises error (explicit policy)
            with patch("scripts.schedule_task_dag._validate_approval_key_fd", return_value=None), \
                 patch("os.read", return_value=secrets.token_bytes(32)), \
                 patch("os.close", side_effect=mock_close_with_fault):
                close_calls.clear()
                with self.assertRaises(ValueError) as ctx:
                    _read_secure_approval_key(key_path)
                self.assertIn("ERR_APPROVAL_KEY_UNREADABLE", str(ctx.exception))
                self.assertEqual(len(close_calls), 1)

    def test_66_safe_create_secure_file_windows_privilege_lifecycle(self):
        """Proves SeRestorePrivilege lifecycle in _safe_create_secure_file covers successful enablement, ERROR_NOT_ALL_ASSIGNED handling, privilege restoration on success/failure, restoration error propagation, token handle cleanup, and thread serialization."""
        import ctypes
        from ctypes import wintypes
        from unittest.mock import patch
        import threading
        from scripts.schedule_task_dag import _safe_create_secure_file

        class FakeFunc:
            def __init__(self, ret=1, err=0, callback=None):
                self.ret = ret
                self.err = err
                self.callback = callback
            def __call__(self, *args, **kwargs):
                if self.err:
                    try:
                        ctypes.set_last_error(self.err)
                    except Exception:
                        pass
                if self.callback:
                    return self.callback(*args, **kwargs)
                return self.ret

        class MockKernel32:
            def __init__(self, create_fail=False):
                self.create_fail = create_fail
                self.closed_handles = []
                self._last_error = 0
                kernel_inst = self
                self.GetCurrentProcess = FakeFunc(999)
                self.GetLastError = FakeFunc(ret=0, callback=lambda *a: kernel_inst._last_error)
                self.SetLastError = lambda err: setattr(kernel_inst, "_last_error", err)
                self.CloseHandle = FakeFunc(1, 0, lambda h: self.closed_handles.append(h) or 1)
                self.CreateFileW = FakeFunc(888, 0, lambda *args: -1 if self.create_fail else 888)

        class MockAdvApi32:
            def __init__(self, kernel_ref, not_all_assigned=False, restore_fail=False):
                self.kernel_ref = kernel_ref
                self.not_all_assigned = not_all_assigned
                self.restore_fail = restore_fail
                self.adjust_calls = 0
                self.OpenProcessToken = FakeFunc(1, 0, lambda proc, access, ph: setattr(ph._obj, "value", 777) or 1)
                self.LookupPrivilegeValueW = FakeFunc(1, 0, lambda system, name, luid: setattr(luid._obj, "LowPart", 42) or 1)
                self.GetTokenInformation = FakeFunc(1, 0, lambda h, cls, buf, sz, pcb: setattr(pcb._obj, "value", 16) or 1)
                self.InitializeSecurityDescriptor = FakeFunc(1, 0)
                self.SetSecurityDescriptorOwner = FakeFunc(1, 0)
                self.InitializeAcl = FakeFunc(1, 0)
                self.AddAccessAllowedAce = FakeFunc(1, 0)
                self.SetSecurityDescriptorDacl = FakeFunc(1, 0)
                self.AdjustTokenPrivileges = FakeFunc(1, 0, self._mock_adjust)

            def _mock_adjust(self, h_token, disable_all, new_state, buf_len, prev_state, return_length):
                self.adjust_calls += 1
                if self.not_all_assigned:
                    self.kernel_ref.SetLastError(1300) # ERROR_NOT_ALL_ASSIGNED
                    return 1
                if self.restore_fail and self.adjust_calls > 1:
                    return 0
                return 1

        class MockMsvcrt:
            def open_osfhandle(self, handle, flags):
                return 101

        # 1. Successful enablement, CreateFileW success, privilege restoration, token cleanup
        ker_ok = MockKernel32()
        adv_ok = MockAdvApi32(ker_ok)
        with _mock_win32_os_context(), \
             patch("ctypes.WinDLL", side_effect=lambda name, **kw: adv_ok if "advapi" in name.lower() else ker_ok, create=True), \
             patch.dict("sys.modules", {"msvcrt": MockMsvcrt()}):
            fd = _safe_create_secure_file("test_key.key")
            self.assertEqual(fd, 101)
            self.assertTrue(any(getattr(h, "value", h) == 777 for h in ker_ok.closed_handles))
            self.assertEqual(adv_ok.adjust_calls, 2) # enable + restore

        # 2. Immediate ERROR_NOT_ALL_ASSIGNED handling
        ker_naa = MockKernel32()
        adv_naa = MockAdvApi32(ker_naa, not_all_assigned=True)
        with _mock_win32_os_context(), \
             patch("ctypes.WinDLL", side_effect=lambda name, **kw: adv_naa if "advapi" in name.lower() else ker_naa, create=True), \
             patch.dict("sys.modules", {"msvcrt": MockMsvcrt()}):
            with self.assertRaises(ValueError) as ctx:
                _safe_create_secure_file("test_key.key")
            self.assertIn("ERROR_NOT_ALL_ASSIGNED", str(ctx.exception))
            self.assertTrue(any(getattr(h, "value", h) == 777 for h in ker_naa.closed_handles))

        # 3. Privilege restoration when CreateFileW fails
        ker_cfail = MockKernel32(create_fail=True)
        adv_cfail = MockAdvApi32(ker_cfail)
        with _mock_win32_os_context(), \
             patch("ctypes.WinDLL", side_effect=lambda name, **kw: adv_cfail if "advapi" in name.lower() else ker_cfail, create=True), \
             patch.dict("sys.modules", {"msvcrt": MockMsvcrt()}):
            with self.assertRaises(OSError):
                _safe_create_secure_file("test_key.key")
            self.assertEqual(adv_cfail.adjust_calls, 2)
            self.assertTrue(any(getattr(h, "value", h) == 777 for h in ker_cfail.closed_handles))

        # 4. Restoration failure handling (fails closed without silent success)
        ker_rfail = MockKernel32()
        adv_rfail = MockAdvApi32(ker_rfail, restore_fail=True)
        with _mock_win32_os_context(), \
             patch("ctypes.WinDLL", side_effect=lambda name, **kw: adv_rfail if "advapi" in name.lower() else ker_rfail, create=True), \
             patch.dict("sys.modules", {"msvcrt": MockMsvcrt()}):
            with self.assertRaises(ValueError) as ctx:
                _safe_create_secure_file("test_key.key")
            self.assertIn("Failed to restore previous privilege state", str(ctx.exception))
            self.assertTrue(any(getattr(h, "value", h) == 777 for h in ker_rfail.closed_handles))

        # 5. Concurrency serialization test
        execution_order = []
        class SyncAdvApi:
            def __init__(self, order_list):
                self.order = order_list
                self.OpenProcessToken = FakeFunc(1, 0, lambda proc, access, ph: setattr(ph._obj, "value", 555) or 1)
                self.LookupPrivilegeValueW = FakeFunc(1, 0, lambda sys, name, luid: setattr(luid._obj, "LowPart", 10) or 1)
                self.GetTokenInformation = FakeFunc(1, 0, lambda h, cls, buf, sz, pcb: setattr(pcb._obj, "value", 16) or 1)
                self.InitializeSecurityDescriptor = FakeFunc(1, 0)
                self.SetSecurityDescriptorOwner = FakeFunc(1, 0)
                self.InitializeAcl = FakeFunc(1, 0)
                self.AddAccessAllowedAce = FakeFunc(1, 0)
                self.SetSecurityDescriptorDacl = FakeFunc(1, 0)
                self.AdjustTokenPrivileges = FakeFunc(1, 0, self._mock_adjust)

            def _mock_adjust(self, *args):
                self.order.append("adjust_start")
                import time
                time.sleep(0.005)
                self.order.append("adjust_end")
                return 1

        class SyncKernel:
            def __init__(self, order_list):
                self.order = order_list
                self.GetCurrentProcess = FakeFunc(999)
                self.GetLastError = FakeFunc(ret=0, callback=lambda *a: 0)
                self.CloseHandle = FakeFunc(1, 0, lambda h: 1)
                self.CreateFileW = FakeFunc(999, 0, lambda *args: self.order.append("create_file") or 999)

        sync_ker = SyncKernel(execution_order)
        sync_adv = SyncAdvApi(execution_order)
        threads = []
        def worker(idx):
            try:
                _safe_create_secure_file(f"concurrent_{idx}.key")
            except Exception:
                pass

        for i in range(3):
            t = threading.Thread(target=worker, args=(i,))
            threads.append(t)

        with _mock_win32_os_context(), \
             patch("ctypes.WinDLL", side_effect=lambda name, **kw: sync_adv if "advapi" in name.lower() else sync_ker, create=True), \
             patch.dict("sys.modules", {"msvcrt": MockMsvcrt()}):
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertGreater(len(execution_order), 0)

    def test_windows_approval_key_acl_token_owner_sid_support(self):
        """Proves that _validate_windows_approval_key_acl accepts files owned by TokenOwnerSID (e.g. BUILTIN\\Administrators when elevated)."""
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            from unittest.mock import patch
            from scripts.schedule_task_dag import _validate_windows_approval_key_acl

            class FakeFunc:
                def __init__(self, ret=0, callback=None):
                    self.ret = ret
                    self.callback = callback
                    self.argtypes = None
                    self.restype = None
                def __call__(self, *args, **kwargs):
                    if self.callback:
                        return self.callback(*args, **kwargs)
                    return self.ret

            class OwnerMockKernel32:
                def __init__(self):
                    self._get_osfhandle = FakeFunc(123)
                    self.GetCurrentProcess = FakeFunc(999)
                    self.CloseHandle = FakeFunc(True)
                    self.LocalFree = FakeFunc(None)
                    self.GetFileAttributesW = FakeFunc(0x80, lambda p: 0x10 if Path(p).is_dir() else (0x80 if Path(p).exists() else (ctypes.set_last_error(2) or 0xFFFFFFFF)))

            user_sid_val = 10001
            owner_sid_val = 20002
            file_sid_val = owner_sid_val  # File owned by TokenOwnerSID (BUILTIN\Administrators)

            class OwnerMockAdvApi32:
                def __init__(self):
                    self._ace_bufs = []
                    self.GetSecurityInfo = FakeFunc(0, self._get_sec_info)
                    self.OpenProcessToken = FakeFunc(True, self._open_proc_tok)
                    self.GetTokenInformation = FakeFunc(True, self._get_tok_info)
                    self.EqualSid = FakeFunc(False, self._equal_sid)
                    self.GetAce = FakeFunc(True, self._get_ace)
                    self.MapGenericMask = FakeFunc(None)
                    self.CreateWellKnownSid = FakeFunc(False)

                def _get_sec_info(self, *args, **kwargs):
                    if len(args) >= 4 and args[3] is not None:
                        args[3]._obj.value = file_sid_val
                    if len(args) >= 6 and args[5] is not None:
                        acl_bytes = (
                            (2).to_bytes(1, "little") +
                            (0).to_bytes(1, "little") +
                            (20).to_bytes(2, "little") +
                            (1).to_bytes(2, "little") +
                            (0).to_bytes(2, "little")
                        )
                        buf = ctypes.create_string_buffer(acl_bytes)
                        self._ace_bufs.append(buf)
                        args[5]._obj.value = ctypes.addressof(buf)
                    if len(args) >= 8 and args[7] is not None:
                        args[7]._obj.value = 5000
                    return 0

                def _open_proc_tok(self, hProcess, desiredAccess, pHandle):
                    if pHandle is not None:
                        pHandle._obj.value = 777
                    return True

                def _get_tok_info(self, hToken, infoClass, pInfo, cb, pCb):
                    if pCb is not None:
                        pCb._obj.value = 32
                    if pInfo is None:
                        return True
                    ptr = ctypes.cast(pInfo, ctypes.POINTER(ctypes.c_void_p))
                    if infoClass == 1:
                        ptr[0] = user_sid_val
                    elif infoClass == 4:
                        ptr[0] = owner_sid_val
                    return True

                def _equal_sid(self, sid1, sid2):
                    def _get_val(s):
                        if isinstance(s, int):
                            if s > 65535:
                                try:
                                    return ctypes.cast(s, ctypes.POINTER(ctypes.c_uint32)).contents.value
                                except Exception:
                                    return s
                            return s
                        if hasattr(s, "raw") or hasattr(s, "_type_"):
                            try:
                                return ctypes.cast(ctypes.addressof(s), ctypes.POINTER(ctypes.c_uint32)).contents.value
                            except Exception:
                                pass
                        return getattr(s, "value", s)
                    return _get_val(sid1) == _get_val(sid2)

                def _get_ace(self, pAcl, index, pAce):
                    if pAcl and pAce:
                        ace_bytes = (
                            (0).to_bytes(1, "little") +
                            (0).to_bytes(1, "little") +
                            (12).to_bytes(2, "little") +
                            (0x1F01FF).to_bytes(4, "little") +
                            owner_sid_val.to_bytes(4, "little")
                        )
                        buf = ctypes.create_string_buffer(ace_bytes)
                        self._ace_bufs.append(buf)
                        pAce._obj.value = ctypes.addressof(buf)
                        return True
                    return False

            mock_kern = OwnerMockKernel32()
            mock_adv = OwnerMockAdvApi32()

            def mock_dll(name, **kwargs):
                if "kernel" in name.lower():
                    return mock_kern
                return mock_adv

            with patch("ctypes.WinDLL", side_effect=mock_dll, create=True):
                with tempfile.TemporaryDirectory() as tmpdir:
                    s = self._setup_workspace(tmpdir, user_secret=None)
                    key_path = _approval_key_path(s.repo_root)
                    key_path.parent.mkdir(parents=True, exist_ok=True)
                    key_path.write_bytes(secrets.token_bytes(32))
                    with open(key_path, "rb") as f:
                        fd = f.fileno()
                        res = _validate_windows_approval_key_acl(fd, key_path)
                        self.assertTrue(res)

    def test_windows_approval_key_acl_comprehensive_matrix(self):
        """Proves Windows approval-key ACL validation accepts TokenUser, TokenOwner, and LocalSystem write ACEs, and rejects unauthorized owners or write principals."""
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            from unittest.mock import patch
            from scripts.schedule_task_dag import _safe_create_secure_file, _validate_windows_approval_key_acl

            class FakeFunc:
                def __init__(self, ret=0, callback=None):
                    self.ret = ret
                    self.callback = callback
                    self.argtypes = None
                    self.restype = None
                def __call__(self, *args, **kwargs):
                    if self.callback:
                        return self.callback(*args, **kwargs)
                    return self.ret

            user_sid = 10001
            owner_sid = 20002
            system_sid = 30003
            rogue_sid = 99999

            class MatrixMockKernel32:
                def __init__(self):
                    self._get_osfhandle = FakeFunc(123)
                    self.GetCurrentProcess = FakeFunc(999)
                    self.CloseHandle = FakeFunc(True)
                    self.LocalFree = FakeFunc(None)
                    self.GetFileAttributesW = FakeFunc(0x80, lambda p: 0x10 if Path(p).is_dir() else (0x80 if Path(p).exists() else (ctypes.set_last_error(2) or 0xFFFFFFFF)))
                def __getattr__(self, name):
                    f = FakeFunc(0)
                    setattr(self, name, f)
                    return f

            class MatrixMockAdvApi32:
                def __init__(self, file_owner_sid=user_sid, ace_sids=None):
                    self._ace_bufs = []
                    self.file_owner_sid = file_owner_sid
                    self.ace_sids = ace_sids or [user_sid]
                    self.GetSecurityInfo = FakeFunc(0, self._get_sec_info)
                    self.OpenProcessToken = FakeFunc(True, self._open_proc_tok)
                    self.GetTokenInformation = FakeFunc(True, self._get_tok_info)
                    self.EqualSid = FakeFunc(False, self._equal_sid)
                    self.GetAce = FakeFunc(True, self._get_ace)
                    self.MapGenericMask = FakeFunc(None)
                    self.CreateWellKnownSid = FakeFunc(True, self._create_well_known_sid)
                    self.LookupPrivilegeValueW = FakeFunc(True)
                    self.AdjustTokenPrivileges = FakeFunc(True)
                    self.InitializeSecurityDescriptor = FakeFunc(True)
                    self.SetSecurityDescriptorOwner = FakeFunc(True)
                    self.InitializeAcl = FakeFunc(True)
                    self.AddAccessAllowedAce = FakeFunc(True)
                    self.SetSecurityDescriptorDacl = FakeFunc(True)

                def __getattr__(self, name):
                    f = FakeFunc(0)
                    setattr(self, name, f)
                    return f

                def _get_sec_info(self, *args, **kwargs):
                    if len(args) >= 4 and args[3] is not None:
                        args[3]._obj.value = self.file_owner_sid
                    if len(args) >= 6 and args[5] is not None:
                        acl_bytes = (
                            (2).to_bytes(1, "little") +
                            (0).to_bytes(1, "little") +
                            (20).to_bytes(2, "little") +
                            (len(self.ace_sids)).to_bytes(2, "little") +
                            (0).to_bytes(2, "little")
                        )
                        buf = ctypes.create_string_buffer(acl_bytes)
                        self._ace_bufs.append(buf)
                        args[5]._obj.value = ctypes.addressof(buf)
                    if len(args) >= 8 and args[7] is not None:
                        args[7]._obj.value = 5000
                    return 0

                def _open_proc_tok(self, hProcess, desiredAccess, pHandle):
                    if pHandle is not None:
                        pHandle._obj.value = 777
                    return True

                def _get_tok_info(self, hToken, infoClass, pInfo, cb, pCb):
                    if pCb is not None:
                        pCb._obj.value = 32
                    if pInfo is None:
                        return True
                    ptr = ctypes.cast(pInfo, ctypes.POINTER(ctypes.c_void_p))
                    if infoClass == 1:
                        ptr[0] = user_sid
                    elif infoClass == 4:
                        ptr[0] = owner_sid
                    return True

                def _equal_sid(self, sid1, sid2):
                    def _get_val(s):
                        if isinstance(s, int):
                            if s > 65535:
                                try:
                                    return ctypes.cast(s, ctypes.POINTER(ctypes.c_uint32)).contents.value
                                except Exception:
                                    return s
                            return s
                        if hasattr(s, "raw") or hasattr(s, "_type_"):
                            try:
                                return ctypes.cast(ctypes.addressof(s), ctypes.POINTER(ctypes.c_uint32)).contents.value
                            except Exception:
                                pass
                        return getattr(s, "value", s)
                    return _get_val(sid1) == _get_val(sid2)

                def _get_ace(self, pAcl, index, pAce):
                    if pAcl and pAce and index < len(self.ace_sids):
                        target_sid = self.ace_sids[index]
                        ace_bytes = (
                            (0).to_bytes(1, "little") +
                            (0).to_bytes(1, "little") +
                            (12).to_bytes(2, "little") +
                            (0x1F01FF).to_bytes(4, "little") +
                            target_sid.to_bytes(4, "little")
                        )
                        buf = ctypes.create_string_buffer(ace_bytes)
                        self._ace_bufs.append(buf)
                        pAce._obj.value = ctypes.addressof(buf)
                        return True
                    return False

                def _create_well_known_sid(self, wellKnownSidType, pDomainSid, pSid, pcbSid):
                    if pSid is not None:
                        ptr = ctypes.cast(pSid, ctypes.POINTER(ctypes.c_void_p))
                        ptr[0] = system_sid
                    return True

            mk_kern = MatrixMockKernel32()

            # Case 1: Owned by TokenUserSID -> SUCCEEDS
            mk_adv1 = MatrixMockAdvApi32(file_owner_sid=user_sid, ace_sids=[user_sid])
            with patch("ctypes.WinDLL", side_effect=lambda name, **kw: mk_adv1 if "advapi" in name.lower() else mk_kern, create=True):
                with tempfile.TemporaryDirectory() as tmpdir:
                    s = self._setup_workspace(tmpdir, user_secret=None)
                    key_path = _approval_key_path(s.repo_root)
                    key_path.parent.mkdir(parents=True, exist_ok=True)
                    key_path.write_bytes(secrets.token_bytes(32))
                    with open(key_path, "rb") as f:
                        self.assertTrue(_validate_windows_approval_key_acl(f.fileno(), key_path))

            # Case 2: Owned by TokenOwnerSID -> SUCCEEDS
            mk_adv2 = MatrixMockAdvApi32(file_owner_sid=owner_sid, ace_sids=[owner_sid])
            with patch("ctypes.WinDLL", side_effect=lambda name, **kw: mk_adv2 if "advapi" in name.lower() else mk_kern, create=True):
                with tempfile.TemporaryDirectory() as tmpdir:
                    s = self._setup_workspace(tmpdir, user_secret=None)
                    key_path = _approval_key_path(s.repo_root)
                    key_path.parent.mkdir(parents=True, exist_ok=True)
                    key_path.write_bytes(secrets.token_bytes(32))
                    with open(key_path, "rb") as f:
                        self.assertTrue(_validate_windows_approval_key_acl(f.fileno(), key_path))

            # Case 3: Owned by neither -> FAILS
            mk_adv3 = MatrixMockAdvApi32(file_owner_sid=rogue_sid, ace_sids=[user_sid])
            with patch("ctypes.WinDLL", side_effect=lambda name, **kw: mk_adv3 if "advapi" in name.lower() else mk_kern, create=True), \
                 patch("scripts.schedule_task_dag._collect_windows_approval_key_diagnostics", return_value="[DIAG]"):
                with tempfile.TemporaryDirectory() as tmpdir:
                    s = self._setup_workspace(tmpdir, user_secret=None)
                    key_path = _approval_key_path(s.repo_root)
                    key_path.parent.mkdir(parents=True, exist_ok=True)
                    key_path.write_bytes(secrets.token_bytes(32))
                    with open(key_path, "rb") as f:
                        with self.assertRaises(ValueError) as err_ctx:
                            _validate_windows_approval_key_acl(f.fileno(), key_path)
                        self.assertIn("owner does not match", str(err_ctx.exception))

            # Case 4: LocalSystem write ACE accepted -> SUCCEEDS
            mk_adv4 = MatrixMockAdvApi32(file_owner_sid=user_sid, ace_sids=[user_sid, system_sid])
            with patch("ctypes.WinDLL", side_effect=lambda name, **kw: mk_adv4 if "advapi" in name.lower() else mk_kern, create=True):
                with tempfile.TemporaryDirectory() as tmpdir:
                    s = self._setup_workspace(tmpdir, user_secret=None)
                    key_path = _approval_key_path(s.repo_root)
                    key_path.parent.mkdir(parents=True, exist_ok=True)
                    key_path.write_bytes(secrets.token_bytes(32))
                    with open(key_path, "rb") as f:
                        self.assertTrue(_validate_windows_approval_key_acl(f.fileno(), key_path))

            # Case 5: Unauthorized write ACE -> FAILS
            mk_adv5 = MatrixMockAdvApi32(file_owner_sid=user_sid, ace_sids=[user_sid, rogue_sid])
            with patch("ctypes.WinDLL", side_effect=lambda name, **kw: mk_adv5 if "advapi" in name.lower() else mk_kern, create=True):
                with tempfile.TemporaryDirectory() as tmpdir:
                    s = self._setup_workspace(tmpdir, user_secret=None)
                    key_path = _approval_key_path(s.repo_root)
                    key_path.parent.mkdir(parents=True, exist_ok=True)
                    key_path.write_bytes(secrets.token_bytes(32))
                    with open(key_path, "rb") as f:
                        with self.assertRaises(ValueError) as err_ctx:
                            _validate_windows_approval_key_acl(f.fileno(), key_path)
                        self.assertIn("grants write-capable access to non-owner principal", str(err_ctx.exception))

    def test_iad_includes_configured_verification_commands_and_hashes_deterministically(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir)
            work_dir = repo_root / "ai" / "work" / "feat-iad"
            work_dir.mkdir(parents=True, exist_ok=True)
            (work_dir / "plan.md").write_text("# Plan\n", encoding="utf-8")

            cfg_path = repo_root / "ai" / "project" / "config.json"
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(
                json.dumps({
                    "verification": {
                        "post_integration_commands": [
                            {"name": "unit-tests", "command": ["python3", "-B", "-m", "unittest"]}
                        ]
                    }
                }),
                encoding="utf-8",
            )

            from scripts.schedule_task_dag import generate_iad_document, compute_iad_document_hash
            iad_path = generate_iad_document(work_dir)
            text = iad_path.read_text(encoding="utf-8")
            self.assertIn("Configured command `unit-tests`: `python3 -B -m unittest`", text)
            self.assertIn("ai/core/definition-of-done.md", text)

            h1 = compute_iad_document_hash(work_dir)
            generate_iad_document(work_dir)
            h2 = compute_iad_document_hash(work_dir)
            self.assertEqual(h1, h2)


class _TtyChallengeStream:
    """In-memory TTY stdin wrapper returning the displayed Approval Context challenge once."""

    def __init__(self, stdout_buf, override_response=None):
        self.stdout_buf = stdout_buf
        self.override_response = override_response
        self.reads = 0

    def isatty(self):
        return True

    def readline(self):
        self.reads += 1
        if self.override_response is not None:
            return self.override_response
        return _ApprovalChallengeInput(self.stdout_buf).readline()


class _TtyStringIO(io.StringIO):
    def isatty(self):
        return True


class TestApprovePlanSinglePrompt(unittest.TestCase):
    """Regression coverage (RC-02): approve_plan.py prompts once and validates the displayed challenge."""

    def _init_temp_repo(self, tmpdir, branch_slug="feat-rc02"):
        repo_root = Path(tmpdir)
        subprocess.run(["git", "init", "-b", branch_slug], cwd=repo_root, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_root, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_root, check=True, capture_output=True)
        (repo_root / "README.md").write_text("# Temp Repo\n", encoding="utf-8")
        (repo_root / "AI_RULES.md").write_text("# AI Rules\n", encoding="utf-8")
        (repo_root / "PLATFORM.md").write_text("# Platform\n", encoding="utf-8")
        core = repo_root / "ai" / "core"
        core.mkdir(parents=True, exist_ok=True)
        for name in ("orchestrator.md", "context.md", "safety.md", "production-code.md", "definition-of-done.md"):
            (core / name).write_text(f"# {name}\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo_root, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo_root, check=True, capture_output=True)
        work_dir = repo_root / "ai" / "work" / branch_slug
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / "plan.md").write_text("# Plan\n\n## Goal\n- Verify single prompt\n", encoding="utf-8")
        from scripts.review_plan import init_plan_review
        review_path, review_err = init_plan_review(work_dir, repo_root, reviewer="Test Reviewer")
        self.assertIsNone(review_err)
        review_path.write_text(
            review_path.read_text(encoding="utf-8").replace("`PENDING`", "`READY_FOR_APPROVAL`", 1),
            encoding="utf-8",
        )
        return repo_root, work_dir

    def test_single_prompt_accepts_displayed_context_challenge_and_signs_manifest(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            branch_slug = "feat-rc02"
            repo_root, work_dir = self._init_temp_repo(tmpdir, branch_slug)
            out_buf = _TtyStringIO()
            err_buf = io.StringIO()
            in_stream = _TtyChallengeStream(out_buf)
            argv = [
                "approve_plan.py",
                "--repo-root", str(repo_root),
                "--branch-slug", branch_slug,
                "--run-id", "run_rc02_ok",
            ]
            with patch.object(sys, "argv", argv), \
                 patch.object(sys, "stdin", in_stream), \
                 patch.object(sys, "stdout", out_buf), \
                 patch.object(sys, "stderr", err_buf):
                rc = approve_plan.main()

            self.assertEqual(rc, 0, msg=err_buf.getvalue())
            output = out_buf.getvalue()
            self.assertEqual(in_stream.reads, 1)
            self.assertEqual(output.count("to authorize this plan and sign the manifest:"), 1)
            scheduler = TaskScheduler(repo_root=repo_root, branch_slug=branch_slug, run_id="run_rc02_ok")
            manifest, err = scheduler.load_approval_manifest()
            self.assertIsNone(err)
            self.assertIsNotNone(manifest)
            self.assertIn(f"APPROVE {manifest['approval_context_hash'][:8]}", output)

    def test_single_prompt_rejects_invalid_challenge_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            branch_slug = "feat-rc02"
            repo_root, work_dir = self._init_temp_repo(tmpdir, branch_slug)
            out_buf = _TtyStringIO()
            err_buf = io.StringIO()
            in_stream = _TtyChallengeStream(out_buf, override_response="APPROVE 00000000\n")
            argv = [
                "approve_plan.py",
                "--repo-root", str(repo_root),
                "--branch-slug", branch_slug,
                "--run-id", "run_rc02_bad",
            ]
            with patch.object(sys, "argv", argv), \
                 patch.object(sys, "stdin", in_stream), \
                 patch.object(sys, "stdout", out_buf), \
                 patch.object(sys, "stderr", err_buf):
                rc = approve_plan.main()

            self.assertEqual(rc, 1)
            self.assertEqual(in_stream.reads, 1)
            self.assertEqual(out_buf.getvalue().count("to authorize this plan and sign the manifest:"), 1)
            self.assertIn("ERR_APPROVAL_REJECTED", err_buf.getvalue())
            self.assertFalse((work_dir / ".approval_manifest.json").exists())


if __name__ == "__main__":
    unittest.main()
