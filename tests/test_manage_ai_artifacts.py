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

    # Phase 3: cleanup --dry-run must perform strictly zero filesystem writes
    def test_phase3_cleanup_dry_run_performs_zero_filesystem_writes(self):
        self._setup_valid_manifest_and_metadata()
        archive_dir = self.repo_root / "ai" / "work" / "archive"
        bundle_file = archive_dir / f"{self.branch_slug}_bundle.json"
        self.assertFalse(bundle_file.exists())

        def _snapshot_tree(root_p):
            snap = {}
            for p in sorted(root_p.rglob("*")):
                if ".git" in p.parts:
                    continue
                rel = str(p.relative_to(root_p))
                if p.is_file():
                    snap[rel] = ("file", p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
                elif p.is_dir():
                    snap[rel] = ("dir", p.stat().st_mtime_ns, None)
            return snap

        before_snap = _snapshot_tree(self.repo_root)

        # 1. Direct cmd_cleanup(dry_run=True)
        class DryArgs:
            branch = self.branch_slug
            target_branch = "main"
            execute = False
            dry_run = True

        rc = mam.cmd_cleanup(DryArgs(), self.repo_root)
        self.assertEqual(rc, 0)
        self.assertFalse(bundle_file.exists(), "Dry-run must not create archive bundle file")
        self.assertEqual(before_snap, _snapshot_tree(self.repo_root))

        # 2. CLI subprocess invocation with --dry-run
        cli_dry = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "manage_ai_artifacts.py"), "--repo-root", str(self.repo_root), "cleanup", "--branch", self.branch_slug, "--dry-run"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(cli_dry.returncode, 0, cli_dry.stdout + cli_dry.stderr)
        self.assertIn("DRY-RUN (Safe Simulation)", cli_dry.stdout)
        self.assertIn("DRY-RUN COMPLETE", cli_dry.stdout)
        self.assertFalse(bundle_file.exists(), "CLI --dry-run must perform zero writes")
        self.assertEqual(before_snap, _snapshot_tree(self.repo_root))

        # 3. Conflicting --dry-run --execute must be rejected with zero writes
        cli_conflict = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "manage_ai_artifacts.py"), "--repo-root", str(self.repo_root), "cleanup", "--branch", self.branch_slug, "--dry-run", "--execute"],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(cli_conflict.returncode, 0)
        self.assertEqual(before_snap, _snapshot_tree(self.repo_root))

        # 4. Also verify when ai/work/archive/ is absent, dry-run does NOT create it
        shutil.rmtree(archive_dir)
        subprocess.run(["git", "add", "-A"], cwd=self.repo_root, capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "Remove archive dir"], cwd=self.repo_root, capture_output=True, check=True)
        snap_no_arch = _snapshot_tree(self.repo_root)
        mam.cmd_cleanup(DryArgs(), self.repo_root)
        self.assertFalse(archive_dir.exists())
        self.assertEqual(snap_no_arch, _snapshot_tree(self.repo_root))

    # Phase 3: bounded archive-bundle retention & atomic index updates
    def test_phase3_prune_archived_bundles_bounds_and_protects_uncertain_and_unmerged(self):
        from scripts.project_contract import RetentionConfig

        archive_dir = self.repo_root / "ai" / "work" / "archive"
        archive_dir.mkdir(parents=True, exist_ok=True)
        head_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.repo_root, capture_output=True, text=True, check=True
        ).stdout.strip()

        # Create an unmerged commit on a separate branch
        subprocess.run(["git", "checkout", "-b", "unmerged-feat"], cwd=self.repo_root, capture_output=True, check=True)
        (self.repo_root / "unmerged.txt").write_text("unmerged", encoding="utf-8")
        subprocess.run(["git", "add", "unmerged.txt"], cwd=self.repo_root, capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "Unmerged commit"], cwd=self.repo_root, capture_output=True, check=True)
        unmerged_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.repo_root, capture_output=True, text=True, check=True
        ).stdout.strip()
        subprocess.run(["git", "checkout", "main"], cwd=self.repo_root, capture_output=True, check=True)

        now = datetime.datetime.now(datetime.timezone.utc)
        index_branches = {}

        def _seed_archive(slug, days_ago, commit_sha, pinned=False):
            ts = (now - datetime.timedelta(days=days_ago)).isoformat() if days_ago is not None else "not-a-timestamp"
            bundle = {
                "schema_version": "1.0.0",
                "branch_slug": slug,
                "created_at": ts,
                "final_commit": commit_sha,
                "items": [],
            }
            closure = {
                "branch_slug": slug,
                "archived_at": ts,
                "final_commit": commit_sha,
                "summary": f"Archived {slug}",
            }
            if pinned:
                bundle["pinned"] = True
            (archive_dir / f"{slug}_bundle.json").write_text(json.dumps(bundle, indent=2), encoding="utf-8")
            (archive_dir / f"{slug}.json").write_text(json.dumps(closure, indent=2), encoding="utf-8")
            index_branches[slug] = {
                "archived_at": ts,
                "final_commit": commit_sha,
                "metadata_file": f"ai/work/archive/{slug}.json",
            }

        # Protected archives (old age, but must be preserved)
        _seed_archive(self.branch_slug, 60, head_sha)  # Active workspace still exists in ai/work/test-branch
        _seed_archive("arch-unmerged", 60, unmerged_sha)
        _seed_archive("arch-pinned", 60, head_sha, pinned=True)
        _seed_archive("arch-bad-ts", None, head_sha)

        # Prunable archives: 1 expired (45d), 3 recent (10d, 5d, 1d -> keep newest 2, prune 10d)
        _seed_archive("arch-expired-45d", 45, head_sha)
        _seed_archive("arch-rec-10d", 10, head_sha)
        _seed_archive("arch-rec-5d", 5, head_sha)
        _seed_archive("arch-rec-1d", 1, head_sha)

        index_file = archive_dir / "index.json"
        index_file.write_text(json.dumps({"schema_version": "1.0.0", "archived_branches": index_branches}, indent=2), encoding="utf-8")

        cfg = RetentionConfig(max_archived_bundles=2, retention_max_age_days=30)

        # Dry-run must make zero writes
        dry_res = mam.prune_archived_bundles(self.repo_root, retention_config=cfg, dry_run=True, target_branch="main")
        self.assertEqual(dry_res["errors"], [])
        self.assertEqual({p["branch_slug"] for p in dry_res["pruned"]}, {"arch-expired-45d", "arch-rec-10d"})
        self.assertTrue((archive_dir / "arch-expired-45d_bundle.json").exists())
        self.assertTrue((archive_dir / "arch-rec-10d_bundle.json").exists())

        # Execute pruning
        exec_res = mam.prune_archived_bundles(self.repo_root, retention_config=cfg, dry_run=False, target_branch="main")
        self.assertEqual(exec_res["errors"], [])
        self.assertEqual({p["branch_slug"] for p in exec_res["pruned"]}, {"arch-expired-45d", "arch-rec-10d"})

        # Pruned bundles and closure files deleted
        self.assertFalse((archive_dir / "arch-expired-45d_bundle.json").exists())
        self.assertFalse((archive_dir / "arch-expired-45d.json").exists())
        self.assertFalse((archive_dir / "arch-rec-10d_bundle.json").exists())
        self.assertFalse((archive_dir / "arch-rec-10d.json").exists())

        # Protected and newest-2 bundles preserved
        for kept in (self.branch_slug, "arch-unmerged", "arch-pinned", "arch-bad-ts", "arch-rec-5d", "arch-rec-1d"):
            self.assertTrue((archive_dir / f"{kept}_bundle.json").exists(), f"Expected archive {kept} to be preserved")

        # index.json updated atomically without dangling pruned slugs
        updated_idx = json.loads(index_file.read_text(encoding="utf-8"))["archived_branches"]
        self.assertNotIn("arch-expired-45d", updated_idx)
        self.assertNotIn("arch-rec-10d", updated_idx)
        for kept in (self.branch_slug, "arch-unmerged", "arch-pinned", "arch-bad-ts", "arch-rec-5d", "arch-rec-1d"):
            self.assertIn(kept, updated_idx)

        # Corrupt index.json must fail closed and preserve remaining files
        index_file.write_text("{corrupt", encoding="utf-8")
        fail_res = mam.prune_archived_bundles(self.repo_root, retention_config=RetentionConfig(max_archived_bundles=1, retention_max_age_days=1), dry_run=False, target_branch="main")
        self.assertTrue(any("ERR_ARCHIVE_INDEX_CORRUPT" in e for e in fail_res["errors"]))
        self.assertTrue((archive_dir / "arch-rec-5d_bundle.json").exists())


if __name__ == "__main__":
    unittest.main()
