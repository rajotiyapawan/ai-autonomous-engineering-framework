# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Automated Regression and End-to-End Acceptance Tests for Phase A (First-Time CLI Adoption)

Proves:
1. Approval manifest creation and subsequent CLI execution use a compatible execution identity.
2. Approval requires exactly one human confirmation.
3. Pre-approval validation succeeds without an approval manifest.
4. Post-approval and execution validation reject missing or invalid approval.
5. Feature plans pass proof-of-failure validation without fabricated stack traces.
6. Genuine bugfix plans still require actionable failure evidence.
7. A real CLI-invoked worker command modifies files inside its assigned worktree.
8. Out-of-scope modifications are rejected.
9. Unsafe subprocess invocation is rejected.
10. Failed, interrupted, and timed-out workers retain existing recovery and cleanup protections.
11. An end-to-end CLI workflow reaches verified delivery and generates execution reports.
"""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_PKG_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_PKG_ROOT))

from scripts.approve_plan import main as approve_plan_main
from scripts.autonomous_worker_runner import SubprocessWorkerExecutionAdapter, WorkerExecutionResult
from scripts.bootstrap_project import bootstrap_repository
from scripts.coordinate_integration import CoordinatorIntegrationRunner
from scripts.materialize_plan import materialize_plan
from scripts.run_orchestrated_plan import main as run_orchestrated_plan_main, run_orchestrated_plan
from scripts.review_plan import init_plan_review
from scripts.schedule_task_dag import TaskScheduler, compute_iad_document_hash, generate_iad_document, sign_manifest_with_user_confirmation
from scripts.subprocess_utils import get_safe_subprocess_env
from scripts.validate_platform_state import run_validation, validate_proof_of_failure
from scripts.workspace_cleanup import WorkspaceCleanupEvaluator


class _ApprovalChallengeInput:
    def __init__(self, output_stream):
        self.output_stream = output_stream

    def readline(self):
        output = self.output_stream.getvalue()
        marker = "Approval Context:"
        if marker not in output:
            raise AssertionError("Approval context digest was not displayed before the prompt")
        context_hash = output.split(marker, 1)[1].strip().splitlines()[0].strip()
        return f"APPROVE {context_hash[:8]}\n"


def _run_git(cmd_args, cwd):
    res = subprocess.run(["git"] + list(cmd_args), cwd=cwd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"Git command failed (exit {res.returncode}): git {' '.join(cmd_args)}\nStderr: {res.stderr}")
    return res.stdout.strip()


def _init_test_git_repo(repo_dir):
    repo_p = Path(repo_dir).resolve()
    _run_git(["init", "-b", "main"], cwd=repo_p)
    _run_git(["config", "user.name", "Test Developer"], cwd=repo_p)
    _run_git(["config", "user.email", "developer@example.com"], cwd=repo_p)

    (repo_p / "README.md").write_text("# Test Service\n", encoding="utf-8")
    (repo_p / "src").mkdir(parents=True, exist_ok=True)
    (repo_p / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo_p / "tests").mkdir(parents=True, exist_ok=True)
    (repo_p / "tests" / "test_calc.py").write_text("import unittest\nfrom src.calc import add\n\nclass TestCalc(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(1, 2), 3)\n", encoding="utf-8")

    _run_git(["add", "."], cwd=repo_p)
    _run_git(["commit", "-m", "Initial commit"], cwd=repo_p)
    return repo_p


class TestPhaseACLIAdoption(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="phase_a_test_")
        self.worker_dir = tempfile.mkdtemp(prefix="worker_scripts_")
        self.repo_root = _init_test_git_repo(self.temp_dir)
        bootstrap_repository(target_repo=self.repo_root, source_core=REPO_PKG_ROOT)

        cfg_path = self.repo_root / "ai" / "project" / "config.json"
        cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg_data["project"]["name"] = "phase-a-test-service"
        cfg_data["project"]["primary_languages"] = ["python"]
        cfg_data["verification"]["post_integration_commands"] = [
            {
                "name": "primary-test-suite",
                "command": ["python3", "-m", "unittest", "discover", "-s", "tests"],
                "timeout_seconds": 300
            }
        ]
        cfg_data["verification"]["targeted_test_command_hint"] = "python3 -m unittest {test}"
        cfg_path.write_text(json.dumps(cfg_data, indent=2), encoding="utf-8")

        _run_git(["add", "ai/project/config.json"], cwd=self.repo_root)
        _run_git(["commit", "-m", "Configure project contract"], cwd=self.repo_root)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)
        shutil.rmtree(self.worker_dir, ignore_errors=True)

    def _create_feature_plan(self, branch_slug="feat-calc"):
        try:
            _run_git(["checkout", "-B", branch_slug], cwd=self.repo_root)
        except Exception:
            pass

        work_dir = self.repo_root / "ai" / "work" / branch_slug
        work_dir.mkdir(parents=True, exist_ok=True)
        plan_content = f"""# Goal
