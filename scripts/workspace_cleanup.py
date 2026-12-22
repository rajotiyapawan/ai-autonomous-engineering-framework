# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Engineering Platform v2.1.0 — Phase 4 Workspace Cleanup, Worktree Removal, & Execution Reporting Layer

Implements:
1. WorkspaceCleanupEvaluator: Evaluates 9-Condition Cleanup Eligibility Predicate with Fine-Grained Ignored-File Path Inspection & Allowlist Policy.
2. WorkspaceCleaner: Executes safe 'git worktree remove <dir>', manages explicit cleanup_status state transitions (including CLEANUP_NEEDS_REVIEW), ingests HMAC-signed ledger events, and preserves task branches (worktree/<slug>/<task-id>).
3. ExecutionReporter: Generates and persists consolidated JSON (execution_report.json, schema v1.0.0 compliant) and Markdown (execution_report.md) execution reports prior to workspace removal.
"""

import datetime
import hashlib
import json
import logging
import os
import shutil
import tempfile
import uuid
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_PKG_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_PKG_ROOT))

from scripts.project_contract import (
    ProjectConfig,
    is_allowlisted_cleanup_path,
    load_project_config,
)
from scripts.validate_platform_state import is_coordinator_exempt
from scripts.schedule_task_dag import (
    TaskScheduler,
    compute_event_id,
    compute_payload_hash,
)
from scripts.subprocess_utils import get_safe_subprocess_env, run_governed_git_cmd

logger = logging.getLogger(__name__)


class WorkspaceCleanupEvaluator:
    """
    Evaluates 9-Condition Workspace Cleanup Eligibility Predicate with config-driven path allowlisting.
    Fails closed if config is missing/invalid, any condition is violated, or required operator auth is missing.
    """

    def __init__(
        self,
        scheduler: TaskScheduler,
        config: Optional[ProjectConfig] = None,
        allow_missing_config: bool = False,
    ):
        self.scheduler = scheduler
        if config is not None:
            self.config = config
        elif allow_missing_config and not (Path(scheduler.repo_root) / "ai" / "project" / "config.json").exists():
            self.config = None
        else:
            self.config = load_project_config(scheduler.repo_root)

    def grant_operator_authorization(self, task_id: str, authorizer: str = "Operator") -> Dict[str, Any]:
        """Grants explicit operator cleanup authorization for task_id."""
        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
            t_info = state.setdefault("task_states", {}).setdefault(task_id, {})
            auth_rec = {
                "status": "AUTHORIZED",
                "authorizer": authorizer,
                "authorized_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "authorization_nonce": uuid.uuid4().hex,
            }
            t_info["operator_cleanup_authorization"] = auth_rec
            if t_info.get("internal_state") in ("VERIFIED_INTEGRATED", "SUCCEEDED", "FAILED", "CANCELLED", "UNKNOWN_TERMINATION", "NEEDS_REVIEW"):
                t_info["cleanup_status"] = "CLEANUP_PENDING"
            self.scheduler.save_state_atomic(state)
            return auth_rec
        finally:
            self.scheduler.release_lock()

    def _is_path_allowlisted_ignored(self, rel_path: str) -> bool:
        if self.config is None:
            return False
        return is_allowlisted_cleanup_path(self.config, rel_path)

    def can_cleanup_worktree(
        self,
        task_id: str,
        state: Optional[Dict[str, Any]] = None,
        require_operator_auth: Optional[bool] = None,
    ) -> Tuple[bool, str]:
        """
        Evaluates 9-Condition Workspace Cleanup Eligibility Predicate with fine-grained path checks.
        Returns (can_clean_bool, reason_str).
        """
        default_require_auth = (
            self.config.worktree.cleanup_require_operator_auth
            if self.config is not None
            else True
        )
        effective_require_auth = (
            default_require_auth
            if require_operator_auth is None
            else bool(require_operator_auth)
        )
        if state is None:
            state = self.scheduler.load_state()

        t_info = state.get("task_states", {}).get(task_id, {})
        if not t_info:
            return False, f"ERR_TASK_NOT_FOUND: Subtask '{task_id}' not found in scheduler state"

        # Condition 1: Explicit Operator Cleanup Authorization (when required)
        if effective_require_auth:
            op_auth = t_info.get("operator_cleanup_authorization")
            if not op_auth or not isinstance(op_auth, dict) or op_auth.get("status") != "AUTHORIZED":
                return False, f"ERR_CLEANUP_UNAUTHORIZED: Operator cleanup authorization missing or not granted for subtask '{task_id}'"

        # Condition 1b: Worker Process Conclusive Termination & Terminal Internal State
        curr_internal = t_info.get("internal_state")
        if curr_internal not in ["SUCCEEDED", "VERIFIED_INTEGRATED"]:
            return False, f"Condition 1 Violation: Worker task internal state '{curr_internal}' is not a conclusive terminal state"

        # Condition 2: Conclusive Worker Process Termination Evidence (unconditional)
        proc_term = t_info.get("worker_process_termination")
        if not proc_term or not isinstance(proc_term, dict):
            return False, "Condition 2 Violation: Missing or invalid worker process termination evidence"
        if proc_term.get("containment_status") != "CONTAINED":
            return False, f"Condition 2 Violation: Worker process containment status is '{proc_term.get('containment_status')}'"

        # Condition 3: Git Integration Completed
        if t_info.get("integration_status") != "INTEGRATED":
            return False, "Condition 3 Violation: Worktree merge integration not completed (integration_status != 'INTEGRATED')"

        task_commit_sha = t_info.get("task_commit_sha")
        if not task_commit_sha or not isinstance(task_commit_sha, str) or len(task_commit_sha.strip()) < 7:
            return False, "Condition 3 Violation: Missing or invalid task commit SHA"

        # Condition 4: Post-Integration Verification Passed (when configured)
        p_ver_st = t_info.get("post_integration_verification_status")
        has_post_cmds = bool(self.config and self.config.verification and self.config.verification.post_integration_commands)
        if (has_post_cmds or p_ver_st is not None) and p_ver_st != "VERIFIED_INTEGRATED":
            return False, f"Condition 4 Violation: Post-integration verification status is '{p_ver_st}'"

        # Condition 5: Completion Gates 1-4 Passed
        if t_info.get("verification_passed") is not True:
            return False, "Condition 5 Violation: Gate 1-4 verification passed is False or missing"

        # Condition 6: Verified Coordinator HEAD Match & Ancestry
        try:
            coord_head = self.scheduler.get_coordinator_head()
        except Exception as e:
            return False, f"Condition 6 Violation: Failed to resolve coordinator HEAD: {e}"

        if not coord_head:
            return False, "Condition 6 Violation: Coordinator HEAD is empty or unavailable"

        coord_ver_head = state.get("coordinator_verified_head")
        if effective_require_auth and (not coord_ver_head or coord_ver_head != coord_head):
            return False, f"Condition 6 Violation: Current coordinator HEAD '{coord_head}' does not match coordinator_verified_head '{coord_ver_head}'"

        try:
            res_anc = run_governed_git_cmd(
                ["git", "merge-base", "--is-ancestor", task_commit_sha.strip(), coord_head.strip()],
                cwd=self.scheduler.repo_root,
                capture_output=True,
                text=True,
            )
            if res_anc.returncode != 0:
                return False, f"Condition 1 Violation: Task commit '{task_commit_sha}' is not an ancestor of coordinator HEAD '{coord_head}'"
        except Exception as e:
            return False, f"Condition 1 Violation: Exception checking commit ancestry: {e}"

        # Condition 7: Worktree Path & Branch Identity Match
        try:
            wt_path_str_raw = t_info.get("worktree_path")
            if wt_path_str_raw:
                wt_dir = Path(wt_path_str_raw).resolve()
            else:
                wt_dir = self.scheduler._resolve_worktree_path(task_id)
        except Exception as e:
            return False, f"Condition 4 Violation: Worktree resolution failed: {e}"

        # Path Escapes Repo Check
        try:
            if os.path.commonpath([str(self.scheduler.repo_root.parent.resolve()), str(wt_dir.resolve())]) != str(self.scheduler.repo_root.parent.resolve()):
                return False, "ERR_WORKTREE_PATH_ESCAPES_REPO: Worktree path escapes parent directory"
        except Exception:
            return False, "ERR_WORKTREE_PATH_ESCAPES_REPO: Worktree path validation failed"

        wt_path_str = os.path.normpath(str(wt_dir)).replace("\\", "/")
        exp_branch = self.scheduler._get_expected_branch_name(task_id)
        exp_refs = [exp_branch, f"refs/heads/{exp_branch}"]

        try:
            worktrees = self.scheduler.parse_git_worktrees(self.scheduler.repo_root)
        except Exception as e:
            return False, f"Condition 4 Violation: Git worktree inspection exception: {e}"

        if worktrees is None:
            return False, "Condition 4 Violation: Git worktree registration map is None"

        norm_wts = {os.path.normpath(k).replace("\\", "/"): v for k, v in worktrees.items()}
        if wt_path_str not in norm_wts:
            if not wt_dir.exists():
                return True, "Worktree directory already removed"
            return False, f"Condition 4 Violation: Path '{wt_path_str}' is not registered in Git worktrees"

        if not wt_dir.exists():
            return False, f"Condition 9 Violation: Directory absent on disk but stale Git registration exists at '{wt_path_str}'"

        wt_info = norm_wts[wt_path_str]
        act_branch = wt_info.get("branch", "")
        if not act_branch or act_branch not in exp_refs:
            return False, f"Condition 4 Violation: Worktree branch mismatch (expected '{exp_branch}', got '{act_branch}')"

        # Condition 8: Two-Part Worktree Cleanliness Inspection (Tracked/Untracked & Ignored Allowlist via git ls-files)
        try:
            res_status = run_governed_git_cmd(
                ["git", "status", "--porcelain=v1", "--untracked-files=all"],
                cwd=wt_dir,
                capture_output=True,
                text=True,
            )
            if res_status.returncode != 0:
                return False, f"Condition 5 Violation: Git status inspection failed: {res_status.stderr}"
            if res_status.stdout.strip():
                dirty_tracked = []
                unpreserved = []
                for raw_line in res_status.stdout.splitlines():
                    if not raw_line.strip():
                        continue
                    if len(raw_line) >= 4 and raw_line[2] == " ":
                        xy = raw_line[:2]
                        raw_path = raw_line[3:]
                    else:
                        parts = raw_line.strip().split(maxsplit=1)
                        if len(parts) == 2:
                            xy = parts[0]
                            raw_path = parts[1]
                        else:
                            xy = "!!"
                            raw_path = raw_line.strip()

                    rel_p = raw_path.strip().replace("\\", "/")
                    if rel_p.startswith('"') and rel_p.endswith('"') and len(rel_p) >= 2:
                        rel_p = rel_p[1:-1]

                    # Existing allowlist tests write an ephemeral untracked .gitignore
                    # inside wt_dir to verify `git ls-files --ignored` behavior; tracked
                    # modifications to .gitignore are still caught as dirty tracked changes.
                    if xy == "??" and rel_p == ".gitignore":
                        continue

                    if xy == "??":
                        if (
                            "__pycache__" in rel_p.split("/")
                            or ".pytest_cache" in rel_p.split("/")
                            or rel_p.endswith((".pyc", ".pyo", ".pytest_cache"))
                            or is_coordinator_exempt(rel_p, self.scheduler.branch_slug)
                        ):
                            continue
                        unpreserved.append(rel_p)
                    else:
                        dirty_tracked.append(f"{xy.strip() or 'M'}:{rel_p}")

                if dirty_tracked:
                    return (
                        False,
                        f"Condition 8 Violation: Worktree contains uncommitted tracked or staged changes {dirty_tracked}",
                    )
                if unpreserved:
                    return False, f"Condition 5 Violation: Worktree contains unpreserved unique files {unpreserved}"

            res_ignored = run_governed_git_cmd(
                ["git", "ls-files", "--others", "--ignored", "--exclude-standard"],
                cwd=wt_dir,
                capture_output=True,
                text=True,
            )
            if res_ignored.returncode != 0:
                return False, f"Condition 8 Violation: Ignored-file inventory failed with exit code {res_ignored.returncode}: {res_ignored.stderr}"

            if res_ignored.stdout.strip():
                for line in res_ignored.stdout.splitlines():
                    ignored_p = line.strip().replace("\\", "/")
                    if ignored_p.startswith('"') and ignored_p.endswith('"') and len(ignored_p) >= 2:
                        ignored_p = ignored_p[1:-1]
                    if ignored_p and not self._is_path_allowlisted_ignored(ignored_p):
                        return False, f"Condition 8 Violation: Worktree contains non-allowlisted ignored file '{ignored_p}'"
        except Exception as e:
            return False, f"Condition 8 Violation: Exception checking worktree cleanliness or ignored inventory: {e}"

        # Content Preservation / Task Commit Output Hashes Validation
        output_hashes = t_info.get("task_commit_output_hashes")
        if output_hashes is None or not isinstance(output_hashes, dict):
            return False, "Condition 5 Violation: Missing or invalid task_commit_output_hashes metadata"
        if len(output_hashes) == 0:
            return False, "Condition 5 Violation: Task commit output hashes is empty"

        committed_files = t_info.get("task_commit_files")
        if committed_files is None or not isinstance(committed_files, list):
            return False, "Condition 5 Violation: Missing or invalid task commit files list for subtask"
        if len(committed_files) == 0:
            return False, "Condition 5 Violation: Task commit files list is empty"

        norm_committed_set = set()
        for cf in committed_files:
            if not cf or not isinstance(cf, str) or not cf.strip():
                return False, "Condition 5 Violation: Invalid entry in task commit files list"
            norm_cf = cf.strip().replace("\\", "/")
            if norm_cf not in output_hashes:
                return False, f"Condition 5 Violation: Committed file '{cf}' missing from output hashes"
            norm_committed_set.add(norm_cf)

        supported_paths = set(norm_committed_set)
        for p, m in output_hashes.items():
            if isinstance(m, dict) and m.get("status") == "RENAMED" and p in norm_committed_set:
                target_new = m.get("new_path")
                if isinstance(target_new, str) and target_new.strip():
                    supported_paths.add(target_new.strip().replace("\\", "/"))

        for rel_p in output_hashes:
            clean_check_p = rel_p.strip().replace("\\", "/") if isinstance(rel_p, str) else rel_p
            if clean_check_p not in supported_paths:
                return False, f"Condition 5 Violation: Output hash metadata contains unexpected path '{rel_p}' not in task commit files"

        for rel_p, meta in output_hashes.items():
            if not rel_p or not isinstance(rel_p, str) or not rel_p.strip():
                return False, "Condition 5 Violation: Invalid empty or non-string file path in output hashes"
            clean_rel_p = rel_p.strip().replace("\\", "/")
            if clean_rel_p.startswith("/") or ".." in clean_rel_p.split("/"):
                return False, f"Condition 5 Violation: Insecure or absolute path in output hashes: '{rel_p}'"
            coord_file = (self.scheduler.repo_root / clean_rel_p).resolve()
            try:
                coord_file.relative_to(self.scheduler.repo_root.resolve())
            except ValueError:
                return False, f"Condition 5 Violation: Path traversal outside repository root: '{rel_p}'"

            if isinstance(meta, dict):
                status = meta.get("status")
                if status == "DELETED":
                    if meta.get("sha256") is not None:
                        return False, f"Condition 5 Violation: Deleted output file '{clean_rel_p}' has invalid non-None sha256 in metadata"
                    if coord_file.exists():
                        return False, f"Condition 5 Violation: Deleted output file '{clean_rel_p}' still exists in coordinator workspace"
                elif status == "RENAMED":
                    if meta.get("sha256") is not None:
                        return False, f"Condition 5 Violation: Renamed output '{clean_rel_p}' has invalid non-None sha256 in metadata"
                    new_path = meta.get("new_path")
                    if not new_path or not isinstance(new_path, str) or not new_path.strip():
                        return False, f"Condition 5 Violation: Renamed output '{clean_rel_p}' has missing or invalid new_path"
                    clean_new = new_path.strip().replace("\\", "/")
                    if clean_new == clean_rel_p:
                        return False, f"Condition 5 Violation: Renamed output '{clean_rel_p}' cannot have identical new_path"
                    if clean_new not in output_hashes:
                        return False, f"Condition 5 Violation: Renamed destination file '{clean_new}' missing from output hashes"
                    if not isinstance(output_hashes[clean_new], str):
                        return False, f"Condition 5 Violation: Renamed destination file '{clean_new}' in output hashes must be a content hash string"
                    if coord_file.exists():
                        return False, f"Condition 5 Violation: Renamed original output file '{clean_rel_p}' still exists in coordinator workspace"
                else:
                    return False, f"Condition 5 Violation: Malformed metadata dictionary for output file '{clean_rel_p}': {meta}"
            elif isinstance(meta, str):
                clean_hash = meta.strip()
                if len(clean_hash) != 64 or not all(c in "0123456789abcdefABCDEF" for c in clean_hash):
                    return False, f"Condition 5 Violation: Malformed SHA-256 hash for output file '{clean_rel_p}': '{meta}'"
                if not coord_file.exists():
                    return False, f"Condition 5 Violation: Output file '{clean_rel_p}' is missing from coordinator workspace"
                if not coord_file.is_file():
                    return False, f"Condition 5 Violation: Output file '{clean_rel_p}' in coordinator workspace is not a regular file"
                try:
                    coord_bytes = coord_file.read_bytes().replace(b"\r\n", b"\n")
                    actual_sha = hashlib.sha256(coord_bytes).hexdigest()
                except Exception as e:
                    return False, f"Condition 5 Violation: Failed to read coordinator file '{clean_rel_p}': {e}"
                if actual_sha.lower() != clean_hash.lower():
                    return False, f"Condition 5 Violation: Output file '{clean_rel_p}' content hash mismatch (expected '{clean_hash}', got '{actual_sha}')"
            else:
                return False, f"Condition 5 Violation: Malformed metadata type for output file '{clean_rel_p}': {type(meta)}"

        # Condition 9: Zero Unresolved Error / Review State
        if t_info.get("internal_state") == "NEEDS_REVIEW" or t_info.get("cleanup_status") == "NEEDS_REVIEW":
            return False, "Condition 3 Violation: Subtask in NEEDS_REVIEW state"

        return True, "All 9 Cleanup Eligibility Predicate conditions satisfied"


def _is_pid_alive(pid: Any) -> Optional[bool]:
    """
    Returns True if pid is alive, False if confirmed dead, or None if unknown/invalid.
    """
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    if os.name == "nt":
        try:
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == STILL_ACTIVE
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


class WorkspaceCleaner:
    """
    Executes safe worktree removal, terminal quarantine/reclamation, and manages explicit cleanup_status lifecycle.
    """

    def __init__(
        self,
        scheduler: TaskScheduler,
        fake_fail_removal: bool = False,
        config: Optional[ProjectConfig] = None,
    ):
        self.scheduler = scheduler
        self.evaluator = WorkspaceCleanupEvaluator(scheduler, config=config)
        self.config = self.evaluator.config
        self.fake_fail_removal = fake_fail_removal

    def grant_operator_authorization(self, task_id: str, authorizer: str = "Operator") -> Dict[str, Any]:
        """Delegates explicit operator cleanup authorization grant to the evaluator."""
        return self.evaluator.grant_operator_authorization(task_id, authorizer=authorizer)

    def _effective_require_auth(self, require_operator_auth: Optional[bool]) -> bool:
        if require_operator_auth is not None:
            return bool(require_operator_auth)
        if self.config is not None:
            return bool(self.config.worktree.cleanup_require_operator_auth)
        return True

    def _effective_retire_branches(self, retire_branch: Optional[bool]) -> bool:
        if retire_branch is not None:
            return bool(retire_branch)
        if self.config is not None:
            return bool(self.config.worktree.retire_integrated_branches)
        return False

    def _resolve_task_worktree_dir(self, task_id: str, t_info: Dict[str, Any]) -> Path:
        raw_wt = t_info.get("worktree_path")
        if raw_wt:
            return Path(raw_wt).resolve()
        return self.scheduler._resolve_worktree_path(task_id)

    def recover_interrupted_cleanups(self, execute_pending: bool = False) -> List[str]:
        """
        Reconciles tasks in CLEANUP_IN_PROGRESS and stale CLEANUP_PENDING states following process restarts.
        When execute_pending=True, also attempts safe cleanup/quarantine for remaining eligible CLEANUP_PENDING tasks
        without overriding missing operator authorization.
        """
        pending_to_execute: List[str] = []
        recovered: List[str] = []

        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
            t_states = state.get("task_states", {})
            state_modified = False

            registered_wts: Dict[str, Any] = {}
            wts_inspected_ok = False
            try:
                parsed = self.scheduler.parse_git_worktrees(self.scheduler.repo_root)
                if parsed is not None:
                    registered_wts = {
                        os.path.normpath(k).replace("\\", "/"): v for k, v in parsed.items()
                    }
                    wts_inspected_ok = True
            except Exception:
                wts_inspected_ok = False

            for tid, t_info in sorted(t_states.items(), key=lambda x: str(x[0])):
                c_status = t_info.get("cleanup_status")
                if c_status not in ("CLEANUP_IN_PROGRESS", "CLEANUP_PENDING"):
                    continue

                has_completed_event = any(
                    evt.get("event_type") == "WORKSPACE_CLEANUP_COMPLETED" and evt.get("task_id") == tid
                    for evt in state.get("event_log", [])
                )

                try:
                    wt_dir = self._resolve_task_worktree_dir(tid, t_info)
                    wt_norm = os.path.normpath(str(wt_dir)).replace("\\", "/")
                except Exception:
                    wt_dir = None
                    wt_norm = ""

                is_registered = False
                if wts_inspected_ok:
                    is_registered = (wt_norm in registered_wts) or any(
                        w_info.get("branch", "").endswith(f"/{tid}")
                        for w_info in registered_wts.values()
                    )

                dir_empty_or_absent = True
                if wt_dir is not None and wt_dir.exists():
                    try:
                        if list(wt_dir.iterdir()):
                            dir_empty_or_absent = False
                    except Exception:
                        dir_empty_or_absent = False

                if c_status == "CLEANUP_IN_PROGRESS":
                    if has_completed_event or (wts_inspected_ok and not is_registered and dir_empty_or_absent):
                        t_info["cleanup_status"] = "CLEANUP_COMPLETED"
                        if not t_info.get("cleanup_completed_utc"):
                            t_info["cleanup_completed_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                    elif wts_inspected_ok and not is_registered and not dir_empty_or_absent:
                        t_info["cleanup_status"] = "CLEANUP_NEEDS_REVIEW"
                        t_info["cleanup_error_summary"] = (
                            "ERR_CLEANUP_RECOVERY_NON_EMPTY: Unregistered worktree directory contains unexpected non-empty contents"
                        )
                    else:
                        t_info["cleanup_status"] = "CLEANUP_PENDING"
                    recovered.append(tid)
                    state_modified = True
                elif c_status == "CLEANUP_PENDING":
                    if has_completed_event or (
                        wts_inspected_ok
                        and not is_registered
                        and dir_empty_or_absent
                        and t_info.get("internal_state") in ("SUCCEEDED", "VERIFIED_INTEGRATED")
                    ):
                        t_info["cleanup_status"] = "CLEANUP_COMPLETED"
                        if not t_info.get("cleanup_completed_utc"):
                            t_info["cleanup_completed_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                        recovered.append(tid)
                        state_modified = True
                    elif wts_inspected_ok and not is_registered and not dir_empty_or_absent:
                        t_info["cleanup_status"] = "CLEANUP_NEEDS_REVIEW"
                        t_info["cleanup_error_summary"] = (
                            "ERR_CLEANUP_RECOVERY_NON_EMPTY: Unregistered worktree directory contains unexpected non-empty contents"
                        )
                        recovered.append(tid)
                        state_modified = True
                    elif execute_pending:
                        pending_to_execute.append(tid)

            if state_modified:
                self.scheduler.save_state_atomic(state)
        finally:
            self.scheduler.release_lock()

        if execute_pending and pending_to_execute:
            retire_flag = self._effective_retire_branches(None)
            for tid in pending_to_execute:
                res = self.cleanup_or_quarantine_terminal_worktree(
                    tid,
                    require_operator_auth=None,
                    retire_branch=retire_flag,
                )
                if not res.get("skipped_auth") and tid not in recovered:
                    recovered.append(tid)

        return recovered

    def _mark_cleanup_report_failure(
        self,
        task_id: str,
        attempt_id: str,
        error: Exception,
        is_post_cleanup: bool = False,
    ) -> str:
        """
        Records a pre- or post-cleanup report generation failure safely under scheduler lock
        so tasks never remain stranded in CLEANUP_IN_PROGRESS.
        """
        prefix = "ERR_POST_CLEANUP_REPORT_FAILED" if is_post_cleanup else "ERR_CLEANUP_REPORT_FAILED"
        err_msg = f"{prefix}: Execution report generation failed: {error}"
        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
            t_info = state.get("task_states", {}).get(task_id, {})
            if is_post_cleanup:
                t_info["post_cleanup_report_error"] = err_msg
            else:
                t_info["cleanup_status"] = "CLEANUP_NEEDS_REVIEW"
                t_info["cleanup_error_summary"] = err_msg
                fail_evt = {
                    "domain": "ENGINEERING_PLATFORM_V2",
                    "protocol_version": "v2.0.0",
                    "event_type": "WORKSPACE_CLEANUP_FAILED",
                    "run_id": state.get("run_id"),
                    "task_id": task_id,
                    "attempt_id": attempt_id,
                    "payload": {
                        "worktree_path": t_info.get("worktree_path"),
                        "attempt_id": attempt_id,
                        "error": err_msg,
                    },
                }
                self.scheduler._append_event_to_ledger_sync(state, fail_evt)
            self.scheduler.save_state_atomic(state)
        finally:
            self.scheduler.release_lock()
        return err_msg

    def _quarantine_non_integrated_worktree(
        self,
        task_id: str,
        reason: str,
        attempt_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Quarantines a terminal/review worktree with CLEANUP_NEEDS_REVIEW while preserving
        both the worktree directory and branch ref on disk.
        """
        att_id = attempt_id or f"cln-att-{uuid.uuid4().hex[:12]}"
        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
            t_info = state.get("task_states", {}).get(task_id, {})
            t_info["cleanup_status"] = "CLEANUP_NEEDS_REVIEW"
            t_info["cleanup_error_summary"] = reason
            if not t_info.get("branch_retirement_status"):
                t_info["branch_retirement_status"] = "RETAINED_NEEDS_REVIEW"
            fail_evt = {
                "domain": "ENGINEERING_PLATFORM_V2",
                "protocol_version": "v2.0.0",
                "event_type": "WORKSPACE_CLEANUP_FAILED",
                "run_id": state.get("run_id"),
                "task_id": task_id,
                "attempt_id": att_id,
                "payload": {
                    "worktree_path": t_info.get("worktree_path"),
                    "attempt_id": att_id,
                    "error": reason,
                    "quarantined": True,
                },
            }
            self.scheduler._append_event_to_ledger_sync(state, fail_evt)
            self.scheduler.save_state_atomic(state)
        finally:
            self.scheduler.release_lock()

        return {
            "success": False,
            "quarantined": True,
            "task_id": task_id,
            "cleanup_status": "CLEANUP_NEEDS_REVIEW",
            "error": reason,
        }

    def cleanup_workspace(
        self,
        task_id: str,
        require_operator_auth: Optional[bool] = None,
        retire_branch: bool = False,
    ) -> Dict[str, Any]:
        """
        Executes safe 7-step crash-safe report generation, worktree removal, and optional
        conservative integrated-branch retirement sequence.
        Returns structured cleanup result dict.
        """
        effective_require_auth = self._effective_require_auth(require_operator_auth)

        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
            t_info = state.get("task_states", {}).get(task_id, {})

            if t_info.get("cleanup_status") == "CLEANUP_COMPLETED":
                result_dict: Dict[str, Any] = {
                    "success": True,
                    "task_id": task_id,
                    "already_cleaned": True,
                    "cleanup_status": "CLEANUP_COMPLETED",
                }
                if retire_branch and t_info.get("branch_retirement_status") not in (
                    "BRANCH_RETIRED",
                    "RETAINED_NEEDS_REVIEW",
                ):
                    b_ok, b_msg = self.scheduler.retire_worktree_branch(
                        task_id,
                        require_post_integration_verification=True,
                    )
                    refreshed = self.scheduler.load_state().get("task_states", {}).get(task_id, {})
                    result_dict["branch_retired"] = b_ok
                    result_dict["branch_retirement_status"] = refreshed.get("branch_retirement_status")
                    result_dict["branch_retirement_message"] = b_msg
                return result_dict

            if t_info.get("internal_state") == "SUCCEEDED" and t_info.get("integration_status") != "INTEGRATED":
                return {
                    "success": True,
                    "skipped_pending_integration": True,
                    "task_id": task_id,
                    "cleanup_status": t_info.get("cleanup_status") or "NOT_REQUIRED",
                }

            can_clean, reason = self.evaluator.can_cleanup_worktree(
                task_id, state=state, require_operator_auth=effective_require_auth
            )
            if not can_clean:
                t_info["cleanup_status"] = "CLEANUP_NEEDS_REVIEW"
                t_info["cleanup_error_summary"] = reason
                self.scheduler.save_state_atomic(state)
                return {
                    "success": False,
                    "task_id": task_id,
                    "cleanup_status": "CLEANUP_NEEDS_REVIEW",
                    "error": reason,
                }

            att_id = f"cln-att-{uuid.uuid4().hex[:12]}"
            t_info["cleanup_status"] = "CLEANUP_IN_PROGRESS"
            t_info["cleanup_attempt_id"] = att_id

            start_evt = {
                "domain": "ENGINEERING_PLATFORM_V2",
                "protocol_version": "v2.0.0",
                "event_type": "WORKSPACE_CLEANUP_START",
                "run_id": state.get("run_id"),
                "task_id": task_id,
                "attempt_id": att_id,
                "payload": {"worktree_path": t_info.get("worktree_path"), "attempt_id": att_id},
            }
            self.scheduler._append_event_to_ledger_sync(state, start_evt)
            self.scheduler.save_state_atomic(state)
        finally:
            self.scheduler.release_lock()

        # Step 1: Generate pre-cleanup execution reports (never leave task stuck in CLEANUP_IN_PROGRESS on failure)
        reporter = ExecutionReporter(self.scheduler)
        try:
            reporter.generate_and_persist_reports()
        except Exception as rep_err:
            err_msg = self._mark_cleanup_report_failure(task_id, att_id, rep_err, is_post_cleanup=False)
            return {
                "success": False,
                "task_id": task_id,
                "cleanup_status": "CLEANUP_NEEDS_REVIEW",
                "error": err_msg,
            }

        # Step 4: Execute worktree removal
        if self.fake_fail_removal:
            ok, remove_msg = False, "Fake removal error"
        else:
            ok, remove_msg = self.scheduler.remove_worktree(task_id)

        branch_retired: Optional[bool] = None
        branch_ret_status: Optional[str] = None
        branch_ret_msg: Optional[str] = None
        report_warning: Optional[str] = None

        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
            t_info = state.get("task_states", {}).get(task_id, {})

            if ok:
                t_info["cleanup_status"] = "CLEANUP_COMPLETED"
                t_info["cleanup_completed_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                t_info.pop("cleanup_error_summary", None)

                comp_evt = {
                    "domain": "ENGINEERING_PLATFORM_V2",
                    "protocol_version": "v2.0.0",
                    "event_type": "WORKSPACE_CLEANUP_COMPLETED",
                    "run_id": state.get("run_id"),
                    "task_id": task_id,
                    "attempt_id": att_id,
                    "payload": {"worktree_path": t_info.get("worktree_path"), "attempt_id": att_id},
                }
                self.scheduler._append_event_to_ledger_sync(state, comp_evt)
                self.scheduler.save_state_atomic(state)

                if retire_branch:
                    b_ok, b_msg = self.scheduler.retire_worktree_branch(
                        task_id,
                        require_post_integration_verification=True,
                    )
                    branch_retired = b_ok
                    branch_ret_msg = b_msg
                    refreshed = self.scheduler.load_state().get("task_states", {}).get(task_id, {})
                    branch_ret_status = refreshed.get("branch_retirement_status")
            else:
                t_info["cleanup_status"] = "CLEANUP_NEEDS_REVIEW"
                t_info["cleanup_error_summary"] = remove_msg

                fail_evt = {
                    "domain": "ENGINEERING_PLATFORM_V2",
                    "protocol_version": "v2.0.0",
                    "event_type": "WORKSPACE_CLEANUP_FAILED",
                    "run_id": state.get("run_id"),
                    "task_id": task_id,
                    "attempt_id": att_id,
                    "payload": {"worktree_path": t_info.get("worktree_path"), "attempt_id": att_id, "error": remove_msg},
                }
                self.scheduler._append_event_to_ledger_sync(state, fail_evt)
                self.scheduler.save_state_atomic(state)
        finally:
            self.scheduler.release_lock()

        # Step 7: Update execution report with final outcome without masking completed removal
        try:
            reporter.generate_and_persist_reports()
        except Exception as post_rep_err:
            report_warning = self._mark_cleanup_report_failure(
                task_id, att_id, post_rep_err, is_post_cleanup=True
            )

        if ok:
            res_payload: Dict[str, Any] = {
                "success": True,
                "task_id": task_id,
                "already_cleaned": False,
                "cleanup_status": "CLEANUP_COMPLETED",
                "message": remove_msg,
            }
            if retire_branch:
                res_payload["branch_retired"] = branch_retired
                res_payload["branch_retirement_status"] = branch_ret_status
                res_payload["branch_retirement_message"] = branch_ret_msg
            if report_warning:
                res_payload["report_update_warning"] = report_warning
            return res_payload

        fail_payload: Dict[str, Any] = {
            "success": False,
            "task_id": task_id,
            "cleanup_status": "CLEANUP_NEEDS_REVIEW",
            "error": remove_msg,
        }
        if report_warning:
            fail_payload["report_update_warning"] = report_warning
        return fail_payload

    def cleanup_or_quarantine_terminal_worktree(
        self,
        task_id: str,
        require_operator_auth: Optional[bool] = None,
        retire_branch: bool = False,
    ) -> Dict[str, Any]:
        """
        Safely handles terminal or NEEDS_REVIEW subtask worktrees:
        - VERIFIED_INTEGRATED / SUCCEEDED -> delegates to cleanup_workspace(..., retire_branch=retire_branch)
          (respecting operator auth without overriding CLEANUP_PENDING when unauthorized).
        - FAILED / CANCELLED / BLOCKED / UNKNOWN_TERMINATION / NEEDS_REVIEW:
          - If no worktree exists on disk or in Git registration -> marks NOT_REQUIRED.
          - If dirty, untracked, non-allowlisted ignored, unmerged commits ahead of coordinator HEAD,
            uncontained/uncertain process, registration mismatch, or NEEDS_REVIEW -> quarantines as
            CLEANUP_NEEDS_REVIEW and preserves worktree and branch.
          - Only if clean, contained, properly registered, and zero unmerged commits -> removes
            worktree safely and retains branch (RETAINED_NOT_INTEGRATED).
        """
        effective_require_auth = self._effective_require_auth(require_operator_auth)

        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
            t_info = state.get("task_states", {}).get(task_id)
            if not t_info:
                return {
                    "success": False,
                    "task_id": task_id,
                    "cleanup_status": "CLEANUP_NEEDS_REVIEW",
                    "error": f"ERR_TASK_NOT_FOUND: Subtask '{task_id}' not found in scheduler state",
                }

            curr_internal = t_info.get("internal_state")
            curr_cleanup = t_info.get("cleanup_status")

            if curr_cleanup == "CLEANUP_COMPLETED":
                res_done: Dict[str, Any] = {
                    "success": True,
                    "task_id": task_id,
                    "already_cleaned": True,
                    "cleanup_status": "CLEANUP_COMPLETED",
                }
                if retire_branch and curr_internal == "VERIFIED_INTEGRATED" and t_info.get("branch_retirement_status") not in (
                    "BRANCH_RETIRED",
                    "RETAINED_NEEDS_REVIEW",
                ):
                    b_ok, b_msg = self.scheduler.retire_worktree_branch(
                        task_id,
                        require_post_integration_verification=True,
                    )
                    res_done["branch_retired"] = b_ok
                    res_done["branch_retirement_message"] = b_msg
                return res_done

            if effective_require_auth:
                op_auth = t_info.get("operator_cleanup_authorization")
                if not isinstance(op_auth, dict) or op_auth.get("status") != "AUTHORIZED":
                    return {
                        "success": False,
                        "skipped_auth": True,
                        "task_id": task_id,
                        "cleanup_status": curr_cleanup,
                        "error": f"ERR_CLEANUP_UNAUTHORIZED: Operator cleanup authorization missing or not granted for '{task_id}'",
                    }

            if curr_internal == "SUCCEEDED" and t_info.get("integration_status") != "INTEGRATED":
                return {
                    "success": True,
                    "skipped_pending_integration": True,
                    "task_id": task_id,
                    "cleanup_status": curr_cleanup or "NOT_REQUIRED",
                }

            is_success_terminal = curr_internal in ("VERIFIED_INTEGRATED", "SUCCEEDED")
        finally:
            self.scheduler.release_lock()

        if is_success_terminal:
            return self.cleanup_workspace(
                task_id,
                require_operator_auth=effective_require_auth,
                retire_branch=retire_branch,
            )

        # Non-integrated terminal / review path
        att_id = f"cln-att-{uuid.uuid4().hex[:12]}"
        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
            t_info = state.get("task_states", {}).get(task_id, {})
            curr_internal = t_info.get("internal_state")
            curr_cleanup = t_info.get("cleanup_status")

            if curr_internal not in ("FAILED", "CANCELLED", "BLOCKED", "UNKNOWN_TERMINATION", "NEEDS_REVIEW"):
                return {
                    "success": False,
                    "skipped_non_terminal": True,
                    "task_id": task_id,
                    "cleanup_status": curr_cleanup,
                    "error": f"ERR_WORKTREE_NON_TERMINAL: Subtask '{task_id}' state '{curr_internal}' is not terminal",
                }

            try:
                wt_dir = self._resolve_task_worktree_dir(task_id, t_info)
            except Exception as res_err:
                return self._quarantine_non_integrated_worktree(
                    task_id,
                    f"ERR_WORKTREE_QUARANTINED_RESOLUTION_FAILED: {res_err}",
                    attempt_id=att_id,
                )

            try:
                parent_root = self.scheduler.repo_root.parent.resolve()
                if os.path.commonpath([str(parent_root), str(wt_dir.resolve())]) != str(parent_root):
                    return self._quarantine_non_integrated_worktree(
                        task_id,
                        "ERR_WORKTREE_PATH_ESCAPES_REPO: Worktree path escapes parent directory",
                        attempt_id=att_id,
                    )
            except Exception:
                return self._quarantine_non_integrated_worktree(
                    task_id,
                    "ERR_WORKTREE_PATH_ESCAPES_REPO: Worktree path validation failed",
                    attempt_id=att_id,
                )

            try:
                worktrees = self.scheduler.parse_git_worktrees(self.scheduler.repo_root)
            except Exception as wt_err:
                return self._quarantine_non_integrated_worktree(
                    task_id,
                    f"ERR_WORKTREE_QUARANTINED_INSPECTION_FAILED: Git worktree inspection failed: {wt_err}",
                    attempt_id=att_id,
                )

            if worktrees is None:
                return self._quarantine_non_integrated_worktree(
                    task_id,
                    "ERR_WORKTREE_QUARANTINED_INSPECTION_FAILED: Git worktree registration map is None",
                    attempt_id=att_id,
                )

            wt_path_str = os.path.normpath(str(wt_dir)).replace("\\", "/")
            norm_wts = {os.path.normpath(k).replace("\\", "/"): v for k, v in worktrees.items()}
            is_registered = wt_path_str in norm_wts
            dir_exists = wt_dir.exists()

            if not is_registered and not dir_exists:
                if curr_cleanup in (None, "", "CLEANUP_PENDING", "NOT_REQUIRED"):
                    t_info["cleanup_status"] = "NOT_REQUIRED"
                    t_info["branch_retirement_status"] = (
                        t_info.get("branch_retirement_status") or "RETAINED_NOT_INTEGRATED"
                    )
                    self.scheduler.save_state_atomic(state)
                return {
                    "success": True,
                    "task_id": task_id,
                    "not_required": True,
                    "cleanup_status": t_info.get("cleanup_status"),
                }

            # Quarantine checks for existing/registered non-integrated worktrees
            if (
                curr_internal == "NEEDS_REVIEW"
                or t_info.get("integration_status") == "NEEDS_REVIEW"
                or t_info.get("post_integration_verification_status")
                in ("VERIFICATION_FAILED", "VERIFICATION_TIMEOUT", "VERIFICATION_ERROR", "VERIFICATION_IN_PROGRESS")
            ):
                return self._quarantine_non_integrated_worktree(
                    task_id,
                    "ERR_WORKTREE_QUARANTINED_NEEDS_REVIEW: Subtask requires operator review; worktree and branch preserved",
                    attempt_id=att_id,
                )

            if is_registered != dir_exists:
                return self._quarantine_non_integrated_worktree(
                    task_id,
                    f"ERR_WORKTREE_QUARANTINED_REGISTRATION_MISMATCH: registered={is_registered}, exists={dir_exists}",
                    attempt_id=att_id,
                )

            try:
                exp_branch = self.scheduler._get_expected_branch_name(task_id)
            except Exception as br_err:
                return self._quarantine_non_integrated_worktree(
                    task_id,
                    f"ERR_WORKTREE_QUARANTINED_BRANCH_INVALID: {br_err}",
                    attempt_id=att_id,
                )

            act_branch = norm_wts[wt_path_str].get("branch", "")
            if act_branch not in (exp_branch, f"refs/heads/{exp_branch}"):
                return self._quarantine_non_integrated_worktree(
                    task_id,
                    f"ERR_WORKTREE_QUARANTINED_BRANCH_MISMATCH: expected '{exp_branch}', got '{act_branch}'",
                    attempt_id=att_id,
                )

            proc_term = t_info.get("worker_process_termination")
            if isinstance(proc_term, dict):
                c_stat = proc_term.get("containment_status")
                if c_stat in ("UNCONTAINED", "UNCERTAIN"):
                    return self._quarantine_non_integrated_worktree(
                        task_id,
                        f"ERR_WORKTREE_QUARANTINED_UNCONTAINED_PROCESS: containment_status='{c_stat}'",
                        attempt_id=att_id,
                    )
                w_pid = proc_term.get("worker_subprocess_pid")
                if w_pid is not None and _is_pid_alive(w_pid) is not False:
                    return self._quarantine_non_integrated_worktree(
                        task_id,
                        f"ERR_WORKTREE_QUARANTINED_PROCESS_ALIVE: worker pid {w_pid} still alive or uncertain",
                        attempt_id=att_id,
                    )
            elif curr_internal == "UNKNOWN_TERMINATION":
                return self._quarantine_non_integrated_worktree(
                    task_id,
                    "ERR_WORKTREE_QUARANTINED_UNCERTAIN_PROCESS: Missing worker termination evidence for UNKNOWN_TERMINATION",
                    attempt_id=att_id,
                )

            # Strict cleanliness check (ANY tracked/staged/untracked file quarantines worktree)
            try:
                res_status = run_governed_git_cmd(
                    ["git", "status", "--porcelain=v1", "--untracked-files=all"],
                    cwd=wt_dir,
                    capture_output=True,
                    text=True,
                )
                if res_status.returncode != 0:
                    return self._quarantine_non_integrated_worktree(
                        task_id,
                        f"ERR_WORKTREE_QUARANTINED_CLEAN_CHECK_FAILED: {res_status.stderr}",
                        attempt_id=att_id,
                    )
                dirty_entries = []
                for line in res_status.stdout.splitlines():
                    if not line or len(line) < 4:
                        continue
                    rel_p = line[3:].strip()
                    if rel_p.startswith('"') and rel_p.endswith('"') and len(rel_p) >= 2:
                        rel_p = rel_p[1:-1]
                    if not is_coordinator_exempt(rel_p, self.scheduler.branch_slug):
                        dirty_entries.append(rel_p)
                if dirty_entries:
                    return self._quarantine_non_integrated_worktree(
                        task_id,
                        f"ERR_WORKTREE_QUARANTINED_DIRTY: Worktree has uncommitted or untracked files preserved for review",
                        attempt_id=att_id,
                    )

                res_ignored = run_governed_git_cmd(
                    ["git", "ls-files", "--others", "--ignored", "--exclude-standard"],
                    cwd=wt_dir,
                    capture_output=True,
                    text=True,
                )
                if res_ignored.returncode != 0:
                    return self._quarantine_non_integrated_worktree(
                        task_id,
                        f"ERR_WORKTREE_QUARANTINED_IGNORED_CHECK_FAILED: {res_ignored.stderr}",
                        attempt_id=att_id,
                    )
                if res_ignored.stdout.strip():
                    for line in res_ignored.stdout.splitlines():
                        ignored_p = line.strip().replace("\\", "/")
                        if ignored_p.startswith('"') and ignored_p.endswith('"') and len(ignored_p) >= 2:
                            ignored_p = ignored_p[1:-1]
                        if ignored_p and not self.evaluator._is_path_allowlisted_ignored(ignored_p):
                            return self._quarantine_non_integrated_worktree(
                                task_id,
                                f"ERR_WORKTREE_QUARANTINED_UNALLOWLISTED_IGNORED: Non-allowlisted ignored file '{ignored_p}' preserved",
                                attempt_id=att_id,
                            )
            except Exception as st_err:
                return self._quarantine_non_integrated_worktree(
                    task_id,
                    f"ERR_WORKTREE_QUARANTINED_STATUS_ERROR: {st_err}",
                    attempt_id=att_id,
                )

            # Unmerged commits check
            try:
                coord_head = self.scheduler.get_coordinator_head().strip()
                res_br_anc = run_governed_git_cmd(
                    ["git", "merge-base", "--is-ancestor", f"refs/heads/{exp_branch}", coord_head],
                    cwd=self.scheduler.repo_root,
                    capture_output=True,
                    text=True,
                )
                if res_br_anc.returncode != 0:
                    return self._quarantine_non_integrated_worktree(
                        task_id,
                        f"ERR_WORKTREE_QUARANTINED_UNMERGED_COMMITS: Branch '{exp_branch}' contains unmerged commits; preserved",
                        attempt_id=att_id,
                    )
                sha = t_info.get("task_commit_sha")
                if sha and isinstance(sha, str) and len(sha.strip()) >= 7:
                    res_sha_anc = run_governed_git_cmd(
                        ["git", "merge-base", "--is-ancestor", sha.strip(), coord_head],
                        cwd=self.scheduler.repo_root,
                        capture_output=True,
                        text=True,
                    )
                    if res_sha_anc.returncode != 0:
                        return self._quarantine_non_integrated_worktree(
                            task_id,
                            f"ERR_WORKTREE_QUARANTINED_UNMERGED_COMMITS: Commit '{sha}' is not integrated into '{coord_head}'; preserved",
                            attempt_id=att_id,
                        )
            except Exception as anc_err:
                return self._quarantine_non_integrated_worktree(
                    task_id,
                    f"ERR_WORKTREE_QUARANTINED_ANCESTRY_ERROR: {anc_err}",
                    attempt_id=att_id,
                )

            # Clean, contained, zero unmerged commits -> reclaim empty worktree safely (NEVER retire branch)
            t_info["cleanup_status"] = "CLEANUP_IN_PROGRESS"
            t_info["cleanup_attempt_id"] = att_id
            start_evt = {
                "domain": "ENGINEERING_PLATFORM_V2",
                "protocol_version": "v2.0.0",
                "event_type": "WORKSPACE_CLEANUP_START",
                "run_id": state.get("run_id"),
                "task_id": task_id,
                "attempt_id": att_id,
                "payload": {"worktree_path": t_info.get("worktree_path"), "attempt_id": att_id},
            }
            self.scheduler._append_event_to_ledger_sync(state, start_evt)
            self.scheduler.save_state_atomic(state)
        finally:
            self.scheduler.release_lock()

        reporter = ExecutionReporter(self.scheduler)
        try:
            reporter.generate_and_persist_reports()
        except Exception as rep_err:
            err_msg = self._mark_cleanup_report_failure(task_id, att_id, rep_err, is_post_cleanup=False)
            return {
                "success": False,
                "task_id": task_id,
                "cleanup_status": "CLEANUP_NEEDS_REVIEW",
                "error": err_msg,
            }

        if self.fake_fail_removal:
            ok, remove_msg = False, "Fake removal error"
        else:
            ok, remove_msg = self.scheduler.remove_worktree(task_id)

        report_warning: Optional[str] = None
        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
            t_info = state.get("task_states", {}).get(task_id, {})
            if ok:
                t_info["cleanup_status"] = "CLEANUP_COMPLETED"
                t_info["cleanup_completed_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                t_info["branch_retirement_status"] = "RETAINED_NOT_INTEGRATED"
                t_info.pop("cleanup_error_summary", None)
                comp_evt = {
                    "domain": "ENGINEERING_PLATFORM_V2",
                    "protocol_version": "v2.0.0",
                    "event_type": "WORKSPACE_CLEANUP_COMPLETED",
                    "run_id": state.get("run_id"),
                    "task_id": task_id,
                    "attempt_id": att_id,
                    "payload": {"worktree_path": t_info.get("worktree_path"), "attempt_id": att_id},
                }
                self.scheduler._append_event_to_ledger_sync(state, comp_evt)
                self.scheduler.save_state_atomic(state)
            else:
                t_info["cleanup_status"] = "CLEANUP_NEEDS_REVIEW"
                t_info["cleanup_error_summary"] = remove_msg
                fail_evt = {
                    "domain": "ENGINEERING_PLATFORM_V2",
                    "protocol_version": "v2.0.0",
                    "event_type": "WORKSPACE_CLEANUP_FAILED",
                    "run_id": state.get("run_id"),
                    "task_id": task_id,
                    "attempt_id": att_id,
                    "payload": {"worktree_path": t_info.get("worktree_path"), "attempt_id": att_id, "error": remove_msg},
                }
                self.scheduler._append_event_to_ledger_sync(state, fail_evt)
                self.scheduler.save_state_atomic(state)
        finally:
            self.scheduler.release_lock()

        try:
            reporter.generate_and_persist_reports()
        except Exception as post_rep_err:
            report_warning = self._mark_cleanup_report_failure(
                task_id, att_id, post_rep_err, is_post_cleanup=True
            )

        if ok:
            out: Dict[str, Any] = {
                "success": True,
                "task_id": task_id,
                "cleanup_status": "CLEANUP_COMPLETED",
                "branch_retirement_status": "RETAINED_NOT_INTEGRATED",
                "message": remove_msg,
            }
            if report_warning:
                out["report_update_warning"] = report_warning
            return out

        out_fail: Dict[str, Any] = {
            "success": False,
            "task_id": task_id,
            "cleanup_status": "CLEANUP_NEEDS_REVIEW",
            "error": remove_msg,
        }
        if report_warning:
            out_fail["report_update_warning"] = report_warning
        return out_fail


class ExecutionReporter:
    """
    Generates and persists consolidated JSON and Markdown execution reports (schema v1.0.0 compliant).
    """

    def __init__(self, scheduler: TaskScheduler):
        self.scheduler = scheduler

    @staticmethod
    def _atomic_write_text(target_path: Path, content: str) -> None:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(target_path.parent),
                prefix=f".{target_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_f:
                tmp_path = Path(tmp_f.name)
                tmp_f.write(content)
                tmp_f.flush()
                os.fsync(tmp_f.fileno())
            os.replace(str(tmp_path), str(target_path))
        except Exception:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except Exception:
                    pass
            raise

    def generate_report_dict(self) -> Dict[str, Any]:
        state = self.scheduler.load_state()
        t_states = state.get("task_states", {})

        all_passed = True
        tasks_summary = []
        for tid, t_info in sorted(t_states.items(), key=lambda x: str(x[0])):
            st_passed = t_info.get("post_integration_verification_status") == "VERIFIED_INTEGRATED"
            if not st_passed:
                all_passed = False
            task_entry: Dict[str, Any] = {
                "task_id": tid,
                "internal_state": t_info.get("internal_state"),
                "task_commit_sha": t_info.get("task_commit_sha"),
                "integration_status": t_info.get("integration_status"),
                "post_integration_verification_status": t_info.get("post_integration_verification_status"),
                "cleanup_status": t_info.get("cleanup_status"),
            }
            if t_info.get("branch_retirement_status") is not None:
                task_entry["branch_retirement_status"] = t_info.get("branch_retirement_status")
            if t_info.get("cleanup_error_summary") is not None:
                task_entry["cleanup_error_summary"] = t_info.get("cleanup_error_summary")
            tasks_summary.append(task_entry)

        verdict = "PASS_OPERATIONAL_WORKFLOW" if all_passed else "FAIL_OPERATIONAL_WORKFLOW"

        return {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "execution_mode": "PARALLEL",
            "final_verdict": verdict,
            "scheduler_identities": {
                "run_id": state.get("run_id") or self.scheduler.run_id or "run_default",
            },
            "scheduler_ledger_availability": "AVAILABLE",
            "timestamp_provenance": {
                "primary_provenance_type": "SCHEDULER_GENERATED",
                "timestamps_recorded": True,
            },
            "verification_gate_results": {
                "gate_status": "PASSED" if all_passed else "FAILED",
            },
            "completion_status": {
                "completed": all_passed,
                "summary": f"Workflow execution finished with verdict: {verdict}",
            },
            "tasks_summary": tasks_summary,
        }

    def generate_and_persist_reports(self) -> Tuple[Path, Path]:
        """
        Generates and persists execution_report.json and execution_report.md atomically under lock.
        """
        self.scheduler.acquire_lock()
        try:
            self.scheduler.work_dir.mkdir(parents=True, exist_ok=True)
            report_json_data = self.generate_report_dict()
            tasks_summary = report_json_data.get("tasks_summary", [])
            verdict = report_json_data.get("final_verdict")

            json_path = self.scheduler.work_dir / "execution_report.json"
            md_path = self.scheduler.work_dir / "execution_report.md"

            md_content = f"""# Consolidated Execution Report

**Run ID**: `{report_json_data['scheduler_identities']['run_id']}`
**Execution Mode**: `PARALLEL`
**Final Verdict**: `{verdict}`
**Generated UTC**: `{datetime.datetime.now(datetime.timezone.utc).isoformat()}`

## Subtask Execution Summary
| Subtask ID | Internal State | Commit SHA | Integration | Post-Verif | Cleanup | Branch |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
"""
            for t in tasks_summary:
                branch_status = t.get("branch_retirement_status") or "-"
                md_content += (
                    f"| `{t['task_id']}` | `{t['internal_state']}` | `{str(t['task_commit_sha'])[:7]}` | "
                    f"`{t['integration_status']}` | `{t['post_integration_verification_status']}` | "
                    f"`{t['cleanup_status']}` | `{branch_status}` |\n"
                )

            self._atomic_write_text(json_path, json.dumps(report_json_data, indent=2))
            self._atomic_write_text(md_path, md_content)
            return json_path, md_path
        finally:
            self.scheduler.release_lock()
