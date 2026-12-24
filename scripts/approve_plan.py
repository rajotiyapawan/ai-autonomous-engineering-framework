#!/usr/bin/env python3
# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Interactive Task-Plan Human Approval Tool (Engineering Platform v2.2.0)

Provides a dedicated interactive CLI for a human developer to inspect, verify,
and cryptographically sign task-plan implementation manifests (.approval_manifest.json).

Security Invariants:
1. Originates from a trusted interactive human boundary (requires interactive terminal).
2. Prevents automated agent self-authorization (strips secrets, fails closed on non-interactive callers).
3. Binds approval cryptographically to the exact parent plan hash, subtask signatures, and governance sources.
4. Uses a secure repository-local HMAC key and never accepts approval secrets through CLI or environment variables.
5. Fails closed on rejection, tampering, cancellation, or corrupt structures.

Usage:
    python3 scripts/approve_plan.py [--branch-slug BRANCH_SLUG] [--repo-root REPO_ROOT] [--overwrite]
"""

import os
import sys
import argparse
from pathlib import Path

# Add repository package root to path for standardized scripts.* imports
REPO_PKG_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_PKG_ROOT))

from scripts.review_plan import format_review_summary, validate_plan_review
from scripts.schedule_task_dag import (
    TaskScheduler,
    compute_iad_document_hash,
    generate_iad_document,
    sign_manifest_with_user_confirmation,
)
from scripts.validate_platform_state import get_git_branch, get_git_root


def main():
    parser = argparse.ArgumentParser(
        description="Interactive Human Task-Plan Approval Tool (Engineering Platform v2.2.0)"
    )
    parser.add_argument("--repo-root", type=str, default=None, help="Repository root path")
    parser.add_argument("--branch-slug", type=str, default=None, help="Branch slug for work directory")
    parser.add_argument("--run-id", type=str, default=None, help="Run ID to bind to the approval")
    parser.add_argument("--overwrite", action="store_true", help="Force overwrite of existing .approval_manifest.json")
    args = parser.parse_args()

    repo_root = Path(args.repo_root) if args.repo_root else Path(get_git_root())
    branch_slug = args.branch_slug

    # Security Guard: Interactive Terminal Verification
    # In automated subshells or scripts without a controlling terminal, fail closed immediately.
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("❌ Error: approve_plan.py requires an interactive terminal session with a human developer.", file=sys.stderr)
        print("Automated agents cannot self-authorize plans. Manifest signing fails closed.", file=sys.stderr)
        return 1

    if not branch_slug:
        raw_branch, _ = get_git_branch(repo_root)
        if raw_branch:
            branch_slug = raw_branch.replace("/", "-")
        else:
            branch_slug = "default"

    scheduler = TaskScheduler(
        repo_root=repo_root,
        branch_slug=branch_slug,
        run_id=args.run_id,
    )

    if not scheduler.work_dir.exists():
        print(f"❌ Error: Work directory does not exist: {scheduler.work_dir}", file=sys.stderr)
        return 1

    plan_path = scheduler.work_dir / "plan.md"
    if not plan_path.exists():
        print(f"❌ Error: Plan file not found: {plan_path}", file=sys.stderr)
        return 1

    # Generate authoritative IAD document so the review check compares against current inputs.
    iad_path = generate_iad_document(scheduler.work_dir)
    iad_content = iad_path.read_text(encoding="utf-8")
    iad_hash = compute_iad_document_hash(scheduler.work_dir)

    # Mandatory interactive file-based plan review gate (never skipped, never authorizes execution).
    review_result = validate_plan_review(
        scheduler.work_dir,
        scheduler.repo_root,
        require_ready=True,
    )
    print("=" * 78)
    print("PLAN REVIEW SUMMARY")
    print("=" * 78)
    print(format_review_summary(review_result))
    if not review_result["ok"]:
        print(
            "\n❌ Error: Mandatory plan review must be complete (READY_FOR_APPROVAL, current hashes, zero OPEN/ADDRESSED comments) before approval.",
            file=sys.stderr,
        )
        return int(review_result["exit_code"] or 2)

    print("=" * 78)
    print("IMPLEMENTATION APPROVAL DOCUMENT (IAD) — Schema v2.1.0")
    print("=" * 78)
    print(f"Authoritative IAD Path: {iad_path}")
    print(f"IAD Document Hash:      {iad_hash}")
    print(f"Run ID:                  {scheduler.run_id}")
    print("-" * 78)
    print(iad_content)

    try:
        sign_manifest_with_user_confirmation(
            work_dir=scheduler.work_dir,
            interactive=True,
            repo_root=scheduler.repo_root,
            overwrite=args.overwrite,
            run_id=scheduler.run_id,
            max_workers=scheduler.max_workers,
            branch_slug=scheduler.branch_slug
        )
        print("✅ Plan approval successful. Schema v2.1.0 manifest generated and cryptographically bound to IAD.")
        return 0
    except KeyboardInterrupt:
        print("\n❌ Approval cancelled by user.", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"\n❌ Approval Failed: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
