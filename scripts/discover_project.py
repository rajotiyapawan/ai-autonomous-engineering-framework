#!/usr/bin/env python3
# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Read-Only Automated Project Discovery & Adoption Proposal Generator.

Performs bounded, static inspection of a target repository using the Python
standard library only (never executing target-repository code or build tools)
to prepare a proposed `ai/project/config.json`, the five required project
documentation drafts, and a structured evidence/confidence report.

Safety invariants:
- Default execution performs ZERO filesystem writes.
- `--write-proposal <dir>` writes ONLY into a separate, explicitly specified
  proposal directory, refuses to target live `ai/project/`, and fails closed
  without overwriting any pre-existing file.
- Sensitive files (`.env*`, `local.properties`, keys, keystores, `.git/`) are
  never read. Symlinks are never followed and escaping symlinks are skipped.
- Every proposed `config.json` is validated against the canonical JSON Schema,
  semantic contract rules, and `resolve_verification_commands()` placeholder
  checks so incomplete proposals are reported explicitly as not ready.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import re
import shutil
import sys
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple


FRAMEWORK_ROOT = Path(__file__).resolve().parent.parent
if str(FRAMEWORK_ROOT) not in sys.path:
    sys.path.insert(0, str(FRAMEWORK_ROOT))

from scripts.project_contract import (  # noqa: E402
    DEFAULT_SCHEMA_REL_PATH,
    EXPECTED_SCHEMA_URI,
    ProjectContractError,
    _build_project_config,
    _validate_semantic_contract,
    load_schema,
    resolve_verification_commands,
    validate_against_schema_subset,
    validate_safe_relative_path,
)
from scripts.subprocess_utils import run_governed_git_cmd  # noqa: E402


DEFAULT_MAX_FILES = 20000
MAX_READ_BYTES = 262_144
DISCOVERY_REPORT_SCHEMA_VERSION = "1.0.0"

PRUNED_DIRS: Set[str] = {
    ".git",
    ".gradle",
    ".dart_tool",
    ".idea",
    ".mypy_cache",
    ".next",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    ".worktrees",
    "__pycache__",
    "build",
    "coverage",
    "dist",
    "node_modules",
    "target",
    "venv",
}

SENSITIVE_EXACT_NAMES: Set[str] = {
    ".env",
    "approval.key",
    "credentials.json",
    "id_ecdsa",
    "id_ed25519",
    "id_rsa",
    "local.properties",
    "secrets.json",
    "service-account.json",
}

SENSITIVE_PREFIXES: Tuple[str, ...] = (".env.",)
SENSITIVE_SUFFIXES: Tuple[str, ...] = (
    ".jks",
    ".key",
    ".keystore",
    ".p12",
    ".pem",
    ".pfx",
    ".secret",
)

REQUIRED_PROJECT_DOCS: Tuple[str, ...] = (
    "ai/project/overview.md",
    "ai/project/architecture.md",
    "ai/project/conventions.md",
    "ai/project/build-and-test.md",
    "ai/project/test-blockers.md",
)

OPTIONAL_PROJECT_DOCS: Tuple[str, ...] = (
    "ai/project/README.md",
    "ai/project/glossary.md",
)

_INVALID_PROJECT_NAME_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_TOML_SECTION_RE = re.compile(r"^\s*\[([^\]]+)\]\s*$")
_TOML_KV_RE = re.compile(r'^\s*([a-zA-Z0-9_-]+)\s*=\s*"([^"]*)"')
_GRADLE_ROOT_NAME_RE = re.compile(r'rootProject\.name\s*=\s*["\']([^"\']+)["\']')
_GRADLE_INCLUDE_RE = re.compile(r'include\s*\(([^)]+)\)|include\s+(.+)')
_QUOTED_STR_RE = re.compile(r'["\']([^"\']+)["\']')
_GO_MODULE_RE = re.compile(r"^\s*module\s+(\S+)", re.MULTILINE)
_CI_RUN_RE = re.compile(r"^\s*(?:-\s*)?run:\s*(.+)$")


