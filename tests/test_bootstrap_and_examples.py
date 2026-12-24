#!/usr/bin/env python3
# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Tests for Phase 2C Adoption, Apache-2.0 Licensing, Non-Destructive Bootstrap,
Safe Universal Core Upgrades, and Working Python & Android/Gradle Examples.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

FRAMEWORK_ROOT = Path(__file__).resolve().parent.parent
if str(FRAMEWORK_ROOT) not in sys.path:
    sys.path.insert(0, str(FRAMEWORK_ROOT))

from scripts.autonomous_worker_runner import SubprocessWorkerExecutionAdapter  # noqa: E402
from scripts.bootstrap_project import (  # noqa: E402
    BootstrapError,
    bootstrap_repository,
    main as bootstrap_cli_main,
)
from scripts.project_contract import (  # noqa: E402
    ProjectContractError,
    load_project_config,
    resolve_verification_commands,
)
from scripts.run_orchestrated_plan import run_orchestrated_plan  # noqa: E402
from scripts.materialize_plan import materialize_plan  # noqa: E402
from scripts.review_plan import init_plan_review  # noqa: E402
from scripts.schedule_task_dag import sign_manifest_with_user_confirmation  # noqa: E402
from scripts.validate_platform_state import run_validation  # noqa: E402


def _git(repo_dir: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    )


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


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


