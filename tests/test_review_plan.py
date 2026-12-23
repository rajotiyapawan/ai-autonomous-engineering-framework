# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Focused unit, safety, and integration tests for interactive file-based
implementation plan review (`scripts/review_plan.py`).
"""

import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import approve_plan, manage_ai_artifacts, review_plan, validate_platform_state
from scripts.schedule_task_dag import (
    TaskScheduler,
    compute_iad_document_hash,
    generate_iad_document,
    sign_manifest_with_user_confirmation,
)

TEST_HEX_SECRET = "a" * 64


class _ApprovalChallengeInput:
    """Feeds the exact displayed `APPROVE <prefix>` challenge back into stdin."""

    def __init__(self, output_stream: io.StringIO):
        self.output_stream = output_stream

    def readline(self) -> str:
        output = self.output_stream.getvalue()
        marker = "Approval Context:"
        if marker not in output:
            raise AssertionError("Approval context digest missing before prompt")
        ctx_hash = output.split(marker, 1)[1].strip().splitlines()[0].strip()
        return f"APPROVE {ctx_hash[:8]}\n"


def _seed_canonical_workspace(root: Path, branch_slug: str = "feat-review") -> Path:
    """Creates a minimal valid Git repo with all 7 canonical governance sources and plan.md."""
    (root / "AI_RULES.md").write_text("# AI Rules\n", encoding="utf-8")
    (root / "PLATFORM.md").write_text("# Platform\n", encoding="utf-8")
    ai_core = root / "ai" / "core"
    ai_core.mkdir(parents=True, exist_ok=True)
    for name in ("orchestrator.md", "context.md", "safety.md", "production-code.md", "definition-of-done.md"):
        (ai_core / name).write_text(f"# {name}\n", encoding="utf-8")

    work_dir = root / "ai" / "work" / branch_slug
    work_dir.mkdir(parents=True, exist_ok=True)
    plan_text = """# Implementation Plan - Review Test

## Goal
- Add reviewed feature safely.

## Out of Scope
- None.

## Baseline (pre-existing changes)
- Clean.

## Proposed Changes
| file or area | what changes | why |
| :--- | :--- | :--- |
| `src/app.py` | Add feature | Required |

## Task Decomposition & Parallelization Strategy
Sequential single-file change.

## Production Changes
| file path | module / class / function / symbol | new or existing | operation (add/modify/remove) | change & reason | why not avoidable | behavior impact |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `src/app.py` | `run()` | existing | modify | Add feature | Required | Returns updated value |

## Found, Not Changed
- None.

## Ask-First Items
- None.

## Testing Plan & Proof-of-Failure Log
- Run unit tests.

## Risks & Open Questions
- None.

## Phased Execution Plan
- Phase 1: Pending.

## Approval Log
- 2026-12-23T00:00:00Z - Plan presented to User. Status: Pending Approval.
"""
    (work_dir / "plan.md").write_text(plan_text, encoding="utf-8")

    st_dir = work_dir / "subtasks" / "st-01"
    st_dir.mkdir(parents=True, exist_ok=True)
    (st_dir / "plan.md").write_text(
        """# Subtask Plan - st-01

## Goal
Update src/app.py

## Category
Independent

## Depends On
- None

## Allowed Files
- `src/app.py`

## Forbidden Files
- None

## Workspace Isolation Strategy
Git worktree

## Verification Commands
- `python3 -c "print('ok')"`
""",
        encoding="utf-8",
    )

    subprocess.run(["git", "init", "-b", branch_slug], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "seed"], cwd=root, check=True, capture_output=True)
    return work_dir


def _set_review_ready(review_path: Path, work_dir: Path, decision: str = "READY_FOR_APPROVAL") -> None:
    plan_sha, plan_err = review_plan.compute_canonical_plan_sha256(work_dir / "plan.md")
    assert plan_err is None and plan_sha
    iad_sha, iad_err = review_plan.compute_current_iad_sha256(work_dir)
    assert iad_err is None and iad_sha
    text = review_path.read_text(encoding="utf-8")
    text = re.sub(r"(- \*\*Target Plan SHA-256\*\*: )`[^`]*`", rf"\1`{plan_sha}`", text)
    text = re.sub(r"(- \*\*Target IAD SHA-256\*\*: )`[^`]*`", rf"\1`{iad_sha}`", text)
    text = re.sub(r"(- \*\*Review Decision\*\*: )`[^`]*`", rf"\1`{decision}`", text)
    review_path.write_text(text, encoding="utf-8")


class TestInteractivePlanReview(unittest.TestCase):
    def test_01_init_creates_review_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            work_dir = _seed_canonical_workspace(root)

            created, err = review_plan.init_plan_review(work_dir, root, reviewer="Alice")
            self.assertIsNone(err)
            self.assertEqual(created, work_dir / "plan_review.md")
            original = created.read_text(encoding="utf-8")
            self.assertIn("`PENDING`", original)
            self.assertIn("`Alice`", original)
            # init must not write implementation_approval_document.md
            self.assertFalse((work_dir / "implementation_approval_document.md").exists())

            created.write_text(original + "\n# human note\n", encoding="utf-8")
            second, second_err = review_plan.init_plan_review(work_dir, root, reviewer="Bob")
            self.assertIsNone(second)
            self.assertIn("ERR_PLAN_REVIEW_EXISTS", second_err)
            self.assertIn("# human note", created.read_text(encoding="utf-8"))

    def test_02_check_summary_and_diff_are_strictly_read_only(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            work_dir = _seed_canonical_workspace(root)
            review_path, err = review_plan.init_plan_review(work_dir, root, reviewer="Alice")
            self.assertIsNone(err)
            snap_path, snap_err = review_plan.snapshot_plan(work_dir, root)
            self.assertIsNone(snap_err)
            self.assertTrue(snap_path.exists())

            before = {
                str(p.relative_to(work_dir)): (p.stat().st_mtime_ns, p.read_bytes())
                for p in sorted(work_dir.rglob("*"))
                if p.is_file()
            }
            self.assertEqual(
                review_plan.main(["check", "--repo-root", str(root), "--branch-slug", "feat-review", "--json"]),
                2,
            )
            self.assertEqual(
                review_plan.main(["summary", "--repo-root", str(root), "--branch-slug", "feat-review"]),
                2,
            )
            self.assertEqual(
                review_plan.main(["diff", "--repo-root", str(root), "--branch-slug", "feat-review"]),
                0,
            )
            after = {
                str(p.relative_to(work_dir)): (p.stat().st_mtime_ns, p.read_bytes())
                for p in sorted(work_dir.rglob("*"))
                if p.is_file()
            }
            self.assertEqual(before, after)
            self.assertFalse((work_dir / "implementation_approval_document.md").exists())
            self.assertFalse((work_dir / ".approval_manifest.json").exists())

    def test_03_forbidden_flags_rejected(self):
        for flag in ("--approve", "--sign", "--resolve", "--overwrite", "--skip-review"):
            with self.assertRaises(SystemExit) as ctx:
                review_plan.main(["check", flag])
            self.assertNotEqual(ctx.exception.code, 0)

    def test_04_malformed_review_inputs_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            work_dir = _seed_canonical_workspace(root)
            plan_sha, _ = review_plan.compute_canonical_plan_sha256(work_dir / "plan.md")
            iad_sha, _ = review_plan.compute_current_iad_sha256(work_dir)
            base = f"""# Plan Review

