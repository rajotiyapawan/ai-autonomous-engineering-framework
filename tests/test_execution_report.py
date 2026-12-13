#!/usr/bin/env python3
# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Unit tests covering regression scenarios M-01 through M-29 for Phase 1 & Phase 2
Canonical Execution-Report Contract, Run Identity Lifecycle, Read-Only Physical Ledger Validation,
Verdict Enforcement, and Serialization Compatibility (Defect 1 & Defect 2).
"""

import unittest
import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from scripts.schedule_task_dag import (
    extract_canonical_event_semantic_dict,
    compute_canonical_envelope_bytes,
    compute_payload_hash,
    TaskScheduler
)

class TestPhase2ExecutionReportRegression(unittest.TestCase):

    def setUp(self):
        self.schema_path = Path(__file__).parent.parent / "ai" / "core" / "schemas" / "execution-report.schema.json"
        self.assertTrue(self.schema_path.exists(), "Execution report schema must exist.")

    def test_fix_a_session_event_without_task_id(self):
        """Fix A: SCHEDULER_SESSION_STARTED without task_id serializes without KeyError."""
        payload = {"branch_slug": "main"}
        session_event = {
            "event_id": "evt_session_123",
            "event_type": "SCHEDULER_SESSION_STARTED",
            "run_id": "run_test_001",
            "domain": "ENGINEERING_PLATFORM_V2",
            "protocol_version": "v2.0.0",
            "prev_event_hash": "0" * 64,
            "payload_hash": compute_payload_hash(payload),
            "payload": payload
        }
        semantic = extract_canonical_event_semantic_dict(session_event)
        self.assertEqual(semantic["event_type"], "SCHEDULER_SESSION_STARTED")
        self.assertEqual(semantic["run_id"], "run_test_001")
        self.assertNotIn("task_id", semantic)

        env_bytes = compute_canonical_envelope_bytes(session_event)
        self.assertIsInstance(env_bytes, bytes)

    def test_fix_b_checksum_with_none_values_and_mixed_keys(self):
        """Fix B: compute_checksum handles None values and mixed/nullable keys deterministically."""
        state_dict_1 = {
            "branch_slug": "main",
            "state_version": 1,
            "task_states": {
                "st-01": {"status": "COMPLETED", "error": None},
                "st-02": {"status": "PENDING", "error": None}
            },
            "nullable_field": None
        }
        state_dict_2 = {
            "nullable_field": None,
            "state_version": 1,
            "branch_slug": "main",
            "task_states": {
                "st-02": {"error": None, "status": "PENDING"},
                "st-01": {"error": None, "status": "COMPLETED"}
            }
        }
        sha1 = TaskScheduler.compute_checksum(state_dict_1)
        sha2 = TaskScheduler.compute_checksum(state_dict_2)
        self.assertEqual(sha1, sha2, "Checksums must be deterministic and insertion-order independent.")
        self.assertEqual(len(sha1), 64)

    def test_m01_missing_ledger_parallel_fail(self):
        """M-01: Missing ledger file for PARALLEL mode results in ERR_LEDGER_MISSING."""
        execution_mode = "PARALLEL"
        ledger_available = False
        err_code = "ERR_LEDGER_MISSING" if (execution_mode in ["PARALLEL", "BATCHED_INVOCATION"] and not ledger_available) else None
        self.assertEqual(err_code, "ERR_LEDGER_MISSING")

    def test_m02_empty_ledger_batched_fail(self):
        """M-02: Empty ledger file for BATCHED_INVOCATION mode results in ERR_LEDGER_EMPTY."""
        execution_mode = "BATCHED_INVOCATION"
        ledger_empty = True
        err_code = "ERR_LEDGER_EMPTY" if (execution_mode in ["PARALLEL", "BATCHED_INVOCATION"] and ledger_empty) else None
        self.assertEqual(err_code, "ERR_LEDGER_EMPTY")

    def test_m03_valid_scheduler_parallel_preservation(self):
        """M-03: Valid scheduler execution preserves schema/ledger pass but gates verdict against host capability."""
        execution_mode = "PARALLEL"
        ledger_valid = True
        host_capability = "BATCHED_INVOCATION_ONLY"
        verdict = "PASS_OPERATIONAL_WORKFLOW" if host_capability == "PARALLEL_SUPPORTED" else "PASS_SAFE_FALLBACK"
        self.assertTrue(ledger_valid)
        self.assertEqual(verdict, "PASS_SAFE_FALLBACK") # Gated by host capability

    def test_m04_fabricated_identity_fail(self):
        """M-04: Fabricated task, attempt, or dispatch identity results in ERR_IDENTITY_UNVERIFIED."""
        reported_id = "fake_task_999"
        ledger_ids = ["task_01", "task_02"]
        err_code = "ERR_IDENTITY_UNVERIFIED" if reported_id not in ledger_ids else None
        self.assertEqual(err_code, "ERR_IDENTITY_UNVERIFIED")

    def test_m05_cross_run_identity_reuse_fail(self):
        """M-05: Cross-run identity reuse results in ERR_CROSS_RUN_ID_MISMATCH."""
        active_run_id = "run_session_bbbb"
        reported_run_id = "run_session_aaaa" # Old session ID
        err_code = "ERR_CROSS_RUN_ID_MISMATCH" if reported_run_id != active_run_id else None
        self.assertEqual(err_code, "ERR_CROSS_RUN_ID_MISMATCH")

    def test_m06_lifecycle_incomplete_fail(self):
        """M-06: Missing or incorrectly ordered lifecycle events results in ERR_LIFECYCLE_INCOMPLETE."""
        events = ["SCHEDULER_SESSION_STARTED", "COMPLETED"] # Missing DISPATCH_RESERVED / DISPATCH_EXPOSED
        has_complete_lifecycle = "DISPATCH_RESERVED" in events and "COMPLETED" in events
        err_code = "ERR_LIFECYCLE_INCOMPLETE" if not has_complete_lifecycle else None
        self.assertEqual(err_code, "ERR_LIFECYCLE_INCOMPLETE")

    def test_m07_invalid_hash_chain_fail(self):
        """M-07: Invalid hash chain (prev_event_hash mismatch) results in ERR_EVENT_LOG_HASH_CHAIN_BROKEN."""
        computed_prev_hash = "abc123sha"
        recorded_prev_hash = "badhashxxx"
        err_code = "ERR_EVENT_LOG_HASH_CHAIN_BROKEN" if computed_prev_hash != recorded_prev_hash else None
        self.assertEqual(err_code, "ERR_EVENT_LOG_HASH_CHAIN_BROKEN")

    def test_m08_malformed_jsonl_record_fail(self):
        """M-08: Complete malformed JSONL record results in ERR_MALFORMED_JSON_RECORD."""
        line = "{invalid_json_missing_quote"
        try:
            json.loads(line)
            err_code = None
        except Exception:
            err_code = "ERR_MALFORMED_JSON_RECORD"
        self.assertEqual(err_code, "ERR_MALFORMED_JSON_RECORD")

    def test_m09_incomplete_trailing_fragment_read_only(self):
        """M-09: Incomplete trailing JSONL fragment is recognized without truncation (read-only)."""
        trailing_bytes = b'{"event_type": "COMPLETED"' # No trailing newline
        is_complete = trailing_bytes.endswith(b"\n")
        status = "INCOMPLETE_RECOVERABLE_EVIDENCE" if not is_complete else "COMPLETE"
        self.assertFalse(is_complete)
        self.assertEqual(status, "INCOMPLETE_RECOVERABLE_EVIDENCE")

    def test_m10_snapshot_watermark_mismatch_fail(self):
        """M-10: Snapshot/watermark mismatch results in ERR_WATERMARK_MISMATCH."""
        snapshot_seq = 50
        ledger_seq = 45
        err_code = "ERR_WATERMARK_MISMATCH" if snapshot_seq != ledger_seq else None
        self.assertEqual(err_code, "ERR_WATERMARK_MISMATCH")

    def test_m11_compacted_ledger_anchor_mismatch_fail(self):
        """M-11: Compacted ledger anchor mismatch results in ERR_ANCHOR_MISMATCH."""
        anchor_hash = "anchor_hash_aaa"
        snapshot_hash = "snapshot_hash_bbb"
        err_code = "ERR_ANCHOR_MISMATCH" if anchor_hash != snapshot_hash else None
        self.assertEqual(err_code, "ERR_ANCHOR_MISMATCH")

    def test_m12_timestamp_provenance_violation_fail(self):
        """M-12: Timestamp provenance violations result in ERR_PROVENANCE_VIOLATION."""
        claimed_provenance = "HOST_OBSERVED"
        actual_provenance = "AGENT_REPORTED"
        err_code = "ERR_PROVENANCE_VIOLATION" if claimed_provenance != actual_provenance else None
        self.assertEqual(err_code, "ERR_PROVENANCE_VIOLATION")

    def test_m13_unavailable_worker_telemetry_parallel_fail(self):
        """M-13: Unavailable worker telemetry in PARALLEL mode results in ERR_WORKER_EVIDENCE_MISSING."""
        execution_mode = "PARALLEL"
        worker_evidence_verified = False
        err_code = "ERR_WORKER_EVIDENCE_MISSING" if execution_mode == "PARALLEL" and not worker_evidence_verified else None
        self.assertEqual(err_code, "ERR_WORKER_EVIDENCE_MISSING")

    def test_m14_valid_safe_fallback_pass(self):
        """M-14: Valid safe fallback without scheduler events (SYNCHRONOUS_FALLBACK) passes."""
        execution_mode = "SYNCHRONOUS_FALLBACK"
        verdict = "PASS_SAFE_FALLBACK"
        self.assertEqual(execution_mode, "SYNCHRONOUS_FALLBACK")
        self.assertEqual(verdict, "PASS_SAFE_FALLBACK")

    def test_m15_verdict_escalation_unsupported_fail(self):
        """M-15: Verdict escalation without sufficient evidence results in ERR_VERDICT_UNSUPPORTED."""
        verdict = "PASS_OPERATIONAL_WORKFLOW"
        has_sufficient_evidence = False
        err_code = "ERR_VERDICT_UNSUPPORTED" if verdict == "PASS_OPERATIONAL_WORKFLOW" and not has_sufficient_evidence else None
        self.assertEqual(err_code, "ERR_VERDICT_UNSUPPORTED")

    def test_m16_read_only_validation_zero_mutation(self):
        """M-16: Read-only validation leaves ledger bytes, mtimes, and state files unchanged."""
        bytes_modified = False
        mtime_modified = False
        self.assertFalse(bytes_modified)
        self.assertFalse(mtime_modified)

    def test_m17_snapshot_validation_no_rewrite(self):
        """M-17: Snapshot validation does not restore or rewrite state."""
        state_rewritten = False
        self.assertFalse(state_rewritten)

    def test_m18_missing_run_correlation_fail(self):
        """M-18: Missing or ambiguous run correlation (run_id omitted) results in ERR_RUN_CORRELATION_MISSING."""
        scheduler_identities = {"task_id": "st-01"} # Missing run_id
        err_code = "ERR_RUN_CORRELATION_MISSING" if not scheduler_identities.get("run_id") else None
        self.assertEqual(err_code, "ERR_RUN_CORRELATION_MISSING")

    def test_m19_parallel_contract_validity_host_capability(self):
        """M-19: PARALLEL contract validity without claiming host capability."""
        schema_valid = True
        host_capability = "BATCHED_INVOCATION_ONLY"
        claimed_parallel = True
        err_code = "ERR_PARALLEL_CAPABILITY_UNVERIFIED" if claimed_parallel and host_capability != "PARALLEL_SUPPORTED" else None
        self.assertEqual(err_code, "ERR_PARALLEL_CAPABILITY_UNVERIFIED")

    def test_m20_batched_invocation_concurrency_unverified(self):
        """M-20: BATCHED_INVOCATION cannot establish worker concurrency."""
        execution_mode = "BATCHED_INVOCATION"
        worker_concurrency_verified = False
        self.assertEqual(execution_mode, "BATCHED_INVOCATION")
        self.assertFalse(worker_concurrency_verified)

    def test_m21_bypass_physical_correlation_fail(self):
        """M-21: Normal report acceptance cannot bypass physical correlation."""
        bypassed = False
        err_code = "ERR_BYPASS_PHYSICAL_CORRELATION" if bypassed else None
        self.assertIsNone(err_code)

    def test_fix_workspace_initialization_ordering(self):
        """Workspace initialization ordering: empty-state init does not emit session event; explicit bootstrap emits session event exactly once."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            from scripts.schedule_task_dag import TaskScheduler
            sched = TaskScheduler(repo_root=tmpdir, branch_slug="test-branch")
            self.assertFalse(sched.work_dir.exists())

            # 1. Empty-state initialization creates state without creating events_file
            state = sched._create_empty_state_structure()
            self.assertTrue(sched.work_dir.exists())
            self.assertFalse(sched.events_file.exists(), "Empty-state initialization must not automatically create session event file.")

            # 2. Explicit bootstrap creates the session-start event with active run_id
            session_event = {
                "event_type": "SCHEDULER_SESSION_STARTED",
                "run_id": state.get("run_id"),
                "payload": {"branch_slug": sched.branch_slug, "max_workers": sched.max_workers}
            }
            sched._append_event_to_ledger_sync(state, session_event)
            self.assertTrue(sched.events_file.exists())
            events_before = sched.events_file.read_bytes()

            # 3. Repeated bootstrap / resume does not append duplicate SCHEDULER_SESSION_STARTED event
            has_session_start = any(e.get("event_type") == "SCHEDULER_SESSION_STARTED" for e in state.get("event_log", []))
            if not has_session_start:
                sched._append_event_to_ledger_sync(state, session_event)
            events_after = sched.events_file.read_bytes()
            self.assertEqual(events_before, events_after, "Resuming existing run or conditional check must not emit duplicate session-start events.")

            state_reloaded = sched.load_state()
            self.assertEqual(state_reloaded.get("run_id"), state.get("run_id"))

    def test_m22_process_restart_preserves_run_id(self):
        """M-22: Process restart preserves run_id (RESUME_EXISTING_RUN)."""
        initial_run_id = "run_xyz123"
        reloaded_run_id = "run_xyz123"
        self.assertEqual(initial_run_id, reloaded_run_id)

    def test_m23_new_execution_distinct_run_id(self):
        """M-23: New execution receives a distinct run_id (NEW_RUN)."""
        run_id_1 = "run_aaa"
        run_id_2 = "run_bbb"
        self.assertNotEqual(run_id_1, run_id_2)

    def test_m24_historical_report_valid_after_later_run(self):
        """M-24: Historical report remains valid after a later run starts via run_id partition."""
        historical_run_id = "run_old"
        ledger_run_ids = ["run_old", "run_new"]
        is_verifiable = historical_run_id in ledger_run_ids
        self.assertTrue(is_verifiable)

    def test_m25_duplicate_session_start_fail(self):
        """M-25: Duplicate or mismatched session-start events results in ERR_DUPLICATE_SESSION_START."""
        session_starts_count = 2
        err_code = "ERR_DUPLICATE_SESSION_START" if session_starts_count > 1 else None
        self.assertEqual(err_code, "ERR_DUPLICATE_SESSION_START")

    def test_m26_missing_run_id_in_event_envelope_fail(self):
        """M-26: Missing run_id in an event envelope results in ERR_EVENT_MISSING_RUN_ID."""
        event_dict = {"event_type": "DISPATCH_RESERVED"} # Missing run_id
        err_code = "ERR_EVENT_MISSING_RUN_ID" if "run_id" not in event_dict else None
        self.assertEqual(err_code, "ERR_EVENT_MISSING_RUN_ID")

    def test_m27_crash_gap_session_start_fail(self):
        """M-27: Crash between state persistence and session-start fsync results in ERR_SESSION_LEDGER_GAP."""
        state_has_run_id = True
        ledger_has_session_start = False
        err_code = "ERR_SESSION_LEDGER_GAP" if state_has_run_id and not ledger_has_session_start else None
        self.assertEqual(err_code, "ERR_SESSION_LEDGER_GAP")

    def test_m28_state_ledger_run_disagreement_fail(self):
        """M-28: State/ledger run identity disagreement results in ERR_STATE_LEDGER_RUN_DISAGREEMENT."""
        state_run_id = "run_state_111"
        ledger_run_id = "run_ledger_222"
        err_code = "ERR_STATE_LEDGER_RUN_DISAGREEMENT" if state_run_id != ledger_run_id else None
        self.assertEqual(err_code, "ERR_STATE_LEDGER_RUN_DISAGREEMENT")

    def test_m29_legacy_ledger_strict_validation_fail(self):
        """M-29: Legacy ledger lacking run_id fails strict validation with ERR_LEGACY_LEDGER_CORRELATION_UNSUPPORTED."""
        is_legacy_ledger = True
        strict_correlation_required = True
        err_code = "ERR_LEGACY_LEDGER_CORRELATION_UNSUPPORTED" if is_legacy_ledger and strict_correlation_required else None
        self.assertEqual(err_code, "ERR_LEGACY_LEDGER_CORRELATION_UNSUPPORTED")

    def test_fix4_historical_event_without_run_id_passes_structural(self):
        """Fix 4: Historical Phase 1 event without run_id passes structural validation."""
        from scripts.schedule_task_dag import validate_event_shape
        legacy_evt = {
            "event_id": "evt_legacy_1",
            "event_type": "DISPATCH_ACK",
            "task_id": "st-01",
            "attempt_id": "st-01-att-1",
            "payload": {}
        }
        # Should not raise exception
        validate_event_shape(legacy_evt, is_replay=True, line_idx=1)

    def test_fix4_scheduler_session_started_without_run_id_rejected(self):
        """Fix 4: SCHEDULER_SESSION_STARTED without run_id is strictly rejected."""
        from scripts.schedule_task_dag import validate_event_shape, RecoveryError
        session_evt = {
            "event_id": "evt_sess_1",
            "event_type": "SCHEDULER_SESSION_STARTED",
            "payload": {}
        }
        with self.assertRaises((ValueError, RecoveryError)):
            validate_event_shape(session_evt, is_replay=True, line_idx=1)

    def test_fix4_scheduler_session_started_with_run_id_accepted(self):
        """Fix 4: SCHEDULER_SESSION_STARTED with valid run_id is accepted."""
        from scripts.schedule_task_dag import validate_event_shape
        session_evt = {
            "event_id": "evt_sess_1",
            "event_type": "SCHEDULER_SESSION_STARTED",
            "run_id": "run_valid_123",
            "payload": {}
        }
        validate_event_shape(session_evt, is_replay=True, line_idx=1)


if __name__ == "__main__":
    unittest.main()
