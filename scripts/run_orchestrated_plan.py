# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Engineering Platform v2.2.0 — Unified Orchestrator Execution Bridge

Connects Plan Materializer, SubprocessWorkerExecutionAdapter,
TaskScheduler DAG Engine, Trusted Approval Validator/Claim, Coordinator Integration,
Project Integration Contract (`ai/project/config.json`), and Execution Reporter
into a single production CLI entrypoint.
"""

import argparse
import json
import logging
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional

REPO_PKG_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_PKG_ROOT))

from scripts.autonomous_orchestration_engine import AutonomousOrchestrationEngine, get_incomplete_task_ids
from scripts.autonomous_worker_runner import SubprocessWorkerExecutionAdapter, WorkerExecutionAdapter
from scripts.coordinate_integration import CoordinatorVerifier
from scripts.materialize_plan import (
    PlanMaterializerError,
    find_repo_root,
    materialize_plan,
    validate_branch_slug,
)
from scripts.project_contract import ProjectContractError, load_project_config, resolve_verification_commands
from scripts.schedule_task_dag import (
    TaskScheduler,
)

logger = logging.getLogger(__name__)


class OrchestratorBridgeError(ValueError):
    """
    Raised when bridge execution fails closed.
    """
    pass


def run_orchestrated_plan(
    plan_file: Path,
    branch_slug: str,
    repo_root: Optional[Path] = None,
    run_id: Optional[str] = None,
    max_workers: Optional[int] = None,
    max_waves: int = 10,
    overwrite: bool = True,
    dry_run: bool = False,
    worker_cmd: Optional[Any] = None,
    worker_adapter: Optional[WorkerExecutionAdapter] = None,
    verifier: Optional[CoordinatorVerifier] = None,
    verifier_commands: Optional[List[List[str]]] = None,
    **_legacy_compatibility_options: Any,
) -> Dict[str, Any]:
    """
    Main entrypoint for Unified Orchestrator Execution Bridge.
    Validates project contract (`ai/project/config.json`), materializes the plan,
    initializes TaskScheduler, validates and claims an existing human approval,
    and executes AutonomousOrchestrationEngine cycles. It never signs or prompts.
    """
    plan_path = Path(plan_file).resolve()
    if not plan_path.exists() or not plan_path.is_file():
        return {
            "success": False,
            "error": f"ERR_PLAN_NOT_FOUND: Plan file '{plan_file}' does not exist.",
            "exit_code": 1,
        }

    try:
        clean_branch = validate_branch_slug(branch_slug)
    except PlanMaterializerError as e:
        return {
            "success": False,
            "error": str(e),
            "exit_code": 1,
        }

    root = (repo_root or find_repo_root(plan_path)).resolve()

    # Step 0: Fail-closed Project Contract & Verification Resolution
    try:
        project_config = load_project_config(root)
        if verifier is None and verifier_commands is None:
            resolve_verification_commands(project_config)
    except ProjectContractError as e:
        return {
            "success": False,
            "error": str(e),
            "exit_code": 1,
        }

    resolved_max_workers = max_workers if max_workers is not None else project_config.worktree.max_workers

    # Step 0.5: Deterministic Execution-Mode Dispatch
    import re as _re
    plan_text = plan_path.read_text(encoding="utf-8")
    raw_strategy = _re.search(
        r"(?:selected_strategy|Execution Strategy)\s*:\s*`?([A-Za-z0-9_]+)`?",
        plan_text,
    )
    if raw_strategy:
        execution_mode = raw_strategy.group(1)
        if execution_mode not in ("DIRECT_SEQUENTIAL", "GOVERNED_MULTI_SUBTASK_EXECUTION"):
            return {
                "success": False,
                "error": f"ERR_EXECUTION_MODE_UNKNOWN: Unsupported execution mode '{execution_mode}'.",
                "exit_code": 1,
            }
    else:
        execution_mode = "GOVERNED_MULTI_SUBTASK_EXECUTION"

    if execution_mode == "DIRECT_SEQUENTIAL":
        approval_manifest_path = root / "ai" / "work" / clean_branch / ".approval_manifest.json"
        if not approval_manifest_path.exists():
            return {
                "success": False,
                "error": "ERR_APPROVAL_MANIFEST_MISSING: DIRECT_SEQUENTIAL execution requires an existing human-approved manifest (.approval_manifest.json).",
                "exit_code": 1,
            }
        effective_run_id = run_id
        if effective_run_id is None:
            try:
                existing_manifest = json.loads(approval_manifest_path.read_text(encoding="utf-8"))
                manifest_run_id = existing_manifest.get("run_id")
                if isinstance(manifest_run_id, str) and manifest_run_id:
                    effective_run_id = manifest_run_id
            except Exception:
                effective_run_id = None
        scheduler = TaskScheduler(
            repo_root=root,
            branch_slug=clean_branch,
            max_workers=resolved_max_workers,
            run_id=effective_run_id,
            project_config=project_config,
        )
        _, approval_error = scheduler.claim_approval_manifest()
        if approval_error:
            return {
                "success": False,
                "error": approval_error,
                "exit_code": 1,
            }
        return {
            "success": True,
            "execution_mode": "DIRECT_SEQUENTIAL",
            "approved": True,
            "terminal_status": "READY_FOR_SEQUENTIAL_EXECUTION",
            "exit_code": 0,
        }

    # Step 1: Materialize Plan (GOVERNED_MULTI_SUBTASK_EXECUTION)
    try:
        mat_res = materialize_plan(
            plan_file=plan_path,
            branch_slug=clean_branch,
            repo_root=root,
            overwrite=overwrite,
        )
    except PlanMaterializerError as e:
        return {
            "success": False,
            "error": str(e),
            "exit_code": 1,
        }
    except Exception as e:
        return {
            "success": False,
            "error": f"ERR_PLAN_MATERIALIZATION_FAILED: {e}",
            "exit_code": 1,
        }

    # Step 2: Initialize Scheduler
    try:
        effective_run_id = run_id
        approval_manifest_path = root / "ai" / "work" / clean_branch / ".approval_manifest.json"
        if effective_run_id is None and approval_manifest_path.exists():
            try:
                existing_manifest = json.loads(approval_manifest_path.read_text(encoding="utf-8"))
                manifest_run_id = existing_manifest.get("run_id")
                if isinstance(manifest_run_id, str) and manifest_run_id:
                    effective_run_id = manifest_run_id
            except Exception:
                effective_run_id = None

        scheduler = TaskScheduler(
            repo_root=root,
            branch_slug=clean_branch,
            max_workers=resolved_max_workers,
            run_id=effective_run_id,
            project_config=project_config,
        )
    except Exception as e:
        return {
            "success": False,
            "error": f"ERR_SCHEDULER_INIT_FAILED: {e}",
            "exit_code": 1,
        }

    # Step 3: Handle Dry Run
    if dry_run:
        return {
            "success": True,
            "branch_slug": clean_branch,
            "terminal_status": "DRY_RUN_SUCCESS",
            "materialized_subtasks": mat_res.get("materialized_subtasks", []),
            "work_dir": str(scheduler.work_dir),
            "exit_code": 0,
        }

    # Step 4: Validate and atomically claim the existing human approval.
    if not approval_manifest_path.exists():
        return {
            "success": False,
            "error": "ERR_APPROVAL_MANIFEST_MISSING: Run orchestration requires an existing human-approved manifest.",
            "exit_code": 2,
        }

    try:
        _, approval_error = scheduler.claim_approval_manifest()
    except Exception as e:
        approval_error = f"ERR_APPROVAL_CLAIM_FAILED: {e}"
    if approval_error:
        return {
            "success": False,
            "error": approval_error,
            "exit_code": 2,
        }

    # Step 5: Validate and Require Implementation Worker Configuration
    resolved_worker_cmd = None
    if worker_adapter is None:
        if worker_cmd is not None:
            if isinstance(worker_cmd, str):
                from scripts.subprocess_utils import split_command_args
                resolved_worker_cmd = split_command_args(worker_cmd)
            elif isinstance(worker_cmd, (list, tuple)):
                resolved_worker_cmd = [str(x) for x in worker_cmd if str(x).strip()]
            if not resolved_worker_cmd:
                return {
                    "success": False,
                    "error": "ERR_WORKER_CMD_INVALID: Worker command array cannot be empty.",
                    "exit_code": 1,
                }
        elif project_config.worker and project_config.worker.worker_cmd:
            resolved_worker_cmd = list(project_config.worker.worker_cmd)
        else:
            return {
                "success": False,
                "error": "ERR_WORKER_CMD_MISSING: Implementation-capable worker command (--worker-cmd, project config worker.worker_cmd, or worker_adapter) is required for autonomous plan execution.",
                "exit_code": 1,
            }
        adapter = SubprocessWorkerExecutionAdapter(worker_cmd=resolved_worker_cmd)
    else:
        adapter = worker_adapter

    # Step 6: Initialize Verifier
    if verifier is None:
        if verifier_commands is not None:
            active_verifier = CoordinatorVerifier(repo_root=root, config=project_config, override_commands=verifier_commands)
        else:
            active_verifier = CoordinatorVerifier(repo_root=root, config=project_config)
    else:
        active_verifier = verifier

    # Step 6: Initialize and Execute Orchestration Engine
    try:
        engine = AutonomousOrchestrationEngine(
            scheduler=scheduler,
            worker_adapter=adapter,
            verifier=active_verifier,
        )
        orch_res = engine.run_orchestration_cycle(max_waves=max_waves)

        # Evaluate task_states for failed, blocked, or needs_review tasks
        task_states = orch_res.get("task_states")
        if not isinstance(task_states, dict):
            scheduler.acquire_lock()
            try:
                task_states = scheduler.load_state().get("task_states", {})
            finally:
                scheduler.release_lock()
        has_blocked_preflight = any(
            info.get("internal_state") == "BLOCKED" and "ERR_PREFLIGHT_BASELINE_DIRTY" in str(info.get("preflight_blocked_reason", ""))
            for info in task_states.values()
        )
        has_failed = any(
            info.get("internal_state") in ["FAILED", "NEEDS_REVIEW", "BLOCKED", "UNKNOWN_TERMINATION", "CANCELLED"]
            or info.get("verification_passed") is False
            for info in task_states.values()
        )
        incomplete_task_ids = get_incomplete_task_ids(task_states)
        has_failed = has_failed or bool(incomplete_task_ids)

        orch_res["materialized_subtasks"] = mat_res.get("materialized_subtasks", [])
        orch_res["branch_slug"] = clean_branch
        orch_res["work_dir"] = str(scheduler.work_dir)

        if has_blocked_preflight:
            blocked_reasons = [info.get("preflight_blocked_reason", "") for info in task_states.values() if info.get("internal_state") == "BLOCKED"]
            reason_str = blocked_reasons[0] if blocked_reasons else "ERR_PREFLIGHT_BASELINE_DIRTY"
            orch_res["success"] = False
            orch_res["terminal_status"] = "BLOCKED"
            orch_res["error"] = f"ERR_PREFLIGHT_BASELINE_DIRTY: Main workspace contains uncommitted developer modifications in candidate Allowed Files paths. Autonomous worker dispatch blocked: {reason_str}"
            orch_res["exit_code"] = 3
        elif orch_res.get("success", False) and not has_failed:
            orch_res["success"] = True
            orch_res["exit_code"] = 0
        else:
            orch_res["success"] = False
            if orch_res.get("terminal_status") != "MAX_WAVES_REACHED":
                orch_res["terminal_status"] = "NEEDS_REVIEW"
            if incomplete_task_ids and not orch_res.get("error"):
                orch_res["error"] = (
                    "ERR_INCOMPLETE_DELIVERY: "
                    f"{len(incomplete_task_ids)} task(s) incomplete: "
                    f"{', '.join(incomplete_task_ids)}"
                )
            orch_res["incomplete_task_ids"] = incomplete_task_ids
            orch_res["exit_code"] = 3

        return orch_res

    except Exception as e:
        logger.error(f"Orchestration engine exception: {e}")
        err_payload: Dict[str, Any] = {
            "success": False,
            "error": f"ERR_ORCHESTRATION_ENGINE_EXCEPTION: {e}",
            "terminal_status": "ENGINE_EXCEPTION",
            "exit_code": 3,
            "branch_slug": clean_branch,
            "work_dir": str(scheduler.work_dir),
            "materialized_subtasks": mat_res.get("materialized_subtasks", []),
        }
        try:
            scheduler.acquire_lock()
            try:
                err_payload["task_states"] = scheduler.load_state().get("task_states", {})
            finally:
                scheduler.release_lock()
        except Exception:
            pass
        return err_payload


def main(argv=None):
    """
    CLI entry point for Unified Orchestrator Execution Bridge.
    """
    parser = argparse.ArgumentParser(description="Unified Orchestrator Execution Bridge")
    parser.add_argument("--plan-file", required=True, help="Path to approved implementation plan Markdown file")
    parser.add_argument("--branch", required=True, help="Target branch slug (e.g., feature-slug)")
    parser.add_argument("--repo-root", default=None, help="Repository root directory")
    parser.add_argument("--run-id", required=True, help="Existing approval-bound Run ID")
    parser.add_argument("--max-workers", type=int, default=None, help="Maximum concurrent workers (defaults to project config)")
    parser.add_argument("--max-waves", type=int, default=10, help="Maximum orchestration waves")
    parser.add_argument("--worker-cmd", nargs="+", default=None, help="Custom worker command array to execute subtasks in isolated worktree")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing materialized subtask plans")
    parser.add_argument("--dry-run", action="store_true", help="Perform plan materialization and preflight without worker dispatch")

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    res = run_orchestrated_plan(
        plan_file=Path(args.plan_file),
        branch_slug=args.branch,
        repo_root=Path(args.repo_root) if args.repo_root else None,
        run_id=args.run_id,
        max_workers=args.max_workers,
        max_waves=args.max_waves,
        worker_cmd=args.worker_cmd,
        overwrite=args.overwrite,
        dry_run=args.dry_run,
    )

    if res.get("success", False):
        logger.info(f"Orchestrated plan execution completed successfully: {res.get('terminal_status')}")
        print(f"Success: Orchestration completed ({res.get('terminal_status')})")
        sys.exit(res.get("exit_code", 0))
    else:
        logger.error(f"Orchestrated plan execution failed: {res.get('error') or res.get('terminal_status')}")
        print(f"Error: {res.get('error') or res.get('terminal_status')}", file=sys.stderr)
        sys.exit(res.get("exit_code", 3))


if __name__ == "__main__":
    main()