- **Plan Path**: `plan.md`
- **Plan Revision**: 1
- **Target Plan SHA-256**: `{plan_sha}`
- **Target IAD SHA-256**: `{iad_sha}`
- **Review Decision**: `READY_FOR_APPROVAL`
- **Reviewer**: `Alice`
- **Updated UTC**: `2026-12-23T00:00:00Z`

## Comments
"""
            cases = [
                base.replace("`plan.md`", "`../plan.md`"),
                base.replace("`READY_FOR_APPROVAL`", "`APPROVED`"),
                base.replace("**Plan Revision**: 1", "**Plan Revision**: 0"),
                base.replace("2026-12-23T00:00:00Z", "2026-12-23T00:00:00"),
                base + "\n### BAD-ID\n- **Status**: `OPEN`\n",
                base + "\n### C-001\n- **Status**: `OPEN`\n- **Type**: `CHANGE_REQUEST`\n- **Severity**: `BLOCKING`\n- **Target**: `general`\n- **Plan Revision**: 1\n- **Author**: `human`\n- **Comment**: First\n\n### C-001\n- **Status**: `RESOLVED`\n- **Type**: `NOTE`\n- **Severity**: `ADVISORY`\n- **Target**: `general`\n- **Plan Revision**: 1\n- **Author**: `human`\n- **Comment**: Dup\n",
                base + "\n### C-001\n- **Status**: `ADDRESSED`\n- **Type**: `CHANGE_REQUEST`\n- **Severity**: `BLOCKING`\n- **Target**: `general`\n- **Plan Revision**: 1\n- **Author**: `human`\n- **Comment**: Missing response\n",
                base + "\n### C-001\n- **Status**: `DEFERRED`\n- **Type**: `RISK`\n- **Severity**: `ADVISORY`\n- **Target**: `general`\n- **Plan Revision**: 1\n- **Author**: `human`\n- **Comment**: Missing rationale\n",
                base + "\n### C-001\n- **Status**: `RESOLVED`\n- **Type**: `NOTE`\n- **Severity**: `ADVISORY`\n- **Target**: `L5-L2`\n- **Plan Revision**: 1\n- **Author**: `human`\n- **Comment**: Inverted line range\n",
                base + "\n### C-001\n- **Status**: `RESOLVED`\n- **Type**: `NOTE`\n- **Severity**: `ADVISORY`\n- **Target**: `general`\n- **Plan Revision**: 2\n- **Author**: `human`\n- **Comment**: Revision exceeds header\n",
                base + "\n<!-- unclosed comment\n",
            ]
            for idx, payload in enumerate(cases):
                with self.subTest(case=idx):
                    parsed, errs = review_plan.parse_plan_review(payload)
                    self.assertIsNone(parsed)
                    self.assertTrue(any("ERR_PLAN_REVIEW_MALFORMED" in e for e in errs), errs)

    def test_05_comment_lifecycle_and_e2e_approval(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            work_dir = _seed_canonical_workspace(root)
            review_path, err = review_plan.init_plan_review(work_dir, root, reviewer="Alice")
            self.assertIsNone(err)

            plan_sha_1, _ = review_plan.compute_canonical_plan_sha256(work_dir / "plan.md")
            iad_sha_1, _ = review_plan.compute_current_iad_sha256(work_dir)
            # Human leaves BLOCKING change request and an ADVISORY note.
            review_path.write_text(
                f"""# Plan Review

- **Plan Path**: `plan.md`
- **Plan Revision**: 1
- **Target Plan SHA-256**: `{plan_sha_1}`
- **Target IAD SHA-256**: `{iad_sha_1}`
- **Review Decision**: `CHANGES_REQUESTED`
- **Reviewer**: `Alice`
- **Updated UTC**: `2026-12-23T00:05:00Z`

## Summary
Approved once rollback note is added.

## Comments

### C-001
- **Status**: `OPEN`
- **Type**: `CHANGE_REQUEST`
- **Severity**: `BLOCKING`
- **Target**: `## Risks & Open Questions`
- **Plan Revision**: 1
- **Author**: `Alice`
- **Comment**: Document rollback strategy for src/app.py.

