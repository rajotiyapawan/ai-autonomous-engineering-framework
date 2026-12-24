# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Engineering Platform v2.0 — Unit Tests for Plan Materializer Engine (Phase 2)

Tests materialize_plan.py parsing, validation, DAG dependency checking,
path normalization, security invariants, and TaskScheduler compatibility.
"""

import unittest
import tempfile
import shutil
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.materialize_plan import materialize_plan, PlanMaterializerError
from scripts.schedule_task_dag import TaskScheduler, parse_subtask_plan_metadata_full


class TestPlanMaterializer(unittest.TestCase):
    """
    Comprehensive test suite for Plan Materializer Engine (Phase 2).
    """

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.repo_root = Path(self.tmpdir)
        self.branch_slug = "test-feature-slug"
        self.work_dir = self.repo_root / "ai" / "work" / self.branch_slug
        self.work_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_01_two_independent_and_one_dependent_subtask(self):
        """1. Materializes 2 Category A independent subtasks and 1 Category B dependent subtask."""
        plan_content = """# Implementation Plan

## Proposed Changes

### Subtask st-01 (Create Data Model)
- Category: Category A (Independent)
- Depends On: None
- Allowed Files: app/src/main/java/com/example/Model.kt
- Forbidden Files: None
- Verification Commands:
  - python3 -c "from pathlib import Path; assert Path('app/src/main/java/com/example/Model.kt').exists()"

### Subtask st-02 (Create Repository Interface)
- Category: Category A (Independent)
- Depends On: None
- Allowed Files: app/src/main/java/com/example/Repository.kt
- Forbidden Files: None
- Verification Commands:
  - python3 -c "from pathlib import Path; assert Path('app/src/main/java/com/example/Repository.kt').exists()"

### Subtask st-03 (Implement Service)
- Category: Category B (Dependent)
- Depends On: st-01
- Allowed Files: app/src/main/java/com/example/Service.kt
- Forbidden Files: None
- Verification Commands:
  - python3 -c "from pathlib import Path; assert Path('app/src/main/java/com/example/Service.kt').exists()"
"""
        plan_file = self.work_dir / "plan.md"
        plan_file.write_text(plan_content, encoding="utf-8")

        res = materialize_plan(plan_file=plan_file, branch_slug=self.branch_slug, repo_root=self.repo_root)
        self.assertTrue(res["success"])
        self.assertEqual(len(res["materialized_subtasks"]), 3)

        # Check subtask plan files on disk
        st01_plan = self.work_dir / "subtasks" / "st-01" / "plan.md"
        st02_plan = self.work_dir / "subtasks" / "st-02" / "plan.md"
        st03_plan = self.work_dir / "subtasks" / "st-03" / "plan.md"

        self.assertTrue(st01_plan.exists())
        self.assertTrue(st02_plan.exists())
        self.assertTrue(st03_plan.exists())

        meta01 = parse_subtask_plan_metadata_full(st01_plan)
        meta02 = parse_subtask_plan_metadata_full(st02_plan)
        meta03 = parse_subtask_plan_metadata_full(st03_plan)

        self.assertEqual(meta01["depends_on"], [])
        self.assertEqual(meta02["depends_on"], [])
        self.assertEqual(meta03["depends_on"], ["st-01"])

    def test_02_correct_directory_structure(self):
        """2. Verifies subtasks are placed in ai/work/<branch-slug>/subtasks/<subtask-id>/plan.md."""
        plan_content = """# Plan

## Proposed Changes

### Subtask st-alpha (Task Alpha)
- Category: Category A
- Allowed Files: src/Alpha.kt
- Verification Commands:
  - echo alpha
"""
        plan_file = self.work_dir / "plan.md"
        plan_file.write_text(plan_content, encoding="utf-8")

        res = materialize_plan(plan_file=plan_file, branch_slug=self.branch_slug, repo_root=self.repo_root)
        self.assertTrue(res["success"])

        expected_file = self.work_dir / "subtasks" / "st-alpha" / "plan.md"
        self.assertTrue(expected_file.exists())

    def test_03_category_a_b_c_d_metadata(self):
        """3. Category A/B/C/D metadata categories are correctly parsed and emitted."""
        plan_content = """# Plan

## Proposed Changes

### Subtask st-a (Cat A)
- Category: Category A (Independent)
- Allowed Files: src/A.kt

### Subtask st-b (Cat B)
- Category: Category B (Dependent)
- Depends On: st-a
- Allowed Files: src/B.kt

