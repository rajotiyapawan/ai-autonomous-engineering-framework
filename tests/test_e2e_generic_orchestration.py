# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Phase 2B End-to-End Tests: Empty-Repository Bootstrap & Generic Non-Android Orchestration.

Verifies:
1. Empty-repository bootstrap from `templates/project/` fails closed until verification commands
   and project integration settings are explicitly configured.
2. Full non-Android Python multi-wave autonomous orchestration (plan materialization -> signed IAD
   -> isolated Git worktrees -> sanitized subprocess worker execution -> PREPARE/FINALIZE handoff
   -> DAG dependency unlocking -> coordinator --no-ff merge -> real CoordinatorVerifier unittest
   verification -> execution reports -> operator-authorized workspace cleanup).
"""

import json
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.autonomous_worker_runner import SubprocessWorkerExecutionAdapter
from scripts.materialize_plan import materialize_plan
from scripts.project_contract import (
    ProjectContractError,
    load_project_config,
    resolve_verification_commands,
)
from scripts.run_orchestrated_plan import run_orchestrated_plan
from scripts.review_plan import init_plan_review
from scripts.schedule_task_dag import TaskScheduler, sign_manifest_with_user_confirmation
from scripts.validate_platform_state import run_validation, validate_subtask_plan_file
from scripts.workspace_cleanup import WorkspaceCleaner


class _ApprovalChallengeInput:
    def __init__(self, output_stream):
        self.output_stream = output_stream

    def readline(self):
        output = self.output_stream.getvalue()
        marker = "Approval Context:"
        context_hash = output.split(marker, 1)[1].strip().splitlines()[0].strip()
        return f"APPROVE {context_hash[:8]}\n"


def _approve_plan(plan_file: Path, repo_dir: Path, branch: str, run_id: str) -> None:
    materialize_plan(
        plan_file=plan_file,
        branch_slug=branch,
        repo_root=repo_dir,
        overwrite=True,
    )
    work_dir = repo_dir / "ai" / "work" / branch
    review_path, review_err = init_plan_review(work_dir, repo_dir, reviewer="Test Reviewer")
    assert review_err is None and review_path is not None, review_err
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
        repo_root=repo_dir,
        branch_slug=branch,
        max_workers=2,
        run_id=run_id,
    )


def _copy_schemas(target_repo: Path) -> None:
    src_schemas = REPO_ROOT / "ai" / "core" / "schemas"
    dst_schemas = target_repo / "ai" / "core" / "schemas"
    dst_schemas.mkdir(parents=True, exist_ok=True)
    for schema_file in src_schemas.glob("*.schema.json"):
        shutil.copy2(schema_file, dst_schemas / schema_file.name)


def _copy_project_templates(target_repo: Path) -> None:
    src_templates = REPO_ROOT / "templates" / "project"
    dst_project = target_repo / "ai" / "project"
    if dst_project.exists():
        shutil.rmtree(dst_project)
    shutil.copytree(src_templates, dst_project)


def _seed_canonical_governance_files(target_repo: Path) -> None:
    for rel in (
        "AI_RULES.md",
        "PLATFORM.md",
        "ai/core/orchestrator.md",
        "ai/core/context.md",
        "ai/core/safety.md",
        "ai/core/production-code.md",
        "ai/core/definition-of-done.md",
    ):
        target = target_repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.write_text(f"# {target.name}\n", encoding="utf-8")


def _git(repo_dir: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    )


class TestGenericNonAndroidE2E(unittest.TestCase):
    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp(prefix="e2e_generic_orch_")).resolve()

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _init_git_repo(self, repo_dir: Path, branch: str = "main", allow_empty: bool = False) -> None:
        repo_dir.mkdir(parents=True, exist_ok=True)
        _git(repo_dir, "init")
        _git(repo_dir, "config", "user.name", "E2E Test Coordinator")
        _git(repo_dir, "config", "user.email", "e2e-test@example.com")
        _git(repo_dir, "checkout", "-B", branch)
        if allow_empty:
            _git(repo_dir, "commit", "--allow-empty", "-m", "Empty baseline commit")

    def test_01_empty_repo_bootstrap_and_fail_closed_template_guard(self):
        """
        Empty-repo bootstrap:
        1) Copying templates/project/ into an empty repo fails closed until configured.
        2) Configuring valid Python paths/commands and docs passes contract + platform validation.
        """
        repo_dir = self.tmpdir / "empty_repo"
        self._init_git_repo(repo_dir, branch="main", allow_empty=True)

        _copy_schemas(repo_dir)
        _copy_project_templates(repo_dir)

        # Unconfigured template must load schema structure or fail closed on placeholder commands
        cfg = load_project_config(repo_dir, verify_docs=True)
        with self.assertRaises(ProjectContractError) as ctx:
            resolve_verification_commands(cfg)
        self.assertEqual(ctx.exception.code, "ERR_VERIFICATION_COMMAND_PLACEHOLDER")

        # Full platform validation must fail closed (exit code 1)
        self.assertEqual(run_validation(repo_root=repo_dir), 1)

        # Orchestration bridge must fail closed before running anything
        plan_dir = repo_dir / "ai" / "work" / "bootstrap-check"
        plan_dir.mkdir(parents=True, exist_ok=True)
        plan_file = plan_dir / "plan.md"
        plan_file.write_text(
            """# Implementation Plan

