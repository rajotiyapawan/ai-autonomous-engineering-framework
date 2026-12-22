# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Engineering Platform v2.1.0 — Autonomous Worker Execution Runner & Execution Adapter Framework

Bridges TaskScheduler ready_queue and completion of independently committed worker subtasks.
Executes subtasks in isolated Git worktrees using a configured WorkerExecutionAdapter,
enforces timeouts, process termination confirmation, verification command gates, and commit handoffs,
while maintaining strict coordinator isolation (never merges into coordinator branch).
"""

import concurrent.futures
import datetime
import hashlib
import hmac
import json
import logging
import ntpath
import os
import re
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path, PureWindowsPath
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

REPO_PKG_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_PKG_ROOT))

from scripts.materialize_plan import PlanMaterializerError, validate_subtask_id
from scripts.project_contract import ProjectConfig, ProjectContractError, load_project_config
from scripts.schedule_task_dag import (
    _get_or_provision_approval_key,
    compute_event_id,
    compute_payload_hash,
    parse_subtask_plan_metadata_full,
)
from scripts.subprocess_utils import (
    get_safe_subprocess_env,
    needs_shell_execution,
    run_sanitized_subprocess_run,
    split_command_args,
    terminate_and_verify_process_tree,
)
from scripts.validate_platform_state import compute_file_content_signature, get_porcelain_z_status

logger = logging.getLogger(__name__)


HANDOFF_FILENAME_REGEX = re.compile(r'^\d{4}-\d{2}-\d{2}-\d{4}-[a-zA-Z0-9_-]+\.md$')
SUBTASK_ID_REGEX_PATTERN = re.compile(r'^[a-zA-Z0-9_-]{1,64}$')
RUN_SCOPED_SCHEDULER_FILE_REGEX = re.compile(r'^scheduler_run_[a-zA-Z0-9_-]{1,64}\.json(?:\.(?:tmp|bak|lock))?$')
KNOWN_ARTIFACT_NAMES = {
    "task.artifact.md",
    "implementation_plan.artifact.md",
    "walkthrough.artifact.md",
    "analysis_results.artifact.md",
    "research_notes.artifact.md",
    "experiment_results.artifact.md",
}
KNOWN_SCHEDULER_RUNTIME_FILES = {
    ".scheduler_state.json",
    ".scheduler_state.json.tmp",
    ".scheduler_state.json.bak",
    ".scheduler_state.json.lock",
    ".scheduler_events.jsonl",
    ".approval_manifest.json",
    ".baseline_manifest.json",
    "implementation_approval_document.md",
    "execution_report.json",
    "execution_report.md",
}
KNOWN_ROOT_METADATA_FILES = {
    "plan.md",
    "manifest.json",
    *KNOWN_SCHEDULER_RUNTIME_FILES,
}


def _normalize_windows_path_for_comparison(
    path_val: Union[str, Path],
    is_windows: Optional[bool] = None,
) -> Union[Path, PureWindowsPath]:
    """
    Normalizes a resolved path for symmetric containment comparisons.
    On Windows (or when is_windows=True), strips extended-length prefixes
    ('\\\\?\\UNC\\server\\share\\...' -> '\\\\server\\share\\...' and
    '\\\\?\\X:\\...' -> 'X:\\...') and normalizes separators and case via ntpath.
    """
    win_mode = (os.name == "nt") if is_windows is None else bool(is_windows)
    if not win_mode:
        return Path(path_val)

    raw = str(path_val).replace("/", "\\")
    upper_raw = raw.upper()
    if upper_raw.startswith("\\\\?\\UNC\\"):
        raw = "\\\\" + raw[8:]
    elif upper_raw.startswith("\\\\?\\"):
        raw = raw[4:]

    normalized = ntpath.normcase(ntpath.normpath(raw))
    return PureWindowsPath(normalized)


def _is_path_within_root(
    target_path: Union[str, Path],
    root_path: Union[str, Path],
    is_windows: Optional[bool] = None,
) -> bool:
    """
    Returns True if target_path is equal to or strictly inside root_path.
    Preserves drive and UNC share boundaries on Windows and performs
    symmetric extended-path and case-insensitive normalization.
    """
    win_mode = (os.name == "nt") if is_windows is None else bool(is_windows)
    norm_target = _normalize_windows_path_for_comparison(target_path, is_windows=win_mode)
    norm_root = _normalize_windows_path_for_comparison(root_path, is_windows=win_mode)

    if win_mode:
        if not norm_target.is_absolute() or not norm_root.is_absolute():
            return False
        if norm_target.drive != norm_root.drive or norm_target.root != norm_root.root:
            return False

    try:
        norm_target.relative_to(norm_root)
        return True
    except ValueError:
        return False


def resolve_subtask_target_path(
    target_path: Union[str, Path],
    worktree_path: Optional[Union[str, Path]] = None,
    cwd: Optional[Union[str, Path]] = None,
    repo_root: Optional[Union[str, Path]] = None,
    worktree_required: bool = False,
) -> Path:
    """
    Resolves subtask generation or write target path with strict worktree isolation containment enforcement:
    1. If worktree_path is provided or WORKTREE_PATH environment variable is present and non-blank:
       - Normalizes and resolves assigned worktree directory wt_dir.
       - Validates that wt_dir exists on disk.
       - Validates that active current working directory matches wt_dir.
       - Resolves relative target paths inside wt_dir.
       - Verifies resolved target path is strictly contained within wt_dir (rejects path escape attempts).
       - Returns resolved target path inside wt_dir.
    2. If WORKTREE_PATH is absent/blank:
       - If worktree_required is True, raises ValueError("ERR_WORKTREE_PATH_REQUIRED: Environment variable WORKTREE_PATH is required.").
       - If worktree_required is False (direct sequential mode), resolves target_path relative to repo_root or cwd.
    """
    if not target_path:
        raise ValueError("ERR_TARGET_PATH_EMPTY: Target path cannot be empty.")

    wt_env = os.environ.get("WORKTREE_PATH", "").strip()
    wt_val = str(worktree_path).strip() if worktree_path is not None else wt_env

    if wt_val:
        wt_dir = Path(wt_val).resolve()
        if not wt_dir.exists():
            raise ValueError(f"ERR_WORKTREE_PATH_NOT_FOUND: Assigned worktree directory '{wt_dir}' does not exist.")

        active_cwd = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
        if _normalize_windows_path_for_comparison(active_cwd) != _normalize_windows_path_for_comparison(wt_dir):
            raise ValueError(
                f"ERR_WORKTREE_IDENTITY_MISMATCH: Current working directory '{active_cwd}' does not match assigned WORKTREE_PATH '{wt_dir}'."
            )

        raw_p = Path(target_path)
        if raw_p.is_absolute():
            resolved_target = raw_p.resolve()
        else:
            resolved_target = (wt_dir / raw_p).resolve()

        if not _is_path_within_root(resolved_target, wt_dir):
            raise ValueError(
                f"ERR_WORKTREE_PATH_ESCAPE: Target path '{resolved_target}' escapes assigned worktree directory '{wt_dir}'."
            )

        return resolved_target

    if worktree_required:
        raise ValueError("ERR_WORKTREE_PATH_REQUIRED: Environment variable WORKTREE_PATH is required and cannot be blank.")

    base_root = Path(repo_root).resolve() if repo_root is not None else (Path(cwd).resolve() if cwd is not None else Path.cwd().resolve())
    raw_p = Path(target_path)
    if raw_p.is_absolute():
        return raw_p.resolve()
    return (base_root / raw_p).resolve()


class WorkerExecutionResult:
    """
    Structured outcome container returned by a WorkerExecutionAdapter.
    """

    def __init__(
        self,
        exit_code: int = 0,
        completion_claimed: bool = True,
        summary: str = "Worker execution completed",
        error_message: Optional[str] = None,
        timed_out: bool = False,
        terminated_uncertain: bool = False,
        terminated_confirmed: bool = True,
        artifacts_modified: Optional[List[str]] = None,
        worker_subprocess_pid: Optional[int] = None,
        process_tree_reaped: bool = True,
    ):
        self.exit_code = exit_code
        self.completion_claimed = completion_claimed
        self.summary = summary
        self.error_message = error_message
        self.timed_out = timed_out
        self.terminated_uncertain = terminated_uncertain
        self.terminated_confirmed = terminated_confirmed
        self.artifacts_modified = artifacts_modified or []
        self.worker_subprocess_pid = worker_subprocess_pid
        self.process_tree_reaped = process_tree_reaped

    def to_dict(self) -> Dict[str, Any]:
        return {
            "exit_code": self.exit_code,
            "completion_claimed": self.completion_claimed,
            "summary": self.summary,
            "error_message": self.error_message,
            "timed_out": self.timed_out,
            "terminated_uncertain": self.terminated_uncertain,
            "terminated_confirmed": self.terminated_confirmed,
            "artifacts_modified": self.artifacts_modified,
            "worker_subprocess_pid": self.worker_subprocess_pid,
            "process_tree_reaped": self.process_tree_reaped,
        }


class WorkerExecutionAdapter:
    """
    Abstract interface for worker runtime execution.
    """

    def execute_subtask(
        self, subtask_context: Dict[str, Any], timeout_seconds: float = 300.0
    ) -> WorkerExecutionResult:
        raise NotImplementedError("Subclasses must implement execute_subtask()")


class FakeWorkerExecutionAdapter(WorkerExecutionAdapter):
    """
    Deterministic fake adapter for unit and integration testing.
    """

    def __init__(
        self,
        behavior_map: Optional[Dict[str, Union[WorkerExecutionResult, Callable]]] = None,
        default_result: Optional[WorkerExecutionResult] = None,
    ):
        self.behavior_map = behavior_map or {}
        self.default_result = default_result or WorkerExecutionResult(exit_code=0, completion_claimed=True)
        self.executed_contexts: List[Dict[str, Any]] = []

    def execute_subtask(
        self, subtask_context: Dict[str, Any], timeout_seconds: float = 300.0
    ) -> WorkerExecutionResult:
        self.executed_contexts.append(subtask_context)
        task_id = subtask_context.get("task_id", "")
        if task_id in self.behavior_map:
            behavior = self.behavior_map[task_id]
            if callable(behavior):
                return behavior(subtask_context, timeout_seconds)
            return behavior
        return self.default_result


class SubprocessWorkerExecutionAdapter(WorkerExecutionAdapter):
    """
    Configured command/subprocess worker runtime adapter with timeout and termination enforcement.
    """

    def __init__(self, worker_cmd: List[str]):
        self.worker_cmd = worker_cmd

    def execute_subtask(
        self, subtask_context: Dict[str, Any], timeout_seconds: float = 300.0
    ) -> WorkerExecutionResult:
        if not self.worker_cmd or not isinstance(self.worker_cmd, (list, tuple)):
            return WorkerExecutionResult(
                exit_code=1,
                completion_claimed=False,
                summary="Invalid worker command array",
                error_message="ERR_WORKER_CMD_INVALID: Worker command array must be a non-empty list.",
                terminated_confirmed=True,
            )

        working_dir = subtask_context.get("working_directory")
        if not working_dir or not Path(working_dir).exists():
            return WorkerExecutionResult(
                exit_code=1,
                completion_claimed=False,
                summary="Worktree working directory missing or invalid",
                error_message=f"Directory '{working_dir}' does not exist",
                terminated_confirmed=True,
            )

        # Validate target file containment boundaries inside assigned worktree before execution
        allowed_files = subtask_context.get("allowed_files", [])
        for target_f in allowed_files:
            try:
                resolve_subtask_target_path(
                    target_f,
                    worktree_path=working_dir,
                    cwd=working_dir,
                    worktree_required=True
                )
            except ValueError as ve:
                return WorkerExecutionResult(
                    exit_code=1,
                    completion_claimed=False,
                    summary="Worktree target path containment violation",
                    error_message=str(ve),
                    terminated_confirmed=True,
                )

        cmd = [str(x) for x in self.worker_cmd]
        safe_env = get_safe_subprocess_env()
        safe_env["SUBTASK_ID"] = subtask_context.get("task_id", "")
        safe_env["ATTEMPT_ID"] = subtask_context.get("attempt_id", "")
        safe_env["DISPATCH_ID"] = subtask_context.get("dispatch_id", "")
        safe_env["WORKTREE_PATH"] = subtask_context.get("working_directory", "")
        safe_env["ALLOWED_FILES"] = json.dumps(subtask_context.get("allowed_files", []))
        safe_env["FORBIDDEN_FILES"] = json.dumps(subtask_context.get("forbidden_files", []))

        proc = None
        try:
            popen_kwargs: Dict[str, Any] = {
                "cwd": working_dir,
                "env": safe_env,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
                "shell": False,
            }
            if os.name == "nt":
                popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                popen_kwargs["start_new_session"] = True

            proc = subprocess.Popen(cmd, **popen_kwargs)
            stdout, stderr = proc.communicate(timeout=timeout_seconds)
            exit_code = proc.returncode
            summary = stdout.strip() or "Worker process completed"
            err_msg = stderr.strip() if exit_code != 0 else None

            reaped = terminate_and_verify_process_tree(proc)

            return WorkerExecutionResult(
                exit_code=exit_code,
                completion_claimed=(exit_code == 0),
                summary=summary,
                error_message=err_msg,
                terminated_confirmed=True,
                worker_subprocess_pid=proc.pid,
                process_tree_reaped=reaped,
            )
        except subprocess.TimeoutExpired:
            reaped = terminate_and_verify_process_tree(proc) if proc else True
            return WorkerExecutionResult(
                exit_code=124,
                completion_claimed=False,
                summary="Worker process timed out",
                error_message=f"Process exceeded timeout threshold ({timeout_seconds}s)",
                timed_out=True,
                terminated_uncertain=not reaped,
                terminated_confirmed=reaped,
                worker_subprocess_pid=proc.pid if proc else None,
                process_tree_reaped=reaped,
            )
        except Exception as e:
            reaped = terminate_and_verify_process_tree(proc) if proc else True
            return WorkerExecutionResult(
                exit_code=1,
                completion_claimed=False,
                summary="Subprocess execution exception",
                error_message=str(e),
                terminated_confirmed=reaped,
                terminated_uncertain=not reaped,
                worker_subprocess_pid=proc.pid if proc else None,
                process_tree_reaped=reaped,
            )


class AutonomousWorkerRunner:
    """
    Autonomous Worker Execution Runner.

    Discovers READY tasks from TaskScheduler, claims subtasks atomically, validates worktree,
    executes implementation via WorkerExecutionAdapter, runs verification commands,
    ingests structured completion telemetry, and triggers worker commit handoff.

    NOTE: Isolated from coordinator merge operations. Does NOT integrate commits.
    """

    def __init__(
        self,
        scheduler: Any,
        adapter: WorkerExecutionAdapter,
        worker_id: str = "worker-01",
        default_timeout_seconds: float = 300.0,
        max_retries: int = 2,
    ):
        self.scheduler = scheduler
        self.adapter = adapter
        self.worker_id = worker_id
        self.default_timeout_seconds = default_timeout_seconds
        self.max_retries = max_retries

    def _ingest_runner_event(
        self,
        event_type: str,
        task_id: str,
        attempt_id: str,
        payload: dict,
        extra_fields: Optional[dict] = None,
    ) -> bool:
        """
        Helper method to construct canonical envelope dictionary and ingest event safely.
        """
        payload_hash = compute_payload_hash(payload)
        event_dict = {
            "domain": "ENGINEERING_PLATFORM_V2",
            "protocol_version": "v2.0.0",
            "event_type": event_type,
            "run_id": self.scheduler.run_id,
            "task_id": task_id,
            "attempt_id": attempt_id,
            "payload": payload,
            "payload_hash": payload_hash,
            "prev_event_hash": "0" * 64,
            "nonce": uuid.uuid4().hex,
        }
        if extra_fields:
            event_dict.update(extra_fields)

        event_dict["event_id"] = compute_event_id(event_dict)
        return self.scheduler.ingest_event(event_dict)

    def discover_ready_subtasks(self) -> List[Dict[str, Any]]:
        """
        Polls TaskScheduler for current execution wave and returns ready_queue.
        """
        state = self.scheduler.schedule_next_wave()
        return state.get("ready_queue", [])

    def _get_project_config(self, repo_root: Path) -> Optional[ProjectConfig]:
        cfg = getattr(self.scheduler, "project_config", None)
        if cfg is not None:
            return cfg
        try:
            return load_project_config(repo_root)
        except ProjectContractError:
            return None

    def _capture_main_repo_baseline(self, repo_root: Path) -> Dict[str, Tuple[str, str]]:
        """
        Captures snapshot of main repository porcelain status and file content signatures.
        Returns dictionary mapping path -> (status_code, content_signature).
        Excludes narrow, framework-internal paths and configured ignored build paths.
        Fails closed on inspection errors.
        """
        z_entries = get_porcelain_z_status(repo_root)
        baseline = {}
        if z_entries is None:
            raise RuntimeError("ERR_MAIN_REPO_LEAKAGE_CHECK_FAILED: get_porcelain_z_status returned None")
        if not z_entries:
            return baseline

        cfg = self._get_project_config(repo_root)
        nested_dir_top = cfg.worktree.nested_dir.split("/")[0] if cfg else ".worktrees"
        ignored_build_prefixes = cfg.cleanup.ignored_build_paths if cfg else ()

        for entry in z_entries:
            p = entry.get("path", "")
            status = entry.get("status", "")

            # Narrow, path-component-aware framework exclusions + configured ignored build paths
            norm_p = p.replace("\\", "/").strip("/")
            p_parts = Path(norm_p).parts
            is_configured_build_path = any(
                norm_p == bp.strip("/") or norm_p.startswith(bp.strip("/") + "/")
                for bp in ignored_build_prefixes
                if bp.strip("/")
            )
            if (
                status == "!!"
                or (len(p_parts) > 0 and p_parts[0] in (".git", ".artifacts", nested_dir_top))
                or is_configured_build_path
                or self._is_known_runtime_or_metadata_path(norm_p, include_prep_state=True)
            ):
                continue

            full_p = repo_root / norm_p
            if full_p.is_symlink():
                try:
                    target = os.readlink(full_p)
                    sig = f"symlink:{target}"
                except Exception as sym_ex:
                    raise RuntimeError(f"ERR_MAIN_REPO_LEAKAGE_CHECK_FAILED: Unreadable symlink target for '{p}': {sym_ex}")
            elif full_p.exists() and full_p.is_file():
                sig = compute_file_content_signature(full_p)
                if sig is None:
                    raise RuntimeError(f"ERR_MAIN_REPO_LEAKAGE_CHECK_FAILED: Unreadable file signature for '{p}'")
            elif full_p.exists() and full_p.is_dir():
                sig = "DIRECTORY"
            else:
                sig = "DELETED"

            baseline[p] = (status, sig)

        return baseline

    def _scan_worktree_filesystem_inventory(self, wt_dir: Path) -> List[Tuple[str, str]]:
        """
        Recursively scans the worktree filesystem using os.walk(wt_dir, followlinks=False).
        Discovers all physical files, directories, symlinks, FIFOs, sockets, and device nodes, including Git-ignored entries.
        Only successfully inspected .git directory/file metadata entries are skipped.
        Never traverses through symlinked directories (followlinks=False).
        Validates every relative path and strict symlink target to prevent worktree escapes.
        Fails closed (raises RuntimeError) on traversal errors, unreadable paths, broken symlinks, or failed lstat calls.
        Returns list of tuples: (rel_path_posix_str, object_type_str).
        """
        inventory = []
        wt_dir_resolved = wt_dir.resolve(strict=True)

        def onerror_handler(err):
            raise RuntimeError(f"ERR_WORKTREE_TRAVERSAL_FAILED: Directory traversal failed at '{err.filename}': {err}")

        for root, dirs, files in os.walk(wt_dir_resolved, followlinks=False, onerror=onerror_handler):
            rel_root = Path(root).relative_to(wt_dir_resolved)
            parts = rel_root.parts

            # Fail-closed .git metadata entry inspection
            if parts and parts[0] == ".git":
                git_full = wt_dir_resolved / ".git"
                try:
                    git_st = os.lstat(git_full)
                except Exception as ge:
                    raise RuntimeError(f"ERR_WORKTREE_GIT_INSPECTION_FAILED: Cannot inspect lstat for '.git' entry: {ge}")

                if stat.S_ISDIR(git_st.st_mode) or stat.S_ISREG(git_st.st_mode):
                    dirs.clear()
                    continue
                else:
                    raise RuntimeError("ERR_WORKTREE_GIT_OBJECT_UNAUTHORIZED: '.git' entry is a symlink, FIFO, socket, or unexpected object type")

            if ".git" in dirs:
                git_cand_path = Path(root) / ".git"
                try:
                    git_cand_st = os.lstat(git_cand_path)
                except Exception as ge:
                    raise RuntimeError(f"ERR_WORKTREE_GIT_INSPECTION_FAILED: Cannot inspect lstat for '.git' entry in '{root}': {ge}")

                if stat.S_ISDIR(git_cand_st.st_mode) or stat.S_ISREG(git_cand_st.st_mode):
                    dirs.remove(".git")
                else:
                    raise RuntimeError("ERR_WORKTREE_GIT_OBJECT_UNAUTHORIZED: '.git' entry in subdirectory is an unauthorized object type")

            for name in files + dirs:
                full_path = Path(root) / name
                try:
                    rel_p = full_path.relative_to(wt_dir_resolved).as_posix()
                except ValueError:
                    raise RuntimeError(f"ERR_WORKTREE_PATH_ESCAPE: Path '{full_path}' escapes assigned worktree root '{wt_dir_resolved}'")

                p_parts = Path(rel_p).parts
                if p_parts and p_parts[0] == ".git":
                    git_chk_path = wt_dir_resolved / ".git"
                    try:
                        gc_st = os.lstat(git_chk_path)
                    except Exception as ge:
                        raise RuntimeError(f"ERR_WORKTREE_GIT_INSPECTION_FAILED: Cannot inspect lstat for '.git': {ge}")

                    if stat.S_ISDIR(gc_st.st_mode) or stat.S_ISREG(gc_st.st_mode):
                        continue
                    else:
                        raise RuntimeError("ERR_WORKTREE_GIT_OBJECT_UNAUTHORIZED: '.git' entry is an unauthorized object type")

                try:
                    st = os.lstat(full_path)
                except Exception as e:
                    raise RuntimeError(f"ERR_WORKTREE_UNREADABLE_PATH: Cannot inspect lstat for '{rel_p}': {e}")

                if stat.S_ISLNK(st.st_mode):
                    obj_type = "SYMLINK"
                    try:
                        target_str = os.readlink(full_path)
                        raw_target_p = Path(target_str)
                        if raw_target_p.is_absolute():
                            resolved_target = raw_target_p.resolve(strict=True)
                        else:
                            resolved_target = (full_path.parent / raw_target_p).resolve(strict=True)

                        if not _is_path_within_root(resolved_target, wt_dir_resolved):
                            raise RuntimeError(f"ERR_WORKTREE_SYMLINK_ESCAPE: Symlink '{rel_p}' target '{target_str}' escapes assigned worktree root")
                    except RuntimeError:
                        raise
                    except Exception as sym_ex:
                        raise RuntimeError(f"ERR_WORKTREE_SYMLINK_BROKEN: Cannot read or strictly resolve symlink target for '{rel_p}': {sym_ex}")
                elif stat.S_ISREG(st.st_mode):
                    obj_type = "FILE"
                elif stat.S_ISDIR(st.st_mode):
                    obj_type = "DIRECTORY"
                elif stat.S_ISFIFO(st.st_mode):
                    obj_type = "FIFO"
                elif stat.S_ISSOCK(st.st_mode):
                    obj_type = "SOCKET"
                elif stat.S_ISCHR(st.st_mode) or stat.S_ISBLK(st.st_mode):
                    obj_type = "DEVICE"
                else:
                    obj_type = "UNEXPECTED_OBJECT_TYPE"

                inventory.append((rel_p, obj_type))

        return inventory

    def _is_framework_metadata_path(self, p_parts: Tuple[str, ...], norm_p: str) -> bool:
        """
        Returns True ONLY if norm_p matches an explicit framework-generated runtime or metadata path.
        Rejects arbitrary developer files placed inside framework directories or sharing basenames.
        """
        # Subtask directory runtime/metadata: subtasks/<subtask-id>/...
        if len(p_parts) >= 3 and p_parts[0] == "subtasks" and bool(SUBTASK_ID_REGEX_PATTERN.match(p_parts[1])):
            return True

        if len(p_parts) < 3 or p_parts[0] != "ai" or p_parts[1] != "work":
            return False

        branch_slug = p_parts[2]
        if not branch_slug or not re.match(r'^[a-zA-Z0-9_-]{1,128}$', branch_slug):
            return False

        # Level 1: ai/work/<branch-slug>/<filename> (len(p_parts) == 4)
        if len(p_parts) == 4:
            filename = p_parts[3]
            if (
                filename in KNOWN_ROOT_METADATA_FILES
                or filename in KNOWN_ARTIFACT_NAMES
                or bool(RUN_SCOPED_SCHEDULER_FILE_REGEX.match(filename))
            ):
                return True
            return False

        # Level 2: ai/work/<branch-slug>/handoffs/<yyyy-mm-dd-hhmm>-<author>.md (len(p_parts) == 5)
        if len(p_parts) == 5 and p_parts[3] == "handoffs":
            filename = p_parts[4]
            return bool(HANDOFF_FILENAME_REGEX.match(filename))

        # Level 3: ai/work/<branch-slug>/subtasks/<subtask-id>/... (len(p_parts) >= 6)
        if len(p_parts) >= 6 and p_parts[3] == "subtasks":
            subtask_id = p_parts[4]
            return bool(SUBTASK_ID_REGEX_PATTERN.match(subtask_id))

        return False

    def _is_known_runtime_or_metadata_path(self, norm_p: str, include_prep_state: bool = False) -> bool:
        """
        Centralized check for known framework runtime files and ai/work metadata paths.
        Preserves strict rejection of arbitrary .tmp or developer files outside exact framework locations.
        """
        p_parts = Path(norm_p).parts
        if norm_p in KNOWN_SCHEDULER_RUNTIME_FILES or any(
            norm_p.startswith(f + ".") or norm_p.endswith(f"/{f}") or f"/{f}." in norm_p
            for f in KNOWN_SCHEDULER_RUNTIME_FILES
        ):
            return True
        if include_prep_state and (norm_p == ".preparation_state.json" or norm_p.endswith("/.preparation_state.json")):
            return True
        return self._is_framework_metadata_path(p_parts, norm_p)

    def prepare_host_subtask(self, task_id: str) -> Dict[str, Any]:
        """
        Phase 1 PREPARE for Host-Assisted Two-Phase Handoff.
        1. Validates approval manifest.
        2. Resolves worktree path.
        3. Claims subtask.
        4. Captures pre-implementation content signatures and main repo baseline.
        5. Persists HMAC-signed durable preparation record (.preparation_state.json).
        """
        manifest_data, err = self.scheduler.load_approval_manifest()
        if err or not manifest_data:
            return {"success": False, "error": f"ERR_APPROVAL_MANIFEST_INVALIDATED: {err}"}

        prep_file = self.scheduler.subtasks_dir / task_id / ".preparation_state.json"
        if prep_file.exists():
            try:
                existing_prep = json.loads(prep_file.read_text(encoding="utf-8"))
                return {
                    "success": True,
                    "preparation_id": existing_prep.get("preparation_id"),
                    "worktree_path": existing_prep.get("worktree_path"),
                    "task_contract_path": str(self.scheduler.subtasks_dir / task_id / "plan.md"),
                    "allowed_files": existing_prep.get("allowed_files", [])
                }
            except Exception:
                pass

        try:
            wt_resolved = self.scheduler._resolve_worktree_path(task_id)
            wt_path = Path(wt_resolved).resolve()
        except Exception as e:
            return {"success": False, "error": f"ERR_WORKTREE_RESOLVE_FAILED: {e}"}

        wt_path.mkdir(parents=True, exist_ok=True)

        claimed, task_item = self.claim_subtask(task_id)
        if not claimed or not task_item:
            return {"success": False, "error": f"ERR_SUBTASK_CLAIM_FAILED: Subtask '{task_id}' cannot be claimed"}

        attempt_id = task_item.get("attempt_id") or f"{task_id}-att-1"
        dispatch_id = task_item.get("dispatch_id") or f"dsp-{uuid.uuid4().hex[:12]}"

        self._ingest_runner_event(
            event_type="WORKER_START",
            task_id=task_id,
            attempt_id=attempt_id,
            payload={"dispatch_id": dispatch_id},
        )

        try:
            pre_baseline = self._capture_main_repo_baseline(self.scheduler.repo_root)
        except Exception as pre_ex:
            return {"success": False, "error": f"ERR_MAIN_REPO_BASELINE_CAPTURE_FAILED: {pre_ex}"}

        st_plan_path = self.scheduler.subtasks_dir / task_id / "plan.md"
        meta = parse_subtask_plan_metadata_full(st_plan_path) if st_plan_path.exists() else {}
        allowed_files = task_item.get("allowed_files") or meta.get("allowed_files", [])
        forbidden_files = task_item.get("forbidden_files") or meta.get("forbidden_files", [])

        pre_impl_signatures = {}
        pre_impl_dirs = set()
        try:
            fs_pre_inventory = self._scan_worktree_filesystem_inventory(wt_path)
        except Exception as scan_ex:
            return {"success": False, "error": str(scan_ex)}
        for rel_p, obj_type in fs_pre_inventory:
            if obj_type == "FILE":
                full_f = wt_path / rel_p
                pre_impl_signatures[rel_p] = compute_file_content_signature(full_f) if (full_f.exists() and full_f.is_file()) else "ABSENT"
            elif obj_type == "DIRECTORY":
                pre_impl_dirs.add(rel_p)

        for af in allowed_files:
            af_norm = af.replace("\\", "/").strip("/")
            if af_norm not in pre_impl_signatures:
                full_af = wt_path / af_norm
                pre_impl_signatures[af_norm] = compute_file_content_signature(full_af) if (full_af.exists() and full_af.is_file()) else "ABSENT"

        preparation_id = f"prep-{uuid.uuid4().hex[:16]}"
        prep_state = {
            "schema_version": "1.0.0",
            "preparation_id": preparation_id,
            "run_id": self.scheduler.run_id,
            "subtask_id": task_id,
            "attempt_id": attempt_id,
            "dispatch_id": dispatch_id,
            "worktree_path": str(wt_path),
            "allowed_files": allowed_files,
            "forbidden_files": forbidden_files,
            "pre_impl_signatures": pre_impl_signatures,
            "pre_impl_dirs": sorted(pre_impl_dirs),
            "pre_baseline": pre_baseline,
            "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "lifecycle_state": "PREPARED"
        }

        app_key = _get_or_provision_approval_key(self.scheduler.repo_root, create_if_missing=True)
        prep_bytes = json.dumps(prep_state, sort_keys=True).encode("utf-8")
        sig = hmac.new(app_key.encode("utf-8") if isinstance(app_key, str) else app_key, prep_bytes, hashlib.sha256).hexdigest()
        prep_state["hmac_signature"] = sig

        prep_dir = self.scheduler.subtasks_dir / task_id
        prep_dir.mkdir(parents=True, exist_ok=True)
        prep_file = prep_dir / ".preparation_state.json"
        prep_file.write_text(json.dumps(prep_state, indent=2), encoding="utf-8")

        return {
            "success": True,
            "preparation_id": preparation_id,
            "worktree_path": str(wt_path),
            "task_contract_path": str(st_plan_path),
            "allowed_files": allowed_files
        }

    def finalize_host_subtask(self, task_id: str, preparation_id: str) -> Dict[str, Any]:
        """
        Phase 2 FINALIZE for Host-Assisted Two-Phase Handoff.
        """
        prep_dir = self.scheduler.subtasks_dir / task_id
        prep_file = prep_dir / ".preparation_state.json"
        if not prep_file.exists():
            return {"success": False, "error": "ERR_PREPARATION_RECORD_MISSING: .preparation_state.json missing"}

        try:
            prep_data = json.loads(prep_file.read_text(encoding="utf-8"))
        except Exception as e:
            return {"success": False, "error": f"ERR_PREPARATION_RECORD_CORRUPT: {e}"}

        if prep_data.get("preparation_id") != preparation_id:
            return {"success": False, "error": "ERR_PREPARATION_RECORD_MISMATCH: Preparation ID mismatch"}

        app_key = _get_or_provision_approval_key(self.scheduler.repo_root, create_if_missing=False)
        stored_sig = prep_data.pop("hmac_signature", None)
        prep_bytes = json.dumps(prep_data, sort_keys=True).encode("utf-8")
        expected_sig = hmac.new(app_key.encode("utf-8") if isinstance(app_key, str) else app_key, prep_bytes, hashlib.sha256).hexdigest()
        if not stored_sig or not hmac.compare_digest(stored_sig, expected_sig):
            return {"success": False, "error": "ERR_PREPARATION_RECORD_TAMPERED: Preparation record HMAC signature invalid"}

        if prep_data.get("stage3_verification_passed"):
            return {"success": True, "task_id": task_id, "exit_code": 0, "resumed_cached": True}

        wt_dir = Path(prep_data["worktree_path"]).resolve()
        if not wt_dir.exists():
            return {"success": False, "error": f"ERR_WORKTREE_MISSING: Worktree path '{wt_dir}' does not exist"}

        attempt_id = prep_data.get("attempt_id", f"{task_id}-att-1")
        dispatch_id = prep_data.get("dispatch_id", f"dsp-{uuid.uuid4().hex[:12]}")
        allowed_files = prep_data.get("allowed_files", [])
        pre_impl_signatures = prep_data.get("pre_impl_signatures", {})
        pre_impl_dirs = set(prep_data.get("pre_impl_dirs", []))
        pre_baseline = prep_data.get("pre_baseline", {})

        try:
            post_baseline = self._capture_main_repo_baseline(self.scheduler.repo_root)
            for p, (post_st, post_sig) in post_baseline.items():
                if p not in pre_baseline:
                    leak_msg = f"ERR_MAIN_REPO_LEAKAGE_DETECTED: Worker execution leaked new modification in '{p}' to main repository root"
                    self._ingest_runner_event(
                        event_type="WORKER_FAILED",
                        task_id=task_id,
                        attempt_id=attempt_id,
                        payload={"dispatch_id": dispatch_id, "agent_reported": {"summary": "Main repository isolation leak", "completion_claimed": False}, "runtime_observed": {"evidence_observed": True, "verification_passed": False, "exit_code": 1, "error_log_summary": leak_msg}},
                    )
                    return {"success": False, "task_id": task_id, "error": leak_msg}
                elif post_sig != pre_baseline[p][1]:
                    leak_msg = f"ERR_MAIN_REPO_LEAKAGE_DETECTED: Worker execution modified pre-existing developer file '{p}' in main repository root"
                    self._ingest_runner_event(
                        event_type="WORKER_FAILED",
                        task_id=task_id,
                        attempt_id=attempt_id,
                        payload={"dispatch_id": dispatch_id, "agent_reported": {"summary": "Main repository isolation leak", "completion_claimed": False}, "runtime_observed": {"evidence_observed": True, "verification_passed": False, "exit_code": 1, "error_log_summary": leak_msg}},
                    )
                    return {"success": False, "task_id": task_id, "error": leak_msg}
        except Exception as leak_ex:
            err_msg = f"ERR_MAIN_REPO_LEAKAGE_CHECK_FAILED: {leak_ex}"
            return {"success": False, "task_id": task_id, "error": err_msg}

        try:
            wt_porcelain = get_porcelain_z_status(wt_dir)
            if wt_porcelain is None:
                raise RuntimeError("get_porcelain_z_status returned None")

            has_qualifying_change = False
            for af in allowed_files:
                af_norm = af.replace("\\", "/").strip("/")
                full_af = wt_dir / af_norm
                current_sig = compute_file_content_signature(full_af) if (full_af.exists() and full_af.is_file()) else "ABSENT"
                if current_sig != pre_impl_signatures.get(af_norm):
                    has_qualifying_change = True
                    break

            if not has_qualifying_change:
                err_msg = f"ERR_WORKTREE_IMPLEMENTATION_ABSENT: No qualifying implementation content changes detected in assigned Allowed Files inside worktree '{wt_dir}'"
                self._ingest_runner_event(
                    event_type="WORKER_FAILED",
                    task_id=task_id,
                    attempt_id=attempt_id,
                    payload={"dispatch_id": dispatch_id, "agent_reported": {"summary": "Implementation evidence missing", "completion_claimed": False}, "runtime_observed": {"evidence_observed": True, "verification_passed": False, "exit_code": 1, "error_log_summary": err_msg}},
                )
                self.scheduler.acquire_lock()
                try:
                    state = self.scheduler.load_state()
                    self.scheduler._transition_task_state(state, "NEEDS_REVIEW", task_id)
                    self.scheduler.save_state_atomic(state)
                finally:
                    self.scheduler.release_lock()
                return {"success": False, "task_id": task_id, "error": err_msg}

            cfg = self._get_project_config(self.scheduler.repo_root)
            nested_dir_norm = (cfg.worktree.nested_dir if cfg else ".worktrees").strip("/")
            nested_token = f"{nested_dir_norm}/"
            fs_inventory = self._scan_worktree_filesystem_inventory(wt_dir)
            porcelain_active_paths = set()
            for entry in wt_porcelain:
                p = entry.get("path", "")
                p_norm = p.replace("\\", "/").strip("/")
                if f"/{nested_token}" in p_norm or p_norm.startswith(nested_token):
                    p_norm = p_norm.split(nested_token, 1)[1].split("/", 1)[-1]
                porcelain_active_paths.add(p_norm)
                orig_p = entry.get("orig_path")
                if orig_p:
                    orig_norm = orig_p.replace("\\", "/").strip("/")
                    if f"/{nested_token}" in orig_norm or orig_norm.startswith(nested_token):
                        orig_norm = orig_norm.split(nested_token, 1)[1].split("/", 1)[-1]
                    porcelain_active_paths.add(orig_norm)

            combined_active_paths = set(porcelain_active_paths)
            for rel_p, obj_type in fs_inventory:
                if obj_type in ("SYMLINK", "FIFO", "SOCKET", "DEVICE", "UNEXPECTED_OBJECT_TYPE"):
                    combined_active_paths.add(rel_p)
                elif obj_type == "DIRECTORY":
                    if rel_p not in pre_impl_dirs and not any(k.startswith(rel_p + "/") for k in pre_impl_signatures):
                        combined_active_paths.add(rel_p)
                elif rel_p not in pre_impl_signatures:
                    combined_active_paths.add(rel_p)
                else:
                    full_p = wt_dir / rel_p
                    if full_p.exists() and full_p.is_file():
                        cur_sig = compute_file_content_signature(full_p)
                        if cur_sig != pre_impl_signatures.get(rel_p):
                            combined_active_paths.add(rel_p)

            for p_norm in combined_active_paths:
                if self._is_known_runtime_or_metadata_path(p_norm, include_prep_state=True):
                    continue
                if "__pycache__" in p_norm.split("/") or p_norm.endswith((".pyc", ".pyo")):
                    continue

                is_allowed = any(
                    p_norm == af.replace("\\", "/").strip("/")
                    or Path(p_norm).name == Path(af).name
                    or ((wt_dir / p_norm).is_dir() and any(af.replace("\\", "/").strip("/").startswith(p_norm + "/") for af in allowed_files))
                    for af in allowed_files
                )
                if not is_allowed:
                    err_msg = f"ERR_WORKTREE_COMMIT_UNAUTHORIZED_FILE: Unauthorized change or object '{p_norm}' detected inside worktree '{wt_dir}' outside assigned Allowed Files"
                    self._ingest_runner_event(
                        event_type="WORKER_FAILED",
                        task_id=task_id,
                        attempt_id=attempt_id,
                        payload={"dispatch_id": dispatch_id, "agent_reported": {"summary": "Unauthorized file in worktree", "completion_claimed": False}, "runtime_observed": {"evidence_observed": True, "verification_passed": False, "exit_code": 1, "error_log_summary": err_msg}},
                    )
                    try:
                        prep_data_update = json.loads(prep_file.read_text(encoding="utf-8"))
                        prep_data_update.pop("hmac_signature", None)
                        prep_data_update["lifecycle_state"] = "NEEDS_REVIEW"
                        prep_bytes_upd = json.dumps(prep_data_update, sort_keys=True).encode("utf-8")
                        sig_upd = hmac.new(app_key.encode("utf-8") if isinstance(app_key, str) else app_key, prep_bytes_upd, hashlib.sha256).hexdigest()
                        prep_data_update["hmac_signature"] = sig_upd
                        prep_file.write_text(json.dumps(prep_data_update, indent=2), encoding="utf-8")
                    except Exception:
                        pass

                    self.scheduler.acquire_lock()
                    try:
                        state = self.scheduler.load_state()
                        self.scheduler._transition_task_state(state, "NEEDS_REVIEW", task_id)
                        self.scheduler.save_state_atomic(state)
                    finally:
                        self.scheduler.release_lock()
                    return {"success": False, "task_id": task_id, "error": err_msg}

        except Exception as gate_ex:
            err_msg = f"ERR_WORKTREE_IMPLEMENTATION_GATE_FAILED: {gate_ex}"
            return {"success": False, "task_id": task_id, "error": err_msg}

        ver_res = self.scheduler.execute_subtask_verification(task_id)
        ver_passed = ver_res.get("verification_passed", False)
        ver_exit = ver_res.get("exit_code", 1)

        if ver_passed:
            self._ingest_runner_event(
                event_type="WORKER_COMPLETED",
                task_id=task_id,
                attempt_id=attempt_id,
                payload={"dispatch_id": dispatch_id, "agent_reported": {"summary": "Subtask completed successfully", "completion_claimed": True}, "runtime_observed": {"evidence_observed": True, "verification_passed": True, "exit_code": 0}},
            )
            try:
                prep_data_update = json.loads(prep_file.read_text(encoding="utf-8"))
                prep_data_update.pop("hmac_signature", None)
                prep_data_update["stage3_verification_passed"] = True
                prep_data_update["lifecycle_state"] = "SUCCEEDED"
                prep_bytes_upd = json.dumps(prep_data_update, sort_keys=True).encode("utf-8")
                sig_upd = hmac.new(app_key.encode("utf-8") if isinstance(app_key, str) else app_key, prep_bytes_upd, hashlib.sha256).hexdigest()
                prep_data_update["hmac_signature"] = sig_upd
                prep_file.write_text(json.dumps(prep_data_update, indent=2), encoding="utf-8")
            except Exception:
                pass

            self.scheduler.acquire_lock()
            try:
                state = self.scheduler.load_state()
                self.scheduler._transition_task_state(state, "SUCCEEDED", task_id)
                t_info = state.get("task_states", {}).get(task_id, {})
                t_info["task_commit_status"] = "COMMITTED"
                t_info["verification_passed"] = True
                self.scheduler.save_state_atomic(state)
            finally:
                self.scheduler.release_lock()
            return {"success": True, "task_id": task_id, "exit_code": 0}
        else:
            self._ingest_runner_event(
                event_type="WORKER_FAILED",
                task_id=task_id,
                attempt_id=attempt_id,
                payload={"dispatch_id": dispatch_id, "agent_reported": {"summary": "Verification failed", "completion_claimed": True}, "runtime_observed": {"evidence_observed": True, "verification_passed": False, "exit_code": ver_exit}},
            )
            self.scheduler.acquire_lock()
            try:
                state = self.scheduler.load_state()
                self.scheduler._transition_task_state(state, "NEEDS_REVIEW", task_id)
                self.scheduler.save_state_atomic(state)
            finally:
                self.scheduler.release_lock()
            return {"success": False, "task_id": task_id, "exit_code": ver_exit, "error": "Verification failed"}

    def claim_subtask(self, task_id: str) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """
        Atomically claims a READY subtask and transitions state to DISPATCHED.
        Returns (claimed_bool, task_item_dict).
        """
        self.scheduler.acquire_lock()
        try:
            # First ensure schedule_next_wave has evaluated readiness and provisioned worktrees
            state = self.scheduler.schedule_next_wave()
            t_states = state.get("task_states", {})
            t_info = t_states.get(task_id, {})

            curr_st = t_info.get("internal_state", "PENDING")
            if curr_st not in ["READY"]:
                return False, None

            auth_ok, auth_msg = self.scheduler.validate_task_authorization(task_id)
            if not auth_ok:
                return False, None

            attempts = t_info.get("attempts", 0) + 1
            attempt_id = t_info.get("active_attempt_id") or f"{task_id}-att-{attempts}"
            dispatch_id = t_info.get("dispatch_id") or f"dsp-{uuid.uuid4().hex[:12]}"

            try:
                self._ingest_runner_event(
                    event_type="DISPATCH_ACK",
                    task_id=task_id,
                    attempt_id=attempt_id,
                    payload={"dispatch_id": dispatch_id},
                    extra_fields={"coordinator_worker_id": self.worker_id},
                )
                state_ack = self.scheduler.load_state()
                t_info_ack = state_ack.setdefault("task_states", {}).setdefault(task_id, {})
                if not t_info_ack.get("dispatch_timestamp_utc"):
                    t_info_ack["dispatch_timestamp_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                t_info_ack["coordinator_host_pid"] = os.getpid()
                self.scheduler.save_state_atomic(state_ack)
            except Exception as e:
                logger.warning(f"Failed to ingest DISPATCH_ACK for {task_id}: {e}")
                return False, None

            updated_state = self.scheduler.load_state()
            ready_items = [
                item for item in updated_state.get("ready_queue", []) if item.get("task_id") == task_id
            ]

            if ready_items:
                task_item = ready_items[0]
            elif t_info.get("worktree_path"):
                wt_path = t_info.get("worktree_path")
                task_item = {
                    "task_id": task_id,
                    "attempt_id": attempt_id,
                    "dispatch_id": dispatch_id,
                    "workspace_isolation": "Git worktree",
                    "worktree_path": wt_path,
                    "working_directory": wt_path,
                }
            else:
                try:
                    wt_resolved = self.scheduler._resolve_worktree_path(task_id)
                    wt_path = os.path.normpath(str(wt_resolved)).replace("\\", "/")
                except Exception:
                    wt_path = str(
                        (self.scheduler.repo_root / ".worktrees" / task_id).resolve()
                    )
                task_item = {
                    "task_id": task_id,
                    "attempt_id": attempt_id,
                    "dispatch_id": dispatch_id,
                    "workspace_isolation": "Git worktree",
                    "worktree_path": wt_path,
                    "working_directory": wt_path,
                }

            task_item["attempt_id"] = attempt_id
            task_item["dispatch_id"] = dispatch_id
            return True, task_item
        finally:
            self.scheduler.release_lock()

    @staticmethod
    def _is_host_pid_alive(pid: Any) -> Optional[bool]:
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return None
        if os.name == "nt":
            try:
                import ctypes
                handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
                if not handle:
                    return False
                try:
                    exit_code = ctypes.c_ulong()
                    if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                        return exit_code.value == 259
                    return True
                finally:
                    ctypes.windll.kernel32.CloseHandle(handle)
            except Exception:
                return None
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return None

    def _record_worker_process_termination(
        self,
        task_id: str,
        attempt_id: str,
        exit_code: Optional[int],
        containment_status: str,
        process_tree_reaped: bool,
        provenance: str = "HOST_OBSERVED",
        worker_subprocess_pid: Optional[int] = None,
    ) -> None:
        self.scheduler.acquire_lock()
        try:
            state_term = self.scheduler.load_state()
        finally:
            self.scheduler.release_lock()
        t_info_term = state_term.setdefault("task_states", {}).setdefault(task_id, {})
        term_dict = {
            "attempt_id": attempt_id,
            "pid": worker_subprocess_pid,
            "exit_code": exit_code,
            "containment_status": containment_status,
            "process_tree_reaped": process_tree_reaped,
            "provenance": provenance,
        }
        if worker_subprocess_pid is not None:
            term_dict["worker_subprocess_pid"] = worker_subprocess_pid
        t_info_term["worker_process_termination"] = term_dict
        self.scheduler.save_state_atomic(state_term)

    def recover_interrupted_subtasks(self) -> List[str]:
        """
        Inspects tasks in DISPATCH_RESERVED, DISPATCHED, or IN_PROGRESS following restarts.
        Skips tasks owned by another still-live coordinator host PID; transitions orphaned/crashed
        tasks without a committed handoff to UNKNOWN_TERMINATION and blocks downstream dependents.
        """
        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
            t_states = state.get("task_states", {})
            recovered = []
            state_modified = False

            for tid, t_info in sorted(t_states.items(), key=lambda x: str(x[0])):
                st = t_info.get("internal_state")
                if st not in ["DISPATCH_RESERVED", "DISPATCHED", "IN_PROGRESS"]:
                    continue
                if t_info.get("task_commit_status") == "COMMITTED":
                    continue

                w_id = t_info.get("worker_id")
                host_pid = t_info.get("coordinator_host_pid")
                pid_alive = self._is_host_pid_alive(host_pid)

                # If another active process is demonstrably running this subtask, do not interrupt it.
                if host_pid is not None and host_pid != os.getpid() and pid_alive is True:
                    continue

                if w_id and w_id != self.worker_id and pid_alive is True:
                    continue

                attempt_id = t_info.get("active_attempt_id") or f"{tid}-att-1"
                containment_status = "CONTAINED" if (host_pid is not None and pid_alive is False) else "UNCERTAIN"

                self.scheduler._transition_task_state(state, "UNKNOWN_TERMINATION", tid)
                t_info["verification_passed"] = False
                t_info["failure_reason"] = (
                    f"ERR_WORKER_INTERRUPTED: Subtask '{tid}' interrupted in state '{st}' before completion"
                )
                t_info["end_timestamp_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                t_info["worker_process_termination"] = {
                    "attempt_id": attempt_id,
                    "pid": host_pid,
                    "exit_code": -1,
                    "containment_status": containment_status,
                    "process_tree_reaped": False,
                    "provenance": "RECOVERY_OBSERVED",
                }
                self.scheduler._block_downstream_dependents(state, tid)

                rec_evt = {
                    "domain": "ENGINEERING_PLATFORM_V2",
                    "protocol_version": "v2.0.0",
                    "event_type": "WORKER_INTERRUPTED_RECOVERY",
                    "run_id": state.get("run_id"),
                    "task_id": tid,
                    "attempt_id": attempt_id,
                    "payload": {
                        "previous_state": st,
                        "coordinator_host_pid": host_pid,
                        "containment_status": containment_status,
                    },
                }
                self.scheduler._append_event_to_ledger_sync(state, rec_evt)
                recovered.append(tid)
                state_modified = True

            if state_modified:
                self.scheduler.save_state_atomic(state)

            return recovered
        finally:
            self.scheduler.release_lock()

    def _is_retryable_failure(self, res: Dict[str, Any]) -> bool:
        if res.get("timed_out") is True or res.get("exit_code") == 124:
            return True
        err_str = str(res.get("error", "")).upper()
        non_retryable_keywords = [
            "IMPLEMENTATION_ABSENT",
            "UNAUTHORIZED_FILE",
            "LEAKAGE",
            "PATH_ESCAPE",
            "APPROVAL_MANIFEST",
            "APPROVAL_REJECTED",
            "PREFLIGHT_BASELINE_DIRTY",
            "VERIFICATION_FAILED",
            "VERIFICATION",
            "CMD_INVALID",
            "CMD_MISSING",
        ]
        for kw in non_retryable_keywords:
            if kw in err_str:
                return False
        exit_code = res.get("exit_code")
        if exit_code is not None and exit_code != 0:
            return True
        return False

    def run_subtask(self, task_id: str, timeout_seconds: Optional[float] = None) -> Dict[str, Any]:
        """
        Executes worker execution workflow with bounded retries for transient failures.
        """
        max_attempts = self.max_retries + 1
        attempt = 0
        last_res = None

        while attempt < max_attempts:
            attempt += 1
            if attempt > 1:
                self.scheduler.acquire_lock()
                try:
                    state = self.scheduler.load_state()
                    t_info = state.setdefault("task_states", {}).setdefault(task_id, {})
                    t_info["active_attempt_id"] = f"{task_id}-att-{attempt}"
                    t_info["internal_state"] = "READY"
                    self.scheduler.save_state_atomic(state)
                finally:
                    self.scheduler.release_lock()

            res = self._run_subtask_single_attempt(task_id, timeout_seconds=timeout_seconds, is_retry=(attempt > 1))

            self.scheduler.acquire_lock()
            try:
                state = self.scheduler.load_state()
                t_info = state.setdefault("task_states", {}).setdefault(task_id, {})
                t_info["attempts"] = attempt
                self.scheduler.save_state_atomic(state)
            finally:
                self.scheduler.release_lock()

            if res.get("success", False):
                return res

            last_res = res
            if not self._is_retryable_failure(res):
                break

        return last_res

    def _run_subtask_single_attempt(self, task_id: str, timeout_seconds: Optional[float] = None, is_retry: bool = False) -> Dict[str, Any]:
        """
        Executes an end-to-end single worker execution attempt for task_id:
        1. Claims task if ready.
        2. Validates worktree state.
        3. Ingests WORKER_START event.
        4. Invokes WorkerExecutionAdapter in worktree cwd.
        5. Handles timeouts, termination, or verification failures.
        6. Runs verification commands via TaskScheduler.
        7. Ingests WORKER_COMPLETED event on success.
        8. Invokes worker commit handoff (`commit_worktree_subtask`).
        NOTE: Does NOT merge worker commit into coordinator branch.
        """
        timeout = timeout_seconds or self.default_timeout_seconds

        # Check if already claimed / in progress or claim now
        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
        finally:
            self.scheduler.release_lock()
        t_info = state.get("task_states", {}).get(task_id, {})
        curr_st = t_info.get("internal_state", "PENDING")

        if curr_st in ["READY", "PENDING"]:
            claimed, task_item = self.claim_subtask(task_id)
            if not claimed:
                return {
                    "success": False,
                    "task_id": task_id,
                    "error": "Failed to claim subtask (already claimed or unapproved)",
                }
        else:
            try:
                wt_resolved = self.scheduler._resolve_worktree_path(task_id)
                wt_path = os.path.normpath(str(wt_resolved)).replace("\\", "/")
            except Exception:
                wt_path = t_info.get("worktree_path") or str(
                    (self.scheduler.repo_root / ".worktrees" / task_id).resolve()
                )
            attempt_id = t_info.get("active_attempt_id") or f"{task_id}-att-1"
            dispatch_id = t_info.get("dispatch_id") or f"dsp-{uuid.uuid4().hex[:12]}"
            task_item = {
                "task_id": task_id,
                "attempt_id": attempt_id,
                "dispatch_id": dispatch_id,
                "workspace_isolation": "Git worktree",
                "worktree_path": wt_path,
                "working_directory": wt_path,
            }

        attempt_id = task_item["attempt_id"]
        dispatch_id = task_item["dispatch_id"]
        wt_dir = Path(task_item["working_directory"]).resolve()

        # Ensure worktree directory exists on disk
        if not wt_dir.exists():
            ok, setup_res = self.scheduler.setup_worktree(task_id, branch_slug=self.scheduler.branch_slug)
            if ok:
                wt_dir = Path(setup_res).resolve()
            else:
                err_msg = f"ERR_WORKTREE_SETUP_FAILED: Worktree path '{wt_dir}' does not exist and setup_worktree failed: {setup_res}"
                self._ingest_runner_event(
                    event_type="WORKER_FAILED",
                    task_id=task_id,
                    attempt_id=attempt_id,
                    payload={
                        "dispatch_id": dispatch_id,
                        "agent_reported": {
                            "summary": "Worktree setup failed",
                            "completion_claimed": False,
                        },
                        "runtime_observed": {
                            "evidence_observed": False,
                            "verification_passed": False,
                            "exit_code": 1,
                            "error_log_summary": err_msg,
                        },
                    },
                )
                self._record_worker_process_termination(
                    task_id=task_id,
                    attempt_id=attempt_id,
                    exit_code=1,
                    containment_status="CONTAINED",
                    process_tree_reaped=True,
                    worker_subprocess_pid=None,
                )
                return {
                    "success": False,
                    "task_id": task_id,
                    "error": err_msg,
                }

        # Pre-start worktree preparation and WORKER_START ingestion
        try:
            # Sync current coordinator HEAD into worktree branch so dependent tasks see integrated prerequisite changes
            try:
                coord_head = self.scheduler.get_coordinator_head()
                if coord_head:
                    run_governed_git_cmd(
                        ["git", "merge", "--no-ff", "-m", f"Sync coordinator HEAD {coord_head[:7]}", coord_head],
                        cwd=wt_dir,
                        capture_output=True,
                        text=True,
                    )
            except Exception:
                pass

            # Ingest WORKER_START
            self._ingest_runner_event(
                event_type="WORKER_START",
                task_id=task_id,
                attempt_id=attempt_id,
                payload={"dispatch_id": dispatch_id},
            )
        except Exception as pre_start_ex:
            err_msg = f"ERR_WORKTREE_PRE_START_SETUP_FAILED: Pre-start setup failed for '{task_id}': {pre_start_ex}"
            self._ingest_runner_event(
                event_type="WORKER_FAILED",
                task_id=task_id,
                attempt_id=attempt_id,
                payload={
                    "dispatch_id": dispatch_id,
                    "agent_reported": {
                        "summary": "Pre-start setup failed",
                        "completion_claimed": False,
                    },
                    "runtime_observed": {
                        "evidence_observed": False,
                        "verification_passed": False,
                        "exit_code": 1,
                        "error_log_summary": err_msg,
                    },
                },
            )
            self._record_worker_process_termination(
                task_id=task_id,
                attempt_id=attempt_id,
                exit_code=1,
                containment_status="CONTAINED",
                process_tree_reaped=True,
                worker_subprocess_pid=None,
            )
            return {
                "success": False,
                "task_id": task_id,
                "error": err_msg,
            }

        # Pre-execution main repository baseline capture (fails closed on error)
        try:
            pre_baseline = self._capture_main_repo_baseline(self.scheduler.repo_root)
        except Exception as pre_ex:
            err_msg = f"ERR_MAIN_REPO_LEAKAGE_CHECK_FAILED: Failed to capture pre-execution main repo baseline: {pre_ex}"
            self._ingest_runner_event(
                event_type="WORKER_FAILED",
                task_id=task_id,
                attempt_id=attempt_id,
                payload={
                    "dispatch_id": dispatch_id,
                    "agent_reported": {
                        "summary": "Main repository baseline capture failed",
                        "completion_claimed": False,
                    },
                    "runtime_observed": {
                        "evidence_observed": False,
                        "verification_passed": False,
                        "exit_code": 1,
                        "error_log_summary": err_msg,
                    },
                },
            )
            return {
                "success": False,
                "task_id": task_id,
                "error": err_msg,
            }

        # Stage 1 PREPARE: Capture pre-implementation content signatures inside worktree
        st_plan_path = self.scheduler.subtasks_dir / task_id / "plan.md"
        meta = parse_subtask_plan_metadata_full(st_plan_path) if st_plan_path.exists() else {}
        allowed_files = task_item.get("allowed_files") or meta.get("allowed_files", [])
        forbidden_files = task_item.get("forbidden_files") or meta.get("forbidden_files", [])
        verification_commands = task_item.get("verification_commands") or meta.get("verification_commands", [])

        pre_impl_signatures = {}
        pre_impl_dirs = set()
        fs_pre_inventory = self._scan_worktree_filesystem_inventory(wt_dir)
        for rel_p, obj_type in fs_pre_inventory:
            if obj_type == "FILE":
                full_f = wt_dir / rel_p
                pre_impl_signatures[rel_p] = compute_file_content_signature(full_f) if (full_f.exists() and full_f.is_file()) else "ABSENT"
            elif obj_type == "DIRECTORY":
                pre_impl_dirs.add(rel_p)

        for af in allowed_files:
            af_norm = af.replace("\\", "/").strip("/")
            if af_norm not in pre_impl_signatures:
                full_af = wt_dir / af_norm
                pre_impl_signatures[af_norm] = compute_file_content_signature(full_af) if (full_af.exists() and full_af.is_file()) else "ABSENT"

        # Prepare execution context
        subtask_context = {
            "task_id": task_id,
            "attempt_id": attempt_id,
            "dispatch_id": dispatch_id,
            "working_directory": os.path.normpath(str(wt_dir)).replace("\\", "/"),
            "allowed_files": allowed_files,
            "forbidden_files": forbidden_files,
            "verification_commands": verification_commands,
        }

        # Execute adapter
        result = self.adapter.execute_subtask(subtask_context, timeout_seconds=timeout)

        # Handle Timeout
        if result.timed_out:
            is_contained = bool(result.terminated_confirmed and not result.terminated_uncertain and result.process_tree_reaped)
            term_payload = {
                "attempt_id": attempt_id,
                "pid": result.worker_subprocess_pid,
                "exit_code": result.exit_code or 124,
                "containment_status": "CONTAINED" if is_contained else "UNCERTAIN",
                "process_tree_reaped": result.process_tree_reaped,
                "provenance": "HOST_OBSERVED",
            }
            if result.worker_subprocess_pid is not None:
                term_payload["worker_subprocess_pid"] = result.worker_subprocess_pid

            self._ingest_runner_event(
                event_type="WORKER_FAILED",
                task_id=task_id,
                attempt_id=attempt_id,
                payload={
                    "dispatch_id": dispatch_id,
                    "agent_reported": {
                        "summary": result.summary or "Worker process timed out",
                        "completion_claimed": False,
                    },
                    "runtime_observed": {
                        "evidence_observed": False,
                        "verification_passed": False,
                        "exit_code": result.exit_code or 124,
                        "error_log_summary": result.error_message or f"Worker execution timed out after {timeout}s",
                    },
                    "worker_process_termination": term_payload,
                },
            )
            self._record_worker_process_termination(
                task_id=task_id,
                attempt_id=attempt_id,
                exit_code=result.exit_code or 124,
                containment_status="CONTAINED" if is_contained else "UNCERTAIN",
                process_tree_reaped=result.process_tree_reaped,
                worker_subprocess_pid=result.worker_subprocess_pid,
            )
            return {
                "success": False,
                "task_id": task_id,
                "timed_out": True,
                "terminated_confirmed": result.terminated_confirmed,
                "terminated_uncertain": result.terminated_uncertain,
                "error": result.error_message,
            }

        # Handle Uncertain Termination
        if result.terminated_uncertain:
            term_payload = {
                "attempt_id": attempt_id,
                "pid": result.worker_subprocess_pid,
                "exit_code": result.exit_code or -1,
                "containment_status": "UNCERTAIN",
                "process_tree_reaped": result.process_tree_reaped,
                "provenance": "HOST_OBSERVED",
            }
            if result.worker_subprocess_pid is not None:
                term_payload["worker_subprocess_pid"] = result.worker_subprocess_pid

            self._ingest_runner_event(
                event_type="WORKER_FAILED",
                task_id=task_id,
                attempt_id=attempt_id,
                payload={
                    "dispatch_id": dispatch_id,
                    "agent_reported": {
                        "summary": result.summary or "Uncertain process termination",
                        "completion_claimed": False,
                    },
                    "runtime_observed": {
                        "evidence_observed": False,
                        "verification_passed": False,
                        "exit_code": result.exit_code or -1,
                        "error_log_summary": "Uncertain process termination state",
                    },
                    "worker_process_termination": term_payload,
                },
            )
            self._record_worker_process_termination(
                task_id=task_id,
                attempt_id=attempt_id,
                exit_code=result.exit_code or -1,
                containment_status="UNCERTAIN",
                process_tree_reaped=result.process_tree_reaped,
                worker_subprocess_pid=result.worker_subprocess_pid,
            )
            return {
                "success": False,
                "task_id": task_id,
                "terminated_uncertain": True,
                "terminated_confirmed": False,
                "error": "Uncertain process termination",
            }

        # Handle Execution Failure
        if result.exit_code != 0 or not result.completion_claimed:
            is_contained = bool(result.terminated_confirmed and not result.terminated_uncertain and result.process_tree_reaped)
            term_payload = {
                "attempt_id": attempt_id,
                "pid": result.worker_subprocess_pid,
                "exit_code": result.exit_code,
                "containment_status": "CONTAINED" if is_contained else "UNCERTAIN",
                "process_tree_reaped": result.process_tree_reaped,
                "provenance": "HOST_OBSERVED",
            }
            if result.worker_subprocess_pid is not None:
                term_payload["worker_subprocess_pid"] = result.worker_subprocess_pid

            self._ingest_runner_event(
                event_type="WORKER_FAILED",
                task_id=task_id,
                attempt_id=attempt_id,
                payload={
                    "dispatch_id": dispatch_id,
                    "agent_reported": {
                        "summary": result.summary or "Worker execution failed",
                        "completion_claimed": result.completion_claimed,
                    },
                    "runtime_observed": {
                        "evidence_observed": True,
                        "verification_passed": False,
                        "exit_code": result.exit_code,
                        "error_log_summary": result.error_message or f"Process exit code {result.exit_code}",
                    },
                    "worker_process_termination": term_payload,
                },
            )
            is_contained = bool(result.terminated_confirmed and not result.terminated_uncertain and result.process_tree_reaped)
            self._record_worker_process_termination(
                task_id=task_id,
                attempt_id=attempt_id,
                exit_code=result.exit_code,
                containment_status="CONTAINED" if is_contained else "UNCERTAIN",
                process_tree_reaped=result.process_tree_reaped,
                worker_subprocess_pid=result.worker_subprocess_pid,
            )
            return {
                "success": False,
                "task_id": task_id,
                "exit_code": result.exit_code,
                "terminated_confirmed": result.terminated_confirmed,
                "error": result.error_message,
            }

        # Post-execution main repository leakage comparison (fails closed on error)
        try:
            post_baseline = self._capture_main_repo_baseline(self.scheduler.repo_root)

            # Check new or modified files in post_baseline
            for p, (post_st, post_sig) in post_baseline.items():
                if p not in pre_baseline:
                    leak_msg = f"ERR_MAIN_REPO_LEAKAGE_DETECTED: Worker execution leaked new modification in '{p}' to main repository root"
                    self._ingest_runner_event(
                        event_type="WORKER_FAILED",
                        task_id=task_id,
                        attempt_id=attempt_id,
                        payload={
                            "dispatch_id": dispatch_id,
                            "agent_reported": {"summary": "Main repository isolation leak detected", "completion_claimed": False},
                            "runtime_observed": {"evidence_observed": True, "verification_passed": False, "exit_code": 1, "error_log_summary": leak_msg},
                        },
                    )
                    return {"success": False, "task_id": task_id, "error": leak_msg}
                elif post_sig != pre_baseline[p][1]:
                    leak_msg = f"ERR_MAIN_REPO_LEAKAGE_DETECTED: Worker execution modified pre-existing developer file '{p}' in main repository root"
                    self._ingest_runner_event(
                        event_type="WORKER_FAILED",
                        task_id=task_id,
                        attempt_id=attempt_id,
                        payload={
                            "dispatch_id": dispatch_id,
                            "agent_reported": {"summary": "Main repository isolation leak detected", "completion_claimed": False},
                            "runtime_observed": {"evidence_observed": True, "verification_passed": False, "exit_code": 1, "error_log_summary": leak_msg},
                        },
                    )
                    return {"success": False, "task_id": task_id, "error": leak_msg}

            # Check deleted files
            for p in pre_baseline:
                if p not in post_baseline:
                    leak_msg = f"ERR_MAIN_REPO_LEAKAGE_DETECTED: Worker execution deleted pre-existing file '{p}' in main repository root"
                    self._ingest_runner_event(
                        event_type="WORKER_FAILED",
                        task_id=task_id,
                        attempt_id=attempt_id,
                        payload={
                            "dispatch_id": dispatch_id,
                            "agent_reported": {"summary": "Main repository isolation leak detected", "completion_claimed": False},
                            "runtime_observed": {"evidence_observed": True, "verification_passed": False, "exit_code": 1, "error_log_summary": leak_msg},
                        },
                    )
                    return {"success": False, "task_id": task_id, "error": leak_msg}

        except Exception as leak_ex:
            err_msg = f"ERR_MAIN_REPO_LEAKAGE_CHECK_FAILED: Failed to perform post-execution main repo leakage check: {leak_ex}"
            self._ingest_runner_event(
                event_type="WORKER_FAILED",
                task_id=task_id,
                attempt_id=attempt_id,
                payload={
                    "dispatch_id": dispatch_id,
                    "agent_reported": {"summary": "Main repository leakage check failed", "completion_claimed": False},
                    "runtime_observed": {"evidence_observed": False, "verification_passed": False, "exit_code": 1, "error_log_summary": err_msg},
                },
            )
            return {"success": False, "task_id": task_id, "error": err_msg}

        # Stage 2 Gate: Worktree Implementation Evidence & 100% Scope Compliance Audit
        try:
            wt_porcelain = get_porcelain_z_status(wt_dir)
            if wt_porcelain is None:
                raise RuntimeError("get_porcelain_z_status(wt_dir) returned None")

            # Requirement A: Qualifying Allowed Files Content Signature Modification
            has_qualifying_change = False
            for af in allowed_files:
                af_norm = af.replace("\\", "/").strip("/")
                full_af = wt_dir / af_norm
                current_sig = compute_file_content_signature(full_af) if (full_af.exists() and full_af.is_file()) else "ABSENT"
                if current_sig != pre_impl_signatures.get(af_norm):
                    has_qualifying_change = True
                    break

            if not has_qualifying_change:
                err_msg = f"ERR_WORKTREE_IMPLEMENTATION_ABSENT: No qualifying implementation content changes detected in assigned Allowed Files inside worktree '{wt_dir}'"
                self._ingest_runner_event(
                    event_type="WORKER_FAILED",
                    task_id=task_id,
                    attempt_id=attempt_id,
                    payload={
                        "dispatch_id": dispatch_id,
                        "agent_reported": {"summary": "Implementation evidence missing", "completion_claimed": False},
                        "runtime_observed": {"evidence_observed": True, "verification_passed": False, "exit_code": 1, "error_log_summary": err_msg},
                    },
                )
                return {"success": False, "task_id": task_id, "error": err_msg}

            # Combined Inventory: Git Porcelain Status + Direct Filesystem Traversal
            fs_inventory = self._scan_worktree_filesystem_inventory(wt_dir)

            cfg = self._get_project_config(self.scheduler.repo_root)
            nested_dir_norm = (cfg.worktree.nested_dir if cfg else ".worktrees").strip("/")
            nested_token = f"{nested_dir_norm}/"
            porcelain_active_paths = set()
            for entry in wt_porcelain:
                p = entry.get("path", "")
                p_norm = p.replace("\\", "/").strip("/")
                if f"/{nested_token}" in p_norm or p_norm.startswith(nested_token):
                    p_norm = p_norm.split(nested_token, 1)[1].split("/", 1)[-1]
                porcelain_active_paths.add(p_norm)

                orig_p = entry.get("orig_path")
                if orig_p:
                    orig_norm = orig_p.replace("\\", "/").strip("/")
                    if f"/{nested_token}" in orig_norm or orig_norm.startswith(nested_token):
                        orig_norm = orig_norm.split(nested_token, 1)[1].split("/", 1)[-1]
                    porcelain_active_paths.add(orig_norm)

            combined_active_paths = set(porcelain_active_paths)
            for rel_p, obj_type in fs_inventory:
                if obj_type in ("SYMLINK", "FIFO", "SOCKET", "DEVICE", "UNEXPECTED_OBJECT_TYPE"):
                    combined_active_paths.add(rel_p)
                elif obj_type == "DIRECTORY":
                    if rel_p not in pre_impl_dirs and not any(k.startswith(rel_p + "/") for k in pre_impl_signatures):
                        combined_active_paths.add(rel_p)
                elif rel_p not in pre_impl_signatures:
                    combined_active_paths.add(rel_p)
                else:
                    full_p = wt_dir / rel_p
                    if full_p.exists() and full_p.is_file():
                        cur_sig = compute_file_content_signature(full_p)
                        if cur_sig != pre_impl_signatures.get(rel_p):
                            combined_active_paths.add(rel_p)

            # Requirement B: 100% Worktree Scope Compliance Audit across active combined inventory
            for p_norm in combined_active_paths:
                if self._is_known_runtime_or_metadata_path(p_norm, include_prep_state=False):
                    continue
                if "__pycache__" in p_norm.split("/") or p_norm.endswith((".pyc", ".pyo")):
                    continue

                is_allowed = any(
                    p_norm == af.replace("\\", "/").strip("/")
                    or Path(p_norm).name == Path(af).name
                    or ((wt_dir / p_norm).is_dir() and any(af.replace("\\", "/").strip("/").startswith(p_norm + "/") for af in allowed_files))
                    for af in allowed_files
                )
                if not is_allowed:
                    err_msg = f"ERR_WORKTREE_COMMIT_UNAUTHORIZED_FILE: Unauthorized change or object '{p_norm}' detected inside worktree '{wt_dir}' outside assigned Allowed Files"
                    self._ingest_runner_event(
                        event_type="WORKER_FAILED",
                        task_id=task_id,
                        attempt_id=attempt_id,
                        payload={
                            "dispatch_id": dispatch_id,
                            "agent_reported": {"summary": "Unauthorized file in worktree", "completion_claimed": False},
                            "runtime_observed": {"evidence_observed": True, "verification_passed": False, "exit_code": 1, "error_log_summary": err_msg},
                        },
                    )
                    return {"success": False, "task_id": task_id, "error": err_msg}

        except Exception as gate_ex:
            err_msg = f"ERR_WORKTREE_IMPLEMENTATION_GATE_FAILED: Worktree implementation evidence audit failed: {gate_ex}"
            self._ingest_runner_event(
                event_type="WORKER_FAILED",
                task_id=task_id,
                attempt_id=attempt_id,
                payload={
                    "dispatch_id": dispatch_id,
                    "agent_reported": {"summary": "Worktree implementation audit failed", "completion_claimed": False},
                    "runtime_observed": {"evidence_observed": False, "verification_passed": False, "exit_code": 1, "error_log_summary": err_msg},
                },
            )
            return {"success": False, "task_id": task_id, "error": err_msg}

        # Worker execution succeeded -> Execute declared verification commands
        ver_res = self.scheduler.execute_subtask_verification(task_id)
        ver_passed = ver_res.get("verification_passed", False)
        ver_exit = ver_res.get("exit_code", 1)

        if ver_passed:
            is_contained = bool(result.terminated_confirmed and not result.terminated_uncertain and result.process_tree_reaped)
            term_payload = {
                "attempt_id": attempt_id,
                "pid": result.worker_subprocess_pid,
                "exit_code": result.exit_code,
                "containment_status": "CONTAINED" if is_contained else "UNCERTAIN",
                "process_tree_reaped": result.process_tree_reaped,
                "provenance": "HOST_OBSERVED",
            }
            if result.worker_subprocess_pid is not None:
                term_payload["worker_subprocess_pid"] = result.worker_subprocess_pid

            self._ingest_runner_event(
                event_type="WORKER_COMPLETED",
                task_id=task_id,
                attempt_id=attempt_id,
                payload={
                    "dispatch_id": dispatch_id,
                    "agent_reported": {
                        "summary": result.summary or "Subtask execution completed",
                        "completion_claimed": True,
                        "artifacts_modified": result.artifacts_modified,
                    },
                    "runtime_observed": {
                        "evidence_observed": True,
                        "verification_passed": True,
                        "exit_code": 0,
                        "executed_commands": ver_res.get("executed_commands", []),
                        "execution_directory": ver_res.get("execution_directory"),
                    },
                    "worker_process_termination": term_payload,
                },
            )

            # Invoke worker commit handoff
            commit_ok, commit_sha_or_err = self.scheduler.commit_worktree_subtask(task_id)

            is_contained = bool(result.terminated_confirmed and not result.terminated_uncertain and result.process_tree_reaped)
            self._record_worker_process_termination(
                task_id=task_id,
                attempt_id=attempt_id,
                exit_code=result.exit_code,
                containment_status="CONTAINED" if is_contained else "UNCERTAIN",
                process_tree_reaped=result.process_tree_reaped,
                worker_subprocess_pid=result.worker_subprocess_pid,
            )

            self.scheduler.acquire_lock()
            try:
                state = self.scheduler.load_state()
            finally:
                self.scheduler.release_lock()
            task_commit_sha = state.get("task_states", {}).get(task_id, {}).get("task_commit_sha")

            if commit_ok:
                return {
                    "success": True,
                    "task_id": task_id,
                    "commit_sha": task_commit_sha or commit_sha_or_err,
                    "summary": result.summary,
                }
            else:
                return {
                    "success": False,
                    "task_id": task_id,
                    "commit_error": commit_sha_or_err,
                    "error": f"Worker commit handoff failed: {commit_sha_or_err}",
                }
        else:
            # Verification command failed -> report failed completion
            self._ingest_runner_event(
                event_type="WORKER_COMPLETED",
                task_id=task_id,
                attempt_id=attempt_id,
                payload={
                    "dispatch_id": dispatch_id,
                    "agent_reported": {
                        "summary": result.summary or "Worker completed but verification failed",
                        "completion_claimed": True,
                    },
                    "runtime_observed": {
                        "evidence_observed": True,
                        "verification_passed": False,
                        "exit_code": ver_exit,
                        "executed_commands": ver_res.get("executed_commands", []),
                        "error_log_summary": f"Verification commands failed with exit code {ver_exit}",
                    },
                },
            )
            is_contained = bool(result.terminated_confirmed and not result.terminated_uncertain and result.process_tree_reaped)
            self._record_worker_process_termination(
                task_id=task_id,
                attempt_id=attempt_id,
                exit_code=ver_exit,
                containment_status="CONTAINED" if is_contained else "UNCERTAIN",
                process_tree_reaped=result.process_tree_reaped,
                worker_subprocess_pid=result.worker_subprocess_pid,
            )
            return {
                "success": False,
                "task_id": task_id,
                "verification_passed": False,
                "error": f"Verification commands failed with exit code {ver_exit}",
            }

    def run_cycle(self) -> List[Dict[str, Any]]:
        """
        Executes one full discovery, claim, execution cycle across ready subtasks.
        Returns list of execution outcome dictionaries.
        Bounded concurrent dispatch is enforced using ThreadPoolExecutor sized from max_workers.
        """
        ready_items = self.discover_ready_subtasks()
        if not ready_items:
            return []

        max_workers = max(1, int(getattr(self.scheduler, "max_workers", 4)))

        if max_workers == 1 or len(ready_items) == 1:
            results = []
            for item in ready_items:
                task_id = item["task_id"]
                res = self.run_subtask(task_id)
                results.append(res)
            return results

        results = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_task = {
                executor.submit(self.run_subtask, item["task_id"]): item["task_id"]
                for item in ready_items
            }
            for future in concurrent.futures.as_completed(future_to_task):
                task_id = future_to_task[future]
                try:
                    res = future.result()
                    results.append(res)
                except Exception as e:
                    results.append({
                        "success": False,
                        "task_id": task_id,
                        "error": f"Worker execution unhandled exception: {e}",
                    })

        return results


def main(argv=None) -> int:
    """
    Standalone CLI entrypoint for autonomous worker process execution in worktrees.
    Reads SUBTASK_ID from environment, validates ID format, resolves subtask plan, and executes verification commands.
    """
    subtask_id = os.environ.get("SUBTASK_ID")
    if not subtask_id:
        print("❌ Error: ERR_SUBTASK_ID_MISSING: Environment variable SUBTASK_ID is required.", file=sys.stderr)
        return 2

    try:
        clean_subtask_id = validate_subtask_id(subtask_id)
    except PlanMaterializerError:
        print("❌ Error: ERR_SUBTASK_ID_INVALID: Subtask ID format is invalid.", file=sys.stderr)
        return 2

    curr = Path.cwd().resolve()
    repo_root = None
    for p in [curr] + list(curr.parents):
        git_path = p / ".git"
        if git_path.is_file():
            try:
                content = git_path.read_text(encoding="utf-8")
                for line in content.splitlines():
                    if line.startswith("gitdir:"):
                        gd = Path(line.split(":", 1)[1].strip()).resolve()
                        repo_root = gd.parent.parent.parent.resolve()
                        break
            except Exception:
                pass
            if repo_root:
                break
        if git_path.is_dir():
            repo_root = p.resolve()
            break

    if not repo_root:
        try:
            res_git = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=curr, capture_output=True, text=True)
            if res_git.returncode == 0 and res_git.stdout.strip():
                repo_root = Path(res_git.stdout.strip()).resolve()
        except Exception:
            pass

    if not repo_root:
        repo_root = Path(__file__).resolve().parent.parent

    if repo_root and curr == repo_root:
        print("❌ Error: ERR_WORKTREE_ISOLATION_VIOLATION: Worker execution must occur inside an assigned worktree, not the main repository root.", file=sys.stderr)
        return 2

    expected_wt = os.environ.get("WORKTREE_PATH")
    if not expected_wt or not expected_wt.strip():
        print("❌ Error: ERR_WORKTREE_PATH_REQUIRED: Environment variable WORKTREE_PATH is required and cannot be blank.", file=sys.stderr)
        return 2

    exp_path = Path(expected_wt).resolve()
    if curr != exp_path:
        print(f"❌ Error: ERR_WORKTREE_IDENTITY_MISMATCH: Current working directory '{curr}' does not match assigned worktree '{exp_path}'.", file=sys.stderr)
        return 2

    work_base = repo_root / "ai" / "work"
    st_plan_path = None
    if work_base.exists():
        for branch_dir in work_base.iterdir():
            if branch_dir.is_dir() and not branch_dir.name.startswith("."):
                candidate = branch_dir / "subtasks" / clean_subtask_id / "plan.md"
                if candidate.exists():
                    st_plan_path = candidate
                    break

    if not st_plan_path or not st_plan_path.exists():
        print(f"❌ Error: ERR_SUBTASK_PLAN_NOT_FOUND: Subtask plan for '{clean_subtask_id}' could not be found under ai/work/", file=sys.stderr)
        return 2

    try:
        meta = parse_subtask_plan_metadata_full(st_plan_path)
    except Exception as e:
        print(f"❌ Error: ERR_SUBTASK_PLAN_PARSE_FAILED: {e}", file=sys.stderr)
        return 1

    allowed_files = meta.get("allowed_files", [])
    for target_f in allowed_files:
        try:
            resolve_subtask_target_path(
                target_f,
                worktree_path=exp_path,
                cwd=curr,
                worktree_required=True
            )
        except ValueError as ve:
            print(f"❌ Error: {ve}", file=sys.stderr)
            return 2

    verification_commands = meta.get("verification_commands", [])
    if not verification_commands:
        allowed_files = meta.get("allowed_files", [])
        if allowed_files:
            first_f = allowed_files[0]
            verification_commands = [f"python3 -c \"from pathlib import Path; assert Path('{first_f}').exists()\""]
        else:
            verification_commands = ["python3 -c \"print('No verification commands declared')\""]

    for cmd in verification_commands:
        print(f"Executing worker command: {cmd}")
        if needs_shell_execution(cmd):
            res = run_sanitized_subprocess_run(cmd, shell=True, cwd=str(curr), capture_output=True, text=True)
        else:
            argv = split_command_args(cmd)
            res = run_sanitized_subprocess_run(argv, shell=False, cwd=str(curr), capture_output=True, text=True)
        if res.returncode != 0:
            print(f"❌ Worker verification command failed (exit code {res.returncode}): {cmd}", file=sys.stderr)
            if res.stdout:
                print(res.stdout, file=sys.stderr)
            if res.stderr:
                print(res.stderr, file=sys.stderr)
            return res.returncode

    print(f"✅ Standalone worker execution successfully completed for subtask '{subtask_id}'.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