### C-002
- **Status**: `OPEN`
- **Type**: `NOTE`
- **Severity**: `ADVISORY`
- **Target**: `L1`
- **Plan Revision**: 1
- **Author**: `Alice`
- **Comment**: Consider clarifying title wording.
""",
                encoding="utf-8",
            )
            res_open = review_plan.validate_plan_review(work_dir, root)
            self.assertFalse(res_open["ok"])
            self.assertEqual(res_open["exit_code"], 2)
            self.assertEqual(res_open["status_counts"]["OPEN"], 2)

            # Snapshot before revising plan.md
            snap1, snap_err = review_plan.snapshot_plan(work_dir, root)
            self.assertIsNone(snap_err)
            self.assertEqual(snap1.name, "plan-rev-001.md")

            # Agent revises plan.md and marks C-001 ADDRESSED only (never RESOLVED).
            plan_path = work_dir / "plan.md"
            plan_path.write_text(
                plan_path.read_text(encoding="utf-8").replace(
                    "## Risks & Open Questions\n- None.",
                    "## Risks & Open Questions\n- Rollback: revert src/app.py via git revert.",
                ),
                encoding="utf-8",
            )
            snap2, snap2_err = review_plan.snapshot_plan(work_dir, root)
            self.assertIsNone(snap2_err)
            self.assertEqual(snap2.name, "plan-rev-002.md")
            self.assertTrue(snap1.exists())

            diff_text, diff_err = review_plan.diff_plan_snapshot(work_dir, root, revision=1)
            self.assertIsNone(diff_err)
            self.assertIn("+ - Rollback:".replace("+ -", "+-"), diff_text)

            review_text = review_path.read_text(encoding="utf-8")
            review_text = review_text.replace("`OPEN`", "`ADDRESSED`", 1)
            review_text = review_text.replace(
                "- **Comment**: Document rollback strategy for src/app.py.",
                "- **Comment**: Document rollback strategy for src/app.py.\n- **Agent Response**: Added rollback note under Risks & Open Questions.",
            )
            review_path.write_text(review_text, encoding="utf-8")

            # Still blocked: stale hashes, CHANGES_REQUESTED, ADDRESSED C-001, OPEN C-002.
            res_addressed = review_plan.validate_plan_review(work_dir, root)
            self.assertFalse(res_addressed["ok"])
            self.assertTrue(any("ERR_PLAN_REVIEW_STALE" in e for e in res_addressed["errors"]))
            self.assertTrue(any("C-001" in e and "ADDRESSED" in e for e in res_addressed["errors"]))
            self.assertTrue(any("C-002" in e and "OPEN" in e for e in res_addressed["errors"]))
            # Original human comment text preserved.
            self.assertIn("Document rollback strategy for src/app.py.", review_path.read_text(encoding="utf-8"))

            # Human confirms C-001 RESOLVED, defers C-002 with rationale, bumps revision & hashes.
            review_text = review_path.read_text(encoding="utf-8")
            review_text = review_text.replace("- **Plan Revision**: 1", "- **Plan Revision**: 2", 1)
            review_text = review_text.replace("`ADDRESSED`", "`RESOLVED`", 1)
            review_text = review_text.replace(
                "- **Agent Response**: Added rollback note under Risks & Open Questions.",
                "- **Agent Response**: Added rollback note under Risks & Open Questions.\n- **Resolution**: Confirmed rollback note.",
            )
            review_text = review_text.replace("`OPEN`", "`DEFERRED`", 1)
            review_text = review_text.replace(
                "- **Comment**: Consider clarifying title wording.",
                "- **Comment**: Consider clarifying title wording.\n- **Resolution**: Deferred to follow-up docs polish.",
            )
            review_path.write_text(review_text, encoding="utf-8")
            _set_review_ready(review_path, work_dir, decision="READY_FOR_APPROVAL")

            res_ready = review_plan.validate_plan_review(work_dir, root)
            self.assertTrue(res_ready["ok"], res_ready["errors"])
            # READY_FOR_APPROVAL alone never creates .approval_manifest.json!
            self.assertFalse((work_dir / ".approval_manifest.json").exists())

            # Existing TTY challenge + HMAC signing succeeds with completed review.
            out_buf = io.StringIO()
            sign_manifest_with_user_confirmation(
                work_dir=work_dir,
                user_secret=TEST_HEX_SECRET,
                interactive=True,
                input_stream=_ApprovalChallengeInput(out_buf),
                output_stream=out_buf,
                repo_root=root,
                branch_slug="feat-review",
                max_workers=2,
                run_id="run_review_e2e",
            )
            self.assertTrue((work_dir / ".approval_manifest.json").exists())
            sched = TaskScheduler(repo_root=root, branch_slug="feat-review", max_workers=2, run_id="run_review_e2e")
            sched._verification_token = bytes.fromhex(TEST_HEX_SECRET)
            manifest, m_err = sched.load_approval_manifest()
            self.assertIsNotNone(manifest, m_err)
            self.assertEqual(manifest["schema_version"], "2.1.0")

    def test_06_timestamp_edit_and_subtask_edit_and_iad_edit_invalidate_review(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            work_dir = _seed_canonical_workspace(root)
            review_path, _ = review_plan.init_plan_review(work_dir, root, reviewer="Alice")
            _set_review_ready(review_path, work_dir)
            self.assertTrue(review_plan.validate_plan_review(work_dir, root)["ok"])

            # Timestamp-only edit invalidates plan_review.md
            plan_path = work_dir / "plan.md"
            orig_plan = plan_path.read_text(encoding="utf-8")
            plan_path.write_text(orig_plan.replace("2026-12-23T00:00:00Z", "2026-12-23T01:00:00Z"), encoding="utf-8")
            res_ts = review_plan.validate_plan_review(work_dir, root)
            self.assertFalse(res_ts["ok"])
            self.assertTrue(any("ERR_PLAN_REVIEW_STALE" in e for e in res_ts["errors"]))

            # Restore plan, edit subtask plan -> IAD hash changes
            plan_path.write_text(orig_plan, encoding="utf-8")
            st_plan = work_dir / "subtasks" / "st-01" / "plan.md"
            orig_st = st_plan.read_text(encoding="utf-8")
            st_plan.write_text(orig_st + "\n# subtask change\n", encoding="utf-8")
            res_st = review_plan.validate_plan_review(work_dir, root)
            self.assertFalse(res_st["ok"])
            self.assertTrue(any("ERR_PLAN_REVIEW_STALE" in e for e in res_st["errors"]))

            # Restore subtask, generate IAD, then tamper on-disk IAD
            st_plan.write_text(orig_st, encoding="utf-8")
            iad_path = generate_iad_document(work_dir)
            _set_review_ready(review_path, work_dir)
            iad_path.write_text(iad_path.read_text(encoding="utf-8") + "\ntampered\n", encoding="utf-8")
            res_iad = review_plan.validate_plan_review(work_dir, root)
            self.assertFalse(res_iad["ok"])
            self.assertTrue(any("ERR_PLAN_REVIEW_STALE" in e for e in res_iad["errors"]))

    def test_07_direct_signer_and_approve_cli_reject_missing_or_incomplete_review(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            work_dir = _seed_canonical_workspace(root)

            # Direct signer fails closed without plan_review.md
            out_buf = io.StringIO()
            with self.assertRaises(ValueError) as ctx:
                sign_manifest_with_user_confirmation(
                    work_dir=work_dir,
                    user_secret=TEST_HEX_SECRET,
                    interactive=True,
                    input_stream=_ApprovalChallengeInput(out_buf),
                    output_stream=out_buf,
                    repo_root=root,
                    branch_slug="feat-review",
                    max_workers=2,
                    run_id="run_missing_review",
                )
            self.assertIn("ERR_PLAN_REVIEW_MISSING", str(ctx.exception))
            self.assertFalse((work_dir / ".approval_manifest.json").exists())

            # approve_plan.py CLI rejects missing review before prompting
            with patch.object(sys, "argv", ["approve_plan.py", "--repo-root", str(root), "--branch-slug", "feat-review"]), \
                 patch.object(sys.stdin, "isatty", return_value=True), \
                 patch.object(sys.stdout, "isatty", return_value=True):
                rc = approve_plan.main()
            self.assertEqual(rc, 2)
            self.assertFalse((work_dir / ".approval_manifest.json").exists())

            # approve_plan.py prints summary + blocks when PENDING
            review_plan.init_plan_review(work_dir, root, reviewer="Alice")
            captured = io.StringIO()
            captured.isatty = lambda: True
            with patch.object(sys, "argv", ["approve_plan.py", "--repo-root", str(root), "--branch-slug", "feat-review"]), \
                 patch.object(sys.stdin, "isatty", return_value=True), \
                 patch("sys.stdout", captured):
                rc_pending = approve_plan.main()
            self.assertEqual(rc_pending, 2)
            self.assertIn("PLAN REVIEW SUMMARY", captured.getvalue())
            self.assertFalse((work_dir / ".approval_manifest.json").exists())

    def test_08_symlinks_and_path_traversal_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "repo"
            root.mkdir(parents=True, exist_ok=True)
            outside = Path(tmpdir) / "outside.md"
            outside.write_text("# outside\n", encoding="utf-8")
            work_dir = _seed_canonical_workspace(root)

            # Symlinked plan_review.md rejected
            os.symlink(outside, work_dir / "plan_review.md")
            res = review_plan.validate_plan_review(work_dir, root)
            self.assertFalse(res["ok"])
            self.assertTrue(any("ERR_PLAN_REVIEW_INSECURE" in e for e in res["errors"]))
            (work_dir / "plan_review.md").unlink()

            # Symlinked reviews/ directory rejected
            outside_dir = Path(tmpdir) / "outside_dir"
            outside_dir.mkdir()
            os.symlink(outside_dir, work_dir / "reviews")
            snap, snap_err = review_plan.snapshot_plan(work_dir, root)
            self.assertIsNone(snap)
            self.assertIn("ERR_PLAN_REVIEW_INSECURE", snap_err)
            (work_dir / "reviews").unlink()

            # Escaping branch slug rejected
            escaped = root / "ai" / "work" / "bad..slug"
            res_bad = review_plan.validate_plan_review(escaped, root)
            self.assertFalse(res_bad["ok"])
            self.assertTrue(any("ERR_BRANCH_SLUG_INVALID" in e for e in res_bad["errors"]))

    def test_09_legacy_manifest_compat_and_artifact_classification(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            work_dir = _seed_canonical_workspace(root)
            plan_path = work_dir / "plan.md"
            plan_path.write_text(
                plan_path.read_text(encoding="utf-8").replace("Status: Pending Approval.", "Status: Approved by Alice."),
                encoding="utf-8",
            )
            review_path, _ = review_plan.init_plan_review(work_dir, root, reviewer="Alice")
            _set_review_ready(review_path, work_dir)
            out_buf = io.StringIO()
            sign_manifest_with_user_confirmation(
                work_dir=work_dir,
                interactive=True,
                input_stream=_ApprovalChallengeInput(out_buf),
                output_stream=out_buf,
                repo_root=root,
                branch_slug="feat-review",
                max_workers=2,
                run_id="run_legacy_compat",
            )
            # Simulate a pre-Phase-1 manifest without plan_review.md
            review_path.unlink()
            # Ensure project config exists for validate_platform_state
            proj_dir = root / "ai" / "project"
            proj_dir.mkdir(parents=True, exist_ok=True)
            cfg = json.loads((REPO_ROOT / "ai" / "project" / "config.json").read_text(encoding="utf-8"))
            cfg["project"]["default_branch"] = "feat-review"
            cfg["validation_adapters"]["custom_validators"] = []
            (proj_dir / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
            for doc in ("overview.md", "architecture.md", "conventions.md", "build-and-test.md", "test-blockers.md", "TEST_MOCKING_GUIDE.md"):
                (proj_dir / doc).write_text(f"# {doc}\n", encoding="utf-8")
            (proj_dir / "decisions").mkdir(parents=True, exist_ok=True)
            schemas_dst = root / "ai" / "core" / "schemas"
            schemas_dst.mkdir(parents=True, exist_ok=True)
            for schema_name in ("subtask-telemetry.schema.json", "specification.schema.json"):
                (schemas_dst / schema_name).write_text(
                    (REPO_ROOT / "ai" / "core" / "schemas" / schema_name).read_text(encoding="utf-8"),
                    encoding="utf-8",
                )

            stdout_buf = io.StringIO()
            with patch("sys.stdout", stdout_buf):
                rc = validate_platform_state.run_validation(repo_root=root, require_plan=True, phase="post-approval")
            self.assertEqual(rc, 0, stdout_buf.getvalue())
            self.assertIn("legacy pre-review manifest compatibility", stdout_buf.getvalue())

            # pre-approval allows PENDING review as advisory, post-approval blocks it
            generate_iad_document(work_dir)
            init_path, init_err = review_plan.init_plan_review(work_dir, root, reviewer="Alice")
            self.assertIsNone(init_err, init_err)
            self.assertIsNotNone(init_path)
            pre_buf = io.StringIO()
            with patch("sys.stdout", pre_buf):
                rc_pre = validate_platform_state.run_validation(repo_root=root, require_plan=True, phase="pre-approval")
            self.assertEqual(rc_pre, 0, pre_buf.getvalue())
            self.assertIn("Plan Review Pending", pre_buf.getvalue())

            post_buf = io.StringIO()
            with patch("sys.stdout", post_buf):
                rc_post = validate_platform_state.run_validation(repo_root=root, require_plan=True, phase="post-approval")
            self.assertNotEqual(rc_post, 0)
            self.assertIn("ERR_PLAN_REVIEW_NOT_READY", post_buf.getvalue())

            # Malformed plan_review.md fails closed even in pre-approval
            (work_dir / "plan_review.md").write_text("# broken review\n", encoding="utf-8")
            mal_buf = io.StringIO()
            with patch("sys.stdout", mal_buf):
                rc_mal = validate_platform_state.run_validation(repo_root=root, require_plan=True, phase="pre-approval")
            self.assertNotEqual(rc_mal, 0)
            self.assertIn("ERR_PLAN_REVIEW_MALFORMED", mal_buf.getvalue())

            # Artifact governance recognizes review files and protects IAD
            self.assertIn("implementation_approval_document.md", manage_ai_artifacts.PLATFORM_CONTROL_FILES)
            self.assertEqual(
                manage_ai_artifacts.classify_artifact_type("ai/work/feat-review/plan_review.md"),
                "PLAN_REVIEW",
            )
            self.assertEqual(
                manage_ai_artifacts.classify_artifact_type("ai/work/feat-review/reviews/plan-rev-001.md"),
                "PLAN_REVIEW_SNAPSHOT",
            )

    def test_10_active_comment_with_missing_target_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            work_dir = _seed_canonical_workspace(root)
            review_path, _ = review_plan.init_plan_review(work_dir, root, reviewer="Alice")
            plan_sha, _ = review_plan.compute_canonical_plan_sha256(work_dir / "plan.md")
            iad_sha, _ = review_plan.compute_current_iad_sha256(work_dir)
            review_path.write_text(
                f"""# Plan Review

