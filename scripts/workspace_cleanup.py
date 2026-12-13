# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Engineering Platform v2.0 — Phase 4 Workspace Cleanup, Worktree Removal, & Execution Reporting Layer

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
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from scripts.project_contract import (
    ProjectConfig,
    is_allowlisted_cleanup_path,
    load_project_config,
)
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
            t_info = state.get("task_states", {}).get(task_id, {})
            auth_rec = {
                "status": "AUTHORIZED",
                "authorizer": authorizer,
                "authorized_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "authorization_nonce": uuid.uuid4().hex,
            }
            t_info["operator_cleanup_authorization"] = auth_rec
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
        if effective_require_auth and p_ver_st != "VERIFIED_INTEGRATED":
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
                status_lines = [line.strip() for line in res_status.stdout.splitlines() if line.strip()]
                unpreserved = []
                for sline in status_lines:
                    parts = sline.split(maxsplit=1)
                    if len(parts) == 2:
                        rel_p = parts[1].strip().replace("\\", "/")
                        if rel_p == ".gitignore":
                            continue
                        main_p = (self.scheduler.repo_root / rel_p).resolve()
                        if not main_p.exists():
                            unpreserved.append(rel_p)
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


class WorkspaceCleaner:
    """
    Executes safe worktree removal and manages explicit cleanup_status lifecycle.
    """

    def __init__(
        self,
        scheduler: TaskScheduler,
        fake_fail_removal: bool = False,
        config: Optional[ProjectConfig] = None,
    ):
        self.scheduler = scheduler
        self.evaluator = WorkspaceCleanupEvaluator(scheduler, config=config)
        self.fake_fail_removal = fake_fail_removal

    def recover_interrupted_cleanups(self) -> List[str]:
        """
        Reconciles tasks in CLEANUP_IN_PROGRESS state following process restarts.
        """
        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
            t_states = state.get("task_states", {})
            recovered = []

            registered_wts = {}
            try:
                registered_wts = self.scheduler.parse_git_worktrees(self.scheduler.repo_root)
            except Exception:
                pass

            for tid, t_info in t_states.items():
                if t_info.get("cleanup_status") == "CLEANUP_IN_PROGRESS":
                    has_completed_event = any(
                        evt.get("event_type") == "WORKSPACE_CLEANUP_COMPLETED" and evt.get("task_id") == tid
                        for evt in state.get("event_log", [])
                    )

                    is_registered = any(w_info.get("branch", "").endswith(f"/{tid}") for w_info in registered_wts.values())
                    wt_dir = self.scheduler._resolve_worktree_path(tid)

                    dir_empty_or_absent = True
                    if wt_dir.exists():
                        try:
                            children = list(wt_dir.iterdir())
                            if children:
                                dir_empty_or_absent = False
                        except Exception:
                            dir_empty_or_absent = False

                    if has_completed_event or (not is_registered and dir_empty_or_absent):
                        t_info["cleanup_status"] = "CLEANUP_COMPLETED"
                    elif not is_registered and not dir_empty_or_absent:
                        t_info["cleanup_status"] = "CLEANUP_NEEDS_REVIEW"
                        t_info["cleanup_error_summary"] = "ERR_CLEANUP_RECOVERY_NON_EMPTY: Unregistered worktree directory contains unexpected non-empty contents"
                    else:
                        t_info["cleanup_status"] = "CLEANUP_PENDING"
                    recovered.append(tid)

            if recovered:
                self.scheduler.save_state_atomic(state)
            return recovered
        finally:
            self.scheduler.release_lock()

    def cleanup_workspace(self, task_id: str, require_operator_auth: Optional[bool] = None) -> Dict[str, Any]:
        """
        Executes safe 7-step crash-safe report generation and worktree removal sequence.
        Returns structured cleanup result dict.
        """
        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
            t_info = state.get("task_states", {}).get(task_id, {})

            if t_info.get("cleanup_status") == "CLEANUP_COMPLETED":
                return {
                    "success": True,
                    "task_id": task_id,
                    "already_cleaned": True,
                    "cleanup_status": "CLEANUP_COMPLETED",
                }

            can_clean, reason = self.evaluator.can_cleanup_worktree(
                task_id, state=state, require_operator_auth=require_operator_auth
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

        # Step 1: Generate pre-cleanup execution reports
        reporter = ExecutionReporter(self.scheduler)
        reporter.generate_and_persist_reports()

        # Step 4: Execute worktree removal
        if self.fake_fail_removal:
            ok, remove_msg = False, "Fake removal error"
        else:
            ok, remove_msg = self.scheduler.remove_worktree(task_id)

        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
            t_info = state.get("task_states", {}).get(task_id, {})

            if ok:
                t_info["cleanup_status"] = "CLEANUP_COMPLETED"
                t_info["cleanup_completed_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()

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

                # Step 7: Update execution report with final outcome
                reporter.generate_and_persist_reports()

                return {
                    "success": True,
                    "task_id": task_id,
                    "already_cleaned": False,
                    "cleanup_status": "CLEANUP_COMPLETED",
                    "message": remove_msg,
                }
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

                reporter.generate_and_persist_reports()

                return {
                    "success": False,
                    "task_id": task_id,
                    "cleanup_status": "CLEANUP_NEEDS_REVIEW",
                    "error": remove_msg,
                }
        finally:
            self.scheduler.release_lock()


class ExecutionReporter:
    """
    Generates and persists consolidated JSON and Markdown execution reports (schema v1.0.0 compliant).
    """

    def __init__(self, scheduler: TaskScheduler):
        self.scheduler = scheduler

    def generate_report_dict(self) -> Dict[str, Any]:
        state = self.scheduler.load_state()
        t_states = state.get("task_states", {})

        all_passed = True
        tasks_summary = []
        for tid, t_info in sorted(t_states.items(), key=lambda x: str(x[0])):
            st_passed = t_info.get("post_integration_verification_status") == "VERIFIED_INTEGRATED"
            if not st_passed:
                all_passed = False
            tasks_summary.append({
                "task_id": tid,
                "internal_state": t_info.get("internal_state"),
                "task_commit_sha": t_info.get("task_commit_sha"),
                "integration_status": t_info.get("integration_status"),
                "post_integration_verification_status": t_info.get("post_integration_verification_status"),
                "cleanup_status": t_info.get("cleanup_status"),
            })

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
        Generates and persists execution_report.json and execution_report.md into work_dir.
        """
        report_json_data = self.generate_report_dict()
        tasks_summary = report_json_data.get("tasks_summary", [])
        verdict = report_json_data.get("final_verdict")

        json_path = self.scheduler.work_dir / "execution_report.json"
        md_path = self.scheduler.work_dir / "execution_report.md"

        json_path.write_text(json.dumps(report_json_data, indent=2), encoding="utf-8")

        md_content = f"""# Consolidated Execution Report

**Run ID**: `{report_json_data['scheduler_identities']['run_id']}`
**Execution Mode**: `PARALLEL`
**Final Verdict**: `{verdict}`
**Generated UTC**: `{datetime.datetime.now(datetime.timezone.utc).isoformat()}`

## Subtask Execution Summary
| Subtask ID | Internal State | Commit SHA | Integration | Post-Verif | Cleanup |
| :--- | :--- | :--- | :--- | :--- | :--- |
"""
        for t in tasks_summary:
            md_content += f"| `{t['task_id']}` | `{t['internal_state']}` | `{str(t['task_commit_sha'])[:7]}` | `{t['integration_status']}` | `{t['post_integration_verification_status']}` | `{t['cleanup_status']}` |\n"

        md_path.write_text(md_content, encoding="utf-8")

        return json_path, md_path
