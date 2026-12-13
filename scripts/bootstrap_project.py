#!/usr/bin/env python3
# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Non-Destructive Bootstrap & Upgrade CLI for the AI Autonomous Engineering Framework.

Installs the Universal Core and starter Project Integration files (`ai/project/`)
into a new or existing target repository without overwriting existing project files,
and supports safe `--upgrade` runs that update Universal Core files while strictly
preserving project-specific configuration, documentation, ADRs, and work state.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
import hashlib
import json
from pathlib import Path
import shutil
import sys
from typing import Dict, List, Optional, Sequence, Tuple


FRAMEWORK_ROOT = Path(__file__).resolve().parent.parent


class BootstrapError(RuntimeError):
    """Fail-closed bootstrap or upgrade error."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass
class BootstrapResult:
    success: bool
    mode: str
    dry_run: bool
    source_core: str
    target_repo: str
    core_version: str
    created: List[str] = field(default_factory=list)
    updated: List[str] = field(default_factory=list)
    preserved: List[str] = field(default_factory=list)
    skipped_existing: List[str] = field(default_factory=list)
    next_steps: List[str] = field(default_factory=list)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _snapshot_tree_hashes(root: Path, rel_dirs: Sequence[str]) -> Dict[str, str]:
    hashes: Dict[str, str] = {}
    for rel_dir in rel_dirs:
        base = root / rel_dir
        if not base.exists():
            continue
        for file_path in sorted(base.rglob("*")):
            if file_path.is_file() and "__pycache__" not in file_path.parts:
                rel = file_path.relative_to(root).as_posix()
                hashes[rel] = _sha256_file(file_path)
    return hashes


def _read_core_version(source_core: Path) -> str:
    version_file = source_core / "ai" / "core" / "FRAMEWORK_VERSION"
    if version_file.is_file():
        version = version_file.read_text(encoding="utf-8").strip()
        if version:
            return version
    return "unknown"


def _validate_source_core(source_core: Path) -> None:
    required_paths = (
        source_core / "AI_RULES.md",
        source_core / "PLATFORM.md",
        source_core / "ai" / "core" / "schemas" / "project-config.schema.json",
        source_core / "scripts" / "project_contract.py",
        source_core / "templates" / "project" / "config.json",
    )
    missing = [str(p.relative_to(source_core)) for p in required_paths if not p.exists()]
    if missing:
        raise BootstrapError(
            "ERR_BOOTSTRAP_SOURCE_INVALID",
            f"Source core directory '{source_core}' is missing required framework files: {missing}",
        )


def _collect_managed_core_pairs(source_core: Path) -> List[Tuple[Path, str]]:
    """
    Collect `(src_file, target_rel_path)` pairs for Universal Core files that are
    installed when missing and overwritten only during `--upgrade`.
    """
    pairs: List[Tuple[Path, str]] = []
    for root_file in ("AI_RULES.md", "PLATFORM.md"):
        src = source_core / root_file
        if src.is_file():
            pairs.append((src, root_file))

    for src in sorted((source_core / "ai" / "core").rglob("*")):
        if src.is_file() and "__pycache__" not in src.parts and src.name != ".DS_Store":
            pairs.append((src, src.relative_to(source_core).as_posix()))

    for src in sorted((source_core / "scripts").glob("*.py")):
        if src.is_file():
            pairs.append((src, src.relative_to(source_core).as_posix()))

    for src in sorted((source_core / "templates" / "project").rglob("*")):
        if src.is_file() and "__pycache__" not in src.parts and src.name != ".DS_Store":
            pairs.append((src, src.relative_to(source_core).as_posix()))

    return pairs


def _collect_create_if_missing_pairs(source_core: Path) -> List[Tuple[Path, str]]:
    """
    Collect `(src_file, target_rel_path)` pairs that are created ONLY if missing
    in both bootstrap and `--upgrade` modes (never overwritten once present).
    """
    pairs: List[Tuple[Path, str]] = []

    for pointer in ("AGENTS.md", "CLAUDE.md", "GEMINI.md"):
        src = source_core / pointer
        if src.is_file():
            pairs.append((src, pointer))

    for work_file in ("ai/work/README.md", "ai/work/.gitignore"):
        src = source_core / work_file
        if src.is_file():
            pairs.append((src, work_file))

    template_root = source_core / "templates" / "project"
    for src in sorted(template_root.rglob("*")):
        if src.is_file() and "__pycache__" not in src.parts and src.name != ".DS_Store":
            rel_inside = src.relative_to(template_root).as_posix()
            pairs.append((src, f"ai/project/{rel_inside}"))

    return pairs


def _ensure_safe_target_path(target_repo: Path, rel_path: str) -> Path:
    dest = (target_repo / rel_path).resolve()
    target_resolved = target_repo.resolve()
    try:
        dest.relative_to(target_resolved)
    except ValueError as exc:
        raise BootstrapError(
            "ERR_BOOTSTRAP_PATH_ESCAPE",
            f"Refusing to write outside target repository: {rel_path}",
        ) from exc
    if dest.exists() and dest.is_symlink():
        raise BootstrapError(
            "ERR_BOOTSTRAP_SYMLINK_TARGET",
            f"Refusing to overwrite symlinked target path: {rel_path}",
        )
    return dest


def bootstrap_repository(
    target_repo: Path,
    source_core: Optional[Path] = None,
    upgrade: bool = False,
    dry_run: bool = False,
) -> BootstrapResult:
    """
    Bootstrap or upgrade Universal Core files in `target_repo`.

    - In initial bootstrap mode (`upgrade=False`), NO existing file is overwritten.
    - In upgrade mode (`upgrade=True`), ONLY Universal Core managed files are updated;
      every pre-existing file in `ai/project/` and `ai/work/` plus target repo files
      (including `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, source code, and `.gitignore`)
      is strictly preserved and verified by SHA-256 snapshot.
    """
    src_root = (source_core or FRAMEWORK_ROOT).resolve()
    dst_root = target_repo.resolve()

    if not dst_root.exists() or not dst_root.is_dir():
        raise BootstrapError(
            "ERR_BOOTSTRAP_TARGET_MISSING",
            f"Target repository directory does not exist: '{dst_root}'",
        )
    if dst_root == src_root:
        raise BootstrapError(
            "ERR_BOOTSTRAP_SELF_TARGET",
            "Target repository cannot be identical to the source framework repository.",
        )

    _validate_source_core(src_root)
    core_version = _read_core_version(src_root)
    mode = "upgrade" if upgrade else "bootstrap"

    # Snapshot every pre-existing file in project integration and work state
    # so we can deterministically guarantee zero unintended mutations.
    protected_before = _snapshot_tree_hashes(dst_root, ("ai/project", "ai/work"))

    result = BootstrapResult(
        success=True,
        mode=mode,
        dry_run=dry_run,
        source_core=str(src_root),
        target_repo=str(dst_root),
        core_version=core_version,
        preserved=sorted(protected_before.keys()),
    )

    core_pairs = _collect_managed_core_pairs(src_root)
    init_only_pairs = _collect_create_if_missing_pairs(src_root)

    for src_file, rel_path in core_pairs:
        dest_file = _ensure_safe_target_path(dst_root, rel_path)
        existed = dest_file.exists()
        if existed:
            if not upgrade:
                result.skipped_existing.append(rel_path)
                continue
            if _sha256_file(src_file) == _sha256_file(dest_file):
                result.skipped_existing.append(rel_path)
                continue
            if not dry_run:
                dest_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, dest_file)
            result.updated.append(rel_path)
        else:
            if not dry_run:
                dest_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, dest_file)
            result.created.append(rel_path)

    for src_file, rel_path in init_only_pairs:
        dest_file = _ensure_safe_target_path(dst_root, rel_path)
        if dest_file.exists():
            result.skipped_existing.append(rel_path)
            continue
        if not dry_run:
            dest_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dest_file)
        result.created.append(rel_path)

    if not dry_run:
        decisions_dir = dst_root / "ai" / "project" / "decisions"
        decisions_dir.mkdir(parents=True, exist_ok=True)
        for rel_path, before_digest in protected_before.items():
            current_path = dst_root / rel_path
            if not current_path.is_file() or _sha256_file(current_path) != before_digest:
                raise BootstrapError(
                    "ERR_PROJECT_INTEGRATION_MUTATED",
                    f"Protected project/work file mutated unexpectedly: {rel_path}",
                )

    if upgrade:
        result.next_steps = [
            "Review changes in Universal Core files (git status / git diff ai/core scripts).",
            "Verify project configuration survives unchanged: git diff ai/project/.",
            "Re-run contract & state checks: python3 -B scripts/project_contract.py --repo-root . --verify-docs --json && python3 -B scripts/validate_platform_state.py --repo-root .",
        ]
    else:
        result.next_steps = [
            "Edit ai/project/config.json to configure production_paths, test_paths, and verification.post_integration_commands.",
            "Replace placeholders in ai/project/*.md (overview.md, architecture.md, conventions.md, build-and-test.md, test-blockers.md).",
            "Ensure .worktrees/, ai/work/.local/, .scheduler_state.lock, and .git/approval.key are ignored by .gitignore.",
            "Validate setup: python3 -B scripts/project_contract.py --repo-root . --verify-docs --json && python3 -B scripts/validate_platform_state.py --repo-root .",
        ]

    return result


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Non-destructively bootstrap or upgrade the AI Autonomous Engineering Framework "
            "in a target repository."
        )
    )
    parser.add_argument(
        "--target-repo",
        required=True,
        help="Path to the new or existing target repository root.",
    )
    parser.add_argument(
        "--source-core",
        default=str(FRAMEWORK_ROOT),
        help="Path to the Universal Core framework repository (default: current framework checkout).",
    )
    parser.add_argument(
        "--upgrade",
        action="store_true",
        help=(
            "Update Universal Core files (ai/core/, scripts/, templates/project/, AI_RULES.md, PLATFORM.md) "
            "while strictly preserving ai/project/, ai/work/, and all existing project files."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute and report planned file additions/updates without modifying disk.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON summary.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        res = bootstrap_repository(
            target_repo=Path(args.target_repo),
            source_core=Path(args.source_core),
            upgrade=bool(args.upgrade),
            dry_run=bool(args.dry_run),
        )
    except BootstrapError as exc:
        if args.json:
            print(
                json.dumps(
                    {
                        "success": False,
                        "error_code": exc.code,
                        "message": exc.message,
                    },
                    indent=2,
                )
            )
        else:
            print(f"[ERROR] {exc.code}: {exc.message}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(asdict(res), indent=2))
    else:
        print(
            f"[OK] Framework {res.mode} (core v{res.core_version}, dry_run={res.dry_run}) "
            f"at {res.target_repo}"
        )
        print(
            f"     created={len(res.created)}, updated={len(res.updated)}, "
            f"preserved_project_work={len(res.preserved)}, skipped_existing={len(res.skipped_existing)}"
        )
        for idx, step in enumerate(res.next_steps, start=1):
            print(f"  {idx}. {step}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
