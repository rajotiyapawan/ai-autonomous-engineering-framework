# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Engineering Platform v2.1.1 — Phase 5 Autonomous End-to-End Orchestration Engine

Connects TaskScheduler, AutonomousWorkerRunner, CoordinatorIntegrationRunner,
CoordinatorVerifier, ExecutionReporter, and WorkspaceCleaner into a unified,
governed autonomous orchestration workflow.
"""

import logging
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_PKG_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_PKG_ROOT))

from scripts.project_contract import ProjectContractError, load_project_config
from scripts.schedule_task_dag import TaskScheduler, sign_manifest_with_user_confirmation
from scripts.autonomous_worker_runner import AutonomousWorkerRunner, WorkerExecutionAdapter
from scripts.coordinate_integration import CoordinatorIntegrationRunner, CoordinatorVerifier
from scripts.workspace_cleanup import ExecutionReporter, WorkspaceCleaner, WorkspaceCleanupEvaluator

logger = logging.getLogger(__name__)


def get_incomplete_task_ids(task_states: Dict[str, Any]) -> List[str]:
    """Returns task IDs that have not reached a fully verified terminal state."""
    incomplete = []
    for task_id, task_info in task_states.items():
        if not isinstance(task_info, dict):
            incomplete.append(task_id)
            continue
        if (
            task_info.get("internal_state") != "VERIFIED_INTEGRATED"
            or task_info.get("verification_passed") is not True
            or task_info.get("integration_status") != "INTEGRATED"
            or task_info.get("post_integration_verification_status") != "VERIFIED_INTEGRATED"
        ):
            incomplete.append(task_id)
    return sorted(incomplete)


class AutonomousOrchestrationEngine:
    """
    Coordinates the end-to-end execution lifecycle across scheduler, workers,
    integration, post-integration verification, reporting, and cleanup.
    """

    def __init__(
        self,
        scheduler: TaskScheduler,
        worker_adapter: WorkerExecutionAdapter,
        verifier: Optional[CoordinatorVerifier] = None,
    ):
        self.scheduler = scheduler
        self.worker_runner = AutonomousWorkerRunner(scheduler=scheduler, adapter=worker_adapter)
        self.integration_runner = CoordinatorIntegrationRunner(scheduler=scheduler)
        self.verifier = verifier
        self.reporter = ExecutionReporter(scheduler=scheduler)
        self.cleaner = WorkspaceCleaner(
            scheduler=scheduler,
            config=getattr(scheduler, "project_config", None),
        )

    def _get_worktree_lifecycle_policy(self) -> Tuple[bool, bool, bool]:
        """
        Returns (auto_cleanup_on_completion, cleanup_require_operator_auth, retire_integrated_branches).
        """
        cfg = getattr(self.cleaner, "config", None) or getattr(self.scheduler, "project_config", None)
        if cfg is None:
            try:
                cfg = load_project_config(self.scheduler.repo_root)
            except ProjectContractError:
                return False, True, False
        return (
            bool(cfg.worktree.auto_cleanup_on_completion),
            bool(cfg.worktree.cleanup_require_operator_auth),
            bool(cfg.worktree.retire_integrated_branches),
        )

    def _finalize_terminal_cleanup(self) -> Dict[str, Any]:
        """
        Deterministically cleans up or quarantines terminal/review subtask worktrees
        and conservatively retires verified-integrated branches according to project config.
        """
        auto_cleanup, require_auth, retire_branches = self._get_worktree_lifecycle_policy()
        summary: Dict[str, Any] = {
            "auto_cleanup_enabled": auto_cleanup,
            "require_operator_auth": require_auth,
            "retire_integrated_branches": retire_branches,
            "results": {},
        }
        if not auto_cleanup:
            try:
                summary["run_state_retention"] = self.scheduler.prune_terminal_run_state_files()
            except Exception as ret_err:
                logger.warning(f"Failed pruning terminal run-state files: {ret_err}")
                summary["run_state_retention"] = {"errors": [str(ret_err)]}
            return summary

        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
            task_entries = sorted(state.get("task_states", {}).items(), key=lambda x: str(x[0]))
        finally:
            self.scheduler.release_lock()

        terminal_or_review_states = {
            "VERIFIED_INTEGRATED",
            "SUCCEEDED",
            "FAILED",
            "CANCELLED",
            "BLOCKED",
            "UNKNOWN_TERMINATION",
            "NEEDS_REVIEW",
        }

        for tid, t_info in task_entries:
            internal_st = t_info.get("internal_state")
            if internal_st not in terminal_or_review_states:
                continue

            if internal_st == "SUCCEEDED" and t_info.get("integration_status") != "INTEGRATED":
                summary["results"][tid] = {
                    "success": True,
                    "skipped_pending_integration": True,
                    "task_id": tid,
                    "cleanup_status": t_info.get("cleanup_status") or "NOT_REQUIRED",
                }
                continue

            c_status = t_info.get("cleanup_status")
            b_status = t_info.get("branch_retirement_status")
            needs_branch_retirement_only = (
                c_status == "CLEANUP_COMPLETED"
                and retire_branches
                and internal_st == "VERIFIED_INTEGRATED"
                and b_status not in ("BRANCH_RETIRED", "RETAINED_NEEDS_REVIEW")
            )
            if c_status == "CLEANUP_COMPLETED" and not needs_branch_retirement_only:
                continue

            try:
                res = self.cleaner.cleanup_or_quarantine_terminal_worktree(
                    tid,
                    require_operator_auth=require_auth,
                    retire_branch=retire_branches,
                )
                summary["results"][tid] = res
            except Exception as ce:
                err_msg = f"ERR_WORKTREE_CLEANUP_EXCEPTION: {ce}"
                logger.error(f"Exception during terminal cleanup for '{tid}': {ce}")
                persisted_status = "CLEANUP_NEEDS_REVIEW"
                try:
                    self.scheduler.acquire_lock()
                    try:
                        st_doc = self.scheduler.load_state()
                        t_entry = st_doc.get("task_states", {}).get(tid)
                        if isinstance(t_entry, dict):
                            if t_entry.get("cleanup_status") != "CLEANUP_COMPLETED":
                                t_entry["cleanup_status"] = "CLEANUP_NEEDS_REVIEW"
                            else:
                                persisted_status = "CLEANUP_COMPLETED"
                            t_entry["cleanup_error_summary"] = err_msg
                            self.scheduler.save_state_atomic(st_doc)
                    finally:
                        self.scheduler.release_lock()
                except Exception as state_err:
                    logger.error(f"Failed persisting cleanup exception state for '{tid}': {state_err}")
                summary["results"][tid] = {
                    "success": False,
                    "task_id": tid,
                    "cleanup_status": persisted_status,
                    "error": err_msg,
                }

        try:
            summary["run_state_retention"] = self.scheduler.prune_terminal_run_state_files()
        except Exception as ret_err:
            logger.warning(f"Failed pruning terminal run-state files: {ret_err}")
            summary["run_state_retention"] = {"errors": [str(ret_err)]}

        return summary

    def _recover_and_finalize_after_exception(self, auto_cleanup: bool) -> None:
        """
        Best-effort recovery, terminal worktree cleanup/quarantine, and final report
        persistence after an unexpected mid-wave exception. Logs secondary cleanup or
        reporting failures explicitly without masking the original orchestration exception.
        """
        try:
            self.scheduler.acquire_lock()
            try:
                for step_name, step_fn in (
                    ("recover_interrupted_subtasks", self.worker_runner.recover_interrupted_subtasks),
                    ("recover_interrupted_integrations", self.integration_runner.recover_interrupted_integrations),
                    ("recover_interrupted_verifications", self.integration_runner.recover_interrupted_verifications),
                    ("recover_interrupted_cleanups", lambda: self.cleaner.recover_interrupted_cleanups(execute_pending=auto_cleanup)),
                ):
                    try:
                        step_fn()
                    except Exception as step_err:
                        logger.error(f"Best-effort {step_name} failed after orchestration exception: {step_err}")
            finally:
                self.scheduler.release_lock()
        except Exception as lock_err:
            logger.error(f"Failed acquiring lock during exception recovery: {lock_err}")

        try:
            self._finalize_terminal_cleanup()
        except Exception as cln_err:
            logger.error(f"Best-effort terminal cleanup failed after orchestration exception: {cln_err}")

        try:
            self.scheduler.acquire_lock()
            try:
                self.reporter.generate_and_persist_reports()
            finally:
                self.scheduler.release_lock()
        except Exception as rep_err:
            logger.error(f"Best-effort report persistence failed after orchestration exception: {rep_err}")

    def run_orchestration_cycle_with_interactive_approval(
        self,
        max_waves: int = 10,
        interactive: bool = True,
        input_stream: Optional[Any] = None,
        output_stream: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Ensures a valid .approval_manifest.json exists, performing interactive
        human approval and cryptographic signing if missing or invalid, then
        executes the orchestration cycles.
        """
        approval_manifest_path = self.scheduler.work_dir / ".approval_manifest.json"
        has_valid_approval = False
        if approval_manifest_path.exists():
            try:
                self.scheduler.acquire_lock()
                try:
                    s_m, err_m = self.scheduler.load_approval_manifest()
                    if s_m is not None:
                        has_valid_approval = True
                except Exception:
                    has_valid_approval = False
            finally:
                self.scheduler.release_lock()

        if not has_valid_approval:
            is_tty = sys.stdin.isatty() if interactive else False
            if not is_tty and input_stream is None:
                raise RuntimeError(
                    "ERR_TRUSTED_HUMAN_APPROVAL_UNAVAILABLE: Automated agent runtime cannot establish "
                    "trusted human approval; manifest signing requires interactive human confirmation."
                )

            out = output_stream if output_stream is not None else sys.stdout
            inp = input_stream if input_stream is not None else sys.stdin

            out.write("Enter approval signing token (64 hex characters): ")
            out.flush()
            token_input = inp.readline()
            if not token_input:
                raise RuntimeError("ERR_APPROVAL_REJECTED: End of input reached while requesting approval token.")
            token = token_input.strip()

            try:
                sign_manifest_with_user_confirmation(
                    work_dir=self.scheduler.work_dir,
                    user_secret=token,
                    interactive=True,
                    input_stream=inp,
                    output_stream=out,
                    repo_root=self.scheduler.repo_root,
                    overwrite=True,
                    branch_slug=self.scheduler.branch_slug,
                    max_workers=self.scheduler.max_workers,
                    run_id=getattr(self.scheduler, "run_id", "run_engine_default")
                )
            except Exception as e:
                raise RuntimeError(f"ERR_APPROVAL_REJECTED: {e}")

        return self.run_orchestration_cycle(max_waves=max_waves)

    def run_orchestration_cycle(self, max_waves: int = 10) -> Dict[str, Any]:
        """
        Executes autonomous orchestration cycles up to max_waves or until termination.
        Returns execution outcome dictionary.
        """
        auto_cleanup, _, _ = self._get_worktree_lifecycle_policy()

        # 0. Execute recovery for interrupted subtasks, integrations, verifications, and cleanups
        self.scheduler.acquire_lock()
        try:
            try:
                self.worker_runner.recover_interrupted_subtasks()
                self.integration_runner.recover_interrupted_integrations()
                self.integration_runner.recover_interrupted_verifications()
                self.cleaner.recover_interrupted_cleanups(execute_pending=auto_cleanup)
            except Exception as re:
                logger.warning(f"Exception during orchestration recovery: {re}")
        finally:
            self.scheduler.release_lock()

        waves_executed = 0
        all_processed_tasks = []
        finalized_before_exit = False

        try:
            for wave in range(max_waves):
                waves_executed += 1
                pipeline_terminal = False

                self.scheduler.acquire_lock()
                try:
                    # 1. Schedule next wave / poll ready queue
                    wave_state = self.scheduler.schedule_next_wave()
                    ready_queue = wave_state.get("ready_queue", [])
                    internal_states = wave_state.get("task_states", {})

                    # Check if pipeline is terminal (no ready tasks and no running/in-progress tasks)
                    active_tasks = [
                        t_id for t_id, info in internal_states.items()
                        if info.get("internal_state") in [
                            "READY",
                            "DISPATCHED",
                            "IN_PROGRESS",
                            "COMMITTED",
                            "INTEGRATING",
                            "INTEGRATION_IN_PROGRESS",
                            "INTEGRATED",
                        ]
                    ]

                    if not ready_queue and not active_tasks:
                        pipeline_terminal = True
                finally:
                    self.scheduler.release_lock()

                if pipeline_terminal:
                    finalized_before_exit = True
                    cleanup_summary = self._finalize_terminal_cleanup()
                    self.scheduler.acquire_lock()
                    try:
                        self.reporter.generate_and_persist_reports()
                        final_states = self.scheduler.load_state().get("task_states", {})
                    finally:
                        self.scheduler.release_lock()
                    incomplete_task_ids = get_incomplete_task_ids(final_states)
                    if incomplete_task_ids:
                        return {
                            "success": False,
                            "waves_executed": waves_executed,
                            "terminal_status": "COMPLETED_OR_BLOCKED",
                            "error": (
                                "ERR_INCOMPLETE_DELIVERY: "
                                f"{len(incomplete_task_ids)} task(s) incomplete: "
                                f"{', '.join(incomplete_task_ids)}"
                            ),
                            "incomplete_task_ids": incomplete_task_ids,
                            "cleanup_summary": cleanup_summary,
                            "task_states": final_states,
                        }
                    return {
                        "success": True,
                        "waves_executed": waves_executed,
                        "terminal_status": "COMPLETED_OR_BLOCKED",
                        "cleanup_summary": cleanup_summary,
                        "task_states": final_states,
                    }

                # 2. Run worker execution cycle for ready queue (outside coarse main-thread lock)
                worker_results = self.worker_runner.run_cycle()
                for wr in worker_results:
                    if wr.get("task_id") not in all_processed_tasks:
                        all_processed_tasks.append(wr.get("task_id"))

                has_needs_review = False
                int_report = None
                self.scheduler.acquire_lock()
                try:
                    # 3. Run coordinator integration cycle
                    int_report = self.integration_runner.run_integration_cycle(verifier=self.verifier)

                    # 4. Generate interim execution report
                    self.reporter.generate_and_persist_reports()

                    # Check if coordinator HEAD drifted or verification failed / rejected
                    has_needs_review = len(int_report.candidates_rejected) > 0 or any(
                        res.get("integration_status") == "NEEDS_REVIEW" or res.get("post_integration_verification_status") in ["VERIFICATION_FAILED", "VERIFICATION_TIMEOUT", "VERIFICATION_ERROR"] or res.get("success") is False
                        for res in int_report.results.values()
                    )
                finally:
                    self.scheduler.release_lock()

                if has_needs_review and int_report is not None:
                    finalized_before_exit = True
                    cleanup_summary = self._finalize_terminal_cleanup()
                    self.scheduler.acquire_lock()
                    try:
                        self.reporter.generate_and_persist_reports()
                        final_states = self.scheduler.load_state().get("task_states", {})
                    finally:
                        self.scheduler.release_lock()
                    return {
                        "success": False,
                        "waves_executed": waves_executed,
                        "terminal_status": "NEEDS_REVIEW",
                        "integration_report": int_report.to_dict(),
                        "cleanup_summary": cleanup_summary,
                        "task_states": final_states,
                    }
        except Exception as exc:
            if not finalized_before_exit:
                logger.error(
                    f"Unexpected exception during orchestration wave {waves_executed}; "
                    f"running best-effort recovery, terminal cleanup, and report persistence: {exc}"
                )
                self._recover_and_finalize_after_exception(auto_cleanup=auto_cleanup)
            raise

        cleanup_summary = self._finalize_terminal_cleanup()
        self.scheduler.acquire_lock()
        try:
            self.reporter.generate_and_persist_reports()
            final_states = self.scheduler.load_state().get("task_states", {})
        finally:
            self.scheduler.release_lock()
        incomplete_task_ids = get_incomplete_task_ids(final_states)
        if incomplete_task_ids:
            return {
                "success": False,
                "waves_executed": waves_executed,
                "terminal_status": "MAX_WAVES_REACHED",
                "error": (
                    "ERR_MAX_WAVES_REACHED_INCOMPLETE_DELIVERY: "
                    f"{len(incomplete_task_ids)} task(s) incomplete: "
                    f"{', '.join(incomplete_task_ids)}"
                ),
                "incomplete_task_ids": incomplete_task_ids,
                "cleanup_summary": cleanup_summary,
                "task_states": final_states,
            }
        return {
            "success": True,
            "waves_executed": waves_executed,
            "terminal_status": "MAX_WAVES_REACHED",
            "cleanup_summary": cleanup_summary,
            "task_states": final_states,
        }


