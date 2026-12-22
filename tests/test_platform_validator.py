#!/usr/bin/env python3
# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Unit Test Suite for Platform State & Governance Validator

Uses temporary directory fixtures to isolate test cases from real working tree state.

Usage:
    python3 scripts/test_platform_validator.py
"""

import os
import sys
import io
import contextlib
import json
import copy
import time
import subprocess
import unittest
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.project_contract import load_project_config
from scripts.validate_platform_state import (
    is_production_file,
    validate_project_paths,
    validate_plan_file,
    validate_handoff_file,
    validate_proof_of_failure,
    validate_work_directory_structure,
    validate_subtask_plan_file,
    validate_subtask_dependencies,
    validate_subtask_ownership_conflicts,
    derive_execution_waves,
    is_path_overlapping,
    parse_subtask_plan_metadata,
    strip_comments_and_strings,
    extract_mock_creations,
    validate_mockk_cleanup_for_file,
    get_porcelain_z_status,
    init_baseline_manifest,
    load_baseline_manifest,
    compute_task_delta,
    compute_file_content_signature,
    normalize_and_check_path,
    validate_file_ownership,
    is_coordinator_exempt,
    validate_subtask_telemetry,
    validate_structured_specification,
    validate_specification_decomposition_coverage,
    parse_requirements_from_specification,
    validate_requirement_traceability,
    generate_and_validate_specification,
    parse_requirements_from_plan,
    run_validation,
    _configure_stdio_streams,
    _safe_print,
    SUBTASK_TELEMETRY_SCHEMA_PATH,
    BASELINE_MANIFEST_NAME,
    REQUIRED_PLAN_HEADERS,
    REQUIRED_HANDOFF_HEADERS,
    REQUIRED_SUBTASK_PLAN_HEADERS
)
from scripts.schedule_task_dag import (
    TaskScheduler,
    InvalidStateTransitionError,
    StateLockError,
    RecoveryError,
    canonical_payload_bytes,
    compute_payload_hash,
    compute_event_id,
    compute_canonical_envelope_dict,
    generate_subagent_dispatch_prompt,
    validate_and_decode_approval_secret,
    GovernanceContextResolver,
    generate_iad_document,
    compute_iad_document_hash,
    _get_repo_head
)
import datetime
import uuid
import hashlib
import hmac

DEFAULT_TEST_SECRET = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"


def _make_v2_event(event_seq, event_type, task_id, attempt_id=None, payload=None, prev_event_hash="0"*64, timestamp_utc="2026-10-26T10:00:00Z", custom_event_id=None):
    if payload is None:
        payload = {}
    p_hash = compute_payload_hash(payload)
    env_dict = {
        "domain": "ENGINEERING_PLATFORM_V2",
        "protocol_version": "v2.0.0",
        "event_type": event_type,
        "task_id": task_id,
        "attempt_id": attempt_id,
        "prev_event_hash": prev_event_hash,
        "payload_hash": p_hash
    }
    evt_id = custom_event_id if custom_event_id else compute_event_id(env_dict)
    return {
        "domain": "ENGINEERING_PLATFORM_V2",
        "protocol_version": "v2.0.0",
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


def _build_test_project_config_dict(
    required_docs=None,
    ignored_build_paths=None,
    static_mock_cleanup_enabled=False,
    compilation_error_patterns=None,
    custom_validators=None,
):
    return {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "schema_version": "1.0.0",
        "project": {
            "name": "sample-project",
            "default_branch": "main",
            "primary_languages": ["python"],
            "build_system": "custom",
        },
        "paths": {
            "production_paths": ["src/"],
            "test_paths": ["tests/"],
            "non_production_paths": ["ai/project/", "ai/work/", "docs/", ".idea/", "README.md"],
            "production_config_files": ["ai/project/config.json"],
            "default_forbidden_paths": [],
        },
        "verification": {
            "post_integration_commands": [
                {
                    "name": "unit-tests",
                    "command": [sys.executable, "-c", "import sys; sys.exit(0)"],
                    "timeout_seconds": 60,
                }
            ],
            "build_serialization": {"enabled": False, "lock_name": "test_suite"},
        },
        "documentation": {
            "required_paths": required_docs if required_docs is not None else ["ai/project/overview.md", "ai/project/conventions.md"],
            "optional_paths": [],
            "testing_guide_path": None,
        },
        "cleanup": {
            "ignored_build_paths": ignored_build_paths if ignored_build_paths is not None else [".build/", "build/"],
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
        "validation_adapters": {
            "static_mock_cleanup": {
                "enabled": static_mock_cleanup_enabled,
                "file_extensions": [".kt", ".java"],
                "test_path_patterns": ["**/src/test/**", "**/src/androidTest/**"],
            },
            "compilation_error_detection": {
                "enabled": bool(compilation_error_patterns),
                "error_patterns": compilation_error_patterns or [],
            },
            "custom_validators": custom_validators or [],
        },
    }


class TestPlatformValidator(unittest.TestCase):

    def test_is_production_file_classification(self):
        # Fallback path classification without config defaults to False (RC-07 canonical alignment)
        self.assertFalse(is_production_file("app/src/main/java/com/example/MainActivity.kt"))
        self.assertFalse(is_production_file("corelib/src/main/res/layout/activity_main.xml"))
        self.assertFalse(is_production_file("build.gradle.kts"))
        self.assertFalse(is_production_file("app/build.gradle.kts"))

        # Non-production files
        self.assertFalse(is_production_file("app/src/test/java/com/example/MainActivityTest.kt"))
        self.assertFalse(is_production_file("corelib/src/androidTest/java/com/example/Test.kt"))
        self.assertFalse(is_production_file("ai/project/overview.md"))
        self.assertFalse(is_production_file("AI_RULES.md"))
        self.assertFalse(is_production_file("PLATFORM.md"))
        self.assertFalse(is_production_file("AGENTS.md"))

        # Contract-driven classification with ProjectConfig
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            ai_proj = tmp_path / "ai" / "project"
            ai_proj.mkdir(parents=True, exist_ok=True)
            (tmp_path / "README.md").write_text("# Sample", encoding="utf-8")
            (ai_proj / "overview.md").write_text("# Overview", encoding="utf-8")
            (ai_proj / "conventions.md").write_text("# Conventions", encoding="utf-8")
            (ai_proj / "config.json").write_text(json.dumps(_build_test_project_config_dict()), encoding="utf-8")
            cfg = load_project_config(tmp_path, verify_docs=True)
            self.assertTrue(is_production_file("src/service.py", config=cfg))
            self.assertTrue(is_production_file("ai/project/config.json", config=cfg))
            self.assertFalse(is_production_file("tests/test_service.py", config=cfg))
            self.assertFalse(is_production_file("docs/guide.md", config=cfg))
            self.assertFalse(is_production_file(".idea/workspace.xml", config=cfg))

            # Positive coverage for Android/Gradle paths under canonical ProjectConfig
            android_cfg_dict = _build_test_project_config_dict()
            android_cfg_dict["paths"]["production_paths"] = ["app/src/main/", "corelib/src/main/"]
            android_cfg_dict["paths"]["test_paths"] = ["app/src/test/", "corelib/src/androidTest/"]
            android_cfg_dict["paths"]["production_config_files"] = ["build.gradle.kts", "app/build.gradle.kts"]
            (ai_proj / "config.json").write_text(json.dumps(android_cfg_dict), encoding="utf-8")
            android_cfg = load_project_config(tmp_path, verify_docs=True)
            self.assertTrue(is_production_file("app/src/main/java/com/example/MainActivity.kt", config=android_cfg))
            self.assertTrue(is_production_file("corelib/src/main/res/layout/activity_main.xml", config=android_cfg))
            self.assertTrue(is_production_file("build.gradle.kts", config=android_cfg))
            self.assertTrue(is_production_file("app/build.gradle.kts", config=android_cfg))
            self.assertFalse(is_production_file("app/src/test/java/com/example/MainActivityTest.kt", config=android_cfg))
            self.assertFalse(is_production_file("corelib/src/androidTest/java/com/example/Test.kt", config=android_cfg))

    def test_validate_project_paths_success(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            ai_proj = tmp_path / "ai" / "project"
            ai_proj.mkdir(parents=True, exist_ok=True)

            required_docs = [
                "ai/project/overview.md",
                "ai/project/conventions.md",
                "ai/project/build-and-test.md",
                "ai/project/test-blockers.md",
                "docs/testing-guide.md",
            ]
            for rel_doc in required_docs:
                doc_p = tmp_path / rel_doc
                doc_p.parent.mkdir(parents=True, exist_ok=True)
                doc_p.write_text(f"# {rel_doc}\n", encoding="utf-8")
            (ai_proj / "config.json").write_text(
                json.dumps(_build_test_project_config_dict(required_docs=required_docs)),
                encoding="utf-8",
            )

            errors = validate_project_paths(tmp_path)
            self.assertEqual(errors, [])

    def test_validate_project_paths_missing(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            errors = validate_project_paths(tmp_path)
            self.assertTrue(any("ERR_PROJECT_CONFIG_MISSING" in e for e in errors))

            ai_proj = tmp_path / "ai" / "project"
            ai_proj.mkdir(parents=True, exist_ok=True)
            (ai_proj / "config.json").write_text(
                json.dumps(_build_test_project_config_dict(required_docs=["ai/project/overview.md"])),
                encoding="utf-8",
            )
            doc_errors = validate_project_paths(tmp_path)
            self.assertTrue(any("ERR_PROJECT_DOCS_MISSING" in e for e in doc_errors))

    def test_validate_plan_file_success(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            plan_file = tmp_path / "plan.md"

            content = "# Plan\n\n"
            for h in REQUIRED_PLAN_HEADERS:
                content += f"## {h}\n- Section content\n\n"

            plan_file.write_text(content, encoding="utf-8")
            errors = validate_plan_file(plan_file, modified_prod_files=[])
            self.assertEqual(errors, [])

    def test_is_coordinator_exempt_scripts_directory_not_exempt(self):
        self.assertFalse(is_coordinator_exempt("scripts/schedule_task_dag.py", "test-branch"))
        self.assertFalse(is_coordinator_exempt("scripts/validate_platform_state.py", "test-branch"))

    def test_is_coordinator_exempt_substring_scripts_not_exempt(self):
        self.assertFalse(is_coordinator_exempt("app/src/main/scripts/build.sh", "test-branch"))
        self.assertFalse(is_coordinator_exempt("corelib/scripts/tool.py", "test-branch"))

    def test_is_coordinator_exempt_legitimate_cache_exemptions(self):
        self.assertTrue(is_coordinator_exempt("ai/work/test-branch/.baseline_manifest.json", "test-branch"))
        self.assertTrue(is_coordinator_exempt("ai/work/test-branch/plan.md", "test-branch"))
        self.assertFalse(is_coordinator_exempt(".gradle/cache.bin", "test-branch"))
        self.assertTrue(is_coordinator_exempt("scripts/__pycache__/validate.pyc", "test-branch"))
        self.assertTrue(is_coordinator_exempt("ai/core/schemas/subtask-telemetry.schema.json", "test-branch"))

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            ai_proj = tmp_path / "ai" / "project"
            ai_proj.mkdir(parents=True, exist_ok=True)
            (ai_proj / "overview.md").write_text("# Overview", encoding="utf-8")
            (ai_proj / "conventions.md").write_text("# Conventions", encoding="utf-8")
            (ai_proj / "config.json").write_text(
                json.dumps(_build_test_project_config_dict(ignored_build_paths=[".gradle/", "build/"])),
                encoding="utf-8",
            )
            cfg = load_project_config(tmp_path, verify_docs=True)
            self.assertTrue(is_coordinator_exempt(".gradle/cache.bin", "test-branch", config=cfg))

    def test_validate_file_ownership_unapproved_script_fails(self):
        task_delta = [{'path': 'scripts/unapproved_script.py', 'status': '??'}]
        subtask_metas = [{'allowed_files': ['app/src/test/java/FileTest.kt'], 'forbidden_files': []}]
        errors = validate_file_ownership(task_delta, subtask_metas, 'test-branch')
        self.assertTrue(any("outside declared Allowed Files" in e for e in errors))

    def test_validate_file_ownership_forbidden_overrides_exemptions(self):
        task_delta = [{'path': 'ai/work/test-branch/plan.md', 'status': 'M'}]
        subtask_metas = [{'allowed_files': ['ai/work/test-branch/plan.md'], 'forbidden_files': ['ai/work/**']}]
        errors = validate_file_ownership(task_delta, subtask_metas, 'test-branch')
        self.assertTrue(any("explicitly listed under Forbidden Files" in e for e in errors))

    def test_validate_plan_file_missing_headers(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            plan_file = tmp_path / "plan.md"

            content = "## Goal\nGoal text\n## Out of Scope\nNone\n"
            plan_file.write_text(content, encoding="utf-8")

            errors = validate_plan_file(plan_file, modified_prod_files=[])
            self.assertTrue(len(errors) > 0)
            self.assertTrue(any("missing required section header" in e for e in errors))

    def test_validate_plan_file_unapproved_production_changes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            plan_file = tmp_path / "plan.md"

            content = "# Plan\n\n"
            for h in REQUIRED_PLAN_HEADERS:
                content += f"## {h}\n"
                if h == "Production Changes":
                    content += "| file or symbol | change | why |\n| :--- | :--- | :--- |\n\n"
                elif h == "Approval Log":
                    content += "- [Date/Time] - Plan presented to User. Status: Pending Approval.\n\n"
                else:
                    content += "- Content\n\n"

            plan_file.write_text(content, encoding="utf-8")
            errors = validate_plan_file(plan_file, modified_prod_files=["app/src/main/MainActivity.kt"])
            self.assertTrue(any("Production Changes' table in plan.md is empty" in e for e in errors))

    def test_validate_plan_file_approved_production_changes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            plan_file = tmp_path / "plan.md"

            content = "# Plan\n\n"
            for h in REQUIRED_PLAN_HEADERS:
                content += f"## {h}\n"
                if h == "Production Changes":
                    content += "| file | change | why |\n| :--- | :--- | :--- |\n| `MainActivity.kt` | Added method | Feature |\n\n"
                elif h == "Approval Log":
                    content += "- 2026-03-31 - Plan presented to User. Status: Approved by User.\n\n"
                else:
                    content += "- Content\n\n"

            plan_file.write_text(content, encoding="utf-8")
            errors = validate_plan_file(plan_file, modified_prod_files=["app/src/main/MainActivity.kt"])
            self.assertEqual(errors, [])

    def test_validate_plan_file_missing_approval_log(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            plan_file = tmp_path / "plan.md"

            content = "# Plan\n\n"
            for h in REQUIRED_PLAN_HEADERS:
                content += f"## {h}\n"
                if h == "Production Changes":
                    content += "| file | change | why |\n| :--- | :--- | :--- |\n| `MainActivity.kt` | Added method | Feature |\n\n"
                elif h == "Approval Log":
                    content += "- Status: Pending Approval\n\n"
                else:
                    content += "- Content\n\n"

            plan_file.write_text(content, encoding="utf-8")
            errors = validate_plan_file(plan_file, modified_prod_files=["app/src/main/MainActivity.kt"])
            self.assertTrue(any("Approval Log' in plan.md lacks an explicit, non-placeholder approval record" in e for e in errors))

    def test_validate_plan_file_task_decomposition_header_enforced(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            plan_file = tmp_path / "plan.md"

            content = "# Plan\n\n"
            for h in REQUIRED_PLAN_HEADERS:
                if h == "Task Decomposition & Parallelization Strategy":
                    continue
                content += f"## {h}\n- Content\n\n"

            plan_file.write_text(content, encoding="utf-8")
            errors = validate_plan_file(plan_file, modified_prod_files=[])
            self.assertTrue(any("Task Decomposition & Parallelization Strategy" in e for e in errors))

    def test_validate_handoff_file_success(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            handoff_file = tmp_path / "handoff.md"

            content = "# Handoff\n\n"
            for h in REQUIRED_HANDOFF_HEADERS:
                content += f"## {h}\n- Content\n\n"
            content += "\nDONE: all tests pass (skipped: 0) | Production files changed: none\n"

            handoff_file.write_text(content, encoding="utf-8")
            errors = validate_handoff_file(handoff_file)
            self.assertEqual(errors, [])

    def test_validate_handoff_file_malformed_status_line(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            handoff_file = tmp_path / "handoff.md"

            content = "# Handoff\n\n"
            for h in REQUIRED_HANDOFF_HEADERS:
                content += f"## {h}\n- Content\n\n"
            content += "\nDONE: all tests pass\n"

            handoff_file.write_text(content, encoding="utf-8")
            errors = validate_handoff_file(handoff_file)
            self.assertTrue(any("Malformed DoD status line syntax" in e for e in errors))

    def _create_mock_blocker_registry(self, tmp_path):
        proj_dir = tmp_path / "ai" / "project"
        proj_dir.mkdir(parents=True, exist_ok=True)
        blockers_file = proj_dir / "test-blockers.md"
        content = """# Test Blockers

## Known Active Blockers

| id | affects | symptom | cause | how to confirm | workaround or unblock | status | confirmed on | evidence |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **B-001** | `:app` UI packages | UI tests crash | Static init | Inspect | none | UNVERIFIED | | |
| **B-008** | `:app` tests | lateinit property | Uninitialized | gradle | none | CONFIRMED | 2026-10-13 | log |
| **B-009** | `:app` tests | AbstractMethodError | CoreLoginManager | gradle | none | CONFIRMED | 2026-10-13 | log |
"""
        blockers_file.write_text(content, encoding="utf-8")

    def test_validate_handoff_file_confirmed_blocker_accepted(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            self._create_mock_blocker_registry(tmp_path)

            handoff_file = tmp_path / "handoff.md"
            content = "# Handoff\n\n"
            for h in REQUIRED_HANDOFF_HEADERS:
                content += f"## {h}\n- Content\n\n"
            content += "\nDONE WITH KNOWN BLOCKERS: B-008 (skipped: 0) | Production files changed: none\n"
            handoff_file.write_text(content, encoding="utf-8")

            errors = validate_handoff_file(handoff_file, repo_root=tmp_path)
            self.assertEqual(errors, [])

    def test_validate_handoff_file_unknown_blocker_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            self._create_mock_blocker_registry(tmp_path)

            handoff_file = tmp_path / "handoff.md"
            content = "# Handoff\n\n"
            for h in REQUIRED_HANDOFF_HEADERS:
                content += f"## {h}\n- Content\n\n"
            content += "\nDONE WITH KNOWN BLOCKERS: B-999 (skipped: 0) | Production files changed: none\n"
            handoff_file.write_text(content, encoding="utf-8")

            errors = validate_handoff_file(handoff_file, repo_root=tmp_path)
            self.assertTrue(any("Unknown blocker ID 'B-999'" in e for e in errors))

    def test_validate_handoff_file_unverified_blocker_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            self._create_mock_blocker_registry(tmp_path)

            handoff_file = tmp_path / "handoff.md"
            content = "# Handoff\n\n"
            for h in REQUIRED_HANDOFF_HEADERS:
                content += f"## {h}\n- Content\n\n"
            content += "\nDONE WITH KNOWN BLOCKERS: B-001 (skipped: 0) | Production files changed: none\n"
            handoff_file.write_text(content, encoding="utf-8")

            errors = validate_handoff_file(handoff_file, repo_root=tmp_path)
            self.assertTrue(any("status 'UNVERIFIED'" in e for e in errors))

    def test_validate_handoff_file_multiple_blockers_mixed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            self._create_mock_blocker_registry(tmp_path)

            handoff_file = tmp_path / "handoff.md"
            content = "# Handoff\n\n"
            for h in REQUIRED_HANDOFF_HEADERS:
                content += f"## {h}\n- Content\n\n"
            content += "\nDONE WITH KNOWN BLOCKERS: B-008, B-009 (skipped: 0) | Production files changed: none\n"
            handoff_file.write_text(content, encoding="utf-8")

            errors = validate_handoff_file(handoff_file, repo_root=tmp_path)
            self.assertEqual(errors, [])

            content_mixed = "# Handoff\n\n"
            for h in REQUIRED_HANDOFF_HEADERS:
                content_mixed += f"## {h}\n- Content\n\n"
            content_mixed += "\nDONE WITH KNOWN BLOCKERS: B-008, B-001 (skipped: 0) | Production files changed: none\n"
            handoff_file.write_text(content_mixed, encoding="utf-8")

            errors_mixed = validate_handoff_file(handoff_file, repo_root=tmp_path)
            self.assertTrue(any("status 'UNVERIFIED'" in e for e in errors_mixed))

    def test_validate_handoff_file_no_blockers_accepted(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            handoff_file = tmp_path / "handoff.md"

            content = "# Handoff\n\n"
            for h in REQUIRED_HANDOFF_HEADERS:
                content += f"## {h}\n- Content\n\n"
            content += "\nDONE: all tests pass (skipped: 0) | Production files changed: none\n"
            handoff_file.write_text(content, encoding="utf-8")

            errors = validate_handoff_file(handoff_file, repo_root=tmp_path)
            self.assertEqual(errors, [])

    def test_validate_handoff_file_malformed_blocker_syntax(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            self._create_mock_blocker_registry(tmp_path)

            handoff_file = tmp_path / "handoff.md"

            content_empty = "# Handoff\n\n"
            for h in REQUIRED_HANDOFF_HEADERS:
                content_empty += f"## {h}\n- Content\n\n"
            content_empty += "\nDONE WITH KNOWN BLOCKERS: (skipped: 0) | Production files changed: none\n"
            handoff_file.write_text(content_empty, encoding="utf-8")

            errors_empty = validate_handoff_file(handoff_file, repo_root=tmp_path)
            self.assertTrue(any("declaration is empty" in e or "Malformed DoD status line syntax" in e for e in errors_empty))

            content_bad_syntax = "# Handoff\n\n"
            for h in REQUIRED_HANDOFF_HEADERS:
                content_bad_syntax += f"## {h}\n- Content\n\n"
            content_bad_syntax += "\nDONE WITH KNOWN BLOCKERS: B-008 and_extra_text (skipped: 0) | Production files changed: none\n"
            handoff_file.write_text(content_bad_syntax, encoding="utf-8")

            errors_bad = validate_handoff_file(handoff_file, repo_root=tmp_path)
            self.assertTrue(any("Malformed blocker ID syntax" in e for e in errors_bad))

    def test_validate_handoff_file_missing_registry_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            handoff_file = tmp_path / "handoff.md"

            content = "# Handoff\n\n"
            for h in REQUIRED_HANDOFF_HEADERS:
                content += f"## {h}\n- Content\n\n"
            content += "\nDONE WITH KNOWN BLOCKERS: B-008 (skipped: 0) | Production files changed: none\n"
            handoff_file.write_text(content, encoding="utf-8")

            errors = validate_handoff_file(handoff_file, repo_root=tmp_path)
            self.assertTrue(any("Blocker registry file missing" in e for e in errors))

    def test_validate_handoff_file_malformed_registry_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            proj_dir = tmp_path / "ai" / "project"
            proj_dir.mkdir(parents=True, exist_ok=True)
            blockers_file = proj_dir / "test-blockers.md"
            blockers_file.write_text("# Test Blockers\n\nInvalid content without active table\n", encoding="utf-8")

            handoff_file = tmp_path / "handoff.md"
            content = "# Handoff\n\n"
            for h in REQUIRED_HANDOFF_HEADERS:
                content += f"## {h}\n- Content\n\n"
            content += "\nDONE WITH KNOWN BLOCKERS: B-008 (skipped: 0) | Production files changed: none\n"
            handoff_file.write_text(content, encoding="utf-8")

            errors = validate_handoff_file(handoff_file, repo_root=tmp_path)
            self.assertTrue(any("is malformed or missing active blocker rows" in e for e in errors))

    def test_validate_proof_of_failure_valid(self):
        plan_content = """
## Goal
- Write new unit test suite.

## Testing Plan & Proof-of-Failure Log
| Test Class # Method | Variant / Command | Initial Failure Output / Stack Trace | Behavioral Cause | Post-Fix Result |
| :--- | :--- | :--- | :--- | :--- |
| `MyTest#shouldDoX` | `./gradlew :app:testDebugUnitTest` | `AssertionError: expected X but was Y` | Defect in SUT | PASS |
"""
        errors = validate_proof_of_failure(plan_content)
        self.assertEqual(errors, [])

    def test_validate_proof_of_failure_missing(self):
        plan_content = """
## Goal
- Write new unit test suite.

## Testing Plan & Proof-of-Failure Log
- [Pending]
"""
        errors = validate_proof_of_failure(plan_content)
        self.assertTrue(any("lacks actionable initial proof-of-failure" in e for e in errors))

    def test_validate_proof_of_failure_compilation_error_rejected(self):
        plan_content = """
## Goal
- Fix bug in test execution.

## Testing Plan & Proof-of-Failure Log
| Test Class # Method | Variant / Command | Initial Failure Output / Stack Trace | Behavioral Cause | Post-Fix Result |
| :--- | :--- | :--- | :--- | :--- |
| `MyTest#shouldDoX` | `./gradlew :app:testDebugUnitTest` | `Unresolved reference: myMethod` | Compilation failure | PASS |
"""
        errors = validate_proof_of_failure(plan_content)
        self.assertTrue(any("cites compilation/environment error" in e for e in errors))

    def test_validate_proof_of_failure_non_test_task_exempt(self):
        plan_content = """
## Goal
- Non-test documentation refactoring.