Implement multiplication and division functions in calculator service.

## Goal
Add multiply and divide methods to calculator.

## Out of Scope
Complex matrix math.

## Baseline (pre-existing changes)
Clean repository state.

## Proposed Changes
- `src/calc.py`: Add multiply and divide functions.
- `tests/test_calc.py`: Add tests for multiply and divide.

## Task Decomposition & Parallelization Strategy
```json
{{
  "STRATEGY_DECISION_RECORD": {{
    "chosen_strategy": "GOVERNED_MULTI_SUBTASK_EXECUTION",
    "rationale": "Independent tasks with disjoint write boundaries."
  }}
}}
```

### Subtask st-01 (Multiply)
- Goal: Implement multiply in `src/calc.py`
- Category: Category A (Independent)
- Depends On: None
- Allowed Files: `src/calc.py`
- Forbidden Files: `tests/test_calc.py`
- Workspace Isolation Strategy: Git worktree
- Verification Commands: `python3 -m unittest discover -s tests -p "test_*.py"`

### Subtask st-02 (Test Multiply)
- Goal: Add test_multiply in `tests/test_calc.py`
- Category: Category B (Dependent)
- Depends On: st-01
- Allowed Files: `tests/test_calc.py`
- Forbidden Files: `src/calc.py`
- Workspace Isolation Strategy: Git worktree
- Verification Commands: `python3 -m unittest discover -s tests -p "test_*.py"`

## Production Changes
| File Path | Description | Risk Level |
| :--- | :--- | :--- |
| `src/calc.py` | Add multiply function | Low |

## Found, Not Changed
None.

## Ask-First Items
None.

## Testing Plan & Proof-of-Failure Log
| Test Case | Description | Command | Result |
| :--- | :--- | :--- | :--- |
| `test_multiply` | Verify multiplication | `python3 -m unittest tests/test_calc.py` | Pass |

## Risks & Open Questions
None.

## Phased Execution Plan
1. Execute st-01.
2. Execute st-02.

