# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Engineering Platform v2.0 — Phase 5 Autonomous End-to-End Orchestration Engine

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
        self.cleaner = WorkspaceCleaner(scheduler=scheduler)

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

        res = self.run_orchestration_cycle(max_waves=max_waves)
        self.scheduler.acquire_lock()
        try:
            state = self.scheduler.load_state()
            t_states = state.get("task_states", {})
            for tid, t_info in t_states.items():
                if t_info.get("internal_state") == "VERIFIED_INTEGRATED" and t_info.get("cleanup_status") not in ["CLEANUP_COMPLETED", "CLEANUP_IN_PROGRESS"]:
                    can_clean, _ = self.cleaner.evaluator.can_cleanup_worktree(tid, state=state, require_operator_auth=True)
                    if can_clean:
                        self.cleaner.cleanup_workspace(tid)
        except Exception as ce:
            logger.warning(f"Exception during autonomous cleanup check: {ce}")
        finally:
            self.scheduler.release_lock()
        return res

    def run_orchestration_cycle(self, max_waves: int = 10) -> Dict[str, Any]:
        """
        Executes autonomous orchestration cycles up to max_waves or until termination.
        Returns execution outcome dictionary.
        """
        # 0. Execute recovery for interrupted subtasks, integrations, verifications, and cleanups
        self.scheduler.acquire_lock()
        try:
            try:
                self.worker_runner.recover_interrupted_subtasks()
                self.integration_runner.recover_interrupted_integrations()
                self.integration_runner.recover_interrupted_verifications()
                self.cleaner.recover_interrupted_cleanups()
            except Exception as re:
                logger.warning(f"Exception during orchestration recovery: {re}")
        finally:
            self.scheduler.release_lock()

        waves_executed = 0
        all_processed_tasks = []

        for wave in range(max_waves):
            waves_executed += 1

            self.scheduler.acquire_lock()
            try:
                # 1. Schedule next wave / poll ready queue
                wave_state = self.scheduler.schedule_next_wave()
                ready_queue = wave_state.get("ready_queue", [])
                blocked_queue = wave_state.get("blocked_queue", [])
                internal_states = wave_state.get("task_states", {})

                # Check if pipeline is terminal (no ready tasks and no running/in-progress tasks)
                active_tasks = [
                    t_id for t_id, info in internal_states.items()
                    if info.get("internal_state") in ["READY", "DISPATCHED", "IN_PROGRESS", "COMMITTED", "INTEGRATING", "INTEGRATED"]
                ]

                if not ready_queue and not active_tasks:
                    self.reporter.generate_and_persist_reports()
                    return {
                        "success": True,
                        "waves_executed": waves_executed,
                        "terminal_status": "COMPLETED_OR_BLOCKED",
                        "task_states": internal_states,
                    }
            finally:
                self.scheduler.release_lock()

            # 2. Run worker execution cycle for ready queue (outside coarse main-thread lock)
            worker_results = self.worker_runner.run_cycle()
            for wr in worker_results:
                if wr.get("task_id") not in all_processed_tasks:
                    all_processed_tasks.append(wr.get("task_id"))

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
                if has_needs_review:
                    return {
                        "success": False,
                        "waves_executed": waves_executed,
                        "terminal_status": "NEEDS_REVIEW",
                        "integration_report": int_report.to_dict(),
                        "task_states": self.scheduler.load_state().get("task_states", {}),
                    }
            finally:
                self.scheduler.release_lock()

        self.scheduler.acquire_lock()
        try:
            self.reporter.generate_and_persist_reports()
            return {
                "success": True,
                "waves_executed": waves_executed,
                "terminal_status": "MAX_WAVES_REACHED",
                "task_states": self.scheduler.load_state().get("task_states", {}),
            }
        finally:
            self.scheduler.release_lock()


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