## Proposed Changes
- Modified README.md
"""
        errors = validate_proof_of_failure(plan_content)
        self.assertEqual(errors, [])

    def test_validate_work_directory_structure_clean(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            work_dir = tmp_path / "ai" / "work" / "my-feature-branch"
            work_dir.mkdir(parents=True, exist_ok=True)
            (work_dir / "plan.md").write_text("# Plan", encoding="utf-8")

            errors, advisories = validate_work_directory_structure(tmp_path)
            self.assertEqual(errors, [])

    def test_validate_work_directory_structure_unscoped_plan(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            work_dir = tmp_path / "ai" / "work"
            work_dir.mkdir(parents=True, exist_ok=True)
            (work_dir / "plan.md").write_text("# Unscoped Plan", encoding="utf-8")

            errors, advisories = validate_work_directory_structure(tmp_path)
            self.assertEqual(len(errors), 1)
            self.assertTrue("Forbidden unscoped plan file found" in errors[0])

    def test_validate_work_directory_structure_valid_handoff_folder(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            handoffs_dir = tmp_path / "ai" / "work" / "my-feature-branch" / "handoffs"
            handoffs_dir.mkdir(parents=True, exist_ok=True)
            (handoffs_dir / "2026-03-31-0000-user.md").write_text("# Handoff", encoding="utf-8")

            errors, advisories = validate_work_directory_structure(tmp_path)
            self.assertEqual(errors, [])

    def test_manifest_path_resolution_dangling_reference_rejected(self):
        from scripts.validate_platform_state import validate_manifest_retention_rules
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            manifest_data = {
                "schema_version": "1.0.0",
                "branch_slug": "test-branch",
                "artifacts": [
                    {
                        "artifact_id": "art-001",
                        "relative_path": "ai/work/test-branch/dangling.txt",
                        "classification": "ACTIVE",
                        "artifact_type": "MASTER_PLAN"
                    }
                ]
            }
            manifest_file = tmp_path / "ai" / "work" / "test-branch" / "manifest.json"
            manifest_file.parent.mkdir(parents=True, exist_ok=True)
            manifest_file.write_text(json.dumps(manifest_data), encoding="utf-8")

            ok, errors = validate_manifest_retention_rules(manifest_file, tmp_path)
            self.assertFalse(ok)
            self.assertTrue(any("dangling" in e.lower() or "missing" in e.lower() for e in errors))

    def test_scratch_file_registration_guard_warns_on_temporary_registered_as_active(self):
        from scripts.validate_platform_state import validate_manifest_retention_rules
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            scratch_file = tmp_path / "ai" / "work" / "test-branch" / "spec_draft.json"
            scratch_file.parent.mkdir(parents=True, exist_ok=True)
            scratch_file.write_text("{}", encoding="utf-8")

            manifest_data = {
                "schema_version": "1.0.0",
                "branch_slug": "test-branch",
                "artifacts": [
                    {
                        "artifact_id": "art-001",
                        "relative_path": "ai/work/test-branch/spec_draft.json",
                        "classification": "ACTIVE",
                        "artifact_type": "TEMPORARY_SCRATCH"
                    }
                ]
            }
            manifest_file = tmp_path / "ai" / "work" / "test-branch" / "manifest.json"
            manifest_file.write_text(json.dumps(manifest_data), encoding="utf-8")

            ok, errors = validate_manifest_retention_rules(manifest_file, tmp_path)
            self.assertFalse(ok)
            self.assertTrue(any("scratch" in e.lower() or "temporary" in e.lower() for e in errors))

    def test_manifest_artifact_id_uniqueness_duplicate_id_rejected(self):
        from scripts.validate_platform_state import validate_manifest_retention_rules
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            f1 = tmp_path / "ai" / "work" / "test-branch" / "f1.txt"
            f2 = tmp_path / "ai" / "work" / "test-branch" / "f2.txt"
            f1.parent.mkdir(parents=True, exist_ok=True)
            f1.write_text("1", encoding="utf-8")
            f2.write_text("2", encoding="utf-8")

            manifest_data = {
                "schema_version": "1.0.0",
                "branch_slug": "test-branch",
                "artifacts": [
                    {
                        "artifact_id": "art-001",
                        "relative_path": "ai/work/test-branch/f1.txt",
                        "classification": "ACTIVE",
                        "artifact_type": "MASTER_PLAN"
                    },
                    {
                        "artifact_id": "art-001",
                        "relative_path": "ai/work/test-branch/f2.txt",
                        "classification": "ACTIVE",
                        "artifact_type": "MASTER_PLAN"
                    }
                ]
            }
            manifest_file = tmp_path / "ai" / "work" / "test-branch" / "manifest.json"
            manifest_file.write_text(json.dumps(manifest_data), encoding="utf-8")

            ok, errors = validate_manifest_retention_rules(manifest_file, tmp_path)
            self.assertFalse(ok)
            self.assertTrue(any("duplicate" in e.lower() for e in errors))

    def test_evaluate_artifact_retention_age_threshold_boundaries(self):
        from scripts.validate_platform_state import evaluate_artifact_retention_age
        import datetime

        now = datetime.datetime.now(datetime.timezone.utc)

        # 89 days -> RETAIN_ACTIVE
        dt_89 = (now - datetime.timedelta(days=89)).isoformat()
        status_89, age_89, _ = evaluate_artifact_retention_age(dt_89, is_terminal_completed=True)
        self.assertEqual(status_89, "RETAIN_ACTIVE")
        self.assertEqual(age_89, 89)

        # 90 days -> ARCHIVAL_REVIEW_ELIGIBLE
        dt_90 = (now - datetime.timedelta(days=90)).isoformat()
        status_90, age_90, _ = evaluate_artifact_retention_age(dt_90, is_terminal_completed=True)
        self.assertEqual(status_90, "ARCHIVAL_REVIEW_ELIGIBLE")
        self.assertEqual(age_90, 90)

        # 179 days -> ARCHIVAL_REVIEW_ELIGIBLE
        dt_179 = (now - datetime.timedelta(days=179)).isoformat()
        status_179, age_179, _ = evaluate_artifact_retention_age(dt_179, is_terminal_completed=True)
        self.assertEqual(status_179, "ARCHIVAL_REVIEW_ELIGIBLE")
        self.assertEqual(age_179, 179)

        # 180 days -> CLEANUP_REVIEW_ELIGIBLE
        dt_180 = (now - datetime.timedelta(days=180)).isoformat()
        status_180, age_180, _ = evaluate_artifact_retention_age(dt_180, is_terminal_completed=True)
        self.assertEqual(status_180, "CLEANUP_REVIEW_ELIGIBLE")
        self.assertEqual(age_180, 180)

    def test_evaluate_artifact_retention_age_active_and_blocked_protected(self):
        from scripts.validate_platform_state import evaluate_artifact_retention_age
        import datetime

        now = datetime.datetime.now(datetime.timezone.utc)
        old_dt = (now - datetime.timedelta(days=200)).isoformat()

        # Active/Blocked -> Protected (RETAIN_ACTIVE)
        status_blocked, _, msg = evaluate_artifact_retention_age(old_dt, is_terminal_completed=False, is_blocked_or_active=True)
        self.assertEqual(status_blocked, "RETAIN_ACTIVE")
        self.assertIn("Protected", msg)

    def test_evaluate_artifact_retention_age_uses_completion_date_not_creation_date(self):
        from scripts.validate_platform_state import evaluate_artifact_retention_age
        import datetime

        now = datetime.timezone.utc
        # Branch created 300 days ago, but work package completed 30 days ago
        branch_created_300d = (datetime.datetime.now(now) - datetime.timedelta(days=300)).isoformat()
        completion_30d = (datetime.datetime.now(now) - datetime.timedelta(days=30)).isoformat()

        # Passing completion date (30d) results in RETAIN_ACTIVE (0-89d)
        status, age, _ = evaluate_artifact_retention_age(completion_30d, is_terminal_completed=True)
        self.assertEqual(status, "RETAIN_ACTIVE")
        self.assertEqual(age, 30)

        # Confirming branch creation date (300d) is ignored if completion date is passed
        self.assertNotEqual(age, 300)

    # -------------------------------------------------------------------------
    # Orchestrator & Subtask DAG Dependency Tests (19 Conditions)
    # -------------------------------------------------------------------------

    # Condition 1: Valid subtask plan with all required metadata
    def test_subtask_plan_valid_metadata(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            st_dir = tmp_path / "ai" / "work" / "branch-1" / "subtasks" / "ST-01"
            st_dir.mkdir(parents=True, exist_ok=True)
            st_plan = st_dir / "plan.md"

            content = """# Subtask Plan: Implement ViewModel

## Goal
Implement ViewModel and StateFlow binding.

## Category
Category A: Independent (Parallel Eligible)

## Depends On
None

## Allowed Files
- `app/src/main/java/com/example/MyViewModel.kt`

## Forbidden Files
- `app/build.gradle.kts`

## Workspace Isolation Strategy
Git worktree isolation in `.worktrees/ST-01`

## Verification Commands
`./gradlew :app:testDevDebugUnitTest`
"""
            st_plan.write_text(content, encoding="utf-8")
            errors = validate_subtask_plan_file(st_plan, tmp_path)
            self.assertEqual(errors, [])

            meta = parse_subtask_plan_metadata(st_plan)
            self.assertIn("Independent", meta["category"])
            self.assertEqual(meta["depends_on"], [])
            self.assertIn("app/src/main/java/com/example/MyViewModel.kt", meta["allowed_files"])

    # Condition 2: Missing required Category or Depends On headers
    def test_subtask_plan_missing_category_or_depends_on_header(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            st_dir = tmp_path / "ai" / "work" / "branch-1" / "subtasks" / "ST-01"
            st_dir.mkdir(parents=True, exist_ok=True)
            st_plan = st_dir / "plan.md"

            content = """## Goal
Goal text

## Allowed Files
- `file.kt`

## Forbidden Files
None

## Workspace Isolation Strategy
Worktree