### Subtask st-c (Cat C)
- Category: Category C (Complex Integration)
- Depends On: st-b
- Allowed Files: src/C.kt

### Subtask st-d (Cat D)
- Category: Category D (Manual/Operator)
- Depends On: st-c
- Allowed Files: src/D.kt
"""
        plan_file = self.work_dir / "plan.md"
        plan_file.write_text(plan_content, encoding="utf-8")

        res = materialize_plan(plan_file=plan_file, branch_slug=self.branch_slug, repo_root=self.repo_root)
        self.assertTrue(res["success"])

        subtasks_dir = self.work_dir / "subtasks"
        meta_a = parse_subtask_plan_metadata_full(subtasks_dir / "st-a" / "plan.md")
        meta_b = parse_subtask_plan_metadata_full(subtasks_dir / "st-b" / "plan.md")
        meta_c = parse_subtask_plan_metadata_full(subtasks_dir / "st-c" / "plan.md")
        meta_d = parse_subtask_plan_metadata_full(subtasks_dir / "st-d" / "plan.md")

        self.assertIn("Category A", meta_a["category"])
        self.assertIn("Category B", meta_b["category"])
        self.assertIn("Category C", meta_c["category"])
        self.assertIn("Category D", meta_d["category"])

    def test_04_allowed_files_and_forbidden_files(self):
        """4. Allowed files and forbidden files lists are normalized and preserved."""
        plan_content = """# Plan

## Proposed Changes

### Subtask st-files (File Isolation Test)
- Category: Category A
- Allowed Files:
  - app/src/main/java/com/example/FileOne.kt
  - app/src/main/java/com/example/FileTwo.kt
- Forbidden Files:
  - app/src/main/java/com/example/Secret.kt
"""
        plan_file = self.work_dir / "plan.md"
        plan_file.write_text(plan_content, encoding="utf-8")

        res = materialize_plan(plan_file=plan_file, branch_slug=self.branch_slug, repo_root=self.repo_root)
        self.assertTrue(res["success"])

        meta = parse_subtask_plan_metadata_full(self.work_dir / "subtasks" / "st-files" / "plan.md")
        self.assertIn("app/src/main/java/com/example/FileOne.kt", meta["allowed_files"])
        self.assertIn("app/src/main/java/com/example/FileTwo.kt", meta["allowed_files"])
        self.assertIn("app/src/main/java/com/example/Secret.kt", meta["forbidden_files"])

    def test_05_dependencies_parsing(self):
        """5. Dependencies (Depends On) list is parsed correctly."""
        plan_content = """# Plan

## Proposed Changes

### Subtask st-parent1 (Parent 1)
- Category: Category A
- Allowed Files: src/P1.kt

### Subtask st-parent2 (Parent 2)
- Category: Category A
- Allowed Files: src/P2.kt

### Subtask st-child (Child)
- Category: Category B
- Depends On: st-parent1, st-parent2
- Allowed Files: src/Child.kt
"""
        plan_file = self.work_dir / "plan.md"
        plan_file.write_text(plan_content, encoding="utf-8")

        res = materialize_plan(plan_file=plan_file, branch_slug=self.branch_slug, repo_root=self.repo_root)
        self.assertTrue(res["success"])

        meta = parse_subtask_plan_metadata_full(self.work_dir / "subtasks" / "st-child" / "plan.md")
        self.assertEqual(sorted(meta["depends_on"]), ["st-parent1", "st-parent2"])

    def test_06_verification_commands_parsing(self):
        """6. Verification commands are extracted and formatted."""
        plan_content = """# Plan

## Proposed Changes

### Subtask st-ver (Ver Test)
- Category: Category A
- Allowed Files: src/Ver.kt
- Verification Commands:
  - `./gradlew test --tests "com.example.VerTest"`
  - `python3 -c "import os; assert os.path.exists('src/Ver.kt')"`
"""
        plan_file = self.work_dir / "plan.md"
        plan_file.write_text(plan_content, encoding="utf-8")

        res = materialize_plan(plan_file=plan_file, branch_slug=self.branch_slug, repo_root=self.repo_root)
        self.assertTrue(res["success"])

        meta = parse_subtask_plan_metadata_full(self.work_dir / "subtasks" / "st-ver" / "plan.md")
        self.assertTrue(len(meta["verification_commands"]) >= 1)

    def test_07_missing_mandatory_metadata_fails_closed(self):
        """7. Missing mandatory metadata (no allowed files or empty section) fails closed."""
        plan_content = """# Plan

## Proposed Changes

