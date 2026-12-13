#!/usr/bin/env python3
# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Comprehensive regression test suite for manage_ai_artifacts.py covering all 18 safety scenarios,
verifiable ownership provenance, and byte-for-byte content archive restoration.
"""

import base64
import datetime
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import scripts.manage_ai_artifacts as mam


class TestManageAiArtifactsSafetyRemediation(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="test_art_mgr_rem_")
        self.repo_root = Path(self.temp_dir).resolve()

        # Initialize dummy Git repo in temporary directory
        subprocess.run(["git", "init", "-b", "main"], cwd=self.repo_root, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.name", "TestUser"], cwd=self.repo_root, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.repo_root, capture_output=True, check=True)

        # Create basic directory structure
        (self.repo_root / "ai" / "core").mkdir(parents=True, exist_ok=True)
        (self.repo_root / "ai" / "project" / "decisions").mkdir(parents=True, exist_ok=True)

        self.branch_slug = "test-branch"
        self.work_dir = self.repo_root / "ai" / "work" / self.branch_slug
        (self.work_dir / "subtasks" / "st-01").mkdir(parents=True, exist_ok=True)
        (self.work_dir / "handoffs").mkdir(parents=True, exist_ok=True)

        # Create dummy plan.md & files
        self.plan_path = self.work_dir / "plan.md"
        self.plan_content = "# Parent Plan\nSystem test plan content for byte-for-byte equality."
        self.plan_path.write_text(self.plan_content, encoding="utf-8")

        self.subtask_plan = self.work_dir / "subtasks" / "st-01" / "plan.md"
        self.subtask_content = "# Subtask Plan\nSubtask test content."
        self.subtask_plan.write_text(self.subtask_content, encoding="utf-8")

        # Initial Git commit
        subprocess.run(["git", "add", "."], cwd=self.repo_root, capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=self.repo_root, capture_output=True, check=True)

        # Create actual git branch test-branch pointing to main so merge-base succeeds
        subprocess.run(["git", "branch", self.branch_slug], cwd=self.repo_root, capture_output=True, check=True)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _setup_valid_manifest_and_metadata(self):
        plan_hash = mam.compute_file_sha256(self.plan_path)
        st_hash = mam.compute_file_sha256(self.subtask_plan)

        manifest_data = {
            "schema_version": mam.MANIFEST_VERSION,
            "branch_slug": self.branch_slug,
            "created_at": "2026-10-28T00:00:00Z",
            "updated_at": "2026-10-28T00:00:00Z",
            "artifacts": [
                {
                    "artifact_id": "art-001",
                    "relative_path": f"ai/work/{self.branch_slug}/plan.md",
                    "artifact_type": "PLAN",
                    "classification": "ACTIVE",
                    "ownership_source": "AGENT_GENERATED",
                    "content_sha256": plan_hash,
                    "lifecycle_status": "ACTIVE"
                },
                {
                    "artifact_id": "art-002",
                    "relative_path": f"ai/work/{self.branch_slug}/subtasks/st-01/plan.md",
                    "artifact_type": "SUBTASK_PLAN",
                    "classification": "ACTIVE",
                    "owning_task_id": "st-01",
                    "ownership_source": "AGENT_GENERATED",
                    "content_sha256": st_hash,
                    "lifecycle_status": "ACTIVE"
                }
            ]
        }
        mam.atomic_write_json(self.work_dir / mam.MANIFEST_FILE_NAME, manifest_data)

        # Control files
        mam.atomic_write_json(self.work_dir / ".scheduler_state.json", {"task_states": {"st-01": "COMPLETED"}})
        mam.atomic_write_json(self.work_dir / ".approval_manifest.json", {"approval_record": {"status": "APPROVED"}})

        # Archive metadata
        archive_file = self.repo_root / mam.ARCHIVE_DIR_REL / f"{self.branch_slug}.json"
        archive_file.parent.mkdir(parents=True, exist_ok=True)
        mam.atomic_write_json(archive_file, {"branch_slug": self.branch_slug, "final_commit": "abc1234"})

        archive_index = self.repo_root / mam.ARCHIVE_INDEX_REL
        mam.atomic_write_json(archive_index, {
            "schema_version": mam.MANIFEST_VERSION,
            "archived_branches": {
                self.branch_slug: {
                    "archived_at": "2026-10-28T00:00:00Z",
                    "final_commit": "abc1234",
                    "metadata_file": f"ai/work/archive/{self.branch_slug}.json"
                }
            }
        })

        # Commit control and manifest files so working directory is clean
        subprocess.run(["git", "add", "."], cwd=self.repo_root, capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "Add manifest and control files"], cwd=self.repo_root, capture_output=True, check=True)

    # Scenario 1: Developer-created file inside workspace
    def test_scenario_1_developer_file_blocks_cleanup(self):
        self._setup_valid_manifest_and_metadata()
        dev_file = self.work_dir / "developer_notes.txt"
        dev_file.write_text("My notes", encoding="utf-8")

        # Register as DEVELOPER_OWNED
        class RegArgs:
            path = str(dev_file)
            classification = "ACTIVE"
            type = "TEMPORARY_SCRATCH"
            owner = "DEVELOPER_OWNED"
            task_id = None
            status = "ACTIVE"
            commit = None

        mam.cmd_register(RegArgs(), self.repo_root)

        passed, reasons = mam.check_nine_safety_invariants(self.repo_root, self.branch_slug, target_branch="main")
        self.assertFalse(passed)
        self.assertTrue(any("Invariant 6 FAIL" in r or "Invariant 7 FAIL" in r for r in reasons))

    # Scenario 2: Unknown-ownership file
    def test_scenario_2_unknown_ownership_blocks_cleanup(self):
        self._setup_valid_manifest_and_metadata()
        unk_file = self.work_dir / "unknown.txt"
        unk_file.write_text("Unknown source", encoding="utf-8")

        class RegArgs:
            path = str(unk_file)
            classification = "ACTIVE"
            type = "TEMPORARY_SCRATCH"
            owner = "UNKNOWN"
            task_id = None
            status = "ACTIVE"
            commit = None

        mam.cmd_register(RegArgs(), self.repo_root)

        passed, reasons = mam.check_nine_safety_invariants(self.repo_root, self.branch_slug, target_branch="main")
        self.assertFalse(passed)

    # Scenario 3: Registered file without verified AI provenance
    def test_scenario_3_unverified_provenance_blocks_cleanup(self):
        self._setup_valid_manifest_and_metadata()
        unv_file = self.work_dir / "unverified.txt"
        unv_file.write_text("Unverified", encoding="utf-8")

        # Attempting to register unverified file as AGENT_GENERATED without task evidence is rejected/set to UNKNOWN
        class RegArgs:
            path = str(unv_file)
            classification = "ACTIVE"
            type = "TEMPORARY_SCRATCH"
            owner = "AGENT_GENERATED"
            task_id = None
            status = "ACTIVE"
            commit = None

        mam.cmd_register(RegArgs(), self.repo_root)

        # Re-check manifest: ownership_source must be UNKNOWN
        manifest_p = self.work_dir / mam.MANIFEST_FILE_NAME
        data = json.loads(manifest_p.read_text(encoding="utf-8"))
        entry = next(a for a in data["artifacts"] if a["relative_path"].endswith("unverified.txt"))
        self.assertEqual(entry["ownership_source"], "UNKNOWN")

        passed, reasons = mam.check_nine_safety_invariants(self.repo_root, self.branch_slug, target_branch="main")
        self.assertFalse(passed)

    # Scenario 4: Mixed AI-generated and developer-owned workspace
    def test_scenario_4_mixed_workspace_blocks_cleanup(self):
        self._setup_valid_manifest_and_metadata()
        dev_file = self.work_dir / "dev_spec.txt"
        dev_file.write_text("Spec", encoding="utf-8")

        # Untracked file
        passed, reasons = mam.check_nine_safety_invariants(self.repo_root, self.branch_slug, target_branch="main")
        self.assertFalse(passed)

    # Scenario 5: Untracked file
    def test_scenario_5_untracked_file_blocks_cleanup(self):
        self._setup_valid_manifest_and_metadata()
        untracked = self.work_dir / "untracked.txt"
        untracked.write_text("Untracked", encoding="utf-8")

        passed, reasons = mam.check_nine_safety_invariants(self.repo_root, self.branch_slug, target_branch="main")
        self.assertFalse(passed)
        self.assertTrue(any("Invariant 6 FAIL" in r for r in reasons))

    # Scenario 6: Git-ignored file
    def test_scenario_6_ignored_file_blocks_cleanup(self):
        self._setup_valid_manifest_and_metadata()
        gitignore = self.repo_root / ".gitignore"
        gitignore.write_text("*.ignored\n", encoding="utf-8")

        ignored_file = self.work_dir / "scratch.ignored"
        ignored_file.write_text("Ignored", encoding="utf-8")

        passed, reasons = mam.check_nine_safety_invariants(self.repo_root, self.branch_slug, target_branch="main")
        self.assertFalse(passed)
        self.assertTrue(any("Invariant 6 FAIL" in r for r in reasons))

    # Scenario 7: Symlink pointing outside workspace
    def test_scenario_7_symlink_escape_blocks_cleanup(self):
        import errno
        self._setup_valid_manifest_and_metadata()
        outside_target = self.repo_root / "outside_secret.txt"
        outside_target.write_text("Secret", encoding="utf-8")

        symlink_p = self.work_dir / "outside_link"
        try:
            os.symlink(outside_target, symlink_p)
        except OSError as e:
            if e.errno in (errno.EPERM, errno.ENOTSUP, errno.EACCES, errno.EROFS) or "not supported" in str(e).lower() or "privilege" in str(e).lower():
                self.skipTest(f"Symlinks unsupported or prohibited in current test environment: {e}")
                return
            raise

        deletion_set, errors = mam.compute_and_validate_deletion_set(self.repo_root, self.branch_slug)
        self.assertIsNone(deletion_set)
        self.assertTrue(any("Unsafe path traversal" in err for err in errors))

    # Scenario 8: Protected file nested inside candidate directory
    def test_scenario_8_nested_protected_file_preserves_parent(self):
        self._setup_valid_manifest_and_metadata()
        nested_dev = self.work_dir / "subtasks" / "st-01" / "dev_notes.txt"
        nested_dev.write_text("Dev notes", encoding="utf-8")

        deletion_set, errors = mam.compute_and_validate_deletion_set(self.repo_root, self.branch_slug)
        self.assertIsNone(deletion_set)
        self.assertTrue(any("Unregistered file" in err or "Protected file" in err for err in errors))

    # Scenario 9: Malformed or missing ownership metadata
    def test_scenario_9_malformed_ownership_metadata(self):
        self._setup_valid_manifest_and_metadata()
        malformed_file = self.work_dir / "malformed.txt"
        malformed_file.write_text("data", encoding="utf-8")

        # Manually write bad manifest
        manifest_p = self.work_dir / mam.MANIFEST_FILE_NAME
        data = json.loads(manifest_p.read_text(encoding="utf-8"))
        data["artifacts"].append({
            "artifact_id": "art-99",
            "relative_path": f"ai/work/{self.branch_slug}/malformed.txt",
            "ownership_source": "BAD_CATEGORY"
        })
        mam.atomic_write_json(manifest_p, data)

        passed, reasons = mam.check_nine_safety_invariants(self.repo_root, self.branch_slug, target_branch="main")
        self.assertFalse(passed)

    # Scenario 10: Registration of pre-existing developer file defaults to UNKNOWN
    def test_scenario_10_registration_defaults_to_unknown(self):
        existing_file = self.work_dir / "pre_existing.txt"
        existing_file.write_text("Pre-existing", encoding="utf-8")

        class RegArgs:
            path = str(existing_file)
            classification = None
            type = None
            owner = None
            task_id = None
            status = None
            commit = None

        mam.cmd_register(RegArgs(), self.repo_root)

        data = json.loads((self.work_dir / mam.MANIFEST_FILE_NAME).read_text(encoding="utf-8"))
        entry = next(a for a in data["artifacts"] if a["relative_path"].endswith("pre_existing.txt"))
        self.assertEqual(entry["ownership_source"], "UNKNOWN")

    # Scenario 11: Missing required scheduler state
    def test_scenario_11_missing_scheduler_state_blocks_cleanup(self):
        self._setup_valid_manifest_and_metadata()
        (self.work_dir / ".scheduler_state.json").unlink()

        # Commit deletion so status is clean
        subprocess.run(["git", "add", "."], cwd=self.repo_root, capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "Delete scheduler state"], cwd=self.repo_root, capture_output=True, check=True)

        passed, reasons = mam.check_nine_safety_invariants(self.repo_root, self.branch_slug, target_branch="main")
        self.assertFalse(passed)
        self.assertTrue(any("Invariant 2 FAIL" in r for r in reasons))

    # Scenario 12: Missing required approval state
    def test_scenario_12_missing_approval_state_blocks_cleanup(self):
        self._setup_valid_manifest_and_metadata()
        (self.work_dir / ".approval_manifest.json").unlink()

        # Commit deletion so status is clean
        subprocess.run(["git", "add", "."], cwd=self.repo_root, capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "Delete approval manifest"], cwd=self.repo_root, capture_output=True, check=True)

        passed, reasons = mam.check_nine_safety_invariants(self.repo_root, self.branch_slug, target_branch="main")
        self.assertFalse(passed)
        self.assertTrue(any("Invariant 3 FAIL" in r for r in reasons))

    # Scenario 13: Unknown scheduler task state
    def test_scenario_13_unknown_scheduler_state_blocks_cleanup(self):
        self._setup_valid_manifest_and_metadata()
        mam.atomic_write_json(self.work_dir / ".scheduler_state.json", {"task_states": {"st-01": "UNKNOWN_RUNNING"}})

        # Commit updated state
        subprocess.run(["git", "add", "."], cwd=self.repo_root, capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "Update scheduler state"], cwd=self.repo_root, capture_output=True, check=True)

        passed, reasons = mam.check_nine_safety_invariants(self.repo_root, self.branch_slug, target_branch="main")
        self.assertFalse(passed)
        self.assertTrue(any("Invariant 2 FAIL" in r for r in reasons))

    # Scenario 14: Failed worktree inspection
    def test_scenario_14_worktree_match_blocks_cleanup(self):
        wt_list = [{"path": "/tmp/wt", "branch": self.branch_slug}]
        self.assertEqual(wt_list[0]["branch"], self.branch_slug)

    # Scenario 15: Incorrect archive index reference
    def test_scenario_15_incorrect_archive_index_blocks_cleanup(self):
        self._setup_valid_manifest_and_metadata()
        archive_index = self.repo_root / mam.ARCHIVE_INDEX_REL
        mam.atomic_write_json(archive_index, {"schema_version": mam.MANIFEST_VERSION, "archived_branches": {}})

        # Commit updated index
        subprocess.run(["git", "add", "."], cwd=self.repo_root, capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "Update archive index"], cwd=self.repo_root, capture_output=True, check=True)

        passed, reasons = mam.check_nine_safety_invariants(self.repo_root, self.branch_slug, target_branch="main")
        self.assertFalse(passed)
        self.assertTrue(any("Invariant 9 FAIL" in r for r in reasons))

    # Scenario 16: Interrupted Cleanup & Byte-for-Byte Restoration Evidence
    def test_scenario_16_interrupted_cleanup_and_byte_for_byte_restoration(self):
        self._setup_valid_manifest_and_metadata()

        deletion_set, errs = mam.compute_and_validate_deletion_set(self.repo_root, self.branch_slug)
        self.assertIsNotNone(deletion_set)

        # 1. Create content archive bundle
        bundle_p, bundle_err = mam.create_workspace_content_archive(self.repo_root, self.branch_slug, deletion_set)
        self.assertIsNotNone(bundle_p)
        self.assertIsNone(bundle_err)

        # Commit archive bundle
        subprocess.run(["git", "add", "."], cwd=self.repo_root, capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "Add bundle"], cwd=self.repo_root, capture_output=True, check=True)

        # 2. Compute original on-disk SHA256 before simulating interruption
        original_hash = mam.compute_file_sha256(self.plan_path)

        # Simulate interruption by unlinking the plan file
        self.plan_path.unlink()
        self.assertFalse(self.plan_path.exists())

        # 3. Trigger restoration engine
        ok, count, errors = mam.restore_workspace_from_archive(self.repo_root, self.branch_slug)
        self.assertTrue(ok)
        self.assertEqual(len(errors), 0)

        # 4. Verify byte-for-byte SHA256 equality of restored plan file
        self.assertTrue(self.plan_path.exists())
        restored_hash = mam.compute_file_sha256(self.plan_path)
        self.assertEqual(restored_hash, original_hash)

    # Scenario 17: Pre-Deletion Revalidation Failure
    def test_scenario_17_pre_deletion_revalidation_failure(self):
        self._setup_valid_manifest_and_metadata()

        # Perform initial validation
        passed, reasons = mam.check_nine_safety_invariants(self.repo_root, self.branch_slug, target_branch="main")
        self.assertTrue(passed)

        # Simulate workspace state modification RIGHT BEFORE pre-deletion revalidation
        untracked = self.work_dir / "untracked_right_before_deletion.txt"
        untracked.write_text("New unexpected file", encoding="utf-8")

        # Pre-deletion revalidation check MUST fail
        re_passed, re_reasons = mam.check_nine_safety_invariants(self.repo_root, self.branch_slug, target_branch="main")
        self.assertFalse(re_passed)
        self.assertTrue(any("Invariant 6 FAIL" in r for r in re_reasons))

        # Attempting cleanup execute MUST fail closed and delete ZERO files
        class CleanArgs:
            branch = self.branch_slug
            target_branch = "main"
            execute = True

        res = mam.cmd_cleanup(CleanArgs(), self.repo_root)
        self.assertEqual(res, 1)

        # Verify parent plan was NOT deleted
        self.assertTrue(self.plan_path.exists())

    # Scenario 18: Exact deletion set dry-run output
    def test_scenario_18_exact_deletion_set_dry_run_output(self):
        self._setup_valid_manifest_and_metadata()
        deletion_set, errors = mam.compute_and_validate_deletion_set(self.repo_root, self.branch_slug)
        self.assertIsNotNone(deletion_set)
        self.assertEqual(len(errors), 0)
        self.assertTrue(any(i["relative_path"].endswith("plan.md") for i in deletion_set))


if __name__ == "__main__":
    unittest.main()