class DiscoverProjectError(RuntimeError):
    """Fail-closed discovery or proposal-writing error."""

    def __init__(self, code: str, message: str, details: Optional[List[str]] = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.details = details or []


@dataclass
class FieldEvidence:
    field: str
    value: Any
    confidence: str
    status: str
    evidence: List[str] = field(default_factory=list)
    notes: str = ""


@dataclass
class VerificationCandidate:
    name: str
    command: List[str]
    timeout_seconds: int
    working_dir: Optional[str]
    tool_available: Optional[bool]
    confidence: str
    status: str
    evidence: List[str] = field(default_factory=list)
    notes: str = ""


@dataclass
class StackCandidate:
    build_system: str
    root: str
    languages: List[str]
    manifest_files: List[str]
    source_paths: List[str]
    test_paths: List[str]
    config_files: List[str]
    ignored_build_paths: List[str]
    ignored_file_extensions: List[str]
    verification_candidates: List[VerificationCandidate]
    targeted_test_hint: Optional[str]
    build_serialization_enabled: bool
    lock_name: str
    evidence: List[str]
    name_hint: Optional[str] = None
    description_hint: Optional[str] = None
    notes: List[str] = field(default_factory=list)
    modules: List[str] = field(default_factory=list)


@dataclass
class ScanResult:
    files: List[str]
    file_set: Set[str]
    dirs: Set[str]
    pruned_dirs_seen: Set[str]
    files_scanned: int
    max_files: int
    truncated: bool
    skipped_symlinks: List[str]
    skipped_symlink_count: int
    sensitive_files_skipped: List[str]


def _sanitize_project_name(raw: str) -> str:
    cleaned = _INVALID_PROJECT_NAME_RE.sub("-", raw.strip()).strip(".-_")
    return cleaned or "my-project"


def _is_sensitive_rel_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    parts = [p.lower() for p in norm.split("/") if p]
    if not parts:
        return True
    if ".git" in parts:
        return True
    basename = parts[-1]
    if basename in SENSITIVE_EXACT_NAMES:
        return True
    if any(basename.startswith(prefix) for prefix in SENSITIVE_PREFIXES):
        return True
    if any(basename.endswith(suffix) for suffix in SENSITIVE_SUFFIXES):
        return True
    return False


def _is_within_root(root_resolved: Path, candidate: Path) -> bool:
    try:
        return os.path.commonpath([str(root_resolved), str(candidate)]) == str(root_resolved)
    except ValueError:
        return False


def _safe_read_text(repo_root: Path, rel_path: str) -> Optional[str]:
    """
    Safely read a repository-relative UTF-8 text file without following symlinks,
    escaping `repo_root`, reading sensitive files, or reading beyond `MAX_READ_BYTES`.
    """
    if _is_sensitive_rel_path(rel_path):
        return None
    try:
        safe_rel = validate_safe_relative_path(rel_path, "discovery_read_path")
    except ProjectContractError:
        return None

    root_resolved = repo_root.resolve()
    joined = root_resolved / safe_rel
    if joined.is_symlink():
        return None
    try:
        resolved = joined.resolve(strict=True)
    except OSError:
        return None
    if not _is_within_root(root_resolved, resolved) or not resolved.is_file():
        return None

    try:
        with resolved.open("rb") as handle:
            raw = handle.read(MAX_READ_BYTES)
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return None


def _scan_repo_tree(repo_root: Path, max_files: int = DEFAULT_MAX_FILES) -> ScanResult:
    """Walk `repo_root` with bounded traversal, pruning, symlink safety, and secret avoidance."""
    root_resolved = repo_root.resolve()
    files: List[str] = []
    file_set: Set[str] = set()
    dirs: Set[str] = set()
    pruned_dirs_seen: Set[str] = set()
    skipped_symlinks: List[str] = []
    skipped_symlink_count = 0
    sensitive_files_skipped: List[str] = []
    files_scanned = 0
    truncated = False

    def _record_symlink(rel: str) -> None:
        nonlocal skipped_symlink_count
        skipped_symlink_count += 1
        if len(skipped_symlinks) < 50:
            skipped_symlinks.append(rel)

    for current_dir, dirnames, filenames in os.walk(root_resolved, topdown=True, followlinks=False):
        current_path = Path(current_dir)
        kept_dirs: List[str] = []
        for dname in sorted(dirnames):
            child = current_path / dname
            rel_dir = child.relative_to(root_resolved).as_posix()
            if child.is_symlink():
                _record_symlink(rel_dir)
                continue
            if dname in PRUNED_DIRS:
                if dname != ".git":
                    pruned_dirs_seen.add(f"{rel_dir}/")
                continue
            dirs.add(f"{rel_dir}/")
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            if files_scanned >= max_files:
                truncated = True
                break
            child = current_path / fname
            rel_file = child.relative_to(root_resolved).as_posix()
            if child.is_symlink():
                _record_symlink(rel_file)
                continue
            if _is_sensitive_rel_path(rel_file):
                if len(sensitive_files_skipped) < 50:
                    sensitive_files_skipped.append(rel_file)
                continue
            files_scanned += 1
            files.append(rel_file)
            file_set.add(rel_file)

        if truncated:
            dirnames[:] = []
            break

    return ScanResult(
        files=files,
        file_set=file_set,
        dirs=dirs,
        pruned_dirs_seen=pruned_dirs_seen,
        files_scanned=files_scanned,
        max_files=max_files,
        truncated=truncated,
        skipped_symlinks=skipped_symlinks,
        skipped_symlink_count=skipped_symlink_count,
        sensitive_files_skipped=sensitive_files_skipped,
    )


def _discover_default_branch(repo_root: Path) -> FieldEvidence:
    """Inspect Git metadata read-only to infer the default branch without mutating the repo."""
    if not (repo_root / ".git").exists():
        return FieldEvidence(
            field="project.default_branch",
            value="main",
            confidence="low",
            status="inferred",
            evidence=[],
            notes="No .git metadata found; defaulted to 'main' (unverified).",
        )

    try:
        sym = run_governed_git_cmd(
            ["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        ref = (sym.stdout or "").strip()
        if sym.returncode == 0 and "/" in ref:
            branch = ref.split("/", 1)[1].strip()
            if branch:
                return FieldEvidence(
                    field="project.default_branch",
                    value=branch,
                    confidence="high",
                    status="verified_static",
                    evidence=[".git:refs/remotes/origin/HEAD"],
                    notes="Resolved from local origin/HEAD symbolic reference.",
                )
    except Exception:
        pass

    try:
        cur = run_governed_git_cmd(
            ["git", "branch", "--show-current"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        branch = (cur.stdout or "").strip()
        if cur.returncode == 0 and branch:
            return FieldEvidence(
                field="project.default_branch",
                value=branch,
                confidence="medium",
                status="inferred",
                evidence=[".git:HEAD"],
                notes="origin/HEAD not set; inferred from current checked-out branch.",
            )
    except Exception:
        pass

    return FieldEvidence(
        field="project.default_branch",
        value="main",
        confidence="low",
        status="inferred",
        evidence=[".git"],
        notes="Detached HEAD or unreadable Git ref; defaulted to 'main' (unverified).",
    )


def _join_rel(prefix: str, child: str) -> str:
    if not prefix:
        return child
    return f"{prefix.rstrip('/')}/{child.lstrip('/')}"


def _parse_simple_toml_section(text: str, section_name: str) -> Dict[str, str]:
    values: Dict[str, str] = {}
    current = ""
    for line in text.splitlines():
        sec_match = _TOML_SECTION_RE.match(line)
        if sec_match:
            current = sec_match.group(1).strip()
            continue
        if current == section_name:
            kv = _TOML_KV_RE.match(line)
            if kv:
                values[kv.group(1)] = kv.group(2)
    return values


def _tool_available(executable: str) -> Optional[bool]:
    if executable.startswith("./"):
        return None
    return shutil.which(executable) is not None


def _detect_python_stack(repo_root: Path, prefix: str, scan: ScanResult) -> Optional[StackCandidate]:
    markers = [
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "pytest.ini",
        "uv.lock",
        "poetry.lock",
        "requirements.txt",
        "requirements-dev.txt",
    ]
    found_manifests = [_join_rel(prefix, m) for m in markers if _join_rel(prefix, m) in scan.file_set]
    if not found_manifests:
        return None

    name_hint: Optional[str] = None
    desc_hint: Optional[str] = None
    uses_pytest = _join_rel(prefix, "pytest.ini") in scan.file_set
    evidence = list(found_manifests)

    pyproject_rel = _join_rel(prefix, "pyproject.toml")
    if pyproject_rel in scan.file_set:
        text = _safe_read_text(repo_root, pyproject_rel) or ""
        proj_sec = _parse_simple_toml_section(text, "project")
        name_hint = proj_sec.get("name")
        desc_hint = proj_sec.get("description")
        if "tool.pytest" in text or re.search(r'\bpytest\b', text):
            uses_pytest = True
            evidence.append(f"{pyproject_rel}:pytest")

    for req_name in ("requirements.txt", "requirements-dev.txt"):
        req_rel = _join_rel(prefix, req_name)
        if req_rel in scan.file_set:
            req_text = _safe_read_text(repo_root, req_rel) or ""
            if re.search(r"(?im)^\s*pytest\b", req_text):
                uses_pytest = True
                evidence.append(f"{req_rel}:pytest")

    source_paths: List[str] = []
    for cand in ("src/", "lib/", "app/"):
        rel_dir = _join_rel(prefix, cand)
        if rel_dir in scan.dirs:
            source_paths.append(rel_dir)

    test_paths: List[str] = []
    for cand in ("tests/", "test/"):
        rel_dir = _join_rel(prefix, cand)
        if rel_dir in scan.dirs:
            test_paths.append(rel_dir)

    # Detect unittest usage statically inside discovered test files.
    uses_unittest = False
    if not uses_pytest:
        test_prefix_tuple = tuple(test_paths)
        for rel_file in scan.files:
            if rel_file.endswith(".py") and (
                (test_prefix_tuple and rel_file.startswith(test_prefix_tuple))
                or Path(rel_file).name.startswith("test_")
            ):
                t_text = _safe_read_text(repo_root, rel_file) or ""
                if re.search(r"(?m)^\s*(import unittest|from unittest\b)", t_text):
                    uses_unittest = True
                    evidence.append(f"{rel_file}:unittest")
                    break

    if not source_paths:
        # Check for top-level Python packages under `prefix`.
        base_depth = 0 if not prefix else len(prefix.rstrip("/").split("/"))
        for rel_file in scan.files:
            parts = rel_file.split("/")
            if prefix and not rel_file.startswith(prefix.rstrip("/") + "/"):
                continue
            if len(parts) == base_depth + 2 and parts[-1] == "__init__.py":
                pkg_dir = "/".join(parts[:-1]) + "/"
                if pkg_dir not in test_paths:
                    source_paths.append(pkg_dir)
        source_paths = sorted(set(source_paths))

    working_dir = prefix.rstrip("/") or None
    cmd_name = "pytest" if uses_pytest else "python-unittest"
    if uses_pytest:
        cmd = ["python3", "-B", "-m", "pytest", "-q"]
        conf = "high" if test_paths else "medium"
        hint = "python3 -B -m pytest <test-file>"
        notes = ["Static pytest configuration detected (not run)."]
    else:
        test_dir_arg = "tests"
        if test_paths:
            test_dir_arg = Path(test_paths[0].rstrip("/")).name
        cmd = ["python3", "-B", "-m", "unittest", "discover", "-s", test_dir_arg, "-v"]
        conf = "high" if (uses_unittest and test_paths) else "medium"
        hint = "python3 -B -m unittest <module>"
        notes = [
            "Static unittest signal detected (not run)."
            if uses_unittest
            else "No pytest config found; proposed stdlib unittest discovery (not run)."
        ]

    available = _tool_available(cmd[0])
    status = "tool_unavailable" if available is False else ("inferred" if conf != "high" else "verified_static")
    if available is False:
        notes.append(f"Executable '{cmd[0]}' not found on PATH.")

    vc = VerificationCandidate(
        name=_sanitize_project_name(f"{prefix.rstrip('/')}-{cmd_name}" if prefix else cmd_name),
        command=cmd,
        timeout_seconds=300,
        working_dir=working_dir,
        tool_available=available,
        confidence=conf,
        status=status,
        evidence=evidence,
        notes=" ".join(notes),
    )

    ignored_dirs = [
        d for d in (
            _join_rel(prefix, "__pycache__/"),
            _join_rel(prefix, ".pytest_cache/"),
            _join_rel(prefix, "build/"),
            _join_rel(prefix, "dist/"),
        )
        if d in scan.pruned_dirs_seen or d.endswith(("__pycache__/", "build/", "dist/"))
    ]

    return StackCandidate(
        build_system="python",
        root=prefix or ".",
        languages=["python"],
        manifest_files=found_manifests,
        source_paths=source_paths,
        test_paths=test_paths,
        config_files=found_manifests,
        ignored_build_paths=sorted(set(ignored_dirs)),
        ignored_file_extensions=[".pyc", ".pyo", ".log", ".tmp"],
        verification_candidates=[vc],
        targeted_test_hint=hint,
        build_serialization_enabled=False,
        lock_name="default_build_lock",
        evidence=evidence,
        name_hint=name_hint,
        description_hint=desc_hint,
        notes=notes,
    )


def _detect_gradle_stack(repo_root: Path, prefix: str, scan: ScanResult) -> Optional[StackCandidate]:
    markers = ["settings.gradle.kts", "settings.gradle", "build.gradle.kts", "build.gradle"]
    found_manifests = [_join_rel(prefix, m) for m in markers if _join_rel(prefix, m) in scan.file_set]
    if not found_manifests:
        return None

    evidence = list(found_manifests)
    name_hint: Optional[str] = None
    modules: List[str] = []

    for settings_name in ("settings.gradle.kts", "settings.gradle"):
        settings_rel = _join_rel(prefix, settings_name)
        if settings_rel in scan.file_set:
            text = _safe_read_text(repo_root, settings_rel) or ""
            root_match = _GRADLE_ROOT_NAME_RE.search(text)
            if root_match:
                name_hint = root_match.group(1).strip()
            for inc_match in _GRADLE_INCLUDE_RE.finditer(text):
                blob = inc_match.group(1) or inc_match.group(2) or ""
                for mod in _QUOTED_STR_RE.findall(blob):
                    clean = mod.strip().lstrip(":")
                    if clean and clean not in modules:
                        modules.append(clean)
            if modules:
                evidence.append(f"{settings_rel}:include")

    scope_prefix = prefix.rstrip("/") + "/" if prefix else ""
    scoped_files = [f for f in scan.files if not scope_prefix or f.startswith(scope_prefix)]
    scoped_dirs = [d for d in scan.dirs if not scope_prefix or d.startswith(scope_prefix)]

    languages: List[str] = []
    if any(f.endswith((".kt", ".kts")) for f in scoped_files):
        languages.append("kotlin")
    if any(f.endswith(".java") for f in scoped_files):
        languages.append("java")
    if not languages:
        languages.append("kotlin")

    source_paths: List[str] = []
    test_paths: List[str] = []
    for rel_dir in sorted(scoped_dirs):
        if rel_dir.endswith("/src/main/") or rel_dir == "src/main/":
            source_paths.append(rel_dir)
        elif re.search(r"(^|/)src/(test|androidTest)[^/]*/$", rel_dir):
            test_paths.append(rel_dir)

    if not source_paths and modules:
        for mod in modules:
            mod_dir = _join_rel(prefix, mod.replace(":", "/") + "/src/main/")
            if mod_dir in scan.dirs:
                source_paths.append(mod_dir)

    config_files = list(found_manifests)
    libs_toml = _join_rel(prefix, "gradle/libs.versions.toml")
    if libs_toml in scan.file_set:
        config_files.append(libs_toml)
    for rel_file in scoped_files:
        if rel_file.endswith(("build.gradle.kts", "build.gradle")) and rel_file not in config_files:
            config_files.append(rel_file)

    gradlew_rel = _join_rel(prefix, "gradlew")
    has_gradlew = gradlew_rel in scan.file_set
    if has_gradlew:
        gradlew_path = repo_root / gradlew_rel
        available: Optional[bool] = gradlew_path.is_file() and os.access(gradlew_path, os.X_OK)
        exe = "./gradlew"
        evidence.append(gradlew_rel)
    else:
        exe = "gradle"
        available = _tool_available("gradle")

    is_android = any(
        "android" in (_safe_read_text(repo_root, mf) or "").lower()
        for mf in found_manifests
    )
    if is_android and "app" in modules:
        cmd = [exe, ":app:testDebugUnitTest"]
        note = "Android Gradle project detected; flavor/variant task name is unverified (not run)."
    else:
        cmd = [exe, "test"]
        note = "Gradle project detected; test task is inferred and not run."

    if available is False:
        note += f" Executable '{exe}' missing or not executable."

    vc = VerificationCandidate(
        name=_sanitize_project_name(f"{prefix.rstrip('/')}-gradle-tests" if prefix else "gradle-unit-tests"),
        command=cmd,
        timeout_seconds=900,
        working_dir=prefix.rstrip("/") or None,
        tool_available=available,
        confidence="medium",
        status="tool_unavailable" if available is False else "inferred",
        evidence=evidence,
        notes=note,
    )

    ignored_dirs = [
        _join_rel(prefix, "build/"),
        _join_rel(prefix, ".gradle/"),
    ]
    return StackCandidate(
        build_system="gradle",
        root=prefix or ".",
        languages=languages,
        manifest_files=found_manifests,
        source_paths=sorted(set(source_paths)),
        test_paths=sorted(set(test_paths)),
        config_files=sorted(set(config_files)),
        ignored_build_paths=ignored_dirs,
        ignored_file_extensions=[".class", ".jar", ".aar", ".log", ".tmp"],
        verification_candidates=[vc],
        targeted_test_hint=f"{exe} <module>:testDebugUnitTest --tests <Class>" if is_android else f"{exe} test --tests <Class>",
        build_serialization_enabled=True,
        lock_name="gradle_build_lock",
        evidence=evidence,
        name_hint=name_hint,
        notes=[note],
        modules=modules,
    )


def _detect_node_stack(repo_root: Path, prefix: str, scan: ScanResult) -> Optional[StackCandidate]:
    pkg_rel = _join_rel(prefix, "package.json")
    if pkg_rel not in scan.file_set:
        return None

    evidence = [pkg_rel]
    raw = _safe_read_text(repo_root, pkg_rel)
    pkg_data: Dict[str, Any] = {}
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                pkg_data = parsed
        except json.JSONDecodeError:
            pkg_data = {}

    name_hint = pkg_data.get("name") if isinstance(pkg_data.get("name"), str) else None
    desc_hint = pkg_data.get("description") if isinstance(pkg_data.get("description"), str) else None

    if _join_rel(prefix, "pnpm-lock.yaml") in scan.file_set:
        pm = "pnpm"
        evidence.append(_join_rel(prefix, "pnpm-lock.yaml"))
    elif _join_rel(prefix, "yarn.lock") in scan.file_set:
        pm = "yarn"
        evidence.append(_join_rel(prefix, "yarn.lock"))
    else:
        pm = "npm"
        lock_rel = _join_rel(prefix, "package-lock.json")
        if lock_rel in scan.file_set:
            evidence.append(lock_rel)

    tsconfig_rel = _join_rel(prefix, "tsconfig.json")
    scope_prefix = prefix.rstrip("/") + "/" if prefix else ""
    has_ts = tsconfig_rel in scan.file_set or any(
        f.endswith((".ts", ".tsx")) and (not scope_prefix or f.startswith(scope_prefix))
        for f in scan.files
    )
    languages = ["typescript"] if has_ts else ["javascript"]
    config_files = [pkg_rel] + ([tsconfig_rel] if tsconfig_rel in scan.file_set else [])

    source_paths = [
        _join_rel(prefix, d) for d in ("src/", "packages/", "lib/", "app/")
        if _join_rel(prefix, d) in scan.dirs
    ]
    test_paths = [
        _join_rel(prefix, d) for d in ("tests/", "test/", "__tests__/")
        if _join_rel(prefix, d) in scan.dirs
    ]

    scripts = pkg_data.get("scripts") if isinstance(pkg_data.get("scripts"), dict) else {}
    test_script = str(scripts.get("test", "")).strip()
    notes: List[str] = []
    verification_candidates: List[VerificationCandidate] = []
    available = _tool_available(pm)
    working_dir = prefix.rstrip("/") or None

    if test_script and "no test specified" not in test_script.lower():
        evidence.append(f"{pkg_rel}:scripts.test")
        verification_candidates.append(
            VerificationCandidate(
                name=_sanitize_project_name(f"{prefix.rstrip('/')}-{pm}-test" if prefix else f"{pm}-test"),
                command=[pm, "test"],
                timeout_seconds=300,
                working_dir=working_dir,
                tool_available=available,
                confidence="high" if available is not False else "medium",
                status="tool_unavailable" if available is False else "verified_static",
                evidence=list(evidence),
                notes=(
                    f"package.json scripts.test='{test_script}' (not run)."
                    + (f" Executable '{pm}' not found on PATH." if available is False else "")
                ),
            )
        )
    else:
        notes.append("No usable scripts.test found in package.json; manual verification command required.")

    typecheck_script = str(scripts.get("typecheck", "")).strip()
    if typecheck_script:
        verification_candidates.append(
            VerificationCandidate(
                name=_sanitize_project_name(f"{prefix.rstrip('/')}-typecheck" if prefix else "typecheck"),
                command=[pm, "run", "typecheck"],
                timeout_seconds=180,
                working_dir=working_dir,
                tool_available=available,
                confidence="medium",
                status="tool_unavailable" if available is False else "inferred",
                evidence=[f"{pkg_rel}:scripts.typecheck"],
                notes=f"package.json scripts.typecheck='{typecheck_script}' (not run).",
            )
        )

    return StackCandidate(
        build_system=pm,
        root=prefix or ".",
        languages=languages,
        manifest_files=[pkg_rel],
        source_paths=source_paths,
        test_paths=test_paths,
        config_files=config_files,
        ignored_build_paths=[_join_rel(prefix, "dist/"), _join_rel(prefix, "node_modules/"), _join_rel(prefix, "coverage/")],
        ignored_file_extensions=[".js", ".d.ts", ".map", ".log", ".tmp"],
        verification_candidates=verification_candidates,
        targeted_test_hint=f"{pm} test -- <test-file>",
        build_serialization_enabled=False,
        lock_name="default_build_lock",
        evidence=evidence,
        name_hint=name_hint,
        description_hint=desc_hint,
        notes=notes,
    )


def _detect_go_stack(repo_root: Path, prefix: str, scan: ScanResult) -> Optional[StackCandidate]:
    gomod_rel = _join_rel(prefix, "go.mod")
    if gomod_rel not in scan.file_set:
        return None
    text = _safe_read_text(repo_root, gomod_rel) or ""
    mod_match = _GO_MODULE_RE.search(text)
    name_hint = mod_match.group(1).rsplit("/", 1)[-1] if mod_match else None
    source_paths = [
        _join_rel(prefix, d) for d in ("cmd/", "internal/", "pkg/", "src/")
        if _join_rel(prefix, d) in scan.dirs
    ]
    available = _tool_available("go")
    notes = ["go.mod detected (not run)."]
    if available is False:
        notes.append("Executable 'go' not found on PATH.")
    vc = VerificationCandidate(
        name=_sanitize_project_name(f"{prefix.rstrip('/')}-go-test" if prefix else "go-test"),
        command=["go", "test", "./..."],
        timeout_seconds=300,
        working_dir=prefix.rstrip("/") or None,
        tool_available=available,
        confidence="high" if available is not False else "medium",
        status="tool_unavailable" if available is False else "verified_static",
        evidence=[gomod_rel],
        notes=" ".join(notes),
    )
    return StackCandidate(
        build_system="go",
        root=prefix or ".",
        languages=["go"],
        manifest_files=[gomod_rel],
        source_paths=source_paths,
        test_paths=[],
        config_files=[gomod_rel],
        ignored_build_paths=[_join_rel(prefix, "build/"), _join_rel(prefix, "dist/")],
        ignored_file_extensions=[".log", ".tmp", ".test"],
        verification_candidates=[vc],
        targeted_test_hint="go test ./path/to/pkg -run TestName",
        build_serialization_enabled=False,
        lock_name="default_build_lock",
        evidence=[gomod_rel],
        name_hint=name_hint,
        notes=notes,
    )


def _detect_rust_stack(repo_root: Path, prefix: str, scan: ScanResult) -> Optional[StackCandidate]:
    cargo_rel = _join_rel(prefix, "Cargo.toml")
    if cargo_rel not in scan.file_set:
        return None
    text = _safe_read_text(repo_root, cargo_rel) or ""
    pkg_sec = _parse_simple_toml_section(text, "package")
    source_paths = [_join_rel(prefix, "src/")] if _join_rel(prefix, "src/") in scan.dirs else []
    test_paths = [_join_rel(prefix, "tests/")] if _join_rel(prefix, "tests/") in scan.dirs else []
    available = _tool_available("cargo")
    notes = ["Cargo.toml detected (not run)."]
    if available is False:
        notes.append("Executable 'cargo' not found on PATH.")
    vc = VerificationCandidate(
        name=_sanitize_project_name(f"{prefix.rstrip('/')}-cargo-test" if prefix else "cargo-test"),
        command=["cargo", "test"],
        timeout_seconds=600,
        working_dir=prefix.rstrip("/") or None,
        tool_available=available,
        confidence="high" if available is not False else "medium",
        status="tool_unavailable" if available is False else "verified_static",
        evidence=[cargo_rel],
        notes=" ".join(notes),
    )
    return StackCandidate(
        build_system="cargo",
        root=prefix or ".",
        languages=["rust"],
        manifest_files=[cargo_rel],
        source_paths=source_paths,
        test_paths=test_paths,
        config_files=[cargo_rel],
        ignored_build_paths=[_join_rel(prefix, "target/")],
        ignored_file_extensions=[".rlib", ".rmeta", ".log", ".tmp"],
        verification_candidates=[vc],
        targeted_test_hint="cargo test <test_name>",
        build_serialization_enabled=False,
        lock_name="default_build_lock",
        evidence=[cargo_rel],
        name_hint=pkg_sec.get("name"),
        description_hint=pkg_sec.get("description"),
        notes=notes,
    )


def _discover_ci_hints(repo_root: Path, scan: ScanResult) -> List[Dict[str, str]]:
    hints: List[Dict[str, str]] = []
    for rel_file in scan.files:
        if not rel_file.startswith(".github/workflows/") or not rel_file.endswith((".yml", ".yaml")):
            continue
        text = _safe_read_text(repo_root, rel_file) or ""
        for line in text.splitlines():
            match = _CI_RUN_RE.match(line)
            if match:
                snippet = match.group(1).strip()
                if snippet and snippet != "|" and snippet != ">":
                    hints.append({"file": rel_file, "run_hint": snippet})
                    if len(hints) >= 20:
                        return hints
    return hints


def _detect_stacks(repo_root: Path, scan: ScanResult) -> List[StackCandidate]:
    detectors = (
        _detect_python_stack,
        _detect_gradle_stack,
        _detect_node_stack,
        _detect_go_stack,
        _detect_rust_stack,
    )

    stacks: List[StackCandidate] = []
    root_gradle_modules: Set[str] = set()
    for detector in detectors:
        found = detector(repo_root, "", scan)
        if found is not None:
            stacks.append(found)
            if found.build_system == "gradle":
                root_gradle_modules.update(
                    mod.split(":", 1)[0] for mod in found.modules if mod
                )

    # Inspect immediate child directories (depth 1) to catch multi-stack monorepos,
    # skipping subproject modules already owned by the root Gradle build.
    child_dirs = sorted(
        d.rstrip("/") for d in scan.dirs
        if "/" not in d.rstrip("/")
        and d.rstrip("/") not in {"ai", "docs", "scripts", "examples", "templates", ".github"}
        and d.rstrip("/") not in root_gradle_modules
    )
    for prefix in child_dirs:
        for detector in detectors:
            found = detector(repo_root, prefix, scan)
            if found is not None:
                stacks.append(found)
    return stacks


def _dedupe_preserve_order(items: Sequence[str]) -> List[str]:
    seen: Set[str] = set()
    out: List[str] = []
    for item in items:
        norm = item.strip()
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def _validate_proposal_config(
    proposed_config: Dict[str, Any],
    repo_root: Path,
    schema_path: Optional[Path] = None,
) -> Dict[str, Any]:
    resolved_schema = schema_path
    if resolved_schema is None:
        repo_schema = (repo_root / DEFAULT_SCHEMA_REL_PATH).resolve()
        core_schema = (FRAMEWORK_ROOT / DEFAULT_SCHEMA_REL_PATH).resolve()
        resolved_schema = repo_schema if repo_schema.exists() else core_schema

    schema_errors: List[str] = []
    semantic_errors: List[str] = []
    placeholder_errors: List[str] = []

    try:
        schema = load_schema(resolved_schema)
        if schema.get("$schema") != EXPECTED_SCHEMA_URI:
            schema_errors.append("Schema is not Draft-07.")
        schema_errors.extend(validate_against_schema_subset(proposed_config, schema))
    except ProjectContractError as exc:
        schema_errors.append(str(exc))

    if not schema_errors:
        try:
            _validate_semantic_contract(proposed_config, repo_root, verify_docs=False)
            built = _build_project_config(
                proposed_config,
                repo_root.resolve(),
                repo_root.resolve() / "ai" / "project" / "config.json",
            )
            resolve_verification_commands(built)
        except ProjectContractError as exc:
            if exc.code == "ERR_VERIFICATION_COMMAND_PLACEHOLDER":
                placeholder_errors.append(str(exc))
            else:
                semantic_errors.append(str(exc))

    schema_valid = not schema_errors and not semantic_errors
    ready = schema_valid and not placeholder_errors
    return {
        "schema_valid": schema_valid,
        "ready_for_adoption": ready,
        "status": "VALID_PROPOSAL" if ready else "PROPOSAL_INCOMPLETE",
        "schema_errors": schema_errors,
        "semantic_errors": semantic_errors,
        "placeholder_errors": placeholder_errors,
    }


def _render_proposed_docs(
    proposed_config: Dict[str, Any],
    stacks: List[StackCandidate],
    open_decisions: List[str],
    existing_docs: List[str],
    ci_hints: List[Dict[str, str]],
) -> Dict[str, str]:
    proj = proposed_config["project"]
    paths = proposed_config["paths"]
    ver = proposed_config["verification"]

    module_rows = []
    for st in stacks:
        for sp in st.source_paths or [st.root]:
            module_rows.append(f"| `{sp}` | `{st.root}` | {st.build_system} source (unverified) | `source` |")
        for tp in st.test_paths:
            module_rows.append(f"| `{tp}` | `{st.root}` | {st.build_system} tests (unverified) | `test` |")
    if not module_rows:
        module_rows.append("| `<unknown>` | `.` | No recognized source/test directories detected (unverified) | `unknown` |")

    proof_paths = _dedupe_preserve_order(
        [m for st in stacks for m in st.manifest_files]
    )
    overview = "\n".join([
        "# Project Overview",
        "",
        f"Proposed declarative overview for `{proj['name']}` (generated from static read-only discovery; unverified until human review).",
        "",
        "## Modules / Components",
        "",
        "| Path | Stack Root | Purpose | Type |",
        "| :--- | :--- | :--- | :--- |",
        *module_rows,
        "",
        "## Tech Stack Facts",
        "",
        f"- **Languages**: {', '.join(proj.get('primary_languages') or []) or 'Unknown (unverified)'}",
        f"- **Build System**: `{proj.get('build_system', 'custom')}`",
        f"- **Evidence Files**: {', '.join(f'`{p}`' for p in proof_paths) or 'None detected'}",
        "",
        "## Existing Documentation Links",
        "",
        *([f"- [`{d}`](../../{d})" for d in existing_docs] or ["- None detected."]),
        "",
        "## Open Decisions",
        "",
        *([f"- {item}" for item in open_decisions] or ["- None."]),
        "",
    ])

    architecture = "\n".join([
        "# Architecture",
        "",
        "Draft architecture summary derived strictly from static directory and manifest discovery (unverified).",
        "",
        "## Detected Stack Roots",
        "",
        *([
            f"- `{st.root}` (`{st.build_system}`): modules={', '.join(st.modules) or 'n/a'}, manifests={', '.join(st.manifest_files)}"
            for st in stacks
        ] or ["- No stack roots detected (unverified)."]),
        "",
        "## Layering & Entry Points",
        "- Pattern: `(unverified — confirm manually)`",
        "- Entry Points: `(unverified — confirm manually)`",
        "",
        "## Open Decisions",
        "",
        *([f"- {item}" for item in open_decisions] or ["- None."]),
        "",
    ])

    conventions = "\n".join([
        "# Code & Testing Conventions",
        "",
        "Path classification authority is [`config.json`](config.json). Entries below reflect static discovery only (unverified).",
        "",
        "## Production vs. Non-Production Paths",
        f"- **Production Paths**: {', '.join(f'`{p}`' for p in paths['production_paths'])}",
        f"- **Production Config Files**: {', '.join(f'`{p}`' for p in paths.get('production_config_files', [])) or 'None detected'}",
        f"- **Test Paths**: {', '.join(f'`{p}`' for p in paths['test_paths'])}",
        f"- **Non-Production Paths**: {', '.join(f'`{p}`' for p in paths.get('non_production_paths', []))}",
        "",
        "## Coding & Testing Standards",
        "- Style / lint rules: `(unverified)`",
        "- Testing conventions: `(unverified)`",
        "",
    ])

    cmd_rows = []
    for cmd in ver["post_integration_commands"]:
        argv_str = " ".join(cmd["command"])
        wd = f" (cwd: `{cmd['working_dir']}`)" if cmd.get("working_dir") else ""
        cmd_rows.append(f"| `{cmd['name']}` | `{argv_str}`{wd} | `(not run)` |")

    build_and_test = "\n".join([
        "# Build and Test Guide",
        "",
        "Proposed verification commands synchronized with [`config.json`](config.json). All discovered commands are marked `(not run)`.",
        "",
        "## Post-Integration Commands",
        "",
        "| Name | Command (argv) | Status |",
        "| :--- | :--- | :--- |",
        *cmd_rows,
        "",
        "## Targeted Test Hint",
        f"- `{ver.get('targeted_test_command_hint') or '<your-test-runner> <target-test>'}` `(not run)`",
        "",
        "## Contract Validation",
        "```bash",
        "python3 -B scripts/project_contract.py --repo-root . --verify-docs",
        "```",
        "",
        "## CI Hints (Advisory Only, Not Run)",
        *([f"- `{h['file']}`: `{h['run_hint']}`" for h in ci_hints[:10]] or ["- None detected."]),
        "",
        "## Open Decisions",
        *([f"- {item}" for item in open_decisions] or ["- None."]),
        "",
    ])

    test_blockers = "\n".join([
        "# Test Blockers and Debt Registry",
        "",
        "Initial registry created by read-only project discovery (no tests executed).",
        "",
        "## Known Active Blockers",
        "",
        "| id | affects | symptom | cause | how to confirm | workaround or unblock | status |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
        "| _None_ | — | — | — | — | — | — |",
        "",
        "## Environment Issues",
        "",
        "| id | affects | symptom | where it occurs | workaround | status |",
        "| :--- | :--- | :--- | :--- | :--- | :--- |",
        "| _None_ | — | — | — | — | — |",
        "",
    ])

    return {
        "overview.md": overview,
        "architecture.md": architecture,
        "conventions.md": conventions,
        "build-and-test.md": build_and_test,
        "test-blockers.md": test_blockers,
    }


def discover_project(
    target_repo: Path,
    max_files: int = DEFAULT_MAX_FILES,
    schema_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Inspect `target_repo` read-only and return the complete discovery report,
    proposed `config.json`, proposed 5 Markdown docs, and validation summary.
    """
    repo_root = target_repo.resolve()
    if not repo_root.exists() or not repo_root.is_dir():
        raise DiscoverProjectError(
            "ERR_DISCOVERY_TARGET_MISSING",
            f"Target repository directory does not exist: '{repo_root}'",
        )
    if max_files < 1:
        raise DiscoverProjectError(
            "ERR_DISCOVERY_INVALID_LIMIT",
            f"max_files must be >= 1, got {max_files}.",
        )

    scan = _scan_repo_tree(repo_root, max_files=max_files)
    branch_ev = _discover_default_branch(repo_root)
    stacks = _detect_stacks(repo_root, scan)
    ci_hints = _discover_ci_hints(repo_root, scan)

    existing_project_files = sorted(
        f for f in scan.files if f.startswith("ai/project/")
    )
    existing_docs = sorted(
        f for f in scan.files
        if f in {"README.md", "CONTRIBUTING.md"} or f.startswith("docs/") or f.startswith(".github/workflows/")
    )

    open_decisions: List[str] = []
    field_evidence: List[FieldEvidence] = [branch_ev]

    if scan.truncated:
        open_decisions.append(
            f"Repository scan reached max_files={max_files}; verify omitted paths manually before adoption."
        )
    if scan.skipped_symlink_count:
        open_decisions.append(
            f"Skipped {scan.skipped_symlink_count} symlink(s) during read-only discovery."
        )
    if scan.sensitive_files_skipped:
        open_decisions.append(
            f"Skipped {len(scan.sensitive_files_skipped)} sensitive file(s) without reading contents."
        )

    ambiguous = len(stacks) > 1
    if ambiguous:
        stack_desc = ", ".join(f"{s.build_system}@{s.root}" for s in stacks)
        open_decisions.append(
            f"Multiple build systems/stacks detected ({stack_desc}); confirm primary stack, production_paths, and verification commands."
        )
    elif not stacks:
        open_decisions.append(
            "No supported build manifest detected; configure project.primary_languages, paths, and verification.post_integration_commands manually."
        )

    # Determine project identity
    if len(stacks) == 1 and stacks[0].name_hint:
        proj_name = _sanitize_project_name(stacks[0].name_hint)
        name_ev = FieldEvidence(
            field="project.name",
            value=proj_name,
            confidence="high",
            status="verified_static",
            evidence=stacks[0].manifest_files[:1],
            notes=f"Derived from manifest name '{stacks[0].name_hint}'.",
        )
    else:
        proj_name = _sanitize_project_name(repo_root.name)
        name_ev = FieldEvidence(
            field="project.name",
            value=proj_name,
            confidence="medium",
            status="inferred",
            evidence=[],
            notes="Derived from repository directory name.",
        )
    field_evidence.append(name_ev)

    languages = _dedupe_preserve_order([lang for st in stacks for lang in st.languages])
    build_system = stacks[0].build_system if len(stacks) == 1 else "custom"
    field_evidence.append(
        FieldEvidence(
            field="project.primary_languages",
            value=languages,
            confidence="high" if len(stacks) == 1 else ("medium" if ambiguous else "unknown"),
            status="verified_static" if len(stacks) == 1 else ("ambiguous" if ambiguous else "missing"),
            evidence=_dedupe_preserve_order([e for st in stacks for e in st.evidence]),
            notes="No recognized language manifests found." if not languages else "",
        )
    )
    field_evidence.append(
        FieldEvidence(
            field="project.build_system",
            value=build_system,
            confidence="high" if len(stacks) == 1 else ("low" if ambiguous else "unknown"),
            status="verified_static" if len(stacks) == 1 else ("ambiguous" if ambiguous else "missing"),
            evidence=_dedupe_preserve_order([m for st in stacks for m in st.manifest_files]),
            notes=(
                "Multiple build systems detected; set to 'custom' pending human choice."
                if ambiguous
                else ("No supported build system detected." if not stacks else "")
            ),
        )
    )

    prod_paths = _dedupe_preserve_order([p for st in stacks for p in st.source_paths])
    if not prod_paths:
        prod_paths = ["src/"]
        open_decisions.append("No standard source directory detected; verify paths.production_paths (placeholder 'src/').")
    test_paths = _dedupe_preserve_order([p for st in stacks for p in st.test_paths])
    if not test_paths:
        test_paths = ["tests/"]
        open_decisions.append("No standard test directory detected; verify paths.test_paths (placeholder 'tests/').")
    prod_cfg_files = _dedupe_preserve_order([p for st in stacks for p in st.config_files])
    non_prod_paths = ["ai/", "docs/", "scripts/"]
    ignored_build_paths = _dedupe_preserve_order(
        [p for st in stacks for p in st.ignored_build_paths] or ["build/", "dist/"]
    )
    ignored_exts = _dedupe_preserve_order(
        [e for st in stacks for e in st.ignored_file_extensions] or [".log", ".tmp"]
    )

    field_evidence.append(
        FieldEvidence(
            field="paths.production_paths",
            value=prod_paths,
            confidence="high" if any(st.source_paths for st in stacks) and not ambiguous else "low",
            status="verified_static" if any(st.source_paths for st in stacks) and not ambiguous else ("ambiguous" if ambiguous else "missing"),
            evidence=[p for st in stacks for p in st.source_paths],
            notes="",
        )
    )
    field_evidence.append(
        FieldEvidence(
            field="paths.test_paths",
            value=test_paths,
            confidence="high" if any(st.test_paths for st in stacks) and not ambiguous else "low",
            status="verified_static" if any(st.test_paths for st in stacks) and not ambiguous else ("ambiguous" if ambiguous else "missing"),
            evidence=[p for st in stacks for p in st.test_paths],
            notes="",
        )
    )

    all_ver_candidates = [vc for st in stacks for vc in st.verification_candidates]
    if all_ver_candidates:
        post_commands = []
        for vc in all_ver_candidates:
            entry: Dict[str, Any] = {
                "name": vc.name,
                "command": vc.command,
                "timeout_seconds": vc.timeout_seconds,
            }
            if vc.working_dir:
                entry["working_dir"] = vc.working_dir
            post_commands.append(entry)
            if vc.tool_available is False:
                open_decisions.append(
                    f"Tool '{vc.command[0]}' for verification command '{vc.name}' is unavailable on PATH or not executable."
                )
        field_evidence.append(
            FieldEvidence(
                field="verification.post_integration_commands",
                value=post_commands,
                confidence="low" if ambiguous else min((vc.confidence for vc in all_ver_candidates), key=lambda c: {"low": 0, "medium": 1, "high": 2}.get(c, 0)),
                status="ambiguous" if ambiguous else (
                    "tool_unavailable" if any(vc.tool_available is False for vc in all_ver_candidates) else "inferred"
                ),
                evidence=_dedupe_preserve_order([e for vc in all_ver_candidates for e in vc.evidence]),
                notes="All proposed verification commands were derived statically and NOT executed.",
            )
        )
    else:
        post_commands = [
            {
                "name": "primary-test-suite",
                "command": ["<your-test-runner>", "<arg1>"],
                "timeout_seconds": 600,
            }
        ]
        open_decisions.append(
            "Replace placeholder verification command '<your-test-runner> <arg1>' with a real executable test command."
        )
        field_evidence.append(
            FieldEvidence(
                field="verification.post_integration_commands",
                value=post_commands,
                confidence="unknown",
                status="missing",
                evidence=[],
                notes="No verifiable test command discovered; placeholder retained so validation fails closed.",
            )
        )

    build_ser_enabled = any(st.build_serialization_enabled for st in stacks)
    lock_name = next((st.lock_name for st in stacks if st.build_serialization_enabled), "default_build_lock")
    targeted_hint = stacks[0].targeted_test_hint if len(stacks) == 1 else "<your-test-runner> <target-test>"

    proposed_config: Dict[str, Any] = {
        "$schema": EXPECTED_SCHEMA_URI,
        "schema_version": "1.0.0",
        "project": {
            "name": proj_name,
            "default_branch": branch_ev.value,
            "primary_languages": languages,
            "build_system": build_system,
        },
        "paths": {
            "production_paths": prod_paths,
            "test_paths": test_paths,
            "non_production_paths": non_prod_paths,
            "production_config_files": prod_cfg_files,
            "default_forbidden_paths": prod_paths[:1],
        },
        "verification": {
            "post_integration_commands": post_commands,
            "targeted_test_command_hint": targeted_hint,
            "build_serialization": {
                "enabled": build_ser_enabled,
                "lock_name": lock_name,
            },
        },
        "documentation": {
            "required_paths": list(REQUIRED_PROJECT_DOCS),
            "optional_paths": list(OPTIONAL_PROJECT_DOCS),
            "testing_guide_path": None,
            "decisions_dir": "ai/project/decisions/",
        },
        "cleanup": {
            "ignored_build_paths": ignored_build_paths,
            "ignored_file_extensions": ignored_exts,
            "path_extension_allowlists": {},
            "always_ignored_files": [".DS_Store", "Thumbs.db"],
        },
        "worktree": {
            "strategy": "sibling",
            "nested_dir": ".worktrees",
            "branch_prefix": "worktree",
            "max_workers": 4,
            "cleanup_require_operator_auth": False,
        },
    }
    if len(stacks) == 1 and stacks[0].description_hint:
        proposed_config["project"]["description"] = stacks[0].description_hint

    drift_notes: List[str] = []
    if existing_project_files:
        drift_notes.append(
            f"Target already contains {len(existing_project_files)} file(s) under ai/project/; none will be modified."
        )

    validation = _validate_proposal_config(proposed_config, repo_root, schema_path=schema_path)
    proposed_docs = _render_proposed_docs(proposed_config, stacks, open_decisions, existing_docs, ci_hints)

    return {
        "schema_version": DISCOVERY_REPORT_SCHEMA_VERSION,
        "repo_root": str(repo_root),
        "mode": "read_only_discovery",
        "files_scanned": scan.files_scanned,
        "max_files": scan.max_files,
        "truncated": scan.truncated,
        "skipped_symlink_count": scan.skipped_symlink_count,
        "skipped_symlinks": scan.skipped_symlinks,
        "sensitive_files_skipped": scan.sensitive_files_skipped,
        "ambiguous": ambiguous,
        "detected_stacks": [asdict(st) for st in stacks],
        "ci_hints": ci_hints,
        "existing_project_files": existing_project_files,
        "existing_docs": existing_docs,
        "drift_notes": drift_notes,
        "open_decisions": open_decisions,
        "field_evidence": [asdict(ev) for ev in field_evidence],
        "proposal_validation": validation,
        "proposed_config": proposed_config,
        "proposed_docs": proposed_docs,
    }


def _validate_proposal_dir(target_repo: Path, proposal_dir: Path) -> Path:
    root_resolved = target_repo.resolve()
    raw = proposal_dir if proposal_dir.is_absolute() else (root_resolved / proposal_dir)
    if raw.is_symlink():
        raise DiscoverProjectError(
            "ERR_DISCOVERY_PROPOSAL_DIR_SYMLINK",
            f"Refusing to write proposals to symlinked directory: '{proposal_dir}'",
        )
    resolved = raw.resolve()
    live_project_dir = (root_resolved / "ai" / "project").resolve()

    if resolved == root_resolved:
        raise DiscoverProjectError(
            "ERR_DISCOVERY_PROPOSAL_DIR_FORBIDDEN",
            "Proposal directory cannot be the repository root; specify a dedicated directory.",
        )
    if resolved == live_project_dir or _is_within_root(live_project_dir, resolved):
        raise DiscoverProjectError(
            "ERR_DISCOVERY_PROPOSAL_DIR_FORBIDDEN",
            "Refusing to write proposals into live 'ai/project/'; specify a separate proposal directory.",
        )
    return resolved


def write_proposal_bundle(
    report: Dict[str, Any],
    target_repo: Path,
    proposal_dir: Path,
) -> List[str]:
    """
    Write proposal artifacts (`config.json`, 5 Markdown drafts, and
    `discovery_report.json`) strictly into `proposal_dir`.

    Never overwrites any existing file (all-or-nothing pre-check before writing).
    """
    dest_dir = _validate_proposal_dir(target_repo, proposal_dir)
    payloads: Dict[str, str] = {
        "config.json": json.dumps(report["proposed_config"], indent=2) + "\n",
        "discovery_report.json": json.dumps(
            {k: v for k, v in report.items() if k != "proposed_docs"},
            indent=2,
        ) + "\n",
    }
    for doc_name, content in report["proposed_docs"].items():
        payloads[doc_name] = content

    collisions = [name for name in sorted(payloads) if (dest_dir / name).exists() or (dest_dir / name).is_symlink()]
    if collisions:
        raise DiscoverProjectError(
            "ERR_DISCOVERY_PROPOSAL_EXISTS",
            f"Refusing to overwrite existing file(s) in proposal directory '{dest_dir}': {', '.join(collisions)}",
            collisions,
        )

    dest_dir.mkdir(parents=True, exist_ok=True)
    written: List[str] = []
    for name in sorted(payloads):
        out_path = dest_dir / name
        out_path.write_text(payloads[name], encoding="utf-8")
        written.append(str(out_path))
    return written


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read-only project discovery & adoption proposal generator. "
            "Produces zero filesystem writes unless --write-proposal is explicitly specified."
        )
    )
    parser.add_argument(
        "--target-repo",
        default=".",
        help="Path to the target repository root to inspect.",
    )
    parser.add_argument(
        "--max-files",
        type=int,
        default=DEFAULT_MAX_FILES,
        help=f"Maximum number of non-pruned files to scan (default: {DEFAULT_MAX_FILES}).",
    )
    parser.add_argument(
        "--write-proposal",
        default=None,
        help=(
            "Optional separate directory where proposal files (config.json, 5 Markdown drafts, "
            "discovery_report.json) will be written without overwriting existing files."
        ),
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero if the proposal is incomplete, invalid, or ambiguous.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    target_repo = Path(args.target_repo)
    try:
        report = discover_project(target_repo=target_repo, max_files=args.max_files)
        written: List[str] = []
        if args.write_proposal is not None:
            written = write_proposal_bundle(report, target_repo, Path(args.write_proposal))
    except DiscoverProjectError as exc:
        if args.json:
            print(
                json.dumps(
                    {
                        "success": False,
                        "error_code": exc.code,
                        "message": exc.message,
                        "details": exc.details,
                    },
                    indent=2,
                )
            )
        else:
            print(f"[ERROR] {exc.code}: {exc.message}", file=sys.stderr)
        return 1

    output_payload = dict(report)
    output_payload["written_files"] = written

    if args.json:
        print(json.dumps(output_payload, indent=2))
    else:
        val = report["proposal_validation"]
        stacks = [f"{s['build_system']}@{s['root']}" for s in report["detected_stacks"]]
        print(f"=== Read-Only Project Discovery: {report['repo_root']} ===")
        print(f"Files scanned: {report['files_scanned']} (truncated={report['truncated']})")
        print(f"Detected stacks: {', '.join(stacks) if stacks else 'none'}")
        print(f"Ambiguous: {report['ambiguous']}")
        print(f"Proposal validation: {val['status']} (schema_valid={val['schema_valid']}, ready={val['ready_for_adoption']})")
        if report["open_decisions"]:
            print("Open decisions:")
            for item in report["open_decisions"]:
                print(f"  - {item}")
        if written:
            print(f"Wrote {len(written)} proposal file(s) to {Path(args.write_proposal)}")
        else:
            print("Dry-run complete: zero files written.")

    if args.strict:
        val = report["proposal_validation"]
        if not val["schema_valid"] or not val["ready_for_adoption"] or report["ambiguous"]:
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