### Subtask st-bad (Bad Task)
- Category: Category A
"""
        plan_file = self.work_dir / "plan.md"
        plan_file.write_text(plan_content, encoding="utf-8")

        with self.assertRaises(PlanMaterializerError) as ctx:
            materialize_plan(plan_file=plan_file, branch_slug=self.branch_slug, repo_root=self.repo_root)
        self.assertIn("ERR_SUBTASK_ALLOWED_FILES_MISSING", str(ctx.exception))

    def test_08_duplicate_subtask_ids_fails_closed(self):
        """8. Duplicate subtask IDs in the same plan raises ERR_DUPLICATE_SUBTASK_ID."""
        plan_content = """# Plan

## Proposed Changes

### Subtask st-dup (Task 1)
- Category: Category A
- Allowed Files: src/A.kt

### Subtask st-dup (Task 2 Duplicate)
- Category: Category A
- Allowed Files: src/B.kt
"""
        plan_file = self.work_dir / "plan.md"
        plan_file.write_text(plan_content, encoding="utf-8")

        with self.assertRaises(PlanMaterializerError) as ctx:
            materialize_plan(plan_file=plan_file, branch_slug=self.branch_slug, repo_root=self.repo_root)
        self.assertIn("ERR_DUPLICATE_SUBTASK_ID", str(ctx.exception))

    def test_09_invalid_or_nonexistent_dependencies_fails_closed(self):
        """9. Referencing an undeclared subtask in Depends On raises ERR_INVALID_DEPENDENCY."""
        plan_content = """# Plan

## Proposed Changes

### Subtask st-01 (Task 1)
- Category: Category B
- Depends On: st-nonexistent
- Allowed Files: src/A.kt
"""
        plan_file = self.work_dir / "plan.md"
        plan_file.write_text(plan_content, encoding="utf-8")

        with self.assertRaises(PlanMaterializerError) as ctx:
            materialize_plan(plan_file=plan_file, branch_slug=self.branch_slug, repo_root=self.repo_root)
        self.assertIn("ERR_INVALID_DEPENDENCY", str(ctx.exception))

    def test_10_dependency_cycles_fails_closed(self):
        """10. Dependency cycle (st-01 -> st-02 -> st-01) raises ERR_DEPENDENCY_CYCLE."""
        plan_content = """# Plan

## Proposed Changes

### Subtask st-01 (Task 1)
- Category: Category B
- Depends On: st-02
- Allowed Files: src/A.kt

### Subtask st-02 (Task 2)
- Category: Category B
- Depends On: st-01
- Allowed Files: src/B.kt
"""
        plan_file = self.work_dir / "plan.md"
        plan_file.write_text(plan_content, encoding="utf-8")

        with self.assertRaises(PlanMaterializerError) as ctx:
            materialize_plan(plan_file=plan_file, branch_slug=self.branch_slug, repo_root=self.repo_root)
        self.assertIn("ERR_DEPENDENCY_CYCLE", str(ctx.exception))

    def test_11_invalid_branch_slug_fails_closed(self):
        """11. Invalid branch slug with whitespace or unsafe characters raises ERR_BRANCH_SLUG_INVALID."""
        plan_content = """# Plan

## Proposed Changes

### Subtask st-01 (Task 1)
- Category: Category A
- Allowed Files: src/A.kt
"""
        plan_file = self.work_dir / "plan.md"
        plan_file.write_text(plan_content, encoding="utf-8")

        with self.assertRaises(PlanMaterializerError) as ctx:
            materialize_plan(plan_file=plan_file, branch_slug="invalid branch slug!", repo_root=self.repo_root)
        self.assertIn("ERR_BRANCH_SLUG_INVALID", str(ctx.exception))

    def test_12_path_traversal_attempts_fails_closed(self):
        """12. Subtask ID or metadata containing path traversal raises ERR_PATH_TRAVERSAL_ATTEMPT."""
        plan_content = """# Plan

## Proposed Changes

### Subtask st-01/../escaped (Malicious Task ID)
- Category: Category A
- Allowed Files: src/A.kt
"""
        plan_file = self.work_dir / "plan.md"
        plan_file.write_text(plan_content, encoding="utf-8")

        with self.assertRaises(PlanMaterializerError) as ctx:
            materialize_plan(plan_file=plan_file, branch_slug=self.branch_slug, repo_root=self.repo_root)
        self.assertIn("ERR_PATH_TRAVERSAL_ATTEMPT", str(ctx.exception))

    def test_13_existing_subtask_collision_fails_closed(self):
        """13. Existing subtask directory without overwrite flag raises ERR_SUBTASK_COLLISION."""
        plan_content = """# Plan