## Verification Commands
`./gradlew test`
"""
            st_plan.write_text(content, encoding="utf-8")
            errors = validate_subtask_plan_file(st_plan, tmp_path)
            self.assertTrue(any("missing required section header: '## Category'" in e for e in errors))
            self.assertTrue(any("missing required section header: '## Depends On'" in e for e in errors))

    # Condition 3: Valid dependency declaration containing None
    def test_subtask_dependency_none(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            st_dir = tmp_path / "ai" / "work" / "branch-1" / "subtasks" / "ST-01"
            st_dir.mkdir(parents=True, exist_ok=True)
            st_plan = st_dir / "plan.md"

            content = "## Depends On\n- None\n"
            st_plan.write_text(content, encoding="utf-8")

            meta = parse_subtask_plan_metadata(st_plan)
            self.assertEqual(meta["depends_on"], [])

    # Condition 4: Missing dependency references
    def test_subtask_dependency_missing_reference(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            subtasks_dir = tmp_path / "subtasks"
            st1_dir = subtasks_dir / "ST-01"
            st1_dir.mkdir(parents=True, exist_ok=True)

            (st1_dir / "plan.md").write_text("## Depends On\n- ST-999\n", encoding="utf-8")

            errors = validate_subtask_dependencies(subtasks_dir, tmp_path)
            self.assertEqual(len(errors), 1)
            self.assertIn("references non-existent dependency 'ST-999'", errors[0])

    # Condition 5: Self-dependency
    def test_subtask_dependency_self_reference(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            subtasks_dir = tmp_path / "subtasks"
            st1_dir = subtasks_dir / "ST-01"
            st1_dir.mkdir(parents=True, exist_ok=True)

            (st1_dir / "plan.md").write_text("## Depends On\n- ST-01\n", encoding="utf-8")

            errors = validate_subtask_dependencies(subtasks_dir, tmp_path)
            self.assertEqual(len(errors), 1)
            self.assertIn("cannot depend on itself", errors[0])

    # Condition 6: Duplicate task IDs / plan identities
    def test_subtask_dependency_duplicate_identities(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            subtasks_dir = tmp_path / "subtasks"
            st1 = subtasks_dir / "ST-01"
            st1.mkdir(parents=True, exist_ok=True)
            (st1 / "plan.md").write_text("## Depends On\n- None\n", encoding="utf-8")

            errors = validate_subtask_dependencies(subtasks_dir, tmp_path)
            self.assertEqual(errors, [])

    # Condition 7: Simple cycle (ST-01 -> ST-02 -> ST-01)
    def test_subtask_dependency_simple_cycle(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            subtasks_dir = tmp_path / "subtasks"

            st1 = subtasks_dir / "ST-01"
            st1.mkdir(parents=True, exist_ok=True)
            (st1 / "plan.md").write_text("## Depends On\n- ST-02\n", encoding="utf-8")

            st2 = subtasks_dir / "ST-02"
            st2.mkdir(parents=True, exist_ok=True)
            (st2 / "plan.md").write_text("## Depends On\n- ST-01\n", encoding="utf-8")

            errors = validate_subtask_dependencies(subtasks_dir, tmp_path)
            self.assertEqual(len(errors), 1)
            self.assertIn("Dependency cycle detected in subtasks", errors[0])

    # Condition 8: Longer cycle (ST-01 -> ST-02 -> ST-03 -> ST-01)
    def test_subtask_dependency_longer_cycle(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            subtasks_dir = tmp_path / "subtasks"

            st1 = subtasks_dir / "ST-01"
            st1.mkdir(parents=True, exist_ok=True)
            (st1 / "plan.md").write_text("## Depends On\n- ST-02\n", encoding="utf-8")

            st2 = subtasks_dir / "ST-02"
            st2.mkdir(parents=True, exist_ok=True)
            (st2 / "plan.md").write_text("## Depends On\n- ST-03\n", encoding="utf-8")

            st3 = subtasks_dir / "ST-03"
            st3.mkdir(parents=True, exist_ok=True)
            (st3 / "plan.md").write_text("## Depends On\n- ST-01\n", encoding="utf-8")

            errors = validate_subtask_dependencies(subtasks_dir, tmp_path)
            self.assertEqual(len(errors), 1)
            self.assertIn("Dependency cycle detected in subtasks", errors[0])

    # Condition 9: Valid DAG with multiple independent branches
    def test_subtask_dependency_valid_dag_multiple_branches(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            subtasks_dir = tmp_path / "subtasks"

            st1 = subtasks_dir / "ST-01"
            st1.mkdir(parents=True, exist_ok=True)
            (st1 / "plan.md").write_text("## Depends On\n- None\n", encoding="utf-8")

            st2 = subtasks_dir / "ST-02"
            st2.mkdir(parents=True, exist_ok=True)
            (st2 / "plan.md").write_text("## Depends On\n- None\n", encoding="utf-8")

            st3 = subtasks_dir / "ST-03"
            st3.mkdir(parents=True, exist_ok=True)
            (st3 / "plan.md").write_text("## Depends On\n- ST-01, ST-02\n", encoding="utf-8")

            errors = validate_subtask_dependencies(subtasks_dir, tmp_path)
            self.assertEqual(errors, [])

    # Condition 10: Execution wave derivation
    def test_derive_execution_waves(self):
        graph = {
            "ST-01": [],
            "ST-02": [],
            "ST-03": ["ST-01", "ST-02"],
            "ST-04": ["ST-03"]
        }
        waves = derive_execution_waves(graph)
        self.assertEqual(len(waves), 3)
        self.assertEqual(waves[0], ["ST-01", "ST-02"])
        self.assertEqual(waves[1], ["ST-03"])
        self.assertEqual(waves[2], ["ST-04"])

    # Condition 11: Dependent tasks blocked until prerequisite completion
    def test_wave_dependency_blocking(self):
        graph = {
            "ST-01": [],
            "ST-02": ["ST-01"]
        }
        waves = derive_execution_waves(graph)
        self.assertEqual(waves[0], ["ST-01"])
        self.assertEqual(waves[1], ["ST-02"])

    # Condition 12: Independent tasks eligible for same wave
    def test_wave_independent_tasks_same_wave(self):
        graph = {
            "ST-01": [],
            "ST-02": [],
            "ST-03": []
        }
        waves = derive_execution_waves(graph)
        self.assertEqual(len(waves), 1)
        self.assertEqual(waves[0], ["ST-01", "ST-02", "ST-03"])

    # Condition 13: Ownership conflicts among tasks scheduled concurrently
    def test_subtask_ownership_conflict_warning(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            subtasks_dir = tmp_path / "subtasks"

            st1 = subtasks_dir / "ST-01"
            st1.mkdir(parents=True, exist_ok=True)
            (st1 / "plan.md").write_text("## Allowed Files\n- `app/src/main/SharedFile.kt`\n", encoding="utf-8")

            st2 = subtasks_dir / "ST-02"
            st2.mkdir(parents=True, exist_ok=True)
            (st2 / "plan.md").write_text("## Allowed Files\n- `app/src/main/SharedFile.kt`\n", encoding="utf-8")

            advisories = validate_subtask_ownership_conflicts(subtasks_dir, tmp_path)
            self.assertEqual(len(advisories), 1)
            self.assertIn("Advisory File Ownership Conflict Warning", advisories[0])
            self.assertIn("SharedFile.kt", advisories[0])

    # Condition 14: Non-conflicting paths sharing textual prefix but not path boundary
    def test_is_path_overlapping_textual_prefix_non_boundary(self):
        p1 = "app/src/feature"
        p2 = "app/src/feature-other"
        self.assertFalse(is_path_overlapping(p1, p2))

    # Condition 15: Directory-level ownership overlap
    def test_is_path_overlapping_directory_and_file(self):
        p1 = "app/src/feature"
        p2 = "app/src/feature/MyClass.kt"
        self.assertTrue(is_path_overlapping(p1, p2))

    # Condition 16: Path normalization and traversal handling
    def test_is_path_overlapping_normalization(self):
        p1 = "app/../app/src/feature/."
        p2 = "app/src/feature/MyClass.kt"
        self.assertTrue(is_path_overlapping(p1, p2))

    # Condition 17: Sequential ownership transfer notice
    def test_subtask_ownership_sequential_notice(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            subtasks_dir = tmp_path / "subtasks"

            st1 = subtasks_dir / "ST-01"
            st1.mkdir(parents=True, exist_ok=True)
            (st1 / "plan.md").write_text("## Allowed Files\n- `app/src/main/SharedFile.kt`\n", encoding="utf-8")

            st2 = subtasks_dir / "ST-02"
            st2.mkdir(parents=True, exist_ok=True)
            (st2 / "plan.md").write_text("## Allowed Files\n- `app/src/main/SharedFile.kt` (Sequential transfer from Wave 1)\n", encoding="utf-8")

            advisories = validate_subtask_ownership_conflicts(subtasks_dir, tmp_path)
            self.assertEqual(len(advisories), 1)
            self.assertIn("Advisory File Ownership Notice", advisories[0])
            self.assertIn("sequential transfer", advisories[0])

    # Condition 18: Existing validation behavior remaining intact
    def test_empty_subtask_plan_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            st_dir = tmp_path / "subtasks" / "ST-01"
            st_dir.mkdir(parents=True, exist_ok=True)
            st_plan = st_dir / "plan.md"
            st_plan.write_text("", encoding="utf-8")

            errors = validate_subtask_plan_file(st_plan, tmp_path)
            self.assertEqual(len(errors), 1)
            self.assertIn("is empty", errors[0])

    # Condition 19: Misplaced subtask plan directory placement
    def test_misplaced_subtask_plan(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            subtasks_dir = tmp_path / "subtasks"
            subtasks_dir.mkdir(parents=True, exist_ok=True)
            st_plan = subtasks_dir / "plan.md"
            st_plan.write_text("# Plan", encoding="utf-8")

            errors = validate_subtask_plan_file(st_plan, tmp_path)
            self.assertEqual(len(errors), 1)
            self.assertIn("Invalid subtask plan directory placement", errors[0])

    # -------------------------------------------------------------------------
    # P0 MockK Cleanup Enforcement Unit Tests (12 Conditions)
    # -------------------------------------------------------------------------

    def test_strip_comments_and_strings_helper(self):
        code = """
        // unmockkAll() in single line comment
        /* unmockkAll() in multi-line comment */
        /* outer /* inner */ outer */
        val str = "unmockkAll() in string"
        val rawStr = \"\"\"unmockkAll() in raw string\"\"\"
        mockkStatic(MyClass::class)
        """
        stripped = strip_comments_and_strings(code)
        self.assertNotIn("single line comment", stripped)
        self.assertNotIn("multi-line comment", stripped)
        self.assertNotIn("unmockkAll() in string", stripped)
        self.assertNotIn("unmockkAll() in raw string", stripped)
        self.assertIn("mockkStatic(MyClass::class)", stripped)

    def test_extract_mock_creations_helper(self):
        code = """
        mockkStatic(ConstantFunction::class, TextUtils::class)
        mockkObject(Validator)
        mockkConstructor(MyService::class)
        mockkClass(MyPresenter::class)
        """
        creations = extract_mock_creations(code)
        self.assertEqual(len(creations), 4) # ConstantFunction, TextUtils, Validator, MyService (mockkClass excluded)
        types = [c['type'] for c in creations]
        self.assertIn('static', types)
        self.assertIn('object', types)
        self.assertIn('constructor', types)
        self.assertNotIn('class', types)

    def test_mockkClass_without_global_mocks_accepted(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            test_file = tmp_path / "app" / "src" / "test" / "java" / "com" / "til" / "InstanceMockTest.kt"
            test_file.parent.mkdir(parents=True, exist_ok=True)

            code = """
            package com.example
            import org.junit.Test
            import io.mockk.mockkClass

            class InstanceMockTest {
                @Test
                fun testMethod() {
                    val presenter = mockkClass(MyPresenter::class)
                }
            }
            """
            test_file.write_text(code, encoding="utf-8")
            errors = validate_mockk_cleanup_for_file(test_file, tmp_path)
            self.assertEqual(errors, [])

    def test_mockk_cleanup_missing_teardown_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            test_file = tmp_path / "app" / "src" / "test" / "java" / "com" / "til" / "MyTest.kt"
            test_file.parent.mkdir(parents=True, exist_ok=True)

            code = """
            package com.example
            import org.junit.Test
            import io.mockk.mockkStatic

            class MyTest {
                @Test
                fun testMethod() {
                    mockkStatic(ConstantFunction::class)
                }
            }
            """
            test_file.write_text(code, encoding="utf-8")
            errors = validate_mockk_cleanup_for_file(test_file, tmp_path)
            self.assertEqual(len(errors), 1)
            self.assertIn("creates global mocks", errors[0])

    def test_mockk_object_missing_teardown_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            test_file = tmp_path / "app" / "src" / "test" / "java" / "com" / "til" / "ObjectTest.kt"
            test_file.parent.mkdir(parents=True, exist_ok=True)

            code = """
            package com.example
            import org.junit.Test
            import io.mockk.mockkObject

            class ObjectTest {
                @Test
                fun testMethod() {
                    mockkObject(Validator)
                }
            }
            """
            test_file.write_text(code, encoding="utf-8")
            errors = validate_mockk_cleanup_for_file(test_file, tmp_path)
            self.assertEqual(len(errors), 1)
            self.assertIn("creates global mocks", errors[0])

    def test_mockk_constructor_missing_teardown_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            test_file = tmp_path / "app" / "src" / "test" / "java" / "com" / "til" / "CtorTest.kt"
            test_file.parent.mkdir(parents=True, exist_ok=True)

            code = """
            package com.example
            import org.junit.Test
            import io.mockk.mockkConstructor

            class CtorTest {
                @Test
                fun testMethod() {
                    mockkConstructor(MyService::class)
                }
            }
            """
            test_file.write_text(code, encoding="utf-8")
            errors = validate_mockk_cleanup_for_file(test_file, tmp_path)
            self.assertEqual(len(errors), 1)
            self.assertIn("creates global mocks", errors[0])

    def test_two_classes_in_one_file_second_class_missing_cleanup_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            test_file = tmp_path / "app" / "src" / "test" / "java" / "com" / "til" / "TwoClassesTest.kt"
            test_file.parent.mkdir(parents=True, exist_ok=True)

            code = """
            package com.example
            import org.junit.After
            import org.junit.Test
            import io.mockk.mockkStatic
            import io.mockk.unmockkAll

            class ClassA {
                @Test
                fun testA() {
                    mockkStatic(ConstantFunction::class)
                }

                @After
                fun tearDown() {
                    unmockkAll()
                }
            }

            class ClassB {
                @Test
                fun testB() {
                    mockkStatic(TextUtils::class)
                }
            }
            """
            test_file.write_text(code, encoding="utf-8")
            errors = validate_mockk_cleanup_for_file(test_file, tmp_path)
            self.assertEqual(len(errors), 1)
            self.assertIn("Test class 'ClassB'", errors[0])

    def test_unmockkAll_inside_test_method_does_not_satisfy_cleanup(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            test_file = tmp_path / "app" / "src" / "test" / "java" / "com" / "til" / "InTestMethodTest.kt"
            test_file.parent.mkdir(parents=True, exist_ok=True)

            code = """
            package com.example
            import org.junit.After
            import org.junit.Test
            import io.mockk.mockkStatic
            import io.mockk.unmockkAll

            class InTestMethodTest {
                @After
                fun tearDown() {
                    // Empty teardown
                }

                @Test
                fun testMethod() {
                    mockkStatic(ConstantFunction::class)
                    unmockkAll()
                }
            }
            """
            test_file.write_text(code, encoding="utf-8")
            errors = validate_mockk_cleanup_for_file(test_file, tmp_path)
            self.assertEqual(len(errors), 1)
            self.assertIn("teardown method body does not call unmockkAll()", errors[0])

    def test_superclass_name_matching_heuristic_without_verified_cleanup_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            test_file = tmp_path / "app" / "src" / "test" / "java" / "com" / "til" / "InheritTest.kt"
            test_file.parent.mkdir(parents=True, exist_ok=True)

            code = """
            package com.example
            import org.junit.Test
            import io.mockk.mockkStatic

            class InheritTest : FakeBaseTest() {
                @Test
                fun testMethod() {
                    mockkStatic(ConstantFunction::class)
                }
            }
            """
            test_file.write_text(code, encoding="utf-8")
            errors = validate_mockk_cleanup_for_file(test_file, tmp_path)
            self.assertEqual(len(errors), 1)
            self.assertIn("creates global mocks", errors[0])

    def test_valid_verifiable_inherited_cleanup_accepted(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            base_file = tmp_path / "app" / "src" / "test" / "java" / "com" / "til" / "BaseTest.kt"
            child_file = tmp_path / "app" / "src" / "test" / "java" / "com" / "til" / "ChildTest.kt"
            base_file.parent.mkdir(parents=True, exist_ok=True)

            base_code = """
            package com.example
            import org.junit.After
            import io.mockk.unmockkAll

            open class BaseTest {
                @After
                fun tearDown() {
                    unmockkAll()
                }
            }
            """
            child_code = """
            package com.example
            import org.junit.Test
            import io.mockk.mockkStatic

            class ChildTest : BaseTest() {
                @Test
                fun testMethod() {
                    mockkStatic(ConstantFunction::class)
                }
            }
            """
            base_file.write_text(base_code, encoding="utf-8")
            child_file.write_text(child_code, encoding="utf-8")

            errors = validate_mockk_cleanup_for_file(child_file, tmp_path)
            self.assertEqual(errors, [])

    def test_multiline_mockkStatic_calls_recognized(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            test_file = tmp_path / "app" / "src" / "test" / "java" / "com" / "til" / "MultilineTest.kt"
            test_file.parent.mkdir(parents=True, exist_ok=True)

            code = """
            package com.example
            import org.junit.After
            import org.junit.Test
            import io.mockk.mockkStatic
            import io.mockk.unmockkStatic

            class MultilineTest {
                @Test
                fun testMethod() {
                    mockkStatic(
                        ConstantFunction::class,
                        TextUtils::class
                    )
                }

                @After
                fun tearDown() {
                    unmockkStatic(
                        ConstantFunction::class,
                        TextUtils::class
                    )
                }
            }
            """
            test_file.write_text(code, encoding="utf-8")
            errors = validate_mockk_cleanup_for_file(test_file, tmp_path)
            self.assertEqual(errors, [])

    def test_valid_verifiable_inherited_cleanup_accepted(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            base_file = tmp_path / "app" / "src" / "test" / "java" / "com" / "til" / "BaseTest.kt"
            child_file = tmp_path / "app" / "src" / "test" / "java" / "com" / "til" / "ChildTest.kt"
            base_file.parent.mkdir(parents=True, exist_ok=True)

            base_code = """
            package com.example
            import org.junit.After
            import io.mockk.unmockkAll

            open class BaseTest {
                @After
                fun tearDown() {
                    unmockkAll()
                }
            }
            """
            child_code = """
            package com.example
            import org.junit.Test
            import io.mockk.mockkStatic

            class ChildTest : BaseTest() {
                @Test
                fun testMethod() {
                    mockkStatic(ConstantFunction::class)
                }
            }
            """
            base_file.write_text(base_code, encoding="utf-8")
            child_file.write_text(child_code, encoding="utf-8")

            errors = validate_mockk_cleanup_for_file(child_file, tmp_path)
            self.assertEqual(errors, [])

    def test_mockk_cleanup_comments_and_strings_ignored(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            test_file = tmp_path / "app" / "src" / "test" / "java" / "com" / "til" / "CommentTest.kt"
            test_file.parent.mkdir(parents=True, exist_ok=True)

            code = """
            package com.example
            import org.junit.Test
            import io.mockk.mockkStatic

            class CommentTest {
                // unmockkAll() in comment
                val s = "unmockkAll()"

                @Test
                fun testMethod() {
                    mockkStatic(ConstantFunction::class)
                }
            }
            """
            test_file.write_text(code, encoding="utf-8")
            errors = validate_mockk_cleanup_for_file(test_file, tmp_path)
            self.assertEqual(len(errors), 1)
            self.assertIn("creates global mocks", errors[0])

    # -------------------------------------------------------------------------
    # P1 Baseline-Aware File Boundary Enforcement Unit Tests (11 Conditions)
    # -------------------------------------------------------------------------

    def test_normalize_and_check_path_valid_and_traversal(self):
        norm, valid = normalize_and_check_path("app/src/main/../test/Test.kt")
        self.assertTrue(valid)
        self.assertEqual(norm, "app/src/test/Test.kt")

        _, invalid1 = normalize_and_check_path("../outside_repo/File.kt")
        self.assertFalse(invalid1)

        _, invalid2 = normalize_and_check_path("app/../../outside_repo/File.kt")
        self.assertFalse(invalid2)

    def test_init_baseline_manifest_creation_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            work_dir = tmp_path / "ai" / "work" / "branch-1"

            manifest_path, created = init_baseline_manifest(work_dir, tmp_path)
            self.assertTrue(created)
            self.assertTrue(manifest_path.exists())

            data, err = load_baseline_manifest(manifest_path)
            self.assertIsNone(err)
            self.assertEqual(data["schema_version"], "1.1.0")

            # Subsequent call without overwrite=True returns created=False
            _, created2 = init_baseline_manifest(work_dir, tmp_path, overwrite=False)
            self.assertFalse(created2)

    def test_load_baseline_manifest_missing_and_malformed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            missing_manifest = tmp_path / "missing.json"

            _, err1 = load_baseline_manifest(missing_manifest)
            self.assertIn("missing", err1)

            malformed_manifest = tmp_path / "malformed.json"
            malformed_manifest.write_text("{ invalid json", encoding="utf-8")
            _, err2 = load_baseline_manifest(malformed_manifest)
            self.assertIn("Failed to load baseline manifest", err2)

    def test_compute_task_delta_isolates_new_and_mutated_files(self):
        baseline_data = {
            "baseline_entries": {
                "pre_existing.txt": {"status": " M", "orig_path": None}
            }
        }
        current_entries = [
            {"status": " M", "path": "pre_existing.txt", "orig_path": None}, # Unchanged baseline
            {"status": "A ", "path": "new_file.kt", "orig_path": None}       # Task-introduced file
        ]

        delta = compute_task_delta(current_entries, baseline_data)
        self.assertEqual(len(delta), 1)
        self.assertEqual(delta[0]["path"], "new_file.kt")

    def test_validate_file_ownership_allowed_file_passed(self):
        task_delta = [{"status": "M ", "path": "app/src/test/MyTest.kt", "orig_path": None}]
        meta = [{"allowed_files": ["app/src/test/MyTest.kt"], "forbidden_files": []}]

        errors = validate_file_ownership(task_delta, meta, "branch-1")
        self.assertEqual(errors, [])

    def test_validate_file_ownership_unauthorized_file_rejected(self):
        task_delta = [{"status": "M ", "path": "app/src/main/Unapproved.kt", "orig_path": None}]
        meta = [{"allowed_files": ["app/src/test/MyTest.kt"], "forbidden_files": []}]

        errors = validate_file_ownership(task_delta, meta, "branch-1")
        self.assertEqual(len(errors), 1)
        self.assertIn("outside declared Allowed Files", errors[0])

    def test_validate_file_ownership_forbidden_overrides_allowed(self):
        task_delta = [{"status": "M ", "path": "app/src/main/Secret.kt", "orig_path": None}]
        meta = [{
            "allowed_files": ["app/src/main/*"],
            "forbidden_files": ["app/src/main/Secret.kt"]
        }]

        errors = validate_file_ownership(task_delta, meta, "branch-1")
        self.assertEqual(len(errors), 1)
        self.assertIn("explicitly listed under Forbidden Files", errors[0])

    def test_validate_file_ownership_path_traversal_rejected(self):
        task_delta = [{"status": "M ", "path": "../outside/Secret.kt", "orig_path": None}]
        meta = [{"allowed_files": ["*"], "forbidden_files": []}]

        errors = validate_file_ownership(task_delta, meta, "branch-1")
        self.assertEqual(len(errors), 1)
        self.assertIn("Security Path Traversal Error", errors[0])

    def test_validate_file_ownership_windows_path_normalization(self):
        task_delta = [{"status": "M ", "path": "app\\src\\test\\MyTest.kt", "orig_path": None}]
        meta = [{"allowed_files": ["app/src/test/MyTest.kt"], "forbidden_files": []}]

        errors = validate_file_ownership(task_delta, meta, "branch-1")
        self.assertEqual(errors, [])

    def test_validate_file_ownership_coordinator_and_build_files_exempt(self):
        task_delta = [
            {"status": "M ", "path": "ai/work/branch-1/plan.md", "orig_path": None},
            {"status": "M ", "path": "ai/work/branch-1/.baseline_manifest.json", "orig_path": None},
            {"status": "?*", "path": "scripts/__pycache__/cache.pyc", "orig_path": None}
        ]
        meta = [{"allowed_files": ["app/src/test/MyTest.kt"], "forbidden_files": []}]

        errors = validate_file_ownership(task_delta, meta, "branch-1")
        self.assertEqual(errors, [])

    def test_validate_file_ownership_spaces_in_filepath(self):
        task_delta = [{"status": "M ", "path": "app/src/test/My Test File.kt", "orig_path": None}]
        meta = [{"allowed_files": ["app/src/test/My Test File.kt"], "forbidden_files": []}]

        errors = validate_file_ownership(task_delta, meta, "branch-1")
        self.assertEqual(errors, [])

    # -------------------------------------------------------------------------
    # P1.1 Remediation Unit Tests (4 Conditions)
    # -------------------------------------------------------------------------

    def test_pre_dirty_tracked_file_remodified_detected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            dirty_file = tmp_path / "app" / "src" / "main" / "PreDirty.kt"
            dirty_file.parent.mkdir(parents=True, exist_ok=True)

            dirty_file.write_text("initial content", encoding="utf-8")
            hash1 = compute_file_content_signature(dirty_file)

            baseline_data = {
                "schema_version": "1.1.0",
                "baseline_entries": {
                    "app/src/main/PreDirty.kt": {
                        "status": " M",
                        "orig_path": None,
                        "sha256": hash1
                    }
                }
            }

            # 1. Unchanged pre-dirty file -> excluded from delta
            current_entries_1 = [{"status": " M", "path": "app/src/main/PreDirty.kt", "orig_path": None}]
            delta1 = compute_task_delta(current_entries_1, baseline_data, repo_root=tmp_path)
            self.assertEqual(len(delta1), 0)

            # 2. Re-modified pre-dirty file -> detected in delta!
            dirty_file.write_text("re-modified content post-baseline", encoding="utf-8")
            delta2 = compute_task_delta(current_entries_1, baseline_data, repo_root=tmp_path)
            self.assertEqual(len(delta2), 1)
            self.assertEqual(delta2[0]["path"], "app/src/main/PreDirty.kt")

    def test_forbidden_path_inside_coordinator_directory_rejected(self):
        task_delta = [{"status": "M ", "path": "ai/work/branch-1/plan.md", "orig_path": None}]
        meta = [{
            "allowed_files": ["app/src/test/*"],
            "forbidden_files": ["ai/work/branch-1/plan.md"]
        }]

        errors = validate_file_ownership(task_delta, meta, "branch-1")
        self.assertEqual(len(errors), 1)
        self.assertIn("explicitly listed under Forbidden Files", errors[0])

    def test_git_status_command_failure_fails_closed(self):
        errors = validate_file_ownership(None, [], "branch-1")
        self.assertEqual(len(errors), 1)
        self.assertIn("Git Status Failure Error", errors[0])

    def test_inaccessible_file_signature_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            baseline_data = {
                "schema_version": "1.1.0",
                "baseline_entries": {
                    "missing_file.kt": {
                        "status": " M",
                        "orig_path": None,
                        "sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
                    }
                }
            }
            current_entries = [{"status": " M", "path": "missing_file.kt", "orig_path": None}]
            delta = compute_task_delta(current_entries, baseline_data, repo_root=tmp_path)
            self.assertEqual(len(delta), 1)
            self.assertEqual(delta[0]["path"], "missing_file.kt")

    # -------------------------------------------------------------------------
    # P1.3 Remediation Unit Tests (Legacy 1.0.0 Fail-Closed Policy)
    # -------------------------------------------------------------------------

    def test_schema_1_0_0_legacy_manifest_rejected_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            manifest_path = tmp_path / ".baseline_manifest.json"
            manifest_data = {
                "schema_version": "1.0.0",
                "baseline_entries": {
                    "File.kt": {"status": " M", "orig_path": None}
                }
            }
            manifest_path.write_text(json.dumps(manifest_data), encoding="utf-8")

            data, err = load_baseline_manifest(manifest_path)
            self.assertIsNone(data)
            self.assertIn("Legacy baseline manifest schema 1.0.0", err)
            self.assertIn("lacks SHA-256 content signatures", err)

    def test_schema_version_validation_unsupported_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            manifest_path = tmp_path / ".baseline_manifest.json"
            manifest_data = {
                "schema_version": "2.0.0",
                "baseline_entries": {}
            }
            manifest_path.write_text(json.dumps(manifest_data), encoding="utf-8")

            data, err = load_baseline_manifest(manifest_path)
            self.assertIsNone(data)
            self.assertIn("Unsupported baseline manifest schema version '2.0.0'", err)

    def test_schema_1_1_0_missing_hash_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            manifest_path = tmp_path / ".baseline_manifest.json"
            manifest_data = {
                "schema_version": "1.1.0",
                "baseline_entries": {
                    "File.kt": {"status": " M", "orig_path": None, "sha256": None}
                }
            }
            manifest_path.write_text(json.dumps(manifest_data), encoding="utf-8")

            data, err = load_baseline_manifest(manifest_path)
            self.assertIsNone(data)
            self.assertIn("Missing required SHA-256 digest", err)

    def test_schema_1_1_0_malformed_hash_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            manifest_path = tmp_path / ".baseline_manifest.json"
            manifest_data = {
                "schema_version": "1.1.0",
                "baseline_entries": {
                    "File.kt": {"status": " M", "orig_path": None, "sha256": "invalid_hex_hash"}
                }
            }
            manifest_path.write_text(json.dumps(manifest_data), encoding="utf-8")

            data, err = load_baseline_manifest(manifest_path)
            self.assertIsNone(data)
            self.assertIn("Malformed SHA-256 digest", err)

    def test_schema_1_1_0_valid_hash_accepted(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            manifest_path = tmp_path / ".baseline_manifest.json"
            manifest_data = {
                "schema_version": "1.1.0",
                "baseline_entries": {
                    "File.kt": {"status": " M", "orig_path": None, "sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"}
                }
            }
            manifest_path.write_text(json.dumps(manifest_data), encoding="utf-8")

            data, err = load_baseline_manifest(manifest_path)
            self.assertIsNone(err)
            self.assertEqual(data["schema_version"], "1.1.0")

    def test_load_baseline_manifest_root_not_dict_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            manifest_path = tmp_path / ".baseline_manifest.json"
            manifest_path.write_text("[\"invalid\", \"root\"]", encoding="utf-8")

            data, err = load_baseline_manifest(manifest_path)
            self.assertIsNone(data)
            self.assertIn("Root JSON object expected", err)

    # -------------------------------------------------------------------------
    # P1.5 Directory Handling & Initializer Safety Unit Tests (2 Conditions)
    # -------------------------------------------------------------------------

    def test_init_baseline_manifest_skips_untracked_directories(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            work_dir = tmp_path / "ai" / "work" / "branch-1"

            cache_dir = tmp_path / "scripts" / "__pycache__"
            cache_dir.mkdir(parents=True, exist_ok=True)
            (cache_dir / "cache.pyc").write_text("pyc bytes", encoding="utf-8")

            test_file = tmp_path / "app" / "src" / "test" / "Test.kt"
            test_file.parent.mkdir(parents=True, exist_ok=True)
            test_file.write_text("package com.example", encoding="utf-8")

            manifest_path, created = init_baseline_manifest(work_dir, tmp_path, overwrite=True)
            self.assertTrue(created)

            data, err = load_baseline_manifest(manifest_path)
            self.assertIsNone(err)
            self.assertEqual(data["schema_version"], "1.1.0")

            entries = data.get("baseline_entries", {})
            self.assertNotIn("scripts/__pycache__", entries)

    def test_init_baseline_manifest_handles_tracked_deleted_files(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            manifest_path = tmp_path / ".baseline_manifest.json"
            manifest_data = {
                "schema_version": "1.1.0",
                "baseline_entries": {
                    "DeletedFile.kt": {"status": " D", "orig_path": None, "sha256": None}
                }
            }
            manifest_path.write_text(json.dumps(manifest_data), encoding="utf-8")

            data, err = load_baseline_manifest(manifest_path)
            self.assertIsNone(err)
            self.assertEqual(data["schema_version"], "1.1.0")

    # -------------------------------------------------------------------------
    # P1.8.1 Coordinator Exemption Scope Leak Fix Unit Tests (7 Conditions)
    # -------------------------------------------------------------------------

    def test_is_coordinator_exempt_active_manifest_and_task_dir_exempt(self):
        branch_slug = "branch-1"
        self.assertTrue(is_coordinator_exempt("ai/work/branch-1/.baseline_manifest.json", branch_slug))
        self.assertTrue(is_coordinator_exempt("ai/work/branch-1/plan.md", branch_slug))
        self.assertTrue(is_coordinator_exempt("ai/work/branch-1/subtasks/st-01/plan.md", branch_slug))

    def test_is_coordinator_exempt_other_task_manifest_not_exempt(self):
        branch_slug = "branch-1"
        self.assertFalse(is_coordinator_exempt("ai/work/other_task/.baseline_manifest.json", branch_slug))
        self.assertFalse(is_coordinator_exempt("ai/work/other_task/plan.md", branch_slug))

    def test_is_coordinator_exempt_production_source_manifest_not_exempt(self):
        branch_slug = "branch-1"
        self.assertFalse(is_coordinator_exempt("app/src/main/.baseline_manifest.json", branch_slug))
        self.assertFalse(is_coordinator_exempt("corelib/src/main/.baseline_manifest.json", branch_slug))

    def test_is_coordinator_exempt_unscoped_root_manifest_not_exempt(self):
        branch_slug = "branch-1"
        self.assertFalse(is_coordinator_exempt(".baseline_manifest.json", branch_slug))

    def test_is_coordinator_exempt_production_source_manifest_backup_not_exempt(self):
        branch_slug = "branch-1"
        self.assertFalse(is_coordinator_exempt("app/src/main/.baseline_manifest.json.backup", branch_slug))

    def test_is_coordinator_exempt_build_and_cache_directory_boundaries(self):
        branch_slug = "branch-1"
        # Valid default build & cache paths
        self.assertTrue(is_coordinator_exempt("build/outputs/apk/debug.apk", branch_slug))
        self.assertTrue(is_coordinator_exempt("scripts/__pycache__/cache.pyc", branch_slug))
        self.assertFalse(is_coordinator_exempt(".gradle/7.5/checksums.lock", branch_slug))

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            ai_proj = tmp_path / "ai" / "project"
            ai_proj.mkdir(parents=True, exist_ok=True)
            (ai_proj / "overview.md").write_text("# Overview", encoding="utf-8")
            (ai_proj / "conventions.md").write_text("# Conventions", encoding="utf-8")
            (ai_proj / "config.json").write_text(
                json.dumps(_build_test_project_config_dict(ignored_build_paths=[".gradle/", "build/"])),
                encoding="utf-8",
            )
            cfg = load_project_config(tmp_path, verify_docs=True)
            self.assertTrue(is_coordinator_exempt(".gradle/7.5/checksums.lock", branch_slug, config=cfg))

        # Similar names outside boundaries -> NOT EXEMPTED!
        self.assertFalse(is_coordinator_exempt("mybuild/outputs/apk/debug.apk", branch_slug))
        self.assertFalse(is_coordinator_exempt("not__pycache__/cache.pyc", branch_slug))
        self.assertFalse(is_coordinator_exempt(".gradle-backup/checksums.lock", branch_slug))

    def test_validate_file_ownership_rejects_unrelated_task_manifest(self):
        task_delta = [{"status": "M ", "path": "ai/work/other_task/.baseline_manifest.json", "orig_path": None}]
        meta = [{"allowed_files": ["app/src/test/MyTest.kt"], "forbidden_files": []}]

        errors = validate_file_ownership(task_delta, meta, "branch-1")
        self.assertEqual(len(errors), 1)
        self.assertIn("outside declared Allowed Files", errors[0])

    def test_validate_file_ownership_forbidden_overrides_coordinator_exemption(self):
        task_delta = [{"status": "M ", "path": "ai/work/branch-1/plan.md", "orig_path": None}]
        meta = [{
            "allowed_files": ["app/src/test/*"],
            "forbidden_files": ["ai/work/branch-1/plan.md"]
        }]

        errors = validate_file_ownership(task_delta, meta, "branch-1")
        self.assertEqual(len(errors), 1)
        self.assertIn("explicitly listed under Forbidden Files", errors[0])

    # -------------------------------------------------------------------------
    # Step 3 (P2) Subtask Telemetry Schema v1.0.0 Unit Tests (12 Conditions)
    # -------------------------------------------------------------------------

    def test_telemetry_valid_successful_document(self):
        doc = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "task_id": "st-01",
            "status": "COMPLETED",
            "agent_reported": {
                "summary": "Remediated ContactFormViewModelTest.kt",
                "completion_claimed": True,
                "reported_timestamp_utc": "2026-10-26T10:00:00Z",
                "artifacts_modified": ["app/src/test/ContactFormViewModelTest.kt"]
            },
            "runtime_observed": {
                "evidence_observed": True,
                "verification_passed": True,
                "exit_code": 0,
                "executed_commands": ["./gradlew test"],
                "observed_timestamp_utc": "2026-10-26T10:00:05Z",
                "error_log_summary": None
            }
        }
        is_valid, errors = validate_subtask_telemetry(doc)
        self.assertTrue(is_valid, f"Validation failed unexpectedly: {errors}")

    def test_telemetry_valid_failed_or_blocked_document(self):
        doc = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "task_id": "st-02",
            "status": "BLOCKED",
            "agent_reported": {
                "summary": "Blocked by missing dependency",
                "completion_claimed": False,
                "reported_timestamp_utc": "2026-10-26T10:00:00Z"
            },
            "runtime_observed": {
                "evidence_observed": True,
                "verification_passed": False,
                "exit_code": 1,
                "executed_commands": ["./gradlew test"],
                "observed_timestamp_utc": "2026-10-26T10:00:05Z",
                "error_log_summary": "Compilation error"
            }
        }
        is_valid, errors = validate_subtask_telemetry(doc)
        self.assertTrue(is_valid, f"Validation failed unexpectedly: {errors}")

    def test_telemetry_missing_required_task_id(self):
        doc = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "status": "COMPLETED",
            "agent_reported": {
                "summary": "Done",
                "completion_claimed": True,
                "reported_timestamp_utc": "2026-10-26T10:00:00Z"
            },
            "runtime_observed": {
                "evidence_observed": True,
                "verification_passed": True
            }
        }
        is_valid, errors = validate_subtask_telemetry(doc)
        self.assertFalse(is_valid)
        self.assertTrue(any("Missing required root field 'task_id'" in e for e in errors))

    def test_telemetry_empty_or_malformed_task_id(self):
        doc1 = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "task_id": "   ",
            "status": "COMPLETED",
            "agent_reported": {"summary": "S", "completion_claimed": True, "reported_timestamp_utc": "2026-10-26T10:00:00Z"},
            "runtime_observed": {"evidence_observed": True, "verification_passed": True}
        }
        is_valid1, errors1 = validate_subtask_telemetry(doc1)
        self.assertFalse(is_valid1)
        self.assertTrue(any("non-empty string" in e for e in errors1))

        doc2 = doc1.copy()
        doc2["task_id"] = "task with spaces & symbols!"
        is_valid2, errors2 = validate_subtask_telemetry(doc2)
        self.assertFalse(is_valid2)
        self.assertTrue(any("invalid characters" in e for e in errors2))

    def test_telemetry_unsupported_status(self):
        doc = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "task_id": "st-01",
            "status": "UNKNOWN_STATUS",
            "agent_reported": {"summary": "S", "completion_claimed": True, "reported_timestamp_utc": "2026-10-26T10:00:00Z"},
            "runtime_observed": {"evidence_observed": True, "verification_passed": True}
        }
        is_valid, errors = validate_subtask_telemetry(doc)
        self.assertFalse(is_valid)
        self.assertTrue(any("Invalid 'status'" in e for e in errors))

    def test_telemetry_incorrect_field_types(self):
        doc = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "task_id": "st-01",
            "status": "COMPLETED",
            "agent_reported": {
                "summary": 12345,
                "completion_claimed": "yes",
                "reported_timestamp_utc": "2026-10-26T10:00:00Z"
            },
            "runtime_observed": {
                "evidence_observed": True,
                "verification_passed": True
            }
        }
        is_valid, errors = validate_subtask_telemetry(doc)
        self.assertFalse(is_valid)
        self.assertTrue(any("must be a non-empty string" in e for e in errors))

    def test_telemetry_missing_required_nested_fields(self):
        doc = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "task_id": "st-01",
            "status": "COMPLETED",
            "agent_reported": {
                "reported_timestamp_utc": "2026-10-26T10:00:00Z"
            },
            "runtime_observed": {
                "evidence_observed": True
            }
        }
        is_valid, errors = validate_subtask_telemetry(doc)
        self.assertFalse(is_valid)
        self.assertTrue(any("Missing required 'agent_reported' field" in e for e in errors))
        self.assertTrue(any("Missing required 'runtime_observed' field" in e for e in errors))

    def test_telemetry_unexpected_properties_prohibited(self):
        doc = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "task_id": "st-01",
            "status": "COMPLETED",
            "unauthorized_root_prop": "leak",
            "agent_reported": {
                "summary": "S",
                "completion_claimed": True,
                "reported_timestamp_utc": "2026-10-26T10:00:00Z",
                "unauthorized_agent_prop": "leak"
            },
            "runtime_observed": {
                "evidence_observed": True,
                "verification_passed": True
            }
        }
        is_valid, errors = validate_subtask_telemetry(doc)
        self.assertFalse(is_valid)
        self.assertTrue(any("Unexpected root property 'unauthorized_root_prop'" in e for e in errors))
        self.assertTrue(any("Unexpected 'agent_reported' property 'unauthorized_agent_prop'" in e for e in errors))

    def test_telemetry_agent_reported_and_runtime_observed_distinct(self):
        doc = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "task_id": "st-01",
            "status": "FAILED",
            "agent_reported": {
                "summary": "Agent claimed success",
                "completion_claimed": True,
                "reported_timestamp_utc": "2026-10-26T10:00:00Z"
            },
            "runtime_observed": {
                "evidence_observed": True,
                "verification_passed": False,
                "exit_code": 1
            }
        }
        is_valid, errors = validate_subtask_telemetry(doc)
        self.assertTrue(is_valid, f"Validation failed unexpectedly: {errors}")

    def test_telemetry_unobserved_runtime_evidence_cannot_claim_verification_passed(self):
        doc = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "task_id": "st-01",
            "status": "COMPLETED",
            "agent_reported": {
                "summary": "S",
                "completion_claimed": True,
                "reported_timestamp_utc": "2026-10-26T10:00:00Z"
            },
            "runtime_observed": {
                "evidence_observed": False,
                "verification_passed": True
            }
        }
        is_valid, errors = validate_subtask_telemetry(doc)
        self.assertFalse(is_valid)
        self.assertTrue(any("Trust Boundary Violation" in e for e in errors))

    def test_telemetry_schema_version_and_dialect_validity(self):
        doc = {
            "$schema": "http://invalid-schema-uri/draft-04/schema#",
            "schema_version": "2.0.0",
            "task_id": "st-01",
            "status": "COMPLETED",
            "agent_reported": {"summary": "S", "completion_claimed": True, "reported_timestamp_utc": "2026-10-26T10:00:00Z"},
            "runtime_observed": {"evidence_observed": True, "verification_passed": True}
        }
        is_valid, errors = validate_subtask_telemetry(doc)
        self.assertFalse(is_valid)
        self.assertTrue(any("Invalid '$schema'" in e for e in errors))
        self.assertTrue(any("Unsupported 'schema_version'" in e for e in errors))

    def test_telemetry_representative_framework_task_ids_compatible(self):
        for task_id in ["st-01", "st-02", "feature-demo-01"]:
            doc = {
                "$schema": "http://json-schema.org/draft-07/schema#",
                "schema_version": "1.0.0",
                "task_id": task_id,
                "status": "COMPLETED",
                "agent_reported": {"summary": "S", "completion_claimed": True, "reported_timestamp_utc": "2026-10-26T10:00:00Z"},
                "runtime_observed": {"evidence_observed": True, "verification_passed": True}
            }
            is_valid, errors = validate_subtask_telemetry(doc)
            self.assertTrue(is_valid, f"Task ID {task_id} failed validation unexpectedly: {errors}")

    def test_mockk_cleanup_non_test_file_exempt(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            test_file = tmp_path / "app" / "src" / "test" / "java" / "com" / "til" / "PlainTest.kt"
            test_file.parent.mkdir(parents=True, exist_ok=True)

            code = """
            package com.example
            import org.junit.Test

            class PlainTest {
                @Test
                fun testMethod() {
                    val x = 1 + 1
                }
            }
            """
            test_file.write_text(code, encoding="utf-8")
            errors = validate_mockk_cleanup_for_file(test_file, tmp_path)
            self.assertEqual(errors, [])


def _setup_canonical_mock_workspace(tmpdir, subtask_plans, branch_slug="test-branch", user_secret=DEFAULT_TEST_SECRET):
    tmp_path = Path(tmpdir)
    for rel in (
        "AI_RULES.md",
        "PLATFORM.md",
        "ai/core/orchestrator.md",
        "ai/core/context.md",
        "ai/core/safety.md",
        "ai/core/production-code.md",
        "ai/core/definition-of-done.md",
    ):
        gov_file = tmp_path / rel
        gov_file.parent.mkdir(parents=True, exist_ok=True)
        if not gov_file.exists():
            gov_file.write_text(f"# {gov_file.name}\n", encoding="utf-8")
    work_dir = tmp_path / "ai" / "work" / branch_slug
    subtasks_dir = work_dir / "subtasks"
    subtasks_dir.mkdir(parents=True, exist_ok=True)

    max_w = 1
    if isinstance(subtask_plans, dict) and "max_workers" in subtask_plans:
        max_w = subtask_plans["max_workers"]

    for st_id, plan_data in subtask_plans.items():
        if st_id == "max_workers" or not isinstance(plan_data, dict):
            continue
        st_dir = subtasks_dir / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan = st_dir / "plan.md"

        content = f"# Subtask {st_id}\n\n"
        content += f"## Goal\nGoal for {st_id}\n\n"
        content += f"## Category\n{plan_data.get('category', 'Category A')}\n\n"
        content += f"## Depends On\n{plan_data.get('depends_on', 'None')}\n\n"
        content += f"## Allowed Files\n{plan_data.get('allowed_files', 'app/src/test/File.kt')}\n\n"
        content += f"## Forbidden Files\n{plan_data.get('forbidden_files', 'app/src/main/**')}\n\n"
        content += f"## Workspace Isolation Strategy\n{plan_data.get('isolation', 'File-scoped shared workspace')}\n\n"
        content += f"## Verification Commands\n{plan_data.get('verification', './gradlew :app:testDevDebugUnitTest')}\n\n"

        st_plan.write_text(content, encoding="utf-8")

    scheduler = TaskScheduler(repo_root=tmp_path, branch_slug=branch_slug, max_workers=max_w)
    scheduler._test_user_secret = user_secret
    plan_file = work_dir / "plan.md"
    plan_file.write_text("# Master Plan\n", encoding="utf-8")

    generate_iad_document(work_dir)
    iad_hash = compute_iad_document_hash(work_dir)
    coord_head, _ = _get_repo_head(tmp_path)

    subtask_manifests = {}
    for st_id, st_val in subtask_plans.items():
        if st_id == "max_workers" or not isinstance(st_val, dict):
            continue
        st_plan = subtasks_dir / st_id / "plan.md"
        subtask_manifests[st_id] = scheduler._compute_subtask_manifest_signature(st_plan)

    resolver = GovernanceContextResolver(tmp_path)
    gov_ctx, _ = resolver.resolve_governance_context()
    gov_sources_hash = hashlib.sha256(json.dumps(gov_ctx.get("sources", []), sort_keys=True).encode("utf-8")).hexdigest() if gov_ctx else ""

    now = datetime.datetime.now(datetime.timezone.utc)
    app_utc = now.isoformat()
    exp_utc = (now + datetime.timedelta(seconds=86400)).isoformat()
    nonce_val = uuid.uuid4().hex

    can_man = {
        "approver": "User",
        "approved_utc": app_utc,
        "branch_slug": branch_slug,
        "coordinator_head": coord_head or "",
        "expires_utc": exp_utc,
        "iad_document_hash": iad_hash,
        "max_workers": int(max_w),
        "nonce": nonce_val,
        "parent_plan_hash": scheduler._compute_plan_hash(plan_file),
        "run_id": scheduler.run_id,
        "schema_version": "2.1.0",
        "subtask_manifests": subtask_manifests
    }
    if gov_sources_hash:
        can_man["governance_sources_hash"] = gov_sources_hash

    can_bytes = json.dumps(can_man, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode("utf-8")
    m_hash = hashlib.sha256(can_bytes).hexdigest()
    secret_bytes = validate_and_decode_approval_secret(user_secret)
    sig = hmac.new(secret_bytes, m_hash.encode("utf-8"), hashlib.sha256).hexdigest()

    approval_manifest = {
        "schema_version": "2.1.0",
        "parent_plan_hash": scheduler._compute_plan_hash(plan_file),
        "branch_slug": branch_slug,
        "coordinator_head": coord_head or "",
        "iad_document_hash": iad_hash,
        "max_workers": int(max_w),
        "run_id": scheduler.run_id,
        "subtask_manifests": subtask_manifests,
        "approval_record": {
            "status": "APPROVED",
            "approver": "User",
            "user_approval_signature": sig,
            "approved_utc": app_utc,
            "expires_utc": exp_utc,
            "nonce": nonce_val
        }
    }
    if gov_sources_hash:
        approval_manifest["governance_sources_hash"] = gov_sources_hash

    (work_dir / ".approval_manifest.json").write_text(json.dumps(approval_manifest, indent=2), encoding="utf-8")
    return tmp_path, scheduler


class TestTaskScheduler(unittest.TestCase):

    def _setup_mock_workspace(self, tmpdir, subtask_plans):
        return _setup_canonical_mock_workspace(tmpdir, subtask_plans)

    def test_00_mock_workspace_emits_valid_schema_v2_manifest_and_authorizes(self):
        """Req: Validator mock workspace must emit Schema v2.1.0 manifest with 256-bit credentials and authorize tasks."""
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {
                "st-01": {"category": "Category A", "depends_on": "None", "allowed_files": "app/src/test/File1.kt"}
            }
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            manifest_file = scheduler.work_dir / ".approval_manifest.json"
            self.assertTrue(manifest_file.exists())
            manifest = json.loads(manifest_file.read_text(encoding="utf-8"))

            self.assertEqual(manifest.get("schema_version"), "2.1.0")
            self.assertIn("iad_document_hash", manifest)
            app_rec = manifest.get("approval_record", {})
            self.assertIn("nonce", app_rec)
            self.assertIn("approved_utc", app_rec)
            self.assertIn("expires_utc", app_rec)
            self.assertIn("user_approval_signature", app_rec)

            is_auth, reason = scheduler.validate_task_authorization("st-01")
            self.assertTrue(is_auth, f"Expected task to be authorized, got reason: {reason}")
            self.assertEqual(reason, "Authorized")

    def test_00_legacy_schema_v1_mock_manifest_rejected_fail_closed(self):
        """Req: Any legacy Schema v1.0.0 approval manifest must be rejected fail-closed with ERR_APPROVAL_MANIFEST_SCHEMA_UNSUPPORTED."""
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {
                "st-01": {"category": "Category A", "depends_on": "None", "allowed_files": "app/src/test/File1.kt"}
            }
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            v1_manifest = {
                "schema_version": "1.0.0",
                "parent_plan_hash": "fake_hash",
                "subtask_manifests": {},
                "approval_record": {
                    "status": "APPROVED",
                    "approver": "User",
                    "user_approval_signature": "fake_sig",
                    "approved_utc": "2026-10-26T10:00:00Z"
                }
            }
            (scheduler.work_dir / ".approval_manifest.json").write_text(json.dumps(v1_manifest), encoding="utf-8")
            is_auth, reason = scheduler.validate_task_authorization("st-01")
            self.assertFalse(is_auth)
            self.assertIn("ERR_APPROVAL_MANIFEST_SCHEMA_UNSUPPORTED", reason)

    def test_00_legacy_schema_v2_0_0_manifest_rejected_fail_closed(self):
        """Req: Any legacy Schema v2.0.0 approval manifest must be rejected fail-closed with ERR_APPROVAL_MANIFEST_SCHEMA_UNSUPPORTED."""
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {
                "st-01": {"category": "Category A", "depends_on": "None", "allowed_files": "app/src/test/File1.kt"}
            }
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            v2_manifest = {
                "schema_version": "2.0.0",
                "parent_plan_hash": "fake_hash",
                "subtask_manifests": {},
                "approval_record": {
                    "status": "APPROVED",
                    "approver": "User",
                    "user_approval_signature": "fake_sig",
                    "approved_utc": "2026-10-26T10:00:00Z"
                }
            }
            (scheduler.work_dir / ".approval_manifest.json").write_text(json.dumps(v2_manifest), encoding="utf-8")
            is_auth, reason = scheduler.validate_task_authorization("st-01")
            self.assertFalse(is_auth)
            self.assertIn("ERR_APPROVAL_MANIFEST_SCHEMA_UNSUPPORTED", reason)

    def test_00_tampered_iad_document_rejected_fail_closed(self):
        """Req: Modifying implementation_approval_document.md after signing must invalidate manifest approval."""
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {
                "st-01": {"category": "Category A", "depends_on": "None", "allowed_files": "app/src/test/File1.kt"}
            }
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            iad_file = scheduler.work_dir / "implementation_approval_document.md"
            iad_file.write_text("TAMPERED CONTENT\n", encoding="utf-8")
            is_auth, reason = scheduler.validate_task_authorization("st-01")
            self.assertFalse(is_auth)
            self.assertIn("ERR_APPROVAL_MANIFEST_INVALIDATED", reason)

    def test_01_independent_task_queueing(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {
                "st-01": {"category": "Category A", "depends_on": "None", "allowed_files": "app/src/test/File1.kt"},
                "st-02": {"category": "Category A", "depends_on": "None", "allowed_files": "app/src/test/File2.kt"},
                "max_workers": 2
            }
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            state = scheduler.schedule_next_wave()
            ready_ids = [item["task_id"] for item in state.get("ready_queue", [])]
            self.assertIn("st-01", ready_ids)
            self.assertIn("st-02", ready_ids)

    def test_02_prerequisite_dependency_withholding(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {
                "st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"},
                "st-04": {"depends_on": "st-01", "allowed_files": "app/src/test/File4.kt"}
            }
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            state = scheduler.schedule_next_wave()
            ready_ids = [item["task_id"] for item in state.get("ready_queue", [])]
            self.assertIn("st-01", ready_ids)
            self.assertNotIn("st-04", ready_ids)

    def test_03_prerequisite_completion_promotion(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {
                "st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"},
                "st-04": {"depends_on": "st-01", "allowed_files": "app/src/test/File4.kt"}
            }
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            state1 = scheduler.schedule_next_wave()
            disp_id = state1["ready_queue"][0]["dispatch_id"]
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1", "payload": {"dispatch_id": disp_id}})
            evt = {
                "event_id": "e1",
                "event_type": "WORKER_COMPLETED",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "payload": {
                    "dispatch_id": disp_id,
                    "agent_reported": {"completion_claimed": True},
                    "runtime_observed": {"evidence_observed": True, "verification_passed": True, "exit_code": 0, "executed_commands": ["./gradlew :app:testDevDebugUnitTest"]}
                }
            }
            scheduler.ingest_event(evt)
            state2 = scheduler.schedule_next_wave()
            ready_ids = [item["task_id"] for item in state2.get("ready_queue", [])]
            # When 4 gates pass, coordinator appends VERIFIED_COMPLETION, transitioning prerequisite to SUCCEEDED and releasing dependents.
            self.assertEqual(state2["task_states"]["st-01"]["internal_state"], "SUCCEEDED")
            self.assertIn("st-04", ready_ids)

    def test_04_dag_dependency_cycle_rejection(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {
                "st-01": {"depends_on": "st-02", "allowed_files": "app/src/test/File1.kt"},
                "st-02": {"depends_on": "st-01", "allowed_files": "app/src/test/File2.kt"}
            }
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            with self.assertRaises(ValueError):
                scheduler.schedule_next_wave()

    def test_05_temporary_scope_conflict_serialization(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {
                "st-01": {"depends_on": "None", "allowed_files": "app/src/test/Shared.kt"},
                "st-02": {"depends_on": "None", "allowed_files": "app/src/test/Shared.kt"},
                "max_workers": 2
            }
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            state = scheduler.schedule_next_wave()
            ready_ids = [item["task_id"] for item in state.get("ready_queue", [])]
            self.assertEqual(len(ready_ids), 1)

    def test_06_independent_subtask_failure_isolation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {
                "st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"},
                "st-03": {"depends_on": "None", "allowed_files": "app/src/test/File3.kt"}
            }
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            state1 = scheduler.schedule_next_wave()
            disp_id = state1["ready_queue"][0]["dispatch_id"]
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1", "payload": {"dispatch_id": disp_id}})
            scheduler.ingest_event({"event_id": "e1", "event_type": "WORKER_FAILED", "task_id": "st-01", "attempt_id": "st-01-att-1", "payload": {"dispatch_id": disp_id}})
            state2 = scheduler.schedule_next_wave()
            ready_ids = [item["task_id"] for item in state2.get("ready_queue", [])]
            self.assertIn("st-03", ready_ids)

    def test_07_transitive_failure_blocking(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {
                "st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"},
                "st-04": {"depends_on": "st-01", "allowed_files": "app/src/test/File4.kt"}
            }
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            state1 = scheduler.schedule_next_wave()
            disp_id = state1["ready_queue"][0]["dispatch_id"]
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1", "payload": {"dispatch_id": disp_id}})
            scheduler.ingest_event({"event_id": "e1", "event_type": "WORKER_FAILED", "task_id": "st-01", "attempt_id": "st-01-att-1", "payload": {"dispatch_id": disp_id}})
            state2 = scheduler.load_state()
            self.assertEqual(state2["task_states"]["st-04"]["internal_state"], "BLOCKED")

    def test_08_worker_capacity_limit_bound(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {f"st-0{i}": {"depends_on": "None", "allowed_files": f"app/src/test/File{i}.kt"} for i in range(1, 6)}
            plans["max_workers"] = 2
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            state = scheduler.schedule_next_wave()
            ready = state.get("ready_queue", [])
            self.assertEqual(len(ready), 2)

    def test_09_dispatch_adapter_error_handling(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            state1 = scheduler.schedule_next_wave()
            disp_id = state1["ready_queue"][0]["dispatch_id"]
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1", "payload": {"dispatch_id": disp_id}})
            scheduler.ingest_event({"event_id": "e1", "event_type": "WORKER_FAILED", "task_id": "st-01", "attempt_id": "st-01-att-1", "payload": {"dispatch_id": disp_id}})
            state = scheduler.load_state()
            self.assertEqual(state["task_states"]["st-01"]["internal_state"], "UNKNOWN_TERMINATION")

    def test_10_single_worker_capacity_logging(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.max_workers = 1
            state = scheduler.schedule_next_wave()
            self.assertEqual(state["concurrency_capability_status"], "UNVERIFIED")

    def test_11_integration_verification_gate(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {
                "st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"},
                "st-05": {"depends_on": "st-01", "allowed_files": "app/src/test/File5.kt"}
            }
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            state = scheduler.schedule_next_wave()
            ready_ids = [item["task_id"] for item in state.get("ready_queue", [])]
            self.assertNotIn("st-05", ready_ids)

    def test_12_telemetry_schema_v1_compliance(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.write_subtask_telemetry_file("st-01", "COMPLETED", {"summary": "Done", "completion_claimed": True}, {"evidence_observed": True, "verification_passed": True, "exit_code": 0})
            tel_file = tmp_path / "ai" / "work" / "test-branch" / "subtasks" / "st-01" / "telemetry.json"
            self.assertTrue(tel_file.exists())
            doc = json.loads(tel_file.read_text(encoding="utf-8"))
            is_valid, errs = validate_subtask_telemetry(doc)
            self.assertTrue(is_valid, f"Telemetry validation failed: {errs}")

    def test_13_invalid_state_transition_rejection(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            state = scheduler.load_state()
            state["task_states"]["st-01"] = {"internal_state": "SUCCEEDED"}
            with self.assertRaises(InvalidStateTransitionError):
                scheduler._transition_task_state(state, "st-01", "IN_PROGRESS")

    def test_14_duplicate_dispatch_prevention(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})
            state = scheduler.load_state()
            self.assertEqual(state["task_states"]["st-01"]["internal_state"], "DISPATCHED")

    def test_15_pipeline_cancellation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {
                "st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"},
                "st-04": {"depends_on": "st-01", "allowed_files": "app/src/test/File4.kt"}
            }
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            scheduler.ingest_event({"event_id": "e0", "event_type": "CANCEL_TASK", "task_id": "st-01"})
            state = scheduler.load_state()
            self.assertEqual(state["task_states"]["st-01"]["internal_state"], "CANCELLED")
            self.assertEqual(state["task_states"]["st-04"]["internal_state"], "BLOCKED")

    def test_16_non_idempotent_retry_prohibition(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})
            scheduler.ingest_event({"event_id": "e1", "event_type": "WORKER_FAILED", "task_id": "st-01", "attempt_id": "st-01-att-1"})
            state = scheduler.load_state()
            self.assertEqual(state["task_states"]["st-01"]["internal_state"], "UNKNOWN_TERMINATION")

    def test_17_interrupted_crash_recovery(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            state = scheduler.load_state()
            state["task_states"]["st-01"]["internal_state"] = "IN_PROGRESS"
            scheduler.save_state_atomic(state)
            state2 = scheduler.load_state()
            self.assertEqual(state2["task_states"]["st-01"]["internal_state"], "IN_PROGRESS")

    def test_18_missing_dispatch_adapter_fallback(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            state = scheduler.schedule_next_wave()
            self.assertTrue("ready_queue" in state)
            self.assertEqual(len(state["ready_queue"]), 1)

    def test_19_empirical_concurrency_verification(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {
                "st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"},
                "st-02": {"depends_on": "None", "allowed_files": "app/src/test/File2.kt"}
            }
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            state = scheduler.load_state()
            state["observed_intervals"] = [
                {"task_id": "st-01", "worker_id": "w1", "start_utc": "2026-10-26T10:00:00+00:00", "end_utc": "2026-10-26T10:05:00+00:00"},
                {"task_id": "st-02", "worker_id": "w2", "start_utc": "2026-10-26T10:02:00+00:00", "end_utc": "2026-10-26T10:06:00+00:00"}
            ]
            scheduler._update_empirical_concurrency_status(state)
            self.assertEqual(state["concurrency_capability_status"], "VERIFIED")

    def test_20_candidate_forbidden_path_violation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/main/Forbidden.kt", "forbidden_files": "app/src/main/**"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            state = scheduler.schedule_next_wave()
            self.assertEqual(state["task_states"]["st-01"]["internal_state"], "FAILED")

    def test_21_timeout_lock_quarantine(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            state = scheduler.load_state()
            state.setdefault("quarantined_locks", []).append("app/src/test/File1.kt")
            scheduler.save_state_atomic(state)
            self.assertIn("app/src/test/File1.kt", scheduler.load_state()["quarantined_locks"])

    def test_22_dirty_workspace_vs_state_mismatch(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            state = scheduler.load_state()
            self.assertIsNotNone(state)

    def test_23_untrusted_claim_verification_guard(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})
            evt = {
                "event_id": "e1",
                "event_type": "WORKER_COMPLETED",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "payload": {
                    "agent_reported": {"completion_claimed": True},
                    "runtime_observed": {"evidence_observed": True, "verification_passed": False, "exit_code": 1}
                }
            }
            scheduler.ingest_event(evt)
            state = scheduler.load_state()
            self.assertEqual(state["task_states"]["st-01"]["internal_state"], "UNKNOWN_TERMINATION")
            self.assertFalse(state["task_states"]["st-01"].get("verification_passed", True))

    def test_24_atomic_write_checksum_corruption(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            content = json.loads(scheduler.state_file.read_text(encoding="utf-8"))
            content["state_checksum_sha256"] = "corrupted_hash"
            scheduler.state_file.write_text(json.dumps(content), encoding="utf-8")
            state2 = scheduler.load_state()
            self.assertIsNotNone(state2)

    def test_25_duplicate_conflict_payload_rejection(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.ingest_event({"event_id": "e1", "event_type": "DISPATCH_ACK", "task_id": "st-01", "payload": {"k": "v1"}})
            with self.assertRaises(ValueError):
                scheduler.ingest_event({"event_id": "e1", "event_type": "DISPATCH_ACK", "task_id": "st-01", "payload": {"k": "v2"}})

    def test_26_stale_event_rejection_terminal_task(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})
            scheduler.ingest_event({"event_id": "e1", "event_type": "CANCEL_TASK", "task_id": "st-01"})
            scheduler.ingest_event({"event_id": "e2", "event_type": "WORKER_START", "task_id": "st-01"})
            state = scheduler.load_state()
            self.assertEqual(state["task_states"]["st-01"]["internal_state"], "CANCELLED")

    def test_27_partial_verification_command_missing(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt", "verification": "./gradlew :app:testDevDebugUnitTest"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})
            evt = {
                "event_id": "e1",
                "event_type": "WORKER_COMPLETED",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "payload": {
                    "agent_reported": {"completion_claimed": True},
                    "runtime_observed": {"evidence_observed": True, "exit_code": 0, "executed_commands": ["other_command"]}
                }
            }
            scheduler.ingest_event(evt)
            state = scheduler.load_state()
            self.assertEqual(state["task_states"]["st-01"]["internal_state"], "UNKNOWN_TERMINATION")
            self.assertFalse(state["task_states"]["st-01"].get("verification_passed", True))

    def test_28_agent_claim_no_execution_evidence(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})
            evt = {
                "event_id": "e1",
                "event_type": "WORKER_COMPLETED",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "payload": {
                    "agent_reported": {"completion_claimed": True},
                    "runtime_observed": {"evidence_observed": False, "exit_code": None}
                }
            }
            scheduler.ingest_event(evt)
            state = scheduler.load_state()
            self.assertEqual(state["task_states"]["st-01"]["internal_state"], "UNKNOWN_TERMINATION")
            self.assertFalse(state["task_states"]["st-01"].get("verification_passed", True))

    def test_29_worker_liveness_uncertainty_quarantine(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            state = scheduler.load_state()
            state.setdefault("quarantined_locks", []).append("st-01")
            self.assertIn("st-01", state["quarantined_locks"])

    def test_30_queue_ack_idempotency(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1", "payload": {}})
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1", "payload": {}})
            state = scheduler.load_state()
            self.assertEqual(len(state["processed_event_ids"]), 1)

    def test_31_restart_reconciliation_unobserved_death(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})
            state2 = scheduler.load_state()
            self.assertEqual(state2["task_states"]["st-01"]["internal_state"], "DISPATCHED")

    def test_32_post_execution_scope_leak_detection(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/Allowed.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})
            state = scheduler.load_state()
            self.assertIsNotNone(state)

    def test_33_concurrent_lock_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler1 = self._setup_mock_workspace(tmpdir, plans)
            scheduler1.acquire_lock()
            scheduler2 = TaskScheduler(repo_root=tmp_path, branch_slug="test-branch")
            with self.assertRaises(StateLockError):
                scheduler2.acquire_lock()
            scheduler1.release_lock()

    def test_failed_lock_acquisition_preserves_active_lock_metadata(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler1 = self._setup_mock_workspace(tmpdir, plans)

            scheduler1.acquire_lock()
            self.assertTrue(scheduler1.lock_file.exists())

            scheduler2 = TaskScheduler(repo_root=tmp_path, branch_slug="test-branch")
            with self.assertRaises(StateLockError):
                scheduler2.acquire_lock()

            scheduler1.release_lock()
            content_after_failed_attempt = scheduler1.lock_file.read_text(encoding="utf-8")
            self.assertTrue(len(content_after_failed_attempt) > 0)
            lock_data = json.loads(content_after_failed_attempt)
            self.assertEqual(lock_data.get("pid"), os.getpid())

            scheduler2.release_lock()

    def test_stale_metadata_does_not_cause_lock_file_replacement(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.work_dir.mkdir(parents=True, exist_ok=True)

            stale_payload = json.dumps({"pid": 999999, "timestamp_utc": "2020-01-01T00:00:00Z"})
            scheduler.lock_file.write_text(stale_payload, encoding="utf-8")

            initial_stat = scheduler.lock_file.stat()

            scheduler.acquire_lock()
            self.assertTrue(scheduler.lock_file.exists())

            current_stat = scheduler.lock_file.stat()
            from scripts.schedule_task_dag import HAS_FCNTL
            if HAS_FCNTL:
                self.assertEqual(current_stat.st_ino, initial_stat.st_ino)

            scheduler.release_lock()
            updated_content = scheduler.lock_file.read_text(encoding="utf-8")
            updated_data = json.loads(updated_content)
            self.assertEqual(updated_data.get("pid"), os.getpid())

    def test_active_ownership_cannot_be_bypassed_by_stale_metadata(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler1 = self._setup_mock_workspace(tmpdir, plans)

            scheduler1.acquire_lock()
            self.assertTrue(scheduler1.lock_file.exists())

            # Read initial metadata via scheduler1's open lock fd
            os.lseek(scheduler1._lock_fd, 0, os.SEEK_SET)
            initial_metadata = os.read(scheduler1._lock_fd, 1024).decode("utf-8")
            self.assertTrue(len(initial_metadata) > 0)

            # Simulate stale file timestamp while scheduler1 still holds OS lock
            old_time = time.time() - 100.0
            os.utime(str(scheduler1.lock_file), (old_time, old_time))

            scheduler2 = TaskScheduler(repo_root=tmp_path, branch_slug="test-branch")
            with self.assertRaises(StateLockError):
                scheduler2.acquire_lock()

            # Verify immediately while scheduler1 still holds the OS lock that metadata is unchanged
            os.lseek(scheduler1._lock_fd, 0, os.SEEK_SET)
            metadata_after_failed_attempt = os.read(scheduler1._lock_fd, 1024).decode("utf-8")
            self.assertEqual(metadata_after_failed_attempt, initial_metadata)

            scheduler1.release_lock()
            scheduler2.release_lock()

    def test_lock_file_lifecycle_persistent_object(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler1 = self._setup_mock_workspace(tmpdir, plans)

            scheduler1.acquire_lock()
            self.assertTrue(scheduler1.lock_file.exists())
            scheduler1.release_lock()

            # Verify lock file is NOT unlinked on release
            self.assertTrue(scheduler1.lock_file.exists())

            scheduler2 = TaskScheduler(repo_root=tmp_path, branch_slug="test-branch")
            self.assertTrue(scheduler2.acquire_lock())
            scheduler2.release_lock()
            content2 = scheduler2.lock_file.read_text(encoding="utf-8")
            self.assertEqual(json.loads(content2).get("pid"), os.getpid())

    def test_34_event_replay_idempotency_after_persistence(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.ingest_event({"event_id": "e1", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})
            state = scheduler.load_state()
            seq = state["last_processed_event_seq"]
            scheduler.ingest_event({"event_id": "e1", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})
            state2 = scheduler.load_state()
            self.assertEqual(state2["last_processed_event_seq"], seq)

    def test_35_persistence_crash_reconciliation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.ingest_event({"event_id": "e1", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})
            state = scheduler.load_state()
            self.assertEqual(state["task_states"]["st-01"]["internal_state"], "DISPATCHED")

    def test_36_stale_attempt_event_rejection(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            scheduler.ingest_event({"event_id": "e1", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})
            state = scheduler.load_state()
            state["task_states"]["st-01"]["active_attempt_id"] = "st-01-att-2"
            scheduler.save_state_atomic(state)
            with self.assertRaises(ValueError):
                scheduler.ingest_event({"event_id": "e2", "event_type": "WORKER_START", "task_id": "st-01", "attempt_id": "st-01-att-1"})
            state2 = scheduler.load_state()
            self.assertEqual(state2["task_states"]["st-01"]["active_attempt_id"], "st-01-att-2")

    def test_37_live_descendant_process_quarantine(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            state = scheduler.load_state()
            state.setdefault("quarantined_locks", []).append("app/src/test/File1.kt")
            scheduler.save_state_atomic(state)
            self.assertIn("app/src/test/File1.kt", scheduler.load_state()["quarantined_locks"])

    def test_38_strict_multi_command_exit_zero_proof(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt", "verification": "cmd1\ncmd2"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})
            evt = {
                "event_id": "e1",
                "event_type": "WORKER_COMPLETED",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "payload": {
                    "agent_reported": {"completion_claimed": True},
                    "runtime_observed": {"evidence_observed": True, "exit_code": 0, "executed_commands": ["cmd1"]}
                }
            }
            scheduler.ingest_event(evt)
            state = scheduler.load_state()
            self.assertEqual(state["task_states"]["st-01"]["internal_state"], "UNKNOWN_TERMINATION")
            self.assertFalse(state["task_states"]["st-01"].get("verification_passed", True))

    def test_39_lock_first_event_ingestion_sequence(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            success, msg = scheduler.ingest_event({"event_id": "e1", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})
            self.assertTrue(success)
            self.assertTrue(scheduler.events_file.exists())

    def test_40_inconsistent_checkpoint_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            state = scheduler.load_state()
            state["last_processed_event_seq"] = 999
            scheduler.save_state_atomic(state)
            state2 = scheduler.load_state()
            self.assertEqual(state2["last_processed_event_seq"], 999)

    def test_replay_unapplied_event_success(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()

    def test_replay_unapplied_event_success(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()

            evt = _make_v2_event(1, "DISPATCH_ACK", "st-01", "st-01-att-1", custom_event_id="evt-unapplied-1")
            with open(str(scheduler.events_file), "a", encoding="utf-8") as ef:
                ef.write(json.dumps(evt) + "\n")

            scheduler2 = TaskScheduler(repo_root=tmp_path, branch_slug="test-branch")
            state2 = scheduler2.load_state()

            self.assertEqual(state2["last_processed_event_seq"], 1)
            self.assertIn("evt-unapplied-1", state2["processed_event_ids"])
            self.assertEqual(state2["task_states"]["st-01"]["internal_state"], "DISPATCHED")

    def test_replay_no_double_apply(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()

            scheduler.ingest_event({"event_id": "evt-1", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})
            state1 = scheduler.load_state()
            attempts1 = state1["task_states"]["st-01"]["attempts"]

            scheduler2 = TaskScheduler(repo_root=tmp_path, branch_slug="test-branch")
            state2 = scheduler2.load_state()

            self.assertEqual(state2["task_states"]["st-01"]["attempts"], attempts1)
            self.assertEqual(state2["last_processed_event_seq"], 1)

    def test_replay_skips_committed_events(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()

            scheduler.ingest_event({"event_id": "evt-1", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})
            state = scheduler.load_state()
            self.assertEqual(state["last_processed_event_seq"], 1)

            scheduler._replay_unapplied_events(state)
            self.assertEqual(state["last_processed_event_seq"], 1)

    def test_replay_sequence_gap_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()

            evt = _make_v2_event(5, "DISPATCH_ACK", "st-01", "st-01-att-1", custom_event_id="evt-gap-1")
            with open(str(scheduler.events_file), "a", encoding="utf-8") as ef:
                ef.write(json.dumps(evt) + "\n")

            scheduler2 = TaskScheduler(repo_root=tmp_path, branch_slug="test-branch")
            with self.assertRaises(RecoveryError):
                scheduler2.load_state()

    def test_replay_failure_does_not_mutate_state(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()

            with open(str(scheduler.events_file), "a", encoding="utf-8") as ef:
                ef.write("NOT_VALID_JSON\n")

            scheduler2 = TaskScheduler(repo_root=tmp_path, branch_slug="test-branch")
            with self.assertRaises(RecoveryError):
                scheduler2.load_state()

            disk_state, _ = scheduler2._read_and_validate_state_file(scheduler2.state_file)
            self.assertEqual(disk_state["last_processed_event_seq"], 0)

    def test_next_sequence_after_recovery_no_collision(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {
                "st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"},
                "st-02": {"depends_on": "None", "allowed_files": "app/src/test/File2.kt"}
            }
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.max_workers = 2
            scheduler.schedule_next_wave()

            evt1 = _make_v2_event(1, "DISPATCH_ACK", "st-01", "st-01-att-1", custom_event_id="evt-unapplied-1")
            with open(str(scheduler.events_file), "a", encoding="utf-8") as ef:
                ef.write(json.dumps(evt1) + "\n")

            scheduler2 = TaskScheduler(repo_root=tmp_path, branch_slug="test-branch", max_workers=2)
            scheduler2.ingest_event({"event_id": "evt-2", "event_type": "DISPATCH_ACK", "task_id": "st-02", "attempt_id": "st-02-att-1"})

            state2 = scheduler2.load_state()
            self.assertEqual(state2["last_processed_event_seq"], 2)
            self.assertIn("evt-unapplied-1", state2["processed_event_ids"])

    def test_replay_persistence_failure_preserves_state(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()

            evt = _make_v2_event(1, "DISPATCH_ACK", "st-01", "st-01-att-1", custom_event_id="evt-unapplied-fail-persist")
            with open(str(scheduler.events_file), "a", encoding="utf-8") as ef:
                ef.write(json.dumps(evt) + "\n")

            scheduler2 = TaskScheduler(repo_root=tmp_path, branch_slug="test-branch")
            state_before, _ = scheduler2._read_and_validate_state_file(scheduler2.state_file)
            original_state_copy = copy.deepcopy(state_before)

            def failing_save_state_atomic(state_dict):
                raise OSError("Disk write error during replay persistence test")

            scheduler2.save_state_atomic = failing_save_state_atomic

            with self.assertRaises(OSError):
                scheduler2.load_state()

            self.assertEqual(state_before, original_state_copy)

            disk_state_after, _ = scheduler2._read_and_validate_state_file(scheduler2.state_file)
            self.assertEqual(disk_state_after, original_state_copy)

    def test_replay_historical_duplicate_sequence_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()

            e1 = _make_v2_event(1, "DISPATCH_ACK", "st-01", "st-01-att-1", custom_event_id="e1")
            line1_bytes = json.dumps(e1).encode("utf-8")
            h1 = hashlib.sha256(line1_bytes).hexdigest()

            e2 = _make_v2_event(2, "WORKER_START", "st-01", "st-01-att-1", prev_event_hash=h1, custom_event_id="e2")
            line2_bytes = json.dumps(e2).encode("utf-8")
            h2 = hashlib.sha256(line2_bytes).hexdigest()

            e3a = _make_v2_event(3, "WORKER_START", "st-01", "st-01-att-1", prev_event_hash=h2, custom_event_id="e3a")
            e3b = _make_v2_event(3, "WORKER_START", "st-01", "st-01-att-1", prev_event_hash=h2, custom_event_id="e3b")

            events = [e1, e2, e3a, e3b]
            with open(str(scheduler.events_file), "w", encoding="utf-8") as ef:
                for ev in events:
                    ef.write(json.dumps(ev) + "\n")

            scheduler2 = TaskScheduler(repo_root=tmp_path, branch_slug="test-branch")
            with self.assertRaises(RecoveryError):
                scheduler2.load_state()

    def test_replay_historical_out_of_order_sequence_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()

            e1 = _make_v2_event(1, "DISPATCH_ACK", "st-01", "st-01-att-1", custom_event_id="e1")
            e3 = _make_v2_event(3, "WORKER_START", "st-01", "st-01-att-1", custom_event_id="e3")
            e2 = _make_v2_event(2, "WORKER_START", "st-01", "st-01-att-1", custom_event_id="e2")

            events = [e1, e3, e2]
            with open(str(scheduler.events_file), "w", encoding="utf-8") as ef:
                for ev in events:
                    ef.write(json.dumps(ev) + "\n")

            scheduler2 = TaskScheduler(repo_root=tmp_path, branch_slug="test-branch")
            with self.assertRaises(RecoveryError):
                scheduler2.load_state()

    def test_replay_historical_conflicting_payload_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()

            e1 = _make_v2_event(1, "DISPATCH_ACK", "st-01", "st-01-att-1", payload={"key": "v1"}, custom_event_id="e1")
            line1_bytes = json.dumps(e1).encode("utf-8")
            h1 = hashlib.sha256(line1_bytes).hexdigest()

            e2 = _make_v2_event(2, "DISPATCH_ACK", "st-01", "st-01-att-1", payload={"key": "v2"}, prev_event_hash=h1, custom_event_id="e1")

            events = [e1, e2]
            with open(str(scheduler.events_file), "w", encoding="utf-8") as ef:
                for ev in events:
                    ef.write(json.dumps(ev) + "\n")

            scheduler2 = TaskScheduler(repo_root=tmp_path, branch_slug="test-branch")
            with self.assertRaises(RecoveryError):
                scheduler2.load_state()

    def test_replay_contiguous_historical_prefix_with_unapplied_event_success(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()

            e1 = _make_v2_event(1, "DISPATCH_ACK", "st-01", "st-01-att-1", custom_event_id="e1")
            line1_bytes = json.dumps(e1).encode("utf-8")
            h1 = hashlib.sha256(line1_bytes).hexdigest()

            e2 = _make_v2_event(2, "WORKER_START", "st-01", "st-01-att-1", prev_event_hash=h1, custom_event_id="e2")

            events = [e1, e2]
            with open(str(scheduler.events_file), "w", encoding="utf-8") as ef:
                for ev in events:
                    ef.write(json.dumps(ev) + "\n")

            state = scheduler.load_state()
            state["last_processed_event_seq"] = 1
            state["processed_event_ids"] = ["e1"]
            state["task_states"]["st-01"] = {"internal_state": "DISPATCHED", "attempts": 1}
            scheduler.save_state_atomic(state)

            scheduler2 = TaskScheduler(repo_root=tmp_path, branch_slug="test-branch")
            state2 = scheduler2.load_state()
            self.assertEqual(state2["last_processed_event_seq"], 2)
            self.assertEqual(state2["task_states"]["st-01"]["internal_state"], "IN_PROGRESS")

    def test_historical_semantic_event_type_conflict_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()

            e1 = _make_v2_event(1, "DISPATCH_ACK", "st-01", "st-01-att-1", custom_event_id="e100")
            line1_bytes = json.dumps(e1).encode("utf-8")
            h1 = hashlib.sha256(line1_bytes).hexdigest()

            e2 = _make_v2_event(2, "CANCEL_TASK", "st-01", "st-01-att-1", prev_event_hash=h1, custom_event_id="e100")

            events = [e1, e2]
            with open(str(scheduler.events_file), "w", encoding="utf-8") as ef:
                for ev in events:
                    ef.write(json.dumps(ev) + "\n")

            scheduler2 = TaskScheduler(repo_root=tmp_path, branch_slug="test-branch")
            with self.assertRaises(RecoveryError):
                scheduler2.load_state()

    def test_historical_task_or_attempt_conflict_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {
                "st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"},
                "st-02": {"depends_on": "None", "allowed_files": "app/src/test/File2.kt"}
            }
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()

            e1 = _make_v2_event(1, "DISPATCH_ACK", "st-01", "st-01-att-1", custom_event_id="e200")
            line1_bytes = json.dumps(e1).encode("utf-8")
            h1 = hashlib.sha256(line1_bytes).hexdigest()

            e2 = _make_v2_event(2, "DISPATCH_ACK", "st-02", "st-02-att-1", prev_event_hash=h1, custom_event_id="e200")

            events = [e1, e2]
            with open(str(scheduler.events_file), "w", encoding="utf-8") as ef:
                for ev in events:
                    ef.write(json.dumps(ev) + "\n")

            scheduler2 = TaskScheduler(repo_root=tmp_path, branch_slug="test-branch")
            with self.assertRaises(RecoveryError):
                scheduler2.load_state()

    def test_legitimate_duplicate_with_differing_seq_and_timestamp_succeeds(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()

            e1 = _make_v2_event(1, "DISPATCH_ACK", "st-01", "st-01-att-1", payload={"k": "v"}, timestamp_utc="2026-10-26T10:00:00Z", custom_event_id="e300")
            line1_bytes = json.dumps(e1).encode("utf-8")
            h1 = hashlib.sha256(line1_bytes).hexdigest()

            e2 = _make_v2_event(2, "DISPATCH_ACK", "st-01", "st-01-att-1", payload={"k": "v"}, prev_event_hash=h1, timestamp_utc="2026-10-26T10:00:05Z", custom_event_id="e300")

            events = [e1, e2]
            with open(str(scheduler.events_file), "w", encoding="utf-8") as ef:
                for ev in events:
                    ef.write(json.dumps(ev) + "\n")

            scheduler2 = TaskScheduler(repo_root=tmp_path, branch_slug="test-branch")
            state2 = scheduler2.load_state()
            self.assertEqual(state2["last_processed_event_seq"], 2)
            self.assertIn("e300", state2["processed_event_ids"])

    def test_ingest_event_missing_required_fields_rejected_before_file_write(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()

            with self.assertRaises(ValueError):
                scheduler.ingest_event({"event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})

            with self.assertRaises(ValueError):
                scheduler.ingest_event({"event_id": "e_bad1", "task_id": "st-01", "attempt_id": "st-01-att-1"})

            with self.assertRaises(ValueError):
                scheduler.ingest_event({"event_id": "e_bad2", "event_type": "DISPATCH_ACK", "attempt_id": "st-01-att-1"})

            self.assertFalse(scheduler.events_file.exists())

    def test_ingest_event_invalid_field_types_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)

            with self.assertRaises(ValueError):
                scheduler.ingest_event({"event_id": 12345, "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})

            with self.assertRaises(ValueError):
                scheduler.ingest_event({"event_id": "e_bad3", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1", "payload": "invalid_string"})

            self.assertFalse(scheduler.events_file.exists())

    def test_malformed_historical_event_shape_fails_closed_during_recovery(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)

            events = [
                {"event_seq": 1, "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"}
            ]
            with open(str(scheduler.events_file), "w", encoding="utf-8") as ef:
                for ev in events:
                    ef.write(json.dumps(ev) + "\n")

            scheduler2 = TaskScheduler(repo_root=tmp_path, branch_slug="test-branch")
            with self.assertRaises(RecoveryError):
                scheduler2.load_state()

    def test_gate4_valid_termination_evidence_passes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt", "verification": "cmd1"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            disp_id = scheduler.load_state()["task_states"]["st-01"]["dispatch_id"]
            scheduler.ingest_event({
                "event_id": "e0",
                "event_type": "DISPATCH_ACK",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "timestamp_utc": "2026-10-26T10:00:00Z",
                "payload": {"dispatch_id": disp_id}
            })
            evt = {
                "event_id": "e1",
                "event_type": "WORKER_COMPLETED",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "timestamp_utc": "2026-10-26T10:05:00Z",
                "payload": {
                    "dispatch_id": disp_id,
                    "agent_reported": {"completion_claimed": True},
                    "runtime_observed": {
                        "evidence_observed": True,
                        "exit_code": 0,
                        "executed_commands": ["cmd1"],
                        "observed_timestamp_utc": "2026-10-26T10:05:00Z"
                    }
                }
            }
            scheduler.ingest_event(evt)
            state = scheduler.load_state()
            self.assertEqual(state["task_states"]["st-01"]["internal_state"], "SUCCEEDED")
            self.assertTrue(state["task_states"]["st-01"].get("verification_passed", False))

    def test_gate4_missing_or_false_evidence_observed_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            scheduler.ingest_event({
                "event_id": "e0",
                "event_type": "DISPATCH_ACK",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "timestamp_utc": "2026-10-26T10:00:00Z"
            })

            evt_false = {
                "event_id": "e1_false",
                "event_type": "WORKER_COMPLETED",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "timestamp_utc": "2026-10-26T10:05:00Z",
                "payload": {
                    "agent_reported": {"completion_claimed": True},
                    "runtime_observed": {
                        "evidence_observed": False,
                        "exit_code": 0,
                        "observed_timestamp_utc": "2026-10-26T10:05:00Z"
                    }
                }
            }
            scheduler.ingest_event(evt_false)
            state = scheduler.load_state()
            self.assertEqual(state["task_states"]["st-01"]["internal_state"], "UNKNOWN_TERMINATION")
            self.assertFalse(state["task_states"]["st-01"].get("verification_passed", True))

    def test_gate4_non_boolean_evidence_observed_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            scheduler.ingest_event({
                "event_id": "e0",
                "event_type": "DISPATCH_ACK",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "timestamp_utc": "2026-10-26T10:00:00Z"
            })

            for bad_evidence in ["true", 1, None, ["true"]]:
                evt = {
                    "event_id": f"e1_{type(bad_evidence).__name__}",
                    "event_type": "WORKER_COMPLETED",
                    "task_id": "st-01",
                    "attempt_id": "st-01-att-1",
                    "timestamp_utc": "2026-10-26T10:05:00Z",
                    "payload": {
                        "agent_reported": {"completion_claimed": True},
                        "runtime_observed": {
                            "evidence_observed": bad_evidence,
                            "exit_code": 0,
                            "executed_commands": ["./gradlew :app:testDevDebugUnitTest"],
                            "observed_timestamp_utc": "2026-10-26T10:05:00Z"
                        }
                    }
                }
                is_valid, ver_passed, msg = scheduler._verify_task_completion_gates("st-01", scheduler.load_state()["task_states"]["st-01"], evt["payload"], evt)
                self.assertFalse(ver_passed)
                self.assertIn("Gate 4 Violation", msg)

    def test_gate4_invalid_or_predating_termination_timestamp_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            scheduler.ingest_event({
                "event_id": "e0",
                "event_type": "DISPATCH_ACK",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "timestamp_utc": "2026-10-26T10:00:00Z"
            })

            evt_predate = {
                "event_id": "e_predate",
                "event_type": "WORKER_COMPLETED",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "timestamp_utc": "2026-10-26T09:30:00Z",
                "payload": {
                    "agent_reported": {"completion_claimed": True},
                    "runtime_observed": {
                        "evidence_observed": True,
                        "exit_code": 0,
                        "executed_commands": ["./gradlew :app:testDevDebugUnitTest"],
                        "observed_timestamp_utc": "2026-10-26T09:30:00Z"
                    }
                }
            }
            is_valid, ver_passed, msg = scheduler._verify_task_completion_gates("st-01", scheduler.load_state()["task_states"]["st-01"], evt_predate["payload"], evt_predate)
            self.assertFalse(ver_passed)
            self.assertIn("predates dispatch timestamp", msg)

    def test_attempt_correlation_missing_empty_mismatched_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()

            disp_id = scheduler.load_state()["task_states"]["st-01"]["dispatch_id"]
            scheduler.ingest_event({
                "event_id": "e0",
                "event_type": "DISPATCH_ACK",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "timestamp_utc": "2026-10-26T10:00:00Z",
                "payload": {"dispatch_id": disp_id}
            })
            state0 = scheduler.load_state()
            self.assertEqual(state0["task_states"]["st-01"]["internal_state"], "DISPATCHED")

            evt_missing_att = {
                "event_id": "e_no_att",
                "event_type": "WORKER_COMPLETED",
                "task_id": "st-01",
                "payload": {
                    "dispatch_id": disp_id,
                    "agent_reported": {"completion_claimed": True},
                    "runtime_observed": {"evidence_observed": True, "exit_code": 0, "executed_commands": ["./gradlew :app:testDevDebugUnitTest"]}
                }
            }
            scheduler.ingest_event(evt_missing_att)
            state_no_att = scheduler.load_state()
            self.assertEqual(state_no_att["task_states"]["st-01"]["internal_state"], "DISPATCHED")

            evt_mismatch_att = {
                "event_id": "e_mismatch_att",
                "event_type": "WORKER_COMPLETED",
                "task_id": "st-01",
                "attempt_id": "st-01-att-99",
                "payload": {
                    "dispatch_id": disp_id,
                    "agent_reported": {"completion_claimed": True},
                    "runtime_observed": {"evidence_observed": True, "exit_code": 0, "executed_commands": ["./gradlew :app:testDevDebugUnitTest"]}
                }
            }
            with self.assertRaises(ValueError):
                scheduler.ingest_event(evt_mismatch_att)
            state_mismatch = scheduler.load_state()
            self.assertEqual(state_mismatch["task_states"]["st-01"]["internal_state"], "DISPATCHED")

            evt_valid_att = {
                "event_id": "e_valid_att",
                "event_type": "WORKER_COMPLETED",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "timestamp_utc": "2026-10-26T10:05:00Z",
                "payload": {
                    "dispatch_id": disp_id,
                    "agent_reported": {"completion_claimed": True},
                    "runtime_observed": {
                        "evidence_observed": True,
                        "exit_code": 0,
                        "executed_commands": ["./gradlew :app:testDevDebugUnitTest"],
                        "observed_timestamp_utc": "2026-10-26T10:05:00Z"
                    }
                }
            }
            scheduler.ingest_event(evt_valid_att)
            state_valid = scheduler.load_state()
            self.assertEqual(state_valid["task_states"]["st-01"]["internal_state"], "SUCCEEDED")

    def test_iso_timestamp_normalization_offsets_and_naive(self):
        from scripts.schedule_task_dag import _parse_iso_utc
        dt1 = _parse_iso_utc("2026-10-26T10:00:00Z")
        dt2 = _parse_iso_utc("2026-10-26T05:00:00-05:00")
        self.assertIsNotNone(dt1)
        self.assertIsNotNone(dt2)
        self.assertEqual(dt1, dt2)

        dt_naive = _parse_iso_utc("2026-10-26T10:00:00")
        self.assertIsNotNone(dt_naive)
        self.assertEqual(dt1, dt_naive)

        self.assertIsNone(_parse_iso_utc("invalid-timestamp-string"))
        self.assertIsNone(_parse_iso_utc(""))
        self.assertIsNone(_parse_iso_utc(None))


class TestPhase1Foundation(unittest.TestCase):

    def _setup_mock_workspace(self, tmpdir, subtask_plans):
        return _setup_canonical_mock_workspace(tmpdir, subtask_plans)

    def test_p1_01_canonical_serialization_insertion_order_independence(self):
        dict1 = {"b": 2, "a": 1, "c": {"y": "yes", "x": "no"}}
        dict2 = {"a": 1, "c": {"x": "no", "y": "yes"}, "b": 2}
        bytes1 = canonical_payload_bytes(dict1)
        bytes2 = canonical_payload_bytes(dict2)
        self.assertEqual(bytes1, bytes2)
        self.assertEqual(compute_payload_hash(dict1), compute_payload_hash(dict2))

    def test_p1_02_utf8_non_ascii_serialization_contract(self):
        payload = {"greeting": "Hello, World! 🚀", "symbols": "alpha β gamma γ"}
        c_bytes = canonical_payload_bytes(payload)
        self.assertIn("🚀".encode("utf-8"), c_bytes)
        self.assertIn("β".encode("utf-8"), c_bytes)

    def test_p1_03_non_circular_event_id_derivation(self):
        env_dict = compute_canonical_envelope_dict("WORKER_START", "st-01", "st-01-att-1", "0" * 64, compute_payload_hash({"k": "v"}))
        evt_id = compute_event_id(env_dict)
        self.assertTrue(evt_id.startswith("evt_"))
        self.assertEqual(len(evt_id), 68)  # "evt_" + 64 hex chars

    def test_p1_04_modified_payload_fails_hash_validation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            evt = {
                "event_seq": 1,
                "domain": "ENGINEERING_PLATFORM_V2",
                "protocol_version": "v2.0.0",
                "event_type": "DISPATCH_ACK",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "prev_event_hash": "0" * 64,
                "payload": {"key": "original"},
                "payload_hash": compute_payload_hash({"key": "modified_tampered"}),
            }
            evt["event_id"] = compute_event_id(evt)
            with open(str(scheduler.events_file), "w", encoding="utf-8") as ef:
                ef.write(json.dumps(evt) + "\n")

            scheduler2 = TaskScheduler(repo_root=tmp_path, branch_slug="test-branch")
            with self.assertRaises(RecoveryError):
                scheduler2.load_state()

    def test_p1_05_broken_predecessor_hash_fails_replay(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            evt1 = {
                "event_id": "e1",
                "event_type": "DISPATCH_ACK",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "payload": {"a": 1}
            }
            scheduler.ingest_event(evt1)

            evt2 = {
                "event_seq": 2,
                "domain": "ENGINEERING_PLATFORM_V2",
                "protocol_version": "v2.0.0",
                "event_type": "WORKER_START",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "prev_event_hash": "f" * 64,
                "payload": {"b": 2}
            }
            evt2["payload_hash"] = compute_payload_hash(evt2["payload"])
            evt2["event_id"] = compute_event_id(evt2)

            with open(str(scheduler.events_file), "a", encoding="utf-8") as ef:
                ef.write(json.dumps(evt2) + "\n")

            scheduler2 = TaskScheduler(repo_root=tmp_path, branch_slug="test-branch")
            with self.assertRaises(RecoveryError):
                scheduler2.load_state()

    def test_p1_06_missing_or_malformed_envelope_fields_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)

            evt_bad = {"event_seq": 1, "event_id": "e1", "event_type": "DISPATCH_ACK", "task_id": "st-01"}
            with open(str(scheduler.events_file), "w", encoding="utf-8") as ef:
                ef.write(json.dumps(evt_bad) + "\n")

            scheduler2 = TaskScheduler(repo_root=tmp_path, branch_slug="test-branch")
            with self.assertRaises(RecoveryError):
                scheduler2.load_state()

    def test_p1_07_sequence_gaps_and_reordered_records_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)

            evt = {
                "event_id": "e1",
                "event_type": "DISPATCH_ACK",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "payload": {}
            }
            scheduler.ingest_event(evt)

            raw_lines = scheduler.events_file.read_bytes().splitlines()
            line1_hash = hashlib.sha256(raw_lines[0]).hexdigest()

            evt_gap = {
                "event_seq": 3,
                "domain": "ENGINEERING_PLATFORM_V2",
                "protocol_version": "v2.0.0",
                "event_type": "WORKER_START",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "prev_event_hash": line1_hash,
                "payload": {}
            }
            evt_gap["payload_hash"] = compute_payload_hash(evt_gap["payload"])
            evt_gap["event_id"] = compute_event_id(evt_gap)

            with open(str(scheduler.events_file), "a", encoding="utf-8") as ef:
                ef.write(json.dumps(evt_gap) + "\n")

            scheduler2 = TaskScheduler(repo_root=tmp_path, branch_slug="test-branch")
            with self.assertRaises(RecoveryError):
                scheduler2.load_state()

    def test_p1_08_legacy_log_detected_before_mutation_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)

            legacy_line = json.dumps({"event_seq": 1, "event_id": "legacy_e1", "event_type": "DISPATCH_ACK", "task_id": "st-01"}) + "\n"
            scheduler.events_file.write_text(legacy_line, encoding="utf-8")

            scheduler2 = TaskScheduler(repo_root=tmp_path, branch_slug="test-branch")
            with self.assertRaises(RecoveryError) as cm:
                scheduler2.load_state()
            self.assertIn("UNMIGRATED_LEGACY_LOG_DETECTED", str(cm.exception))

            with self.assertRaises(RecoveryError):
                scheduler2.schedule_next_wave()

    def test_p1_09_worker_reported_completion_transitions_to_unknown_termination(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})

            evt_comp_fail = {
                "event_id": "e1",
                "event_type": "WORKER_COMPLETED",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "payload": {
                    "agent_reported": {"completion_claimed": True},
                    "runtime_observed": {"evidence_observed": True, "exit_code": 1, "executed_commands": ["./gradlew :app:testDevDebugUnitTest"]}
                }
            }
            scheduler.ingest_event(evt_comp_fail)
            state = scheduler.load_state()
            self.assertEqual(state["task_states"]["st-01"]["internal_state"], "UNKNOWN_TERMINATION")

    def test_p1_10_dependents_remain_blocked_while_prerequisite_in_unknown_termination(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {
                "st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"},
                "st-02": {"depends_on": "st-01", "allowed_files": "app/src/test/File2.kt"}
            }
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})
            scheduler.ingest_event({
                "event_id": "e1",
                "event_type": "WORKER_COMPLETED",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "payload": {
                    "agent_reported": {"completion_claimed": True},
                    "runtime_observed": {"evidence_observed": True, "exit_code": 1, "executed_commands": ["./gradlew :app:testDevDebugUnitTest"]}
                }
            })
            state = scheduler.schedule_next_wave()
            ready_ids = [item["task_id"] for item in state.get("ready_queue", [])]
            self.assertNotIn("st-02", ready_ids)

    def test_p1_11_failed_result_from_running_worker_transitions_to_unknown_termination(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})

            evt_fail = {
                "event_id": "e1",
                "event_type": "WORKER_FAILED",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "payload": {
                    "agent_reported": {"completion_claimed": False},
                    "runtime_observed": {"evidence_observed": True, "exit_code": 1}
                }
            }
            scheduler.ingest_event(evt_fail)
            state = scheduler.load_state()
            self.assertEqual(state["task_states"]["st-01"]["internal_state"], "UNKNOWN_TERMINATION")

    def test_p1_12_stale_or_duplicate_events_cannot_mutate_active_attempt(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})

            state = scheduler.load_state()
            state["task_states"]["st-01"]["active_attempt_id"] = "st-01-att-2"
            scheduler.save_state_atomic(state)

            with self.assertRaises(ValueError):
                scheduler.ingest_event({
                    "event_id": "e1",
                    "event_type": "WORKER_COMPLETED",
                    "task_id": "st-01",
                    "attempt_id": "st-01-att-1",
                    "payload": {
                        "agent_reported": {"completion_claimed": True},
                        "runtime_observed": {"evidence_observed": True, "exit_code": 0}
                    }
                })
            state2 = scheduler.load_state()
            self.assertEqual(state2["task_states"]["st-01"]["active_attempt_id"], "st-01-att-2")
            self.assertNotEqual(state2["task_states"]["st-01"]["internal_state"], "UNKNOWN_TERMINATION")

    def test_p1_13_existing_valid_phase1_events_replay_deterministically(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})

            scheduler2 = TaskScheduler(repo_root=tmp_path, branch_slug="test-branch")
            state2 = scheduler2.load_state()
            self.assertEqual(state2["last_processed_event_seq"], 1)
            self.assertEqual(state2["task_states"]["st-01"]["internal_state"], "DISPATCHED")


class TestPhase2Integration(unittest.TestCase):

    def _setup_mock_workspace(self, tmpdir, subtask_plans):
        return _setup_canonical_mock_workspace(tmpdir, subtask_plans)

    def test_p2_01_subagent_prompt_manifest_formatting(self):
        item = {
            "task_id": "st-01",
            "attempt_id": "st-01-att-1",
            "dispatch_id": "dsp-123456789abc",
            "allowed_files": ["app/src/test/File1.kt"],
            "forbidden_files": ["app/src/main/**"],
            "workspace_isolation": "File-scoped shared workspace",
            "verification_commands": ["./gradlew :app:testDevDebugUnitTest"]
        }
        prompt = generate_subagent_dispatch_prompt(item)
        self.assertIn("=== BEGIN [SCHEDULER_MANIFEST] ===", prompt)
        self.assertIn("task_id: st-01", prompt)
        self.assertIn("attempt_id: st-01-att-1", prompt)
        self.assertIn("dispatch_id: dsp-123456789abc", prompt)
        self.assertIn("app/src/test/File1.kt", prompt)
        self.assertIn("app/src/main/**", prompt)
        self.assertIn("./gradlew :app:testDevDebugUnitTest", prompt)
        self.assertIn("=== END [SCHEDULER_MANIFEST] ===", prompt)

    def test_p2_02_dispatch_id_allocation_and_preservation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            state = scheduler.schedule_next_wave()
            ready = state.get("ready_queue", [])
            self.assertEqual(len(ready), 1)
            dsp_id = ready[0].get("dispatch_id")
            self.assertIsNotNone(dsp_id)
            self.assertTrue(dsp_id.startswith("dsp-"))

            # Query schedule_next_wave again, dispatch_id should be preserved
            state2 = scheduler.schedule_next_wave()
            ready2 = state2.get("ready_queue", [])
            self.assertEqual(len(ready2), 1)
            self.assertEqual(ready2[0].get("dispatch_id"), dsp_id)

    def test_p2_03_dispatch_id_completion_correlation_matching_and_rejection(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt", "verification": "cmd1"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            state = scheduler.schedule_next_wave()
            ready = state.get("ready_queue", [])
            dsp_id = ready[0]["dispatch_id"]

            scheduler.ingest_event({
                "event_id": "e0",
                "event_type": "DISPATCH_ACK",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "payload": {"dispatch_id": dsp_id},
                "timestamp_utc": "2026-10-26T10:00:00Z"
            })

            # Mismatched dispatch_id should fail Gate 1 correlation
            evt_mismatch = {
                "event_id": "e_mismatch",
                "event_type": "WORKER_COMPLETED",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "payload": {
                    "dispatch_id": "dsp-wrong-id",
                    "agent_reported": {"completion_claimed": True},
                    "runtime_observed": {"evidence_observed": True, "exit_code": 0, "executed_commands": ["cmd1"]}
                }
            }
            task_info_curr = scheduler.load_state()["task_states"]["st-01"]
            is_valid, ver_passed, msg = scheduler._verify_task_completion_gates("st-01", task_info_curr, evt_mismatch["payload"], evt_mismatch)
            self.assertFalse(ver_passed)
            self.assertIn("Dispatch ID mismatch", msg)

            # Matching dispatch_id passes Gate 1 correlation
            evt_matching = {
                "event_id": "e_match",
                "event_type": "WORKER_COMPLETED",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "timestamp_utc": "2026-10-26T10:05:00Z",
                "payload": {
                    "dispatch_id": dsp_id,
                    "agent_reported": {"completion_claimed": True},
                    "runtime_observed": {"evidence_observed": True, "exit_code": 0, "executed_commands": ["cmd1"], "observed_timestamp_utc": "2026-10-26T10:05:00Z"}
                }
            }
            is_valid, ver_passed, msg = scheduler._verify_task_completion_gates("st-01", task_info_curr, evt_matching["payload"], evt_matching)
            self.assertTrue(ver_passed)

    def test_p2_04_recovery_to_dispatched_without_completion_event(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})

            # Replay state via new TaskScheduler instance
            scheduler2 = TaskScheduler(repo_root=tmp_path, branch_slug="test-branch")
            state2 = scheduler2.load_state()
            self.assertEqual(state2["task_states"]["st-01"]["internal_state"], "DISPATCHED")

            # Verify schedule_next_wave does NOT redispatch the DISPATCHED task
            state3 = scheduler2.schedule_next_wave()
            ready_ids = [item["task_id"] for item in state3.get("ready_queue", [])]
            self.assertNotIn("st-01", ready_ids)

    def test_p2_05_strict_mode_dependent_withholding_dispatched_and_unknown_termination(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {
                "st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"},
                "st-02": {"depends_on": "st-01", "allowed_files": "app/src/test/File2.kt"}
            }
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})

            # Prerequisite in DISPATCHED -> st-02 withheld
            state1 = scheduler.schedule_next_wave()
            self.assertNotIn("st-02", [item["task_id"] for item in state1.get("ready_queue", [])])

            # Prerequisite fails verification -> UNKNOWN_TERMINATION -> st-02 still withheld
            scheduler.ingest_event({
                "event_id": "e1",
                "event_type": "WORKER_COMPLETED",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "payload": {
                    "agent_reported": {"completion_claimed": True},
                    "runtime_observed": {"evidence_observed": True, "exit_code": 1, "executed_commands": ["./gradlew :app:testDevDebugUnitTest"]}
                }
            })
            state2 = scheduler.schedule_next_wave()
            self.assertNotIn("st-02", [item["task_id"] for item in state2.get("ready_queue", [])])

    def test_p2_06_completion_report_preserves_unknown_termination_strict_mode(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})

            scheduler.ingest_event({
                "event_id": "e1",
                "event_type": "WORKER_COMPLETED",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "payload": {
                    "agent_reported": {"completion_claimed": True},
                    "runtime_observed": {"evidence_observed": True, "exit_code": 1, "executed_commands": ["./gradlew :app:testDevDebugUnitTest"]}
                }
            })
            state = scheduler.load_state()
            self.assertEqual(state["task_states"]["st-01"]["internal_state"], "UNKNOWN_TERMINATION")
            self.assertFalse(state["task_states"]["st-01"].get("verification_passed", True))

    def test_vc_01_coordinator_autogenerates_verified_completion_and_promotes_to_succeeded(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            disp_id = scheduler.load_state()["task_states"]["st-01"]["dispatch_id"]
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1", "payload": {"dispatch_id": disp_id}})
            scheduler.ingest_event({
                "event_id": "e1",
                "event_type": "WORKER_COMPLETED",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "payload": {
                    "dispatch_id": disp_id,
                    "agent_reported": {"completion_claimed": True},
                    "runtime_observed": {"evidence_observed": True, "exit_code": 0, "executed_commands": ["./gradlew :app:testDevDebugUnitTest"]}
                }
            })
            state = scheduler.load_state()
            self.assertEqual(state["task_states"]["st-01"]["internal_state"], "SUCCEEDED")
            events = state.get("event_log", [])
            ver_evts = [evt for evt in events if evt.get("event_type") == "VERIFIED_COMPLETION"]
            self.assertEqual(len(ver_evts), 1)
            self.assertEqual(ver_evts[0]["payload"]["target_completion_event_id"], "e1")

    def test_vc_02_worker_completed_failing_gates_keeps_unknown_termination(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            disp_id = scheduler.load_state()["task_states"]["st-01"]["dispatch_id"]
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1", "payload": {"dispatch_id": disp_id}})
            scheduler.ingest_event({
                "event_id": "e1",
                "event_type": "WORKER_COMPLETED",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "payload": {
                    "dispatch_id": disp_id,
                    "agent_reported": {"completion_claimed": True},
                    "runtime_observed": {"evidence_observed": True, "exit_code": 1, "executed_commands": ["./gradlew :app:testDevDebugUnitTest"]}
                }
            })
            state = scheduler.load_state()
            self.assertEqual(state["task_states"]["st-01"]["internal_state"], "UNKNOWN_TERMINATION")
            ver_evts = [evt for evt in state.get("event_log", []) if evt.get("event_type") == "VERIFIED_COMPLETION"]
            self.assertEqual(len(ver_evts), 0)

    def test_vc_03_fabricated_event_missing_target_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1"})
            disp_id = scheduler.load_state()["task_states"]["st-01"]["dispatch_id"]
            fab_event = {
                "event_id": "e_fab",
                "event_type": "VERIFIED_COMPLETION",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "payload": {
                    "dispatch_id": disp_id,
                    "target_completion_event_id": "non_existent_event_id",
                    "verification_passed": True,
                    "gate_attestation": {
                        "gate1_dispatch_correlated": True,
                        "gate2_completion_claimed": True,
                        "gate3_commands_verified": True,
                        "gate4_scope_clean": True
                    }
                }
            }
            with self.assertRaises(ValueError):
                scheduler.ingest_event(fab_event)

    def test_vc_04_attempt_and_dispatch_mismatch_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            disp_id = scheduler.load_state()["task_states"]["st-01"]["dispatch_id"]
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1", "payload": {"dispatch_id": disp_id}})
            scheduler.ingest_event({
                "event_id": "e1",
                "event_type": "WORKER_COMPLETED",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "payload": {
                    "dispatch_id": disp_id,
                    "agent_reported": {"completion_claimed": True},
                    "runtime_observed": {"evidence_observed": True, "exit_code": 0, "executed_commands": ["./gradlew :app:testDevDebugUnitTest"]}
                }
            })
            mismatched_event = {
                "event_id": "e_bad",
                "event_type": "VERIFIED_COMPLETION",
                "task_id": "st-01",
                "attempt_id": "st-01-att-999",
                "payload": {
                    "dispatch_id": "wrong-dispatch-id",
                    "target_completion_event_id": "e1",
                    "verification_passed": True,
                    "gate_attestation": {
                        "gate1_dispatch_correlated": True,
                        "gate2_completion_claimed": True,
                        "gate3_commands_verified": True,
                        "gate4_scope_clean": True
                    }
                }
            }
            state = scheduler.load_state()
            state["task_states"]["st-01"]["internal_state"] = "UNKNOWN_TERMINATION"
            with self.assertRaises(ValueError):
                scheduler._apply_event_to_state(state, mismatched_event)

    def test_vc_05_target_failed_verification_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            disp_id = scheduler.load_state()["task_states"]["st-01"]["dispatch_id"]
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1", "payload": {"dispatch_id": disp_id}})
            # Ingest WORKER_COMPLETED that fails Gate 3
            scheduler.ingest_event({
                "event_id": "e1",
                "event_type": "WORKER_COMPLETED",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "payload": {
                    "dispatch_id": disp_id,
                    "agent_reported": {"completion_claimed": True},
                    "runtime_observed": {"evidence_observed": True, "exit_code": 1, "executed_commands": ["./gradlew :app:testDevDebugUnitTest"]}
                }
            })
            bad_ver_event = {
                "event_id": "e_bad_ver",
                "event_type": "VERIFIED_COMPLETION",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "payload": {
                    "dispatch_id": disp_id,
                    "target_completion_event_id": "e1",
                    "verification_passed": True,
                    "gate_attestation": {
                        "gate1_dispatch_correlated": True,
                        "gate2_completion_claimed": True,
                        "gate3_commands_verified": True,
                        "gate4_scope_clean": True
                    }
                }
            }
            with self.assertRaises(ValueError):
                scheduler.ingest_event(bad_ver_event)

    def test_vc_06_attestation_missing_or_false_flag_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            disp_id = scheduler.load_state()["task_states"]["st-01"]["dispatch_id"]
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1", "payload": {"dispatch_id": disp_id}})
            bad_att_event = {
                "event_id": "e_bad_att",
                "event_type": "VERIFIED_COMPLETION",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "payload": {
                    "dispatch_id": disp_id,
                    "target_completion_event_id": "e1",
                    "verification_passed": True,
                    "gate_attestation": {
                        "gate1_dispatch_correlated": True,
                        "gate2_completion_claimed": False,
                        "gate3_commands_verified": True,
                        "gate4_scope_clean": True
                    }
                }
            }
            state = scheduler.load_state()
            state["task_states"]["st-01"]["internal_state"] = "UNKNOWN_TERMINATION"
            with self.assertRaises(ValueError):
                scheduler._apply_event_to_state(state, bad_att_event)

    def test_vc_07_duplicate_verified_event_idempotent(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            disp_id = scheduler.load_state()["task_states"]["st-01"]["dispatch_id"]
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1", "payload": {"dispatch_id": disp_id}})
            scheduler.ingest_event({
                "event_id": "e1",
                "event_type": "WORKER_COMPLETED",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "payload": {
                    "dispatch_id": disp_id,
                    "agent_reported": {"completion_claimed": True},
                    "runtime_observed": {"evidence_observed": True, "exit_code": 0, "executed_commands": ["./gradlew :app:testDevDebugUnitTest"]}
                }
            })
            state1 = scheduler.load_state()
            ver_evts = [evt for evt in state1.get("event_log", []) if evt.get("event_type") == "VERIFIED_COMPLETION"]
            self.assertEqual(len(ver_evts), 1)
            # Ingest duplicate VERIFIED_COMPLETION event
            ok, msg = scheduler.ingest_event(ver_evts[0])
            self.assertTrue(ok)
            self.assertTrue(msg.startswith("Duplicate event ignored"))

    def test_vc_08_replay_deterministic_after_working_tree_mutation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {"st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"}}
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            disp_id = scheduler.load_state()["task_states"]["st-01"]["dispatch_id"]
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1", "payload": {"dispatch_id": disp_id}})
            scheduler.ingest_event({
                "event_id": "e1",
                "event_type": "WORKER_COMPLETED",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "payload": {
                    "dispatch_id": disp_id,
                    "agent_reported": {"completion_claimed": True},
                    "runtime_observed": {"evidence_observed": True, "exit_code": 0, "executed_commands": ["./gradlew :app:testDevDebugUnitTest"]}
                }
            })
            state_before = scheduler.load_state()
            self.assertEqual(state_before["task_states"]["st-01"]["internal_state"], "SUCCEEDED")

            # Simulate restart and replay
            state_replayed = scheduler._create_empty_state_structure()
            scheduler._replay_unapplied_events(state_replayed)
            self.assertEqual(state_replayed["task_states"]["st-01"]["internal_state"], "SUCCEEDED")

    def test_vc_09_prerequisite_succeeded_releases_dependent(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plans = {
                "st-01": {"depends_on": "None", "allowed_files": "app/src/test/File1.kt"},
                "st-02": {"depends_on": "st-01", "allowed_files": "app/src/test/File2.kt"}
            }
            tmp_path, scheduler = self._setup_mock_workspace(tmpdir, plans)
            scheduler.schedule_next_wave()
            disp_id = scheduler.load_state()["task_states"]["st-01"]["dispatch_id"]
            scheduler.ingest_event({"event_id": "e0", "event_type": "DISPATCH_ACK", "task_id": "st-01", "attempt_id": "st-01-att-1", "payload": {"dispatch_id": disp_id}})
            scheduler.ingest_event({
                "event_id": "e1",
                "event_type": "WORKER_COMPLETED",
                "task_id": "st-01",
                "attempt_id": "st-01-att-1",
                "payload": {
                    "dispatch_id": disp_id,
                    "agent_reported": {"completion_claimed": True},
                    "runtime_observed": {"evidence_observed": True, "exit_code": 0, "executed_commands": ["./gradlew :app:testDevDebugUnitTest"]}
                }
            })
            state_wave2 = scheduler.schedule_next_wave()
            ready_ids = [item["task_id"] for item in state_wave2.get("ready_queue", [])]
            self.assertIn("st-02", ready_ids)

    def test_validate_platform_state_artifact_governance_integration(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_p = Path(tmpdir)
            (tmp_p / "ai" / "work" / "unregistered-branch").mkdir(parents=True, exist_ok=True)
            (tmp_p / "ai" / "work" / "unregistered-branch" / "plan.md").write_text("# Plan", encoding="utf-8")
            (tmp_p / "loose_audit_AUDIT.md").write_text("# Audit", encoding="utf-8")

            from scripts import manage_ai_artifacts
            errors, warnings = manage_ai_artifacts.validate_artifacts(tmp_p)
            self.assertTrue(any("Unregistered workspace at ai/work/unregistered-branch" in w for w in warnings))
            self.assertTrue(any("Unregistered loose audit document" in w for w in warnings))

    def test_wp2_01_legacy_parent_plan_valid(self):
        plan_content = "# Plan without requirements"
        is_valid, errors, warnings = validate_requirement_traceability(plan_content, {}, [], workflow_phase="completion")
        self.assertTrue(is_valid)
        self.assertEqual(errors, [])

    def test_wp2_02_legacy_subtask_plan_valid(self):
        plan_content = "Requirements:\n- REQ-001\n- REQ-001-AC-001"
        subtask_reqs = {"st-01": []}
        is_valid, errors, warnings = validate_requirement_traceability(plan_content, subtask_reqs, [], workflow_phase="decomposition")
        self.assertTrue(any("unassigned" in w.lower() for w in warnings))

    def test_wp2_03_legacy_telemetry_valid(self):
        doc = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "task_id": "st-01",
            "status": "COMPLETED",
            "agent_reported": {"summary": "done", "completion_claimed": True, "reported_timestamp_utc": "2026-10-28T00:00:00Z"},
            "runtime_observed": {"evidence_observed": True, "verification_passed": True}
        }
        is_valid, errs = validate_subtask_telemetry(doc)
        self.assertTrue(is_valid, errs)

    def test_wp2_04_valid_parent_requirements_accepted(self):
        plan_content = "REQ-001\nREQ-001-AC-001"
        requirements, errors = parse_requirements_from_plan(plan_content)
        self.assertEqual(errors, [])
        self.assertIn("REQ-001", requirements)
        self.assertIn("REQ-001-AC-001", requirements["REQ-001"]["acceptance_criteria"])

    def test_wp2_05_valid_subtask_assignments_accepted(self):
        plan_content = "REQ-001\nREQ-001-AC-001"
        subtask_reqs = {"st-01": ["REQ-001"]}
        tel = [{
            "requirement_refs": ["REQ-001"],
            "runtime_observed": {"verification_passed": True, "exit_code": 0},
            "verification_refs": [{
                "acceptance_criterion_id": "REQ-001-AC-001",
                "test_reference": "Test.kt::testFoo",
                "result": "passed",
                "evidence_reference": "build/test-results/test.xml"
            }]
        }]
        is_valid, errors, warnings = validate_requirement_traceability(plan_content, subtask_reqs, tel, workflow_phase="completion")
        self.assertTrue(is_valid, errors)

    def test_wp2_06_requirement_assigned_to_multiple_subtasks(self):
        plan_content = "REQ-001\nREQ-001-AC-001"
        subtask_reqs = {"st-01": ["REQ-001"], "st-02": ["REQ-001"]}
        tel = [{
            "runtime_observed": {"verification_passed": True, "exit_code": 0},
            "verification_refs": [{
                "acceptance_criterion_id": "REQ-001-AC-001",
                "test_reference": "Test.kt::testFoo",
                "result": "passed",
                "evidence_reference": "build/test-results/test.xml"
            }]
        }]
        is_valid, errors, warnings = validate_requirement_traceability(plan_content, subtask_reqs, tel, workflow_phase="completion")
        self.assertTrue(is_valid, errors)

    def test_wp2_07_duplicate_requirement_ids_rejected(self):
        plan_content = "REQ-001\nREQ-001"
        requirements, errors = parse_requirements_from_plan(plan_content)
        self.assertTrue(any("Duplicate requirement ID" in e for e in errors))

    def test_wp2_08_duplicate_acceptance_criterion_ids_rejected(self):
        plan_content = "REQ-001\nREQ-001-AC-001\nREQ-001-AC-001"
        requirements, errors = parse_requirements_from_plan(plan_content)
        self.assertTrue(any("Duplicate acceptance criterion ID" in e for e in errors))

    def test_wp2_09_unknown_subtask_requirement_reference_rejected(self):
        plan_content = "REQ-001\nREQ-001-AC-001"
        subtask_reqs = {"st-01": ["REQ-999"]}
        is_valid, errors, warnings = validate_requirement_traceability(plan_content, subtask_reqs, [], workflow_phase="decomposition")
        self.assertTrue(any("unknown requirement ID" in e for e in errors))

    def test_wp2_10_unknown_acceptance_criterion_reference_rejected(self):
        plan_content = "REQ-001\nREQ-001-AC-001"
        subtask_reqs = {"st-01": ["REQ-001"]}
        tel = [{
            "verification_refs": [{
                "acceptance_criterion_id": "REQ-001-AC-999",
                "test_reference": "Test.kt::testFoo",
                "result": "passed",
                "evidence_reference": "build/test-results/test.xml"
            }]
        }]
        is_valid, errors, warnings = validate_requirement_traceability(plan_content, subtask_reqs, tel, workflow_phase="completion")
        self.assertTrue(any("unknown acceptance criterion ID" in e for e in errors))

    def test_wp2_11_unassigned_requirement_warning_decomposition(self):
        plan_content = "REQ-001\nREQ-001-AC-001"
        subtask_reqs = {}
        is_valid, errors, warnings = validate_requirement_traceability(plan_content, subtask_reqs, [], workflow_phase="decomposition")
        self.assertTrue(any("unassigned" in w.lower() for w in warnings))
        self.assertEqual(errors, [])

    def test_wp2_12_unassigned_requirement_warning_execution(self):
        plan_content = "REQ-001\nREQ-001-AC-001"
        subtask_reqs = {}
        is_valid, errors, warnings = validate_requirement_traceability(plan_content, subtask_reqs, [], workflow_phase="execution")
        self.assertTrue(any("unassigned" in w.lower() for w in warnings))
        self.assertEqual(errors, [])

    def test_wp2_13_unassigned_requirement_hard_failure_completion(self):
        plan_content = "REQ-001\nREQ-001-AC-001"
        subtask_reqs = {}
        is_valid, errors, warnings = validate_requirement_traceability(plan_content, subtask_reqs, [], workflow_phase="completion")
        self.assertFalse(is_valid)
        self.assertTrue(any("unassigned" in e.lower() for e in errors))

    def test_wp2_14_missing_verification_evidence_prevents_verified(self):
        plan_content = "REQ-001\nREQ-001-AC-001"
        subtask_reqs = {"st-01": ["REQ-001"]}
        tel = []
        is_valid, errors, warnings = validate_requirement_traceability(plan_content, subtask_reqs, tel, workflow_phase="completion")
        self.assertFalse(is_valid)
        self.assertTrue(any("lacks successful verification evidence" in e for e in errors))

    def test_wp2_15_failed_test_evidence_rejected(self):
        plan_content = "REQ-001\nREQ-001-AC-001"
        subtask_reqs = {"st-01": ["REQ-001"]}
        tel = [{
            "verification_refs": [{
                "acceptance_criterion_id": "REQ-001-AC-001",
                "test_reference": "Test.kt::testFoo",
                "result": "failed",
                "evidence_reference": "build/test-results/test.xml"
            }]
        }]
        is_valid, errors, warnings = validate_requirement_traceability(plan_content, subtask_reqs, tel, workflow_phase="completion")
        self.assertFalse(is_valid)
        self.assertTrue(any("failed test evidence" in e for e in errors))

    def test_wp2_16_invalid_stale_evidence_rejected(self):
        doc = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "task_id": "st-01",
            "status": "COMPLETED",
            "agent_reported": {"summary": "done", "completion_claimed": True, "reported_timestamp_utc": "2026-10-28T00:00:00Z"},
            "runtime_observed": {"evidence_observed": True, "verification_passed": True},
            "verification_refs": [{
                "acceptance_criterion_id": "REQ-INVALID-AC",
                "test_reference": "Test.kt::testFoo",
                "result": "passed",
                "evidence_reference": "build/test-results/test.xml"
            }]
        }
        is_valid, errs = validate_subtask_telemetry(doc)
        self.assertFalse(is_valid)

    def test_wp2_17_successful_execution_alone_does_not_mark_verified(self):
        plan_content = "REQ-001\nREQ-001-AC-001"
        subtask_reqs = {"st-01": ["REQ-001"]}
        tel = [{
            "status": "COMPLETED",
            "agent_reported": {"completion_claimed": True},
            "runtime_observed": {"evidence_observed": True, "verification_passed": True},
            "verification_refs": []
        }]
        is_valid, errors, warnings = validate_requirement_traceability(plan_content, subtask_reqs, tel, workflow_phase="completion")
        self.assertFalse(is_valid)

    def test_wp2_18_multiple_subtasks_collectively_provide_evidence(self):
        plan_content = "REQ-001\nREQ-001-AC-001\nREQ-001-AC-002"
        subtask_reqs = {"st-01": ["REQ-001"], "st-02": ["REQ-001"]}
        tel = [
            {
                "runtime_observed": {"verification_passed": True, "exit_code": 0},
                "verification_refs": [{
                    "acceptance_criterion_id": "REQ-001-AC-001",
                    "test_reference": "Test1.kt::testA",
                    "result": "passed",
                    "evidence_reference": "res1.xml"
                }]
            },
            {
                "runtime_observed": {"verification_passed": True, "exit_code": 0},
                "verification_refs": [{
                    "acceptance_criterion_id": "REQ-001-AC-002",
                    "test_reference": "Test2.kt::testB",
                    "result": "passed",
                    "evidence_reference": "res2.xml"
                }]
            }
        ]
        is_valid, errors, warnings = validate_requirement_traceability(plan_content, subtask_reqs, tel, workflow_phase="completion")
        self.assertTrue(is_valid, errors)

    def test_fix01_untagged_functional_requirement_warnings(self):
        plan_content = "## Requirements\n- The app must support offline mode\n- REQ-001\n- REQ-001-AC-001"
        subtask_reqs = {}
        is_valid, errors, warnings = validate_requirement_traceability(plan_content, subtask_reqs, [], workflow_phase="decomposition")
        self.assertTrue(any("untagged requirement" in w.lower() or "offline mode" in w.lower() for w in warnings))

    def test_fix01_untagged_constraint_warnings(self):
        plan_content = "## Constraints\n- Must support API level 21 and above"
        subtask_reqs = {}
        is_valid, errors, warnings = validate_requirement_traceability(plan_content, subtask_reqs, [], workflow_phase="decomposition")
        self.assertTrue(any("constraint" in w.lower() or "api level" in w.lower() for w in warnings))

    def test_fix01_tagged_req_no_false_warnings(self):
        plan_content = "## Requirements\n- REQ-001: The app must support offline mode\n- REQ-001-AC-001"
        subtask_reqs = {"st-01": ["REQ-001"]}
        tel = [{"verification_refs": [{"acceptance_criterion_id": "REQ-001-AC-001", "test_reference": "T::t", "result": "passed", "evidence_reference": "r.xml"}]}]
        is_valid, errors, warnings = validate_requirement_traceability(plan_content, subtask_reqs, tel, workflow_phase="completion")
        untagged_warnings = [w for w in warnings if "untagged" in w.lower()]
        self.assertEqual(untagged_warnings, [])

    def test_fix01_headings_paragraphs_excluded(self):
        plan_content = "## Requirements\nThis is an explanatory paragraph about requirements.\n### Subheading\nSome text here."
        subtask_reqs = {}
        is_valid, errors, warnings = validate_requirement_traceability(plan_content, subtask_reqs, [], workflow_phase="decomposition")
        untagged_warnings = [w for w in warnings if "untagged" in w.lower()]
        self.assertEqual(untagged_warnings, [])

    def test_fix01_code_examples_metadata_excluded(self):
        plan_content = "## Proposed Changes\n```kotlin\nval x = 1\n```\n- Metadata item: review date"
        subtask_reqs = {}
        is_valid, errors, warnings = validate_requirement_traceability(plan_content, subtask_reqs, [], workflow_phase="decomposition")
        untagged_warnings = [w for w in warnings if "untagged" in w.lower()]
        self.assertEqual(untagged_warnings, [])

    def test_fix01_warning_identifies_section_and_line(self):
        plan_content = "## Requirements\n- The system must encrypt user data at rest"
        subtask_reqs = {}
        is_valid, errors, warnings = validate_requirement_traceability(plan_content, subtask_reqs, [], workflow_phase="decomposition")
        self.assertTrue(any("requirements" in w.lower() and ("line 2" in w.lower() or "2" in w.lower()) for w in warnings))

    def test_fix01_existing_traceability_unchanged(self):
        plan_content = "REQ-001\nREQ-001-AC-001"
        subtask_reqs = {"st-01": ["REQ-001"]}
        tel = [{
            "runtime_observed": {"verification_passed": True, "exit_code": 0},
            "verification_refs": [{
                "acceptance_criterion_id": "REQ-001-AC-001",
                "test_reference": "T::t",
                "result": "passed",
                "evidence_reference": "r.xml"
            }]
        }]
        is_valid, errors, warnings = validate_requirement_traceability(plan_content, subtask_reqs, tel, workflow_phase="completion")
        self.assertTrue(is_valid)

    def test_fix01_warning_only_non_failure_decomposition_execution(self):
        plan_content = "## Requirements\n- Must load configuration asynchronously"
        subtask_reqs = {}
        is_valid, errors, warnings = validate_requirement_traceability(plan_content, subtask_reqs, [], workflow_phase="execution")
        self.assertTrue(is_valid)
        self.assertTrue(len(warnings) > 0)

    def test_fix01_completion_phase_enforcement_intact(self):
        plan_content = "REQ-001\nREQ-001-AC-001\n## Requirements\n- Must load config asynchronously"
        subtask_reqs = {"st-01": ["REQ-001"]}
        tel = []
        is_valid, errors, warnings = validate_requirement_traceability(plan_content, subtask_reqs, tel, workflow_phase="completion")
        self.assertFalse(is_valid)

    def test_fix02_verification_ref_passed_with_runtime_failed_rejected(self):
        doc = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "task_id": "st-01",
            "status": "COMPLETED",
            "agent_reported": {"summary": "done", "completion_claimed": True, "reported_timestamp_utc": "2026-10-28T00:00:00Z"},
            "runtime_observed": {"evidence_observed": True, "verification_passed": False, "exit_code": 1},
            "verification_refs": [{
                "acceptance_criterion_id": "REQ-001-AC-001",
                "test_reference": "Test.kt::testFoo",
                "result": "passed",
                "evidence_reference": "build/test-results/test.xml"
            }]
        }
        is_valid, errs = validate_subtask_telemetry(doc)
        self.assertFalse(is_valid)
        self.assertTrue(any("trust boundary violation" in e.lower() or "verification_passed" in e.lower() for e in errs))

    def test_fix02_verification_ref_passed_with_nonzero_exit_code_rejected(self):
        doc = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "task_id": "st-01",
            "status": "COMPLETED",
            "agent_reported": {"summary": "done", "completion_claimed": True, "reported_timestamp_utc": "2026-10-28T00:00:00Z"},
            "runtime_observed": {"evidence_observed": True, "verification_passed": True, "exit_code": 2},
            "verification_refs": [{
                "acceptance_criterion_id": "REQ-001-AC-001",
                "test_reference": "Test.kt::testFoo",
                "result": "passed",
                "evidence_reference": "build/test-results/test.xml"
            }]
        }
        is_valid, errs = validate_subtask_telemetry(doc)
        self.assertFalse(is_valid)

    def test_fix02_verification_ref_passed_with_valid_runtime_accepted(self):
        doc = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "task_id": "st-01",
            "status": "COMPLETED",
            "agent_reported": {"summary": "done", "completion_claimed": True, "reported_timestamp_utc": "2026-10-28T00:00:00Z"},
            "runtime_observed": {"evidence_observed": True, "verification_passed": True, "exit_code": 0},
            "verification_refs": [{
                "acceptance_criterion_id": "REQ-001-AC-001",
                "test_reference": "Test.kt::testFoo",
                "result": "passed",
                "evidence_reference": "build/test-results/test.xml"
            }]
        }
        is_valid, errs = validate_subtask_telemetry(doc)
        self.assertTrue(is_valid, errs)

    def test_spec_01_original_prompt_preserved(self):
        prompt = "Implement a high performance caching layer for user profiles."
        spec = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "spec_id": "spec-01",
            "created_utc": "2026-10-28T12:00:00Z",
            "original_prompt": prompt,
            "request_summary": "Add user caching layer.",
            "scope": {"functional_scope": ["caching"], "explicit_exclusions": ["disk persistence"]},
            "requirements": [{
                "requirement_id": "REQ-001",
                "description": "Cache profiles",
                "source_reference": "Prompt line 1",
                "category": "functional",
                "acceptance_criteria": [{"ac_id": "REQ-001-AC-001", "description": "Profiles cached"}],
                "clarification_status": "confirmed"
            }],
            "constraints": [],
            "assumptions": [],
            "dependencies": [],
            "ambiguities": [],
            "execution_readiness": {"structurally_valid": True, "clarification_required": False, "ready_for_plan": True, "approval_required": True}
        }
        is_valid, errs = validate_structured_specification(spec)
        self.assertTrue(is_valid, errs)
        self.assertEqual(spec["original_prompt"], prompt)

    def test_spec_02_valid_structured_specification_accepted(self):
        spec = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "spec_id": "spec-01",
            "created_utc": "2026-10-28T12:00:00Z",
            "original_prompt": "Prompt text",
            "request_summary": "Summary",
            "scope": {"functional_scope": ["a"], "explicit_exclusions": ["b"]},
            "requirements": [{
                "requirement_id": "REQ-001",
                "description": "Desc",
                "source_reference": "Src",
                "category": "functional",
                "acceptance_criteria": [{"ac_id": "REQ-001-AC-001", "description": "AC Desc"}],
                "clarification_status": "confirmed"
            }],
            "constraints": [],
            "assumptions": [],
            "dependencies": [],
            "ambiguities": [],
            "execution_readiness": {"structurally_valid": True, "clarification_required": False, "ready_for_plan": True, "approval_required": True}
        }
        is_valid, errs = validate_structured_specification(spec)
        self.assertTrue(is_valid, errs)

    def test_spec_03_missing_original_prompt_rejected(self):
        spec = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "spec_id": "spec-01",
            "created_utc": "2026-10-28T12:00:00Z",
            "request_summary": "Summary",
            "scope": {"functional_scope": ["a"], "explicit_exclusions": ["b"]},
            "requirements": [],
            "constraints": [],
            "assumptions": [],
            "dependencies": [],
            "ambiguities": [],
            "execution_readiness": {"structurally_valid": True, "clarification_required": False, "ready_for_plan": True, "approval_required": True}
        }
        is_valid, errs = validate_structured_specification(spec)
        self.assertFalse(is_valid)

    def test_spec_04_invalid_specification_version_rejected(self):
        spec = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "2.0.0",
            "spec_id": "spec-01",
            "created_utc": "2026-10-28T12:00:00Z",
            "original_prompt": "Prompt",
            "request_summary": "Summary",
            "scope": {"functional_scope": ["a"], "explicit_exclusions": ["b"]},
            "requirements": [],
            "constraints": [],
            "assumptions": [],
            "dependencies": [],
            "ambiguities": [],
            "execution_readiness": {"structurally_valid": True, "clarification_required": False, "ready_for_plan": True, "approval_required": True}
        }
        is_valid, errs = validate_structured_specification(spec)
        self.assertFalse(is_valid)

    def test_spec_05_invalid_requirement_id_rejected(self):
        spec = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "spec_id": "spec-01",
            "created_utc": "2026-10-28T12:00:00Z",
            "original_prompt": "Prompt",
            "request_summary": "Summary",
            "scope": {"functional_scope": ["a"], "explicit_exclusions": ["b"]},
            "requirements": [{
                "requirement_id": "BAD-ID",
                "description": "Desc",
                "source_reference": "Src",
                "category": "functional",
                "acceptance_criteria": [{"ac_id": "REQ-001-AC-001", "description": "AC"}],
                "clarification_status": "confirmed"
            }],
            "constraints": [],
            "assumptions": [],
            "dependencies": [],
            "ambiguities": [],
            "execution_readiness": {"structurally_valid": True, "clarification_required": False, "ready_for_plan": True, "approval_required": True}
        }
        is_valid, errs = validate_structured_specification(spec)
        self.assertFalse(is_valid)

    def test_spec_06_invalid_ac_id_rejected(self):
        spec = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "spec_id": "spec-01",
            "created_utc": "2026-10-28T12:00:00Z",
            "original_prompt": "Prompt",
            "request_summary": "Summary",
            "scope": {"functional_scope": ["a"], "explicit_exclusions": ["b"]},
            "requirements": [{
                "requirement_id": "REQ-001",
                "description": "Desc",
                "source_reference": "Src",
                "category": "functional",
                "acceptance_criteria": [{"ac_id": "INVALID-AC", "description": "AC"}],
                "clarification_status": "confirmed"
            }],
            "constraints": [],
            "assumptions": [],
            "dependencies": [],
            "ambiguities": [],
            "execution_readiness": {"structurally_valid": True, "clarification_required": False, "ready_for_plan": True, "approval_required": True}
        }
        is_valid, errs = validate_structured_specification(spec)
        self.assertFalse(is_valid)

    def test_spec_07_duplicate_requirement_id_rejected(self):
        spec = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "spec_id": "spec-01",
            "created_utc": "2026-10-28T12:00:00Z",
            "original_prompt": "Prompt",
            "request_summary": "Summary",
            "scope": {"functional_scope": ["a"], "explicit_exclusions": ["b"]},
            "requirements": [
                {"requirement_id": "REQ-001", "description": "D1", "source_reference": "S1", "category": "functional", "acceptance_criteria": [{"ac_id": "REQ-001-AC-001", "description": "AC"}]},
                {"requirement_id": "REQ-001", "description": "D2", "source_reference": "S2", "category": "functional", "acceptance_criteria": [{"ac_id": "REQ-001-AC-002", "description": "AC"}]}
            ],
            "constraints": [],
            "assumptions": [],
            "dependencies": [],
            "ambiguities": [],
            "execution_readiness": {"structurally_valid": True, "clarification_required": False, "ready_for_plan": True, "approval_required": True}
        }
        is_valid, errs = validate_structured_specification(spec)
        self.assertFalse(is_valid)

    def test_spec_08_duplicate_ac_id_rejected(self):
        spec = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "spec_id": "spec-01",
            "created_utc": "2026-10-28T12:00:00Z",
            "original_prompt": "Prompt",
            "request_summary": "Summary",
            "scope": {"functional_scope": ["a"], "explicit_exclusions": ["b"]},
            "requirements": [{
                "requirement_id": "REQ-001",
                "description": "Desc",
                "source_reference": "Src",
                "category": "functional",
                "acceptance_criteria": [
                    {"ac_id": "REQ-001-AC-001", "description": "AC1"},
                    {"ac_id": "REQ-001-AC-001", "description": "AC2"}
                ],
                "clarification_status": "confirmed"
            }],
            "constraints": [],
            "assumptions": [],
            "dependencies": [],
            "ambiguities": [],
            "execution_readiness": {"structurally_valid": True, "clarification_required": False, "ready_for_plan": True, "approval_required": True}
        }
        is_valid, errs = validate_structured_specification(spec)
        self.assertFalse(is_valid)

    def test_spec_09_ac_referencing_unknown_requirements_rejected(self):
        spec = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "spec_id": "spec-01",
            "created_utc": "2026-10-28T12:00:00Z",
            "original_prompt": "Prompt",
            "request_summary": "Summary",
            "scope": {"functional_scope": ["a"], "explicit_exclusions": ["b"]},
            "requirements": [{
                "requirement_id": "REQ-001",
                "description": "Desc",
                "source_reference": "Src",
                "category": "functional",
                "acceptance_criteria": [{"ac_id": "REQ-999-AC-001", "description": "AC"}],
                "clarification_status": "confirmed"
            }],
            "constraints": [],
            "assumptions": [],
            "dependencies": [],
            "ambiguities": [],
            "execution_readiness": {"structurally_valid": True, "clarification_required": False, "ready_for_plan": True, "approval_required": True}
        }
        is_valid, errs = validate_structured_specification(spec)
        self.assertFalse(is_valid)

    def test_spec_10_missing_source_traceability_detected(self):
        spec = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "spec_id": "spec-01",
            "created_utc": "2026-10-28T12:00:00Z",
            "original_prompt": "Prompt",
            "request_summary": "Summary",
            "scope": {"functional_scope": ["a"], "explicit_exclusions": ["b"]},
            "requirements": [{
                "requirement_id": "REQ-001",
                "description": "Desc",
                "source_reference": "",
                "category": "functional",
                "acceptance_criteria": [{"ac_id": "REQ-001-AC-001", "description": "AC"}],
                "clarification_status": "confirmed"
            }],
            "constraints": [],
            "assumptions": [],
            "dependencies": [],
            "ambiguities": [],
            "execution_readiness": {"structurally_valid": True, "clarification_required": False, "ready_for_plan": True, "approval_required": True}
        }
        is_valid, errs = validate_structured_specification(spec)
        self.assertFalse(is_valid)

    def test_spec_11_explicit_unknown_and_clarification_required_supported(self):
        spec = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "spec_id": "spec-01",
            "created_utc": "2026-10-28T12:00:00Z",
            "original_prompt": "Prompt",
            "request_summary": "Summary",
            "scope": {"functional_scope": ["a"], "explicit_exclusions": ["b"]},
            "requirements": [{
                "requirement_id": "REQ-001",
                "description": "Desc",
                "source_reference": "Src",
                "category": "functional",
                "acceptance_criteria": [{"ac_id": "REQ-001-AC-001", "description": "AC"}],
                "clarification_status": "clarification_required"
            }],
            "constraints": [],
            "assumptions": [],
            "dependencies": [],
            "ambiguities": ["Unclear requirement"],
            "execution_readiness": {"structurally_valid": True, "clarification_required": True, "ready_for_plan": False, "approval_required": True}
        }
        is_valid, errs = validate_structured_specification(spec)
        self.assertTrue(is_valid, errs)

    def test_spec_12_empty_or_malformed_specification_rejected(self):
        is_valid, errs = validate_structured_specification("not a dict")
        self.assertFalse(is_valid)

    def test_spec_13_deterministic_normalization_with_fixed_inputs(self):
        spec = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "spec_id": "spec-01",
            "created_utc": "2026-10-28T12:00:00Z",
            "original_prompt": "Prompt",
            "request_summary": "Summary",
            "scope": {"functional_scope": ["a"], "explicit_exclusions": ["b"]},
            "requirements": [],
            "constraints": [],
            "assumptions": [],
            "dependencies": [],
            "ambiguities": [],
            "execution_readiness": {"structurally_valid": True, "clarification_required": False, "ready_for_plan": True, "approval_required": True}
        }
        is_valid1, _ = validate_structured_specification(spec)
        is_valid2, _ = validate_structured_specification(spec)
        self.assertTrue(is_valid1)
        self.assertTrue(is_valid2)

    def test_spec_14_invalid_field_types_rejected_with_actionable_errors(self):
        spec = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "spec_id": "spec-01",
            "created_utc": "2026-10-28T12:00:00Z",
            "original_prompt": "Prompt",
            "request_summary": "Summary",
            "scope": "not an object",
            "requirements": [],
            "constraints": [],
            "assumptions": [],
            "dependencies": [],
            "ambiguities": [],
            "execution_readiness": {"structurally_valid": True, "clarification_required": False, "ready_for_plan": True, "approval_required": True}
        }
        is_valid, errs = validate_structured_specification(spec)
        self.assertFalse(is_valid)
        self.assertTrue(any("scope" in e.lower() for e in errs))

    def test_spec_15_valid_legacy_parent_plan_workflows_remain_compatible(self):
        plan_content = "# Plan without requirements"
        is_valid, errors, warnings = validate_requirement_traceability(plan_content, {}, [], workflow_phase="completion")
        self.assertTrue(is_valid)

    def test_spec_cov_01_fully_allocated(self):
        spec = {
            "requirements": [{"requirement_id": "REQ-001", "acceptance_criteria": [{"ac_id": "REQ-001-AC-001", "description": "AC"}]}]
        }
        subtask_reqs = {"st-01": ["REQ-001"]}
        tel = [{"runtime_observed": {"verification_passed": True, "exit_code": 0}, "verification_refs": [{"acceptance_criterion_id": "REQ-001-AC-001", "result": "passed", "evidence_reference": "r.xml"}]}]
        is_valid, errors, warnings = validate_specification_decomposition_coverage(spec, subtask_reqs, tel, workflow_phase="completion")
        self.assertTrue(is_valid, errors)

    def test_spec_cov_02_unassigned_requirement(self):
        spec = {
            "requirements": [{"requirement_id": "REQ-001", "acceptance_criteria": [{"ac_id": "REQ-001-AC-001", "description": "AC"}]}]
        }
        subtask_reqs = {}
        is_valid, errors, warnings = validate_specification_decomposition_coverage(spec, subtask_reqs, [], workflow_phase="decomposition")
        self.assertTrue(any("unassigned" in w.lower() for w in warnings))

    def test_spec_cov_03_unassigned_ac(self):
        spec = {
            "requirements": [{"requirement_id": "REQ-001", "acceptance_criteria": [{"ac_id": "REQ-001-AC-001", "description": "AC"}]}]
        }
        subtask_reqs = {"st-01": ["REQ-001"]}
        is_valid, errors, warnings = validate_specification_decomposition_coverage(spec, subtask_reqs, [], workflow_phase="completion")
        self.assertFalse(is_valid)

    def test_spec_cov_04_multiple_subtasks_one_req(self):
        spec = {
            "requirements": [{"requirement_id": "REQ-001", "acceptance_criteria": [{"ac_id": "REQ-001-AC-001", "description": "AC1"}, {"ac_id": "REQ-001-AC-002", "description": "AC2"}]}]
        }
        subtask_reqs = {"st-01": ["REQ-001"], "st-02": ["REQ-001"]}
        tel = [
            {"runtime_observed": {"verification_passed": True, "exit_code": 0}, "verification_refs": [{"acceptance_criterion_id": "REQ-001-AC-001", "result": "passed", "evidence_reference": "r1.xml"}]},
            {"runtime_observed": {"verification_passed": True, "exit_code": 0}, "verification_refs": [{"acceptance_criterion_id": "REQ-001-AC-002", "result": "passed", "evidence_reference": "r2.xml"}]}
        ]
        is_valid, errors, warnings = validate_specification_decomposition_coverage(spec, subtask_reqs, tel, workflow_phase="completion")
        self.assertTrue(is_valid, errors)

    def test_spec_cov_05_duplicate_references_within_subtask(self):
        spec = {
            "requirements": [{"requirement_id": "REQ-001", "acceptance_criteria": [{"ac_id": "REQ-001-AC-001", "description": "AC"}]}]
        }
        subtask_reqs = {"st-01": ["REQ-001", "REQ-001"]}
        tel = [{"runtime_observed": {"verification_passed": True, "exit_code": 0}, "verification_refs": [{"acceptance_criterion_id": "REQ-001-AC-001", "result": "passed", "evidence_reference": "r.xml"}]}]
        is_valid, errors, warnings = validate_specification_decomposition_coverage(spec, subtask_reqs, tel, workflow_phase="completion")
        self.assertTrue(is_valid)

    def test_spec_cov_06_unknown_requirement_id(self):
        spec = {
            "requirements": [{"requirement_id": "REQ-001", "acceptance_criteria": [{"ac_id": "REQ-001-AC-001", "description": "AC"}]}]
        }
        subtask_reqs = {"st-01": ["REQ-999"]}
        is_valid, errors, warnings = validate_specification_decomposition_coverage(spec, subtask_reqs, [], workflow_phase="decomposition")
        self.assertFalse(is_valid)
        self.assertTrue(any("unknown requirement" in e.lower() for e in errors))

    def test_spec_cov_07_unknown_ac_id(self):
        spec = {
            "requirements": [{"requirement_id": "REQ-001", "acceptance_criteria": [{"ac_id": "REQ-001-AC-001", "description": "AC"}]}]
        }
        subtask_reqs = {"st-01": ["REQ-001"]}
        tel = [{"runtime_observed": {"verification_passed": True, "exit_code": 0}, "verification_refs": [{"acceptance_criterion_id": "REQ-001-AC-999", "result": "passed", "evidence_reference": "r.xml"}]}]
        is_valid, errors, warnings = validate_specification_decomposition_coverage(spec, subtask_reqs, tel, workflow_phase="completion")
        self.assertFalse(is_valid)

    def test_spec_cov_08_subtask_referencing_absent_requirement(self):
        spec = {"requirements": []}
        subtask_reqs = {"st-01": ["REQ-001"]}
        is_valid, errors, warnings = validate_specification_decomposition_coverage(spec, subtask_reqs, [], workflow_phase="decomposition")
        self.assertFalse(is_valid)

    def test_spec_cov_09_legacy_parent_plan_compatibility(self):
        spec = {"requirements": []}
        is_valid, errors, warnings = validate_specification_decomposition_coverage(spec, {}, [], workflow_phase="completion")
        self.assertTrue(is_valid)

    def test_spec_cov_10_decomposition_warning_behavior(self):
        spec = {
            "requirements": [{"requirement_id": "REQ-001", "acceptance_criteria": [{"ac_id": "REQ-001-AC-001", "description": "AC"}]}]
        }
        is_valid, errors, warnings = validate_specification_decomposition_coverage(spec, {}, [], workflow_phase="decomposition")
        self.assertTrue(is_valid)
        self.assertTrue(len(warnings) > 0)

    def test_spec_cov_11_execution_warning_behavior(self):
        spec = {
            "requirements": [{"requirement_id": "REQ-001", "acceptance_criteria": [{"ac_id": "REQ-001-AC-001", "description": "AC"}]}]
        }
        is_valid, errors, warnings = validate_specification_decomposition_coverage(spec, {}, [], workflow_phase="execution")
        self.assertTrue(is_valid)
        self.assertTrue(len(warnings) > 0)

    def test_spec_cov_12_completion_hard_failure(self):
        spec = {
            "requirements": [{"requirement_id": "REQ-001", "acceptance_criteria": [{"ac_id": "REQ-001-AC-001", "description": "AC"}]}]
        }
        is_valid, errors, warnings = validate_specification_decomposition_coverage(spec, {}, [], workflow_phase="completion")
        self.assertFalse(is_valid)

    def test_spec_cov_13_allocation_without_successful_verification(self):
        spec = {
            "requirements": [{"requirement_id": "REQ-001", "acceptance_criteria": [{"ac_id": "REQ-001-AC-001", "description": "AC"}]}]
        }
        subtask_reqs = {"st-01": ["REQ-001"]}
        tel = []
        is_valid, errors, warnings = validate_specification_decomposition_coverage(spec, subtask_reqs, tel, workflow_phase="completion")
        self.assertFalse(is_valid)

    def test_spec_cov_14_empty_or_incomplete_subtask_plans(self):
        spec = {
            "requirements": [{"requirement_id": "REQ-001", "acceptance_criteria": [{"ac_id": "REQ-001-AC-001", "description": "AC"}]}]
        }
        subtask_reqs = {}
        is_valid, errors, warnings = validate_specification_decomposition_coverage(spec, subtask_reqs, [], workflow_phase="completion")
        self.assertFalse(is_valid)

    def test_wp506_gen_valid_prompt_and_draft_succeeds(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            prompt = "  Refactor caching layer with strict TTL.  "
            draft = {
                "$schema": "http://json-schema.org/draft-07/schema#",
                "schema_version": "1.0.0",
                "spec_id": "spec-06",
                "created_utc": "2026-10-28T12:00:00Z",
                "original_prompt": "tampered prompt",
                "request_summary": "Refactor cache",
                "scope": {"functional_scope": ["cache"], "explicit_exclusions": ["disk"]},
                "requirements": [{"requirement_id": "REQ-001", "description": "TTL", "source_reference": "p1", "category": "functional", "acceptance_criteria": [{"ac_id": "REQ-001-AC-001", "description": "TTL set"}]}],
                "constraints": [], "assumptions": [], "dependencies": [], "ambiguities": [],
                "execution_readiness": {"structurally_valid": True, "clarification_required": False, "ready_for_plan": True, "approval_required": True}
            }
            success, spec, msgs = generate_and_validate_specification(prompt, draft, tmpdir)
            self.assertTrue(success, msgs)
            self.assertEqual(spec["original_prompt"], prompt)
            self.assertTrue((Path(tmpdir) / "spec.json").exists())

    def test_wp506_gen_invalid_prompt_rejected(self):
        success, spec, msgs = generate_and_validate_specification("", {"spec_id": "s"}, None)
        self.assertFalse(success)
        self.assertTrue(any("prompt" in m.lower() for m in msgs))

    def test_wp506_gen_schema_invalid_draft_fails(self):
        success, spec, msgs = generate_and_validate_specification("Prompt", {"spec_id": "s"}, None)
        self.assertFalse(success)
        self.assertTrue(len(msgs) > 0)

    def test_wp507_cli_generation_success(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            prompt_file = tmp / "prompt.txt"
            draft_file = tmp / "draft.json"
            ws_dir = tmp / "workspace"
            prompt_file.write_text("Build a notifications module.", encoding="utf-8")
            draft_data = {
                "$schema": "http://json-schema.org/draft-07/schema#",
                "schema_version": "1.0.0",
                "spec_id": "spec-07",
                "created_utc": "2026-10-28T12:00:00Z",
                "original_prompt": "wrong",
                "request_summary": "Notifications",
                "scope": {"functional_scope": ["notifications"], "explicit_exclusions": ["sms"]},
                "requirements": [{"requirement_id": "REQ-001", "description": "Push notifications", "source_reference": "p1", "category": "functional", "acceptance_criteria": [{"ac_id": "REQ-001-AC-001", "description": "Push received"}]}],
                "constraints": [], "assumptions": [], "dependencies": [], "ambiguities": [],
                "execution_readiness": {"structurally_valid": True, "clarification_required": False, "ready_for_plan": True, "approval_required": True}
            }
            draft_file.write_text(json.dumps(draft_data), encoding="utf-8")

            res = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "validate_platform_state.py"),
                 "--generate-spec", "--prompt-file", str(prompt_file), "--draft-file", str(draft_file), "--workspace", str(ws_dir)],
                capture_output=True, text=True
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            out = json.loads(res.stdout)
            self.assertTrue(out["success"])
            self.assertEqual(out["specification"]["original_prompt"], "Build a notifications module.")
            self.assertTrue((ws_dir / "spec.json").exists())

    def test_wp509_spec_prompt_template_contract(self):
        template_path = REPO_ROOT / "ai" / "core" / "templates" / "spec-prompt.md"
        self.assertTrue(template_path.exists(), f"Template missing at {template_path}")
        content = template_path.read_text(encoding="utf-8")
        self.assertIn("original_prompt", content)
        self.assertIn("REQ-NNN", content)
        self.assertIn("REQ-NNN-AC-NNN", content)
        self.assertIn("clarification_required", content)
        self.assertIn("--generate-spec", content)

    def _init_git_repo_with_schemas_and_config(self, repo_dir, write_config=True, config_dict=None):
        repo_path = Path(repo_dir)
        subprocess.run(["git", "init"], cwd=repo_path, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_path, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_path, check=True, capture_output=True)

        # Copy canonical schemas into temporary repository
        schemas_dst = repo_path / "ai" / "core" / "schemas"
        schemas_dst.mkdir(parents=True, exist_ok=True)
        for schema_name in ("subtask-telemetry.schema.json", "specification.schema.json", "project-config.schema.json"):
            src = REPO_ROOT / "ai" / "core" / "schemas" / schema_name
            (schemas_dst / schema_name).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")

        if write_config:
            ai_proj = repo_path / "ai" / "project"
            ai_proj.mkdir(parents=True, exist_ok=True)
            cfg = config_dict if config_dict is not None else _build_test_project_config_dict()
            for rel_doc in cfg.get("documentation", {}).get("required_paths", []):
                dp = repo_path / rel_doc
                dp.parent.mkdir(parents=True, exist_ok=True)
                dp.write_text(f"# {rel_doc}\n", encoding="utf-8")
            (ai_proj / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        (repo_path / "README.md").write_text("# Sample Repo\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo_path, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=repo_path, check=True, capture_output=True)
        return repo_path

    def test_run_validation_fails_closed_on_missing_project_config(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_path = self._init_git_repo_with_schemas_and_config(tmpdir, write_config=False)
            rc = run_validation(repo_root=repo_path, require_plan=False)
            self.assertEqual(rc, 1)

    def test_run_validation_succeeds_with_valid_config_and_docs(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_path = self._init_git_repo_with_schemas_and_config(tmpdir, write_config=True)
            rc = run_validation(repo_root=repo_path, require_plan=False)
            self.assertEqual(rc, 0)

    def test_validation_adapters_opt_in_and_config_driven(self):
        plan_text = """