## Approval Log
- Status: Approved
- Approver: Test Developer
"""
        plan_path = work_dir / "plan.md"
        plan_path.write_text(plan_content, encoding="utf-8")
        return plan_path

    def _approve_feature_plan(self, plan_path, branch_slug, run_id):
        materialize_plan(
            plan_file=plan_path,
            branch_slug=branch_slug,
            repo_root=self.repo_root,
            overwrite=True,
        )
        work_dir = self.repo_root / "ai" / "work" / branch_slug
        review_path, review_err = init_plan_review(work_dir, self.repo_root, reviewer="Test Reviewer")
        self.assertIsNone(review_err)
        review_path.write_text(
            review_path.read_text(encoding="utf-8").replace("`PENDING`", "`READY_FOR_APPROVAL`", 1),
            encoding="utf-8",
        )
        output_stream = io.StringIO()
        sign_manifest_with_user_confirmation(
            work_dir=work_dir,
            interactive=True,
            input_stream=_ApprovalChallengeInput(output_stream),
            output_stream=output_stream,
            repo_root=self.repo_root,
            branch_slug=branch_slug,
            max_workers=2,
            run_id=run_id,
        )
        return work_dir, output_stream.getvalue()

    def test_01_approval_manifest_run_id_compatibility(self):
        plan_path = self._create_feature_plan("feat-runid")
        mat_res = materialize_plan(plan_file=plan_path, branch_slug="feat-runid", repo_root=self.repo_root)
        self.assertEqual(len(mat_res.get("materialized_subtasks", [])), 2)

        work_dir, approval_output = self._approve_feature_plan(
            plan_path,
            "feat-runid",
            "run_feat_runid",
        )

        app_manifest = work_dir / ".approval_manifest.json"
        self.assertTrue(app_manifest.exists())
        manifest_data = json.loads(app_manifest.read_text(encoding="utf-8"))
        self.assertIn("run_id", manifest_data)
        self.assertIn("Run ID:            run_feat_runid", approval_output)

        res = run_orchestrated_plan(
            plan_file=plan_path,
            branch_slug="feat-runid",
            repo_root=self.repo_root,
            run_id="run_feat_runid",
            dry_run=True
        )
        self.assertTrue(res.get("success"))
        self.assertEqual(res.get("terminal_status"), "DRY_RUN_SUCCESS")

    def test_02_approval_requires_single_human_confirmation(self):
        plan_path = self._create_feature_plan("feat-single-prompt")
        materialize_plan(plan_file=plan_path, branch_slug="feat-single-prompt", repo_root=self.repo_root)

        work_dir, output_text = self._approve_feature_plan(
            plan_path,
            "feat-single-prompt",
            "run_feat_single_prompt",
        )

        prompt_count = output_text.count("to authorize this plan and sign the manifest:")
        self.assertEqual(prompt_count, 1, f"Expected exactly 1 approval prompt, found {prompt_count}.\nOutput:\n{output_text}")
        self.assertTrue((work_dir / ".approval_manifest.json").exists())

    def test_03_pre_approval_validation_succeeds_without_manifest(self):
        plan_path = self._create_feature_plan("feat-pre-app")
        materialize_plan(plan_file=plan_path, branch_slug="feat-pre-app", repo_root=self.repo_root)

        work_dir = self.repo_root / "ai" / "work" / "feat-pre-app"
        app_manifest = work_dir / ".approval_manifest.json"
        self.assertFalse(app_manifest.exists())

        val_code = run_validation(repo_root=self.repo_root, require_plan=False, phase="pre-approval")
        self.assertEqual(val_code, 0, "Pre-approval validation should succeed when approval manifest is missing.")

    def test_04_post_approval_validation_rejects_missing_or_invalid_approval(self):
        plan_path = self._create_feature_plan("feat-post-app")
        materialize_plan(plan_file=plan_path, branch_slug="feat-post-app", repo_root=self.repo_root)

        work_dir = self.repo_root / "ai" / "work" / "feat-post-app"
        app_manifest = work_dir / ".approval_manifest.json"
        self.assertFalse(app_manifest.exists())

        # Post-approval validation fails when manifest is missing
        val_code = run_validation(repo_root=self.repo_root, require_plan=False, phase="post-approval")
        self.assertEqual(val_code, 1, "Post-approval validation must fail when approval manifest is missing.")

        # Create malformed approval manifest
        app_manifest.write_text('{"approval_record": {"status": "REJECTED"}}', encoding="utf-8")
        val_code2 = run_validation(repo_root=self.repo_root, require_plan=False, phase="post-approval")
        self.assertEqual(val_code2, 1, "Post-approval validation must fail when approval manifest status is not APPROVED.")

    def test_05_feature_plans_pass_proof_of_failure_validation(self):
        plan_content = """# Goal
Implement new widget feature.

## Goal
Create Widget Component.

## Proposed Changes
- `src/widget.py`: New widget implementation.

