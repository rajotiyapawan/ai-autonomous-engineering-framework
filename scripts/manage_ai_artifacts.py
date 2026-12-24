#!/usr/bin/env python3
# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Engineering Platform v2.2.0 — Autonomous AI Artifact Lifecycle Manager

Provides scan, register, validate, promote, archive, cleanup, restore, and report commands for managing
AI artifacts and branch workspaces across the repository lifecycle while enforcing mandatory
developer protection, verifiable execution provenance, recoverable content bundles, and nine safety invariants.
"""

import argparse
import base64
import datetime
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_PKG_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_PKG_ROOT))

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

from scripts.project_contract import ProjectContractError, RetentionConfig, load_project_config
from scripts.subprocess_utils import run_governed_git_cmd as _run_git

try:
    from scripts import validate_platform_state
except ImportError:
    validate_platform_state = None

MANIFEST_VERSION = "1.0.0"
MANIFEST_FILE_NAME = "manifest.json"
ARCHIVE_DIR_REL = "ai/work/archive"
ARCHIVE_INDEX_REL = "ai/work/archive/index.json"

PERMANENT_PREFIXES = ["ai/core/", "ai/project/"]
ACTIVE_WORK_PREFIX = "ai/work/"
SCRATCH_PREFIXES = ["ai/work/.local/", ".artifacts/"]

# Recognized Standard Ownership Sources
VALID_OWNERSHIP_SOURCES = {"AGENT_GENERATED", "PLATFORM_GENERATED", "DEVELOPER_OWNED", "UNKNOWN"}
VALID_AI_OWNERSHIP_SOURCES = {"AGENT_GENERATED", "PLATFORM_GENERATED"}

# Recognized Platform Control Files inside ai/work/<branch-slug>/
PLATFORM_CONTROL_FILES = {
    "manifest.json",
    ".approval_manifest.json",
    ".baseline_manifest.json",
    "implementation_approval_document.md",
    ".scheduler_state.json",
    ".scheduler_events.jsonl",
    ".scheduler_state.lock",
    "telemetry.json"
}


def get_now_utc_str():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def compute_file_sha256(file_path):
    file_path = Path(file_path)
    if not file_path.exists() or not file_path.is_file():
        return ""
    hasher = hashlib.sha256()
    try:
        with open(file_path, "rb") as f:
            while chunk := f.read(65536):
                hasher.update(chunk)
        return hasher.hexdigest()
    except Exception:
        return ""


def get_git_root(repo_dir=None):
    if repo_dir is None:
        repo_dir = os.getcwd()
    try:
        res = _run_git(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            check=True
        )
        return Path(res.stdout.strip()).resolve()
    except Exception:
        return Path(repo_dir).resolve()


def get_git_branch(repo_root):
    try:
        res = _run_git(
            ["git", "branch", "--show-current"],
            cwd=repo_root,
            capture_output=True,
            text=True
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass
    return "unknown"


def is_safe_path(target_path, base_root):
    try:
        resolved_target = Path(target_path).resolve()
        resolved_base = Path(base_root).resolve()
        return resolved_base in resolved_target.parents or resolved_target == resolved_base
    except Exception:
        return False


def normalize_rel_path(path_obj, repo_root):
    try:
        abs_p = Path(path_obj).resolve()
        root_p = Path(repo_root).resolve()
        rel_p = abs_p.relative_to(root_p)
        return str(rel_p).replace("\\", "/")
    except ValueError:
        return str(path_obj).replace("\\", "/")


def atomic_write_json(file_path, data):
    file_path = Path(file_path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    temp_fd, temp_path = tempfile.mkstemp(dir=file_path.parent, prefix=".tmp_manifest_")
    try:
        with os.fdopen(temp_fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, file_path)
    except Exception as e:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        raise e


def classify_artifact_path(rel_path):
    rel_path = rel_path.replace("\\", "/")
    if any(rel_path.startswith(p) for p in PERMANENT_PREFIXES):
        return "PERMANENT"
    if rel_path.startswith(ARCHIVE_DIR_REL):
        return "ARCHIVAL"
    if rel_path.startswith(ACTIVE_WORK_PREFIX):
        if "/.local/" in rel_path or rel_path.endswith(".tmp") or rel_path.endswith(".log"):
            return "TEMPORARY"
        return "ACTIVE"
    if any(rel_path.startswith(p) for p in SCRATCH_PREFIXES):
        return "TEMPORARY"
    return "TEMPORARY"


def classify_artifact_type(rel_path):
    rel_path = rel_path.replace("\\", "/")
    filename = os.path.basename(rel_path)
    if filename == "plan.md" and "/subtasks/" in rel_path:
        return "SUBTASK_PLAN"
    if filename == "plan.md":
        return "PLAN"
    if filename == "plan_review.md":
        return "PLAN_REVIEW"
    if "/reviews/" in rel_path and filename.startswith("plan-rev-") and filename.endswith(".md"):
        return "PLAN_REVIEW_SNAPSHOT"
    if "/handoffs/" in rel_path and filename.endswith(".md"):
        return "HANDOFF"
    if filename == "telemetry.json":
        return "TELEMETRY"
    if filename.endswith("audit_report.md") or "AUDIT" in filename:
        return "AUDIT_REPORT"
    if "/decisions/" in rel_path:
        return "DECISION_RECORD"
    if any(rel_path.startswith(p) for p in PERMANENT_PREFIXES):
        return "PERMANENT_DOC"
    return "TEMPORARY_SCRATCH"


def load_manifest(work_dir, repo_root):
    manifest_path = Path(work_dir) / MANIFEST_FILE_NAME
    if not manifest_path.exists():
        return None, f"Manifest not found at {manifest_path}"
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        if data.get("schema_version") != MANIFEST_VERSION:
            return None, f"Unsupported manifest schema version: {data.get('schema_version')}"
        return data, None
    except Exception as e:
        return None, f"Failed to parse manifest: {e}"


def init_empty_manifest(branch_slug):
    now_str = get_now_utc_str()
    return {
        "schema_version": MANIFEST_VERSION,
        "branch_slug": branch_slug,
        "created_at": now_str,
        "updated_at": now_str,
        "artifacts": []
    }


def verify_execution_provenance(work_dir, rel_path, task_id=None):
    """
    Verifies that the requested relative path or task ID has authentic execution or platform evidence.
    Returns (is_verified, source_type, rationale).
    """
    rel_path = rel_path.replace("\\", "/")
    filename = os.path.basename(rel_path)

    # 1. Platform Control Files
    if filename in PLATFORM_CONTROL_FILES:
        return True, "PLATFORM_GENERATED", "Platform control file recognized"

    # 2. Workspace Parent Plan & Session Handoffs
    if rel_path.endswith("/plan.md") and not "/subtasks/" in rel_path:
        return True, "AGENT_GENERATED", "Active workspace parent plan"
    if "/handoffs/" in rel_path and filename.endswith(".md"):
        return True, "AGENT_GENERATED", "Active workspace session handoff"

    # 3. Subtask Plans and Subtask Telemetry
    if "/subtasks/" in rel_path:
        parts = rel_path.split("/")
        try:
            subtask_idx = parts.index("subtasks")
            if len(parts) > subtask_idx + 1:
                st_id = parts[subtask_idx + 1]
                subtask_dir = work_dir / "subtasks" / st_id
                if (subtask_dir / "plan.md").exists():
                    return True, "AGENT_GENERATED", f"Verified subtask plan/execution evidence for {st_id}"
        except Exception:
            pass

    # 4. Scheduler Execution Evidence in .scheduler_state.json
    sched_state_p = Path(work_dir) / ".scheduler_state.json"
    if sched_state_p.exists():
        try:
            st_data = json.loads(sched_state_p.read_text(encoding="utf-8"))
            task_states = st_data.get("task_states", {})
            if task_id and task_id in task_states:
                return True, "AGENT_GENERATED", f"Verified task execution state for {task_id}"
        except Exception:
            pass

    return False, "UNKNOWN", "No verifiable agent execution or platform creation record found"


def scan_repository_artifacts(repo_root):
    repo_root = Path(repo_root).resolve()
    discovered = []
    ignored_dir_names = {".git", ".worktrees"}
    try:
        cfg = load_project_config(repo_root)
        ignored_dir_names.add(cfg.worktree.nested_dir.split("/")[0])
        for bp in cfg.cleanup.ignored_build_paths:
            top = bp.strip("/").split("/")[0]
            if top:
                ignored_dir_names.add(top)
    except ProjectContractError:
        pass

    for root, dirs, files in os.walk(repo_root):
        dirs[:] = [d for d in dirs if d not in ignored_dir_names]
        for f in files:
            abs_p = Path(root) / f
            if abs_p.is_symlink():
                continue
            rel_p = normalize_rel_path(abs_p, repo_root)

            is_ai_artifact = (
                rel_p.startswith("ai/") or
                rel_p.startswith(".artifacts/") or
                rel_p.endswith("_AUDIT.md") or
                rel_p.endswith("audit_report.md") or
                f == "plan.md"
            )

            if is_ai_artifact:
                classification = classify_artifact_path(rel_p)
                art_type = classify_artifact_type(rel_p)

                owning_branch = None
                if rel_p.startswith("ai/work/"):
                    parts = rel_p.split("/")
                    if len(parts) >= 3 and parts[2] != "archive" and parts[2] != ".local":
                        owning_branch = parts[2]

                discovered.append({
                    "relative_path": rel_p,
                    "classification": classification,
                    "artifact_type": art_type,
                    "owning_branch": owning_branch,
                    "is_misplaced": (art_type == "AUDIT_REPORT" and not rel_p.startswith("ai/work/") and not rel_p.startswith("ai/project/"))
                })

    return discovered


def parse_git_worktrees(repo_root):
    worktrees = []
    try:
        res = _run_git(
            ["git", "worktree", "list", "--porcelain"],
            cwd=repo_root, capture_output=True, text=True
        )
        if res.returncode == 0:
            current_wt = {}
            for line in res.stdout.splitlines():
                if line.startswith("worktree "):
                    if current_wt:
                        worktrees.append(current_wt)
                    current_wt = {"path": line[len("worktree "):].strip(), "branch": ""}
                elif line.startswith("branch "):
                    ref_branch = line[len("branch "):].strip()
                    if ref_branch.startswith("refs/heads/"):
                        current_wt["branch"] = ref_branch[len("refs/heads/"):].strip()
                    else:
                        current_wt["branch"] = ref_branch
            if current_wt:
                worktrees.append(current_wt)
    except Exception:
        pass
    return worktrees


def check_nine_safety_invariants(repo_root, branch_slug, target_branch=None):
    repo_root = Path(repo_root).resolve()
    work_dir = repo_root / "ai" / "work" / branch_slug
    reasons = []
    nested_dir_name = ".worktrees"
    try:
        cfg = load_project_config(repo_root)
        nested_dir_name = cfg.worktree.nested_dir.strip("/") or ".worktrees"
        if not target_branch:
            target_branch = cfg.project.default_branch
    except ProjectContractError:
        if not target_branch:
            target_branch = "main"

    if not work_dir.exists():
        return False, [f"Workspace directory does not exist at {work_dir.relative_to(repo_root)}"]

    # 1. Target branch integration check
    try:
        res_merge = _run_git(
            ["git", "merge-base", "--is-ancestor", branch_slug, target_branch],
            cwd=repo_root, capture_output=True, text=True
        )
        if res_merge.returncode != 0:
            res_branch_head = _run_git(
                ["git", "rev-parse", branch_slug],
                cwd=repo_root, capture_output=True, text=True
            )
            branch_head = res_branch_head.stdout.strip() if res_branch_head.returncode == 0 else ""
            if not branch_head:
                reasons.append("Invariant 1 FAIL: Target branch or branch head commit cannot be determined")
            else:
                res_ancestor = _run_git(
                    ["git", "merge-base", "--is-ancestor", branch_head, target_branch],
                    cwd=repo_root, capture_output=True, text=True
                )
                if res_ancestor.returncode != 0:
                    reasons.append(f"Invariant 1 FAIL: Branch {branch_slug} (head {branch_head[:7]}) is not merged into target branch {target_branch}")
    except Exception as e:
        reasons.append(f"Invariant 1 FAIL: Error checking branch merge status: {e}")

    # 2. Execution completion check (Mandatory scheduler state file check for subtask workspaces)
    sched_state_path = work_dir / ".scheduler_state.json"
    subtasks_dir = work_dir / "subtasks"
    has_subtasks = subtasks_dir.exists() and any(p.is_dir() for p in subtasks_dir.iterdir() if not p.name.startswith("."))

    if has_subtasks and not sched_state_path.exists():
        reasons.append("Invariant 2 FAIL: Mandatory .scheduler_state.json missing for workspace with subtasks")
    elif sched_state_path.exists():
        try:
            st_data = json.loads(sched_state_path.read_text(encoding="utf-8"))
            task_states = st_data.get("task_states", {})
            for t_id, t_st in task_states.items():
                st_val = t_st.get("state") if isinstance(t_st, dict) else str(t_st)
                if st_val not in ["COMPLETED", "FAILED", "CANCELLED"]:
                    reasons.append(f"Invariant 2 FAIL: Task {t_id} is in non-terminal state '{st_val}'")
        except Exception as e:
            reasons.append(f"Invariant 2 FAIL: Cannot parse scheduler state: {e}")

    # 3. Approval completion check (Mandatory approval manifest check when subtasks present)
    app_manifest_path = work_dir / ".approval_manifest.json"

    if has_subtasks and not app_manifest_path.exists():
        reasons.append("Invariant 3 FAIL: Mandatory .approval_manifest.json missing for workspace with subtasks")
    elif app_manifest_path.exists():
        try:
            app_data = json.loads(app_manifest_path.read_text(encoding="utf-8"))
            if app_data.get("approval_record", {}).get("status") != "APPROVED":
                reasons.append("Invariant 3 FAIL: Approval manifest status is not APPROVED")
        except Exception as e:
            reasons.append(f"Invariant 3 FAIL: Cannot parse approval manifest: {e}")

    # 4. Scheduler inactivity check
    lock_path = work_dir / ".scheduler_state.lock"
    if lock_path.exists():
        reasons.append("Invariant 4 FAIL: Active scheduler lock file exists (.scheduler_state.lock)")

    # 5. Worktree inactivity check (exact worktree list parsing)
    worktrees = parse_git_worktrees(repo_root)
    for wt in worktrees:
        if wt.get("branch") == branch_slug or f"{nested_dir_name}/{branch_slug}" in wt.get("path", "").replace("\\", "/"):
            reasons.append(f"Invariant 5 FAIL: Active Git worktree at '{wt.get('path')}' references branch {branch_slug}")

    # 6. Developer change protection check (inspect modified, untracked, AND ignored files)
    try:
        work_rel = f"ai/work/{branch_slug}/"
        res_status = _run_git(
            ["git", "status", "--porcelain", "--ignored", work_rel],
            cwd=repo_root, capture_output=True, text=True
        )
        if res_status.returncode != 0:
            reasons.append("Invariant 6 FAIL: Failed to execute git status check on workspace")
        else:
            lines = [l.strip() for l in res_status.stdout.splitlines() if l.strip()]
            if lines:
                uncommitted_mods = [l for l in lines if not l.startswith("??") and not l.startswith("!!")]
                untracked_files = [l for l in lines if l.startswith("??")]
                ignored_files = [l for l in lines if l.startswith("!!")]

                if uncommitted_mods:
                    reasons.append(f"Invariant 6 FAIL: Workspace contains uncommitted developer modifications ({len(uncommitted_mods)} file(s))")
                if untracked_files:
                    reasons.append(f"Invariant 6 FAIL: Workspace contains untracked files ({len(untracked_files)} file(s))")
                if ignored_files:
                    reasons.append(f"Invariant 6 FAIL: Workspace contains git-ignored files ({len(ignored_files)} file(s))")
    except Exception as e:
        reasons.append(f"Invariant 6 FAIL: Error inspecting Git status: {e}")

    # 7. Ownership certainty & Filesystem Enumeration check
    manifest_data, err = load_manifest(work_dir, repo_root)
    if err:
        reasons.append(f"Invariant 7 FAIL: Manifest missing or malformed for ownership certainty: {err}")
    else:
        artifacts = manifest_data.get("artifacts", [])
        registered_map = {art.get("relative_path"): art for art in artifacts if art.get("relative_path")}

        # Scan all files on disk inside work_dir
        disk_files = []
        for root_p, dirs_p, files_p in os.walk(work_dir):
            for f_name in files_p:
                abs_f = Path(root_p) / f_name
                rel_f = normalize_rel_path(abs_f, repo_root)
                disk_files.append((abs_f, rel_f, f_name))

        if not disk_files:
            reasons.append("Invariant 7 FAIL: Workspace contains no files on disk")

        unregistered_on_disk = []
        non_ai_on_disk = []
        tampered_hash_on_disk = []

        for abs_f, rel_f, f_name in disk_files:
            if f_name in PLATFORM_CONTROL_FILES:
                continue

            if rel_f not in registered_map:
                unregistered_on_disk.append(rel_f)
            else:
                art = registered_map[rel_f]
                owner = art.get("ownership_source", "UNKNOWN")
                if owner not in VALID_AI_OWNERSHIP_SOURCES:
                    non_ai_on_disk.append(f"{rel_f} (owner={owner})")
                else:
                    # Re-verify execution provenance and content hash if recorded
                    is_prov_valid, prov_owner, prov_rationale = verify_execution_provenance(work_dir, rel_f, art.get("owning_task_id"))
                    if not is_prov_valid:
                        non_ai_on_disk.append(f"{rel_f} (unverified provenance: {prov_rationale})")

                    rec_hash = art.get("content_sha256")
                    if rec_hash:
                        current_hash = compute_file_sha256(abs_f)
                        if current_hash != rec_hash:
                            tampered_hash_on_disk.append(f"{rel_f} (expected {rec_hash[:8]}, got {current_hash[:8]})")

        if unregistered_on_disk:
            reasons.append(f"Invariant 7 FAIL: Workspace contains unregistered file(s) on disk: {', '.join(unregistered_on_disk[:3])}")
        if non_ai_on_disk:
            reasons.append(f"Invariant 7 FAIL: Workspace contains non-AI or unverified file(s): {', '.join(non_ai_on_disk[:3])}")
        if tampered_hash_on_disk:
            reasons.append(f"Invariant 7 FAIL: Workspace contains content SHA256 mismatch: {', '.join(tampered_hash_on_disk[:3])}")

        # Check for registered files missing from disk
        missing_from_disk = []
        for rel_p, art in registered_map.items():
            if not (repo_root / rel_p).exists():
                missing_from_disk.append(rel_p)
        if missing_from_disk:
            reasons.append(f"Invariant 7 FAIL: Registered artifact file(s) missing on disk: {', '.join(missing_from_disk[:3])}")

    # 8. Reference safety check
    parent_plan = work_dir / "plan.md"
    if not parent_plan.exists():
        reasons.append("Invariant 8 FAIL: Workspace parent plan.md missing")

    # 9. Archive integrity check
    archive_file = repo_root / ARCHIVE_DIR_REL / f"{branch_slug}.json"
    archive_index_path = repo_root / ARCHIVE_INDEX_REL
    if not archive_file.exists():
        reasons.append(f"Invariant 9 FAIL: Branch closure metadata missing at {archive_file.relative_to(repo_root)}")
    else:
        try:
            arch_data = json.loads(archive_file.read_text(encoding="utf-8"))
            if arch_data.get("branch_slug") != branch_slug:
                reasons.append(f"Invariant 9 FAIL: Closure metadata branch slug mismatch in {archive_file.relative_to(repo_root)}")
        except Exception as e:
            reasons.append(f"Invariant 9 FAIL: Malformed closure metadata: {e}")

    if not archive_index_path.exists():
        reasons.append(f"Invariant 9 FAIL: Archive index missing at {archive_index_path.relative_to(repo_root)}")
    else:
        try:
            idx_data = json.loads(archive_index_path.read_text(encoding="utf-8"))
            if branch_slug not in idx_data.get("archived_branches", {}):
                reasons.append(f"Invariant 9 FAIL: Branch {branch_slug} not indexed in central archive index")
        except Exception as e:
            reasons.append(f"Invariant 9 FAIL: Malformed archive index: {e}")

    all_passed = len(reasons) == 0
    return all_passed, reasons


def compute_and_validate_deletion_set(repo_root, branch_slug):
    repo_root = Path(repo_root).resolve()
    work_dir = repo_root / "ai" / "work" / branch_slug

    if not is_safe_path(work_dir, repo_root) or not work_dir.exists():
        return None, [f"Invalid or missing workspace directory: {work_dir}"]

    deletion_set = []
    errors = []

    manifest_data, err = load_manifest(work_dir, repo_root)
    if err or not manifest_data:
        return None, [f"Cannot parse manifest for deletion set: {err}"]

    registered_map = {art.get("relative_path"): art for art in manifest_data.get("artifacts", []) if art.get("relative_path")}

    # Enumerate all files, symlinks, and directories inside work_dir
    all_items = []
    for root_p, dirs_p, files_p in os.walk(work_dir, topdown=False):
        for f in files_p:
            all_items.append(Path(root_p) / f)
        for d in dirs_p:
            all_items.append(Path(root_p) / d)

    for item in all_items:
        rel_p = normalize_rel_path(item, repo_root)

        # Path Safety check
        if not is_safe_path(item, repo_root) or not is_safe_path(item, work_dir):
            errors.append(f"Unsafe path traversal in deletion set candidate: {rel_p}")
            continue

        # Symlink escape check
        if item.is_symlink():
            try:
                target_p = item.resolve()
                if not is_safe_path(target_p, work_dir):
                    errors.append(f"Symlink escape detected: {rel_p} points outside workspace to {target_p}")
                    continue
            except Exception as e:
                errors.append(f"Broken or unsafe symlink: {rel_p} ({e})")
                continue

        if item.is_file() or item.is_symlink():
            filename = item.name
            if filename in PLATFORM_CONTROL_FILES:
                deletion_set.append({
                    "path": item,
                    "relative_path": rel_p,
                    "type": "FILE",
                    "ownership": "PLATFORM_GENERATED",
                    "rationale": "Recognized platform workspace control file"
                })
            elif rel_p in registered_map:
                art = registered_map[rel_p]
                owner = art.get("ownership_source", "UNKNOWN")
                if owner in VALID_AI_OWNERSHIP_SOURCES:
                    deletion_set.append({
                        "path": item,
                        "relative_path": rel_p,
                        "type": "FILE",
                        "ownership": owner,
                        "rationale": f"Registered AI artifact ({art.get('artifact_type', 'FILE')})"
                    })
                else:
                    errors.append(f"Protected file in deletion candidate set (owner={owner}): {rel_p}")
            else:
                errors.append(f"Unregistered file in deletion candidate set: {rel_p}")

        elif item.is_dir():
            deletion_set.append({
                "path": item,
                "relative_path": rel_p,
                "type": "DIRECTORY",
                "ownership": "PLATFORM_GENERATED",
                "rationale": "Workspace subdirectory"
            })

    if errors:
        return None, errors

    return deletion_set, []


def create_workspace_content_archive(repo_root, branch_slug, deletion_set):
    """
    Creates a recoverable content bundle containing base64 encoded raw bytes, relative paths, types,
    and SHA256 hashes for 100% of candidate items in deletion set.
    """
    repo_root = Path(repo_root).resolve()
    archive_dir = repo_root / ARCHIVE_DIR_REL
    archive_dir.mkdir(parents=True, exist_ok=True)

    bundle_items = []
    for item in deletion_set:
        rel_p = item["relative_path"]
        abs_p = Path(item["path"])

        if item["type"] == "FILE":
            if abs_p.is_symlink():
                target_str = os.readlink(abs_p)
                bundle_items.append({
                    "relative_path": rel_p,
                    "type": "SYMLINK",
                    "target": target_str
                })
            elif abs_p.is_file():
                try:
                    raw_bytes = abs_p.read_bytes()
                    b64_str = base64.b64encode(raw_bytes).decode("ascii")
                    sha256_hash = hashlib.sha256(raw_bytes).hexdigest()
                    bundle_items.append({
                        "relative_path": rel_p,
                        "type": "FILE",
                        "base64_content": b64_str,
                        "sha256": sha256_hash,
                        "file_size": len(raw_bytes)
                    })
                except Exception as e:
                    return None, f"Failed to read file contents for bundle: {rel_p} ({e})"

        elif item["type"] == "DIRECTORY":
            bundle_items.append({
                "relative_path": rel_p,
                "type": "DIRECTORY"
            })

    try:
        res_commit = _run_git(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root, capture_output=True, text=True
        )
        final_commit = res_commit.stdout.strip() if res_commit.returncode == 0 else "unknown"
    except Exception:
        final_commit = "unknown"

    bundle_payload = {
        "schema_version": MANIFEST_VERSION,
        "branch_slug": branch_slug,
        "created_at": get_now_utc_str(),
        "final_commit": final_commit,
        "items": bundle_items
    }

    bundle_file = archive_dir / f"{branch_slug}_bundle.json"
    atomic_write_json(bundle_file, bundle_payload)
    return bundle_file, None


def verify_workspace_content_archive(repo_root, branch_slug, deletion_set):
    """
    Verifies that the content bundle exists, contains 100% of candidate items, and base64 decoded SHA256 hashes match.
    """
    repo_root = Path(repo_root).resolve()
    bundle_file = repo_root / ARCHIVE_DIR_REL / f"{branch_slug}_bundle.json"

    if not bundle_file.exists():
        return False, f"Content archive bundle missing at {bundle_file.relative_to(repo_root)}"

    try:
        data = json.loads(bundle_file.read_text(encoding="utf-8"))
        items = data.get("items", [])
        item_map = {it.get("relative_path"): it for it in items if it.get("relative_path")}

        for cand in deletion_set:
            rel_p = cand["relative_path"]
            if rel_p not in item_map:
                return False, f"Deletion candidate item missing from content bundle: {rel_p}"

            bundle_item = item_map[rel_p]
            if cand["type"] == "FILE" and bundle_item.get("type") == "FILE":
                b64_content = bundle_item.get("base64_content", "")
                recorded_sha256 = bundle_item.get("sha256", "")
                decoded_bytes = base64.b64decode(b64_content.encode("ascii"))
                computed_hash = hashlib.sha256(decoded_bytes).hexdigest()

                if computed_hash != recorded_sha256:
                    return False, f"Bundle content SHA256 corruption detected for {rel_p}"

        return True, "Content archive bundle verified 100% complete"
    except Exception as e:
        return False, f"Failed to verify content archive bundle: {e}"


def restore_workspace_from_archive(repo_root, branch_slug):
    """
    Restores original workspace file contents byte-for-byte from verified content archive bundle.
    Re-creates directories, writes raw bytes, and verifies SHA256 hashes.
    """
    repo_root = Path(repo_root).resolve()
    bundle_file = repo_root / ARCHIVE_DIR_REL / f"{branch_slug}_bundle.json"

    if not bundle_file.exists():
        return False, 0, [f"Content archive bundle missing at {bundle_file.relative_to(repo_root)}"]

    try:
        data = json.loads(bundle_file.read_text(encoding="utf-8"))
        items = data.get("items", [])
    except Exception as e:
        return False, 0, [f"Failed to parse content bundle: {e}"]

    restored_count = 0
    errors = []

    # Sort items so directories are created first
    dirs_to_restore = [it for it in items if it.get("type") == "DIRECTORY"]
    files_to_restore = [it for it in items if it.get("type") in ["FILE", "SYMLINK"]]

    for d_it in dirs_to_restore:
        d_path = repo_root / d_it["relative_path"]
        try:
            d_path.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            errors.append(f"Failed to re-create directory {d_it['relative_path']}: {e}")

    for f_it in files_to_restore:
        f_path = repo_root / f_it["relative_path"]
        f_path.parent.mkdir(parents=True, exist_ok=True)

        if f_it.get("type") == "SYMLINK":
            try:
                if f_path.exists() or f_path.is_symlink():
                    f_path.unlink()
                os.symlink(f_it["target"], f_path)
                restored_count += 1
            except Exception as e:
                errors.append(f"Failed to restore symlink {f_it['relative_path']}: {e}")

        elif f_it.get("type") == "FILE":
            try:
                raw_bytes = base64.b64decode(f_it["base64_content"].encode("ascii"))
                f_path.write_bytes(raw_bytes)

                # Byte-for-byte SHA256 verification
                actual_hash = compute_file_sha256(f_path)
                expected_hash = f_it["sha256"]
                if actual_hash != expected_hash:
                    errors.append(f"Byte-for-byte SHA256 mismatch for restored file {f_it['relative_path']} (expected {expected_hash[:8]}, got {actual_hash[:8]})")
                else:
                    restored_count += 1
            except Exception as e:
                errors.append(f"Failed to restore file {f_it['relative_path']}: {e}")

    if errors:
        return False, restored_count, errors

    return True, restored_count, []


def cmd_scan(args, repo_root):
    artifacts = scan_repository_artifacts(repo_root)
    print("=== AI Artifact Scan Summary (Read-Only) ===")
    print(f"Total AI Artifacts Discovered: {len(artifacts)}")

    by_class = {}
    misplaced = []
    for a in artifacts:
        c = a["classification"]
        by_class[c] = by_class.get(c, 0) + 1
        if a["is_misplaced"]:
            misplaced.append(a["relative_path"])

    for c, count in sorted(by_class.items()):
        print(f"  • {c}: {count}")

    if misplaced:
        print(f"\n⚠️  Misplaced Audit Reports Found ({len(misplaced)}):")
        for m in misplaced:
            print(f"  • {m}")
    else:
        print("\n✅ No misplaced audit reports detected in root directory.")

    print("\nNote: Scan is strictly read-only. No manifests or files were created or modified.")
    return 0


def cmd_register(args, repo_root):
    repo_root = Path(repo_root).resolve()
    target_path = Path(args.path).resolve()

    if not is_safe_path(target_path, repo_root):
        print(f"Error: Path traversal or unsafe path rejected: {args.path}")
        return 1

    if not target_path.exists():
        print(f"Error: Target file does not exist: {args.path}")
        return 1

    rel_p = normalize_rel_path(target_path, repo_root)

    if not rel_p.startswith("ai/work/"):
        print(f"Error: Artifact registration requires workspace relative path under ai/work/<branch-slug>/: {rel_p}")
        return 1

    parts = rel_p.split("/")
    branch_slug = parts[2]
    work_dir = repo_root / "ai" / "work" / branch_slug

    manifest, err = load_manifest(work_dir, repo_root)
    if err or not manifest:
        manifest = init_empty_manifest(branch_slug)

    classification = args.classification or classify_artifact_path(rel_p)
    art_type = args.type or classify_artifact_type(rel_p)
    now_str = get_now_utc_str()

    requested_owner = args.owner
    if requested_owner and requested_owner not in VALID_OWNERSHIP_SOURCES:
        print(f"Error: Invalid ownership source '{requested_owner}'. Must be one of {VALID_OWNERSHIP_SOURCES}")
        return 1

    # Verify execution or platform provenance
    is_prov_valid, prov_owner, prov_rationale = verify_execution_provenance(work_dir, rel_p, args.task_id)

    if requested_owner in VALID_AI_OWNERSHIP_SOURCES and not is_prov_valid:
        print(f"Error: Cannot register {rel_p} as '{requested_owner}': {prov_rationale}. Defaulting to UNKNOWN.")
        final_owner = "UNKNOWN"
    elif requested_owner:
        final_owner = requested_owner
    elif is_prov_valid:
        final_owner = prov_owner
    else:
        final_owner = "UNKNOWN"

    content_hash = compute_file_sha256(target_path)

    existing = next((a for a in manifest["artifacts"] if a["relative_path"] == rel_p), None)
    if existing:
        current_owner = existing.get("ownership_source", "UNKNOWN")
        if current_owner in ["DEVELOPER_OWNED", "UNKNOWN"] and not is_prov_valid:
            final_owner = current_owner

        existing["updated_at"] = now_str
        existing["classification"] = classification
        existing["artifact_type"] = art_type
        existing["ownership_source"] = final_owner
        existing["content_sha256"] = content_hash
        existing["lifecycle_status"] = args.status or existing.get("lifecycle_status", "ACTIVE")
    else:
        art_id = f"art-{len(manifest['artifacts']) + 1:03d}"
        manifest["artifacts"].append({
            "artifact_id": art_id,
            "relative_path": rel_p,
            "artifact_type": art_type,
            "classification": classification,
            "owning_branch": branch_slug,
            "owning_task_id": args.task_id,
            "ownership_source": final_owner,
            "content_sha256": content_hash,
            "created_at": now_str,
            "updated_at": now_str,
            "lifecycle_status": args.status or "ACTIVE",
            "commit_ref": args.commit,
            "eligibility": "ACTIVE_RETENTION",
            "rationale": f"Registered via manage_ai_artifacts CLI ({prov_rationale})"
        })

    manifest["updated_at"] = now_str
    manifest_path = work_dir / MANIFEST_FILE_NAME
    atomic_write_json(manifest_path, manifest)
    print(f"✅ Registered artifact {rel_p} in {normalize_rel_path(manifest_path, repo_root)} (owner={final_owner})")
    return 0


def validate_artifacts(repo_root):
    errors = []
    warnings = []
    repo_root = Path(repo_root).resolve()

    work_base = repo_root / "ai" / "work"
    if not work_base.exists():
        return errors, warnings

    for item in work_base.iterdir():
        if item.is_dir() and not item.name.startswith(".") and item.name != "archive":
            branch_slug = item.name
            manifest_path = item / MANIFEST_FILE_NAME
            folder_rel = normalize_rel_path(item, repo_root)
            if not manifest_path.exists():
                warnings.append(f"Unregistered workspace at {folder_rel} (missing manifest.json)")
                continue

            manifest, err = load_manifest(item, repo_root)
            manifest_rel = normalize_rel_path(manifest_path, repo_root)
            if err:
                errors.append(f"Malformed manifest at {manifest_rel}: {err}")
                continue

            registered_paths = set()
            for art in manifest.get("artifacts", []):
                rel_p = art.get("relative_path")
                if not rel_p:
                    errors.append(f"Manifest entry in {manifest_rel} missing relative_path")
                    continue

                if rel_p in registered_paths:
                    errors.append(f"Duplicate registration for {rel_p} in {manifest_rel}")
                registered_paths.add(rel_p)

                abs_art_p = repo_root / rel_p
                if not abs_art_p.exists():
                    warnings.append(f"Registered artifact file missing on disk: {rel_p}")

                if not is_safe_path(abs_art_p, repo_root):
                    errors.append(f"Path traversal or unsafe path registered in manifest: {rel_p}")

    # Check for loose root audit files
    for f in repo_root.glob("*.md"):
        if f.name.endswith("AUDIT.md") or "AUDIT" in f.name:
            warnings.append(f"Unregistered loose audit document found in repository root: {normalize_rel_path(f, repo_root)}")

    return errors, warnings


def cmd_validate(args, repo_root):
    errors, warnings = validate_artifacts(repo_root)
    print("=== AI Artifact Validation Report ===")
    if warnings:
        print("\nWarnings:")
        for w in warnings:
            print(f"  • {w}")

    if errors:
        print("\n❌ Errors:")
        for e in errors:
            print(f"  • {e}")
        return 1
    else:
        print("\n🎉 Artifact Validation PASSED: All schemas and registrations valid!")
        return 0


def cmd_promote(args, repo_root):
    repo_root = Path(repo_root).resolve()
    src_p = Path(args.source).resolve()

    if not is_safe_path(src_p, repo_root) or not src_p.exists():
        print(f"Error: Source file does not exist or is unsafe: {args.source}")
        return 1

    rel_src = normalize_rel_path(src_p, repo_root)
    dest_rel = args.destination.replace("\\", "/")

    if not any(dest_rel.startswith(p) for p in PERMANENT_PREFIXES):
        print(f"Error: Promotion destination must reside in permanent documentation directory ({PERMANENT_PREFIXES}): {dest_rel}")
        return 1

    dest_p = repo_root / dest_rel
    if not is_safe_path(dest_p, repo_root):
        print(f"Error: Destination path is unsafe: {args.destination}")
        return 1

    if dest_p.exists():
        print(f"Error: Destination file already exists at {dest_rel}. Overwriting permanent documentation is forbidden. Update/merge manually.")
        return 1

    dest_p.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_p, dest_p)
    print(f"✅ Promoted {rel_src} -> {dest_rel}")

    # Update source workspace manifest if available
    if rel_src.startswith("ai/work/"):
        parts = rel_src.split("/")
        branch_slug = parts[2]
        work_dir = repo_root / "ai" / "work" / branch_slug
        manifest, err = load_manifest(work_dir, repo_root)
        if manifest:
            for art in manifest.get("artifacts", []):
                if art["relative_path"] == rel_src:
                    art["lifecycle_status"] = "PROMOTED"
                    art["promoted_to"] = dest_rel
                    art["updated_at"] = get_now_utc_str()
            atomic_write_json(work_dir / MANIFEST_FILE_NAME, manifest)

    return 0


def cmd_archive(args, repo_root):
    repo_root = Path(repo_root).resolve()
    branch_slug = args.branch
    work_dir = repo_root / "ai" / "work" / branch_slug

    if not work_dir.exists():
        print(f"Error: Work folder does not exist for branch slug: {branch_slug}")
        return 1

    if validate_platform_state:
        spec_file = work_dir / "spec.json"
        strict_mode = spec_file.exists()
        closure_res = validate_platform_state.validate_acceptance_criteria_closure(repo_root, branch_slug, strict_mode=strict_mode)
        if not closure_res["success"] or closure_res["outcome"] == "FAIL":
            print(f"Error: Archival blocked by Acceptance Criteria Closure failure for {branch_slug}:")
            for err in closure_res.get("errors", []):
                print(f"  • {err}")
            return 1
        print(f"✅ Acceptance Criteria Closure verified for archival: outcome = {closure_res['outcome']}")

    manifest, err = load_manifest(work_dir, repo_root)
    if err or not manifest:
        print(f"Error: Manifest missing or invalid for workspace {branch_slug}: {err}")
        return 1

    # Verify branch head commit
    try:
        res_commit = _run_git(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root, capture_output=True, text=True, check=True
        )
        final_commit = res_commit.stdout.strip()
    except Exception:
        final_commit = "unknown"

    archive_dir = repo_root / ARCHIVE_DIR_REL
    archive_dir.mkdir(parents=True, exist_ok=True)

    closure_meta = {
        "branch_slug": branch_slug,
        "archived_at": get_now_utc_str(),
        "final_commit": final_commit,
        "summary": args.summary or f"Archived workspace for {branch_slug}",
        "manifest_snapshot": manifest
    }

    closure_file = archive_dir / f"{branch_slug}.json"
    atomic_write_json(closure_file, closure_meta)

    # Update central archive index
    index_file = repo_root / ARCHIVE_INDEX_REL
    if index_file.exists():
        try:
            index_data = json.loads(index_file.read_text(encoding="utf-8"))
        except Exception:
            index_data = {"schema_version": MANIFEST_VERSION, "archived_branches": {}}
    else:
        index_data = {"schema_version": MANIFEST_VERSION, "archived_branches": {}}

    index_data["archived_branches"][branch_slug] = {
        "archived_at": closure_meta["archived_at"],
        "final_commit": final_commit,
        "metadata_file": normalize_rel_path(closure_file, repo_root)
    }

    atomic_write_json(index_file, index_data)
    print(f"✅ Successfully created closure metadata and updated archive index for {branch_slug}")
    prune_res = prune_archived_bundles(repo_root, dry_run=False)
    if prune_res.get("pruned"):
        print(f"🧹 Pruned {len(prune_res['pruned'])} expired archived bundle(s) per retention policy.")
    return 0


def _parse_iso_utc_safe(ts_str):
    if not ts_str or not isinstance(ts_str, str):
        return None
    cleaned = ts_str.strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z") or cleaned.endswith("z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        else:
            dt = dt.astimezone(datetime.timezone.utc)
        return dt
    except Exception:
        return None


def _probe_lock_unheld_safe(lock_path):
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


def _is_commit_ancestor_of_branch(repo_root, commit_sha, target_branch):
    if not commit_sha or not isinstance(commit_sha, str):
        return False
    sha_clean = commit_sha.strip()
    if not sha_clean or sha_clean.lower() == "unknown":
        return False
    try:
        res_cat = _run_git(
            ["git", "cat-file", "-t", sha_clean],
            cwd=repo_root,
            capture_output=True,
            text=True,
        )
        if res_cat.returncode != 0 or res_cat.stdout.strip() != "commit":
            return False
        res_anc = _run_git(
            ["git", "merge-base", "--is-ancestor", sha_clean, target_branch],
            cwd=repo_root,
            capture_output=True,
            text=True,
        )
        return res_anc.returncode == 0
    except Exception:
        return False


def prune_archived_bundles(repo_root, retention_config=None, dry_run=False, target_branch=None):
    """
    Enforces bounded retention (max_archived_bundles, retention_max_age_days) on
    ai/work/archive/ bundles with atomic index.json updates.
    Fails closed when archive index, git integration, lock state, age, or reference
    status is uncertain, and preserves active, unmerged, pinned, or referenced archives.
    When dry_run=True, performs zero filesystem writes.
    """
    summary = {"pruned": [], "preserved": [], "errors": [], "dry_run": bool(dry_run)}
    repo_root = Path(repo_root).resolve()
    archive_dir = repo_root / ARCHIVE_DIR_REL
    index_file = repo_root / ARCHIVE_INDEX_REL

    if not archive_dir.exists():
        return summary

    ret_cfg = retention_config
    resolved_target = target_branch
    nested_dir_name = ".worktrees"
    cfg_path = repo_root / "ai" / "project" / "config.json"
    if cfg_path.exists():
        try:
            cfg = load_project_config(repo_root)
            if ret_cfg is None:
                ret_cfg = cfg.cleanup.retention
            if not resolved_target:
                resolved_target = cfg.project.default_branch
            nested_dir_name = cfg.worktree.nested_dir.strip("/") or ".worktrees"
        except ProjectContractError as e:
            summary["errors"].append(f"ERR_ARCHIVE_RETENTION_CONFIG_INVALID: {e}")
            return summary

    if ret_cfg is None:
        ret_cfg = RetentionConfig()
    if not resolved_target:
        resolved_target = "main"

    # Fail closed if git repository or target branch ancestry context cannot be verified
    try:
        res_target = _run_git(
            ["git", "rev-parse", "--verify", resolved_target],
            cwd=repo_root,
            capture_output=True,
            text=True,
        )
        if res_target.returncode != 0:
            summary["errors"].append(f"ERR_ARCHIVE_RETENTION_TARGET_UNRESOLVED: Target branch '{resolved_target}' unresolved")
            return summary
    except Exception as e:
        summary["errors"].append(f"ERR_ARCHIVE_RETENTION_GIT_UNAVAILABLE: {e}")
        return summary

    # Fail closed if index.json exists and is corrupt/unreadable
    index_data = None
    if index_file.exists():
        try:
            parsed_idx = json.loads(index_file.read_text(encoding="utf-8"))
            if not isinstance(parsed_idx, dict) or not isinstance(parsed_idx.get("archived_branches", {}), dict):
                summary["errors"].append("ERR_ARCHIVE_INDEX_MALFORMED: index.json lacks valid archived_branches object")
                return summary
            index_data = parsed_idx
        except Exception as e:
            summary["errors"].append(f"ERR_ARCHIVE_INDEX_CORRUPT: Failed parsing index.json: {e}")
            return summary

    # Fail closed if git worktrees cannot be inspected
    try:
        res_wt = _run_git(
            ["git", "worktree", "list", "--porcelain"],
            cwd=repo_root,
            capture_output=True,
            text=True,
        )
        if res_wt.returncode != 0:
            summary["errors"].append("ERR_ARCHIVE_RETENTION_WORKTREE_INSPECTION_FAILED")
            return summary
    except Exception as e:
        summary["errors"].append(f"ERR_ARCHIVE_RETENTION_WORKTREE_INSPECTION_FAILED: {e}")
        return summary

    active_worktrees = parse_git_worktrees(repo_root)
    local_branches = set()
    try:
        res_br = _run_git(
            ["git", "branch", "--format=%(refname:short)"],
            cwd=repo_root,
            capture_output=True,
            text=True,
        )
        if res_br.returncode != 0:
            summary["errors"].append("ERR_ARCHIVE_RETENTION_BRANCH_INSPECTION_FAILED")
            return summary
        local_branches = {b.strip() for b in res_br.stdout.splitlines() if b.strip()}
    except Exception as e:
        summary["errors"].append(f"ERR_ARCHIVE_RETENTION_BRANCH_INSPECTION_FAILED: {e}")
        return summary

    # Inspect active ai/work workspaces and scheduler run states (fail closed on lock/corrupt state)
    work_base = repo_root / "ai" / "work"
    active_work_slugs = set()
    protected_by_state_slugs = set()
    if work_base.exists():
        for w_dir in work_base.iterdir():
            if not w_dir.is_dir() or w_dir.name.startswith(".") or w_dir.name == "archive":
                continue
            slug = w_dir.name
            active_work_slugs.add(slug)
            for lock_f in list(w_dir.glob("*.lock")):
                if not _probe_lock_unheld_safe(lock_f):
                    summary["errors"].append(f"ERR_ARCHIVE_RETENTION_ACTIVE_LOCK: Lock held at {normalize_rel_path(lock_f, repo_root)}")
                    return summary
            for st_f in list(w_dir.glob(".scheduler_state.json")) + list(w_dir.glob("scheduler_run_*.json")):
                try:
                    st_data = json.loads(st_f.read_text(encoding="utf-8"))
                    if not isinstance(st_data, dict):
                        summary["errors"].append(f"ERR_ARCHIVE_RETENTION_UNCERTAIN_STATE: {normalize_rel_path(st_f, repo_root)}")
                        return summary
                    if st_data.get("scheduler_status") != "COMPLETED":
                        protected_by_state_slugs.add(slug)
                    for t_info in (st_data.get("task_states") or {}).values():
                        if isinstance(t_info, dict):
                            if (
                                t_info.get("internal_state") not in ("SUCCEEDED", "VERIFIED_INTEGRATED", "CANCELLED")
                                or t_info.get("cleanup_status") in ("CLEANUP_IN_PROGRESS", "CLEANUP_PENDING", "CLEANUP_NEEDS_REVIEW")
                            ):
                                protected_by_state_slugs.add(slug)
                except Exception as e:
                    summary["errors"].append(f"ERR_ARCHIVE_RETENTION_CORRUPT_STATE: {normalize_rel_path(st_f, repo_root)}: {e}")
                    return summary

    max_bundles = max(1, int(ret_cfg.max_archived_bundles))
    max_age_days = max(1, int(ret_cfg.retention_max_age_days))
    cutoff_dt = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=max_age_days)

    archived_branches_map = (index_data or {}).get("archived_branches", {})
    bundle_files = sorted(archive_dir.glob("*_bundle.json"), key=lambda p: p.name)
    eligible = []

    for bundle_path in bundle_files:
        if not bundle_path.is_file():
            continue
        branch_slug = bundle_path.name[:-len("_bundle.json")]
        closure_path = archive_dir / f"{branch_slug}.json"
        idx_entry = archived_branches_map.get(branch_slug)

        if branch_slug in active_work_slugs or branch_slug in protected_by_state_slugs:
            summary["preserved"].append({"branch_slug": branch_slug, "reason": "active_workspace_or_state"})
            continue

        # Check active worktree references
        wt_referenced = False
        for wt in active_worktrees:
            wt_br = wt.get("branch", "")
            wt_p = wt.get("path", "").replace("\\", "/")
            if (
                wt_br == branch_slug
                or wt_br.startswith(f"worktree/{branch_slug}/")
                or f"{nested_dir_name}/{branch_slug}" in wt_p
            ):
                wt_referenced = True
                break
        if wt_referenced:
            summary["preserved"].append({"branch_slug": branch_slug, "reason": "active_worktree_reference"})
            continue

        # Parse bundle metadata
        try:
            b_data = json.loads(bundle_path.read_text(encoding="utf-8"))
        except Exception as e:
            summary["preserved"].append({"branch_slug": branch_slug, "reason": f"corrupt_bundle_json:{e}"})
            continue
        if not isinstance(b_data, dict) or b_data.get("branch_slug") != branch_slug:
            summary["preserved"].append({"branch_slug": branch_slug, "reason": "bundle_slug_mismatch"})
            continue
        if b_data.get("pinned") or b_data.get("protected") or b_data.get("recovery_relevant"):
            summary["preserved"].append({"branch_slug": branch_slug, "reason": "explicitly_protected"})
            continue

        # Parse optional closure metadata and validate consistency
        c_data = None
        if closure_path.exists():
            try:
                c_data = json.loads(closure_path.read_text(encoding="utf-8"))
                if not isinstance(c_data, dict) or c_data.get("branch_slug") != branch_slug:
                    summary["preserved"].append({"branch_slug": branch_slug, "reason": "closure_slug_mismatch"})
                    continue
                if c_data.get("pinned") or c_data.get("protected") or c_data.get("recovery_relevant"):
                    summary["preserved"].append({"branch_slug": branch_slug, "reason": "closure_explicitly_protected"})
                    continue
            except Exception as e:
                summary["preserved"].append({"branch_slug": branch_slug, "reason": f"corrupt_closure_json:{e}"})
                continue

        if isinstance(idx_entry, dict):
            if idx_entry.get("pinned") or idx_entry.get("protected") or idx_entry.get("recovery_relevant"):
                summary["preserved"].append({"branch_slug": branch_slug, "reason": "index_explicitly_protected"})
                continue
            meta_rel = idx_entry.get("metadata_file")
            if meta_rel:
                meta_p = (repo_root / str(meta_rel)).resolve()
                if not is_safe_path(meta_p, archive_dir):
                    summary["preserved"].append({"branch_slug": branch_slug, "reason": "unsafe_index_metadata_path"})
                    continue

        # Verify integration commit ancestry & unmerged branch checks (fail closed)
        commits_seen = set()
        for src_obj in (b_data, c_data, idx_entry):
            if isinstance(src_obj, dict) and src_obj.get("final_commit"):
                commits_seen.add(str(src_obj["final_commit"]).strip())

        if not commits_seen or len(commits_seen) != 1:
            summary["preserved"].append({"branch_slug": branch_slug, "reason": "uncertain_or_conflicting_final_commit"})
            continue

        final_commit = next(iter(commits_seen))
        if not _is_commit_ancestor_of_branch(repo_root, final_commit, resolved_target):
            summary["preserved"].append({"branch_slug": branch_slug, "reason": "unmerged_or_unverified_commit"})
            continue

        if branch_slug in local_branches:
            if not _is_commit_ancestor_of_branch(repo_root, branch_slug, resolved_target):
                summary["preserved"].append({"branch_slug": branch_slug, "reason": "unmerged_local_branch"})
                continue

        # Parse timestamp (fail closed on uncertain age)
        ts_dt = _parse_iso_utc_safe(b_data.get("created_at"))
        if ts_dt is None and isinstance(c_data, dict):
            ts_dt = _parse_iso_utc_safe(c_data.get("archived_at"))
        if ts_dt is None and isinstance(idx_entry, dict):
            ts_dt = _parse_iso_utc_safe(idx_entry.get("archived_at"))
        if ts_dt is None:
            summary["preserved"].append({"branch_slug": branch_slug, "reason": "uncertain_timestamp"})
            continue

        eligible.append((ts_dt, branch_slug, bundle_path, closure_path))

    to_prune = []
    remaining = []
    for item in eligible:
        ts_dt, branch_slug, bundle_path, closure_path = item
        if ts_dt < cutoff_dt:
            to_prune.append(item)
        else:
            remaining.append(item)

    if len(remaining) > max_bundles:
        remaining.sort(key=lambda x: (x[0], x[1]))
        excess = len(remaining) - max_bundles
        to_prune.extend(remaining[:excess])
        for _, slug, _, _ in remaining[excess:]:
            summary["preserved"].append({"branch_slug": slug, "reason": "within_retention_limit"})
    else:
        for _, slug, _, _ in remaining:
            summary["preserved"].append({"branch_slug": slug, "reason": "within_retention_limit"})

    if not to_prune:
        return summary

    if dry_run:
        for _, branch_slug, bundle_path, closure_path in to_prune:
            files = [normalize_rel_path(bundle_path, repo_root)]
            if closure_path.exists():
                files.append(normalize_rel_path(closure_path, repo_root))
            summary["pruned"].append({"branch_slug": branch_slug, "files": files, "dry_run": True})
        return summary

    # Update index.json atomically FIRST to prevent dangling references on crash
    pruned_slugs = {item[1] for item in to_prune}
    if index_file.exists() and index_data is not None:
        branches_dict = dict(index_data.get("archived_branches", {}))
        changed = False
        for slug in pruned_slugs:
            if slug in branches_dict:
                del branches_dict[slug]
                changed = True
        if changed:
            index_data["archived_branches"] = branches_dict
            atomic_write_json(index_file, index_data)

    for _, branch_slug, bundle_path, closure_path in to_prune:
        deleted_files = []
        for target_p in (bundle_path, closure_path):
            if target_p.exists() and target_p.is_file():
                try:
                    target_p.unlink()
                    deleted_files.append(normalize_rel_path(target_p, repo_root))
                except Exception as del_err:
                    summary["errors"].append(f"Failed deleting {target_p.name}: {del_err}")
        summary["pruned"].append({"branch_slug": branch_slug, "files": deleted_files})

    return summary


def cmd_prune(args, repo_root):
    repo_root = Path(repo_root).resolve()
    if getattr(args, "dry_run", False) and getattr(args, "execute", False):
        print("Error: --dry-run and --execute cannot both be specified.", file=sys.stderr)
        return 1
    dry_run = bool(getattr(args, "dry_run", False) or not getattr(args, "execute", False))
    res = prune_archived_bundles(repo_root, dry_run=dry_run, target_branch=getattr(args, "target_branch", None))
    print(f"=== Archive Retention Prune ({'DRY-RUN' if dry_run else 'EXECUTE'}) ===")
    print(f"Pruned: {len(res['pruned'])} | Preserved: {len(res['preserved'])} | Errors: {len(res['errors'])}")
    for err in res["errors"]:
        print(f"  ❌ {err}")
    return 1 if res["errors"] else 0


def cmd_restore(args, repo_root):
    repo_root = Path(repo_root).resolve()
    branch_slug = args.branch

    print(f"=== Restoring Workspace for Branch: {branch_slug} ===")
    ok, count, errors = restore_workspace_from_archive(repo_root, branch_slug)

    if not ok:
        print(f"\n❌ Restoration FAILED ({len(errors)} issue(s)):")
        for err in errors:
            print(f"  • {err}")
        return 1

    print(f"\n🎉 Workspace successfully restored byte-for-byte from archive: {count} file(s) verified.")
    return 0


def cmd_cleanup(args, repo_root):
    repo_root = Path(repo_root).resolve()
    branch_slug = args.branch
    work_dir = repo_root / "ai" / "work" / branch_slug

    if getattr(args, "dry_run", False) and getattr(args, "execute", False):
        print("Error: --dry-run and --execute cannot both be specified.", file=sys.stderr)
        return 1

    if not work_dir.exists():
        print(f"Workspace {branch_slug} does not exist.")
        return 0

    dry_run = bool(getattr(args, "dry_run", False) or not getattr(args, "execute", False))

    print(f"=== Evaluating Workspace Cleanup for: {branch_slug} ===")
    print(f"Execution Mode: {'DRY-RUN (Safe Simulation)' if dry_run else 'EXECUTE (Actual Removal)'}")

    passed, reasons = check_nine_safety_invariants(repo_root, branch_slug, args.target_branch)
    if not passed:
        print(f"\n⚠️  Cleanup BLOCKED for {branch_slug}: Safety invariants failed ({len(reasons)} issue(s)):")
        for r in reasons:
            print(f"  • {r}")
        print("\nStatus set to: NEEDS_REVIEW. Workspace PRESERVED.")
        return 1

    deletion_set, del_errors = compute_and_validate_deletion_set(repo_root, branch_slug)
    if del_errors or not deletion_set:
        print(f"\n⚠️  Cleanup BLOCKED for {branch_slug}: Deletion-set validation failed:")
        for err in del_errors:
            print(f"  • {err}")
        print("\nStatus set to: NEEDS_REVIEW. Workspace PRESERVED.")
        return 1

    print(f"\n✅ All 9 Safety Invariants & Deletion-Set Validation PASSED! Candidate items: {len(deletion_set)}")

    if dry_run:
        proposed_bundle = f"{ARCHIVE_DIR_REL}/{branch_slug}_bundle.json"
        print("\n=== Proposed Deletion Set (Dry-Run Output) ===")
        for item in deletion_set:
            print(f"  • [{item['type']}] {item['relative_path']} — Rationale: {item['rationale']}")
        print(f"\nPlanned Recoverable Content Bundle (Not Written): {proposed_bundle}")
        print("[DRY-RUN COMPLETE]: Zero filesystem writes performed and no files were deleted. To perform actual removal, rerun command with --execute.")
        return 0

    # Create & verify recoverable content bundle before unlinking (only in --execute mode)
    bundle_p, bundle_err = create_workspace_content_archive(repo_root, branch_slug, deletion_set)
    if bundle_err or not bundle_p:
        print(f"\n⚠️  Cleanup BLOCKED: Content archive bundle creation failed: {bundle_err}")
        print("\nStatus set to: NEEDS_REVIEW. Workspace PRESERVED.")
        return 1

    verify_ok, verify_msg = verify_workspace_content_archive(repo_root, branch_slug, deletion_set)
    if not verify_ok:
        print(f"\n⚠️  Cleanup BLOCKED: Content archive bundle verification failed: {verify_msg}")
        print("\nStatus set to: NEEDS_REVIEW. Workspace PRESERVED.")
        return 1

    # Revalidate immediately before actual deletion
    re_passed, re_reasons = check_nine_safety_invariants(repo_root, branch_slug, args.target_branch)
    if not re_passed:
        print("\n⚠️  Cleanup BLOCKED during pre-deletion revalidation:")
        for r in re_reasons:
            print(f"  • {r}")
        return 1

    # Execute safe bottom-up removal with automatic restoration on error
    files_to_remove = [item for item in deletion_set if item["type"] == "FILE"]
    dirs_to_remove = sorted([item for item in deletion_set if item["type"] == "DIRECTORY"], key=lambda x: len(Path(x["path"]).parts), reverse=True)
    unlinked_files = []

    try:
        for f_item in files_to_remove:
            f_path = Path(f_item["path"])
            if f_path.is_symlink() or f_path.is_file():
                f_path.unlink()
                unlinked_files.append(f_item["relative_path"])

        for d_item in dirs_to_remove:
            d_path = Path(d_item["path"])
            if d_path.exists() and d_path.is_dir() and not any(d_path.iterdir()):
                d_path.rmdir()

        if work_dir.exists() and not any(work_dir.iterdir()):
            work_dir.rmdir()

        print(f"\n🗑️  Successfully executed bottom-up cleanup of workspace: {normalize_rel_path(work_dir, repo_root)}")
        prune_archived_bundles(repo_root, dry_run=False, target_branch=args.target_branch)
        return 0
    except Exception as e:
        print(f"\n⚠️  Deletion error encountered during unlinking: {e}")
        print("Initiating immediate byte-for-byte workspace restoration from archive bundle...")
        rest_ok, rest_count, rest_errs = restore_workspace_from_archive(repo_root, branch_slug)
        if rest_ok:
            print(f"✅ Workspace successfully restored byte-for-byte: {rest_count} file(s) verified.")
        else:
            print(f"❌ Restoration errors encountered: {rest_errs}")
        print("\nStatus set to: NEEDS_REVIEW. Workspace PRESERVED.")
        return 1


def cmd_report(args, repo_root):
    artifacts = scan_repository_artifacts(repo_root)
    errors, warnings = validate_artifacts(repo_root)

    print("=== Engineering Platform v2.2.0 Artifact Lifecycle Report ===")
    print(f"Repository Root: {repo_root}")
    print(f"Total Discovered Artifacts: {len(artifacts)}")
    print(f"Validation Errors: {len(errors)}")
    print(f"Validation Warnings: {len(warnings)}")

    if warnings:
        print("\nActive Warnings:")
        for w in warnings:
            print(f"  • {w}")

    if errors:
        print("\nActive Errors:")
        for e in errors:
            print(f"  • {e}")

    return 0


def main():
    parser = argparse.ArgumentParser(description="AI Artifact Lifecycle Manager")
    parser.add_argument("--repo-root", type=str, help="Repository root directory")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # scan
    p_scan = subparsers.add_parser("scan", help="Scan repository for AI artifacts (read-only)")
    p_scan.add_argument("--dry-run", action="store_true", help="Dry-run mode (scan is always read-only)")

    # register
    p_reg = subparsers.add_parser("register", help="Register an artifact in workspace manifest")
    p_reg.add_argument("--path", required=True, help="Relative or absolute path to file")
    p_reg.add_argument("--classification", choices=["PERMANENT", "ACTIVE", "ARCHIVAL", "TEMPORARY"])
    p_reg.add_argument("--type", choices=["PLAN", "SUBTASK_PLAN", "HANDOFF", "TELEMETRY", "AUDIT_REPORT", "DECISION_RECORD", "PERMANENT_DOC", "TEMPORARY_SCRATCH"])
    p_reg.add_argument("--owner", choices=list(VALID_OWNERSHIP_SOURCES), help="Ownership source")
    p_reg.add_argument("--task-id", help="Owning subtask ID")
    p_reg.add_argument("--status", help="Lifecycle status")
    p_reg.add_argument("--commit", help="Associated commit ref")

    # validate
    p_val = subparsers.add_parser("validate", help="Validate manifests and artifact rules")

    # promote
    p_prom = subparsers.add_parser("promote", help="Promote documentation to permanent location")
    p_prom.add_argument("--source", required=True, help="Source document path")
    p_prom.add_argument("--destination", required=True, help="Permanent destination path (e.g. ai/project/decisions/0006-title.md)")

    # archive
    p_arch = subparsers.add_parser("archive", help="Archive a completed branch workspace")
    p_arch.add_argument("--branch", required=True, help="Branch slug name")
    p_arch.add_argument("--summary", help="Concise closure summary")

    # restore
    p_rest = subparsers.add_parser("restore", help="Restore workspace byte-for-byte from archive bundle")
    p_rest.add_argument("--branch", required=True, help="Branch slug name")

    # cleanup
    p_clean = subparsers.add_parser("cleanup", help="Safely clean up eligible branch workspace")
    p_clean.add_argument("--branch", required=True, help="Branch slug name")
    p_clean.add_argument("--target-branch", default=None, help="Target merge branch (defaults to project.default_branch)")
    p_clean.add_argument("--dry-run", action="store_true", help="Simulate cleanup without any filesystem writes (default)")
    p_clean.add_argument("--execute", action="store_true", help="Execute actual removal (default is dry-run)")

    # prune
    p_prune = subparsers.add_parser("prune", help="Prune expired archive bundles per configured retention bounds")
    p_prune.add_argument("--target-branch", default=None, help="Target merge branch (defaults to project.default_branch)")
    p_prune.add_argument("--dry-run", action="store_true", help="Simulate pruning without modifying archive files (default)")
    p_prune.add_argument("--execute", action="store_true", help="Execute bounded pruning of eligible archives")

    # report
    p_rep = subparsers.add_parser("report", help="Print lifecycle summary report")

    args = parser.parse_args()
    repo_root = get_git_root(args.repo_root)

    if args.command == "scan":
        sys.exit(cmd_scan(args, repo_root))
    elif args.command == "register":
        sys.exit(cmd_register(args, repo_root))
    elif args.command == "validate":
        sys.exit(cmd_validate(args, repo_root))
    elif args.command == "promote":
        sys.exit(cmd_promote(args, repo_root))
    elif args.command == "archive":
        sys.exit(cmd_archive(args, repo_root))
    elif args.command == "restore":
        sys.exit(cmd_restore(args, repo_root))
    elif args.command == "cleanup":
        sys.exit(cmd_cleanup(args, repo_root))
    elif args.command == "prune":
        sys.exit(cmd_prune(args, repo_root))
    elif args.command == "report":
        sys.exit(cmd_report(args, repo_root))


if __name__ == "__main__":
    main()