## Proposed Changes

### Subtask st-01 (Create Module)
- Category: Category A (Independent)
- Depends On: None
- Allowed Files: src/app.py
- Verification Commands:
  - python3 -c "print('ok')"
""",
            encoding="utf-8",
        )
        bridge_res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug="bootstrap-check",
            repo_root=repo_dir,
        )
        self.assertFalse(bridge_res["success"])
        self.assertEqual(bridge_res["exit_code"], 1)
        self.assertIn("ERR_VERIFICATION_COMMAND_PLACEHOLDER", bridge_res["error"])

        # Configure repository for a real Python project
        (repo_dir / "src").mkdir(exist_ok=True)
        (repo_dir / "tests").mkdir(exist_ok=True)
        (repo_dir / "src" / "__init__.py").write_text("", encoding="utf-8")
        (repo_dir / "tests" / "__init__.py").write_text("", encoding="utf-8")

        cfg_path = repo_dir / "ai" / "project" / "config.json"
        cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg_data["project"]["name"] = "generic-python-starter"
        cfg_data["project"]["primary_languages"] = ["python"]
        cfg_data["project"]["build_system"] = "python-unittest"
        cfg_data["paths"]["default_forbidden_paths"] = ["secrets/"]
        cfg_data["verification"]["post_integration_commands"] = [
            {
                "name": "python-unittest",
                "command": [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-v"],
                "timeout_seconds": 60,
            }
        ]
        cfg_data["verification"]["targeted_test_command_hint"] = f"{sys.executable} -B -m unittest <module>"
        cfg_path.write_text(json.dumps(cfg_data, indent=2), encoding="utf-8")

        loaded = load_project_config(repo_dir, verify_docs=True)
        resolved_cmds = resolve_verification_commands(loaded)
        self.assertEqual(len(resolved_cmds), 1)
        self.assertEqual(resolved_cmds[0].name, "python-unittest")
        self.assertEqual(run_validation(repo_root=repo_dir), 0)

    def test_02_generic_non_android_multi_wave_e2e_orchestration(self):
        """
        Full multi-wave generic Python E2E orchestration:
        Wave 1: st-01 implements src/calc.py -> commit -> merge -> CoordinatorVerifier passes.
        Wave 2: st-02 (depends on st-01) adds tests/test_calc.py -> commit -> merge -> real unittest suite passes.
        Reports & Cleanup: ExecutionReporter writes reports; WorkspaceCleaner enforces operator auth before cleanup.
        """
        repo_dir = self.tmpdir / "python_calc_repo"
        branch = "feature-calc"
        self._init_git_repo(repo_dir, branch=branch)
        _copy_schemas(repo_dir)
        _copy_project_templates(repo_dir)
        _seed_canonical_governance_files(repo_dir)

        (repo_dir / "src").mkdir(exist_ok=True)
        (repo_dir / "tests").mkdir(exist_ok=True)
        (repo_dir / "src" / "__init__.py").write_text("", encoding="utf-8")
        (repo_dir / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (repo_dir / "tests" / "test_smoke.py").write_text(
            """import unittest


