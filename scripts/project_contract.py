#!/usr/bin/env python3
# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Universal Core <-> Project Integration Contract Loader & Fail-Closed Validator.

Loads and strictly validates `ai/project/config.json` against
`ai/core/schemas/project-config.schema.json` using Python standard library only.
Provides typed configuration models and repository-agnostic classification helpers
for Universal Core engines.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import fnmatch
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_CONFIG_REL_PATH = "ai/project/config.json"
DEFAULT_SCHEMA_REL_PATH = "ai/core/schemas/project-config.schema.json"
EXPECTED_SCHEMA_URI = "http://json-schema.org/draft-07/schema#"
SUPPORTED_SCHEMA_VERSIONS = ("1.0.0",)

_DRIVE_PREFIX_RE = re.compile(r"^[a-zA-Z]:")
_INVALID_GIT_REF_CHARS_RE = re.compile(r"[\s~^:?*\[\]\\]|@\{|\.\.|//")


class ProjectContractError(ValueError):
    """Fail-closed contract violation carrying a deterministic error code."""

    def __init__(self, code: str, message: str, details: Optional[List[str]] = None) -> None:
        self.code = code
        self.message = message
        self.details = details or []
        super().__init__(f"{code}: {message}")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "success": False,
            "error_code": self.code,
            "message": self.message,
            "details": list(self.details),
        }


@dataclass(frozen=True)
class ProjectIdentity:
    name: str
    default_branch: str
    description: Optional[str] = None
    primary_languages: Tuple[str, ...] = ()
    build_system: str = "custom"


@dataclass(frozen=True)
class PathPolicy:
    production_paths: Tuple[str, ...]
    test_paths: Tuple[str, ...]
    non_production_paths: Tuple[str, ...] = ("ai/", "docs/", "scripts/")
    production_config_files: Tuple[str, ...] = ()
    default_forbidden_paths: Tuple[str, ...] = ()


@dataclass(frozen=True)
class VerificationCommand:
    name: str
    command: Tuple[str, ...]
    timeout_seconds: int = 600
    working_dir: Optional[str] = None
    unset_env_vars: Tuple[str, ...] = ()


@dataclass(frozen=True)
class BuildSerializationConfig:
    enabled: bool = False
    lock_name: str = "default_build_lock"


@dataclass(frozen=True)
class VerificationConfig:
    post_integration_commands: Tuple[VerificationCommand, ...]
    targeted_test_command_hint: Optional[str] = None
    build_serialization: BuildSerializationConfig = field(default_factory=BuildSerializationConfig)


@dataclass(frozen=True)
class DocumentationConfig:
    required_paths: Tuple[str, ...]
    optional_paths: Tuple[str, ...] = ()
    testing_guide_path: Optional[str] = None
    decisions_dir: str = "ai/project/decisions/"
    feature_docs_dir: str = "docs/"


@dataclass(frozen=True)
class CommitPolicyConfig:
    """Optional project-specific commit-message format and ticket ID pattern."""

    format: str = "conventional"
    ticket_pattern: Optional[str] = None


@dataclass(frozen=True)
class RetentionConfig:
    ledger_compaction_threshold_events: int = 500
    max_snapshot_events: int = 100
    max_build_tombstones: int = 200
    max_run_state_files: int = 20
    max_archived_bundles: int = 20
    retention_max_age_days: int = 180


@dataclass(frozen=True)
class CleanupConfig:
    ignored_build_paths: Tuple[str, ...]
    ignored_file_extensions: Tuple[str, ...]
    path_extension_allowlists: Dict[str, Tuple[str, ...]] = field(default_factory=dict)
    always_ignored_files: Tuple[str, ...] = (".DS_Store", "Thumbs.db")
    retention: RetentionConfig = field(default_factory=RetentionConfig)


@dataclass(frozen=True)
class WorktreeConfig:
    strategy: str
    nested_dir: str = ".worktrees"
    branch_prefix: str = "worktree"
    max_workers: int = 4
    cleanup_require_operator_auth: bool = False
    auto_cleanup_on_completion: bool = True
    retire_integrated_branches: bool = True
    stale_terminal_worktree_ttl_hours: Optional[int] = None


@dataclass(frozen=True)
class StaticMockCleanupAdapter:
    enabled: bool = False
    file_extensions: Tuple[str, ...] = ()
    test_path_patterns: Tuple[str, ...] = ()
    setup_patterns: Tuple[str, ...] = ()
    cleanup_patterns: Tuple[str, ...] = ()


