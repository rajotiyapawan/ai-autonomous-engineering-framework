#!/usr/bin/env python3
# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Unit and Integration Test Suite for Deterministic Acceptance Criteria Closure Enforcement (WP5-13).
Validates closure records against authoritative specifications, evidence binding, approval provenance,
fingerprint matching, outcome calculation, and lifecycle integration.
"""

import os
import sys
import json
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import validate_platform_state

class TestAcceptanceCriteriaClosure(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.TemporaryDirectory()
        self.repo_root = Path(self.test_dir.name)

        # Create minimal repo structure
        (self.repo_root / "ai" / "core" / "schemas").mkdir(parents=True, exist_ok=True)
        (self.repo_root / "ai" / "work" / "test-branch").mkdir(parents=True, exist_ok=True)

        self.spec_data = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "spec_id": "spec-001",
            "created_utc": "2026-10-28T12:00:00",
            "original_prompt": "Test prompt",
            "request_summary": "Test summary",
            "scope": {
                "functional_scope": ["app"],
                "explicit_exclusions": []
            },
            "requirements": [
                {
                    "requirement_id": "REQ-001",
                    "description": "Test requirement",
                    "source_reference": "prompt",
                    "category": "functional",
                    "acceptance_criteria": [
                        {
                            "ac_id": "REQ-001-AC-001",
                            "description": "Test AC 1"
                        },
                        {
                            "ac_id": "REQ-001-AC-002",
                            "description": "Test AC 2"
                        }
                    ],
                    "clarification_status": "confirmed"
                }
            ],
            "constraints": [],
            "assumptions": [],
            "dependencies": [],
            "ambiguities": [],
            "execution_readiness": {
                "structurally_valid": True,
                "clarification_required": False,
                "ready_for_plan": True,
                "approval_required": True
            }
        }

        self.spec_file = self.repo_root / "ai" / "work" / "test-branch" / "spec.json"
        with open(self.spec_file, "w", encoding="utf-8") as f:
            json.dump(self.spec_data, f, indent=2)

        self.spec_fingerprint = validate_platform_state.calculate_spec_fingerprint(self.spec_file)

    def tearDown(self):
        self.test_dir.cleanup()

    def test_01_all_verified_with_multiple_evidence_pass(self):
        ev1 = self.repo_root / "test_file1.kt"
        ev1.write_text("class Test1 {}", encoding="utf-8")
        ev2 = self.repo_root / "test_file2.kt"
        ev2.write_text("class Test2 {}", encoding="utf-8")

        closure_data = {
            "schema_version": "1.0.0",
            "spec_fingerprint": self.spec_fingerprint,
            "closures": [
                {
                    "ac_id": "REQ-001-AC-001",
                    "disposition": "VERIFIED",
                    "evidence_references": [
                        {"path": "test_file1.kt", "evidence_type": "test_implementation"},
                        {"path": "test_file2.kt", "evidence_type": "test_execution", "execution_result": "PASSED"}
                    ]
                },
                {
                    "ac_id": "REQ-001-AC-002",
                    "disposition": "VERIFIED",
                    "evidence_references": [
                        {"path": "test_file1.kt", "evidence_type": "test_implementation"}
                    ]
                }
            ]
        }
        closure_file = self.repo_root / "ai" / "work" / "test-branch" / "acceptance_criteria_closure.json"
        with open(closure_file, "w", encoding="utf-8") as f:
            json.dump(closure_data, f, indent=2)

        result = validate_platform_state.validate_acceptance_criteria_closure(
            self.repo_root, "test-branch", strict_mode=True
        )
        self.assertTrue(result["success"])
        self.assertEqual(result["outcome"], "PASS")

    def test_02_missing_disposition_fail(self):
        closure_data = {
            "schema_version": "1.0.0",
            "spec_fingerprint": self.spec_fingerprint,
            "closures": [
                {
                    "ac_id": "REQ-001-AC-001",
                    "evidence_references": [{"path": "foo", "evidence_type": "test_implementation"}]
                },
                {
                    "ac_id": "REQ-001-AC-002",
                    "disposition": "VERIFIED",
                    "evidence_references": [{"path": "foo", "evidence_type": "test_implementation"}]
                }
            ]
        }
        closure_file = self.repo_root / "ai" / "work" / "test-branch" / "acceptance_criteria_closure.json"
        with open(closure_file, "w", encoding="utf-8") as f:
            json.dump(closure_data, f, indent=2)

        result = validate_platform_state.validate_acceptance_criteria_closure(
            self.repo_root, "test-branch", strict_mode=True
        )
        self.assertFalse(result["success"])
        self.assertIn("ERR_AC_DISPOSITION_MISSING", str(result["errors"]))

    def test_03_verified_without_evidence_fail(self):
        closure_data = {
            "schema_version": "1.0.0",
            "spec_fingerprint": self.spec_fingerprint,
            "closures": [
                {
                    "ac_id": "REQ-001-AC-001",
                    "disposition": "VERIFIED",
                    "evidence_references": []
                },
                {
                    "ac_id": "REQ-001-AC-002",
                    "disposition": "VERIFIED",
                    "evidence_references": [{"path": "foo", "evidence_type": "test_implementation"}]
                }
            ]
        }
        closure_file = self.repo_root / "ai" / "work" / "test-branch" / "acceptance_criteria_closure.json"
        with open(closure_file, "w", encoding="utf-8") as f:
            json.dump(closure_data, f, indent=2)

        result = validate_platform_state.validate_acceptance_criteria_closure(
            self.repo_root, "test-branch", strict_mode=True
        )
        self.assertFalse(result["success"])
        self.assertIn("ERR_AC_VERIFIED_MISSING_EVIDENCE", str(result["errors"]))

    def test_04_missing_evidence_file_fail(self):
        closure_data = {
            "schema_version": "1.0.0",
            "spec_fingerprint": self.spec_fingerprint,
            "closures": [
                {
                    "ac_id": "REQ-001-AC-001",
                    "disposition": "VERIFIED",
                    "evidence_references": [{"path": "nonexistent.kt", "evidence_type": "test_implementation"}]
                },
                {
                    "ac_id": "REQ-001-AC-002",
                    "disposition": "VERIFIED",
                    "evidence_references": [{"path": "nonexistent.kt", "evidence_type": "test_implementation"}]
                }
            ]
        }
        closure_file = self.repo_root / "ai" / "work" / "test-branch" / "acceptance_criteria_closure.json"
        with open(closure_file, "w", encoding="utf-8") as f:
            json.dump(closure_data, f, indent=2)

        result = validate_platform_state.validate_acceptance_criteria_closure(
            self.repo_root, "test-branch", strict_mode=True
        )
        self.assertFalse(result["success"])
        self.assertIn("ERR_AC_EVIDENCE_NOT_FOUND", str(result["errors"]))

    def test_05_failed_test_execution_fail(self):
        evidence_file = self.repo_root / "test_file.kt"
        evidence_file.write_text("class Test {}", encoding="utf-8")

        closure_data = {
            "schema_version": "1.0.0",
            "spec_fingerprint": self.spec_fingerprint,
            "closures": [
                {
                    "ac_id": "REQ-001-AC-001",
                    "disposition": "VERIFIED",
                    "evidence_references": [
                        {"path": "test_file.kt", "evidence_type": "test_execution", "execution_result": "FAILED"}
                    ]
                },
                {
                    "ac_id": "REQ-001-AC-002",
                    "disposition": "VERIFIED",
                    "evidence_references": [
                        {"path": "test_file.kt", "evidence_type": "test_implementation"}
                    ]
                }
            ]
        }
        closure_file = self.repo_root / "ai" / "work" / "test-branch" / "acceptance_criteria_closure.json"
        with open(closure_file, "w", encoding="utf-8") as f:
            json.dump(closure_data, f, indent=2)

        result = validate_platform_state.validate_acceptance_criteria_closure(
            self.repo_root, "test-branch", strict_mode=True
        )
        self.assertFalse(result["success"])
        self.assertIn("ERR_AC_EVIDENCE_FAILED", str(result["errors"]))

    def test_07_unknown_ac_id_fail(self):
        evidence_file = self.repo_root / "test_file.kt"
        evidence_file.write_text("class Test {}", encoding="utf-8")

        closure_data = {
            "schema_version": "1.0.0",
            "spec_fingerprint": self.spec_fingerprint,
            "closures": [
                {
                    "ac_id": "REQ-999-AC-999",
                    "disposition": "VERIFIED",
                    "evidence_references": [{"path": "test_file.kt", "evidence_type": "test_implementation"}]
                }
            ]
        }
        closure_file = self.repo_root / "ai" / "work" / "test-branch" / "acceptance_criteria_closure.json"
        with open(closure_file, "w", encoding="utf-8") as f:
            json.dump(closure_data, f, indent=2)

        result = validate_platform_state.validate_acceptance_criteria_closure(
            self.repo_root, "test-branch", strict_mode=True
        )
        self.assertFalse(result["success"])
        self.assertIn("ERR_AC_ID_UNKNOWN", str(result["errors"]))

    def test_08_spec_fingerprint_mismatch_fail(self):
        evidence_file = self.repo_root / "test_file.kt"
        evidence_file.write_text("class Test {}", encoding="utf-8")

        closure_data = {
            "schema_version": "1.0.0",
            "spec_fingerprint": "0" * 64,
            "closures": [
                {
                    "ac_id": "REQ-001-AC-001",
                    "disposition": "VERIFIED",
                    "evidence_references": [{"path": "test_file.kt", "evidence_type": "test_implementation"}]
                },
                {
                    "ac_id": "REQ-001-AC-002",
                    "disposition": "VERIFIED",
                    "evidence_references": [{"path": "test_file.kt", "evidence_type": "test_implementation"}]
                }
            ]
        }
        closure_file = self.repo_root / "ai" / "work" / "test-branch" / "acceptance_criteria_closure.json"
        with open(closure_file, "w", encoding="utf-8") as f:
            json.dump(closure_data, f, indent=2)

        result = validate_platform_state.validate_acceptance_criteria_closure(
            self.repo_root, "test-branch", strict_mode=True
        )
        self.assertFalse(result["success"])
        self.assertIn("ERR_SPEC_FINGERPRINT_MISMATCH", str(result["errors"]))

    def test_09_authorized_deferred_pass_with_findings(self):
        closure_data = {
            "schema_version": "1.0.0",
            "spec_fingerprint": self.spec_fingerprint,
            "closures": [
                {
                    "ac_id": "REQ-001-AC-001",
                    "disposition": "DEFERRED",
                    "justification": "Out of initial pilot scope",
                    "authorization_ref": "approval_manifest_v1"
                },
                {
                    "ac_id": "REQ-001-AC-002",
                    "disposition": "DEFERRED",
                    "justification": "Out of initial pilot scope",
                    "authorization_ref": "approval_manifest_v1"
                }
            ]
        }
        closure_file = self.repo_root / "ai" / "work" / "test-branch" / "acceptance_criteria_closure.json"
        with open(closure_file, "w", encoding="utf-8") as f:
            json.dump(closure_data, f, indent=2)

        result = validate_platform_state.validate_acceptance_criteria_closure(
            self.repo_root, "test-branch", strict_mode=True
        )
        self.assertTrue(result["success"])
        self.assertEqual(result["outcome"], "PASS WITH FINDINGS")

    def test_10_deferred_missing_justification_fail(self):
        closure_data = {
            "schema_version": "1.0.0",
            "spec_fingerprint": self.spec_fingerprint,
            "closures": [
                {
                    "ac_id": "REQ-001-AC-001",
                    "disposition": "DEFERRED",
                    "justification": "",
                    "authorization_ref": "approval_manifest_v1"
                },
                {
                    "ac_id": "REQ-001-AC-002",
                    "disposition": "DEFERRED",
                    "justification": "Valid",
                    "authorization_ref": "approval_manifest_v1"
                }
            ]
        }
        closure_file = self.repo_root / "ai" / "work" / "test-branch" / "acceptance_criteria_closure.json"
        with open(closure_file, "w", encoding="utf-8") as f:
            json.dump(closure_data, f, indent=2)

        result = validate_platform_state.validate_acceptance_criteria_closure(
            self.repo_root, "test-branch", strict_mode=True
        )
        self.assertFalse(result["success"])
        self.assertIn("ERR_AC_DEFERRED_MISSING_JUSTIFICATION", str(result["errors"]))

    def test_11_deferred_unauthorized_fail(self):
        closure_data = {
            "schema_version": "1.0.0",
            "spec_fingerprint": self.spec_fingerprint,
            "closures": [
                {
                    "ac_id": "REQ-001-AC-001",
                    "disposition": "DEFERRED",
                    "justification": "Valid reason",
                    "authorization_ref": ""
                },
                {
                    "ac_id": "REQ-001-AC-002",
                    "disposition": "DEFERRED",
                    "justification": "Valid reason",
                    "authorization_ref": "approval_manifest_v1"
                }
            ]
        }
        closure_file = self.repo_root / "ai" / "work" / "test-branch" / "acceptance_criteria_closure.json"
        with open(closure_file, "w", encoding="utf-8") as f:
            json.dump(closure_data, f, indent=2)

        result = validate_platform_state.validate_acceptance_criteria_closure(
            self.repo_root, "test-branch", strict_mode=True
        )
        self.assertFalse(result["success"])
        self.assertIn("ERR_AC_DEFERRED_UNAUTHORIZED", str(result["errors"]))

    def test_13_partial_completion_fail(self):
        evidence_file = self.repo_root / "test_file.kt"
        evidence_file.write_text("class Test {}", encoding="utf-8")

        closure_data = {
            "schema_version": "1.0.0",
            "spec_fingerprint": self.spec_fingerprint,
            "closures": [
                {
                    "ac_id": "REQ-001-AC-001",
                    "disposition": "PARTIALLY_VERIFIED",
                    "evidence_references": [{"path": "test_file.kt", "evidence_type": "test_implementation"}]
                },
                {
                    "ac_id": "REQ-001-AC-002",
                    "disposition": "VERIFIED",
                    "evidence_references": [{"path": "test_file.kt", "evidence_type": "test_implementation"}]
                }
            ]
        }
        closure_file = self.repo_root / "ai" / "work" / "test-branch" / "acceptance_criteria_closure.json"
        with open(closure_file, "w", encoding="utf-8") as f:
            json.dump(closure_data, f, indent=2)

        result = validate_platform_state.validate_acceptance_criteria_closure(
            self.repo_root, "test-branch", strict_mode=True
        )
        self.assertFalse(result["success"])
        self.assertIn("ERR_AC_PARTIAL_COMPLETION_INVALID", str(result["errors"]))

    def test_14_agent_self_approval_rejected(self):
        closure_data = {
            "schema_version": "1.0.0",
            "spec_fingerprint": self.spec_fingerprint,
            "closures": [
                {
                    "ac_id": "REQ-001-AC-001",
                    "disposition": "DEFERRED",
                    "justification": "Self approved",
                    "authorization_ref": "agent_self_signed"
                },
                {
                    "ac_id": "REQ-001-AC-002",
                    "disposition": "DEFERRED",
                    "justification": "Valid",
                    "authorization_ref": "approval_manifest_v1"
                }
            ]
        }
        closure_file = self.repo_root / "ai" / "work" / "test-branch" / "acceptance_criteria_closure.json"
        with open(closure_file, "w", encoding="utf-8") as f:
            json.dump(closure_data, f, indent=2)

        result = validate_platform_state.validate_acceptance_criteria_closure(
            self.repo_root, "test-branch", strict_mode=True, agent_name="agent_self_signed"
        )
        self.assertFalse(result["success"])
        self.assertIn("ERR_AC_SELF_APPROVAL_REJECTED", str(result["errors"]))

    def test_15_read_only_audit_pass(self):
        audit_file = self.repo_root / "audit_report.md"
        audit_file.write_text("# Audit report", encoding="utf-8")

        closure_data = {
            "schema_version": "1.0.0",
            "spec_fingerprint": self.spec_fingerprint,
            "closures": [
                {
                    "ac_id": "REQ-001-AC-001",
                    "disposition": "VERIFIED",
                    "evidence_references": [{"path": "audit_report.md", "evidence_type": "read_only_audit"}]
                },
                {
                    "ac_id": "REQ-001-AC-002",
                    "disposition": "VERIFIED",
                    "evidence_references": [{"path": "audit_report.md", "evidence_type": "read_only_audit"}]
                }
            ]
        }
        closure_file = self.repo_root / "ai" / "work" / "test-branch" / "acceptance_criteria_closure.json"
        with open(closure_file, "w", encoding="utf-8") as f:
            json.dump(closure_data, f, indent=2)

        result = validate_platform_state.validate_acceptance_criteria_closure(
            self.repo_root, "test-branch", strict_mode=True
        )
        self.assertTrue(result["success"])
        self.assertEqual(result["outcome"], "PASS")

    def test_17_legacy_mode_missing_closure_pass(self):
        result = validate_platform_state.validate_acceptance_criteria_closure(
            self.repo_root, "test-branch", strict_mode=False
        )
        self.assertTrue(result["success"])
        self.assertEqual(result["outcome"], "ADVISORY_LEGACY")

    def test_18_strict_mode_missing_closure_fail(self):
        result = validate_platform_state.validate_acceptance_criteria_closure(
            self.repo_root, "test-branch", strict_mode=True
        )
        self.assertFalse(result["success"])
        self.assertIn("ERR_CLOSURE_RECORD_MISSING", str(result["errors"]))

if __name__ == "__main__":
    unittest.main()