class SmokeTest(unittest.TestCase):
    def test_smoke(self):
        self.assertEqual(1 + 1, 2)
""",
            encoding="utf-8",
        )

        cfg_path = repo_dir / "ai" / "project" / "config.json"
        cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg_data["project"]["name"] = "generic-python-calc"
        cfg_data["project"]["default_branch"] = branch
        cfg_data["project"]["primary_languages"] = ["python"]
        cfg_data["project"]["build_system"] = "python-unittest"
        cfg_data["paths"]["default_forbidden_paths"] = ["secrets/"]
        cfg_data["verification"]["post_integration_commands"] = [
            {
                "name": "python-unittest",
                "command": [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-v"],
                "timeout_seconds": 120,
            }
        ]
        cfg_data["verification"]["targeted_test_command_hint"] = f"{sys.executable} -B -m unittest <module>"
        cfg_data["worktree"]["strategy"] = "sibling"
        cfg_data["worktree"]["branch_prefix"] = "worktree"
        cfg_data["worktree"]["max_workers"] = 2
        cfg_data["worktree"]["cleanup_require_operator_auth"] = True
        cfg_path.write_text(json.dumps(cfg_data, indent=2), encoding="utf-8")

        _git(repo_dir, "add", ".")
        _git(repo_dir, "commit", "-m", "Initial generic Python repository baseline")

        # Validate platform state before starting
        self.assertEqual(run_validation(repo_root=repo_dir), 0)

        # Create external worker script (runs inside assigned Git worktree via SubprocessWorkerExecutionAdapter)
        helper_dir = self.tmpdir / "worker_bin"
        helper_dir.mkdir(parents=True, exist_ok=True)
        worker_script = helper_dir / "worker.py"
        worker_script.write_text(
            """import os
import sys
from pathlib import Path

task_id = os.environ.get("SUBTASK_ID", "")
wt_path = Path(os.environ["WORKTREE_PATH"]).resolve()
cwd = Path.cwd().resolve()

assert cwd == wt_path, f"Worker cwd {cwd} != worktree {wt_path}"
assert "ORCHESTRATOR_USER_APPROVAL_TOKEN" not in os.environ, "Approval secret leaked into worker env!"

if task_id == "st-01":
    (wt_path / "src" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\\n"
        "    return a + b\\n\\n"
        "def sub(a: int, b: int) -> int:\\n"
        "    return a - b\\n",
        encoding="utf-8",
    )
elif task_id == "st-02":
    assert (wt_path / "src" / "calc.py").exists(), "Dependent task st-02 must inherit src/calc.py from coordinator HEAD"
    (wt_path / "tests" / "test_calc.py").write_text(
        "import unittest\\n"
        "from src.calc import add, sub\\n\\n"
        "class TestCalc(unittest.TestCase):\\n"
        "    def test_add(self):\\n"
        "        self.assertEqual(add(2, 3), 5)\\n\\n"
        "    def test_sub(self):\\n"
        "        self.assertEqual(sub(9, 4), 5)\\n",
        encoding="utf-8",
    )
else:
    sys.stderr.write(f"Unknown task_id: {task_id}\\n")
    sys.exit(2)

print(f"Completed {task_id} in {cwd}")
""",
            encoding="utf-8",
        )

        # Write 2-subtask DAG plan
        work_dir = repo_dir / "ai" / "work" / branch
        work_dir.mkdir(parents=True, exist_ok=True)
        plan_file = work_dir / "plan.md"
        plan_file.write_text(
            f"""# Implementation Plan