@dataclass(frozen=True)
class CompilationErrorDetectionAdapter:
    enabled: bool = False
    error_patterns: Tuple[str, ...] = ()


@dataclass(frozen=True)
class CustomValidatorAdapter:
    id: str
    enabled: bool
    command: Tuple[str, ...]
    description: str = ""
    timeout_seconds: int = 120
    fail_on_error: bool = True


@dataclass(frozen=True)
class ValidationAdaptersConfig:
    static_mock_cleanup: StaticMockCleanupAdapter = field(default_factory=StaticMockCleanupAdapter)
    compilation_error_detection: CompilationErrorDetectionAdapter = field(
        default_factory=CompilationErrorDetectionAdapter
    )
    custom_validators: Tuple[CustomValidatorAdapter, ...] = ()


@dataclass(frozen=True)
class WorkerConfig:
    worker_cmd: Tuple[str, ...] = ()


@dataclass(frozen=True)
class ProjectConfig:
    schema_version: str
    repo_root: Path
    config_path: Path
    project: ProjectIdentity
    paths: PathPolicy
    verification: VerificationConfig
    documentation: DocumentationConfig
    cleanup: CleanupConfig
    worktree: WorktreeConfig
    validation_adapters: ValidationAdaptersConfig = field(default_factory=ValidationAdaptersConfig)
    worker: WorkerConfig = field(default_factory=WorkerConfig)
    commit_policy: CommitPolicyConfig = field(default_factory=CommitPolicyConfig)


def _normalize_rel_pattern(raw_path: str) -> str:
    return raw_path.replace("\\", "/").strip()


def validate_safe_relative_path(raw_path: Any, field_name: str) -> str:
    """
    Validates that a configured path or pattern is strictly repository-relative
    with no traversal ('..'), drive prefixes, absolute roots, or NUL bytes.
    """
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ProjectContractError(
            "ERR_UNSAFE_PATH_CONFIG",
            f"Field '{field_name}' must be a non-empty relative path string.",
            [f"invalid_value={raw_path!r}"],
        )
    if "\x00" in raw_path:
        raise ProjectContractError(
            "ERR_UNSAFE_PATH_CONFIG",
            f"Field '{field_name}' contains a NUL byte.",
        )

    norm = _normalize_rel_pattern(raw_path)
    if norm.startswith("/") or _DRIVE_PREFIX_RE.match(norm):
        raise ProjectContractError(
            "ERR_UNSAFE_PATH_CONFIG",
            f"Field '{field_name}' must be repository-relative, got absolute path '{raw_path}'.",
        )

    parts = [p for p in norm.split("/") if p]
    if any(part == ".." for part in parts):
        raise ProjectContractError(
            "ERR_UNSAFE_PATH_CONFIG",
            f"Field '{field_name}' contains forbidden parent-directory traversal '..': '{raw_path}'.",
        )
    return norm


def _matches_json_type(value: Any, expected_type: Any) -> bool:
    if isinstance(expected_type, list):
        return any(_matches_json_type(value, t) for t in expected_type)
    if expected_type == "object":
        return isinstance(value, dict)
    if expected_type == "array":
        return isinstance(value, list)
    if expected_type == "string":
        return isinstance(value, str)
    if expected_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected_type == "boolean":
        return isinstance(value, bool)
    if expected_type == "null":
        return value is None
    return True