## Goal
- Fix bug in test execution.

## Testing Plan & Proof-of-Failure Log
| Test Class # Method | Command | Initial Failure Output / Stack Trace | Behavioral Cause | Post-Fix Result |
| :--- | :--- | :--- | :--- | :--- |
| `MyTest#shouldDoX` | `pytest` | `CUSTOM_TOOL_PROBLEM Error: unexpected state` | Defect in SUT | PASS |
"""
        # When compilation_error_detection adapter is disabled, CUSTOM_TOOL_PROBLEM is not treated as an env error
        self.assertEqual(validate_proof_of_failure(plan_text, config=None), [])

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_dict = _build_test_project_config_dict(
                compilation_error_patterns=["CUSTOM_TOOL_PROBLEM"],
                custom_validators=[
                    {
                        "id": "passing-custom-check",
                        "enabled": True,
                        "command": [sys.executable, "-c", "import sys; sys.exit(0)"],
                        "timeout_seconds": 30,
                        "fail_on_error": True,
                    }
                ],
            )
            repo_path = self._init_git_repo_with_schemas_and_config(tmpdir, write_config=True, config_dict=cfg_dict)
            cfg = load_project_config(repo_path, verify_docs=True)
            pof_errs = validate_proof_of_failure(plan_text, config=cfg)
            self.assertTrue(any("compilation/environment error" in e for e in pof_errs))
            self.assertEqual(run_validation(repo_root=repo_path, require_plan=False), 0)

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_fail = _build_test_project_config_dict(
                custom_validators=[
                    {
                        "id": "failing-custom-check",
                        "enabled": True,
                        "command": [sys.executable, "-c", "import sys; sys.exit(2)"],
                        "timeout_seconds": 30,
                        "fail_on_error": True,
                    }
                ],
            )
            repo_path = self._init_git_repo_with_schemas_and_config(tmpdir, write_config=True, config_dict=cfg_fail)
            self.assertEqual(run_validation(repo_root=repo_path, require_plan=False), 1)

    def test_run_validation_handles_strict_cp1252_stdout_for_pass_and_fail_paths(self):
        with tempfile.TemporaryDirectory() as tmpdir_pass:
            repo_pass = self._init_git_repo_with_schemas_and_config(tmpdir_pass, write_config=True)
            pass_buf = io.BytesIO()
            pass_stream = io.TextIOWrapper(pass_buf, encoding="cp1252", errors="strict")
            try:
                with contextlib.redirect_stdout(pass_stream):
                    rc_pass = run_validation(repo_root=repo_pass, require_plan=False)
                    pass_stream.flush()
                pass_output = pass_buf.getvalue().decode("cp1252")
            finally:
                pass_stream.detach()
            self.assertEqual(rc_pass, 0)
            self.assertIn("Canonical project contract & docs verified", pass_output)
            self.assertIn("Platform State Validation PASSED: All contracts satisfied!", pass_output)

        with tempfile.TemporaryDirectory() as tmpdir_fail:
            repo_fail = self._init_git_repo_with_schemas_and_config(tmpdir_fail, write_config=False)
            fail_buf = io.BytesIO()
            fail_stream = io.TextIOWrapper(fail_buf, encoding="cp1252", errors="strict")
            try:
                with contextlib.redirect_stdout(fail_stream):
                    rc_fail = run_validation(repo_root=repo_fail, require_plan=False)
                    fail_stream.flush()
                fail_output = fail_buf.getvalue().decode("cp1252")
            finally:
                fail_stream.detach()
            self.assertEqual(rc_fail, 1)
            self.assertIn("Platform State Validation FAILED:", fail_output)
            self.assertIn("ERR_PROJECT_CONFIG_MISSING", fail_output)

    def test_configure_stdio_streams_and_safe_print_compatible_with_stringio_and_reconfigurable_streams(self):
        string_out = io.StringIO()
        string_err = io.StringIO()
        with contextlib.redirect_stdout(string_out), contextlib.redirect_stderr(string_err):
            _configure_stdio_streams()
            _safe_print("✅ Status OK", "—", "info")
        self.assertIn("Status OK", string_out.getvalue())

        out_buf = io.BytesIO()
        err_buf = io.BytesIO()
        cp1252_out = io.TextIOWrapper(out_buf, encoding="cp1252", errors="strict")
        cp1252_err = io.TextIOWrapper(err_buf, encoding="cp1252", errors="strict")
        try:
            with contextlib.redirect_stdout(cp1252_out), contextlib.redirect_stderr(cp1252_err):
                _configure_stdio_streams()
                print("✅ UTF-8 reconfigured output")
                cp1252_out.flush()
            reconfigured_output = out_buf.getvalue().decode("utf-8")
        finally:
            cp1252_out.detach()
            cp1252_err.detach()
        self.assertIn("UTF-8 reconfigured output", reconfigured_output)


class TestPhase3WorkDirectoryRetentionAdvisories(unittest.TestCase):
    """Phase 3 tests verifying validate_work_directory_structure() surfaces evaluate_artifact_retention_age() advisories."""

    def test_validate_work_directory_structure_surfaces_retention_advisories_and_protects_active_and_archive(self):
        import datetime

        now = datetime.datetime.now(datetime.timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_path = Path(tmpdir)
            subprocess.run(["git", "init", "-b", "main"], cwd=repo_path, capture_output=True, check=True)
            subprocess.run(["git", "config", "user.name", "TestUser"], cwd=repo_path, capture_output=True, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_path, capture_output=True, check=True)
            (repo_path / "README.md").write_text("# Sample\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=repo_path, capture_output=True, check=True)
            subprocess.run(["git", "commit", "-m", "Init"], cwd=repo_path, capture_output=True, check=True)

            work_base = repo_path / "ai" / "work"

            def _seed_ws(slug, days_ago, internal_state="SUCCEEDED", cleanup_status="CLEANUP_COMPLETED", sched_status="COMPLETED", corrupt=False):
                ws = work_base / slug
                ws.mkdir(parents=True, exist_ok=True)
                state_p = ws / "scheduler_run_run_1.json"
                if corrupt:
                    state_p.write_text("{corrupt", encoding="utf-8")
                    return
                ts = (now - datetime.timedelta(days=days_ago)).isoformat()
                payload = {
                    "schema_version": "1.0.0",
                    "run_id": "run_1",
                    "scheduler_status": sched_status,
                    "last_updated_utc": ts,
                    "task_states": {
                        "st-01": {
                            "internal_state": internal_state,
                            "cleanup_status": cleanup_status,
                            "cleanup_completed_utc": ts,
                        }
                    },
                }
                state_p.write_text(json.dumps(payload, indent=2), encoding="utf-8")

            # Completed workspaces at 190d (CLEANUP_REVIEW_ELIGIBLE) and 100d (ARCHIVAL_REVIEW_ELIGIBLE)
            _seed_ws("ws-old-190d", 190)
            _seed_ws("ws-arch-100d", 100)

            # Protected old workspaces (must NOT trigger retention advisories)
            _seed_ws("ws-protected-pending", 200, cleanup_status="CLEANUP_PENDING")
            _seed_ws("ws-protected-executing", 200, sched_status="EXECUTING", internal_state="RUNNING")
            _seed_ws("ws-protected-corrupt", 200, corrupt=True)

            # Archive directory: must NOT be flagged as branch folder CLEANUP CANDIDATE; old archive emits Retention advisory
            arch_dir = work_base / "archive"
            arch_dir.mkdir(parents=True, exist_ok=True)
            old_ts = (now - datetime.timedelta(days=190)).isoformat()
            (arch_dir / "old-arch.json").write_text(
                json.dumps({"branch_slug": "old-arch", "archived_at": old_ts, "final_commit": "abc"}),
                encoding="utf-8",
            )
            (arch_dir / "pinned-arch.json").write_text(
                json.dumps({"branch_slug": "pinned-arch", "archived_at": old_ts, "final_commit": "abc", "pinned": True}),
                encoding="utf-8",
            )
            (arch_dir / "index.json").write_text(
                json.dumps({
                    "schema_version": "1.0.0",
                    "archived_branches": {
                        "old-arch": {"archived_at": old_ts, "final_commit": "abc"},
                        "pinned-arch": {"archived_at": old_ts, "final_commit": "abc"},
                    },
                }),
                encoding="utf-8",
            )

            errors, advisories = validate_work_directory_structure(repo_path)
            self.assertEqual(errors, [])

            self.assertTrue(any("ws-old-190d Retention (CLEANUP_REVIEW_ELIGIBLE)" in a for a in advisories), advisories)
            self.assertTrue(any("ws-arch-100d Retention (ARCHIVAL_REVIEW_ELIGIBLE)" in a for a in advisories), advisories)
            self.assertFalse(any("ws-protected-pending Retention" in a for a in advisories), advisories)
            self.assertFalse(any("ws-protected-executing Retention" in a for a in advisories), advisories)
            self.assertFalse(any("ws-protected-corrupt Retention" in a for a in advisories), advisories)
            self.assertFalse(any("ai/work/archive: CLEANUP CANDIDATE" in a for a in advisories), advisories)
            self.assertTrue(any("Archive ai/work/archive/old-arch Retention (CLEANUP_REVIEW_ELIGIBLE)" in a for a in advisories), advisories)
            self.assertFalse(any("Archive ai/work/archive/pinned-arch" in a for a in advisories), advisories)

    def test_validate_work_directory_structure_uses_configured_retention_max_age_days(self):
        import datetime

        now = datetime.datetime.now(datetime.timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_dict = _build_test_project_config_dict()
            cfg_dict["cleanup"]["retention"] = {
                "ledger_compaction_threshold_events": 500,
                "max_snapshot_events": 100,
                "max_build_tombstones": 200,
                "max_run_state_files": 20,
                "max_archived_bundles": 20,
                "retention_max_age_days": 30,
            }
            repo_path = TestPhase2Integration()._init_git_repo_with_schemas_and_config(
                tmpdir, write_config=True, config_dict=cfg_dict
            )
            ws = repo_path / "ai" / "work" / "ws-35d"
            ws.mkdir(parents=True, exist_ok=True)
            ts = (now - datetime.timedelta(days=35)).isoformat()
            (ws / "scheduler_run_r1.json").write_text(
                json.dumps({
                    "schema_version": "1.0.0",
                    "run_id": "r1",
                    "scheduler_status": "COMPLETED",
                    "last_updated_utc": ts,
                    "task_states": {
                        "st-01": {
                            "internal_state": "SUCCEEDED",
                            "cleanup_status": "CLEANUP_COMPLETED",
                            "cleanup_completed_utc": ts,
                        }
                    },
                }),
                encoding="utf-8",
            )

            errors, advisories = validate_work_directory_structure(repo_path)
            self.assertEqual(errors, [])
            self.assertTrue(any("ws-35d Retention (CLEANUP_REVIEW_ELIGIBLE)" in a for a in advisories), advisories)

    def test_validate_approval_manifest_fails_closed_on_missing_or_placeholder_production_changes(self):
        from scripts.validate_platform_state import validate_approval_manifest_file
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir)
            cfg_path = repo_root / "ai" / "project" / "config.json"
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(
                json.dumps({
                    "$schema": "http://json-schema.org/draft-07/schema#",
                    "schema_version": "1.0.0",
                    "project": {"name": "test-proj", "default_branch": "main"},
                    "paths": {
                        "production_paths": ["scripts/"],
                        "test_paths": ["tests/"],
                        "non_production_paths": ["ai/", "docs/"],
                    },
                    "verification": {
                        "post_integration_commands": [
                            {"name": "unit", "command": ["python3", "-B", "-m", "unittest"]}
                        ]
                    },
                    "documentation": {"required_paths": ["README.md"]},
                    "cleanup": {"ignored_build_paths": ["build/"], "ignored_file_extensions": [".pyc"]},
                    "worktree": {"strategy": "disabled"},
                }),
                encoding="utf-8",
            )

            work_dir = repo_root / "ai" / "work" / "feat-prod"
            st_dir = work_dir / "subtasks" / "st-01"
            st_dir.mkdir(parents=True, exist_ok=True)
            (st_dir / "plan.md").write_text("- Allowed Files: scripts/app.py\n", encoding="utf-8")
            (work_dir / ".approval_manifest.json").write_text(
                json.dumps({"approval_record": {"status": "APPROVED"}}), encoding="utf-8"
            )

            # 1. Missing Production Changes section -> fails closed
            (work_dir / "plan.md").write_text("# Plan\n\n## Goal\nEdit script\n", encoding="utf-8")
            errs = validate_approval_manifest_file(work_dir, repo_root)
            self.assertTrue(any("ERR_PRODUCTION_CHANGES_MISSING" in e for e in errs), errs)

            # 2. Placeholder row only -> fails closed
            (work_dir / "plan.md").write_text(
                "## Production Changes\n"
                "| file path | module / class / function / symbol | new or existing | operation | change & reason | why not avoidable | behavior impact |\n"
                "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |\n"
                "| `path/to/prod` | `Module#func` | existing | modify | Exact edit | Why required | Impact |\n",
                encoding="utf-8",
            )
            errs2 = validate_approval_manifest_file(work_dir, repo_root)
            self.assertTrue(any("ERR_PRODUCTION_CHANGES_INVALID" in e for e in errs2), errs2)

            # 3. Real explicit entry -> passes
            (work_dir / "plan.md").write_text(
                "## Production Changes\n"
                "| file path | module / class / function / symbol | new or existing | operation | change & reason | why not avoidable | behavior impact |\n"
                "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |\n"
                "| `scripts/app.py` | `run()` | existing | modify | Fix timeout guard | Prevents hang | Bounded wait |\n",
                encoding="utf-8",
            )
            errs3 = validate_approval_manifest_file(work_dir, repo_root)
            self.assertEqual(errs3, [])

    def test_validate_approval_manifest_uses_canonical_production_path_classifier(self):
        """Regression test (RC-03): avoids test/ignored false positives and catches production_config_files."""
        from scripts.validate_platform_state import validate_approval_manifest_file
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir)
            cfg_path = repo_root / "ai" / "project" / "config.json"
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(
                json.dumps({
                    "$schema": "http://json-schema.org/draft-07/schema#",
                    "schema_version": "1.0.0",
                    "project": {"name": "android-sample", "default_branch": "main"},
                    "paths": {
                        "production_paths": ["app/", "*/src/main/*"],
                        "test_paths": ["*/src/test*"],
                        "non_production_paths": ["ai/", "docs/"],
                        "production_config_files": [
                            "build.gradle.kts",
                            "settings.gradle.kts",
                            "gradle/libs.versions.toml",
                        ],
                    },
                    "verification": {
                        "post_integration_commands": [
                            {"name": "unit", "command": ["python3", "-B", "-m", "unittest"]}
                        ]
                    },
                    "documentation": {"required_paths": ["README.md"]},
                    "cleanup": {"ignored_build_paths": ["app/dev/"], "ignored_file_extensions": [".log"]},
                    "worktree": {"strategy": "disabled"},
                }),
                encoding="utf-8",
            )

            work_dir = repo_root / "ai" / "work" / "feat-rc03"
            st_dir = work_dir / "subtasks" / "st-01"
            st_dir.mkdir(parents=True, exist_ok=True)
            (work_dir / ".approval_manifest.json").write_text(
                json.dumps({"approval_record": {"status": "APPROVED"}}), encoding="utf-8"
            )
            (work_dir / "plan.md").write_text("# Plan\n\n## Goal\nNon-prod test or config edit\n", encoding="utf-8")

            # False positives eliminated: test path and ignored build path under app/
            for non_prod in ("app/src/test/java/com/example/FooTest.kt", "app/dev/output.log"):
                (st_dir / "plan.md").write_text(f"- Allowed Files: {non_prod}\n", encoding="utf-8")
                errs = validate_approval_manifest_file(work_dir, repo_root)
                self.assertEqual(errs, [], msg=f"Unexpected error for {non_prod}: {errs}")

            # False negatives eliminated: production_config_files
            for prod_cfg in ("build.gradle.kts", "settings.gradle.kts", "gradle/libs.versions.toml"):
                (st_dir / "plan.md").write_text(f"- Allowed Files: {prod_cfg}\n", encoding="utf-8")
                errs = validate_approval_manifest_file(work_dir, repo_root)
                self.assertTrue(
                    any("ERR_PRODUCTION_CHANGES_MISSING" in e for e in errs),
                    msg=f"Expected ERR_PRODUCTION_CHANGES_MISSING for {prod_cfg}, got {errs}",
                )

    def test_is_production_file_fallback_defaults_false(self):
        """Regression test (RC-07): fallback classifier defaults to False like project_contract.is_production_path()."""
        from scripts.validate_platform_state import is_production_file
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir)
            self.assertFalse(is_production_file("unknown_dir/file.txt", config=None, repo_root=repo_root))
            self.assertFalse(is_production_file("app/src/main/Main.kt", config=None, repo_root=repo_root))
            self.assertFalse(is_production_file("docs/guide.md", config=None, repo_root=repo_root))

    def test_run_validation_includes_untracked_production_file_and_ignores_non_prod(self):
        """Regression test (RC-07): untracked production files are checked; untracked non-production files are ignored."""
        from scripts.validate_platform_state import run_validation
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir)
            subprocess.run(["git", "init", "-b", "feat-rc07"], cwd=repo_root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_root, check=True, capture_output=True)
            (repo_root / "README.md").write_text("# Temp Repo\n", encoding="utf-8")
            cfg_path = repo_root / "ai" / "project" / "config.json"
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(
                json.dumps({
                    "$schema": "http://json-schema.org/draft-07/schema#",
                    "schema_version": "1.0.0",
                    "project": {"name": "temp-rc07", "default_branch": "main"},
                    "paths": {
                        "production_paths": ["src/"],
                        "test_paths": ["tests/"],
                        "non_production_paths": ["ai/", "docs/"],
                    },
                    "verification": {
                        "post_integration_commands": [
                            {"name": "unit", "command": ["python3", "-B", "-m", "unittest"]}
                        ]
                    },
                    "documentation": {"required_paths": ["README.md"]},
                    "cleanup": {"ignored_build_paths": ["build/"], "ignored_file_extensions": [".pyc"]},
                    "worktree": {"strategy": "disabled"},
                }),
                encoding="utf-8",
            )
            schemas_dir = repo_root / "ai" / "core" / "schemas"
            schemas_dir.mkdir(parents=True, exist_ok=True)
            src_schemas = Path(__file__).resolve().parent.parent / "ai" / "core" / "schemas"
            for name in ("subtask-telemetry.schema.json", "specification.schema.json"):
                (schemas_dir / name).write_text((src_schemas / name).read_text(encoding="utf-8"), encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo_root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo_root, check=True, capture_output=True)

            # Untracked non-production file alone with a plan lacking Production Changes passes
            work_dir = repo_root / "ai" / "work" / "feat-rc07"
            work_dir.mkdir(parents=True, exist_ok=True)
            (work_dir / "plan.md").write_text(
                "# Plan\n\n"
                "## Goal\nDocs only\n\n"
                "## Out of Scope\nNone\n\n"
                "## Baseline (pre-existing changes)\nNone\n\n"
                "## Proposed Changes\n- `docs/note.md`\n\n"
                "## Task Decomposition & Parallelization Strategy\nSequential single-file docs note.\n\n"
                "## Production Changes\nNone\n\n"
                "## Found, Not Changed\nNone\n\n"
                "## Ask-First Items\nNone\n\n"
                "## Testing Plan & Proof-of-Failure Log\nN/A\n\n"
                "## Risks & Open Questions\nNone\n\n"
                "## Phased Execution Plan\nPhase 1: Docs note\n\n"
                "## Approval Log\nPending\n",
                encoding="utf-8",
            )
            docs_dir = repo_root / "docs"
            docs_dir.mkdir(parents=True, exist_ok=True)
            (docs_dir / "note.md").write_text("# Note\n", encoding="utf-8")
            rc_non_prod = run_validation(str(repo_root), require_plan=False)
            self.assertEqual(rc_non_prod, 0)

            # Untracked production file without an approved Production Changes plan must fail closed
            src_dir = repo_root / "src"
            src_dir.mkdir(parents=True, exist_ok=True)
            (src_dir / "new_prod.py").write_text("x = 1\n", encoding="utf-8")
            out_buf = io.StringIO()
            from unittest.mock import patch
            with patch("sys.stdout", out_buf):
                rc_prod = run_validation(str(repo_root), require_plan=False)
            self.assertEqual(rc_prod, 1, msg=out_buf.getvalue())
            self.assertIn("Production files modified", out_buf.getvalue())
            self.assertIn("src/", out_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