## Proposed Changes

### Subtask st-01 (Implement Calculator Core)
- Category: Category A (Independent)
- Depends On: None
- Allowed Files: src/calc.py
- Verification Commands:
  - {sys.executable} -B -c "from src.calc import add, sub; assert add(2, 3) == 5 and sub(5, 2) == 3"

### Subtask st-02 (Add Calculator Unit Tests)
- Category: Category B (Dependent)
- Depends On: st-01
- Allowed Files: tests/test_calc.py
- Verification Commands:
  - {sys.executable} -B -m unittest tests.test_calc -v
""",
            encoding="utf-8",
        )

        _approve_plan(plan_file, repo_dir, branch, "run_e2e_calc_01")
        adapter = SubprocessWorkerExecutionAdapter(worker_cmd=[sys.executable, str(worker_script)])

        with patch.dict(os.environ, {"ORCHESTRATOR_USER_APPROVAL_TOKEN": "must-never-reach-worker"}):
            res = run_orchestrated_plan(
                plan_file=plan_file,
                branch_slug=branch,
                repo_root=repo_dir,
                run_id="run_e2e_calc_01",
                max_workers=2,
                max_waves=6,
                worker_adapter=adapter,
            )

        self.assertTrue(res.get("success"), res)
        self.assertEqual(res.get("exit_code"), 0, res)
        self.assertEqual(res.get("terminal_status"), "COMPLETED_OR_BLOCKED", res)

        task_states = res["task_states"]
        self.assertEqual(task_states["st-01"]["internal_state"], "VERIFIED_INTEGRATED")
        self.assertEqual(task_states["st-01"]["integration_status"], "INTEGRATED")
        self.assertEqual(task_states["st-02"]["internal_state"], "VERIFIED_INTEGRATED")
        self.assertEqual(task_states["st-02"]["integration_status"], "INTEGRATED")

        # Verify materialized subtask plans comply with validate_subtask_plan_file() header parity
        for st_id in ("st-01", "st-02"):
            self.assertEqual(
                validate_subtask_plan_file(work_dir / "subtasks" / st_id / "plan.md", repo_dir),
                [],
            )

        # Merged deliverables must now live in coordinator repo root
        self.assertTrue((repo_dir / "src" / "calc.py").exists())
        self.assertTrue((repo_dir / "tests" / "test_calc.py").exists())

        # Verify generated reports exist and reflect both verified subtasks
        json_report_path = work_dir / "execution_report.json"
        md_report_path = work_dir / "execution_report.md"
        self.assertTrue(json_report_path.exists())
        self.assertTrue(md_report_path.exists())
        report_data = json.loads(json_report_path.read_text(encoding="utf-8"))
        self.assertIn("tasks_summary", report_data)
        self.assertEqual(report_data.get("final_verdict"), "PASS_OPERATIONAL_WORKFLOW")
        self.assertEqual(report_data.get("verification_gate_results", {}).get("gate_status"), "PASSED")
        reported_ids = {item["task_id"]: item for item in report_data["tasks_summary"]}
        self.assertEqual(reported_ids["st-01"]["internal_state"], "VERIFIED_INTEGRATED")
        self.assertEqual(reported_ids["st-02"]["internal_state"], "VERIFIED_INTEGRATED")

        # Operator-gated workspace cleanup
        scheduler = TaskScheduler(repo_root=repo_dir, branch_slug=branch, run_id="run_e2e_calc_01")
        cleaner = WorkspaceCleaner(scheduler=scheduler)

        wt1 = Path(task_states["st-01"]["worktree_path"])
        wt2 = Path(task_states["st-02"]["worktree_path"])
        self.assertTrue(wt1.exists())
        self.assertTrue(wt2.exists())

        # Must fail closed without operator authorization
        denied = cleaner.cleanup_workspace("st-01")
        self.assertFalse(denied["success"])
        self.assertIn("ERR_CLEANUP_UNAUTHORIZED", denied["error"])
        self.assertTrue(wt1.exists())

        # Grant explicit operator cleanup authorization and clean both workspaces
        cleaner.evaluator.grant_operator_authorization("st-01", authorizer="E2E-Operator")
        cleaner.evaluator.grant_operator_authorization("st-02", authorizer="E2E-Operator")

        clean1 = cleaner.cleanup_workspace("st-01")
        clean2 = cleaner.cleanup_workspace("st-02")
        self.assertTrue(clean1["success"], clean1)
        self.assertTrue(clean2["success"], clean2)
        self.assertEqual(clean1["cleanup_status"], "CLEANUP_COMPLETED")
        self.assertEqual(clean2["cleanup_status"], "CLEANUP_COMPLETED")
        self.assertFalse(wt1.exists())
        self.assertFalse(wt2.exists())

        # Verify task branches are retained and coordinator tests still pass after cleanup
        branches_out = _git(repo_dir, "branch", "--list").stdout
        self.assertIn(f"worktree/{branch}/st-01", branches_out)
        self.assertIn(f"worktree/{branch}/st-02", branches_out)

        verify_proc = subprocess.run(
            [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-v"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
        )
        self.assertEqual(verify_proc.returncode, 0, verify_proc.stdout + verify_proc.stderr)
        self.assertIn("Ran 3 tests", verify_proc.stderr + verify_proc.stdout)
        final_cfg = load_project_config(repo_dir, verify_docs=True)
        self.assertEqual(len(resolve_verification_commands(final_cfg)), 1)

    def test_03_e2e_auto_cleanup_and_branch_retirement_enabled(self):
        """
        Full multi-wave generic Python E2E orchestration with automatic cleanup & branch retirement:
        When cleanup_require_operator_auth=False (default auto_cleanup_on_completion=True,
        retire_integrated_branches=True), run_orchestrated_plan automatically cleans both worktrees,
        retires both verified branches via git branch -d, and writes final execution_report.{json,md}.
        """
        repo_dir = self.tmpdir / "python_calc_auto_cleanup_repo"
        branch = "feature-calc-auto"
        self._init_git_repo(repo_dir, branch=branch)
        _copy_schemas(repo_dir)
        _copy_project_templates(repo_dir)

        (repo_dir / "src").mkdir(exist_ok=True)
        (repo_dir / "tests").mkdir(exist_ok=True)
        (repo_dir / "src" / "__init__.py").write_text("", encoding="utf-8")
        (repo_dir / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (repo_dir / "tests" / "test_smoke.py").write_text(
            "import unittest\n\nclass SmokeTest(unittest.TestCase):\n    def test_smoke(self):\n        self.assertEqual(1 + 1, 2)\n",
            encoding="utf-8",
        )

        cfg_path = repo_dir / "ai" / "project" / "config.json"
        cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg_data["project"]["name"] = "generic-python-calc-auto"
        cfg_data["project"]["default_branch"] = branch
        cfg_data["project"]["primary_languages"] = ["python"]
        cfg_data["project"]["build_system"] = "python-unittest"
        cfg_data["paths"]["default_forbidden_paths"] = ["secrets/"]
        cfg_data["verification"]["post_integration_commands"] = [
            {
                "name": "python-unittest",
                "command": [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-v"],
                "timeout_seconds": 120,
            }
        ]
        cfg_data["verification"]["targeted_test_command_hint"] = f"{sys.executable} -B -m unittest <module>"
        cfg_data["worktree"]["strategy"] = "sibling"
        cfg_data["worktree"]["branch_prefix"] = "worktree"
        cfg_data["worktree"]["max_workers"] = 2
        cfg_data["worktree"]["cleanup_require_operator_auth"] = False
        cfg_path.write_text(json.dumps(cfg_data, indent=2), encoding="utf-8")

        _seed_canonical_governance_files(repo_dir)
        _git(repo_dir, "add", ".")
        _git(repo_dir, "commit", "-m", "Initial auto-cleanup repo baseline")

        helper_dir = self.tmpdir / "worker_bin_auto"
        helper_dir.mkdir(parents=True, exist_ok=True)
        worker_script = helper_dir / "worker.py"
        worker_script.write_text(
            """import os