def validate_against_schema_subset(data: Any, schema: Dict[str, Any], path: str = "$") -> List[str]:
    """
    Pure-stdlib Draft-07 subset validator supporting type, const, enum, pattern,
    minLength, minItems, minimum, maximum, required, properties, items, and additionalProperties.
    """
    errors: List[str] = []

    if "type" in schema and not _matches_json_type(data, schema["type"]):
        errors.append(f"{path}: expected type {schema['type']}, got {type(data).__name__}")
        return errors

    if "const" in schema and data != schema["const"]:
        errors.append(f"{path}: value {data!r} does not match const {schema['const']!r}")

    if "enum" in schema and data not in schema["enum"]:
        errors.append(f"{path}: value {data!r} is not in allowed enum {schema['enum']}")

    if isinstance(data, str):
        if "minLength" in schema and len(data) < schema["minLength"]:
            errors.append(f"{path}: string length {len(data)} < minLength {schema['minLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], data):
            errors.append(f"{path}: string {data!r} does not match pattern {schema['pattern']!r}")

    if isinstance(data, (int, float)) and not isinstance(data, bool):
        if "minimum" in schema and data < schema["minimum"]:
            errors.append(f"{path}: value {data} < minimum {schema['minimum']}")
        if "maximum" in schema and data > schema["maximum"]:
            errors.append(f"{path}: value {data} > maximum {schema['maximum']}")

    if isinstance(data, list):
        if "minItems" in schema and len(data) < schema["minItems"]:
            errors.append(f"{path}: array length {len(data)} < minItems {schema['minItems']}")
        if "items" in schema and isinstance(schema["items"], dict):
            for idx, item in enumerate(data):
                errors.extend(validate_against_schema_subset(item, schema["items"], f"{path}[{idx}]"))

    if isinstance(data, dict):
        props = schema.get("properties", {})
        for req_key in schema.get("required", []):
            if req_key not in data:
                errors.append(f"{path}: missing required key '{req_key}'")

        addl = schema.get("additionalProperties", True)
        for key, val in data.items():
            child_path = f"{path}.{key}"
            if key in props:
                errors.extend(validate_against_schema_subset(val, props[key], child_path))
            elif addl is False:
                errors.append(f"{path}: unexpected additional property '{key}'")
            elif isinstance(addl, dict):
                errors.extend(validate_against_schema_subset(val, addl, child_path))

    return errors


def load_schema(schema_path: Path) -> Dict[str, Any]:
    if not schema_path.exists() or not schema_path.is_file():
        raise ProjectContractError(
            "ERR_PROJECT_SCHEMA_MISSING",
            f"Project config JSON schema not found at '{schema_path}'.",
        )
    try:
        raw = schema_path.read_text(encoding="utf-8")
        schema = json.loads(raw)
    except Exception as exc:
        raise ProjectContractError(
            "ERR_PROJECT_SCHEMA_INVALID",
            f"Failed to parse project config schema '{schema_path}': {exc}",
        ) from exc
    if not isinstance(schema, dict) or schema.get("$schema") != EXPECTED_SCHEMA_URI:
        raise ProjectContractError(
            "ERR_PROJECT_SCHEMA_INVALID",
            f"Schema '{schema_path}' must be a JSON Draft-07 object.",
        )
    return schema


def _validate_git_branch_name(name: str, field_name: str) -> str:
    clean = name.strip()
    if (
        not clean
        or clean.startswith("/")
        or clean.endswith("/")
        or clean.endswith(".lock")
        or _INVALID_GIT_REF_CHARS_RE.search(clean)
    ):
        raise ProjectContractError(
            "ERR_PROJECT_CONFIG_SCHEMA_VIOLATION",
            f"Field '{field_name}' contains an invalid Git branch or ref prefix: '{name}'.",
        )
    return clean


def _validate_semantic_contract(
    data: Dict[str, Any],
    repo_root: Path,
    verify_docs: bool,
) -> None:
    # 1. Fail-closed verification command invariants
    verification = data.get("verification", {})
    cmds = verification.get("post_integration_commands")
    if not isinstance(cmds, list) or len(cmds) == 0:
        raise ProjectContractError(
            "ERR_VERIFICATION_COMMANDS_MISSING",
            "verification.post_integration_commands must declare at least one verification command.",
        )

    seen_cmd_names = set()
    for idx, cmd_entry in enumerate(cmds):
        name = cmd_entry.get("name", "")
        if name in seen_cmd_names:
            raise ProjectContractError(
                "ERR_VERIFICATION_COMMANDS_DUPLICATE",
                f"Duplicate verification command name '{name}' at index {idx}.",
            )
        seen_cmd_names.add(name)
        argv = cmd_entry.get("command", [])
        if not isinstance(argv, list) or not argv or any(not isinstance(tok, str) or not tok.strip() or "\x00" in tok for tok in argv):
            raise ProjectContractError(
                "ERR_VERIFICATION_COMMANDS_MISSING",
                f"Verification command '{name}' must define a non-empty argv token array.",
            )
        if "working_dir" in cmd_entry and cmd_entry["working_dir"] is not None:
            validate_safe_relative_path(cmd_entry["working_dir"], f"verification.post_integration_commands[{idx}].working_dir")

    # 2. Branch and worktree invariants
    project = data["project"]
    _validate_git_branch_name(project["default_branch"], "project.default_branch")

    worktree = data["worktree"]
    if "branch_prefix" in worktree:
        _validate_git_branch_name(worktree["branch_prefix"], "worktree.branch_prefix")
    if "nested_dir" in worktree:
        validate_safe_relative_path(worktree["nested_dir"], "worktree.nested_dir")
    elif worktree["strategy"] == "nested":
        # nested strategy allows default '.worktrees', validate explicit value if present
        pass

    # 3. Path safety across paths, documentation, and cleanup
    paths = data["paths"]
    for key in ("production_paths", "test_paths", "non_production_paths", "production_config_files", "default_forbidden_paths"):
        for idx, pat in enumerate(paths.get(key, [])):
            validate_safe_relative_path(pat, f"paths.{key}[{idx}]")

    docs = data["documentation"]
    for idx, doc_path in enumerate(docs.get("required_paths", [])):
        validate_safe_relative_path(doc_path, f"documentation.required_paths[{idx}]")
    for idx, doc_path in enumerate(docs.get("optional_paths", [])):
        validate_safe_relative_path(doc_path, f"documentation.optional_paths[{idx}]")
    if docs.get("testing_guide_path") is not None:
        validate_safe_relative_path(docs["testing_guide_path"], "documentation.testing_guide_path")
    if docs.get("decisions_dir") is not None:
        validate_safe_relative_path(docs["decisions_dir"], "documentation.decisions_dir")
    if docs.get("feature_docs_dir") is not None:
        validate_safe_relative_path(docs["feature_docs_dir"], "documentation.feature_docs_dir")

    commit_policy_raw = data.get("commit_policy") or {}
    ticket_pattern = commit_policy_raw.get("ticket_pattern")
    if ticket_pattern is not None:
        try:
            re.compile(ticket_pattern)
        except re.error as exc:
            raise ProjectContractError(
                "ERR_INVALID_CONFIG_SCHEMA",
                f"commit_policy.ticket_pattern is not a valid regex: {exc}",
            ) from exc

    cleanup = data["cleanup"]
    for idx, p in enumerate(cleanup.get("ignored_build_paths", [])):
        validate_safe_relative_path(p, f"cleanup.ignored_build_paths[{idx}]")
    for idx, p in enumerate(cleanup.get("always_ignored_files", [])):
        validate_safe_relative_path(p, f"cleanup.always_ignored_files[{idx}]")
    for prefix in cleanup.get("path_extension_allowlists", {}).keys():
        validate_safe_relative_path(prefix, f"cleanup.path_extension_allowlists[{prefix!r}]")

    # 4. Optional validation adapters
    adapters = data.get("validation_adapters", {})
    mock_adapter = adapters.get("static_mock_cleanup", {})
    if mock_adapter.get("enabled"):
        if not mock_adapter.get("file_extensions") or not mock_adapter.get("test_path_patterns"):
            raise ProjectContractError(
                "ERR_ADAPTER_CONFIG_INVALID",
                "validation_adapters.static_mock_cleanup requires non-empty 'file_extensions' and 'test_path_patterns' when enabled.",
            )
        for idx, pat in enumerate(mock_adapter.get("test_path_patterns", [])):
            validate_safe_relative_path(pat, f"validation_adapters.static_mock_cleanup.test_path_patterns[{idx}]")

    comp_adapter = adapters.get("compilation_error_detection", {})
    if comp_adapter.get("enabled") and not comp_adapter.get("error_patterns"):
        raise ProjectContractError(
            "ERR_ADAPTER_CONFIG_INVALID",
            "validation_adapters.compilation_error_detection requires non-empty 'error_patterns' when enabled.",
        )

    seen_validator_ids = set()
    for idx, validator in enumerate(adapters.get("custom_validators", [])):
        vid = validator.get("id", "")
        if vid in seen_validator_ids:
            raise ProjectContractError(
                "ERR_ADAPTER_CONFIG_INVALID",
                f"Duplicate custom validator id '{vid}'.",
            )
        seen_validator_ids.add(vid)
        argv = validator.get("command", [])
        if not argv or any(not isinstance(tok, str) or not tok.strip() or "\x00" in tok for tok in argv):
            raise ProjectContractError(
                "ERR_ADAPTER_CONFIG_INVALID",
                f"Custom validator '{vid}' at index {idx} must declare valid command tokens.",
            )

    # 5. Optional on-disk documentation verification
    if verify_docs:
        missing_docs: List[str] = []
        root_resolved = repo_root.resolve()
        paths_to_check = list(docs.get("required_paths", []))
        if docs.get("testing_guide_path"):
            paths_to_check.append(docs["testing_guide_path"])
        if docs.get("decisions_dir"):
            paths_to_check.append(docs["decisions_dir"])

        for rel in paths_to_check:
            candidate = (root_resolved / rel).resolve()
            if os.path.commonpath([str(root_resolved), str(candidate)]) != str(root_resolved):
                raise ProjectContractError(
                    "ERR_UNSAFE_PATH_CONFIG",
                    f"Documentation path '{rel}' escapes repository root.",
                )
            if not candidate.exists():
                missing_docs.append(rel)

        if missing_docs:
            raise ProjectContractError(
                "ERR_PROJECT_DOCS_MISSING",
                f"Missing required project documentation path(s): {', '.join(missing_docs)}",
                missing_docs,
            )


def _build_project_config(data: Dict[str, Any], repo_root: Path, config_path: Path) -> ProjectConfig:
    proj_raw = data["project"]
    project = ProjectIdentity(
        name=proj_raw["name"],
        default_branch=proj_raw["default_branch"],
        description=proj_raw.get("description"),
        primary_languages=tuple(proj_raw.get("primary_languages", [])),
        build_system=proj_raw.get("build_system", "custom"),
    )

    paths_raw = data["paths"]
    paths = PathPolicy(
        production_paths=tuple(_normalize_rel_pattern(p) for p in paths_raw["production_paths"]),
        test_paths=tuple(_normalize_rel_pattern(p) for p in paths_raw["test_paths"]),
        non_production_paths=tuple(
            _normalize_rel_pattern(p)
            for p in paths_raw.get("non_production_paths", ["ai/", "docs/", "scripts/"])
        ),
        production_config_files=tuple(
            _normalize_rel_pattern(p) for p in paths_raw.get("production_config_files", [])
        ),
        default_forbidden_paths=tuple(
            _normalize_rel_pattern(p) for p in paths_raw.get("default_forbidden_paths", [])
        ),
    )

    ver_raw = data["verification"]
    commands = tuple(
        VerificationCommand(
            name=c["name"],
            command=tuple(c["command"]),
            timeout_seconds=int(c.get("timeout_seconds", 600)),
            working_dir=_normalize_rel_pattern(c["working_dir"]) if c.get("working_dir") else None,
            unset_env_vars=tuple(c.get("unset_env_vars", [])),
        )
        for c in ver_raw["post_integration_commands"]
    )
    bs_raw = ver_raw.get("build_serialization", {})
    verification = VerificationConfig(
        post_integration_commands=commands,
        targeted_test_command_hint=ver_raw.get("targeted_test_command_hint"),
        build_serialization=BuildSerializationConfig(
            enabled=bool(bs_raw.get("enabled", False)),
            lock_name=str(bs_raw.get("lock_name", "default_build_lock")),
        ),
    )

    docs_raw = data["documentation"]
    documentation = DocumentationConfig(
        required_paths=tuple(_normalize_rel_pattern(p) for p in docs_raw["required_paths"]),
        optional_paths=tuple(_normalize_rel_pattern(p) for p in docs_raw.get("optional_paths", [])),
        testing_guide_path=(
            _normalize_rel_pattern(docs_raw["testing_guide_path"])
            if docs_raw.get("testing_guide_path")
            else None
        ),
        decisions_dir=_normalize_rel_pattern(docs_raw.get("decisions_dir", "ai/project/decisions/")),
        feature_docs_dir=_normalize_rel_pattern(docs_raw.get("feature_docs_dir", "docs/")),
    )

    cleanup_raw = data["cleanup"]
    allowlists = {
        _normalize_rel_pattern(k): tuple(ext.lower() for ext in v)
        for k, v in cleanup_raw.get("path_extension_allowlists", {}).items()
    }
    ret_raw = cleanup_raw.get("retention", {})
    retention = RetentionConfig(
        ledger_compaction_threshold_events=int(ret_raw.get("ledger_compaction_threshold_events", 500)),
        max_snapshot_events=int(ret_raw.get("max_snapshot_events", 100)),
        max_build_tombstones=int(ret_raw.get("max_build_tombstones", 200)),
        max_run_state_files=int(ret_raw.get("max_run_state_files", 20)),
        max_archived_bundles=int(ret_raw.get("max_archived_bundles", 20)),
        retention_max_age_days=int(ret_raw.get("retention_max_age_days", 180)),
    )
    cleanup = CleanupConfig(
        ignored_build_paths=tuple(_normalize_rel_pattern(p) for p in cleanup_raw["ignored_build_paths"]),
        ignored_file_extensions=tuple(ext.lower() for ext in cleanup_raw["ignored_file_extensions"]),
        path_extension_allowlists=allowlists,
        always_ignored_files=tuple(
            _normalize_rel_pattern(p)
            for p in cleanup_raw.get("always_ignored_files", [".DS_Store", "Thumbs.db"])
        ),
        retention=retention,
    )

    wt_raw = data["worktree"]
    raw_ttl = wt_raw.get("stale_terminal_worktree_ttl_hours")
    worktree = WorktreeConfig(
        strategy=wt_raw["strategy"],
        nested_dir=_normalize_rel_pattern(wt_raw.get("nested_dir", ".worktrees")).rstrip("/") or ".worktrees",
        branch_prefix=wt_raw.get("branch_prefix", "worktree").strip("/"),
        max_workers=int(wt_raw.get("max_workers", 4)),
        cleanup_require_operator_auth=bool(wt_raw.get("cleanup_require_operator_auth", False)),
        auto_cleanup_on_completion=bool(wt_raw.get("auto_cleanup_on_completion", True)),
        retire_integrated_branches=bool(wt_raw.get("retire_integrated_branches", True)),
        stale_terminal_worktree_ttl_hours=int(raw_ttl) if raw_ttl is not None else None,
    )

    ad_raw = data.get("validation_adapters", {})
    sm_raw = ad_raw.get("static_mock_cleanup", {})
    ce_raw = ad_raw.get("compilation_error_detection", {})
    cv_raw = ad_raw.get("custom_validators", [])
    adapters = ValidationAdaptersConfig(
        static_mock_cleanup=StaticMockCleanupAdapter(
            enabled=bool(sm_raw.get("enabled", False)),
            file_extensions=tuple(e.lower() for e in sm_raw.get("file_extensions", [])),
            test_path_patterns=tuple(_normalize_rel_pattern(p) for p in sm_raw.get("test_path_patterns", [])),
            setup_patterns=tuple(sm_raw.get("setup_patterns", [])),
            cleanup_patterns=tuple(sm_raw.get("cleanup_patterns", [])),
        ),
        compilation_error_detection=CompilationErrorDetectionAdapter(
            enabled=bool(ce_raw.get("enabled", False)),
            error_patterns=tuple(ce_raw.get("error_patterns", [])),
        ),
        custom_validators=tuple(
            CustomValidatorAdapter(
                id=v["id"],
                enabled=bool(v["enabled"]),
                command=tuple(v["command"]),
                description=v.get("description", ""),
                timeout_seconds=int(v.get("timeout_seconds", 120)),
                fail_on_error=bool(v.get("fail_on_error", True)),
            )
            for v in cv_raw
        ),
    )

    worker_raw = data.get("worker", {})
    worker = WorkerConfig(
        worker_cmd=tuple(str(x) for x in worker_raw.get("worker_cmd", []) if str(x).strip())
    )
    commit_policy_raw = data.get("commit_policy") or {}
    commit_policy = CommitPolicyConfig(
        format=str(commit_policy_raw.get("format", "conventional")),
        ticket_pattern=commit_policy_raw.get("ticket_pattern"),
    )

    return ProjectConfig(
        schema_version=data["schema_version"],
        repo_root=repo_root,
        config_path=config_path,
        project=project,
        paths=paths,
        verification=verification,
        documentation=documentation,
        cleanup=cleanup,
        worktree=worktree,
        validation_adapters=adapters,
        worker=worker,
        commit_policy=commit_policy,
    )


def load_project_config(
    repo_root: Path | str,
    config_rel_path: str = DEFAULT_CONFIG_REL_PATH,
    verify_docs: bool = False,
    schema_path: Optional[Path | str] = None,
) -> ProjectConfig:
    """
    Loads and fail-closed validates a project's `ai/project/config.json`.
    Raises ProjectContractError on any missing, malformed, unsafe, or non-compliant configuration.
    """
    root = Path(repo_root).resolve()
    rel_cfg = validate_safe_relative_path(config_rel_path, "config_rel_path")
    cfg_path = (root / rel_cfg).resolve()
    if os.path.commonpath([str(root), str(cfg_path)]) != str(root):
        raise ProjectContractError(
            "ERR_UNSAFE_PATH_CONFIG",
            f"Config path '{config_rel_path}' escapes repository root.",
        )

    if not cfg_path.exists() or not cfg_path.is_file():
        raise ProjectContractError(
            "ERR_PROJECT_CONFIG_MISSING",
            f"Project integration config not found at '{cfg_path}'. "
            f"Copy 'templates/project/config.json' to '{rel_cfg}' and configure it before running Universal Core.",
        )

    try:
        raw_text = cfg_path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except Exception as exc:
        raise ProjectContractError(
            "ERR_PROJECT_CONFIG_INVALID_JSON",
            f"Failed to parse JSON in '{cfg_path}': {exc}",
        ) from exc

    if not isinstance(data, dict):
        raise ProjectContractError(
            "ERR_PROJECT_CONFIG_SCHEMA_VIOLATION",
            "Root of project config must be a JSON object.",
        )

    # Check verification emptiness early for clear fail-closed diagnostic
    verification_section = data.get("verification")
    if isinstance(verification_section, dict):
        post_cmds = verification_section.get("post_integration_commands")
        if post_cmds is not None and (not isinstance(post_cmds, list) or len(post_cmds) == 0):
            raise ProjectContractError(
                "ERR_VERIFICATION_COMMANDS_MISSING",
                "verification.post_integration_commands cannot be empty; at least one verification command is required.",
            )

    if schema_path is not None:
        resolved_schema_path = Path(schema_path).resolve()
    else:
        repo_schema = (root / DEFAULT_SCHEMA_REL_PATH).resolve()
        core_schema = (Path(__file__).resolve().parent.parent / DEFAULT_SCHEMA_REL_PATH).resolve()
        resolved_schema_path = repo_schema if repo_schema.exists() else core_schema

    schema = load_schema(resolved_schema_path)
    schema_errors = validate_against_schema_subset(data, schema)
    if schema_errors:
        raise ProjectContractError(
            "ERR_PROJECT_CONFIG_SCHEMA_VIOLATION",
            f"Project config '{cfg_path}' failed schema validation ({len(schema_errors)} error(s)).",
            schema_errors,
        )

    _validate_semantic_contract(data, root, verify_docs=verify_docs)
    return _build_project_config(data, root, cfg_path)


def _strip_leading_dot_slash(value: str) -> str:
    while value.startswith("./"):
        value = value[2:]
    return value.lstrip("/")


def _match_path_rule(rel_path: str, pattern: str) -> bool:
    norm_path = _strip_leading_dot_slash(_normalize_rel_pattern(rel_path))
    norm_pat = _strip_leading_dot_slash(_normalize_rel_pattern(pattern))
    if not norm_pat:
        return False
    if any(ch in norm_pat for ch in ("*", "?", "[")):
        return fnmatch.fnmatch(norm_path, norm_pat)
    if norm_pat.endswith("/"):
        return norm_path.startswith(norm_pat) or (norm_path + "/") == norm_pat
    return norm_path == norm_pat or norm_path.startswith(norm_pat + "/")


def is_test_path(config: ProjectConfig, rel_path: str) -> bool:
    """Returns True if rel_path matches any configured test_paths rule."""
    return any(_match_path_rule(rel_path, pat) for pat in config.paths.test_paths)


def is_production_path(config: ProjectConfig, rel_path: str) -> bool:
    """
    Returns True if rel_path is classified as production code or production build config.
    Test paths, ignored build paths, and non-production governance paths take precedence
    unless explicitly listed in production_config_files.
    """
    norm_path = _strip_leading_dot_slash(_normalize_rel_pattern(rel_path))
    if not norm_path:
        return False

    if any(_match_path_rule(norm_path, pat) for pat in config.paths.production_config_files):
        return True
    if is_test_path(config, norm_path):
        return False
    if any(_match_path_rule(norm_path, pat) for pat in config.cleanup.ignored_build_paths):
        return False
    if any(_match_path_rule(norm_path, pat) for pat in config.paths.non_production_paths):
        return False
    return any(_match_path_rule(norm_path, pat) for pat in config.paths.production_paths)


def is_allowlisted_cleanup_path(config: ProjectConfig, rel_path: str) -> bool:
    """
    Returns True if rel_path is safely allowlisted as an ignored build/cache artifact
    according to config.cleanup.
    """
    norm_path = _normalize_rel_pattern(rel_path).strip("/")
    if not norm_path:
        return True

    basename = Path(norm_path).name
    if norm_path in config.cleanup.always_ignored_files or basename in config.cleanup.always_ignored_files:
        return True

    ext = Path(norm_path).suffix.lower()

    for prefix, allowed_exts in config.cleanup.path_extension_allowlists.items():
        if _match_path_rule(norm_path, prefix):
            return ext in allowed_exts

    for build_prefix in config.cleanup.ignored_build_paths:
        if _match_path_rule(norm_path, build_prefix):
            return ext in config.cleanup.ignored_file_extensions

    return False


def resolve_verification_commands(
    config: ProjectConfig,
    requested_names: Optional[List[str]] = None,
) -> List[VerificationCommand]:
    """
    Resolves verification commands to run post-integration. Fails closed if empty,
    if a requested command name is unknown, or if unresolved '<...>' template
    placeholders remain in command tokens.
    """
    if not config.verification.post_integration_commands:
        raise ProjectContractError(
            "ERR_VERIFICATION_COMMANDS_MISSING",
            "No post-integration verification commands are configured.",
        )

    if not requested_names:
        resolved = list(config.verification.post_integration_commands)
    else:
        by_name = {cmd.name: cmd for cmd in config.verification.post_integration_commands}
        resolved = []
        for name in requested_names:
            if name not in by_name:
                raise ProjectContractError(
                    "ERR_VERIFICATION_COMMAND_UNKNOWN",
                    f"Requested verification command '{name}' is not defined in ai/project/config.json.",
                )
            resolved.append(by_name[name])

    for cmd in resolved:
        for token in cmd.command:
            if token.startswith("<") and token.endswith(">"):
                raise ProjectContractError(
                    "ERR_VERIFICATION_COMMAND_PLACEHOLDER",
                    f"Verification command '{cmd.name}' still contains unconfigured template placeholder '{token}'.",
                )
    return resolved


def resolve_worktree_dir(config: ProjectConfig, task_id: str) -> Optional[Path]:
    """
    Resolves the worktree directory path for `task_id` according to `config.worktree.strategy`.
    Returns None when strategy is 'disabled'.
    """
    if not task_id or "/" in task_id or "\\" in task_id or ".." in task_id:
        raise ProjectContractError(
            "ERR_UNSAFE_PATH_CONFIG",
            f"Invalid task_id '{task_id}' for worktree resolution.",
        )

    strategy = config.worktree.strategy
    root = config.repo_root.resolve()
    if strategy == "disabled":
        return None
    if strategy == "sibling":
        return (root.parent / f"{root.name}-{task_id}").resolve()
    if strategy == "nested":
        return (root / config.worktree.nested_dir / task_id).resolve()
    raise ProjectContractError(
        "ERR_WORKTREE_STRATEGY_INVALID",
        f"Unsupported worktree strategy '{strategy}'.",
    )


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate ai/project/config.json against Universal Core contract schema."
    )
    parser.add_argument("--repo-root", default=".", help="Repository root containing ai/project/config.json")
    parser.add_argument("--config", default=DEFAULT_CONFIG_REL_PATH, help="Relative path to config JSON")
    parser.add_argument("--schema", default=None, help="Optional explicit path to project-config.schema.json")
    parser.add_argument("--verify-docs", action="store_true", help="Verify required documentation paths exist on disk")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")
    args = parser.parse_args(argv)

    try:
        cfg = load_project_config(
            repo_root=args.repo_root,
            config_rel_path=args.config,
            verify_docs=args.verify_docs,
            schema_path=args.schema,
        )
    except ProjectContractError as err:
        if args.json:
            print(json.dumps(err.to_dict(), indent=2))
        else:
            print(f"FAIL [{err.code}]: {err.message}", file=sys.stderr)
            for detail in err.details:
                print(f"  - {detail}", file=sys.stderr)
        return 1

    payload = {
        "success": True,
        "schema_version": cfg.schema_version,
        "project": cfg.project.name,
        "default_branch": cfg.project.default_branch,
        "worktree_strategy": cfg.worktree.strategy,
        "verification_commands": [c.name for c in cfg.verification.post_integration_commands],
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"PASS: Validated '{cfg.config_path}' for project '{cfg.project.name}' "
            f"(schema {cfg.schema_version}, branch '{cfg.project.default_branch}', "
            f"worktree='{cfg.worktree.strategy}')."
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
