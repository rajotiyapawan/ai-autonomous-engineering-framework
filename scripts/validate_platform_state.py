#!/usr/bin/env python3
# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Platform State & Governance Validator (Engineering Platform v2.3.0)

Advisory CLI tool to mechanically validate task plans, session handoffs,
project configuration paths, production approval gates, proof-of-failure evidence,
subtask DAG dependency graphs, execution wave readiness, and DoD status syntax.

Usage:
    python3 scripts/validate_platform_state.py [--require-plan] [--repo-root REPO_ROOT]
"""

import os
import sys
import re
import json
import copy
import hashlib
import datetime
import fnmatch
import argparse
import subprocess
from pathlib import Path

# Add repository root to sys.path for standardized scripts.* imports
repo_pkg_root = Path(__file__).resolve().parent.parent
if str(repo_pkg_root) not in sys.path:
    sys.path.insert(0, str(repo_pkg_root))
from scripts.subprocess_utils import get_safe_subprocess_env, run_governed_git_cmd as _run_git
from scripts.project_contract import (
    DEFAULT_CONFIG_REL_PATH,
    ProjectConfig,
    ProjectContractError,
    RetentionConfig,
    is_production_path as contract_is_production_path,
    load_project_config,
    resolve_verification_commands,
)

try:
    import fcntl
    HAS_FCNTL = True
except ImportError:
    HAS_FCNTL = False

try:
    import msvcrt
    HAS_MSVCRT = True
except ImportError:
    HAS_MSVCRT = False

try:
    from scripts import manage_ai_artifacts
except ImportError:
    manage_ai_artifacts = None

# Required headers in ai/core/templates/plan.md (12 required level-2 headers)
REQUIRED_PLAN_HEADERS = [
    "Goal",
    "Out of Scope",
    "Baseline (pre-existing changes)",
    "Proposed Changes",
    "Task Decomposition & Parallelization Strategy",
    "Production Changes",
    "Found, Not Changed",
    "Ask-First Items",
    "Testing Plan & Proof-of-Failure Log",
    "Risks & Open Questions",
    "Phased Execution Plan",
    "Approval Log"
]

# Required section headers in subtask plans (ai/core/plan-approval.md)
REQUIRED_SUBTASK_PLAN_HEADERS = [
    "Goal",
    "Category",
    "Depends On",
    "Allowed Files",
    "Forbidden Files",
    "Workspace Isolation Strategy",
    "Verification Commands"
]


# Required headers in ai/core/templates/handoff.md (12 required level-2 headers)
REQUIRED_HANDOFF_HEADERS = [
    "Goal",
    "Current Status",
    "Baseline (pre-existing changes)",
    "Plan and Approval",
    "Production Changes",
    "Found, Not Changed",
    "Test Status & Proof-of-Failure Evidence",
    "Done",
    "Next Steps",
    "Open Questions",
    "Files Touched",
    "How to Verify"
]

# Default canonical project configuration files (superseded by ai/project/config.json when loaded)
REQUIRED_PROJECT_PATHS = [
    DEFAULT_CONFIG_REL_PATH,
    "ai/project/overview.md",
    "ai/project/architecture.md",
    "ai/project/conventions.md",
    "ai/project/build-and-test.md",
    "ai/project/test-blockers.md",
]

# Regex for DoD status line syntax in handoff
DOD_STATUS_LINE_REGEX = re.compile(
    r"^(DONE:[^|]+|DONE WITH KNOWN BLOCKERS:[^|]+|NOT DONE:[^|]+)\s+\(skipped:\s*\d+\)\s*\|\s*Production files changed:\s*(.+)$"
)

# Placeholders that are invalid for evidence or approval
PLACEHOLDER_REGEX = re.compile(r"^\s*(\[.*?\]|N/A|none|todo|pending|pending approval|\s*)\s*$", re.IGNORECASE)

# Generic language-neutral compilation/environment error patterns; toolchain-specific patterns
# belong in validation_adapters.compilation_error_detection inside ai/project/config.json.
COMPILATION_ENV_ERROR_PATTERNS = [
    "Unresolved reference",
    "BUILD FAILED",
    "Compilation failed",
    "SyntaxError:",
    "Task failed with an exception",
]


def calculate_spec_fingerprint(spec_file_path):
    """Calculates a deterministic SHA-256 fingerprint of the normalized spec.json content."""
    try:
        path = Path(spec_file_path)
        if not path.exists():
            return None
        content = path.read_text(encoding="utf-8")
        data = json.loads(content)
        normalized = json.dumps(data, sort_keys=True, separators=(',', ':'))
        return hashlib.sha256(normalized.encode('utf-8')).hexdigest()
    except Exception:
        return None


def validate_acceptance_criteria_closure(repo_root, branch_slug, strict_mode=True, agent_name=None):
    """
    Validates the acceptance criteria closure record (acceptance_criteria_closure.json) against
    the authoritative specification (spec.json) in ai/work/<branch-slug>/.
    """
    repo_path = Path(repo_root).resolve()
    work_dir = repo_path / "ai" / "work" / branch_slug
    spec_file = work_dir / "spec.json"
    closure_file = work_dir / "acceptance_criteria_closure.json"

    errors = []

    if not spec_file.exists():
        if not strict_mode:
            return {"success": True, "outcome": "ADVISORY_LEGACY", "errors": []}
        return {"success": False, "outcome": "FAIL", "errors": ["ERR_SPEC_FILE_MISSING: Authoritative spec.json not found"]}

    spec_fingerprint = calculate_spec_fingerprint(spec_file)
    try:
        spec_data = json.loads(spec_file.read_text(encoding="utf-8"))
    except Exception as e:
        return {"success": False, "outcome": "FAIL", "errors": [f"ERR_SPEC_PARSE_FAILED: {e}"]}

    valid_ac_ids = set()
    for req in spec_data.get("requirements", []):
        for ac in req.get("acceptance_criteria", []):
            if "ac_id" in ac:
                valid_ac_ids.add(ac["ac_id"])

    if not closure_file.exists():
        if not strict_mode:
            return {"success": True, "outcome": "ADVISORY_LEGACY", "errors": []}
        return {"success": False, "outcome": "FAIL", "errors": ["ERR_CLOSURE_RECORD_MISSING: acceptance_criteria_closure.json missing in strict mode"]}

    try:
        closure_data = json.loads(closure_file.read_text(encoding="utf-8"))
    except Exception as e:
        return {"success": False, "outcome": "FAIL", "errors": [f"ERR_CLOSURE_PARSE_FAILED: {e}"]}

    recorded_fingerprint = closure_data.get("spec_fingerprint")
    if not recorded_fingerprint or recorded_fingerprint != spec_fingerprint:
        errors.append(f"ERR_SPEC_FINGERPRINT_MISMATCH: Recorded fingerprint '{recorded_fingerprint}' does not match authoritative spec fingerprint '{spec_fingerprint}'")

    closures = closure_data.get("closures", [])
    seen_ac_ids = set()
    has_partial = False
    has_deferrals = False
    all_verified = True

    for idx, closure in enumerate(closures):
        ac_id = closure.get("ac_id")
        if not ac_id:
            errors.append(f"ERR_AC_ID_MISSING: Closure record at index {idx} lacks ac_id")
            continue

        if ac_id in seen_ac_ids:
            errors.append(f"ERR_AC_ID_DUPLICATE: Duplicate closure record for ac_id '{ac_id}'")
            continue
        seen_ac_ids.add(ac_id)

        if ac_id not in valid_ac_ids:
            errors.append(f"ERR_AC_ID_UNKNOWN: Acceptance criterion ID '{ac_id}' is not present in authoritative spec.json")
            continue

        disposition = closure.get("disposition")
        if not disposition:
            errors.append(f"ERR_AC_DISPOSITION_MISSING: Acceptance criterion '{ac_id}' lacks a disposition")
            continue

        valid_dispositions = ["VERIFIED", "PARTIALLY_VERIFIED", "DEFERRED", "NOT_APPLICABLE"]
        if disposition not in valid_dispositions:
            errors.append(f"ERR_AC_INVALID_DISPOSITION: Acceptance criterion '{ac_id}' has unknown disposition '{disposition}'")
            continue

        evidence_refs = closure.get("evidence_references", [])
        justification = closure.get("justification")
        authorization_ref = closure.get("authorization_ref")

        if disposition == "VERIFIED":
            if not evidence_refs:
                errors.append(f"ERR_AC_VERIFIED_MISSING_EVIDENCE: Acceptance criterion '{ac_id}' is VERIFIED but lacks evidence references")
            else:
                for ev in evidence_refs:
                    path_str = ev.get("path")
                    ev_type = ev.get("evidence_type")
                    exec_res = ev.get("execution_result")

                    if not path_str or not ev_type:
                        errors.append(f"ERR_AC_EVIDENCE_MALFORMED: Evidence reference for '{ac_id}' lacks path or evidence_type")
                        continue

                    ev_path = repo_path / path_str
                    if not ev_path.exists():
                        errors.append(f"ERR_AC_EVIDENCE_NOT_FOUND: Evidence file '{path_str}' for '{ac_id}' does not exist on disk")
                    elif ev_type == "test_execution":
                        if exec_res != "PASSED":
                            errors.append(f"ERR_AC_EVIDENCE_FAILED: Test execution evidence for '{ac_id}' at '{path_str}' did not report PASSED (reported: {exec_res})")
        elif disposition == "PARTIALLY_VERIFIED":
            has_partial = True
            errors.append(f"ERR_AC_PARTIAL_COMPLETION_INVALID: Acceptance criterion '{ac_id}' is PARTIALLY_VERIFIED and cannot achieve full task completion")
            all_verified = False
        elif disposition in ["DEFERRED", "NOT_APPLICABLE"]:
            has_deferrals = True
            all_verified = False
            if not justification or not str(justification).strip():
                err_code = "ERR_AC_DEFERRED_MISSING_JUSTIFICATION" if disposition == "DEFERRED" else "ERR_AC_NA_MISSING_JUSTIFICATION"
                errors.append(f"{err_code}: Acceptance criterion '{ac_id}' is {disposition} but lacks a non-empty justification")
            if not authorization_ref or not str(authorization_ref).strip():
                err_code = "ERR_AC_DEFERRED_UNAUTHORIZED" if disposition == "DEFERRED" else "ERR_AC_NA_UNAUTHORIZED"
                errors.append(f"{err_code}: Acceptance criterion '{ac_id}' is {disposition} but lacks an authorization reference")
            elif agent_name and str(authorization_ref).strip() == str(agent_name).strip():
                errors.append(f"ERR_AC_SELF_APPROVAL_REJECTED: Acceptance criterion '{ac_id}' uses agent self-approval ref '{authorization_ref}'")
        else:
            all_verified = False

    missing_ac_ids = valid_ac_ids - seen_ac_ids
    if missing_ac_ids:
        for missing_ac in missing_ac_ids:
            errors.append(f"ERR_AC_CLOSURE_MISSING: Acceptance criterion '{missing_ac}' from spec.json has no closure record")

    if errors:
        return {"success": False, "outcome": "FAIL", "errors": errors}

    if has_partial:
        return {"success": False, "outcome": "FAIL", "errors": ["ERR_AC_PARTIAL_COMPLETION_INVALID: Workflow contains PARTIALLY_VERIFIED criteria"]}

    if all_verified and not has_deferrals:
        return {"success": True, "outcome": "PASS", "errors": []}
    elif has_deferrals:
        return {"success": True, "outcome": "PASS WITH FINDINGS", "errors": []}
    else:
        return {"success": True, "outcome": "PASS", "errors": []}


def get_git_root(repo_dir=None):
    cmd = ["git", "rev-parse", "--show-toplevel"]
    try:
        res = _run_git(cmd, cwd=repo_dir, capture_output=True, text=True, check=True)
        return Path(res.stdout.strip())
    except Exception:
        return Path(repo_dir or ".").resolve()


def get_git_branch(repo_dir):
    try:
        res = _run_git(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_dir, capture_output=True, text=True, check=True)
        branch = res.stdout.strip()
        if branch == "HEAD":
            return None, "HEAD is detached"
        return branch, None
    except Exception as e:
        return None, str(e)


def get_changed_files(repo_dir):
    try:
        res = _run_git(["git", "status", "--porcelain"], cwd=repo_dir, capture_output=True, text=True, check=True)
        files = []
        for line in res.stdout.splitlines():
            if not line.strip():
                continue
            status = line[:2]
            filename = line[3:].strip()
            if "->" in filename:
                filename = filename.split("->")[-1].strip()
            files.append((status, filename))
        return files
    except Exception:
        return []


def get_porcelain_z_status(repo_dir):
    """
    Executes 'git status --porcelain -z -uall' and parses NUL-delimited byte output.
    Safely handles spaces, tabs, quotes, unicode, and renames/copies (R/C).
    Returns list of dicts: [{'status': 'XY', 'path': 'dest_path', 'orig_path': 'orig_path' or None}]
    Returns None if Git command fails.
    """
    try:
        res = _run_git(
            ["git", "status", "--porcelain", "-z", "-uall"],
            cwd=repo_dir,
            capture_output=True,
            check=True
        )
        raw_bytes = res.stdout
        if isinstance(raw_bytes, str):
            raw_bytes = raw_bytes.encode('utf-8')
    except subprocess.CalledProcessError as cpe:
        stderr_text = (cpe.stderr or b'').decode('utf-8', errors='replace').lower()
        if "not a git repository" in stderr_text:
            return []
        return None
    except Exception:
        return None

    entries = []
    if not raw_bytes:
        return entries

    tokens = raw_bytes.split(b'\x00')
    idx = 0
    while idx < len(tokens):
        token = tokens[idx]
        if not token:
            idx += 1
            continue

        try:
            if len(token) < 3:
                idx += 1
                continue

            status = token[:2].decode('utf-8', errors='replace')
            path_bytes = token[3:]
            path_str = path_bytes.decode('utf-8', errors='replace').replace('\\', '/')

            orig_path = None
            if status[0] in ('R', 'C') or status[1] in ('R', 'C'):
                if idx + 1 < len(tokens) and tokens[idx + 1]:
                    orig_path = tokens[idx + 1].decode('utf-8', errors='replace').replace('\\', '/')
                    idx += 1

            entries.append({
                'status': status,
                'path': os.path.normpath(path_str).replace('\\', '/'),
                'orig_path': os.path.normpath(orig_path).replace('\\', '/') if orig_path else None
            })
        except Exception:
            pass

        idx += 1

    return entries


def compute_file_content_signature(file_path):
    """
    Computes a robust content signature (SHA-256 hash) for a file.
    Returns SHA-256 hex string, or None if file does not exist or is inaccessible.
    """
    try:
        p = Path(file_path)
        if not p.is_file():
            return None
        hasher = hashlib.sha256()
        with p.open('rb') as f:
            while chunk := f.read(65536):
                hasher.update(chunk)
        return hasher.hexdigest()
    except Exception:
        return None


BASELINE_MANIFEST_NAME = ".baseline_manifest.json"
SHA256_HEX_REGEX = re.compile(r'^[a-fA-F0-9]{64}$')
SUPPORTED_SCHEMA_VERSIONS = ["1.1.0"]


def init_baseline_manifest(work_dir, repo_root, overwrite=False):
    """
    Captures initial Git status baseline snapshot and writes .baseline_manifest.json.
    Includes content SHA-256 signatures for dirty and untracked baseline files.
    """
    manifest_path = Path(work_dir) / BASELINE_MANIFEST_NAME
    if manifest_path.exists() and not overwrite:
        return manifest_path, False

    current_entries = get_porcelain_z_status(repo_root)
    if current_entries is None:
        return None, False

    git_head = ""
    try:
        res = _run_git(["git", "rev-parse", "HEAD"], cwd=repo_root, capture_output=True, text=True)
        if res.returncode == 0:
            git_head = res.stdout.strip()
    except Exception:
        pass

    baseline_dict = {}
    for entry in current_entries:
        p = entry['path']
        full_path = Path(repo_root) / p

        # Skip directories from requiring file content hashes
        if full_path.is_dir():
            continue

        sha256 = compute_file_content_signature(full_path)
        status_code = entry.get('status', '')
        is_deleted = "D" in status_code

        # Fail closed if an existing non-deleted file cannot be read for hashing
        if sha256 is None and full_path.exists() and not is_deleted:
            return None, False

        baseline_dict[p] = {
            'status': entry['status'],
            'orig_path': entry['orig_path'],
            'sha256': sha256
        }

    manifest_data = {
        "schema_version": "1.1.0",
        "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "git_head_sha": git_head,
        "baseline_entries": baseline_dict
    }

    try:
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps(manifest_data, indent=2), encoding="utf-8")
        return manifest_path, True
    except Exception as e:
        return None, False


def load_baseline_manifest(manifest_path):
    """
    Loads and parses baseline manifest JSON.
    Validates schema version, required structure, and SHA-256 digest integrity for schema 1.1.0.
    Fails closed on legacy schema 1.0.0 manifests lacking SHA-256 content signatures.
    Returns (manifest_data, error_msg)
    """
    if not manifest_path.exists():
        return None, f"Baseline manifest missing at {manifest_path}"

    try:
        content = manifest_path.read_text(encoding="utf-8")
        data = json.loads(content)
        if not isinstance(data, dict):
            return None, f"Malformed baseline manifest at {manifest_path}: Root JSON object expected"

        schema_version = data.get("schema_version")
        if not schema_version or not isinstance(schema_version, str):
            return None, f"Malformed baseline manifest at {manifest_path}: Missing or invalid 'schema_version'"

        if schema_version == "1.0.0":
            return None, (
                f"Legacy baseline manifest schema 1.0.0 at {manifest_path} lacks SHA-256 content signatures "
                f"required for content-aware boundary enforcement. Baseline reinitialization required to update manifest to schema 1.1.0."
            )

        if schema_version not in SUPPORTED_SCHEMA_VERSIONS:
            return None, (
                f"Unsupported baseline manifest schema version '{schema_version}' at {manifest_path}. "
                f"Supported versions: {', '.join(SUPPORTED_SCHEMA_VERSIONS)}."
            )

        baseline_entries = data.get("baseline_entries")
        if baseline_entries is None or not isinstance(baseline_entries, dict):
            return None, f"Malformed baseline manifest at {manifest_path}: Missing or invalid 'baseline_entries' object"

        # Validation for schema 1.1.0: strictly check SHA-256 digest formats for entries
        if schema_version == "1.1.0":
            for p, info in baseline_entries.items():
                if not isinstance(info, dict):
                    return None, f"Malformed baseline entry for '{p}' in {manifest_path}: Dictionary expected"
                sha256_val = info.get("sha256")
                status_code = info.get("status", "")
                is_deleted = "D" in status_code
                if sha256_val is None and not is_deleted:
                    return None, f"Missing required SHA-256 digest for file '{p}' in schema 1.1.0 manifest at {manifest_path}"
                if sha256_val is not None:
                    if not isinstance(sha256_val, str) or not SHA256_HEX_REGEX.match(sha256_val):
                        return None, f"Malformed SHA-256 digest '{sha256_val}' for file '{p}' in manifest at {manifest_path} (64 hex chars required)"

        return data, None
    except Exception as e:
        return None, f"Failed to load baseline manifest at {manifest_path}: {e}"


def compute_task_delta(current_entries, baseline_data, repo_root=None):
    """
    Computes task-introduced changes by comparing current Git status entries
    and file content signatures against the baseline manifest snapshot.
    Returns list of current entry dicts that represent changes introduced AFTER baseline.
    Returns None if current_entries is None (Git command failure).
    """
    if current_entries is None:
        return None

    if not baseline_data or "baseline_entries" not in baseline_data:
        return current_entries

    schema_version = baseline_data.get("schema_version", "1.1.0")
    baseline_entries = baseline_data.get("baseline_entries", {})
    task_delta = []

    for entry in current_entries:
        p = entry['path']
        # 1. File was not in baseline -> task-introduced file!
        if p not in baseline_entries:
            task_delta.append(entry)
        else:
            base_info = baseline_entries[p]
            # 2. Status code or orig_path changed -> task-introduced mutation!
            if base_info.get('status') != entry['status'] or base_info.get('orig_path') != entry.get('orig_path'):
                task_delta.append(entry)
            else:
                # 3. Status code is identical -> check content SHA-256 signature!
                if schema_version == "1.1.0":
                    base_sha256 = base_info.get('sha256')
                    if repo_root:
                        full_path = Path(repo_root) / p
                        current_sha256 = compute_file_content_signature(full_path)
                        if current_sha256 is None or current_sha256 != base_sha256:
                            task_delta.append(entry)
                    else:
                        pass

    return task_delta


def normalize_and_check_path(path_str, repo_root=None):
    """
    Normalizes path_str and checks for path traversal outside repository root.
    Returns (normalized_path, is_valid)
    """
    cleaned = path_str.replace("\\", "/").strip()
    norm = os.path.normpath(cleaned).replace("\\", "/")
    if norm.startswith("../") or norm == ".." or norm.startswith("..\\"):
        return norm, False
    return norm, True


def is_path_matching_patterns(path_str, pattern_list):
    """
    Checks if path_str matches any path/glob in pattern_list.
    Handles exact matches, directory prefix matches, and glob pattern matches.
    """
    norm_path, is_valid = normalize_and_check_path(path_str)
    if not is_valid:
        return False

    for pat in pattern_list:
        norm_pat, pat_valid = normalize_and_check_path(pat)
        if not pat_valid:
            continue

        if norm_path == norm_pat:
            return True

        if is_path_overlapping(norm_pat, norm_path):
            return True

        if fnmatch.fnmatch(norm_path, norm_pat) or fnmatch.fnmatch(norm_path, norm_pat + "/*"):
            return True

    return False


def is_coordinator_exempt(check_path, branch_slug, config=None):
    """
    Checks if check_path is a legitimate Coordinator shared file, active task work directory file,
    or configured build/cache artifact. Uses path-boundary-aware checks to prevent broad substring leaks.
    """
    norm_path = check_path.replace("\\", "/").strip()

    # 1. Exact active task manifest path or active task work directory
    active_manifest_path = f"ai/work/{branch_slug}/.baseline_manifest.json"
    active_work_dir = f"ai/work/{branch_slug}"

    if norm_path == active_manifest_path:
        return True

    if norm_path == active_work_dir or norm_path.startswith(active_work_dir + "/"):
        return True

    # 2. System & configured build/cache directory prefixes with exact directory boundary checks
    exact_system_dirs = [
        ".git",
        "scripts/__pycache__",
        "__pycache__",
        "ai/core/schemas",
    ]
    if config is not None:
        for bp in config.cleanup.ignored_build_paths:
            clean_bp = bp.replace("\\", "/").strip("/")
            if clean_bp and clean_bp not in exact_system_dirs:
                exact_system_dirs.append(clean_bp)
    else:
        exact_system_dirs.append("build")

    for sys_dir in exact_system_dirs:
        if norm_path == sys_dir or norm_path.startswith(sys_dir + "/"):
            return True
        if f"/{sys_dir}/" in norm_path or norm_path.endswith(f"/{sys_dir}"):
            return True

    return False


def validate_file_ownership(task_delta, subtask_metas, branch_slug, repo_root=None, config=None):
    """
    Validates task-introduced delta files against allowed and forbidden boundaries across subtasks.
    FORBIDDEN OVERRIDES ALLOWED AND EXEMPTIONS.
    """
    errors = []
    if task_delta is None:
        return ["Git Status Failure Error: Failed to execute Git status command."]

    if not task_delta:
        return errors

    if config is None and repo_root is not None:
        try:
            config = load_project_config(repo_root, verify_docs=False)
        except ProjectContractError:
            config = None

    all_allowed = []
    all_forbidden = []

    for meta in subtask_metas:
        all_allowed.extend(meta.get("allowed_files", []))
        all_forbidden.extend(meta.get("forbidden_files", []))

    for entry in task_delta:
        p = entry['path']
        orig = entry.get('orig_path')

        norm_p, p_valid = normalize_and_check_path(p, repo_root)
        if not p_valid:
            errors.append(f"Security Path Traversal Error: File path '{p}' attempts to traverse outside repository root.")
            continue

        paths_to_check = [norm_p]
        if orig:
            norm_orig, orig_valid = normalize_and_check_path(orig, repo_root)
            if orig_valid:
                paths_to_check.append(norm_orig)

        for check_path in paths_to_check:
            # 1. FORBIDDEN OVERRIDES EVERYTHING (EVEN COORDINATOR EXEMPTIONS!)
            if all_forbidden and is_path_matching_patterns(check_path, all_forbidden):
                errors.append(
                    f"File Boundary Violation: Path '{check_path}' is explicitly listed under Forbidden Files."
                )
                continue

            # 2. Exclude coordinator work directory and build artifacts AFTER checking forbidden
            if is_coordinator_exempt(check_path, branch_slug, config=config):
                continue

            # 3. Check Allowed Files boundary if allowed_files specified
            if all_allowed:
                if not is_path_matching_patterns(check_path, all_allowed):
                    errors.append(
                        f"File Boundary Violation: Task-introduced change '{check_path}' is outside declared Allowed Files."
                    )

    return errors


SUBTASK_TELEMETRY_SCHEMA_PATH = "ai/core/schemas/subtask-telemetry.schema.json"
VALID_TELEMETRY_STATUSES = ["COMPLETED", "FAILED", "BLOCKED", "CANCELLED", "IN_PROGRESS", "COMPLETED_PENDING_VERIFICATION"]
ISO8601_REGEX = re.compile(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}')
TASK_ID_REGEX = re.compile(r'^[a-zA-Z0-9_-]+$')


def validate_subtask_telemetry(doc, schema=None):
    """
    Validates a subtask telemetry JSON document against subtask-telemetry.schema.json v1.0.0.
    Enforces required fields, types, enums, ISO8601 patterns, additionalProperties restrictions,
    and strict segregation between agent_reported claims and runtime_observed evidence.
    Returns (is_valid, errors_list).
    """
    errors = []
    if not isinstance(doc, dict):
        return False, ["Telemetry document must be a JSON object"]

    # 1. Root Required Fields Check
    required_root = ["$schema", "schema_version", "task_id", "status", "agent_reported", "runtime_observed"]
    for req in required_root:
        if req not in doc:
            errors.append(f"Missing required root field '{req}'")

    if errors:
        return False, errors

    # 2. Check root additional properties
    allowed_root = set(required_root) | {"requirement_refs", "verification_refs"}
    for k in doc.keys():
        if k not in allowed_root:
            errors.append(f"Unexpected root property '{k}' is prohibited by schema")

    if "requirement_refs" in doc:
        req_refs = doc["requirement_refs"]
        if not isinstance(req_refs, list):
            errors.append("Field 'requirement_refs' must be an array")
        else:
            for r in req_refs:
                if not isinstance(r, str) or not re.match(r'^REQ-\d{3}$', r):
                    errors.append(f"Invalid requirement reference format '{r}': expected REQ-NNN")

    if "verification_refs" in doc:
        ver_refs = doc["verification_refs"]
        if not isinstance(ver_refs, list):
            errors.append("Field 'verification_refs' must be an array")
        else:
            for v in ver_refs:
                if not isinstance(v, dict):
                    errors.append("Each verification reference must be an object")
                else:
                    for req_v in ["acceptance_criterion_id", "test_reference", "result", "evidence_reference"]:
                        if req_v not in v:
                            errors.append(f"Missing required verification reference field '{req_v}'")
                    if v.get("acceptance_criterion_id") and not re.match(r'^REQ-\d{3}-AC-\d{3}$', v.get("acceptance_criterion_id", "")):
                        errors.append(f"Invalid acceptance criterion ID format '{v.get('acceptance_criterion_id')}': expected REQ-NNN-AC-NNN")
                    if v.get("result") not in ["passed", "failed"]:
                        errors.append(f"Invalid verification result '{v.get('result')}': expected 'passed' or 'failed'")

            # WP4-04-FIX-02: Bind verification_refs to actual runtime observation results
            runtime = doc.get("runtime_observed")
            if isinstance(runtime, dict):
                v_passed = runtime.get("verification_passed") is True
                exit_code = runtime.get("exit_code")
                exit_ok = exit_code is None or exit_code == 0
                for v in ver_refs:
                    if isinstance(v, dict) and v.get("result") == "passed":
                        if not v_passed or not exit_ok:
                            errors.append(f"Trust Boundary Violation: Verification reference for '{v.get('acceptance_criterion_id')}' claims 'passed', but runtime execution observation failed (verification_passed={runtime.get('verification_passed')}, exit_code={exit_code})")

    # 3. $schema & schema_version Validation
    if doc.get("$schema") != "http://json-schema.org/draft-07/schema#":
        errors.append("Invalid '$schema': expected 'http://json-schema.org/draft-07/schema#'")

    if doc.get("schema_version") != "1.0.0":
        errors.append(f"Unsupported 'schema_version': expected '1.0.0', got '{doc.get('schema_version')}'")

    # 4. task_id Validation
    task_id = doc.get("task_id")
    if not isinstance(task_id, str) or not task_id.strip():
        errors.append("Field 'task_id' must be a non-empty string")
    elif not TASK_ID_REGEX.match(task_id):
        errors.append(f"Field 'task_id' '{task_id}' contains invalid characters (alphanumeric, hyphen, underscore allowed)")

    # 5. status Validation
    status = doc.get("status")
    if status not in VALID_TELEMETRY_STATUSES:
        errors.append(f"Invalid 'status' '{status}': must be one of {VALID_TELEMETRY_STATUSES}")

    # 6. agent_reported Validation
    agent = doc.get("agent_reported")
    if not isinstance(agent, dict):
        errors.append("Field 'agent_reported' must be an object")
    else:
        req_agent = ["summary", "completion_claimed", "reported_timestamp_utc"]
        for req in req_agent:
            if req not in agent:
                errors.append(f"Missing required 'agent_reported' field '{req}'")

        allowed_agent = {"summary", "completion_claimed", "reported_timestamp_utc", "artifacts_modified"}
        for k in agent.keys():
            if k not in allowed_agent:
                errors.append(f"Unexpected 'agent_reported' property '{k}' is prohibited by schema")

        if "summary" in agent and (not isinstance(agent["summary"], str) or not agent["summary"].strip()):
            errors.append("'agent_reported.summary' must be a non-empty string")

        if "completion_claimed" in agent and not isinstance(agent["completion_claimed"], bool):
            errors.append("'agent_reported.completion_claimed' must be a boolean")

        if "reported_timestamp_utc" in agent:
            ts = agent["reported_timestamp_utc"]
            if not isinstance(ts, str) or not ISO8601_REGEX.match(ts):
                errors.append("'agent_reported.reported_timestamp_utc' must be an ISO8601 formatted string")

        if "artifacts_modified" in agent:
            artifacts = agent["artifacts_modified"]
            if not isinstance(artifacts, list) or not all(isinstance(a, str) for a in artifacts):
                errors.append("'agent_reported.artifacts_modified' must be an array of strings")

    # 7. runtime_observed Validation
    runtime = doc.get("runtime_observed")
    if not isinstance(runtime, dict):
        errors.append("Field 'runtime_observed' must be an object")
    else:
        req_runtime = ["evidence_observed", "verification_passed"]
        for req in req_runtime:
            if req not in runtime:
                errors.append(f"Missing required 'runtime_observed' field '{req}'")

        allowed_runtime = {"evidence_observed", "verification_passed", "exit_code", "executed_commands", "observed_timestamp_utc", "error_log_summary"}
        for k in runtime.keys():
            if k not in allowed_runtime:
                errors.append(f"Unexpected 'runtime_observed' property '{k}' is prohibited by schema")

        if "evidence_observed" in runtime and not isinstance(runtime["evidence_observed"], bool):
            errors.append("'runtime_observed.evidence_observed' must be a boolean")

        if "verification_passed" in runtime and not isinstance(runtime["verification_passed"], bool):
            errors.append("'runtime_observed.verification_passed' must be a boolean")

        # Trust Boundary Enforcement: Unobserved evidence cannot claim verification passed
        if runtime.get("evidence_observed") is False and runtime.get("verification_passed") is True:
            errors.append("Trust Boundary Violation: 'verification_passed' cannot be true when 'evidence_observed' is false")

        if "exit_code" in runtime and runtime["exit_code"] is not None and not isinstance(runtime["exit_code"], int):
            errors.append("'runtime_observed.exit_code' must be an integer")

        if "executed_commands" in runtime and runtime["executed_commands"] is not None:
            cmds = runtime["executed_commands"]
            if not isinstance(cmds, list) or not all(isinstance(c, str) for c in cmds):
                errors.append("'runtime_observed.executed_commands' must be an array of strings")

        if "observed_timestamp_utc" in runtime and runtime["observed_timestamp_utc"] is not None:
            ts = runtime["observed_timestamp_utc"]
            if not isinstance(ts, str) or not ISO8601_REGEX.match(ts):
                errors.append("'runtime_observed.observed_timestamp_utc' must be an ISO8601 formatted string")

    return len(errors) == 0, errors


def validate_structured_specification(doc):
    """
    Validates a structured specification JSON document against specification.schema.json v1.0.0.
    Returns (is_valid, errors_list).
    """
    errors = []
    if not isinstance(doc, dict):
        return False, ["Specification document must be a JSON object"]

    required_root = [
        "$schema", "schema_version", "spec_id", "created_utc",
        "original_prompt", "request_summary", "scope",
        "requirements", "constraints", "assumptions", "dependencies",
        "ambiguities", "execution_readiness"
    ]
    for req in required_root:
        if req not in doc:
            errors.append(f"Missing required root field '{req}'")

    if errors:
        return False, errors

    allowed_root = set(required_root)
    for k in doc.keys():
        if k not in allowed_root:
            errors.append(f"Unexpected root property '{k}' is prohibited by schema")

    if doc.get("$schema") != "http://json-schema.org/draft-07/schema#":
        errors.append("Invalid '$schema': expected 'http://json-schema.org/draft-07/schema#'")

    if doc.get("schema_version") != "1.0.0":
        errors.append(f"Unsupported 'schema_version': expected '1.0.0', got '{doc.get('schema_version')}'")

    spec_id = doc.get("spec_id")
    if not isinstance(spec_id, str) or not spec_id.strip():
        errors.append("Field 'spec_id' must be a non-empty string")
    elif not TASK_ID_REGEX.match(spec_id):
        errors.append(f"Field 'spec_id' '{spec_id}' contains invalid characters")

    if "created_utc" in doc:
        ts = doc["created_utc"]
        if not isinstance(ts, str) or not ISO8601_REGEX.match(ts):
            errors.append("'created_utc' must be an ISO8601 formatted string")

    if "original_prompt" in doc:
        p = doc["original_prompt"]
        if not isinstance(p, str) or not p.strip():
            errors.append("'original_prompt' must be a non-empty string")

    if "request_summary" in doc:
        s = doc["request_summary"]
        if not isinstance(s, str) or not s.strip():
            errors.append("'request_summary' must be a non-empty string")

    scope = doc.get("scope")
    if not isinstance(scope, dict):
        errors.append("Field 'scope' must be an object")
    else:
        for r in ["functional_scope", "explicit_exclusions"]:
            if r not in scope:
                errors.append(f"Missing required 'scope' field '{r}'")
        for k in scope.keys():
            if k not in {"functional_scope", "explicit_exclusions", "affected_components"}:
                errors.append(f"Unexpected 'scope' property '{k}'")
        if "functional_scope" in scope and not isinstance(scope["functional_scope"], list):
            errors.append("'scope.functional_scope' must be an array")
        if "explicit_exclusions" in scope and not isinstance(scope["explicit_exclusions"], list):
            errors.append("'scope.explicit_exclusions' must be an array")
        if "affected_components" in scope and scope["affected_components"] is not None and not isinstance(scope["affected_components"], list):
            errors.append("'scope.affected_components' must be an array")

    reqs = doc.get("requirements")
    seen_req_ids = set()
    seen_ac_ids = set()

    if not isinstance(reqs, list):
        errors.append("Field 'requirements' must be an array")
    else:
        for idx, req in enumerate(reqs):
            if not isinstance(req, dict):
                errors.append(f"Requirement at index {idx} must be an object")
                continue
            r_id = req.get("requirement_id")
            if not isinstance(r_id, str) or not re.match(r'^REQ-\d{3}$', r_id):
                errors.append(f"Invalid requirement_id '{r_id}': expected REQ-NNN")
            else:
                if r_id in seen_req_ids:
                    errors.append(f"Duplicate requirement_id detected: {r_id}")
                else:
                    seen_req_ids.add(r_id)

            if not isinstance(req.get("description"), str) or not req.get("description").strip():
                errors.append(f"Requirement '{r_id}' missing or invalid description")
            if not isinstance(req.get("source_reference"), str) or not req.get("source_reference").strip():
                errors.append(f"Requirement '{r_id}' missing or invalid source_reference")
            if req.get("category") not in ["functional", "non_functional", "constraint", "architecture", "ui"]:
                errors.append(f"Requirement '{r_id}' has invalid category")

            acs = req.get("acceptance_criteria")
            if not isinstance(acs, list):
                errors.append(f"Requirement '{r_id}' acceptance_criteria must be an array")
            else:
                for ac in acs:
                    if not isinstance(ac, dict):
                        errors.append(f"Acceptance criterion under '{r_id}' must be an object")
                        continue
                    ac_id = ac.get("ac_id")
                    if not isinstance(ac_id, str) or not re.match(r'^REQ-\d{3}-AC-\d{3}$', ac_id):
                        errors.append(f"Invalid acceptance criterion ac_id '{ac_id}': expected REQ-NNN-AC-NNN")
                    else:
                        if ac_id in seen_ac_ids:
                            errors.append(f"Duplicate acceptance criterion ac_id detected: {ac_id}")
                        else:
                            seen_ac_ids.add(ac_id)
                        if not ac_id.startswith(r_id):
                            errors.append(f"Acceptance criterion ac_id '{ac_id}' prefix does not match requirement_id '{r_id}'")

                    if not isinstance(ac.get("description"), str) or not ac.get("description").strip():
                        errors.append(f"Acceptance criterion '{ac_id}' missing or invalid description")

    for arr_field in ["constraints", "assumptions", "dependencies", "ambiguities"]:
        if arr_field in doc and not isinstance(doc[arr_field], list):
            errors.append(f"Field '{arr_field}' must be an array")

    er = doc.get("execution_readiness")
    if not isinstance(er, dict):
        errors.append("Field 'execution_readiness' must be an object")
    else:
        for req_er in ["structurally_valid", "clarification_required", "ready_for_plan", "approval_required"]:
            if req_er not in er:
                errors.append(f"Missing required 'execution_readiness' field '{req_er}'")
            elif not isinstance(er[req_er], bool):
                errors.append(f"'execution_readiness.{req_er}' must be a boolean")

    return len(errors) == 0, errors


def generate_and_validate_specification(original_prompt, draft_dict, target_workspace_path, max_attempts=3):
    """
    Deterministically ingests an authoritative original prompt and an agent-produced draft dictionary,
    binds/preserves the exact original prompt, validates against specification.schema.json via
    validate_structured_specification(), and if valid, writes atomically to target_workspace_path/spec.json
    and registers the artifact.
    Returns (success: bool, specification_dict or None, messages_list: list).
    """
    messages = []
    if not isinstance(original_prompt, str) or not original_prompt.strip():
        return False, None, ["ERR_SPEC_PROMPT_INVALID: Authoritative original prompt must be a non-empty string"]

    if not isinstance(draft_dict, dict):
        return False, None, ["ERR_SPEC_DRAFT_INVALID: Specification draft must be a JSON dictionary"]

    spec_data = copy.deepcopy(draft_dict)
    spec_data["original_prompt"] = original_prompt
    spec_data["$schema"] = spec_data.get("$schema", "http://json-schema.org/draft-07/schema#")
    spec_data["schema_version"] = spec_data.get("schema_version", "1.0.0")

    attempt = 0
    while attempt < max_attempts:
        attempt += 1
        is_valid, errors = validate_structured_specification(spec_data)
        if is_valid:
            messages.append(f"Specification validation succeeded on attempt {attempt}")
            er = spec_data.get("execution_readiness", {})
            clarification_req = er.get("clarification_required") is True
            ready_for_plan = er.get("ready_for_plan") is True

            if clarification_req or not ready_for_plan:
                messages.append("Specification is structurally valid but requires clarification or is not ready for plan creation (saved as draft)")
                if target_workspace_path:
                    try:
                        ws_path = Path(target_workspace_path)
                        ws_path.mkdir(parents=True, exist_ok=True)
                        draft_file = ws_path / "spec.draft.json"
                        tmp_file = draft_file.with_suffix(".tmp")
                        tmp_file.write_text(json.dumps(spec_data, indent=2), encoding="utf-8")
                        tmp_file.replace(draft_file)
                        messages.append(f"Successfully persisted draft specification to {draft_file}")
                    except Exception as e:
                        return False, None, [f"ERR_SPEC_DRAFT_PERSISTENCE_FAILED: Failed to write spec.draft.json: {e}"]
                return True, spec_data, messages

            if target_workspace_path:
                try:
                    ws_path = Path(target_workspace_path)
                    ws_path.mkdir(parents=True, exist_ok=True)
                    spec_file = ws_path / "spec.json"
                    tmp_file = spec_file.with_suffix(".tmp")
                    tmp_file.write_text(json.dumps(spec_data, indent=2), encoding="utf-8")
                    tmp_file.replace(spec_file)
                    messages.append(f"Successfully persisted specification to {spec_file}")

                    if manage_ai_artifacts:
                        try:
                            branch_slug = ws_path.name
                            repo_root = ws_path.parent.parent
                            manifest, _ = manage_ai_artifacts.load_manifest(ws_path, repo_root)
                            if not manifest:
                                manifest = manage_ai_artifacts.init_empty_manifest(branch_slug)
                            rel_p = manage_ai_artifacts.normalize_rel_path(spec_file, repo_root)
                            entries = manifest.get("artifacts", [])
                            existing = next((e for e in entries if e.get("path") == rel_p), None)
                            if not existing:
                                entries.append({
                                    "path": rel_p,
                                    "type": manage_ai_artifacts.classify_artifact_type(rel_p),
                                    "classification": manage_ai_artifacts.classify_artifact_path(rel_p),
                                    "ownership": "AGENT_GENERATED",
                                    "sha256": manage_ai_artifacts.compute_file_sha256(spec_file),
                                    "registered_utc": manage_ai_artifacts.get_now_utc_str()
                                })
                                manifest["artifacts"] = entries
                                manage_ai_artifacts.atomic_write_json(ws_path / "manifest.json", manifest)
                            messages.append(f"Successfully registered artifact {spec_file.name} in manifest.json")
                        except Exception as reg_e:
                            messages.append(f"Artifact registration notice: {reg_e}")
                except Exception as e:
                    return False, None, [f"ERR_SPEC_PERSISTENCE_FAILED: Failed to write or register spec.json: {e}"]
            return True, spec_data, messages
        else:
            messages.append(f"Attempt {attempt} validation failed: {errors}")
            if attempt >= max_attempts:
                return False, None, [f"ERR_SPEC_MAX_ATTEMPTS_EXHAUSTED: Max validation attempts ({max_attempts}) reached. Errors: {errors}"]
            return False, None, errors

    return False, None, ["ERR_SPEC_MAX_ATTEMPTS_EXHAUSTED"]


def is_production_file(filepath, config=None, repo_root=None):
    if config is None and repo_root is not None:
        try:
            config = load_project_config(repo_root, verify_docs=False)
        except ProjectContractError:
            config = None
    if config is not None:
        return contract_is_production_path(config, filepath)

    f = filepath.replace("\\", "/").lstrip("./")
    if f.startswith(("ai/", "scripts/", "docs/", "tests/", "templates/", "examples/")) or f in [
        "AGENTS.md", "CLAUDE.md", "GEMINI.md", "README.md", "AI_RULES.md", "PLATFORM.md", "LICENSE", "CONTRIBUTING.md"
    ]:
        return False
    if "/test/" in f or "/tests/" in f or "/src/test" in f or "/src/androidTest" in f:
        return False
    if f.startswith(("build/", "__pycache__/")) or "/build/" in f or "/__pycache__/" in f:
        return False
    return False


def strip_comments_and_strings(content):
    """
    Strips single-line comments (//...), multi-line comments (/*...*/),
    and string literals ("..." and \"\"\"...\"\"\") from Kotlin/Java source code.
    Handles nested block comments recursively so matching logic is not fooled.
    """
    prev = None
    while prev != content and '/*' in content:
        prev = content
        content = re.sub(r'/\*[^*]*\*+(?:[^/*][^*]*\*+)*/', '', content)
        content = re.sub(r'/\*.*?\*/', '', content, flags=re.DOTALL)
    content = re.sub(r'//.*$', '', content, flags=re.MULTILINE)
    content = re.sub(r'""".*?"""', '""', content, flags=re.DOTALL)
    content = re.sub(r'"([^"\\]|\\.)*"', '""', content)
    return content


def extract_mock_creations(code):
    """
    Extracts MockK global mock creation details from code:
    Returns list of dicts: {'type': 'static'|'object'|'constructor', 'target': str}
    Note: mockkClass(...) is excluded as it creates local instance mocks, not global state.
    """
    creations = []
    # Match mockkStatic(TargetA::class, TargetB::class) across multiline/nested calls
    static_matches = re.findall(r'mockkStatic\s*\(((?:[^()]+|\([^()]*\))*)\)', code, flags=re.DOTALL)
    for match in static_matches:
        for item in match.split(','):
            target = item.replace('::class', '').strip()
            if target:
                creations.append({'type': 'static', 'target': target})

    object_matches = re.findall(r'mockkObject\s*\(((?:[^()]+|\([^()]*\))*)\)', code, flags=re.DOTALL)
    for match in object_matches:
        for item in match.split(','):
            target = item.strip()
            if target:
                creations.append({'type': 'object', 'target': target})

    constructor_matches = re.findall(r'mockkConstructor\s*\(((?:[^()]+|\([^()]*\))*)\)', code, flags=re.DOTALL)
    for match in constructor_matches:
        for item in match.split(','):
            target = item.replace('::class', '').strip()
            if target:
                creations.append({'type': 'constructor', 'target': target})

    return creations


def extract_class_blocks(code):
    """
    Parses code to extract individual class declaration blocks:
    Returns list of dicts: {'name': str, 'body': str, 'extends': str}
    """
    class_regex = re.compile(
        r'class\s+([A-Za-z0-9_]+)(?:\s*<[^>]+>)?(?:\s*\([^)]*\))?\s*(?::\s*([^{]+))?\s*\{'
    )
    matches = list(class_regex.finditer(code))
    if not matches:
        return [{'name': 'File', 'body': code, 'extends': ''}]

    blocks = []
    for match in matches:
        class_name = match.group(1)
        extends_clause = (match.group(2) or '').strip()
        start_idx = match.end() - 1

        brace_depth = 0
        end_idx = start_idx
        for idx in range(start_idx, len(code)):
            char = code[idx]
            if char == '{':
                brace_depth += 1
            elif char == '}':
                brace_depth -= 1
                if brace_depth == 0:
                    end_idx = idx + 1
                    break

        class_body = code[start_idx:end_idx]
        blocks.append({
            'name': class_name,
            'body': class_body,
            'extends': extends_clause
        })

    return blocks


def resolve_superclass_cleanup(superclass_clause, repo_root):
    """
    Locates and verifies superclass source file in repo_root.
    Returns True if superclass exists in repo and contains valid @After/unmockkAll teardown.
    """
    if not repo_root or not superclass_clause:
        return False

    supertypes = set()
    for part in superclass_clause.split(','):
        clean_part = part.split('(')[0].split('<')[0].strip()
        if clean_part:
            supertypes.add(clean_part)

    if not supertypes:
        return False

    after_pattern = re.compile(
        r'@(After|AfterClass|AfterEach|AfterAll|org\.junit\.After|org\.junit\.AfterClass|org\.junit\.jupiter\.api\.AfterEach|org\.junit\.jupiter\.api\.AfterAll)\b'
    )

    try:
        root_str = str(repo_root)
        for root_dir, _, files in os.walk(root_str):
            for file in files:
                if file.endswith(".kt") or file.endswith(".java"):
                    stem = os.path.splitext(file)[0]
                    if stem in supertypes:
                        file_path = os.path.join(root_dir, file)
                        try:
                            content = Path(file_path).read_text(encoding="utf-8")
                            clean_super = strip_comments_and_strings(content)
                            if after_pattern.search(clean_super) and ("unmockkAll()" in clean_super or "unmockkStatic(" in clean_super or "unmockkObject(" in clean_super):
                                return True
                        except Exception:
                            pass
    except Exception:
        pass

    return False


def validate_mockk_cleanup_for_file(file_path, repo_root=None):
    """
    Validates that if a Kotlin/Java test class creates static/object/constructor mocks,
    it contains proper cleanup calls inside a recognized teardown method (@After, @AfterClass, @AfterEach, @AfterAll)
    or inherits verified cleanup from a BaseTest superclass in the workspace.
    """
    errors = []
    rel_path = str(file_path.relative_to(repo_root)).replace("\\", "/") if repo_root else str(file_path).replace("\\", "/")

    try:
        raw_content = file_path.read_text(encoding="utf-8")
    except Exception as e:
        return [f"Unable to read test file {rel_path}: {e}"]

    clean_code = strip_comments_and_strings(raw_content)

    class_blocks = extract_class_blocks(clean_code)
    after_pattern = re.compile(
        r'@(After|AfterClass|AfterEach|AfterAll|org\.junit\.After|org\.junit\.AfterClass|org\.junit\.jupiter\.api\.AfterEach|org\.junit\.jupiter\.api\.AfterAll)\b'
    )

    for block in class_blocks:
        class_name = block['name']
        class_body = block['body']
        extends_clause = block['extends']

        creations = extract_mock_creations(class_body)
        if not creations:
            continue

        mock_types = sorted(list(set(c['type'] for c in creations)))
        targets = [c['target'] for c in creations]

        # Extract @After teardown method bodies from class_body
        teardown_blocks = []
        lines = class_body.splitlines()
        in_after = False
        current_block = []
        brace_depth = 0

        for line in lines:
            if after_pattern.search(line):
                in_after = True
                current_block = [line]
                brace_depth = line.count("{") - line.count("}")
                continue

            if in_after:
                current_block.append(line)
                brace_depth += line.count("{") - line.count("}")
                if brace_depth <= 0 and ("fun " in "\n".join(current_block) or "void " in "\n".join(current_block)):
                    teardown_blocks.append("\n".join(current_block))
                    in_after = False

        teardown_text = "\n".join(teardown_blocks) if teardown_blocks else ""

        has_unmockk_all = "unmockkAll()" in teardown_text
        has_verified_inherited_cleanup = resolve_superclass_cleanup(extends_clause, repo_root)

        if not teardown_blocks and not has_verified_inherited_cleanup:
            errors.append(
                f"Test class '{class_name}' in '{rel_path}' creates global mocks ({', '.join(mock_types)} for {', '.join(targets[:2])}) "
                f"but lacks an @After/@AfterClass teardown method invoking unmockkAll() or matching unmockkStatic()/unmockkObject()."
            )
            continue

        if not has_unmockk_all and not has_verified_inherited_cleanup:
            has_valid_targeted_cleanup = True
            for c in creations:
                ctype = c['type']
                target = c['target'].replace('::class', '').strip()
                if ctype == 'static':
                    unmockk_static_matches = re.findall(r'unmockkStatic\s*\(((?:[^()]+|\([^()]*\))*)\)', teardown_text, flags=re.DOTALL)
                    match_found = any(target in m.replace('::class', '') for m in unmockk_static_matches)
                    if not match_found:
                        has_valid_targeted_cleanup = False
                        break
                elif ctype == 'object':
                    unmockk_object_matches = re.findall(r'unmockkObject\s*\(((?:[^()]+|\([^()]*\))*)\)', teardown_text, flags=re.DOTALL)
                    match_found = any(target in m for m in unmockk_object_matches)
                    if not match_found:
                        has_valid_targeted_cleanup = False
                        break
                elif ctype == 'constructor':
                    unmockk_ctor_matches = re.findall(r'unmockkConstructor\s*\(((?:[^()]+|\([^()]*\))*)\)', teardown_text, flags=re.DOTALL)
                    match_found = any(target in m.replace('::class', '') for m in unmockk_ctor_matches)
                    if not match_found:
                        has_valid_targeted_cleanup = False
                        break

            if not has_valid_targeted_cleanup:
                errors.append(
                    f"Test class '{class_name}' in '{rel_path}' creates global mocks ({', '.join(mock_types)} for {', '.join(targets[:2])}) "
                    f"in @Before/test methods, but its @After teardown method body does not call unmockkAll() or matching unmockkStatic()/unmockkObject()."
                )

    return errors


def parse_requirements_from_specification(spec_doc):
    """
    Parses requirement definitions and acceptance criteria from a structured specification dict.
    Returns (requirements_dict, errors_list).
    """
    requirements = {}
    errors = []
    if not isinstance(spec_doc, dict):
        return None, ["Specification must be a dictionary"]

    reqs = spec_doc.get("requirements", [])
    if not isinstance(reqs, list):
        return None, ["Specification 'requirements' must be an array"]

    seen_reqs = set()
    seen_acs = set()

    for req in reqs:
        if not isinstance(req, dict):
            continue
        r_id = req.get("requirement_id")
        if not r_id:
            continue
        if r_id in seen_reqs:
            errors.append(f"Duplicate requirement ID detected in specification: {r_id}")
        else:
            seen_reqs.add(r_id)
            requirements[r_id] = {"acceptance_criteria": []}

        acs = req.get("acceptance_criteria", [])
        if isinstance(acs, list):
            for ac in acs:
                if not isinstance(ac, dict):
                    continue
                ac_id = ac.get("ac_id")
                if not ac_id:
                    continue
                if ac_id in seen_acs:
                    errors.append(f"Duplicate acceptance criterion ID detected in specification: {ac_id}")
                else:
                    seen_acs.add(ac_id)
                    req_prefix = ac_id[:7]
                    if req_prefix not in requirements:
                        requirements[req_prefix] = {"acceptance_criteria": []}
                    if ac_id not in requirements[req_prefix]["acceptance_criteria"]:
                        requirements[req_prefix]["acceptance_criteria"].append(ac_id)

    return requirements, errors


def validate_specification_decomposition_coverage(spec_doc, subtask_req_refs_dict, telemetries_list, workflow_phase="decomposition"):
    """
    Validates requirement decomposition coverage across structured specification, subtask plans, and execution telemetry.
    Enforces WP-2 phase-based policy (warnings in decomposition/execution, hard failure in completion).
    Returns (is_valid, errors_list, warnings_list).
    """
    errors = []
    warnings = []

    requirements, parse_errors = parse_requirements_from_specification(spec_doc)
    if parse_errors:
        errors.extend(parse_errors)
    if requirements is None:
        return len(errors) == 0, errors, warnings

    assigned_reqs = set()
    for st_id, req_list in subtask_req_refs_dict.items():
        if not isinstance(req_list, list):
            errors.append(f"Subtask '{st_id}' requirement references must be a list")
            continue
        for r_id in req_list:
            if r_id not in requirements:
                errors.append(f"Subtask '{st_id}' references unknown requirement ID '{r_id}'")
            else:
                assigned_reqs.add(r_id)

    unassigned_reqs = set(requirements.keys()) - assigned_reqs
    if unassigned_reqs:
        msg = f"Requirements unassigned to any subtask: {sorted(unassigned_reqs)}"
        if workflow_phase in ("decomposition", "execution"):
            warnings.append(msg)
        elif workflow_phase == "completion":
            errors.append(msg)

    all_acs = {}
    for r_id, r_data in requirements.items():
        for ac_id in r_data.get("acceptance_criteria", []):
            all_acs[ac_id] = r_id

    verified_acs = set()
    for tel in telemetries_list:
        if not isinstance(tel, dict):
            continue
        runtime_obs = tel.get("runtime_observed", {})
        runtime_ok = runtime_obs.get("verification_passed") is True and (runtime_obs.get("exit_code") is None or runtime_obs.get("exit_code") == 0)

        ver_refs = tel.get("verification_refs", [])
        if isinstance(ver_refs, list):
            for v in ver_refs:
                if not isinstance(v, dict):
                    continue
                ac_id = v.get("acceptance_criterion_id")
                if ac_id not in all_acs:
                    errors.append(f"Verification reference references unknown acceptance criterion ID '{ac_id}'")
                    continue
                if v.get("result") == "failed":
                    errors.append(f"Acceptance criterion '{ac_id}' has failed test evidence ('{v.get('test_reference')}')")
                elif v.get("result") == "passed" and v.get("evidence_reference"):
                    if not runtime_ok:
                        errors.append(f"Acceptance criterion '{ac_id}' claims 'passed' verification reference, but backing telemetry execution failed or did not pass runtime verification")
                    else:
                        verified_acs.add(ac_id)

    if workflow_phase == "completion":
        for r_id, r_data in requirements.items():
            acs = r_data.get("acceptance_criteria", [])
            for ac_id in acs:
                if ac_id not in verified_acs:
                    errors.append(f"Requirement '{r_id}' acceptance criterion '{ac_id}' lacks successful verification evidence")

    return len(errors) == 0, errors, warnings


def parse_requirements_from_plan(plan_content):
    """
    Parses requirement definitions and acceptance criteria from a parent plan.
    Supports markdown sections or text containing REQ-NNN and REQ-NNN-AC-NNN.
    Returns (requirements_dict, errors_list).
    """
    requirements = {}
    errors = []

    req_matches = list(re.finditer(r'(REQ-\d{3})', plan_content))
    if not req_matches and "requirements:" not in plan_content.lower():
        return None, [] # Legacy plan without requirements

    seen_reqs = set()
    seen_acs = set()

    lines = plan_content.splitlines()
    for line in lines:
        line_s = line.strip()
        for req_m in re.finditer(r'(REQ-\d{3})', line_s):
            r_id = req_m.group(1)
            match_start = req_m.start()
            if "-AC-" in line_s[match_start:match_start+15]:
                continue
            if r_id in seen_reqs:
                errors.append(f"Duplicate requirement ID detected: {r_id}")
            else:
                seen_reqs.add(r_id)
                requirements[r_id] = {"acceptance_criteria": []}

        for ac_m in re.finditer(r'(REQ-\d{3}-AC-\d{3})', line_s):
            ac_id = ac_m.group(1)
            if ac_id in seen_acs:
                errors.append(f"Duplicate acceptance criterion ID detected: {ac_id}")
            else:
                seen_acs.add(ac_id)
                req_prefix = ac_id[:7]
                if req_prefix not in requirements:
                    requirements[req_prefix] = {"acceptance_criteria": []}
                if ac_id not in requirements[req_prefix]["acceptance_criteria"]:
                    requirements[req_prefix]["acceptance_criteria"].append(ac_id)

    return requirements, errors


def detect_untagged_requirements(plan_content):
    """
    Scans plan content for bullet points in requirement/constraint sections that lack REQ-NNN tags.
    Returns a list of warning strings.
    """
    warnings = []
    if not plan_content:
        return warnings

    lines = plan_content.splitlines()
    current_section = "General"
    in_code_block = False

    relevant_section_keywords = ("requirement", "constraint", "goal", "acceptance", "scope", "specification", "feature")
    requirement_verbs = ("must", "should", "shall", "will", "required", "ensure", "verify", "implement", "add", "update", "remove", "support", "prevent", "allow", "need", "can", "handle", "validate", "check", "provide", "configure", "preserve", "avoid", "do not")

    for idx, line in enumerate(lines, start=1):
        line_stripped = line.strip()
        if line_stripped.startswith("```"):
            in_code_block = not in_code_block
            continue
        if in_code_block:
            continue

        if line_stripped.startswith("#"):
            current_section = line_stripped.lstrip("#").strip()
            continue

        is_bullet = line_stripped.startswith("-") or line_stripped.startswith("*") or bool(re.match(r'^\d+\.\s+', line_stripped))
        if not is_bullet:
            continue

        bullet_text = re.sub(r'^(-\s*\*?\s*|\*\s+|\d+\.\s+)', '', line_stripped).strip()
        if not bullet_text or bullet_text.lower() in ("none", "tbd", "n/a", "-") or len(bullet_text) < 5:
            continue

        if re.search(r'REQ-\d{3}', line_stripped):
            continue

        sec_lower = current_section.lower()
        is_relevant_section = any(kw in sec_lower for kw in relevant_section_keywords)
        has_req_verbs = any(verb in bullet_text.lower() for verb in requirement_verbs)

        if is_relevant_section or has_req_verbs:
            warnings.append(f"Line {idx} in section '{current_section}': Untagged requirement bullet detected without REQ-NNN: '{line_stripped}'. Please add a REQ-NNN ID for requirement traceability.")

    return warnings


def validate_requirement_traceability(plan_content, subtask_req_refs_dict, telemetries_list, workflow_phase="decomposition"):
    """
    Validates requirement traceability across parent plan, subtask plans, and execution telemetry.
    Enforces phase-based unassigned requirement policy, uniqueness of IDs, reference validity,
    and verification evidence correctness.
    Returns (is_valid, errors_list, warnings_list).
    """
    errors = []
    warnings = []

    # Detect likely untagged requirement/constraint bullets (F-01 remediation)
    untagged_warnings = detect_untagged_requirements(plan_content)
    if untagged_warnings:
        warnings.extend(untagged_warnings)

    requirements, parse_errors = parse_requirements_from_plan(plan_content)
    if parse_errors:
        errors.extend(parse_errors)
    if requirements is None:
        return len(errors) == 0, errors, warnings

    assigned_reqs = set()
    for st_id, req_list in subtask_req_refs_dict.items():
        for r_id in req_list:
            if r_id not in requirements:
                errors.append(f"Subtask '{st_id}' references unknown requirement ID '{r_id}'")
            else:
                assigned_reqs.add(r_id)

    unassigned_reqs = set(requirements.keys()) - assigned_reqs
    if unassigned_reqs:
        msg = f"Requirements unassigned to any subtask: {sorted(unassigned_reqs)}"
        if workflow_phase in ("decomposition", "execution"):
            warnings.append(msg)
        elif workflow_phase == "completion":
            errors.append(msg)

    all_acs = {}
    for r_id, r_data in requirements.items():
        for ac_id in r_data.get("acceptance_criteria", []):
            all_acs[ac_id] = r_id

    verified_acs = set()
    for tel in telemetries_list:
        runtime_obs = tel.get("runtime_observed", {})
        runtime_ok = runtime_obs.get("verification_passed") is True and (runtime_obs.get("exit_code") is None or runtime_obs.get("exit_code") == 0)

        ver_refs = tel.get("verification_refs", [])
        for v in ver_refs:
            ac_id = v.get("acceptance_criterion_id")
            if ac_id not in all_acs:
                errors.append(f"Verification reference references unknown acceptance criterion ID '{ac_id}'")
                continue
            if v.get("result") == "failed":
                errors.append(f"Acceptance criterion '{ac_id}' has failed test evidence ('{v.get('test_reference')}')")
            elif v.get("result") == "passed" and v.get("evidence_reference"):
                if not runtime_ok:
                    errors.append(f"Acceptance criterion '{ac_id}' claims 'passed' verification reference, but backing telemetry execution failed or did not pass runtime verification")
                else:
                    verified_acs.add(ac_id)

    if workflow_phase == "completion":
        for r_id, r_data in requirements.items():
            acs = r_data.get("acceptance_criteria", [])
            for ac_id in acs:
                if ac_id not in verified_acs:
                    errors.append(f"Requirement '{r_id}' acceptance criterion '{ac_id}' lacks successful verification evidence")

    return len(errors) == 0, errors, warnings


def validate_project_paths(root_dir, config=None):
    """
    Validates ai/project/config.json against project-config.schema.json, verifies
    all configured documentation paths exist on disk, and verifies verification commands
    are configured without template placeholders. Fails closed on missing or invalid contract.
    """
    errors = []
    try:
        loaded = load_project_config(root_dir, verify_docs=True) if config is None else config
        if config is not None:
            # Also verify docs exist on disk when config object is injected directly
            load_project_config(root_dir, verify_docs=True)
        resolve_verification_commands(loaded)
    except ProjectContractError as err:
        errors.append(f"{err.code}: {err.message}")
        for d in err.details:
            errors.append(f"  {d}")
    return errors


def parse_markdown_headers(content):
    headers = []
    for line in content.splitlines():
        line_s = line.strip()
        if line_s.startswith("## "):
            headers.append(line_s[3:].strip())
    return headers


def validate_plan_file(plan_path, modified_prod_files):
    errors = []
    if not plan_path.exists():
        return [f"Task plan file missing: {plan_path}"]

    try:
        content = plan_path.read_text(encoding="utf-8")
    except Exception as e:
        return [f"Unable to read plan file: {e}"]

    headers = parse_markdown_headers(content)
    for req_header in REQUIRED_PLAN_HEADERS:
        if req_header not in headers:
            errors.append(f"plan.md missing required section header: '## {req_header}'")

    # Production Approval Gate
    if modified_prod_files:
        in_prod_section = False
        prod_lines = []

        in_approval_section = False
        approval_lines = []

        for line in content.splitlines():
            if line.startswith("## Production Changes"):
                in_prod_section = True
                in_approval_section = False
                continue
            elif line.startswith("## Approval Log"):
                in_approval_section = True
                in_prod_section = False
                continue
            elif line.startswith("## "):
                in_prod_section = False
                in_approval_section = False

            if in_prod_section:
                prod_lines.append(line)
            if in_approval_section:
                approval_lines.append(line)

        # 1. Require populated Production Changes table
        has_prod_entries = False
        for pl in prod_lines:
            if "|" in pl and not pl.startswith("| file") and not pl.startswith("| :---"):
                cell_content = pl.strip("| ").strip()
                if cell_content and not PLACEHOLDER_REGEX.match(cell_content):
                    has_prod_entries = True
                    break

        if not has_prod_entries:
            errors.append(f"Production files modified ({', '.join(modified_prod_files[:3])}...) but 'Production Changes' table in plan.md is empty or placeholder-only")

        # 2. Require explicit non-placeholder record in Approval Log
        has_valid_approval = False
        for al in approval_lines:
            al_s = al.strip("*-` ")
            if not al_s:
                continue
            if "Approved" in al_s or "approved" in al_s:
                if "Pending Approval" not in al_s and "Pending" not in al_s and not PLACEHOLDER_REGEX.match(al_s):
                    has_valid_approval = True
                    break

        if not has_valid_approval:
            errors.append("Production files modified but 'Approval Log' in plan.md lacks an explicit, non-placeholder approval record (e.g. 'Status: Approved')")

    return errors


def load_blocker_registry(repo_root=None):
    if repo_root is None:
        repo_root = get_git_root()
    else:
        repo_root = Path(repo_root)

    blockers_path = repo_root / "ai" / "project" / "test-blockers.md"
    if not blockers_path.exists():
        return None, f"Blocker registry file missing at {blockers_path}"

    try:
        content = blockers_path.read_text(encoding="utf-8")
    except Exception as e:
        return None, f"Unable to read blocker registry at {blockers_path}: {e}"

    blocker_statuses = {}
    in_active_section = False

    for line in content.splitlines():
        line_s = line.strip()
        if line_s.startswith("## Known Active Blockers"):
            in_active_section = True
            continue
        elif line_s.startswith("## Resolved Blockers") or line_s.startswith("## Environment Issues") or line_s.startswith("## Test Debt"):
            in_active_section = False
            continue

        if in_active_section and line_s.startswith("|"):
            parts = [p.strip() for p in line_s.split("|")]
            if len(parts) >= 8:
                id_cell = parts[1].strip("`* ")
                status_cell = parts[7].strip("`* ")
                m = re.search(r"\b(B-\d+)\b", id_cell)
                if m:
                    b_id = m.group(1)
                    blocker_statuses[b_id] = status_cell.upper()

    if not blocker_statuses:
        return None, f"Blocker registry at {blockers_path} is malformed or missing active blocker rows"

    return blocker_statuses, None


def validate_handoff_file(handoff_path, repo_root=None):
    errors = []
    if not handoff_path.exists():
        return [f"Session handoff file missing: {handoff_path}"]

    try:
        content = handoff_path.read_text(encoding="utf-8")
    except Exception as e:
        return [f"Unable to read handoff file: {e}"]

    headers = parse_markdown_headers(content)
    for req_header in REQUIRED_HANDOFF_HEADERS:
        if req_header not in headers:
            errors.append(f"handoff.md missing required section header: '## {req_header}'")

    non_empty_lines = [l.strip() for l in content.splitlines() if l.strip()]
    if not non_empty_lines:
        errors.append("Handoff file is empty")
        return errors

    status_line_found = False
    for line in reversed(non_empty_lines):
        line_clean = line.strip("*-` ")
        if line_clean.startswith("DONE:") or line_clean.startswith("DONE WITH KNOWN BLOCKERS:") or line_clean.startswith("NOT DONE:"):
            status_line_found = True
            m = DOD_STATUS_LINE_REGEX.match(line_clean)
            if not m:
                errors.append(f"Malformed DoD status line syntax in handoff: '{line_clean}'")
            else:
                if line_clean.startswith("DONE WITH KNOWN BLOCKERS:"):
                    prefix_part = m.group(1).strip()
                    raw_ids = prefix_part[len("DONE WITH KNOWN BLOCKERS:"):].strip()
                    if not raw_ids:
                        errors.append("DONE WITH KNOWN BLOCKERS declaration is empty; must specify at least one confirmed blocker ID (e.g. 'DONE WITH KNOWN BLOCKERS: B-008')")
                    else:
                        tokens = [t.strip("`* ") for t in re.split(r"[,;\s]+", raw_ids) if t.strip("`* ")]
                        if not tokens:
                            errors.append("DONE WITH KNOWN BLOCKERS declaration is empty; must specify at least one confirmed blocker ID (e.g. 'DONE WITH KNOWN BLOCKERS: B-008')")
                        else:
                            invalid_syntax_tokens = [t for t in tokens if not re.match(r"^B-\d+$", t)]
                            if invalid_syntax_tokens:
                                for inv_t in invalid_syntax_tokens:
                                    errors.append(f"Malformed blocker ID syntax '{inv_t}' in status line; must be formatted as 'B-XXX' (e.g. 'B-008')")
                            else:
                                blocker_registry, reg_err = load_blocker_registry(repo_root)
                                if reg_err:
                                    errors.append(reg_err)
                                else:
                                    for b_id in tokens:
                                        if b_id not in blocker_registry:
                                            errors.append(f"Unknown blocker ID '{b_id}' cited in handoff status line; not found in active registry ai/project/test-blockers.md")
                                        elif blocker_registry[b_id] != "CONFIRMED":
                                            errors.append(f"Blocker ID '{b_id}' cited in handoff status line has status '{blocker_registry[b_id]}'; only CONFIRMED blockers are permitted exceptions per ai/core/definition-of-done.md")
            break

    if not status_line_found:
        errors.append("Handoff missing required final DoD status line syntax (e.g. 'DONE: all tests pass (skipped: 0) | Production files changed: none')")

    return errors


def validate_proof_of_failure(plan_content, handoff_content="", config=None):
    errors = []
    combined = plan_content + "\n" + handoff_content

    # Strip out level 1/2/3 section header lines before checking body content
    # so mandatory section header "## Testing Plan & Proof-of-Failure Log" doesn't falsely classify feature plans as bugfixes
    stripped_lines = []
    for line in combined.splitlines():
        line_s = line.strip()
        if line_s.startswith("#"):
            header_title = line_s.lstrip("#").strip().lower()
            if header_title in ("testing plan & proof-of-failure log", "test status & proof-of-failure evidence"):
                continue
        stripped_lines.append(line_s)
    body_lower = "\n".join(stripped_lines).lower()

    # Determine if task is explicitly a bugfix, test creation, or test fix task
    is_test_task = False
    if "proof-of-failure" in body_lower or "failure trace" in body_lower:
        is_test_task = True
    elif re.search(r"\b(bugfix|bug|defect|regression|unit-test|unit test|test-suite|test suite|test-creation|fix-test|fix bug|fix test)\b", body_lower):
        is_test_task = True
    elif re.search(r"category:\s*(bugfix|fix|test)", body_lower) or re.search(r"flow:\s*(bugfix|test)", body_lower):
        is_test_task = True

    if not is_test_task:
        return errors

    active_comp_patterns = list(COMPILATION_ENV_ERROR_PATTERNS)
    if config is not None and config.validation_adapters.compilation_error_detection.enabled:
        for pat in config.validation_adapters.compilation_error_detection.error_patterns:
            if pat not in active_comp_patterns:
                active_comp_patterns.append(pat)

    combined = plan_content + "\n" + handoff_content
    in_pof_section = False
    pof_lines = []

    for line in combined.splitlines():
        if "Proof-of-Failure" in line:
            in_pof_section = True
            continue
        elif line.startswith("## ") or line.startswith("### Risks"):
            in_pof_section = False

        if in_pof_section:
            pof_lines.append(line)

    has_trace_evidence = False
    has_compilation_err = False

    for line in pof_lines:
        line_s = line.strip()
        if not line_s or line_s.startswith("| Test") or line_s.startswith("| :---"):
            continue

        if any(comp_err.lower() in line_s.lower() for comp_err in active_comp_patterns):
            has_compilation_err = True

        if "|" in line_s:
            cells = [c.strip() for c in line_s.split("|") if c.strip()]
            for cell in cells:
                if ("AssertionError" in cell or "Exception" in cell or "Error" in cell or "FAILED" in cell or "expected" in cell) and not PLACEHOLDER_REGEX.match(cell):
                    if not any(comp_err.lower() in cell.lower() for comp_err in active_comp_patterns):
                        has_trace_evidence = True
                        break

    if has_compilation_err and not has_trace_evidence:
        errors.append("Proof-of-Failure evidence log cites compilation/environment error instead of a behavioral failure trace")

    if not has_trace_evidence and is_test_task:
        errors.append("Test/bugfix task plan lacks actionable initial proof-of-failure failure trace evidence")

    return errors


def parse_subtask_plan_metadata(subtask_plan_path):
    """
    Parses metadata from a subtask plan file:
    Returns dict with keys: 'category', 'depends_on', 'allowed_files', 'workspace_isolation'
    """
    metadata = {
        "category": "",
        "depends_on": [],
        "allowed_files": [],
        "workspace_isolation": ""
    }
    if not subtask_plan_path.exists():
        return metadata

    try:
        content = subtask_plan_path.read_text(encoding="utf-8")
    except Exception:
        return metadata

    current_header = ""
    for line in content.splitlines():
        line_s = line.strip()
        if line_s.startswith("## ") or line_s.startswith("### "):
            current_header = line_s.lstrip("#").strip().lower()
            continue

        if not line_s:
            continue

        if "category" in current_header:
            if not metadata["category"] and not PLACEHOLDER_REGEX.match(line_s):
                cleaned = line_s.strip("*-`| ")
                if cleaned:
                    metadata["category"] = cleaned

        elif "depends on" in current_header or "prerequisites" in current_header:
            cleaned = line_s.strip("*-`| ")
            if cleaned and not PLACEHOLDER_REGEX.match(cleaned):
                cleaned_val = cleaned.split(":")[-1].strip() if ":" in cleaned else cleaned
                if cleaned_val.lower() not in ["none", "n/a", "no dependencies", "nil"]:
                    tokens = [t.strip("`* ") for t in cleaned_val.split(",") if t.strip("`* ")]
                    for token in tokens:
                        m = re.search(r"\b([A-Za-z0-9_-]+)\b", token)
                        if m:
                            tok_id = m.group(1)
                            if tok_id.lower() not in ["none", "n/a", "no", "nil"] and tok_id not in metadata["depends_on"]:
                                metadata["depends_on"].append(tok_id)

        elif "allowed files" in current_header:
            cleaned = line_s.strip("*-`| ")
            if cleaned and not cleaned.startswith("file") and not cleaned.startswith(":---") and not PLACEHOLDER_REGEX.match(cleaned):
                parts = [p.strip("`* ") for p in cleaned.split("|") if p.strip("`* ")]
                for candidate in parts:
                    cand_clean = candidate.split()[0] if candidate.split() else candidate
                    cand_clean = cand_clean.replace("\\", "/").strip("`*\"' ,")
                    if ("/" in cand_clean or "." in cand_clean):
                        norm_path = os.path.normpath(cand_clean).replace("\\", "/")
                        if norm_path not in metadata["allowed_files"]:
                            metadata["allowed_files"].append(norm_path)

        elif "workspace isolation" in current_header:
            if not metadata["workspace_isolation"] and not PLACEHOLDER_REGEX.match(line_s):
                cleaned = line_s.strip("*-`| ")
                if cleaned:
                    metadata["workspace_isolation"] = cleaned

    return metadata


def validate_subtask_plan_file(subtask_plan_path, repo_root=None):
    """
    Validates a subtask plan file:
    1. Checks placement: must reside in ai/work/<branch-slug>/subtasks/<subtask-id>/plan.md
       (not directly under subtasks/plan.md).
    2. Checks non-emptiness.
    3. Checks required section headers specified in ai/core/plan-approval.md:
       - Goal
       - Category
       - Depends On
       - Allowed Files
       - Forbidden Files
       - Workspace Isolation Strategy
       - Verification Commands
    4. Checks that required sections contain non-placeholder content.
    """
    errors = []
    rel_path_str = str(subtask_plan_path.relative_to(repo_root)).replace("\\", "/") if repo_root else str(subtask_plan_path).replace("\\", "/")

    # Check directory placement syntax
    parts = rel_path_str.split("/")
    if "subtasks" in parts:
        idx = parts.index("subtasks")
        # Misplaced if directly under subtasks/ (e.g., ai/work/<branch-slug>/subtasks/plan.md)
        if idx == len(parts) - 2:
            return [f"Invalid subtask plan directory placement: '{rel_path_str}' — subtask plan must reside in ai/work/<branch-slug>/subtasks/<subtask-id>/plan.md, not directly under subtasks/"]

    if not subtask_plan_path.exists():
        return [f"Subtask plan file missing: {rel_path_str}"]

    try:
        content = subtask_plan_path.read_text(encoding="utf-8")
    except Exception as e:
        return [f"Unable to read subtask plan file at {rel_path_str}: {e}"]

    if not content.strip():
        return [f"Subtask plan file is empty at {rel_path_str}"]

    headers = parse_markdown_headers(content)
    for line in content.splitlines():
        line_s = line.strip()
        if line_s.startswith("### "):
            headers.append(line_s[4:].strip())

    headers_lower = [h.lower() for h in headers]

    for req_header in REQUIRED_SUBTASK_PLAN_HEADERS:
        req_lower = req_header.lower()
        found = any(req_lower in h for h in headers_lower)
        if not found:
            errors.append(f"Subtask plan '{rel_path_str}' missing required section header: '## {req_header}'")

    # Check non-empty content in required sections
    for req_header in REQUIRED_SUBTASK_PLAN_HEADERS:
        req_lower = req_header.lower()
        in_section = False
        section_lines = []
        for line in content.splitlines():
            line_s = line.strip()
            if line_s.startswith("## ") or line_s.startswith("### "):
                header_title = line_s.lstrip("#").strip().lower()
                if req_lower in header_title:
                    in_section = True
                    continue
                elif in_section:
                    break
            if in_section:
                section_lines.append(line_s)

        non_empty = []
        for l in section_lines:
            if not l:
                continue
            cleaned_l = l.strip("*-` ")
            if req_lower in ["depends on", "forbidden files"] and cleaned_l.lower() in ["none", "n/a", "no dependencies", "no restrictions", "nil", "none (wave 1)", "none (phase 1)"]:
                non_empty.append(cleaned_l)
            elif not PLACEHOLDER_REGEX.match(l):
                non_empty.append(l)

        if in_section and not non_empty:
            errors.append(f"Subtask plan '{rel_path_str}' section '## {req_header}' is empty or placeholder-only")

    return errors


def validate_subtask_dependencies(subtasks_dir, repo_root=None):
    """
    Validates DAG dependency graph across active subtasks:
    1. Detects duplicate task identities or plan identities.
    2. Every 'Depends On' reference must exist as a subtask directory in subtasks_dir.
    3. No subtask can depend on itself.
    4. Graph must be acyclic (detects cycles of any length using DFS).
    Returns list of validation error messages.
    """
    errors = []
    if not subtasks_dir.exists():
        return errors

    subtask_ids = set()
    subtask_plans = {}

    for st_folder in subtasks_dir.iterdir():
        if st_folder.is_dir() and not st_folder.name.startswith("."):
            st_id = st_folder.name
            st_plan = st_folder / "plan.md"
            if st_plan.exists():
                if st_id in subtask_ids:
                    errors.append(f"Duplicate subtask plan identity found for '{st_id}'")
                subtask_ids.add(st_id)
                subtask_plans[st_id] = st_plan

    if not subtask_plans:
        return errors

    graph = {st_id: [] for st_id in subtask_ids}

    for st_id, st_plan in subtask_plans.items():
        meta = parse_subtask_plan_metadata(st_plan)
        deps = meta["depends_on"]

        for dep_id in deps:
            if dep_id == st_id:
                errors.append(f"Subtask '{st_id}' cannot depend on itself")
                continue

            if dep_id not in subtask_ids:
                errors.append(f"Subtask '{st_id}' references non-existent dependency '{dep_id}'")
                continue

            graph[st_id].append(dep_id)

    # Cycle detection using DFS with 3-color marking
    color = {st_id: 0 for st_id in subtask_ids}  # 0: unvisited, 1: visiting, 2: visited
    path = []
    cycle_found = None

    def dfs(node):
        nonlocal cycle_found
        color[node] = 1
        path.append(node)

        for neighbor in graph.get(node, []):
            if neighbor in color:
                if color[neighbor] == 1:
                    idx = path.index(neighbor)
                    cycle_found = path[idx:] + [neighbor]
                    return True
                elif color[neighbor] == 0:
                    if dfs(neighbor):
                        return True

        path.pop()
        color[node] = 2
        return False

    for st_id in sorted(subtask_ids):
        if color[st_id] == 0:
            if dfs(st_id):
                break

    if cycle_found:
        cycle_str = " -> ".join(cycle_found)
        errors.append(f"Dependency cycle detected in subtasks: {cycle_str}")

    return errors


def is_path_overlapping(path1, path2):
    """
    Checks if path1 and path2 overlap with path boundary sensitivity.
    e.g., 'src/feature' and 'src/feature-other' do NOT overlap.
    'src/feature' and 'src/feature/Service.py' DO overlap.
    """
    norm1 = os.path.normpath(path1).replace("\\", "/")
    norm2 = os.path.normpath(path2).replace("\\", "/")

    if norm1 == norm2:
        return True

    if norm2.startswith(norm1 + "/"):
        return True
    if norm1.startswith(norm2 + "/"):
        return True

    return False


def validate_subtask_ownership_conflicts(subtasks_dir, repo_root=None):
    """
    Audits active subtask plans for pre-execution file ownership conflict warnings.
    Extracts normalized paths listed under 'Allowed Files' across active subtasks.
    Emits advisory warnings if multiple active subtasks claim overlapping paths without
    an explicitly documented sequential ownership transfer.

    Note: Ownership conflict detection is strictly advisory and does not claim to enforce
    file permissions or prove actual runtime write conflicts.
    """
    advisories = []
    if not subtasks_dir.exists():
        return advisories

    file_claims = []  # list of tuples: (subtask_id, norm_path, line, full_content)

    for st_folder in subtasks_dir.iterdir():
        if st_folder.is_dir() and not st_folder.name.startswith("."):
            st_id = st_folder.name
            st_plan = st_folder / "plan.md"
            if not st_plan.exists():
                continue

            meta = parse_subtask_plan_metadata(st_plan)
            try:
                content = st_plan.read_text(encoding="utf-8")
            except Exception:
                content = ""

            for norm_path in meta["allowed_files"]:
                file_claims.append((st_id, norm_path, content))

    seen_pairs = set()
    for i in range(len(file_claims)):
        for j in range(i + 1, len(file_claims)):
            st1, p1, c1 = file_claims[i]
            st2, p2, c2 = file_claims[j]

            if st1 == st2:
                continue

            if is_path_overlapping(p1, p2):
                pair_key = tuple(sorted([st1, st2])) + (tuple(sorted([p1, p2])),)
                if pair_key in seen_pairs:
                    continue
                seen_pairs.add(pair_key)

                is_sequential = ("sequential" in c1.lower() or "transfer" in c1.lower() or "phase" in c1.lower() or
                                 "sequential" in c2.lower() or "transfer" in c2.lower() or "phase" in c2.lower())
                if is_sequential:
                    advisories.append(f"Advisory File Ownership Notice: Path overlap ('{p1}' vs '{p2}') across subtasks ({st1}, {st2}) has documented sequential transfer.")
                else:
                    advisories.append(f"Advisory File Ownership Conflict Warning: Path overlap ('{p1}' vs '{p2}') is claimed under Allowed Files by concurrent subtasks ({st1}, {st2}). Ensure Git worktrees or sequential execution are used.")

    return advisories


def derive_execution_waves(graph):
    """
    Derives execution waves deterministically from a subtask dependency DAG.
    graph: dict mapping subtask_id -> list of prerequisite subtask_ids.
    Returns list of waves (each wave is a sorted list of subtask IDs eligible to execute).
    """
    in_degree = {node: len(prereqs) for node, prereqs in graph.items()}
    dependents = {node: [] for node in graph}

    for node, prereqs in graph.items():
        for prereq in prereqs:
            if prereq in dependents:
                dependents[prereq].append(node)

    waves = []
    completed = set()

    while True:
        current_wave = sorted([node for node, deg in in_degree.items() if deg == 0 and node not in completed])
        if not current_wave:
            break
        waves.append(current_wave)
        completed.update(current_wave)

        for completed_node in current_wave:
            for dep in dependents.get(completed_node, []):
                in_degree[dep] -= 1

    return waves


def _parse_iso_utc(ts_str):
    if not ts_str:
        return None
    try:
        s = ts_str.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)
    except Exception:
        return None


DEFAULT_RETENTION_THRESHOLDS_DAYS = {
    "RETAIN_ACTIVE_DAYS": 89,          # 0-89 days: retain active
    "ARCHIVAL_REVIEW_DAYS": 179,      # 90-179 days: eligible for archival review
    "CLEANUP_REVIEW_DAYS": 180         # 180+ days: eligible for cleanup review
}


def evaluate_artifact_retention_age(completion_utc_str, is_terminal_completed=True, is_blocked_or_active=False, thresholds=None):
    """
    Evaluates age-based artifact retention eligibility:
    - Age calculated from verified work-package completion date (ISO UTC), NOT branch creation date.
    - Active, blocked, or unresolved work packages are ALWAYS protected ('RETAIN_ACTIVE').
    - 0-89 days: 'RETAIN_ACTIVE'
    - 90-179 days: 'ARCHIVAL_REVIEW_ELIGIBLE'
    - 180+ days: 'CLEANUP_REVIEW_ELIGIBLE'
    Returns (status_category, age_days, reason_msg).
    """
    cfg = thresholds or DEFAULT_RETENTION_THRESHOLDS_DAYS
    if is_blocked_or_active or not is_terminal_completed:
        return "RETAIN_ACTIVE", 0, "Protected: Work package is active, blocked, or unresolved"

    if not completion_utc_str:
        return "RETAIN_ACTIVE", 0, "Protected: Completion date timestamp unavailable"

    try:
        completion_dt = _parse_iso_utc(completion_utc_str)
        if not completion_dt:
            return "RETAIN_ACTIVE", 0, "Protected: Invalid completion timestamp format"

        now_dt = datetime.datetime.now(datetime.timezone.utc)
        age_days = (now_dt - completion_dt).days

        if age_days < 0:
            age_days = 0

        if age_days <= cfg.get("RETAIN_ACTIVE_DAYS", 89):
            return "RETAIN_ACTIVE", age_days, f"Retain: Age ({age_days}d) within active retention window (0-{cfg.get('RETAIN_ACTIVE_DAYS', 89)}d)"
        elif age_days <= cfg.get("ARCHIVAL_REVIEW_DAYS", 179):
            return "ARCHIVAL_REVIEW_ELIGIBLE", age_days, f"Archival Review Eligible: Age ({age_days}d) within archival review window (90-{cfg.get('ARCHIVAL_REVIEW_DAYS', 179)}d)"
        else:
            return "CLEANUP_REVIEW_ELIGIBLE", age_days, f"Cleanup Review Eligible: Age ({age_days}d) exceeds cleanup review threshold ({cfg.get('CLEANUP_REVIEW_DAYS', 180)}+ d)"
    except Exception as e:
        return "RETAIN_ACTIVE", 0, f"Protected: Error calculating retention age: {e}"


def validate_manifest_retention_rules(manifest_path, repo_root):
    """
    Validates manifest artifact retention invariants:
    Check A - Manifest Path Resolution: Ensures all registered artifact paths resolve within repo/workspace boundary and exist on disk.
    Check B - Scratch Registration Guard: Flags TEMPORARY or scratch files (spec_draft.json, .local/, .artifacts/) registered as ACTIVE deliverables.
    Check C - Artifact ID Uniqueness: Rejects duplicate artifact_id entries in manifest.
    Returns (is_valid_bool, list_of_error_strings).
    """
    manifest_path = Path(manifest_path).resolve()
    repo_root = Path(repo_root).resolve()

    if not manifest_path.exists():
        return False, [f"ERR_MANIFEST_MISSING: Manifest file does not exist at '{manifest_path}'"]

    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as e:
        return False, [f"ERR_MANIFEST_MALFORMED: Cannot parse manifest JSON: {e}"]

    artifacts = data.get("artifacts", [])
    errors = []
    seen_ids = set()

    for item in artifacts:
        art_id = item.get("artifact_id", "")
        rel_path = item.get("relative_path", "")
        classification = item.get("classification", "")
        art_type = item.get("artifact_type", "")

        # Check C: Duplicate Artifact ID
        if art_id:
            if art_id in seen_ids:
                errors.append(f"ERR_MANIFEST_DUPLICATE_ID: Duplicate artifact_id '{art_id}' found in manifest for path '{rel_path}'")
            else:
                seen_ids.add(art_id)

        # Check A: Path Resolution & Boundary Check
        if rel_path:
            full_path = (repo_root / rel_path).resolve()
            try:
                full_path.relative_to(repo_root)
            except ValueError:
                errors.append(f"ERR_MANIFEST_PATH_TRAVERSAL: Registered path '{rel_path}' resolves outside repository boundary")
                continue

            if not full_path.exists():
                errors.append(f"ERR_MANIFEST_DANGLING_REFERENCE: Registered artifact path '{rel_path}' does not exist on disk")

        # Check B: Scratch Registration Guard
        is_scratch_path = ("spec_draft.json" in rel_path or ".local" in rel_path or ".artifacts" in rel_path)
        is_scratch_type = (art_type == "TEMPORARY_SCRATCH" or classification == "TEMPORARY")
        if (is_scratch_path or is_scratch_type) and classification == "ACTIVE":
            errors.append(f"ERR_MANIFEST_SCRATCH_REGISTRATION: Temporary scratch file '{rel_path}' cannot be registered as an ACTIVE deliverable")

    return (len(errors) == 0), errors


def _get_retention_thresholds(root_path):
    """Loads RetentionConfig thresholds safely with backward-compatible defaults."""
    ret_cfg = RetentionConfig()
    cfg_path = Path(root_path) / DEFAULT_CONFIG_REL_PATH
    if cfg_path.exists():
        try:
            project_cfg = load_project_config(root_path)
            ret_cfg = project_cfg.cleanup.retention
        except ProjectContractError:
            ret_cfg = RetentionConfig()
    cleanup_days = max(1, int(ret_cfg.retention_max_age_days))
    archival_days = max(0, cleanup_days - 1)
    retain_days = min(89, max(0, archival_days // 2))
    return {
        "RETAIN_ACTIVE_DAYS": retain_days,
        "ARCHIVAL_REVIEW_DAYS": archival_days,
        "CLEANUP_REVIEW_DAYS": cleanup_days,
    }


def _probe_lock_unheld_for_validation(lock_path):
    if not lock_path.exists():
        return True
    fd = None
    try:
        fd = os.open(str(lock_path), os.O_RDWR)
        if HAS_FCNTL:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        elif HAS_MSVCRT:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        return True
    except (IOError, OSError, PermissionError):
        return False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass


def _inspect_workspace_retention_state(work_item, archive_dir=None, has_uncommitted=False):
    """
    Inspects workspace scheduler states, locks, execution report, manifest, and archive
    closure metadata to derive inputs for evaluate_artifact_retention_age().
    Fails closed (treats workspace as active/protected) on any corrupt or uncertain state.
    Returns (completion_utc_str, is_terminal_completed, is_blocked_or_active).
    """
    if has_uncommitted:
        return None, False, True

    for lock_path in work_item.glob("*.lock"):
        if not _probe_lock_unheld_for_validation(lock_path):
            return None, False, True

    candidate_timestamps = []
    saw_terminal_metadata = False

    state_files = []
    legacy_state = work_item / ".scheduler_state.json"
    if legacy_state.is_file():
        state_files.append(legacy_state)
    state_files.extend(sorted(work_item.glob("scheduler_run_*.json"), key=lambda p: p.name))

    safe_terminal_states = {"SUCCEEDED", "VERIFIED_INTEGRATED", "CANCELLED"}
    protected_integration_states = {"INTEGRATION_IN_PROGRESS", "NEEDS_REVIEW"}
    protected_verif_states = {
        "VERIFICATION_IN_PROGRESS",
        "VERIFICATION_FAILED",
        "VERIFICATION_TIMEOUT",
        "VERIFICATION_ERROR",
    }
    protected_cleanup_states = {"CLEANUP_PENDING", "CLEANUP_IN_PROGRESS", "CLEANUP_NEEDS_REVIEW"}

    for st_file in state_files:
        try:
            st_data = json.loads(st_file.read_text(encoding="utf-8"))
        except Exception:
            return None, False, True
        if not isinstance(st_data, dict):
            return None, False, True
        if st_data.get("compaction_in_progress") is True:
            return None, False, True
        if st_data.get("scheduler_status") != "COMPLETED":
            return None, False, True
        t_states = st_data.get("task_states")
        if not isinstance(t_states, dict):
            return None, False, True
        for t_info in t_states.values():
            if not isinstance(t_info, dict):
                return None, False, True
            if t_info.get("internal_state") not in safe_terminal_states:
                return None, False, True
            if t_info.get("integration_status") in protected_integration_states:
                return None, False, True
            if t_info.get("post_integration_verification_status") in protected_verif_states:
                return None, False, True
            if t_info.get("cleanup_status") in protected_cleanup_states:
                return None, False, True
            if t_info.get("branch_retirement_status") == "RETAINED_NEEDS_REVIEW":
                return None, False, True
            if t_info.get("worktree_path") and t_info.get("cleanup_status") not in ("CLEANUP_COMPLETED", "NOT_REQUIRED"):
                return None, False, True
            for ts_key in (
                "cleanup_completed_utc",
                "post_integration_verification_completed_utc",
                "integration_completed_utc",
                "end_timestamp_utc",
            ):
                parsed = _parse_iso_utc(t_info.get(ts_key))
                if parsed is not None:
                    candidate_timestamps.append(parsed)
        for st_ts_key in ("completed_at", "last_updated_utc"):
            parsed = _parse_iso_utc(st_data.get(st_ts_key))
            if parsed is not None:
                candidate_timestamps.append(parsed)
        saw_terminal_metadata = True

    exec_report = work_item / "execution_report.json"
    if exec_report.is_file():
        try:
            rep_data = json.loads(exec_report.read_text(encoding="utf-8"))
        except Exception:
            return None, False, True
        if not isinstance(rep_data, dict):
            return None, False, True
        comp_status = rep_data.get("completion_status")
        if isinstance(comp_status, dict) and comp_status.get("completed") is False:
            return None, False, True
        if rep_data.get("final_verdict") and rep_data.get("final_verdict") != "PASS_OPERATIONAL_WORKFLOW":
            return None, False, True
        for rep_ts_key in ("completed_at", "generated_at"):
            parsed = _parse_iso_utc(rep_data.get(rep_ts_key))
            if parsed is not None:
                candidate_timestamps.append(parsed)
        if isinstance(comp_status, dict) and comp_status.get("completed") is True:
            saw_terminal_metadata = True

    manifest_file = work_item / "manifest.json"
    if manifest_file.is_file():
        try:
            m_data = json.loads(manifest_file.read_text(encoding="utf-8"))
        except Exception:
            return None, False, True
        if not isinstance(m_data, dict):
            return None, False, True
        for art in m_data.get("artifacts", []):
            if isinstance(art, dict) and art.get("lifecycle_status") in ("BLOCKED", "NEEDS_REVIEW"):
                return None, False, True
        parsed_m = _parse_iso_utc(m_data.get("completed_at"))
        if parsed_m is not None:
            candidate_timestamps.append(parsed_m)

    if archive_dir is not None and archive_dir.is_dir():
        closure_file = archive_dir / f"{work_item.name}.json"
        if closure_file.is_file():
            try:
                c_data = json.loads(closure_file.read_text(encoding="utf-8"))
                if not isinstance(c_data, dict):
                    return None, False, True
                if c_data.get("pinned") or c_data.get("protected") or c_data.get("recovery_relevant"):
                    return None, False, True
                parsed_c = _parse_iso_utc(c_data.get("archived_at"))
                if parsed_c is not None:
                    candidate_timestamps.append(parsed_c)
                    saw_terminal_metadata = True
            except Exception:
                return None, False, True

    if saw_terminal_metadata and candidate_timestamps:
        return max(candidate_timestamps).isoformat(), True, False

    return None, False, False


def _audit_archive_directory_retention(archive_dir, thresholds, advisories):
    """
    Evaluates retention age advisories for archived closure/bundle artifacts under
    ai/work/archive/ without falsely treating 'archive' as an inactive branch folder.
    """
    index_branches = {}
    index_file = archive_dir / "index.json"
    if index_file.is_file():
        try:
            idx_data = json.loads(index_file.read_text(encoding="utf-8"))
            if not isinstance(idx_data, dict) or not isinstance(idx_data.get("archived_branches", {}), dict):
                advisories.append("Archive ai/work/archive/index.json: REVIEW REQUIRED (Malformed archive index structure)")
                return
            index_branches = idx_data.get("archived_branches", {})
        except Exception as e:
            advisories.append(f"Archive ai/work/archive/index.json: REVIEW REQUIRED (Corrupt archive index JSON: {e})")
            return

    slugs = set()
    for p in sorted(archive_dir.iterdir(), key=lambda x: x.name):
        if not p.is_file() or p.suffix != ".json" or p.name == "index.json":
            continue
        if p.name.endswith("_bundle.json"):
            slugs.add(p.name[:-len("_bundle.json")])
        else:
            slugs.add(p.name[:-len(".json")])

    for slug in sorted(slugs):
        closure_p = archive_dir / f"{slug}.json"
        bundle_p = archive_dir / f"{slug}_bundle.json"
        idx_entry = index_branches.get(slug) if isinstance(index_branches.get(slug), dict) else None

        protected = False
        ts_candidates = []
        for meta_p, ts_key in ((closure_p, "archived_at"), (bundle_p, "created_at")):
            if not meta_p.is_file():
                continue
            try:
                m_obj = json.loads(meta_p.read_text(encoding="utf-8"))
                if not isinstance(m_obj, dict) or m_obj.get("branch_slug") != slug:
                    protected = True
                    break
                if m_obj.get("pinned") or m_obj.get("protected") or m_obj.get("recovery_relevant"):
                    protected = True
                    break
                parsed_ts = _parse_iso_utc(m_obj.get(ts_key))
                if parsed_ts is not None:
                    ts_candidates.append(parsed_ts)
            except Exception:
                protected = True
                break

        if not protected and idx_entry is not None:
            if idx_entry.get("pinned") or idx_entry.get("protected") or idx_entry.get("recovery_relevant"):
                protected = True
            else:
                parsed_idx_ts = _parse_iso_utc(idx_entry.get("archived_at"))
                if parsed_idx_ts is not None:
                    ts_candidates.append(parsed_idx_ts)

        ts_str = max(ts_candidates).isoformat() if (not protected and ts_candidates) else None
        is_completed = (not protected) and (ts_str is not None)
        status_cat, _, reason_msg = evaluate_artifact_retention_age(
            ts_str,
            is_terminal_completed=is_completed,
            is_blocked_or_active=protected,
            thresholds=thresholds,
        )
        if status_cat in ("ARCHIVAL_REVIEW_ELIGIBLE", "CLEANUP_REVIEW_ELIGIBLE"):
            advisories.append(f"Archive ai/work/archive/{slug} Retention ({status_cat}): {reason_msg}")


def validate_work_directory_structure(root_dir):
    """
    Validates structural rules for ai/work/ directory:
    1. Unscoped plan files (ai/work/plan.md) are reported as structural errors.
    2. Work folders are audited against active git branches (local & remote) and
       evaluated against artifact retention age policies.
       Advisory cleanup candidates, retention review eligibilities, and folders
       requiring review are reported.
    """
    errors = []
    advisories = []
    root_path = Path(root_dir)
    work_base = root_path / "ai" / "work"

    if not work_base.exists():
        return errors, advisories

    retention_thresholds = _get_retention_thresholds(root_path)
    archive_dir = work_base / "archive"

    # 1. Unscoped plan detection
    unscoped_plan = work_base / "plan.md"
    if unscoped_plan.exists():
        errors.append(f"Forbidden unscoped plan file found at {unscoped_plan.relative_to(root_path)} — plan must reside in ai/work/<branch-slug>/plan.md")

    # 2. Gather active git branches (local and remote) safely
    try:
        res_local = _run_git(["git", "branch", "--format=%(refname:short)"], cwd=root_dir, capture_output=True, text=True)
        local_branches = set(res_local.stdout.splitlines()) if res_local.returncode == 0 else set()

        res_remote = _run_git(["git", "branch", "-r", "--format=%(refname:short)"], cwd=root_dir, capture_output=True, text=True)
        remote_branches = set(b.split("/")[-1] for b in res_remote.stdout.splitlines()) if res_remote.returncode == 0 else set()

        all_branches = local_branches.union(remote_branches)

        recognized_slugs = set()
        for b in all_branches:
            if not b:
                continue
            recognized_slugs.add(b.replace("/", "-"))
            recognized_slugs.add(b.replace("/", "_"))

        has_git_branch_info = len(all_branches) > 0
    except Exception:
        has_git_branch_info = False
        recognized_slugs = set()

    # 3. Check for staged/unstaged uncommitted changes across ai/work/
    changed_work_files = set()
    try:
        res_status = _run_git(["git", "status", "--porcelain", "ai/work/"], cwd=root_dir, capture_output=True, text=True)
        if res_status.returncode == 0:
            for line in res_status.stdout.splitlines():
                if len(line) >= 4:
                    filepath = line[3:].strip()
                    if "->" in filepath:
                        filepath = filepath.split("->")[-1].strip()
                    changed_work_files.add(filepath.replace("\\", "/"))
    except Exception:
        pass

    # Audit folders under ai/work/
    for item in sorted(work_base.iterdir(), key=lambda p: p.name):
        if item.is_dir() and not item.name.startswith("."):
            folder_slug = item.name
            if folder_slug == "archive":
                _audit_archive_directory_retention(item, retention_thresholds, advisories)
                continue

            # Check for workspace manifest validation
            manifest_file = item / "manifest.json"
            if manifest_file.exists():
                m_ok, m_errs = validate_manifest_retention_rules(manifest_file, root_path)
                if not m_ok:
                    for err_msg in m_errs:
                        advisories.append(f"Folder ai/work/{folder_slug} Manifest Notice: {err_msg}")

            folder_rel_path = f"ai/work/{folder_slug}"
            has_uncommitted = any(f.startswith(folder_rel_path) for f in changed_work_files)

            completion_utc_str, is_terminal_completed, is_blocked_or_active = _inspect_workspace_retention_state(
                item,
                archive_dir=archive_dir,
                has_uncommitted=has_uncommitted,
            )
            ret_status, _, ret_reason = evaluate_artifact_retention_age(
                completion_utc_str,
                is_terminal_completed=is_terminal_completed,
                is_blocked_or_active=is_blocked_or_active,
                thresholds=retention_thresholds,
            )
            if ret_status in ("ARCHIVAL_REVIEW_ELIGIBLE", "CLEANUP_REVIEW_ELIGIBLE"):
                advisories.append(f"Folder {folder_rel_path} Retention ({ret_status}): {ret_reason}")

            if not has_git_branch_info:
                advisories.append(f"Folder ai/work/{folder_slug}: UNKNOWN / REVIEW REQUIRED (Git branch info unavailable)")
                continue

            if folder_slug in recognized_slugs:
                continue

            if has_uncommitted:
                advisories.append(f"Folder {folder_rel_path}: REVIEW REQUIRED (Inactive branch, but uncommitted changes present)")
            else:
                advisories.append(f"Folder {folder_rel_path}: CLEANUP CANDIDATE (No active local/remote branch found)")

    return errors, advisories


def validate_approval_manifest_file(work_dir, repo_root, phase="post-approval"):
    errors = []
    manifest_path = Path(work_dir) / ".approval_manifest.json"
    subtasks_dir = Path(work_dir) / "subtasks"

    if not subtasks_dir.exists():
        return errors

    has_subtasks = any(p.is_dir() and not p.name.startswith(".") for p in subtasks_dir.iterdir() if (p / "plan.md").exists())
    if not has_subtasks:
        return errors

    if not manifest_path.exists():
        if phase == "pre-approval":
            return errors
        errors.append(f"Approval Manifest missing: {manifest_path.relative_to(repo_root)} required when subtasks are present")
        return errors

    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as e:
        errors.append(f"Approval Manifest is malformed JSON at {manifest_path.relative_to(repo_root)}: {e}")
        return errors

    if data.get("approval_record", {}).get("status") != "APPROVED":
        errors.append("Approval Manifest status is not APPROVED; implementation subtasks cannot execute without explicit user approval")

    # Fail closed when subtask Allowed Files target configured production paths
    # without a non-empty, non-placeholder Production Changes table in plan.md.
    config_path = Path(repo_root) / "ai" / "project" / "config.json"
    plan_path = Path(work_dir) / "plan.md"
    if config_path.exists() and plan_path.exists():
        try:
            project_config = load_project_config(repo_root, verify_docs=False)
        except ProjectContractError:
            project_config = None
        if project_config is not None:
            touches_prod = False
            for st_dir in subtasks_dir.iterdir():
                st_plan = st_dir / "plan.md"
                if st_dir.is_dir() and not st_dir.name.startswith(".") and st_plan.exists():
                    for line in st_plan.read_text(encoding="utf-8").splitlines():
                        if line.strip().lower().startswith("- allowed files:") or line.strip().lower().startswith("allowed files:"):
                            val = line.split(":", 1)[1]
                            for token in [t.strip().strip("`") for t in val.split(",")]:
                                if token and contract_is_production_path(project_config, token):
                                    touches_prod = True
                                    break
            if touches_prod:
                plan_text = plan_path.read_text(encoding="utf-8")
                m = re.search(r"^##\s+Production Changes\s*$", plan_text, flags=re.IGNORECASE | re.MULTILINE)
                if not m:
                    errors.append(
                        "ERR_PRODUCTION_CHANGES_MISSING: Production paths are targeted in subtask Allowed Files, "
                        "but plan.md is missing the required '## Production Changes' section."
                    )
                else:
                    after = plan_text[m.end():]
                    next_sec = re.search(r"^##\s+", after, flags=re.MULTILINE)
                    section = after[: next_sec.start()] if next_sec else after
                    data_rows = []
                    for row in section.splitlines():
                        s = row.strip()
                        if not s.startswith("|"):
                            continue
                        if re.match(r"^\|\s*:?---", s):
                            continue
                        low = s.lower()
                        if "file path" in low or "file or symbol" in low:
                            continue
                        data_rows.append(s)
                    placeholders = ("path/to/prod", "module#func", "exact edit", "why required")
                    valid_rows = [
                        r for r in data_rows
                        if not any(ph in r.lower() for ph in placeholders)
                    ]
                    if not valid_rows:
                        errors.append(
                            "ERR_PRODUCTION_CHANGES_INVALID: Production paths are targeted in subtask Allowed Files, "
                            "but '## Production Changes' has no non-placeholder entries."
                        )

    return errors


def _configure_stdio_streams():
    """
    Configures stdout/stderr to UTF-8 with replacement error handling when supported
    (e.g., TextIOWrapper), preventing UnicodeEncodeError on Windows CP1252 consoles
    while remaining safe for StringIO or custom streams lacking .reconfigure().
    """
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and callable(getattr(stream, "reconfigure", None)):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _safe_print(*args, **kwargs):
    """
    Prints status output safely across non-UTF-8 console encodings (e.g., Windows cp1252).
    Preserves exact UTF-8 output when supported and degrades unencodable glyphs via
    replacement characters rather than raising UnicodeEncodeError.
    """
    try:
        print(*args, **kwargs)
    except UnicodeEncodeError:
        stream = kwargs.get("file")
        if stream is None:
            stream = sys.stdout
        sep = kwargs.get("sep", " ")
        end = kwargs.get("end", "\n")
        flush = kwargs.get("flush", False)
        encoding = getattr(stream, "encoding", None) or "ascii"
        rendered = (sep if sep is not None else " ").join(str(arg) for arg in args)
        safe_rendered = rendered.encode(encoding, errors="replace").decode(encoding, errors="replace")
        print(safe_rendered, end=end, file=stream, flush=flush)


def run_validation(repo_root=None, require_plan=False, phase="post-approval"):
    root = get_git_root(repo_root)
    _safe_print("=== Autonomous Engineering Framework State Validator ===")
    _safe_print(f"Repository Root: {root}")

    all_errors = []
    project_config = None

    # 1. Project Integration Contract & Documentation Verification (Fail-Closed)
    try:
        project_config = load_project_config(root, verify_docs=True)
        resolve_verification_commands(project_config)
        _safe_print(f"✅ Canonical project contract & docs verified ({project_config.project.name})")
    except ProjectContractError as err:
        all_errors.append(f"{err.code}: {err.message}")
        for d in err.details:
            all_errors.append(f"  {d}")

    schema_file = root / SUBTASK_TELEMETRY_SCHEMA_PATH
    if not schema_file.exists():
        all_errors.append(f"Subtask Telemetry Schema missing at {SUBTASK_TELEMETRY_SCHEMA_PATH}")
    else:
        try:
            schema_json = json.loads(schema_file.read_text(encoding="utf-8"))
            has_valid_schema_uri = schema_json.get("$schema") == "http://json-schema.org/draft-07/schema#"
            version_enum = schema_json.get("properties", {}).get("schema_version", {}).get("enum", [])
            has_valid_version = "1.0.0" in version_enum or schema_json.get("schema_version") == "1.0.0"

            if has_valid_schema_uri and has_valid_version:
                _safe_print(f"✅ Canonical Subtask Telemetry Schema v1.0.0 verified: {SUBTASK_TELEMETRY_SCHEMA_PATH}")
            else:
                all_errors.append(f"Subtask Telemetry Schema at {SUBTASK_TELEMETRY_SCHEMA_PATH} has invalid $schema or schema_version")
        except Exception as e:
            all_errors.append(f"Failed to parse Subtask Telemetry Schema at {SUBTASK_TELEMETRY_SCHEMA_PATH}: {e}")

    spec_schema_file = root / "ai/core/schemas/specification.schema.json"
    if not spec_schema_file.exists():
        all_errors.append("Structured Specification Schema missing at ai/core/schemas/specification.schema.json")
    else:
        try:
            spec_schema_json = json.loads(spec_schema_file.read_text(encoding="utf-8"))
            if spec_schema_json.get("$schema") == "http://json-schema.org/draft-07/schema#":
                _safe_print("✅ Canonical Structured Specification Schema v1.0.0 verified: ai/core/schemas/specification.schema.json")
            else:
                all_errors.append("Structured Specification Schema has invalid $schema")
        except Exception as e:
            all_errors.append(f"Failed to parse Structured Specification Schema: {e}")

    # 2. Work Directory Structure & Unscoped Plan Verification
    struct_errors, struct_advisories = validate_work_directory_structure(root)
    if struct_errors:
        all_errors.extend(struct_errors)
    for adv in struct_advisories:
        _safe_print(f"ℹ️  {adv}")

    # 2b. Autonomous AI Artifact Lifecycle & Manifest Validation
    if manage_ai_artifacts:
        art_errors, art_warnings = manage_ai_artifacts.validate_artifacts(root)
        if art_errors:
            all_errors.extend(art_errors)
        for w in art_warnings:
            _safe_print(f"ℹ️  [Artifact Governance] {w}")

    # 3. Branch & Active Task State
    branch, branch_err = get_git_branch(root)
    if branch_err or not branch:
        _safe_print(f"⚠️  Git Branch Notice: {branch_err or 'Unknown branch'} (Skipping branch-slug directory checks)")
    else:
        branch_slug = branch.replace("/", "-")
        _safe_print(f"Active Branch: {branch} (Slug: {branch_slug})")

        work_dir = root / "ai" / "work" / branch_slug
        plan_path = work_dir / "plan.md"
        handoffs_dir = work_dir / "handoffs"

        changed_files = get_changed_files(root)
        modified_prod = [
            f for status, f in changed_files
            if is_production_file(f, config=project_config, repo_root=root)
        ]

        plan_content = ""
        handoff_content = ""

        spec_path = work_dir / "spec.json"
        if spec_path.exists():
            try:
                spec_content = spec_path.read_text(encoding="utf-8")
                spec_doc = json.loads(spec_content)
                is_spec_valid, spec_errs = validate_structured_specification(spec_doc)
                if not is_spec_valid:
                    all_errors.append(f"Structured specification validation failed at {spec_path.relative_to(root)}: {spec_errs}")
                else:
                    _safe_print(f"✅ Structured Specification verified: {spec_path.relative_to(root)}")
                    subtask_reqs = {}
                    telemetries = []
                    subtasks_dir = work_dir / "subtasks"
                    if subtasks_dir.exists():
                        for st_dir in subtasks_dir.iterdir():
                            if st_dir.is_dir():
                                st_id = st_dir.name
                                st_plan = st_dir / "plan.md"
                                if st_plan.exists():
                                    try:
                                        p_text = st_plan.read_text(encoding="utf-8")
                                        req_matches = re.findall(r'REQ-\d{3}', p_text)
                                        if req_matches:
                                            subtask_reqs[st_id] = list(set(req_matches))
                                    except Exception:
                                        pass
                                st_tel = st_dir / "telemetry.json"
                                if st_tel.exists():
                                    try:
                                        telemetries.append(json.loads(st_tel.read_text(encoding="utf-8")))
                                    except Exception:
                                        pass
                    cov_valid, cov_errs, cov_warns = validate_specification_decomposition_coverage(
                        spec_doc, subtask_reqs, telemetries, workflow_phase="completion"
                    )
                    if not cov_valid:
                        all_errors.extend(cov_errs)
                    for w in cov_warns:
                        _safe_print(f"⚠️  [Specification Coverage Warning] {w}")

                    # Validate acceptance criteria closure in strict mode
                    closure_res = validate_acceptance_criteria_closure(root, branch_slug, strict_mode=True)
                    if not closure_res["success"]:
                        for err in closure_res["errors"]:
                            all_errors.append(f"Acceptance Criteria Closure Error: {err}")
                    else:
                        _safe_print(f"✅ Acceptance Criteria Closure verified: outcome = {closure_res['outcome']}")
            except Exception as e:
                all_errors.append(f"Structured specification file at {spec_path.relative_to(root)} is malformed or unreadable: {e}")

        if plan_path.exists():
            plan_errors = validate_plan_file(plan_path, modified_prod)
            if plan_errors:
                all_errors.extend(plan_errors)
            else:
                _safe_print(f"✅ Active Task Plan verified: {plan_path.relative_to(root)}")

            try:
                plan_content = plan_path.read_text(encoding="utf-8")
            except Exception:
                pass

            # Interactive file-based plan review validation (preserves legacy Schema v2.1.0 manifests).
            review_path = work_dir / "plan_review.md"
            app_manifest_path = work_dir / ".approval_manifest.json"
            if review_path.exists() or review_path.is_symlink():
                from scripts.review_plan import validate_plan_review
                review_res = validate_plan_review(work_dir, root, require_ready=True)
                if review_res["malformed"]:
                    all_errors.extend(review_res["errors"])
                elif not review_res["ok"]:
                    if phase == "pre-approval":
                        for err in review_res["errors"]:
                            _safe_print(f"ℹ️  [Plan Review Pending] {err}")
                    else:
                        all_errors.extend(review_res["errors"])
                else:
                    _safe_print(f"✅ Plan Review verified: {review_path.relative_to(root)} (READY_FOR_APPROVAL)")
            elif app_manifest_path.exists():
                _safe_print(
                    "ℹ️  [Plan Review] No plan_review.md found alongside existing .approval_manifest.json "
                    "(legacy pre-review manifest compatibility; new approval attempts require plan_review.md)."
                )
            elif phase == "pre-approval":
                _safe_print(
                    "ℹ️  [Plan Review] No plan_review.md found yet; run 'python3 -B scripts/review_plan.py init' before approval."
                )
        else:
            if require_plan:
                all_errors.append(f"Active task plan required (--require-plan) but missing at {plan_path.relative_to(root)}")
            else:
                _safe_print(f"ℹ️  No active task plan found at {plan_path.relative_to(root)} (Advisory mode)")

        if handoffs_dir.exists():
            handoff_files = sorted([f for f in handoffs_dir.glob("*.md") if f.is_file()])
            if handoff_files:
                latest_handoff = handoff_files[-1]
                handoff_errors = validate_handoff_file(latest_handoff, repo_root=root)
                if handoff_errors:
                    all_errors.extend(handoff_errors)
                else:
                    _safe_print(f"✅ Latest Session Handoff verified: {latest_handoff.relative_to(root)}")

                try:
                    handoff_content = latest_handoff.read_text(encoding="utf-8")
                except Exception:
                    pass
            else:
                _safe_print("ℹ️  No handoff files found in handoffs directory")

        # 4. Proof of failure check if plan content exists
        if plan_content:
            pof_errors = validate_proof_of_failure(plan_content, handoff_content, config=project_config)
            if pof_errors:
                all_errors.extend(pof_errors)

        # 5. Active Subtasks Directory Check
        subtasks_dir = work_dir / "subtasks"
        if subtasks_dir.exists():
            misplaced_plan = subtasks_dir / "plan.md"
            if misplaced_plan.exists():
                all_errors.extend(validate_subtask_plan_file(misplaced_plan, root))

            subtask_count = 0
            for st_folder in subtasks_dir.iterdir():
                if st_folder.is_dir() and not st_folder.name.startswith("."):
                    st_plan = st_folder / "plan.md"
                    if st_plan.exists():
                        subtask_count += 1
                        st_errors = validate_subtask_plan_file(st_plan, root)
                        if st_errors:
                            all_errors.extend(st_errors)

            dep_errors = validate_subtask_dependencies(subtasks_dir, root)
            if dep_errors:
                all_errors.extend(dep_errors)

            app_errors = validate_approval_manifest_file(work_dir, root, phase=phase)
            if app_errors:
                all_errors.extend(app_errors)

            if subtask_count > 0 and not all_errors:
                _safe_print(f"✅ Active Subtask Plans & DAG verified: {subtask_count} subtask plan(s) in {subtasks_dir.relative_to(root)}")

            st_advisories = validate_subtask_ownership_conflicts(subtasks_dir, root)
            for st_adv in st_advisories:
                _safe_print(f"ℹ️  {st_adv}")

        # 5b. Baseline-Aware File Boundary Enforcement (P1)
        subtask_metas = []
        if subtasks_dir.exists():
            for st_folder in subtasks_dir.iterdir():
                if st_folder.is_dir() and not st_folder.name.startswith("."):
                    st_plan = st_folder / "plan.md"
                    if st_plan.exists():
                        meta = parse_subtask_plan_metadata(st_plan)
                        subtask_metas.append(meta)

        if subtask_metas:
            manifest_path = work_dir / BASELINE_MANIFEST_NAME
            if not manifest_path.exists():
                manifest_path, created = init_baseline_manifest(work_dir, root)

            manifest_data, manifest_err = load_baseline_manifest(manifest_path)
            if manifest_err:
                all_errors.append(f"Baseline Manifest Error: {manifest_err}")
            else:
                current_z_entries = get_porcelain_z_status(root)
                if current_z_entries is None:
                    all_errors.append("Git Status Error: Failed to execute 'git status --porcelain -z'")
                else:
                    task_delta = compute_task_delta(current_z_entries, manifest_data, root)
                    ownership_errors = validate_file_ownership(
                        task_delta, subtask_metas, branch_slug, root, config=project_config
                    )
                    if ownership_errors:
                        all_errors.extend(ownership_errors)
                    else:
                        _safe_print(f"✅ Baseline-aware file boundaries verified ({len(task_delta)} task-introduced delta file(s))")

        # 6. Opt-In Validation Adapters (static_mock_cleanup & custom_validators)
        if project_config is not None:
            mock_adapter = project_config.validation_adapters.static_mock_cleanup
            if mock_adapter.enabled:
                modified_tests = [
                    root / f for status, f in changed_files
                    if status != "??"
                    and any(f.endswith(ext) for ext in mock_adapter.file_extensions)
                    and any(fnmatch.fnmatch(f.replace("\\", "/"), pat) or pat.strip("*") in f.replace("\\", "/") for pat in mock_adapter.test_path_patterns)
                ]
                mockk_errors = []
                for test_file in modified_tests:
                    if test_file.exists():
                        errs = validate_mockk_cleanup_for_file(test_file, root)
                        if errs:
                            mockk_errors.extend(errs)
                if mockk_errors:
                    all_errors.extend(mockk_errors)
                elif modified_tests:
                    _safe_print(f"✅ Static mock cleanup adapter verified in {len(modified_tests)} modified test file(s)")

            for custom_val in project_config.validation_adapters.custom_validators:
                if not custom_val.enabled:
                    continue
                try:
                    c_res = subprocess.run(
                        list(custom_val.command),
                        cwd=root,
                        env=get_safe_subprocess_env(),
                        capture_output=True,
                        text=True,
                        timeout=custom_val.timeout_seconds,
                        shell=False,
                        check=False,
                    )
                    if c_res.returncode != 0:
                        msg = f"Custom validator '{custom_val.id}' failed (exit {c_res.returncode}): {(c_res.stderr or c_res.stdout).strip()[:300]}"
                        if custom_val.fail_on_error:
                            all_errors.append(msg)
                        else:
                            _safe_print(f"⚠️  {msg}")
                    else:
                        _safe_print(f"✅ Custom validator '{custom_val.id}' passed")
                except Exception as exc:
                    msg = f"Custom validator '{custom_val.id}' execution error: {exc}"
                    if custom_val.fail_on_error:
                        all_errors.append(msg)
                    else:
                        _safe_print(f"⚠️  {msg}")

    if all_errors:
        _safe_print("\n❌ Platform State Validation FAILED:")
        for err in all_errors:
            _safe_print(f"  • {err}")
        return 1
    else:
        _safe_print("\n🎉 Platform State Validation PASSED: All contracts satisfied!")
        return 0


if __name__ == "__main__":
    _configure_stdio_streams()
    parser = argparse.ArgumentParser(description="Platform State & Governance Validator")
    parser.add_argument("--repo-root", type=str, help="Repository root directory")
    parser.add_argument("--require-plan", action="store_true", help="Require an active task plan to be present")
    parser.add_argument("--phase", choices=["pre-approval", "post-approval", "execution"], default="post-approval", help="Validation phase semantics (pre-approval permits missing approval manifest)")
    parser.add_argument("--generate-spec", action="store_true", help="Generate and validate a structured specification")
    parser.add_argument("--prompt-file", type=str, help="Path to authoritative original prompt file")
    parser.add_argument("--draft-file", type=str, help="Path to agent-produced JSON specification draft file")
    parser.add_argument("--workspace", type=str, help="Target workspace path for spec persistence")
    args = parser.parse_args()

    if args.generate_spec:
        if not args.prompt_file or not args.draft_file or not args.workspace:
            print(json.dumps({"success": False, "diagnostics": ["ERR_CLI_ARGS_MISSING: --generate-spec requires --prompt-file, --draft-file, and --workspace"]}, indent=2))
            sys.exit(2)
        try:
            prompt_p = Path(args.prompt_file)
            draft_p = Path(args.draft_file)
            if not prompt_p.exists() or not draft_p.exists():
                print(json.dumps({"success": False, "diagnostics": [f"ERR_CLI_FILE_NOT_FOUND: Prompt file or draft file does not exist"]}, indent=2), file=sys.stderr)
                sys.exit(2)

            original_prompt = prompt_p.read_text(encoding="utf-8")
            draft_dict = json.loads(draft_p.read_text(encoding="utf-8"))

            success, spec, msgs = generate_and_validate_specification(original_prompt, draft_dict, args.workspace)
            output = {
                "success": success,
                "specification": spec,
                "diagnostics": msgs
            }
            print(json.dumps(output, indent=2))
            if success:
                sys.exit(0)
            else:
                sys.exit(1)
        except Exception as e:
            print(json.dumps({"success": False, "diagnostics": [f"ERR_CLI_SYSTEM_ERROR: {e}"]}, indent=2), file=sys.stderr)
            sys.exit(2)
    else:
        sys.exit(run_validation(args.repo_root, args.require_plan, phase=args.phase))