import sys
from pathlib import Path

task_id = os.environ.get("SUBTASK_ID", "")
wt_path = Path(os.environ["WORKTREE_PATH"]).resolve()
cwd = Path.cwd().resolve()
assert cwd == wt_path

if task_id == "st-01":
    (wt_path / "src" / "calc.py").write_text("def add(a: int, b: int) -> int:\\n    return a + b\\n", encoding="utf-8")
elif task_id == "st-02":
    (wt_path / "tests" / "test_calc.py").write_text(
        "import unittest\\nfrom src.calc import add\\n\\nclass TestCalc(unittest.TestCase):\\n    def test_add(self):\\n        self.assertEqual(add(2, 3), 5)\\n",
        encoding="utf-8",
    )
else:
    sys.exit(2)
""",
            encoding="utf-8",
        )

        work_dir = repo_dir / "ai" / "work" / branch
        work_dir.mkdir(parents=True, exist_ok=True)
        plan_file = work_dir / "plan.md"
        plan_file.write_text(
            f"""# Implementation Plan

## Proposed Changes

### Subtask st-01 (Implement Calculator Core)
- Category: Category A (Independent)
- Depends On: None
- Allowed Files: src/calc.py
- Verification Commands:
  - {sys.executable} -B -c "from src.calc import add; assert add(2, 3) == 5"