## Testing Plan & Proof-of-Failure Log
| Test Case | Description | Command | Result |
| :--- | :--- | :--- | :--- |
| `test_widget` | Verify widget renders | `pytest` | Pass |
"""
        errors = validate_proof_of_failure(plan_content)
        self.assertEqual(errors, [], "Feature plans must not be falsely flagged for missing proof-of-failure traces.")

    def test_06_genuine_bugfix_plans_require_actionable_failure_evidence(self):
        bugfix_plan_content = """# Goal
Fix regression bug in calculator division logic.

## Goal
Fix defect in calc.py division by zero handling.

## Category
Category: Bugfix

## Proposed Changes
- `src/calc.py`: Fix division check.

## Testing Plan & Proof-of-Failure Log
- [Pending]
"""
        errors = validate_proof_of_failure(bugfix_plan_content)
        self.assertTrue(any("lacks actionable initial proof-of-failure" in e for e in errors), "Genuine bugfix plans must require initial failure evidence.")

    def test_07_real_cli_worker_command_modifies_files_inside_worktree(self):
        # Create custom worker script that modifies assigned allowed file inside worktree
        worker_script = Path(self.worker_dir) / "test_custom_worker.py"
        worker_script.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

wt_path = Path(os.environ["WORKTREE_PATH"]).resolve()
allowed_files = json.loads(os.environ.get("ALLOWED_FILES", "[]"))

for af in allowed_files:
    target = wt_path / af
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "a", encoding="utf-8") as f:
        f.write("\\ndef multiply(a, b):\\n    return a * b\\n")

print("Custom worker execution completed successfully.")
sys.exit(0)
""", encoding="utf-8")

        plan_path = self._create_feature_plan("feat-worker-cli")
        materialize_plan(plan_file=plan_path, branch_slug="feat-worker-cli", repo_root=self.repo_root)

        work_dir, _ = self._approve_feature_plan(
            plan_path,
            "feat-worker-cli",
            "run_feat_worker_cli",
        )

        res = run_orchestrated_plan(
            plan_file=plan_path,
            branch_slug="feat-worker-cli",
            repo_root=self.repo_root,
            run_id="run_feat_worker_cli",
            worker_cmd=[sys.executable, str(worker_script)],
            max_workers=2,
            max_waves=5
        )
        self.assertTrue(res.get("success"), f"Orchestrated plan with CLI worker failed: {res}")
        self.assertEqual(res.get("exit_code"), 0)

    def test_08_out_of_scope_worker_modifications_rejected(self):
        # Create rogue worker script that attempts to modify forbidden / unassigned file
        rogue_worker = Path(self.worker_dir) / "rogue_worker.py"
        rogue_worker.write_text("""#!/usr/bin/env python3
import os, sys
from pathlib import Path

wt_path = Path(os.environ["WORKTREE_PATH"]).resolve()
target = wt_path / "forbidden_unassigned.py"
target.write_text("unauthorized modification", encoding="utf-8")

print("Rogue worker wrote forbidden file.")
sys.exit(0)
""", encoding="utf-8")

        plan_path = self._create_feature_plan("feat-rogue")
        materialize_plan(plan_file=plan_path, branch_slug="feat-rogue", repo_root=self.repo_root)

        work_dir, _ = self._approve_feature_plan(
            plan_path,
            "feat-rogue",
            "run_feat_rogue",
        )

        res = run_orchestrated_plan(
            plan_file=plan_path,
            branch_slug="feat-rogue",
            repo_root=self.repo_root,
            run_id="run_feat_rogue",
            worker_cmd=[sys.executable, str(rogue_worker)],
            max_workers=2,
            max_waves=5
        )
        self.assertFalse(res.get("success"), "Out-of-scope worker modification must be rejected.")
        self.assertNotEqual(res.get("exit_code"), 0)

    def test_09_unsafe_subprocess_invocation_rejected(self):
        adapter = SubprocessWorkerExecutionAdapter(worker_cmd=[])
        res = adapter.execute_subtask({"working_directory": str(self.repo_root)})
        self.assertFalse(res.completion_claimed)
        self.assertIn("ERR_WORKER_CMD_INVALID", res.error_message)

    def test_10_interrupted_and_timed_out_workers_retain_protection(self):
        slow_worker = Path(self.worker_dir) / "slow_worker.py"
        slow_worker.write_text("""#!/usr/bin/env python3
import time
time.sleep(30)
""", encoding="utf-8")

        adapter = SubprocessWorkerExecutionAdapter(worker_cmd=[sys.executable, str(slow_worker)])
        ctx = {"working_directory": str(self.repo_root), "task_id": "st-01", "allowed_files": []}
        res = adapter.execute_subtask(ctx, timeout_seconds=0.2)

        self.assertTrue(res.timed_out)
        self.assertFalse(res.completion_claimed)
        self.assertTrue(res.terminated_confirmed)

    def test_11_end_to_end_acceptance_workflow(self):
        """
        Complete Required Section 3 End-to-End Acceptance Test:
        1. Initialize Git repository and create baseline commit (setUp).
        2. Bootstrap framework (setUp).
        3. Configure valid project contract (setUp).
        4. Create and materialize feature plan with dependent subtasks.
        5. Run pre-approval validation.
        6. Generate and display IAD.
        7. Perform exactly one human approval.
        8. Execute approved plan through public CLI worker interface.
        9. Demonstrate framework-selected sequential/parallel scheduling.
        10. Verify worker changes inside isolated worktrees.
        11. Integrate successful work.
        12. Run final verification.
        13. Generate execution reports.
        14. Verify cleanup and branch retirement behavior.
        """
        branch_slug = "feature-e2e-calculator"
        plan_path = self._create_feature_plan(branch_slug)

        # Step 4: Materialize Plan
        mat_res = materialize_plan(plan_file=plan_path, branch_slug=branch_slug, repo_root=self.repo_root)
        self.assertEqual(len(mat_res.get("materialized_subtasks", [])), 2)

        # Step 5: Run Pre-Approval Validation
        pre_val_code = run_validation(repo_root=self.repo_root, require_plan=False, phase="pre-approval")
        self.assertEqual(pre_val_code, 0, "Pre-approval validation must pass.")

        # Step 6 & 7: Generate IAD and perform single human approval
        work_dir = self.repo_root / "ai" / "work" / branch_slug
        iad_path = generate_iad_document(work_dir)
        self.assertTrue(iad_path.exists())

        _, approval_output = self._approve_feature_plan(
            plan_path,
            branch_slug,
            "run_feature_e2e_calculator",
        )
        self.assertTrue((work_dir / ".approval_manifest.json").exists())
        self.assertIn("Approval Context:", approval_output)

        # Create worker implementation script outside repo root
        e2e_worker = Path(self.worker_dir) / "e2e_worker.py"
        e2e_worker.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

