# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Engineering Platform v2.0 — Coordinator-Owned Integration & Post-Integration Verification Layer

Discovers committed worker subtasks (task_commit_status == 'COMMITTED'), validates delivery evidence
and Git commit ancestry, enforces DAG dependency readiness, and executes coordinator-owned merges (--no-ff)
while maintaining complete worker-coordinator isolation.

Executes coordinator-owned automated post-integration verification against the integrated
coordinator codebase state using configured commands from the Project Integration Contract
(`ai/project/config.json`), preserving Git merge truth (integration_status == 'INTEGRATED')
while enforcing coordinator_verified_head == current_head for downstream DAG dispatch readiness.
"""

import datetime
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple
import uuid

REPO_PKG_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_PKG_ROOT))

from scripts.project_contract import (
    ProjectConfig,
    ProjectContractError,
    VerificationCommand,
    load_project_config,
    resolve_verification_commands,
)
from scripts.schedule_task_dag import (
    TaskScheduler,
    compute_event_id,
    compute_payload_hash,
)
from scripts.subprocess_utils import get_safe_subprocess_env, run_governed_git_cmd, terminate_and_verify_process_tree

logger = logging.getLogger(__name__)


class PostIntegrationVerificationResult:
    """
    Structured container capturing post-integration verification results.
    """

    def __init__(
        self,
        task_id: str,
        status: str,
        verification_commands: List[str],
        exit_code: int,
        duration_seconds: float,
        stdout: str,
        stderr: str,
        executed_command: List[str],
        coordinator_head: str,
        verification_attempt_id: str,
        execution_timestamp_utc: Optional[str] = None,
        error_summary: Optional[str] = None,
    ):
        self.task_id = task_id
        self.status = status
        self.verification_commands = verification_commands
        self.exit_code = exit_code
        self.duration_seconds = duration_seconds
        self.stdout = stdout
        self.stderr = stderr
        self.executed_command = executed_command
        self.coordinator_head = coordinator_head
        self.verification_attempt_id = verification_attempt_id
        self.execution_timestamp_utc = (
            execution_timestamp_utc or datetime.datetime.now(datetime.timezone.utc).isoformat()
        )
        self.error_summary = error_summary

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "status": self.status,
            "verification_commands": self.verification_commands,
            "exit_code": self.exit_code,
            "duration_seconds": self.duration_seconds,
            "stdout": self.stdout[:2000] if self.stdout else "",
            "stderr": self.stderr[:2000] if self.stderr else "",
            "executed_command": self.executed_command,
            "coordinator_head": self.coordinator_head,
            "verification_attempt_id": self.verification_attempt_id,
            "execution_timestamp_utc": self.execution_timestamp_utc,
            "error_summary": self.error_summary,
        }


class CoordinatorVerifier:
    """
    Coordinator Post-Integration Verification Subprocess Runner.
    Resolves verification commands from `ai/project/config.json` via
    `resolve_verification_commands(config)` and executes them safely without shell=True.
    Fails closed when configuration or verification commands are missing or unconfigured.
    """

    def __init__(
        self,
        repo_root: Path,
        config: Optional[ProjectConfig] = None,
        command_names: Optional[List[str]] = None,
        timeout_seconds: Optional[int] = None,
        override_commands: Optional[List[List[str]]] = None,
    ):
        self.repo_root = Path(repo_root).resolve()
        self.config = config
        self.command_names = list(command_names) if command_names is not None else None
        self.timeout_seconds = timeout_seconds
        self.override_commands = (
            [list(cmd) for cmd in override_commands] if override_commands is not None else None
        )

    def _resolve_commands(
        self, requested_names: Optional[List[str]] = None
    ) -> List[VerificationCommand]:
        if self.override_commands is not None:
            if not self.override_commands:
                raise ProjectContractError(
                    "ERR_VERIFICATION_COMMANDS_MISSING",
                    "No post-integration verification commands configured (empty override_commands).",
                )
            resolved: List[VerificationCommand] = []
            for idx, argv in enumerate(self.override_commands):
                if not argv or any(not isinstance(tok, str) or not tok.strip() or "\x00" in tok for tok in argv):
                    raise ProjectContractError(
                        "ERR_VERIFICATION_COMMANDS_MISSING",
                        f"Verification override command at index {idx} must define non-empty argv tokens.",
                    )
                resolved.append(
                    VerificationCommand(
                        name=f"override_{idx + 1}",
                        command=tuple(argv),
                        timeout_seconds=self.timeout_seconds or 600,
                    )
                )
            return resolved

        cfg = self.config if self.config is not None else load_project_config(self.repo_root)
        names = requested_names if requested_names is not None else self.command_names
        return resolve_verification_commands(cfg, requested_names=names)

    def describe_commands(self, requested_names: Optional[List[str]] = None) -> List[str]:
        try:
            cmds = self._resolve_commands(requested_names=requested_names)
            return [f"{c.name}: {' '.join(c.command)}" for c in cmds]
        except ProjectContractError as err:
            return [f"UNCONFIGURED ({err.code})"]

    @staticmethod
    def _terminate_process_tree(proc: subprocess.Popen) -> None:
        """Terminates the timed-out verification process and any child processes it spawned."""
        terminate_and_verify_process_tree(proc)

    def run_verification(
        self,
        task_id: str,
        coordinator_head: str,
        command_names: Optional[List[str]] = None,
        attempt_id: Optional[str] = None,
    ) -> PostIntegrationVerificationResult:
        att_id = attempt_id or f"ver-att-{uuid.uuid4().hex[:12]}"

        try:
            commands = self._resolve_commands(requested_names=command_names)
        except ProjectContractError as err:
            return PostIntegrationVerificationResult(
                task_id=task_id,
                status="VERIFICATION_FAILED",
                verification_commands=[],
                exit_code=1,
                duration_seconds=0.0,
                stdout="",
                stderr=str(err),
                executed_command=[],
                coordinator_head=coordinator_head,
                verification_attempt_id=att_id,
                error_summary=str(err),
            )

        cmd_labels = [c.name for c in commands]
        start_time = time.time()
        combined_stdout: List[str] = []
        combined_stderr: List[str] = []
        last_executed_argv: List[str] = []

        for vcmd in commands:
            argv = list(vcmd.command)
            last_executed_argv = argv
            timeout = self.timeout_seconds if self.timeout_seconds is not None else vcmd.timeout_seconds

            if vcmd.working_dir:
                cwd = (self.repo_root / vcmd.working_dir).resolve()
                if os.path.commonpath([str(self.repo_root), str(cwd)]) != str(self.repo_root):
                    return PostIntegrationVerificationResult(
                        task_id=task_id,
                        status="VERIFICATION_ERROR",
                        verification_commands=cmd_labels,
                        exit_code=1,
                        duration_seconds=time.time() - start_time,
                        stdout="\n".join(combined_stdout),
                        stderr=f"ERR_UNSAFE_PATH_CONFIG: Verification working_dir '{vcmd.working_dir}' escapes repo root.",
                        executed_command=argv,
                        coordinator_head=coordinator_head,
                        verification_attempt_id=att_id,
                        error_summary=f"ERR_UNSAFE_PATH_CONFIG: Verification working_dir '{vcmd.working_dir}' escapes repo root.",
                    )
            else:
                cwd = self.repo_root

            safe_env = get_safe_subprocess_env()
            for var_name in vcmd.unset_env_vars:
                safe_env.pop(var_name, None)

            proc = None
            try:
                popen_kwargs: Dict[str, Any] = {
                    "cwd": cwd,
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

                proc = subprocess.Popen(argv, **popen_kwargs)
                stdout, stderr = proc.communicate(timeout=timeout)
                if stdout:
                    combined_stdout.append(f"[{vcmd.name}]\n{stdout}")
                if stderr:
                    combined_stderr.append(f"[{vcmd.name}]\n{stderr}")

                if proc.returncode != 0:
                    duration = time.time() - start_time
                    return PostIntegrationVerificationResult(
                        task_id=task_id,
                        status="VERIFICATION_FAILED",
                        verification_commands=cmd_labels,
                        exit_code=proc.returncode,
                        duration_seconds=duration,
                        stdout="\n".join(combined_stdout),
                        stderr="\n".join(combined_stderr),
                        executed_command=argv,
                        coordinator_head=coordinator_head,
                        verification_attempt_id=att_id,
                        error_summary=f"ERR_VERIFICATION_FAILED: Command '{vcmd.name}' exited with code {proc.returncode}",
                    )
            except subprocess.TimeoutExpired:
                if proc is not None:
                    self._terminate_process_tree(proc)
                    try:
                        stdout, stderr = proc.communicate(timeout=5)
                    except subprocess.TimeoutExpired:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                        for pipe in (proc.stdout, proc.stderr):
                            if pipe is not None:
                                try:
                                    pipe.close()
                                except Exception:
                                    pass
                        try:
                            proc.wait(timeout=5)
                        except Exception:
                            pass
                        stdout, stderr = "", ""
                else:
                    stdout, stderr = "", ""
                if stdout:
                    combined_stdout.append(f"[{vcmd.name}]\n{stdout}")
                if stderr:
                    combined_stderr.append(f"[{vcmd.name}]\n{stderr}")
                combined_stderr.append(
                    f"ERR_VERIFICATION_TIMEOUT: Command '{vcmd.name}' timed out after {timeout}s"
                )
                duration = time.time() - start_time
                return PostIntegrationVerificationResult(
                    task_id=task_id,
                    status="VERIFICATION_TIMEOUT",
                    verification_commands=cmd_labels,
                    exit_code=124,
                    duration_seconds=duration,
                    stdout="\n".join(combined_stdout),
                    stderr="\n".join(combined_stderr),
                    executed_command=argv,
                    coordinator_head=coordinator_head,
                    verification_attempt_id=att_id,
                    error_summary=f"ERR_VERIFICATION_TIMEOUT: Verification command '{vcmd.name}' timed out",
                )
            except Exception as e:
                duration = time.time() - start_time
                combined_stderr.append(str(e))
                return PostIntegrationVerificationResult(
                    task_id=task_id,
                    status="VERIFICATION_ERROR",
                    verification_commands=cmd_labels,
                    exit_code=1,
                    duration_seconds=duration,
                    stdout="\n".join(combined_stdout),
                    stderr="\n".join(combined_stderr),
                    executed_command=argv,
                    coordinator_head=coordinator_head,
                    verification_attempt_id=att_id,
                    error_summary=f"ERR_VERIFICATION_EXCEPTION: {e}",
                )

        duration = time.time() - start_time
        return PostIntegrationVerificationResult(
            task_id=task_id,
            status="VERIFIED_INTEGRATED",
            verification_commands=cmd_labels,
            exit_code=0,
            duration_seconds=duration,
            stdout="\n".join(combined_stdout),
            stderr="\n".join(combined_stderr),
            executed_command=last_executed_argv,
            coordinator_head=coordinator_head,
            verification_attempt_id=att_id,
            error_summary=None,
        )


class CoordinatorIntegrationReport:
    """
    Structured machine-readable report container for a coordinator integration cycle.
    """

    def __init__(
        self,
        coordinator_branch: str,
        coordinator_head_before: str,
        coordinator_head_after: str,
        candidates_discovered: List[str],
        candidates_integrated: List[str],
        candidates_rejected: List[str],
        results: Dict[str, Dict[str, Any]],
        execution_timestamp_utc: Optional[str] = None,
    ):
        self.coordinator_branch = coordinator_branch
        self.coordinator_head_before = coordinator_head_before
        self.coordinator_head_after = coordinator_head_after
        self.candidates_discovered = candidates_discovered
        self.candidates_integrated = candidates_integrated
        self.candidates_rejected = candidates_rejected
        self.results = results
        self.execution_timestamp_utc = (
            execution_timestamp_utc or datetime.datetime.now(datetime.timezone.utc).isoformat()
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "coordinator_branch": self.coordinator_branch,
            "coordinator_head_before": self.coordinator_head_before,
            "coordinator_head_after": self.coordinator_head_after,
            "candidates_discovered": self.candidates_discovered,
            "candidates_integrated": self.candidates_integrated,
            "candidates_rejected": self.candidates_rejected,
            "results": self.results,
            "execution_timestamp_utc": self.execution_timestamp_utc,
        }


class CoordinatorIntegrationRunner:
    """
    Coordinator-Owned Integration Execution Runner.

    Exclusive owner of coordinator integration:
    Discovers COMMITTED worker subtasks, validates delivery evidence and commit ancestry,
    checks DAG dependency readiness, executes coordinator merge (--no-ff), and updates scheduler state.

    Executes coordinator-owned verification before finalizing a no-commit merge.
    A merge becomes INTEGRATED only after verification succeeds and the merge commit is created.
    """

    def __init__(self, scheduler: TaskScheduler, branch_slug: Optional[str] = None):
        self.scheduler = scheduler
        self.branch_slug = branch_slug or scheduler.branch_slug

    def is_coordinator_head_verified(self) -> bool:
        """
        Returns True if the current coordinator HEAD SHA matches coordinator_verified_head in state.
        """
        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
            coord_verified_head = state.get("coordinator_verified_head")
            current_head = self.scheduler.get_coordinator_head()
            return bool(coord_verified_head and current_head and coord_verified_head == current_head)
        finally:
            self.scheduler.release_lock()

    def discover_committed_subtasks(self) -> List[Dict[str, Any]]:
        """
        Discovers worker tasks whose state indicates task_commit_status == 'COMMITTED'
        and integration_status != 'INTEGRATED'.
        """
        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
            t_states = state.get("task_states", {})
            graph = self.scheduler._build_dag_graph()

            committed_candidates = []
            for tid, t_info in sorted(t_states.items(), key=lambda x: str(x[0])):
                commit_st = t_info.get("task_commit_status")
                integ_st = t_info.get("integration_status")

                if commit_st == "COMMITTED" and integ_st != "INTEGRATED":
                    expected_branch = t_info.get("worktree_branch") or self.scheduler._get_expected_branch_name(tid)
                    committed_candidates.append({
                        "task_id": tid,
                        "worker_id": t_info.get("worker_id"),
                        "task_commit_sha": t_info.get("task_commit_sha"),
                        "task_commit_files": t_info.get("task_commit_files", []),
                        "task_commit_output_hashes": t_info.get("task_commit_output_hashes", {}),
                        "worktree_branch": expected_branch,
                        "worktree_path": t_info.get("worktree_path"),
                        "depends_on": graph.get(tid, []),
                        "internal_state": t_info.get("internal_state"),
                        "verification_passed": t_info.get("verification_passed"),
                    })

            return committed_candidates
        finally:
            self.scheduler.release_lock()

    def discover_verification_candidates(self) -> List[Dict[str, Any]]:
        """
        Discovers subtasks whose Git integration succeeded (integration_status == 'INTEGRATED')
        but post-integration verification is not yet VERIFIED_INTEGRATED.
        """
        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
            t_states = state.get("task_states", {})

            candidates = []
            for tid, t_info in sorted(t_states.items(), key=lambda x: str(x[0])):
                if (
                    t_info.get("integration_status") in ("INTEGRATED", "INTEGRATION_IN_PROGRESS")
                    and t_info.get("post_integration_verification_status") != "VERIFIED_INTEGRATED"
                ):
                    candidates.append({
                        "task_id": tid,
                        "task_commit_sha": t_info.get("task_commit_sha"),
                        "post_integration_verification_status": t_info.get("post_integration_verification_status", "NOT_STARTED"),
                    })
            return candidates
        finally:
            self.scheduler.release_lock()

    def validate_candidate_eligibility(self, task_id: str) -> Tuple[bool, str]:
        """
        Independently validates a candidate subtask for integration eligibility:
        1. Task commit status is COMMITTED.
        2. Non-empty commit SHA recorded and exists in Git object database.
        3. Commit is reachable from the expected worker branch.
        4. Completion Gate 1-4 verification passed.
        5. Required DAG dependencies are already VERIFIED_INTEGRATED in coordinator branch.
        """
        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
            t_info = state.get("task_states", {}).get(task_id, {})

            if not t_info:
                return False, f"ERR_INTEGRATION_TASK_NOT_FOUND: Subtask '{task_id}' not found in scheduler state"

            if t_info.get("task_commit_status") != "COMMITTED":
                return False, f"ERR_INTEGRATION_NOT_COMMITTED: Subtask '{task_id}' status is not COMMITTED"

            commit_sha = t_info.get("task_commit_sha")
            if not commit_sha or not isinstance(commit_sha, str) or len(commit_sha.strip()) < 7:
                return False, f"ERR_INTEGRATION_MISSING_COMMIT_SHA: Subtask '{task_id}' missing commit SHA"
            commit_sha = commit_sha.strip()

            # Verify commit object in git
            res_obj = run_governed_git_cmd(
                ["git", "cat-file", "-t", commit_sha],
                cwd=self.scheduler.repo_root,
                capture_output=True,
                text=True,
            )
            if res_obj.returncode != 0 or res_obj.stdout.strip() != "commit":
                return False, f"ERR_INTEGRATION_INVALID_COMMIT_OBJECT: Commit SHA '{commit_sha}' is not a valid Git commit"

            # Verify reachability from expected worker branch
            exp_branch = t_info.get("worktree_branch") or self.scheduler._get_expected_branch_name(task_id)
            res_ref = run_governed_git_cmd(
                ["git", "merge-base", "--is-ancestor", commit_sha, exp_branch],
                cwd=self.scheduler.repo_root,
                capture_output=True,
                text=True,
            )
            if res_ref.returncode != 0:
                return False, f"ERR_INTEGRATION_BRANCH_REACHABILITY_FAILED: Commit '{commit_sha}' is not reachable from branch '{exp_branch}'"

            # Check verification gates
            if t_info.get("verification_passed") is not True:
                return False, f"ERR_INTEGRATION_UNVERIFIED_TASK: Subtask '{task_id}' has not passed Gate 1-4 verification"

            # Check DAG prerequisite post-integration verification status
            graph = self.scheduler._build_dag_graph()
            raw_prereqs = graph.get(task_id, [])
            if isinstance(raw_prereqs, str):
                prereqs = [p.strip() for p in raw_prereqs.split(",") if p.strip() and p.strip().lower() != "none"]
            elif isinstance(raw_prereqs, list):
                prereqs = []
                for p in raw_prereqs:
                    if isinstance(p, str) and p.strip() and p.strip().lower() != "none":
                        prereqs.append(p.strip())
            else:
                prereqs = []

            coord_verified_head = state.get("coordinator_verified_head")
            current_head = self.scheduler.get_coordinator_head()

            for prereq_id in prereqs:
                p_info = state.get("task_states", {}).get(prereq_id, {})
                p_ver_st = p_info.get("post_integration_verification_status")

                if p_ver_st != "VERIFIED_INTEGRATED" and p_info.get("integration_status") != "INTEGRATED":
                    return False, f"ERR_INTEGRATION_PREREQUISITE_UNMET: Prerequisite subtask '{prereq_id}' is not yet VERIFIED_INTEGRATED"

                if p_ver_st and p_ver_st != "VERIFIED_INTEGRATED":
                    return False, f"ERR_INTEGRATION_PREREQUISITE_UNMET: Prerequisite subtask '{prereq_id}' post-integration verification status is '{p_ver_st}'"

                # CRITICAL: Verify that the current coordinator HEAD itself matches coordinator_verified_head
                if not coord_verified_head or coord_verified_head != current_head:
                    return False, f"ERR_COORDINATOR_HEAD_UNVERIFIED: Current coordinator HEAD '{current_head}' is unverified"

            return True, "Candidate eligible for coordinator integration"
        finally:
            self.scheduler.release_lock()

    def recover_interrupted_integrations(self) -> List[str]:
        """
        Inspects tasks with integration_status == 'INTEGRATION_IN_PROGRESS' or
        reconciled 'NEEDS_REVIEW' from an interrupted integration, and returns recovered task IDs.
        """
        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
            t_states = state.get("task_states", {})
            recovered = []

            for tid, t_info in t_states.items():
                integ_st = t_info.get("integration_status")
                int_st = t_info.get("internal_state")
                err_summary = str(t_info.get("integration_error_summary", ""))

                if (
                    integ_st == "INTEGRATION_IN_PROGRESS"
                    or int_st == "INTEGRATION_IN_PROGRESS"
                    or "Interrupted integration recovered" in err_summary
                ):
                    merge_head = run_governed_git_cmd(
                        ["git", "rev-parse", "--verify", "MERGE_HEAD"],
                        cwd=self.scheduler.repo_root,
                        capture_output=True,
                        text=True,
                    )
                    if merge_head.returncode == 0 and merge_head.stdout.strip():
                        recovered.append(tid)
                        continue
                    commit_sha = t_info.get("task_commit_sha")
                    if commit_sha and isinstance(commit_sha, str) and len(commit_sha.strip()) >= 7:
                        coord_head = self.scheduler.get_coordinator_head()
                        res_anc = run_governed_git_cmd(
                            ["git", "merge-base", "--is-ancestor", commit_sha.strip(), coord_head.strip()],
                            cwd=self.scheduler.repo_root,
                            capture_output=True,
                            text=True,
                        )
                        if res_anc.returncode == 0:
                            t_info["integration_status"] = "INTEGRATED"
                            t_info["internal_state"] = "INTEGRATED"
                            t_info["integration_completed_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                            t_info.pop("integration_error_summary", None)
                    recovered.append(tid)

            if recovered:
                self.scheduler.save_state_atomic(state)

            return recovered
        finally:
            self.scheduler.release_lock()

    def recover_interrupted_verifications(self) -> List[str]:
        """
        Inspects tasks with post_integration_verification_status == 'VERIFICATION_IN_PROGRESS'
        and reconciles them against event log evidence.
        """
        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
            t_states = state.get("task_states", {})
            recovered = []

            for tid, t_info in t_states.items():
                v_st = t_info.get("post_integration_verification_status")
                if v_st == "VERIFICATION_IN_PROGRESS":
                    has_passed_event = any(
                        evt.get("event_type") == "POST_INTEGRATION_VERIFICATION_PASSED" and evt.get("task_id") == tid
                        for evt in state.get("event_log", [])
                    )
                    if has_passed_event:
                        t_info["post_integration_verification_status"] = "VERIFIED_INTEGRATED"
                        t_info["internal_state"] = "VERIFIED_INTEGRATED"
                        state["coordinator_verified_head"] = self.scheduler.get_coordinator_head()
                    else:
                        t_info["post_integration_verification_status"] = "VERIFICATION_FAILED"
                        t_info["internal_state"] = "NEEDS_REVIEW"
                        t_info["post_integration_verification_error_summary"] = "Interrupted post-integration verification recovered: unconfirmed"
                    recovered.append(tid)

            if recovered:
                self.scheduler.save_state_atomic(state)

            return recovered
        finally:
            self.scheduler.release_lock()

    def verify_integrated_candidate(
        self,
        task_id: str,
        verifier: Optional[CoordinatorVerifier] = None,
        command_names: Optional[List[str]] = None,
        pre_captured_head: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Executes coordinator post-integration verification for task_id:
        1. Checks idempotency (already VERIFIED_INTEGRATED).
        2. Captures coordinator_head_before & verification_attempt_id under lock.
        3. Sets post_integration_verification_status = 'VERIFICATION_IN_PROGRESS'.
        4. Releases lock during verification subprocess execution (lock minimization).
        5. Re-acquires lock, rechecks HEAD consistency.
        6. On exit 0 & HEAD match: transitions post_integration_verification_status = 'VERIFIED_INTEGRATED'
           and updates state['coordinator_verified_head'] = coordinator_head_before.
        7. On exit != 0 or timeout or missing verification config: transitions
           post_integration_verification_status = 'VERIFICATION_FAILED', preserving
           integration_status == 'INTEGRATED' (Git merge truth).
        """
        v_runner = verifier or CoordinatorVerifier(
            repo_root=self.scheduler.repo_root,
            config=getattr(self.scheduler, "project_config", None),
        )

        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
            t_info = state.get("task_states", {}).get(task_id, {})

            if not t_info:
                return {"success": False, "task_id": task_id, "error": f"Task '{task_id}' not found"}

            if t_info.get("integration_status") not in ("INTEGRATED", "INTEGRATION_IN_PROGRESS"):
                return {
                    "success": False,
                    "task_id": task_id,
                    "error": f"Task '{task_id}' integration_status is not INTEGRATED (got '{t_info.get('integration_status')}')",
                }

            coord_head_before = (
                t_info.get("coordinator_head_post_merge")
                if t_info.get("post_integration_verification_status") == "VERIFIED_INTEGRATED"
                else t_info.get("coordinator_head_pre_merge")
            ) or self.scheduler.get_coordinator_head()

            # Idempotency Check
            if t_info.get("post_integration_verification_status") == "VERIFIED_INTEGRATED":
                if state.get("coordinator_verified_head") == coord_head_before:
                    return {
                        "success": True,
                        "task_id": task_id,
                        "already_verified": True,
                        "post_integration_verification_status": "VERIFIED_INTEGRATED",
                    }

            if pre_captured_head and pre_captured_head != coord_head_before:
                t_info["post_integration_verification_status"] = "VERIFICATION_ERROR"
                t_info["internal_state"] = "NEEDS_REVIEW"
                t_info["post_integration_verification_error_summary"] = "ERR_COORDINATOR_HEAD_DRIFT: HEAD changed prior to verification"
                if t_info.get("integration_status") == "INTEGRATION_IN_PROGRESS":
                    aborted, abort_error = self.scheduler.abort_coordinator_integration(task_id, self.branch_slug)
                    if aborted:
                        t_info["integration_status"] = "NEEDS_REVIEW"
                    else:
                        t_info["post_integration_verification_error_summary"] += f"; {abort_error}"
                self.scheduler.save_state_atomic(state)
                return {
                    "success": False,
                    "task_id": task_id,
                    "post_integration_verification_status": "VERIFICATION_ERROR",
                    "error": "ERR_COORDINATOR_HEAD_DRIFT: Coordinator HEAD changed prior to verification",
                }

            att_id = f"ver-att-{uuid.uuid4().hex[:12]}"
            t_info["post_integration_verification_status"] = "VERIFICATION_IN_PROGRESS"
            t_info["post_integration_verification_attempt_id"] = att_id
            t_info["post_integration_verification_sha"] = coord_head_before

            start_event = {
                "domain": "ENGINEERING_PLATFORM_V2",
                "protocol_version": "v2.0.0",
                "event_type": "POST_INTEGRATION_VERIFICATION_START",
                "run_id": state.get("run_id"),
                "task_id": task_id,
                "attempt_id": att_id,
                "payload": {
                    "coordinator_head": coord_head_before,
                    "verification_attempt_id": att_id,
                    "verification_commands": v_runner.describe_commands(requested_names=command_names),
                },
            }
            self.scheduler._append_event_to_ledger_sync(state, start_event)
            self.scheduler.save_state_atomic(state)
        finally:
            self.scheduler.release_lock()

        # Lock Minimization: Execute verification subprocess OUTSIDE scheduler lock
        v_res = v_runner.run_verification(
            task_id=task_id,
            coordinator_head=coord_head_before,
            command_names=command_names,
            attempt_id=att_id,
        )

        # Re-acquire lock to record result
        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
            t_info = state.get("task_states", {}).get(task_id, {})
            coord_head_after = self.scheduler.get_coordinator_head()

            # HEAD Consistency Check
            if coord_head_after != coord_head_before:
                t_info["post_integration_verification_status"] = "VERIFICATION_ERROR"
                t_info["internal_state"] = "NEEDS_REVIEW"
                err_msg = "ERR_COORDINATOR_HEAD_DRIFT: Coordinator HEAD changed during verification execution"
                t_info["post_integration_verification_error_summary"] = err_msg
                if t_info.get("integration_status") == "INTEGRATION_IN_PROGRESS":
                    aborted, abort_error = self.scheduler.abort_coordinator_integration(task_id, self.branch_slug)
                    if aborted:
                        t_info["integration_status"] = "NEEDS_REVIEW"
                    else:
                        t_info["post_integration_verification_error_summary"] += f"; {abort_error}"

                failed_evt = {
                    "domain": "ENGINEERING_PLATFORM_V2",
                    "protocol_version": "v2.0.0",
                    "event_type": "POST_INTEGRATION_VERIFICATION_FAILED",
                    "run_id": state.get("run_id"),
                    "task_id": task_id,
                    "attempt_id": att_id,
                    "payload": {
                        "coordinator_head": coord_head_after,
                        "verification_attempt_id": att_id,
                        "exit_code": 1,
                        "error_summary": err_msg,
                    },
                }
                self.scheduler._append_event_to_ledger_sync(state, failed_evt)
                self.scheduler.save_state_atomic(state)
                return {
                    "success": False,
                    "task_id": task_id,
                    "post_integration_verification_status": "VERIFICATION_ERROR",
                    "error": err_msg,
                }

            # Update task state based on verification result
            t_info["post_integration_verification_status"] = v_res.status
            t_info["post_integration_verification_summary"] = v_res.to_dict()

            if v_res.status == "VERIFIED_INTEGRATED":
                if t_info.get("integration_status") == "INTEGRATION_IN_PROGRESS":
                    finalized, finalize_error = self.scheduler.finalize_coordinator_integration(task_id, self.branch_slug)
                    if not finalized:
                        t_info["post_integration_verification_status"] = "VERIFICATION_ERROR"
                        t_info["internal_state"] = "NEEDS_REVIEW"
                        t_info["post_integration_verification_error_summary"] = finalize_error
                        aborted, abort_error = self.scheduler.abort_coordinator_integration(task_id, self.branch_slug)
                        if aborted:
                            t_info["integration_status"] = "NEEDS_REVIEW"
                        else:
                            t_info["post_integration_verification_error_summary"] += f"; {abort_error}"
                        self.scheduler.save_state_atomic(state)
                        return {
                            "success": False,
                            "task_id": task_id,
                            "post_integration_verification_status": "VERIFICATION_ERROR",
                            "error": finalize_error,
                        }
                    state = self.scheduler.load_state()
                    t_info = state.get("task_states", {}).get(task_id, {})

                t_info["post_integration_verification_status"] = "VERIFIED_INTEGRATED"
                t_info["internal_state"] = "VERIFIED_INTEGRATED"
                t_info["post_integration_verified_utc"] = v_res.execution_timestamp_utc

                state["coordinator_verified_head"] = self.scheduler.get_coordinator_head()
                state["coordinator_verified_head_utc"] = v_res.execution_timestamp_utc
                state["coordinator_verified_head_attempt_id"] = att_id

                pass_evt = {
                    "domain": "ENGINEERING_PLATFORM_V2",
                    "protocol_version": "v2.0.0",
                    "event_type": "POST_INTEGRATION_VERIFICATION_PASSED",
                    "run_id": state.get("run_id"),
                    "task_id": task_id,
                    "attempt_id": att_id,
                    "payload": {
                        "coordinator_head": coord_head_before,
                        "verification_attempt_id": att_id,
                        "exit_code": 0,
                        "duration_seconds": v_res.duration_seconds,
                    },
                }
                self.scheduler._append_event_to_ledger_sync(state, pass_evt)
                self.scheduler.save_state_atomic(state)
                return {
                    "success": True,
                    "task_id": task_id,
                    "already_verified": False,
                    "post_integration_verification_status": "VERIFIED_INTEGRATED",
                    "result": v_res.to_dict(),
                }
            else:
                if t_info.get("integration_status") == "INTEGRATION_IN_PROGRESS":
                    aborted, abort_error = self.scheduler.abort_coordinator_integration(task_id, self.branch_slug)
                    if not aborted:
                        t_info["post_integration_verification_error_summary"] = (
                            f"{v_res.error_summary or v_res.stderr}; {abort_error}"
                        )
                    else:
                        t_info["integration_status"] = "NEEDS_REVIEW"
                t_info["internal_state"] = "NEEDS_REVIEW"
                t_info["post_integration_verification_error_summary"] = v_res.error_summary or v_res.stderr
                try:
                    self.scheduler._block_downstream_dependents(state, task_id)
                except Exception as be:
                    logger.warning(f"Failed to block downstream dependents for {task_id}: {be}")

                fail_evt = {
                    "domain": "ENGINEERING_PLATFORM_V2",
                    "protocol_version": "v2.0.0",
                    "event_type": "POST_INTEGRATION_VERIFICATION_FAILED",
                    "run_id": state.get("run_id"),
                    "task_id": task_id,
                    "attempt_id": att_id,
                    "payload": {
                        "coordinator_head": coord_head_before,
                        "verification_attempt_id": att_id,
                        "exit_code": v_res.exit_code,
                        "error_summary": v_res.error_summary,
                        "stdout_tail": v_res.stdout[-500:] if v_res.stdout else "",
                        "stderr_tail": v_res.stderr[-500:] if v_res.stderr else "",
                    },
                }
                self.scheduler._append_event_to_ledger_sync(state, fail_evt)
                self.scheduler.save_state_atomic(state)
                return {
                    "success": False,
                    "task_id": task_id,
                    "post_integration_verification_status": v_res.status,
                    "error": v_res.error_summary or v_res.stderr,
                    "result": v_res.to_dict(),
                }
        finally:
            self.scheduler.release_lock()

    def integrate_candidate(self, task_id: str, verifier: Optional[CoordinatorVerifier] = None) -> Dict[str, Any]:
        """
        Orchestrates coordinator integration for task_id:
        1. Checks if already integrated (idempotent no-op).
        2. Validates candidate eligibility.
        3. Invokes TaskScheduler.orchestrate_coordinator_integration().
        4. Returns structured execution outcome.
        """
        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
            t_info = state.get("task_states", {}).get(task_id, {})

            # Idempotency check 1: Already marked INTEGRATED
            if t_info.get("integration_status") == "INTEGRATED":
                if t_info.get("post_integration_verification_status") != "VERIFIED_INTEGRATED" and verifier is not None:
                    return self.verify_integrated_candidate(task_id, verifier=verifier)
                return {
                    "success": True,
                    "task_id": task_id,
                    "already_integrated": True,
                    "integration_status": "INTEGRATED",
                    "commit_sha": t_info.get("task_commit_sha"),
                }

            commit_sha = t_info.get("task_commit_sha")

            # Idempotency check 2: Commit already ancestor of coordinator HEAD
            if commit_sha and isinstance(commit_sha, str) and len(commit_sha.strip()) >= 7:
                coord_head = self.scheduler.get_coordinator_head()
                res_anc = run_governed_git_cmd(
                    ["git", "merge-base", "--is-ancestor", commit_sha.strip(), coord_head.strip()],
                    cwd=self.scheduler.repo_root,
                    capture_output=True,
                    text=True,
                )
                if res_anc.returncode == 0:
                    t_info["integration_status"] = "INTEGRATED"
                    t_info["integration_completed_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                    self.scheduler.save_state_atomic(state)
                    return {
                        "success": True,
                        "task_id": task_id,
                        "already_integrated": True,
                        "integration_status": "INTEGRATED",
                        "commit_sha": commit_sha,
                    }
        finally:
            self.scheduler.release_lock()

        # Validate candidate eligibility
        is_eligible, reason = self.validate_candidate_eligibility(task_id)
        if not is_eligible:
            return {
                "success": False,
                "task_id": task_id,
                "error": reason,
                "integration_status": "NEEDS_REVIEW",
            }

        # Execute coordinator integration
        ok, msg = self.scheduler.orchestrate_coordinator_integration(task_id, self.branch_slug)
        if ok:
            if verifier is not None:
                verification = self.verify_integrated_candidate(task_id, verifier=verifier)
                if not verification.get("success"):
                    return {
                        "success": False,
                        "task_id": task_id,
                        "error": verification.get("error"),
                        "integration_status": "NEEDS_REVIEW",
                        "post_integration_verification_status": verification.get(
                            "post_integration_verification_status"
                        ),
                    }
            return {
                "success": True,
                "task_id": task_id,
                "already_integrated": False,
                "integration_status": (
                    "INTEGRATED"
                    if verifier is not None
                    else "INTEGRATION_IN_PROGRESS"
                ),
                "post_integration_verification_status": (
                    "VERIFIED_INTEGRATED"
                    if verifier is not None
                    else "NOT_STARTED"
                ),
                "message": msg,
            }
        else:
            return {
                "success": False,
                "task_id": task_id,
                "error": msg,
                "integration_status": "NEEDS_REVIEW",
            }

    def run_integration_cycle(self, verifier: Optional[CoordinatorVerifier] = None) -> CoordinatorIntegrationReport:
        """
        Executes a complete discovery, validation, integration, and post-integration verification cycle.
        Returns a CoordinatorIntegrationReport.
        """
        head_before = self.scheduler.get_coordinator_head()
        candidates = self.discover_committed_subtasks()
        candidate_ids = [c["task_id"] for c in candidates]

        integrated = []
        rejected = []
        results = {}

        for c in candidates:
            tid = c["task_id"]
            res = self.integrate_candidate(tid, verifier=verifier)
            results[tid] = res
            if res.get("success"):
                if verifier:
                    integrated.append(tid)
                    results[f"{tid}_verification"] = {
                        "success": True,
                        "task_id": tid,
                        "post_integration_verification_status": "VERIFIED_INTEGRATED",
                    }
            else:
                rejected.append(tid)

        if verifier:
            v_candidates = self.discover_verification_candidates()
            for vc in v_candidates:
                v_tid = vc["task_id"]
                if f"{v_tid}_verification" not in results:
                    v_res = self.verify_integrated_candidate(v_tid, verifier=verifier)
                    results[f"{v_tid}_verification"] = v_res

        head_after = self.scheduler.get_coordinator_head()

        return CoordinatorIntegrationReport(
            coordinator_branch=self.branch_slug,
            coordinator_head_before=head_before,
            coordinator_head_after=head_after,
            candidates_discovered=candidate_ids,
            candidates_integrated=integrated,
            candidates_rejected=rejected,
            results=results,
        )