- **Plan Path**: `plan.md`
- **Plan Revision**: 1
- **Target Plan SHA-256**: `{plan_sha}`
- **Target IAD SHA-256**: `{iad_sha}`
- **Review Decision**: `CHANGES_REQUESTED`
- **Reviewer**: `Alice`
- **Updated UTC**: `2026-12-23T00:05:00Z`

## Comments

### C-001
- **Status**: `OPEN`
- **Type**: `CHANGE_REQUEST`
- **Severity**: `BLOCKING`
- **Target**: `## Nonexistent Section`
- **Plan Revision**: 1
- **Author**: `Alice`
- **Comment**: Check missing section.
""",
                encoding="utf-8",
            )
            res = review_plan.validate_plan_review(work_dir, root)
            self.assertFalse(res["ok"])
            self.assertTrue(any("ERR_PLAN_REVIEW_TARGET_INVALID" in e for e in res["errors"]))


class TestReviewPlanUI(unittest.TestCase):
    """Tests for localhost-only interactive plan review UI server and security controls."""

    def _start_server(self, tmp_dir: str, ttl_seconds: int = 3600, bootstrap_ttl_seconds: int = 60):
        import threading
        from scripts.review_plan_ui import ReviewServer

        root = Path(tmp_dir)
        work_dir = root / "ai" / "work" / "feat-ui"
        work_dir.mkdir(parents=True, exist_ok=True)
        (root / "ai" / "project").mkdir(parents=True, exist_ok=True)
        (root / "ai" / "project" / "config.json").write_text('{"project_name": "test"}\n', encoding="utf-8")
        (work_dir / "plan.md").write_text("# Plan\n\n## Goal\nTest UI.\n", encoding="utf-8")
        review_plan.init_plan_review(work_dir, root, reviewer="tester")
        srv = ReviewServer(
            ("127.0.0.1", 0),
            work_dir,
            root,
            ttl_seconds=ttl_seconds,
            bootstrap_ttl_seconds=bootstrap_ttl_seconds,
        )
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv, t, work_dir, root

    def _req_full(self, port: int, path: str, method: str = "GET", headers=None, body: bytes = None):
        import urllib.request
        import urllib.error

        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body, method=method)
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, dict(resp.headers.items()), resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers.items()), exc.read().decode("utf-8")

    def _req(self, port: int, path: str, method: str = "GET", headers=None, body: bytes = None):
        code, _, raw = self._req_full(port, path, method=method, headers=headers, body=body)
        return code, raw

    @staticmethod
    def _extract_cookie_pair(resp_headers: dict) -> str:
        set_cookie = resp_headers.get("Set-Cookie", "")
        return set_cookie.split(";", 1)[0].strip()

    def test_security_and_lifecycle(self) -> None:
        import json as _json
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            srv, t, work_dir, _ = self._start_server(tmp)
            try:
                port = srv.server_port
                self.assertEqual(srv.server_address[0], "127.0.0.1")

                # Unauthorized without token
                code, _ = self._req(port, "/api/state")
                self.assertEqual(code, 401)

                # Foreign Origin rejected (CSRF)
                code, _ = self._req(
                    port,
                    "/api/decision",
                    method="POST",
                    headers={"X-Review-Token": srv.token, "Origin": "http://evil.example", "Content-Type": "application/json"},
                    body=b'{"decision":"PENDING"}',
                )
                self.assertEqual(code, 403)

                # Unsupported method & content-type & oversized payload
                code, _ = self._req(port, "/api/state", method="PUT", headers={"X-Review-Token": srv.token})
                self.assertEqual(code, 405)
                code, _ = self._req(
                    port, "/api/decision", method="POST", headers={"X-Review-Token": srv.token, "Content-Type": "text/plain"}, body=b"{}"
                )
                self.assertEqual(code, 415)
                code, _ = self._req(
                    port,
                    "/api/decision",
                    method="POST",
                    headers={"X-Review-Token": srv.token, "Content-Type": "application/json"},
                    body=b"{" + b"a" * 70000 + b"}",
                )
                self.assertEqual(code, 413)

                # Valid state fetch
                code, raw = self._req(port, "/api/state", headers={"X-Review-Token": srv.token})
                self.assertEqual(code, 200)
                state = _json.loads(raw)
                sha = state["review_sha256"]

                # Add comment
                code, raw = self._req(
                    port,
                    "/api/comment",
                    method="POST",
                    headers={"X-Review-Token": srv.token, "Content-Type": "application/json", "If-Match": sha},
                    body=_json.dumps({"target": "## Goal", "type": "CHANGE_REQUEST", "severity": "BLOCKING", "comment": "Clarify"}).encode(),
                )
                self.assertEqual(code, 200)
                new_sha = _json.loads(raw)["review_sha256"]

                # Stale If-Match -> 409 Conflict
                code, _ = self._req(
                    port,
                    "/api/decision",
                    method="POST",
                    headers={"X-Review-Token": srv.token, "Content-Type": "application/json", "If-Match": sha},
                    body=b'{"decision":"READY_FOR_APPROVAL"}',
                )
                self.assertEqual(code, 409)

                # Resolve comment & set READY_FOR_APPROVAL
                code, raw = self._req(
                    port,
                    "/api/comment/status",
                    method="POST",
                    headers={"X-Review-Token": srv.token, "Content-Type": "application/json", "If-Match": new_sha},
                    body=_json.dumps({"id": "C-001", "status": "RESOLVED", "resolution": "Done"}).encode(),
                )
                self.assertEqual(code, 200)
                sha3 = _json.loads(raw)["review_sha256"]

                code, _ = self._req(
                    port,
                    "/api/decision",
                    method="POST",
                    headers={"X-Review-Token": srv.token, "Content-Type": "application/json", "If-Match": sha3},
                    body=b'{"decision":"READY_FOR_APPROVAL"}',
                )
                self.assertEqual(code, 200)
                self.assertFalse((work_dir / ".approval_manifest.json").exists())

                # Authenticated shutdown
                code, _ = self._req(
                    port,
                    "/api/shutdown",
                    method="POST",
                    headers={"X-Review-Token": srv.token, "Content-Type": "application/json"},
                    body=b"{}",
                )
                self.assertEqual(code, 200)
                t.join(timeout=3)
            finally:
                srv.server_close()

    def test_session_expiry(self) -> None:
        import tempfile
        import time

        with tempfile.TemporaryDirectory() as tmp:
            srv, t, _, _ = self._start_server(tmp, ttl_seconds=1)
            try:
                code_b = srv.issue_bootstrap_code()
                status, hdrs, raw = self._req_full(
                    srv.server_port,
                    "/api/auth/bootstrap",
                    method="POST",
                    headers={"Content-Type": "application/json"},
                    body=json.dumps({"code": code_b}).encode(),
                )
                self.assertEqual(status, 200)
                cookie = self._extract_cookie_pair(hdrs)
                csrf = json.loads(raw)["csrf_token"]

                srv.created_at = time.monotonic() - 10
                code, _ = self._req(srv.server_port, "/api/state", headers={"X-Review-Token": srv.token})
                self.assertEqual(code, 401)
                code2, _ = self._req(
                    srv.server_port,
                    "/api/state",
                    headers={"Cookie": cookie, "X-CSRF-Token": csrf},
                )
                self.assertEqual(code2, 401)
                code3, _ = self._req(srv.server_port, "/api/auth/session", headers={"Cookie": cookie})
                self.assertEqual(code3, 401)
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=3)

    def test_bootstrap_cookie_csrf_reload_and_replay_rejection(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            srv, t, work_dir, _ = self._start_server(tmp)
            try:
                port = srv.server_port
                # HTML includes security headers, replaceState, and no prompt/sessionStorage
                code, html_hdrs, html = self._req_full(port, "/")
                self.assertEqual(code, 200)
                self.assertEqual(html_hdrs.get("Cache-Control"), "no-store")
                self.assertEqual(html_hdrs.get("Referrer-Policy"), "no-referrer")
                self.assertEqual(html_hdrs.get("X-Content-Type-Options"), "nosniff")
                self.assertEqual(html_hdrs.get("X-Frame-Options"), "DENY")
                self.assertIn("history.replaceState", html)
                self.assertNotIn("window.prompt(", html)
                self.assertNotIn('prompt("Enter X-Review-Token', html)
                self.assertNotIn("sessionStorage", html)

                bootstrap_code = srv.issue_bootstrap_code()
                # Exchange single-use bootstrap code
                code, hdrs, raw = self._req_full(
                    port,
                    "/api/auth/bootstrap",
                    method="POST",
                    headers={
                        "Content-Type": "application/json",
                        "Origin": f"http://127.0.0.1:{port}",
                        "Sec-Fetch-Site": "same-origin",
                    },
                    body=json.dumps({"code": bootstrap_code}).encode(),
                )
                self.assertEqual(code, 200)
                set_cookie = hdrs.get("Set-Cookie", "")
                self.assertIn("mb_review_session=", set_cookie)
                self.assertIn("HttpOnly", set_cookie)
                self.assertIn("SameSite=Strict", set_cookie)
                self.assertIn("Path=/", set_cookie)
                self.assertEqual(hdrs.get("Referrer-Policy"), "no-referrer")
                self.assertEqual(hdrs.get("X-Frame-Options"), "DENY")
                csrf = json.loads(raw)["csrf_token"]
                cookie = self._extract_cookie_pair(hdrs)

                # Replay of same bootstrap code rejected
                code_replay, raw_replay = self._req(
                    port,
                    "/api/auth/bootstrap",
                    method="POST",
                    headers={"Content-Type": "application/json"},
                    body=json.dumps({"code": bootstrap_code}).encode(),
                )
                self.assertEqual(code_replay, 401)
                self.assertIn("ERR_BOOTSTRAP_ALREADY_USED", raw_replay)

                # Cookie without CSRF header rejected (403)
                code_no_csrf, _ = self._req(port, "/api/state", headers={"Cookie": cookie})
                self.assertEqual(code_no_csrf, 403)

                # Cookie with wrong CSRF header rejected (403)
                code_bad_csrf, _ = self._req(
                    port,
                    "/api/decision",
                    method="POST",
                    headers={"Cookie": cookie, "X-CSRF-Token": "wrong", "Content-Type": "application/json"},
                    body=b'{"decision":"PENDING"}',
                )
                self.assertEqual(code_bad_csrf, 403)

                # Origin: null and Sec-Fetch-Site: cross-site rejected (403)
                code_null_origin, _ = self._req(
                    port,
                    "/api/decision",
                    method="POST",
                    headers={
                        "Cookie": cookie,
                        "X-CSRF-Token": csrf,
                        "Origin": "null",
                        "Content-Type": "application/json",
                    },
                    body=b'{"decision":"PENDING"}',
                )
                self.assertEqual(code_null_origin, 403)
                code_cross_site, _ = self._req(
                    port,
                    "/api/state",
                    headers={"Cookie": cookie, "X-CSRF-Token": csrf, "Sec-Fetch-Site": "cross-site"},
                )
                self.assertEqual(code_cross_site, 403)

                # Same-origin session auto-issued without manual token; cross-site rejected (403)
                code_cross_sess, _ = self._req(
                    port,
                    "/api/auth/session",
                    headers={"Sec-Fetch-Site": "cross-site"},
                )
                self.assertEqual(code_cross_sess, 403)
                code_sess, raw_sess = self._req(
                    port,
                    "/api/auth/session",
                    headers={"Cookie": cookie, "Sec-Fetch-Site": "same-origin"},
                )
                self.assertEqual(code_sess, 200)
                self.assertEqual(json.loads(raw_sess)["csrf_token"], csrf)

                # Authenticated API workflow via cookie + CSRF
                code_st, raw_st = self._req(port, "/api/state", headers={"Cookie": cookie, "X-CSRF-Token": csrf})
                self.assertEqual(code_st, 200)
                sha = json.loads(raw_st)["review_sha256"]

                code_dec, _ = self._req(
                    port,
                    "/api/decision",
                    method="POST",
                    headers={
                        "Cookie": cookie,
                        "X-CSRF-Token": csrf,
                        "Content-Type": "application/json",
                        "If-Match": sha,
                    },
                    body=b'{"decision":"READY_FOR_APPROVAL"}',
                )
                self.assertEqual(code_dec, 200)
                self.assertFalse((work_dir / ".approval_manifest.json").exists())

                # Authenticated shutdown via cookie + CSRF
                code_sd, _ = self._req(
                    port,
                    "/api/shutdown",
                    method="POST",
                    headers={"Cookie": cookie, "X-CSRF-Token": csrf, "Content-Type": "application/json"},
                    body=b"{}",
                )
                self.assertEqual(code_sd, 200)
                t.join(timeout=3)
            finally:
                srv.server_close()

    def test_markdown_rendering_and_xss_safety(self) -> None:
        from scripts.review_plan_ui import _INDEX_HTML

        for token in (
            "table.md-table",
            "pre.md-code-block",
            "code.md-inline-code",
            "prefers-color-scheme: light",
            "function escapeHtml(",
            "function sanitizeUrl(",
            "function renderInlineMarkdown(",
            "function renderPlan(",
        ):
            self.assertIn(token, _INDEX_HTML)

        import shutil
        if shutil.which("node"):
            import subprocess
            js_start = _INDEX_HTML.index("function escapeHtml(")
            js_end = _INDEX_HTML.index("function renderComments(")
            js_code = _INDEX_HTML[js_start:js_end]
            harness = f"""