## Proposed Changes

### Subtask st-existing (Collision Task)
- Category: Category A
- Allowed Files: src/A.kt
"""
        plan_file = self.work_dir / "plan.md"
        plan_file.write_text(plan_content, encoding="utf-8")

        # Pre-create collision subtask plan
        st_dir = self.work_dir / "subtasks" / "st-existing"
        st_dir.mkdir(parents=True, exist_ok=True)
        (st_dir / "plan.md").write_text("# Existing plan\n", encoding="utf-8")

        with self.assertRaises(PlanMaterializerError) as ctx:
            materialize_plan(plan_file=plan_file, branch_slug=self.branch_slug, repo_root=self.repo_root, overwrite=False)
        self.assertIn("ERR_SUBTASK_COLLISION", str(ctx.exception))

    def test_14_malformed_markdown_sections_fails_closed(self):
        """14. Malformed markdown without Proposed Changes section raises ERR_PLAN_MALFORMED."""
        plan_content = """# Plan

No proposed changes header here.
Just random text.
"""
        plan_file = self.work_dir / "plan.md"
        plan_file.write_text(plan_content, encoding="utf-8")

        with self.assertRaises(PlanMaterializerError) as ctx:
            materialize_plan(plan_file=plan_file, branch_slug=self.branch_slug, repo_root=self.repo_root)
        self.assertIn("ERR_PLAN_MALFORMED", str(ctx.exception))

    def test_15_preservation_of_preexisting_files(self):
        """15. Materializer leaves pre-existing non-subtask files untouched."""
        plan_content = """# Plan

## Proposed Changes

### Subtask st-01 (Task 1)
- Category: Category A
- Allowed Files: src/A.kt
"""
        plan_file = self.work_dir / "plan.md"
        plan_file.write_text(plan_content, encoding="utf-8")

        # Pre-existing non-colliding developer file
        dev_note = self.work_dir / "developer_notes.txt"
        dev_note.write_text("Do not modify me!\n", encoding="utf-8")

        res = materialize_plan(plan_file=plan_file, branch_slug=self.branch_slug, repo_root=self.repo_root)
        self.assertTrue(res["success"])

        # Developer note must be preserved unchanged
        self.assertTrue(dev_note.exists())
        self.assertEqual(dev_note.read_text(encoding="utf-8"), "Do not modify me!\n")

    def test_16_integration_with_task_scheduler(self):
        """16. Integration verification: TaskScheduler discovers materialized subtasks and evaluates DAG waves."""
        plan_content = """# Implementation Plan

## Proposed Changes

### Subtask st-01 (Create Data Model)
- Category: Category A (Independent)
- Depends On: None
- Allowed Files: app/src/main/java/com/example/Model.kt
- Verification Commands:
  - python3 -c "import os; assert True"

### Subtask st-02 (Create Repository Interface)
- Category: Category A (Independent)
- Depends On: None
- Allowed Files: app/src/main/java/com/example/Repository.kt
- Verification Commands:
  - python3 -c "import os; assert True"

### Subtask st-03 (Implement Service)
- Category: Category B (Dependent)
- Depends On: st-01
- Allowed Files: app/src/main/java/com/example/Service.kt
- Verification Commands:
  - python3 -c "import os; assert True"