### Subtask st-02 (Add Calculator Unit Tests)
- Category: Category B (Dependent)
- Depends On: st-01
- Allowed Files: tests/test_calc.py
- Verification Commands:
  - {sys.executable} -B -m unittest tests.test_calc -v
""",
            encoding="utf-8",
        )

        _approve_plan(plan_file, repo_dir, branch, "run_e2e_auto_01")
        adapter = SubprocessWorkerExecutionAdapter(worker_cmd=[sys.executable, str(worker_script)])
        res = run_orchestrated_plan(
            plan_file=plan_file,
            branch_slug=branch,
            repo_root=repo_dir,
            run_id="run_e2e_auto_01",
            max_workers=2,
            max_waves=6,
            worker_adapter=adapter,
        )

        self.assertTrue(res.get("success"), res)
        self.assertEqual(res.get("exit_code"), 0, res)
        task_states = res["task_states"]

        for st_id in ("st-01", "st-02"):
            self.assertEqual(task_states[st_id]["internal_state"], "VERIFIED_INTEGRATED")
            self.assertEqual(task_states[st_id]["cleanup_status"], "CLEANUP_COMPLETED")
            self.assertEqual(task_states[st_id]["branch_retirement_status"], "BRANCH_RETIRED")
            self.assertFalse(Path(task_states[st_id]["worktree_path"]).exists())

        branches_out = _git(repo_dir, "branch", "--list").stdout
        self.assertNotIn(f"worktree/{branch}/run_e2e_auto_01/st-01", branches_out)
        self.assertNotIn(f"worktree/{branch}/run_e2e_auto_01/st-02", branches_out)
        self.assertNotIn(f"worktree/{branch}/st-01", branches_out)
        self.assertNotIn(f"worktree/{branch}/st-02", branches_out)

        report_data = json.loads((work_dir / "execution_report.json").read_text(encoding="utf-8"))
        self.assertEqual(report_data.get("final_verdict"), "PASS_OPERATIONAL_WORKFLOW")
        reported_ids = {item["task_id"]: item for item in report_data["tasks_summary"]}
        for st_id in ("st-01", "st-02"):
            self.assertEqual(reported_ids[st_id]["cleanup_status"], "CLEANUP_COMPLETED")
            self.assertEqual(reported_ids[st_id]["branch_retirement_status"], "BRANCH_RETIRED")


if __name__ == "__main__":
    unittest.main()