const elements = [];
const docObj = {{
  createElement: (tag) => ({{
    tag, className: "", _innerHTML: "", children: [], style: {{}}, onclick: null,
    set innerHTML(v) {{ this._innerHTML = v; }},
    get innerHTML() {{ return this._innerHTML; }},
    appendChild(c) {{ this.children.push(c); }}
  }}),
  getElementById: (id) => ({{ innerHTML: "", value: "", appendChild(c) {{ elements.push(c); }} }})
}};
global.document = docObj;
let selStart = null;
{js_code}
renderPlan([
  "# Heading 1",
  "Text with **bold**, *italic*, `code`, [safe](https://example.com), [xss](javascript:alert(1))",
  "<script>alert(1)</script>",
  "| Col A | Col B |",
  "| :--- | ---: |",
  "| val1 | val2 |",
  "- item 1",
  "  - nested item",
  "> quote line",
  "---",
  "```python",
  "print('hi')",
  "```"
]);
const out = elements[0].children.map(c => c.innerHTML).join("\\n");
console.log(out);
"""
            proc = subprocess.run(["node"], input=harness, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = proc.stdout
            self.assertIn("<h1>Heading 1</h1>", out)
            self.assertIn("<strong>bold</strong>", out)
            self.assertIn("<em>italic</em>", out)
            self.assertIn('<code class="md-inline-code">code</code>', out)
            self.assertIn('<table class="md-table">', out)
            self.assertIn('<pre class="md-code-block"><code>print(&#39;hi&#39;)</code></pre>', out)
            self.assertIn("<blockquote>quote line</blockquote>", out)
            self.assertIn('<hr class="md-hr">', out)
            self.assertNotIn("<script>", out)
            self.assertNotIn("javascript:", out)

    def test_submit_feedback_clipboard_handoff_and_session_invalidation(self) -> None:
        import tempfile
        from scripts.review_plan_ui import _INDEX_HTML

        self.assertIn("submitFeedback()", _INDEX_HTML)
        self.assertIn("navigator.clipboard", _INDEX_HTML)
        self.assertIn("handoff-prompt", _INDEX_HTML)
        self.assertIn("Save Comment to Review", _INDEX_HTML)
        self.assertIn("Submit Feedback &amp; Copy to Agent", _INDEX_HTML)
        self.assertIn("Save Review Decision", _INDEX_HTML)

        with tempfile.TemporaryDirectory() as tmp:
            srv, t, _, _ = self._start_server(tmp)
            try:
                port = srv.server_port
                hdrs = {"X-Review-Token": srv.token}
                code_st, raw_st = self._req(port, "/api/state", headers=hdrs)
                self.assertEqual(code_st, 200)
                sha = json.loads(raw_st)["review_sha256"]

                # Add a comment against H1 title
                code_c, raw_c = self._req(
                    port,
                    "/api/comment",
                    method="POST",
                    headers={**hdrs, "Content-Type": "application/json", "If-Match": sha},
                    body=json.dumps({
                        "target": "# Feat UI Plan",
                        "type": "CHANGE_REQUEST",
                        "severity": "BLOCKING",
                        "comment": "Clarify scope",
                    }).encode(),
                )
                self.assertEqual(code_c, 200)
                sha2 = json.loads(raw_c)["review_sha256"]

                # Add a second comment
                code_c2, raw_c2 = self._req(
                    port,
                    "/api/comment",
                    method="POST",
                    headers={**hdrs, "Content-Type": "application/json", "If-Match": sha2},
                    body=json.dumps({
                        "target": "L1",
                        "type": "QUESTION",
                        "severity": "ADVISORY",
                        "comment": "Check timeline",
                    }).encode(),
                )
                self.assertEqual(code_c2, 200)
                sha3 = json.loads(raw_c2)["review_sha256"]

                # Stale If-Match returns 409 without closing session
                code_stale, _ = self._req(
                    port,
                    "/api/submit",
                    method="POST",
                    headers={**hdrs, "Content-Type": "application/json", "If-Match": sha},
                    body=b"{}",
                )
                self.assertEqual(code_stale, 409)

                # Submit feedback -> returns structured prompt and invalidates session
                code_sub, raw_sub = self._req(
                    port,
                    "/api/submit",
                    method="POST",
                    headers={**hdrs, "Content-Type": "application/json", "If-Match": sha3},
                    body=b"{}",
                )
                self.assertEqual(code_sub, 200)
                sub_data = json.loads(raw_sub)
                self.assertTrue(sub_data["submitted"])
                prompt = sub_data["prompt"]
                self.assertIn("feat-ui", prompt)
                self.assertIn("ai/work/feat-ui/plan.md", prompt)
                self.assertIn("Plan Revision: 1", prompt)
                self.assertIn("C-001", prompt)
                self.assertIn("Clarify scope", prompt)
                self.assertIn("CHANGE_REQUEST", prompt)
                self.assertIn("# Feat UI Plan", prompt)
                self.assertIn("C-002", prompt)
                self.assertIn("Check timeline", prompt)
                self.assertIn("QUESTION", prompt)
                self.assertFalse((Path(tmp) / "ai" / "work" / "feat-ui" / ".approval_manifest.json").exists())
                t.join(timeout=3)
            finally:
                srv.server_close()

    def test_bootstrap_concurrency_expiry_lockout_and_manual_fallback(self) -> None:
        import concurrent.futures
        import tempfile
        import time

        with tempfile.TemporaryDirectory() as tmp:
            srv, t, _, _ = self._start_server(tmp, bootstrap_ttl_seconds=10)
            try:
                port = srv.server_port
                # 1. Concurrent bootstrap attempts: strictly one succeeds
                code_b = srv.issue_bootstrap_code()

                def _try_exchange() -> int:
                    st, _ = self._req(
                        port,
                        "/api/auth/bootstrap",
                        method="POST",
                        headers={"Content-Type": "application/json"},
                        body=json.dumps({"code": code_b}).encode(),
                    )
                    return st

                with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                    statuses = list(pool.map(lambda _: _try_exchange(), range(8)))
                self.assertEqual(statuses.count(200), 1, f"Expected exactly 1 success, got {statuses}")
                self.assertEqual(statuses.count(401), 7, f"Expected 7 rejections, got {statuses}")

                # 2. Bootstrap expiry
                code_exp = srv.issue_bootstrap_code()
                srv._bootstrap_expires_at = time.monotonic() - 1.0
                st_exp, raw_exp = self._req(
                    port,
                    "/api/auth/bootstrap",
                    method="POST",
                    headers={"Content-Type": "application/json"},
                    body=json.dumps({"code": code_exp}).encode(),
                )
                self.assertEqual(st_exp, 401)
                self.assertIn("ERR_BOOTSTRAP_EXPIRED", raw_exp)

                # 3. Lockout after 5 failed attempts burns valid code
                code_lock = srv.issue_bootstrap_code()
                for _ in range(5):
                    st_fail, _ = self._req(
                        port,
                        "/api/auth/bootstrap",
                        method="POST",
                        headers={"Content-Type": "application/json"},
                        body=b'{"code":"wrong-attempt"}',
                    )
                    self.assertEqual(st_fail, 401)
                st_after_lock, raw_lock = self._req(
                    port,
                    "/api/auth/bootstrap",
                    method="POST",
                    headers={"Content-Type": "application/json"},
                    body=json.dumps({"code": code_lock}).encode(),
                )
                self.assertEqual(st_after_lock, 401)
                self.assertIn("ERR_BOOTSTRAP_LOCKED", raw_lock)

                # 4. Manual fallback token endpoint
                st_bad_tok, _ = self._req(
                    port,
                    "/api/auth/token",
                    method="POST",
                    headers={"Content-Type": "application/json"},
                    body=b'{"token":"invalid-token"}',
                )
                self.assertEqual(st_bad_tok, 401)

                st_ok_tok, hdrs_tok, raw_tok = self._req_full(
                    port,
                    "/api/auth/token",
                    method="POST",
                    headers={"Content-Type": "application/json"},
                    body=json.dumps({"token": srv.token}).encode(),
                )
                self.assertEqual(st_ok_tok, 200)
                cookie_tok = self._extract_cookie_pair(hdrs_tok)
                csrf_tok = json.loads(raw_tok)["csrf_token"]
                st_state, _ = self._req(
                    port,
                    "/api/state",
                    headers={"Cookie": cookie_tok, "X-CSRF-Token": csrf_tok},
                )
                self.assertEqual(st_state, 200)
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=3)

    def test_start_review_server_browser_launch_and_cli_bounds(self) -> None:
        import io
        import tempfile
        from unittest.mock import patch
        from scripts.review_plan_ui import ReviewServer, start_review_server

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_dir = root / "ai" / "work" / "feat-launch"
            work_dir.mkdir(parents=True, exist_ok=True)
            (root / "ai" / "project").mkdir(parents=True, exist_ok=True)
            (root / "ai" / "project" / "config.json").write_text('{"project_name": "test"}\n', encoding="utf-8")
            (work_dir / "plan.md").write_text("# Plan\n\n## Goal\nLaunch test.\n", encoding="utf-8")
            review_plan.init_plan_review(work_dir, root, reviewer="tester")

            # Bounds validation in ReviewServer & CLI
            with self.assertRaises(ValueError):
                ReviewServer(("127.0.0.1", 0), work_dir, root, bootstrap_ttl_seconds=4)
            with self.assertRaises(ValueError):
                ReviewServer(("127.0.0.1", 0), work_dir, root, bootstrap_ttl_seconds=301)
            rc_low = review_plan.main(
                ["ui", "--repo-root", str(root), "--branch-slug", "feat-launch", "--bootstrap-ttl-seconds", "4"]
            )
            self.assertEqual(rc_low, 2)

            # D-1: Successful browser open suppresses X-Review-Token in stdout and opens #bootstrap=
            opened_urls = []

            def _fake_open_ok(url: str) -> bool:
                opened_urls.append(url)
                return True

            out_ok = io.StringIO()
            with patch("scripts.review_plan_ui.webbrowser.open", side_effect=_fake_open_ok), patch(
                "scripts.review_plan_ui.ReviewServer.serve_forever", return_value=None
            ), patch("sys.stdout", out_ok):
                rc = start_review_server(work_dir, root, open_browser=True)
            self.assertEqual(rc, 0)
            self.assertEqual(len(opened_urls), 1)
            self.assertTrue(opened_urls[0].startswith("http://127.0.0.1:"))
            self.assertNotIn("X-Review-Token:", out_ok.getvalue())
            self.assertNotIn("#bootstrap=", out_ok.getvalue())

            # D-1: Failed browser open prints manual fallback X-Review-Token
            out_fail = io.StringIO()
            with patch("scripts.review_plan_ui.webbrowser.open", return_value=False), patch(
                "scripts.review_plan_ui.ReviewServer.serve_forever", return_value=None
            ), patch("sys.stdout", out_fail):
                rc = start_review_server(work_dir, root, open_browser=True)
            self.assertEqual(rc, 0)
            self.assertIn("Open Interactive Review: http://127.0.0.1:", out_fail.getvalue())

            # D-1: --no-open prints X-Review-Token and does not call webbrowser.open
            out_no_open = io.StringIO()
            with patch("scripts.review_plan_ui.webbrowser.open") as mock_open, patch(
                "scripts.review_plan_ui.ReviewServer.serve_forever", return_value=None
            ), patch("sys.stdout", out_no_open):
                rc = start_review_server(work_dir, root, open_browser=False)
            self.assertEqual(rc, 0)
            mock_open.assert_not_called()
            self.assertIn("Open Interactive Review: http://127.0.0.1:", out_no_open.getvalue())


if __name__ == "__main__":
    unittest.main()