"""
        # Init git repo in tmpdir so TaskScheduler can query HEAD
        import subprocess
        subprocess.run(["git", "init"], cwd=self.repo_root, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.repo_root, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=self.repo_root, check=True, capture_output=True)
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
            target.write_text(f"# {target.name}\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md", *gov_files], cwd=self.repo_root, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=self.repo_root, check=True, capture_output=True)

        plan_file = self.work_dir / "plan.md"
        plan_file.write_text(plan_content, encoding="utf-8")

        res = materialize_plan(plan_file=plan_file, branch_slug=self.branch_slug, repo_root=self.repo_root)
        self.assertTrue(res["success"])

        # Instantiate TaskScheduler against materialized subtasks
        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=self.branch_slug, max_workers=2)
        test_secret = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        scheduler._test_user_secret = test_secret
        scheduler._verification_token = bytes.fromhex(test_secret)
        graph = scheduler._build_dag_graph()

        self.assertEqual(set(graph.keys()), {"st-01", "st-02", "st-03"})
        self.assertEqual(graph["st-01"], [])
        self.assertEqual(graph["st-02"], [])
        self.assertEqual(graph["st-03"], ["st-01"])

        # Sign approval manifest for materialized subtasks
        import io
        from scripts.review_plan import init_plan_review
        from scripts.schedule_task_dag import init_baseline_manifest, sign_manifest_with_user_confirmation, compute_iad_document_hash
        init_baseline_manifest(scheduler.work_dir, self.repo_root)
        review_path, review_err = init_plan_review(scheduler.work_dir, self.repo_root, reviewer="Test Reviewer")
        self.assertIsNone(review_err)
        review_path.write_text(
            review_path.read_text(encoding="utf-8").replace("`PENDING`", "`READY_FOR_APPROVAL`", 1),
            encoding="utf-8",
        )
        iad_hash = compute_iad_document_hash(scheduler.work_dir)
        challenge = f"APPROVE {iad_hash[:8]}"
        sign_manifest_with_user_confirmation(
            work_dir=scheduler.work_dir,
            user_secret="0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
            interactive=False,
            input_stream=io.StringIO(f"{challenge}\n"),
            output_stream=io.StringIO(),
            confirmation_phrase=challenge,
            repo_root=self.repo_root,
            branch_slug=self.branch_slug,
            max_workers=2
        )

        # Evaluate wave 1 scheduling
        wave1 = scheduler.schedule_next_wave()
        ready_ids = [t["task_id"] for t in wave1.get("ready_queue", [])]

        # st-01 and st-02 (Category A) should be ready
        self.assertIn("st-01", ready_ids)
        self.assertIn("st-02", ready_ids)
        # st-03 (Category B depending on st-01) should NOT be ready yet
        self.assertNotIn("st-03", ready_ids)

    def test_17_materialized_subtasks_pass_platform_validator_parity(self):
        """17. Canonical header parity: materialized subtask plans pass validate_subtask_plan_file and metadata parsers agree."""
        from scripts.validate_platform_state import (
            REQUIRED_SUBTASK_PLAN_HEADERS,
            parse_subtask_plan_metadata,
            validate_subtask_plan_file,
        )

        plan_content = """# Implementation Plan

## Proposed Changes

### Subtask st-01 (Build Parser)
- Goal: Implement canonical parser module
- Category: Category A (Independent)
- Depends On: None
- Allowed Files:
  - src/parser.py
  - src/utils.py
- Forbidden Files: None
- Workspace Isolation Strategy: Git worktree
- Verification Commands:
  - python3 -m unittest tests.test_parser -v

### Subtask st-02 (Build CLI)
- Goal: Wire parser into CLI entrypoint
- Category: Category B (Contract-Dependent)
- Depends On: st-01
- Allowed Files: src/cli.py
- Forbidden Files:
  - secrets/config.json
- Workspace Isolation Strategy: Git worktree
- Verification Commands:
  - python3 -m unittest tests.test_cli -v

## Task Decomposition & Parallelization Strategy
- **Selected Execution Strategy**: `GOVERNED_MULTI_SUBTASK_EXECUTION`
- **Proposed Subtask Count**: 2

## Approval Log
- Approved for testing
"""
        plan_file = self.work_dir / "plan.md"
        plan_file.write_text(plan_content, encoding="utf-8")

        res = materialize_plan(plan_file=plan_file, branch_slug=self.branch_slug, repo_root=self.repo_root)
        self.assertTrue(res["success"])

        for st_id in ("st-01", "st-02"):
            st_plan = self.work_dir / "subtasks" / st_id / "plan.md"
            errors = validate_subtask_plan_file(st_plan, self.repo_root)
            self.assertEqual(errors, [], f"Validator errors for {st_id}: {errors}")

            content = st_plan.read_text(encoding="utf-8")
            for header in REQUIRED_SUBTASK_PLAN_HEADERS:
                self.assertIn(f"## {header}", content)

            full_meta = parse_subtask_plan_metadata_full(st_plan)
            val_meta = parse_subtask_plan_metadata(st_plan)
            self.assertEqual(full_meta["category"], val_meta["category"])
            self.assertEqual(full_meta["depends_on"], val_meta["depends_on"])
            self.assertEqual(full_meta["allowed_files"], val_meta["allowed_files"])
            self.assertEqual(full_meta["workspace_isolation"], val_meta["workspace_isolation"])

        meta2 = parse_subtask_plan_metadata_full(self.work_dir / "subtasks" / "st-02" / "plan.md")
        self.assertEqual(meta2["verification_commands"], ["python3 -m unittest tests.test_cli -v"])
        self.assertEqual(meta2["forbidden_files"], ["secrets/config.json"])


if __name__ == "__main__":
    unittest.main()