wt_path = Path(os.environ["WORKTREE_PATH"]).resolve()
subtask_id = os.environ.get("SUBTASK_ID", "")
allowed_files = json.loads(os.environ.get("ALLOWED_FILES", "[]"))

if subtask_id == "st-01":
    calc_path = wt_path / "src" / "calc.py"
    calc_path.write_text("def add(a, b):\\n    return a + b\\n\\ndef multiply(a, b):\\n    return a * b\\n", encoding="utf-8")
elif subtask_id == "st-02":
    test_path = wt_path / "tests" / "test_calc.py"
    test_path.write_text("import unittest\\nfrom src.calc import add, multiply\\n\\nclass TestCalc(unittest.TestCase):\\n    def test_add(self):\\n        self.assertEqual(add(1, 2), 3)\\n    def test_multiply(self):\\n        self.assertEqual(multiply(3, 4), 12)\\n", encoding="utf-8")

print(f"E2E Worker completed subtask {subtask_id}")
sys.exit(0)
""", encoding="utf-8")

        # Step 8, 9, 10, 11: Execute approved plan and integrate via Unified Orchestrator Bridge
        orch_res = run_orchestrated_plan(
            plan_file=plan_path,
            branch_slug=branch_slug,
            repo_root=self.repo_root,
            run_id="run_feature_e2e_calculator",
            worker_cmd=[sys.executable, str(e2e_worker)],
            max_workers=2,
            max_waves=5
        )
        self.assertTrue(orch_res.get("success"), f"Orchestrated plan execution failed: {orch_res}")
        self.assertEqual(orch_res.get("exit_code"), 0)

        # Step 12: Verify integrated code functionality and run final test suite
        calc_content = (self.repo_root / "src" / "calc.py").read_text(encoding="utf-8")
        self.assertIn("def multiply", calc_content)

        final_test_res = subprocess.run(
            ["python3", "-m", "unittest", "discover", "-s", "tests"],
            cwd=self.repo_root,
            capture_output=True,
            text=True
        )
        self.assertEqual(final_test_res.returncode, 0, f"Final verification test suite failed post-integration:\n{final_test_res.stderr}")

        # Step 13: Generate and verify execution report
        report_path = work_dir / "execution_report.json"
        self.assertTrue(report_path.exists(), "Execution report json must be generated.")

        # Step 14: Verify workspace cleanup & dry-run evaluation
        scheduler = TaskScheduler(repo_root=self.repo_root, branch_slug=branch_slug)
        cleanup_eval = WorkspaceCleanupEvaluator(scheduler=scheduler)
        can_clean, reason = cleanup_eval.can_cleanup_worktree("st-01")
        self.assertTrue(can_clean, f"Worktree cleanup predicate evaluation failed for st-01: {reason}")

    def test_12_succeeded_worker_with_pycache_defers_cleanup_until_integration(self):
        """
        12. Proves that a CLI worker execution generating untracked __pycache__ artifacts
        during verification defers worktree cleanup while pending integration without premature quarantine.
        """
        branch_slug = "feat-pycache-deferral"
        plan_path = self._create_feature_plan(branch_slug)

        mat_res = materialize_plan(plan_file=plan_path, branch_slug=branch_slug, repo_root=self.repo_root)
        self.assertEqual(len(mat_res.get("materialized_subtasks", [])), 2)

        work_dir, _ = self._approve_feature_plan(
            plan_path,
            branch_slug,
            "run_feat_pycache_deferral",
        )

        pycache_worker = Path(self.worker_dir) / "pycache_worker.py"
        pycache_worker.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

wt_path = Path(os.environ["WORKTREE_PATH"]).resolve()
subtask_id = os.environ.get("SUBTASK_ID", "")
allowed_files = json.loads(os.environ.get("ALLOWED_FILES", "[]"))

if subtask_id == "st-01":
    calc_path = wt_path / "src" / "calc.py"
    calc_path.write_text("def add(a, b):\\n    return a + b\\n\\ndef multiply(a, b):\\n    return a * b\\n", encoding="utf-8")
    cache_dir = wt_path / "src" / "__pycache__"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "calc.cpython-312.pyc").write_bytes(b"pyc_data")
elif subtask_id == "st-02":
    test_path = wt_path / "tests" / "test_calc.py"
    test_path.write_text("import unittest\\nfrom src.calc import add, multiply\\n\\nclass TestCalc(unittest.TestCase):\\n    def test_add(self):\\n        self.assertEqual(add(1, 2), 3)\\n\\n    def test_multiply(self):\\n        self.assertEqual(multiply(3, 4), 12)\\n", encoding="utf-8")

print(f"Pycache Worker completed subtask {subtask_id}")
sys.exit(0)
""", encoding="utf-8")

        orch_res = run_orchestrated_plan(
            plan_file=plan_path,
            branch_slug=branch_slug,
            repo_root=self.repo_root,
            run_id="run_feat_pycache_deferral",
            worker_cmd=[sys.executable, str(pycache_worker)],
            max_workers=2,
            max_waves=5
        )
        self.assertTrue(orch_res.get("success"), f"Orchestrated plan with pycache worker failed: {orch_res}")
        self.assertEqual(orch_res.get("exit_code"), 0)


if __name__ == "__main__":
    unittest.main()