def main(argv=None):
    """
    Command-line entry point for AutonomousOrchestrationEngine.
    """
    import argparse
    import sys
    parser = argparse.ArgumentParser(description="Autonomous Orchestration Engine CLI")
    parser.add_argument("--repo-root", default=None, help="Repository root directory")
    parser.add_argument("--branch", default=None, help="Branch slug")
    parser.add_argument("--run-id", default=None, help="Run ID string")
    parser.add_argument("--state-file", default=None, help="Path to run-specific scheduler state file")
    parser.add_argument("--max-workers", type=int, default=None, help="Maximum concurrent workers")
    parser.add_argument("--max-waves", type=int, default=10, help="Maximum orchestration waves")
    parser.add_argument("--dry-run", action="store_true", help="Perform preflight check without dispatching workers")

    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    scheduler = TaskScheduler(
        repo_root=args.repo_root,
        branch_slug=args.branch,
        max_workers=args.max_workers,
        run_id=args.run_id,
        state_file=args.state_file
    )

    if args.dry_run:
        logger.info("Dry-run preflight check: loading state and validating scheduler configuration.")
        scheduler.acquire_lock()
        try:
            state = scheduler.load_state()
            logger.info(f"Dry-run successful. Run ID: {scheduler.run_id}, State file: {scheduler.state_file}")
        finally:
            scheduler.release_lock()
        return

    try:
        project_config = getattr(scheduler, "project_config", None) or load_project_config(scheduler.repo_root)
    except ProjectContractError as err:
        logger.error(f"Orchestration failed closed due to invalid/missing project contract: {err}")
        sys.exit(1)

    from scripts.autonomous_worker_runner import SubprocessWorkerExecutionAdapter
    worker_cmd = [
        sys.executable,
        "-m",
        "scripts.autonomous_worker_runner",
    ]
    worker_adapter = SubprocessWorkerExecutionAdapter(
        worker_cmd=worker_cmd
    )
    verifier = CoordinatorVerifier(repo_root=scheduler.repo_root, config=project_config)
    engine = AutonomousOrchestrationEngine(scheduler=scheduler, worker_adapter=worker_adapter, verifier=verifier)

    result = engine.run_orchestration_cycle(max_waves=args.max_waves)
    logger.info(f"Orchestration cycle completed: {result}")
    if not result.get("success", False):
        sys.exit(1)


if __name__ == "__main__":
    main()