class TestBootstrapUpgradeAndExamples(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="bootstrap_examples_")).resolve()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _init_git_repo(self, repo_dir: Path, branch: str = "main") -> None:
        repo_dir.mkdir(parents=True, exist_ok=True)
        _git(repo_dir, "init")
        _git(repo_dir, "config", "user.name", "Sample Maintainer")
        _git(repo_dir, "config", "user.email", "maintainer@example.com")
        _git(repo_dir, "checkout", "-B", branch)

    def test_01_apache_license_notice_and_spdx_headers_present(self) -> None:
        expected_holder = "Copyright 2026 Pawan Kumar Rajotiya"

        license_text = (FRAMEWORK_ROOT / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("Apache License", license_text)
        self.assertIn("Version 2.0, January 2004", license_text)
        self.assertIn(expected_holder, license_text)
        self.assertNotIn("MIT License", license_text)

        notice_path = FRAMEWORK_ROOT / "NOTICE"
        self.assertTrue(notice_path.is_file())
        notice_text = notice_path.read_text(encoding="utf-8")
        self.assertIn("Apache License, Version 2.0", notice_text)
        self.assertIn(expected_holder, notice_text)
        self.assertIn("developed by Pawan Kumar Rajotiya", notice_text)

        readme_text = (FRAMEWORK_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("Apache License 2.0", readme_text)
        self.assertIn(expected_holder, readme_text)
        self.assertNotIn("MIT License", readme_text)

        version_text = (FRAMEWORK_ROOT / "ai" / "core" / "FRAMEWORK_VERSION").read_text(encoding="utf-8").strip()
        self.assertEqual(version_text, "2.2.0")

        python_files = sorted(
            [
                *(FRAMEWORK_ROOT / "scripts").glob("*.py"),
                *(FRAMEWORK_ROOT / "tests").glob("*.py"),
                *(FRAMEWORK_ROOT / "examples" / "python-service").rglob("*.py"),
            ]
        )
        self.assertEqual(len(python_files), 40)
        for py_file in python_files:
            header = "\n".join(py_file.read_text(encoding="utf-8").splitlines()[:5])
            self.assertIn(
                f"# {expected_holder}",
                header,
                f"Missing copyright owner header in {py_file}",
            )
            self.assertIn(
                "SPDX-License-Identifier: Apache-2.0",
                header,
                f"Missing SPDX Apache-2.0 header in {py_file}",
            )

        kotlin_and_gradle_files = [
            FRAMEWORK_ROOT / "examples" / "android-gradle" / "build.gradle.kts",
            FRAMEWORK_ROOT / "examples" / "android-gradle" / "settings.gradle.kts",
            FRAMEWORK_ROOT / "examples" / "android-gradle" / "app" / "build.gradle.kts",
            FRAMEWORK_ROOT / "examples" / "android-gradle" / "app" / "src" / "main" / "kotlin" / "com" / "example" / "androidsample" / "GreetingFormatter.kt",
            FRAMEWORK_ROOT / "examples" / "android-gradle" / "app" / "src" / "test" / "kotlin" / "com" / "example" / "androidsample" / "GreetingFormatterTest.kt",
        ]
        for kt_file in kotlin_and_gradle_files:
            self.assertTrue(kt_file.is_file(), f"Missing example file: {kt_file}")
            header = "\n".join(kt_file.read_text(encoding="utf-8").splitlines()[:5])
            self.assertIn(
                f"// {expected_holder}",
                header,
                f"Missing copyright owner header in {kt_file}",
            )
            self.assertIn(
                "// SPDX-License-Identifier: Apache-2.0",
                header,
                f"Missing SPDX Apache-2.0 header in {kt_file}",
            )

        ci_workflow = FRAMEWORK_ROOT / ".github" / "workflows" / "ci.yml"
        ci_header = "\n".join(ci_workflow.read_text(encoding="utf-8").splitlines()[:5])
        self.assertIn(f"# {expected_holder}", ci_header)
        self.assertIn("# SPDX-License-Identifier: Apache-2.0", ci_header)

        for file_path in sorted(FRAMEWORK_ROOT.rglob("*")):
            if not file_path.is_file() or "__pycache__" in file_path.parts or ".git" in file_path.parts:
                continue
            content = file_path.read_text(encoding="utf-8", errors="ignore")
            self.assertIsNone(
                re.search(r"framework\s+contributors", content, re.IGNORECASE),
                f"Stale copyright-holder reference detected in {file_path}",
            )

    def test_02_bootstrap_empty_repo_and_self_target_guard(self) -> None:
        with self.assertRaises(BootstrapError) as ctx:
            bootstrap_repository(FRAMEWORK_ROOT)
        self.assertEqual(ctx.exception.code, "ERR_BOOTSTRAP_SELF_TARGET")

        empty_repo = self.tmpdir / "empty_target"
        self._init_git_repo(empty_repo)

        dry = bootstrap_repository(empty_repo, dry_run=True)
        self.assertTrue(dry.dry_run)
        self.assertGreater(len(dry.created), 20)
        self.assertFalse((empty_repo / "ai" / "project" / "config.json").exists())

        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(FRAMEWORK_ROOT / "scripts" / "bootstrap_project.py"),
                "--target-repo",
                str(empty_repo),
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["success"])
        self.assertEqual(payload["mode"], "bootstrap")
        self.assertTrue((empty_repo / "AI_RULES.md").is_file())
        self.assertTrue((empty_repo / "PLATFORM.md").is_file())
        self.assertTrue((empty_repo / "ai" / "project" / "config.json").is_file())
        self.assertTrue((empty_repo / "ai" / "project" / "decisions" / "README.md").is_file())
        self.assertTrue((empty_repo / "ai" / "work" / ".gitignore").is_file())

        cfg = load_project_config(empty_repo, verify_docs=True)
        with self.assertRaises(ProjectContractError) as err_ctx:
            resolve_verification_commands(cfg)
        self.assertEqual(err_ctx.exception.code, "ERR_VERIFICATION_COMMAND_PLACEHOLDER")

    def test_03_bootstrap_does_not_overwrite_existing_project_files(self) -> None:
        repo = self.tmpdir / "existing_repo"
        self._init_git_repo(repo)

        custom_readme = "# Existing Custom Service\nKeep untouched.\n"
        custom_agents = "# Existing AGENTS Instructions\nCustom team rules.\n"
        custom_overview = "# Existing Project Overview\nPreserved facts.\n"
        custom_work_plan = "# Active Feature Plan\nIn-progress tasks.\n"

        (repo / "README.md").write_text(custom_readme, encoding="utf-8")
        (repo / "AGENTS.md").write_text(custom_agents, encoding="utf-8")
        (repo / "ai" / "project").mkdir(parents=True, exist_ok=True)
        (repo / "ai" / "project" / "overview.md").write_text(custom_overview, encoding="utf-8")
        (repo / "ai" / "work" / "feature-demo").mkdir(parents=True, exist_ok=True)
        (repo / "ai" / "work" / "feature-demo" / "plan.md").write_text(custom_work_plan, encoding="utf-8")

        res = bootstrap_repository(repo)
        self.assertTrue(res.success)
        self.assertIn("AGENTS.md", res.skipped_existing)
        self.assertIn("ai/project/overview.md", res.skipped_existing)

        self.assertEqual((repo / "README.md").read_text(encoding="utf-8"), custom_readme)
        self.assertEqual((repo / "AGENTS.md").read_text(encoding="utf-8"), custom_agents)
        self.assertEqual((repo / "ai" / "project" / "overview.md").read_text(encoding="utf-8"), custom_overview)
        self.assertEqual(
            (repo / "ai" / "work" / "feature-demo" / "plan.md").read_text(encoding="utf-8"),
            custom_work_plan,
        )
        # Missing project files were still populated
        self.assertTrue((repo / "ai" / "project" / "config.json").is_file())
        self.assertTrue((repo / "ai" / "project" / "architecture.md").is_file())

    def test_04_upgrade_updates_universal_core_and_preserves_project_config_and_work(self) -> None:
        repo = self.tmpdir / "upgrade_repo"
        self._init_git_repo(repo)
        bootstrap_repository(repo)

        # Simulate customized project config, docs, ADRs, work state, and custom user script
        cfg_path = repo / "ai" / "project" / "config.json"
        cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg_data["project"]["name"] = "upgradable-service"
        cfg_data["verification"]["post_integration_commands"] = [
            {"name": "unit", "command": [sys.executable, "-B", "-m", "unittest"], "timeout_seconds": 60}
        ]
        cfg_path.write_text(json.dumps(cfg_data, indent=2), encoding="utf-8")
        (repo / "ai" / "project" / "overview.md").write_text("# Custom Overview\n", encoding="utf-8")
        (repo / "ai" / "project" / "decisions" / "ADR-001.md").write_text("# Keep ADR\n", encoding="utf-8")
        (repo / "ai" / "work" / "main").mkdir(parents=True, exist_ok=True)
        (repo / "ai" / "work" / "main" / "plan.md").write_text("# Active Plan\n", encoding="utf-8")
        (repo / "AGENTS.md").write_text("# Custom Team Agent Rules\n", encoding="utf-8")
        (repo / "scripts" / "custom_team_tool.py").write_text("print('custom')\n", encoding="utf-8")

        # Simulate stale Universal Core files from an older release
        (repo / "AI_RULES.md").write_text("# Stale AI_RULES v1.0\n", encoding="utf-8")
        (repo / "ai" / "core" / "FRAMEWORK_VERSION").write_text("1.0.0\n", encoding="utf-8")
        (repo / "scripts" / "project_contract.py").write_text("# stale contract loader\n", encoding="utf-8")

        tracked_project_files = [
            repo / "ai" / "project" / "config.json",
            repo / "ai" / "project" / "overview.md",
            repo / "ai" / "project" / "decisions" / "ADR-001.md",
            repo / "ai" / "work" / "main" / "plan.md",
            repo / "AGENTS.md",
            repo / "scripts" / "custom_team_tool.py",
        ]
        before_hashes = {p: _sha256(p) for p in tracked_project_files}

        rc = bootstrap_cli_main(["--target-repo", str(repo), "--upgrade", "--json"])
        self.assertEqual(rc, 0)

        for p, digest in before_hashes.items():
            self.assertEqual(_sha256(p), digest, f"Upgrade mutated protected file: {p}")

        self.assertEqual(
            _sha256(repo / "AI_RULES.md"),
            _sha256(FRAMEWORK_ROOT / "AI_RULES.md"),
        )
        self.assertEqual(
            _sha256(repo / "ai" / "core" / "FRAMEWORK_VERSION"),
            _sha256(FRAMEWORK_ROOT / "ai" / "core" / "FRAMEWORK_VERSION"),
        )
        self.assertEqual(
            _sha256(repo / "scripts" / "project_contract.py"),
            _sha256(FRAMEWORK_ROOT / "scripts" / "project_contract.py"),
        )

    def test_05_sample_python_repository_adoption_execution_and_upgrade(self) -> None:
        """
        End-to-end demonstration of adopting the framework in a clean, independent
        Python sample repository (`examples/python-service/`):
        bootstrap -> contract validation -> platform validation -> orchestrated execution
        with isolated worktree & unittest verification -> --upgrade preservation.
        """
        sample_repo = self.tmpdir / "sample-python-adoption"
        shutil.copytree(FRAMEWORK_ROOT / "examples" / "python-service", sample_repo)
        self._init_git_repo(sample_repo, branch="main")

        res = bootstrap_repository(sample_repo)
        self.assertTrue(res.success)
        self.assertIn("ai/project/config.json", res.skipped_existing)

        _git(sample_repo, "add", ".")
        _git(sample_repo, "commit", "-m", "Adopt AI Autonomous Engineering Framework")

        # Validate contract & platform governance
        loaded = load_project_config(sample_repo, verify_docs=True)
        self.assertEqual(loaded.project.name, "sample-python-service")
        self.assertEqual(run_validation(repo_root=sample_repo), 0)

        # Author a feature branch and approved plan to demonstrate autonomous execution
        branch = "feat-multiply"
        _git(sample_repo, "checkout", "-b", branch)
        plan_dir = sample_repo / "ai" / "work" / branch
        plan_dir.mkdir(parents=True, exist_ok=True)
        plan_file = plan_dir / "plan.md"
        plan_file.write_text(
            """# Implementation Plan

## Production changes
| File | Change | Reason |
| :--- | :--- | :--- |
| src/calculator.py | Add `multiply` function | Feature extension |

## Proposed Changes

### Subtask st-01 (Add multiply and unit tests)
- Goal: Implement `multiply(left, right)` in `src/calculator.py` with tests in `tests/test_calculator.py`
- Category: Category A (Independent)
- Depends On: None
- Allowed Files:
  - src/calculator.py
  - tests/test_calculator.py
- Forbidden Files: pyproject.toml
- Verification Commands:
  - python3 -B -m unittest discover -s tests -p "test_*.py"
""",
            encoding="utf-8",
        )
        _git(sample_repo, "add", "ai/work/feat-multiply/plan.md")
        _git(sample_repo, "commit", "-m", "Add approved feature plan")

        worker_bin = self.tmpdir / "sample_worker.py"
        worker_bin.write_text(
            """import os
from pathlib import Path

wt = Path(os.environ["WORKTREE_PATH"]).resolve()
calc_path = wt / "src" / "calculator.py"
calc_text = calc_path.read_text(encoding="utf-8")
calc_path.write_text(
    calc_text + "\\n\\ndef multiply(left: int, right: int) -> int:\\n    return left * right\\n",
    encoding="utf-8",
)
test_path = wt / "tests" / "test_calculator.py"
test_text = test_path.read_text(encoding="utf-8")
test_text = test_text.replace(
    "from src.calculator import add, divide, subtract",
    "from src.calculator import add, divide, multiply, subtract",
).replace(
    "if __name__ == \\"__main__\\":",
    "    def test_multiply(self) -> None:\\n        self.assertEqual(multiply(6, 7), 42)\\n\\n\\nif __name__ == \\"__main__\\":",
)
test_path.write_text(test_text, encoding="utf-8")
""",
            encoding="utf-8",
        )

        adapter = SubprocessWorkerExecutionAdapter(
            worker_cmd=[sys.executable, "-B", str(worker_bin)]
        )
        _approve_plan(plan_file, sample_repo, branch, "run_sample_multiply")
        with patch.dict(os.environ, {"CI": "false"}):
            orch = run_orchestrated_plan(
                plan_file=plan_file,
                branch_slug=branch,
                repo_root=sample_repo,
                run_id="run_sample_multiply",
                worker_adapter=adapter,
                max_workers=2,
            )

        self.assertTrue(orch["success"], orch)
        self.assertEqual(orch["exit_code"], 0)
        self.assertIn("def multiply", (sample_repo / "src" / "calculator.py").read_text(encoding="utf-8"))

        # Verify real verification suite passes on coordinator after merge
        test_proc = subprocess.run(
            [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"],
            cwd=sample_repo,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(test_proc.returncode, 0, test_proc.stdout + test_proc.stderr)

        # Verify framework --upgrade preserves the sample repo's config
        cfg_digest_before = _sha256(sample_repo / "ai" / "project" / "config.json")
        upgrade_res = bootstrap_repository(sample_repo, upgrade=True)
        self.assertTrue(upgrade_res.success)
        self.assertEqual(_sha256(sample_repo / "ai" / "project" / "config.json"), cfg_digest_before)

    def test_06_android_gradle_example_contract_and_mockk_adapter(self) -> None:
        android_repo = self.tmpdir / "android-sample-adoption"
        shutil.copytree(FRAMEWORK_ROOT / "examples" / "android-gradle", android_repo)
        self._init_git_repo(android_repo, branch="main")

        res = bootstrap_repository(android_repo)
        self.assertTrue(res.success)
        self.assertIn("ai/project/testing-guide.md", res.skipped_existing)

        _git(android_repo, "add", ".")
        _git(android_repo, "commit", "-m", "Baseline Android Gradle sample")

        cfg = load_project_config(android_repo, verify_docs=True)
        self.assertEqual(cfg.project.build_system, "gradle")
        self.assertTrue(cfg.validation_adapters.static_mock_cleanup.enabled)
        self.assertTrue(cfg.validation_adapters.compilation_error_detection.enabled)
        cmds = resolve_verification_commands(cfg)
        self.assertEqual(list(cmds[0].command), ["./gradlew", ":app:testDebugUnitTest"])
        self.assertEqual(run_validation(repo_root=android_repo), 0)

        # Modify tracked test file preserving @After unmockkAll() -> passes MockK cleanup adapter
        test_file = (
            android_repo
            / "app"
            / "src"
            / "test"
            / "kotlin"
            / "com"
            / "example"
            / "androidsample"
            / "GreetingFormatterTest.kt"
        )
        original_test = test_file.read_text(encoding="utf-8")
        test_file.write_text(original_test + "\n// Clean addition\n", encoding="utf-8")
        self.assertEqual(run_validation(repo_root=android_repo), 0)

        # Removing unmockkAll() from modified test triggers static_mock_cleanup fail-closed error
        broken_test = original_test.replace("unmockkAll()", "// missing cleanup")
        test_file.write_text(broken_test, encoding="utf-8")
        self.assertEqual(run_validation(repo_root=android_repo), 1)

    def test_07_public_repository_identity_schema_ids_and_markdown_links(self) -> None:
        repo_web_url = "https://github.com/rajotiyapawan/ai-autonomous-engineering-framework"
        repo_git_url = f"{repo_web_url}.git"
        ci_badge_url = f"{repo_web_url}/actions/workflows/ci.yml/badge.svg"
        raw_schema_prefix = "https://raw.githubusercontent.com/rajotiyapawan/ai-autonomous-engineering-framework/main/ai/core/schemas/"

        readme_text = (FRAMEWORK_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn(repo_web_url, readme_text)
        self.assertIn(f"git clone {repo_git_url}", readme_text)
        self.assertIn(ci_badge_url, readme_text)
        self.assertNotIn("<repository-url>", readme_text)

        quick_start_text = (FRAMEWORK_ROOT / "docs" / "platform" / "quick-start.md").read_text(encoding="utf-8")
        self.assertIn(repo_web_url, quick_start_text)
        self.assertIn(repo_git_url, quick_start_text)

        schema_files = sorted((FRAMEWORK_ROOT / "ai" / "core" / "schemas").glob("*.json"))
        self.assertEqual(len(schema_files), 5)
        for schema_file in schema_files:
            data = json.loads(schema_file.read_text(encoding="utf-8"))
            self.assertEqual(data.get("$id"), f"{raw_schema_prefix}{schema_file.name}")
            self.assertNotIn(
                "ai-autonomous-engineering-framework/ai-autonomous-engineering-framework",
                schema_file.read_text(encoding="utf-8"),
            )

        # Verify zero broken relative Markdown links across the repository.
        link_re = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
        broken_links = []
        for md_file in sorted(FRAMEWORK_ROOT.rglob("*.md")):
            if ".git" in md_file.parts or "__pycache__" in md_file.parts:
                continue
            lines = []
            in_fence = False
            for line in md_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.strip().startswith("```"):
                    in_fence = not in_fence
                    continue
                if not in_fence:
                    lines.append(line)
            for match in link_re.finditer("\n".join(lines)):
                target = match.group(1).strip().split()[0]
                if target.startswith(("http://", "https://", "mailto:", "#")):
                    continue
                rel_path = target.split("#", 1)[0]
                if rel_path and not (md_file.parent / rel_path).resolve().exists():
                    broken_links.append((str(md_file), target))
        self.assertEqual(broken_links, [], f"Broken relative Markdown links found: {broken_links}")

    def test_08_ci_workflow_covers_ubuntu_macos_and_windows_job_object(self) -> None:
        ci_path = FRAMEWORK_ROOT / ".github" / "workflows" / "ci.yml"
        self.assertTrue(ci_path.is_file(), "Missing .github/workflows/ci.yml")
        ci_text = ci_path.read_text(encoding="utf-8")

        self.assertIn("permissions:\n  contents: read", ci_text)
        self.assertIn("\n  test:\n", ci_text)
        self.assertIn("\n  windows:\n", ci_text)

        test_section, windows_section = ci_text.split("\n  windows:\n", 1)

        # Existing Linux & macOS coverage and Linux cgroup enforcement preserved
        self.assertIn("os: [ubuntu-latest, macos-latest]", test_section)
        self.assertIn('python-version: ["3.10", "3.12"]', test_section)
        self.assertIn("os: ubuntu-24.04", test_section)
        self.assertIn('python-version: "3.9"', test_section)
        self.assertNotIn("os: ubuntu-latest\n            python-version: \"3.9\"", test_section)
        self.assertIn("if: runner.os == 'Linux'", test_section)
        self.assertIn("repo_root = os.path.abspath(sys.argv[1])", test_section)
        self.assertIn("sys.path.insert(0, repo_root)", test_section)
        self.assertIn("os.chdir(repo_root)", test_section)
        self.assertIn('/tmp/run_cgroup_ci.py "$repo_root"', test_section)
        self.assertIn("tests.test_schedule_task_dag.TestLinuxCgroupV2Containment", test_section)
        self.assertIn("if result.skipped:", test_section)

        # Windows CI job requirements
        self.assertIn("runs-on: windows-latest", windows_section)
        self.assertIn('PYTHONUTF8: "1"', windows_section)
        self.assertIn('python-version: ["3.10", "3.12"]', windows_section)
        self.assertIn("shell: pwsh", windows_section)
        self.assertIn("python3.exe", windows_section)
        self.assertIn("scripts/project_contract.py --repo-root . --verify-docs --json", windows_section)
        self.assertIn("scripts/validate_platform_state.py --repo-root .", windows_section)
        self.assertIn("if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }", windows_section)
        self.assertIn("tests.test_schedule_task_dag.TestWindowsJobObjectContainment", windows_section)
        self.assertIn("if result.testsRun < 5:", windows_section)
        self.assertIn("if result.skipped:", windows_section)
        self.assertIn('unittest discover -s tests -p "test_*.py" -v', windows_section)
        self.assertNotIn("<<'EOF'", windows_section)
        self.assertNotIn("<< 'EOF'", windows_section)
        self.assertNotIn("py_compile scripts/*.py", windows_section)


if __name__ == "__main__":
    unittest.main()
