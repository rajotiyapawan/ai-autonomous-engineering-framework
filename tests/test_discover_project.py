#!/usr/bin/env python3
# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Focused unit and safety tests for scripts/discover_project.py.

Verifies static stack discovery, evidence/confidence reporting, dry-run
filesystem immutability, non-destructive proposal writing, proposal
validation, symlink/sensitive-file guards, and bounded traversal.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.discover_project import (  # noqa: E402
    DiscoverProjectError,
    discover_project,
    main as discover_main,
    write_proposal_bundle,
)


def _snapshot_tree(root: Path) -> dict:
    snap = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        for fname in sorted(filenames):
            p = Path(dirpath) / fname
            if p.is_symlink():
                snap[p.relative_to(root).as_posix()] = f"symlink:{os.readlink(p)}"
            else:
                snap[p.relative_to(root).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return snap


class TestDiscoverProject(unittest.TestCase):
    def test_01_python_service_example_discovery_and_validation(self) -> None:
        target = REPO_ROOT / "examples" / "python-service"
        report = discover_project(target)

        self.assertEqual(report["project"]["name"] if "project" in report else report["proposed_config"]["project"]["name"], "sample-python-service")
        self.assertEqual(report["proposed_config"]["project"]["build_system"], "python")
        self.assertEqual(report["proposed_config"]["project"]["primary_languages"], ["python"])
        self.assertIn("src/", report["proposed_config"]["paths"]["production_paths"])
        self.assertIn("tests/", report["proposed_config"]["paths"]["test_paths"])
        self.assertFalse(report["ambiguous"])
        self.assertTrue(report["proposal_validation"]["schema_valid"])
        self.assertTrue(report["proposal_validation"]["ready_for_adoption"])
        self.assertEqual(report["proposal_validation"]["status"], "VALID_PROPOSAL")
        self.assertIn("(not run)", report["proposed_docs"]["build-and-test.md"])
        self.assertIn("(unverified", report["proposed_docs"]["overview.md"])

    def test_02_android_gradle_example_discovery_and_validation(self) -> None:
        target = REPO_ROOT / "examples" / "android-gradle"
        report = discover_project(target)

        cfg = report["proposed_config"]
        self.assertEqual(cfg["project"]["name"], "AndroidSampleApp")
        self.assertEqual(cfg["project"]["build_system"], "gradle")
        self.assertIn("kotlin", cfg["project"]["primary_languages"])
        self.assertIn("build.gradle.kts", cfg["paths"]["production_config_files"])
        self.assertIn("settings.gradle.kts", cfg["paths"]["production_config_files"])
        self.assertIn("gradle/libs.versions.toml", cfg["paths"]["production_config_files"])
        self.assertTrue(cfg["verification"]["build_serialization"]["enabled"])
        self.assertTrue(report["proposal_validation"]["schema_valid"])
        self.assertTrue(report["proposal_validation"]["ready_for_adoption"])
        self.assertEqual(report["detected_stacks"][0]["modules"], ["app"])

    def test_03_node_typescript_and_placeholder_test_script(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            (repo / "src").mkdir()
            (repo / "tests").mkdir()
            (repo / "tsconfig.json").write_text("{}", encoding="utf-8")
            (repo / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
            (repo / "package.json").write_text(
                json.dumps({
                    "name": "web-app",
                    "scripts": {
                        "test": "vitest run",
                        "typecheck": "tsc --noEmit",
                    },
                }),
                encoding="utf-8",
            )
            report = discover_project(repo)
            cfg = report["proposed_config"]
            self.assertEqual(cfg["project"]["build_system"], "pnpm")
            self.assertEqual(cfg["project"]["primary_languages"], ["typescript"])
            cmd_names = [c["name"] for c in cfg["verification"]["post_integration_commands"]]
            self.assertIn("pnpm-test", cmd_names)
            self.assertIn("typecheck", cmd_names)
            self.assertTrue(report["proposal_validation"]["ready_for_adoption"])

        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            (repo / "package.json").write_text(
                json.dumps({"name": "stub-pkg", "scripts": {"test": 'echo "Error: no test specified" && exit 1'}}),
                encoding="utf-8",
            )
            report = discover_project(repo)
            self.assertFalse(report["proposal_validation"]["ready_for_adoption"])
            self.assertEqual(report["proposal_validation"]["status"], "PROPOSAL_INCOMPLETE")

    def test_04_go_and_rust_stack_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            go_repo = Path(tmpdir) / "go-svc"
            go_repo.mkdir()
            (go_repo / "cmd").mkdir()
            (go_repo / "go.mod").write_text("module example.com/ordersvc\n\ngo 1.22\n", encoding="utf-8")
            go_report = discover_project(go_repo)
            self.assertEqual(go_report["proposed_config"]["project"]["build_system"], "go")
            self.assertEqual(go_report["proposed_config"]["project"]["name"], "ordersvc")
            self.assertEqual(go_report["proposed_config"]["verification"]["post_integration_commands"][0]["command"], ["go", "test", "./..."])

            rs_repo = Path(tmpdir) / "rust-lib"
            rs_repo.mkdir()
            (rs_repo / "src").mkdir()
            (rs_repo / "Cargo.toml").write_text('[package]\nname = "fastparse"\nversion = "0.1.0"\ndescription = "Parser"\n', encoding="utf-8")
            rs_report = discover_project(rs_repo)
            self.assertEqual(rs_report["proposed_config"]["project"]["build_system"], "cargo")
            self.assertEqual(rs_report["proposed_config"]["project"]["name"], "fastparse")
            self.assertEqual(rs_report["proposed_config"]["verification"]["post_integration_commands"][0]["command"], ["cargo", "test"])

    def test_05_multistack_monorepo_flagged_ambiguous(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            (repo / "backend" / "src").mkdir(parents=True)
            (repo / "backend" / "tests").mkdir(parents=True)
            (repo / "backend" / "pyproject.toml").write_text('[project]\nname = "api"\n', encoding="utf-8")
            (repo / "web" / "src").mkdir(parents=True)
            (repo / "web" / "package.json").write_text(
                json.dumps({"name": "web", "scripts": {"test": "jest"}}),
                encoding="utf-8",
            )
            report = discover_project(repo)
            self.assertTrue(report["ambiguous"])
            self.assertEqual(report["proposed_config"]["project"]["build_system"], "custom")
            stacks = {s["build_system"]: s["root"] for s in report["detected_stacks"]}
            self.assertEqual(stacks, {"python": "backend", "npm": "web"})
            working_dirs = {c.get("working_dir") for c in report["proposed_config"]["verification"]["post_integration_commands"]}
            self.assertEqual(working_dirs, {"backend", "web"})
            self.assertTrue(any("Multiple build systems" in d for d in report["open_decisions"]))

            stdout = io.StringIO()
            with patch("sys.stdout", stdout):
                rc = discover_main(["--target-repo", str(repo), "--strict", "--json"])
            self.assertEqual(rc, 1)

    def test_06_unsupported_empty_repo_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            report = discover_project(repo)
            self.assertEqual(report["detected_stacks"], [])
            self.assertFalse(report["proposal_validation"]["ready_for_adoption"])
            self.assertEqual(report["proposal_validation"]["status"], "PROPOSAL_INCOMPLETE")
            self.assertTrue(report["proposal_validation"]["placeholder_errors"])

            stdout = io.StringIO()
            with patch("sys.stdout", stdout):
                rc = discover_main(["--target-repo", str(repo), "--strict", "--json"])
            self.assertEqual(rc, 1)

    def test_07_missing_build_tool_and_no_code_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            canary = repo / "canary_executed.txt"
            (repo / "src").mkdir()
            (repo / "tests").mkdir()
            (repo / "setup.py").write_text(
                f"from pathlib import Path\nPath({str(canary)!r}).write_text('BOOM')\n",
                encoding="utf-8",
            )
            with patch("scripts.discover_project.shutil.which", return_value=None):
                report = discover_project(repo)
            self.assertFalse(canary.exists(), "Discovery must never execute target repository code")
            vc = report["detected_stacks"][0]["verification_candidates"][0]
            self.assertIs(vc["tool_available"], False)
            self.assertEqual(vc["status"], "tool_unavailable")
            self.assertTrue(any("unavailable" in d for d in report["open_decisions"]))

    def test_08_symlinks_and_sensitive_files_never_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            outer = Path(tmpdir) / "outside"
            outer.mkdir()
            secret_file = outer / "secret.txt"
            secret_file.write_text("TOP_SECRET_VALUE_DO_NOT_LEAK", encoding="utf-8")

            repo = Path(tmpdir) / "repo"
            repo.mkdir()
            (repo / "src").mkdir()
            (repo / "pyproject.toml").write_text('[project]\nname = "safeproj"\n', encoding="utf-8")
            (repo / ".env").write_text("API_KEY=ENV_SECRET_DO_NOT_LEAK\n", encoding="utf-8")
            (repo / ".env.production").write_text("TOKEN=PROD_SECRET_DO_NOT_LEAK\n", encoding="utf-8")
            (repo / "local.properties").write_text("sdk.dir=/secret/path\n", encoding="utf-8")
            (repo / "release.jks").write_bytes(b"KEYSTORE_BYTES")
            (repo / "server.key").write_text("PRIVATE_KEY_DATA", encoding="utf-8")
            os.symlink(secret_file, repo / "escaped_file.txt")
            os.symlink(outer, repo / "escaped_dir")

            report = discover_project(repo)
            blob = json.dumps(report)
            self.assertNotIn("TOP_SECRET_VALUE_DO_NOT_LEAK", blob)
            self.assertNotIn("ENV_SECRET_DO_NOT_LEAK", blob)
            self.assertNotIn("PROD_SECRET_DO_NOT_LEAK", blob)
            self.assertNotIn("sdk.dir=/secret/path", blob)
            self.assertNotIn("PRIVATE_KEY_DATA", blob)
            self.assertEqual(report["skipped_symlink_count"], 2)
            self.assertIn(".env", report["sensitive_files_skipped"])
            self.assertIn("local.properties", report["sensitive_files_skipped"])
            self.assertIn("release.jks", report["sensitive_files_skipped"])
            self.assertIn("server.key", report["sensitive_files_skipped"])

    def test_09_bounded_traversal_limit_sets_truncated(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            for idx in range(10):
                (repo / f"file_{idx:02d}.txt").write_text(f"item {idx}\n", encoding="utf-8")
            report = discover_project(repo, max_files=3)
            self.assertTrue(report["truncated"])
            self.assertEqual(report["files_scanned"], 3)
            self.assertTrue(any("max_files=3" in d for d in report["open_decisions"]))

    def test_10_dry_run_immutability_and_existing_files_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            (repo / "src").mkdir()
            (repo / "tests").mkdir()
            (repo / "pyproject.toml").write_text('[project]\nname = "immutable"\n', encoding="utf-8")
            proj_dir = repo / "ai" / "project"
            proj_dir.mkdir(parents=True)
            custom_cfg = proj_dir / "config.json"
            custom_cfg.write_text('{"custom": true}\n', encoding="utf-8")
            custom_md = proj_dir / "overview.md"
            custom_md.write_text("# Custom Overview — Do Not Touch\n", encoding="utf-8")

            before = _snapshot_tree(repo)
            proc = subprocess.run(
                [sys.executable, "-B", str(REPO_ROOT / "scripts" / "discover_project.py"), "--target-repo", str(repo), "--json"],
                capture_output=True,
                text=True,
                check=True,
            )
            after = _snapshot_tree(repo)
            self.assertEqual(before, after, "Default dry-run must perform zero filesystem writes")
            parsed = json.loads(proc.stdout)
            self.assertEqual(parsed["written_files"], [])
            self.assertTrue(any("will be modified" in n for n in parsed["drift_notes"]))

    def test_11_write_proposal_safety_and_no_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir) / "repo"
            repo.mkdir()
            (repo / "src").mkdir()
            (repo / "tests").mkdir()
            (repo / "pyproject.toml").write_text('[project]\nname = "proposal-test"\n', encoding="utf-8")
            live_proj = repo / "ai" / "project"
            live_proj.mkdir(parents=True)
            live_cfg = live_proj / "config.json"
            live_cfg_bytes = b'{"live": "keep-me"}\n'
            live_cfg.write_bytes(live_cfg_bytes)

            report = discover_project(repo)

            # Refuse repository root and live ai/project/
            with self.assertRaises(DiscoverProjectError) as ctx_root:
                write_proposal_bundle(report, repo, repo)
            self.assertEqual(ctx_root.exception.code, "ERR_DISCOVERY_PROPOSAL_DIR_FORBIDDEN")

            with self.assertRaises(DiscoverProjectError) as ctx_live:
                write_proposal_bundle(report, repo, live_proj)
            self.assertEqual(ctx_live.exception.code, "ERR_DISCOVERY_PROPOSAL_DIR_FORBIDDEN")

            # Write into a separate proposal directory
            prop_dir = repo / "ai" / "work" / "adopt" / "proposal"
            written = write_proposal_bundle(report, repo, prop_dir)
            self.assertEqual(len(written), 7)
            for fname in ("config.json", "discovery_report.json", "overview.md", "architecture.md", "conventions.md", "build-and-test.md", "test-blockers.md"):
                self.assertTrue((prop_dir / fname).is_file())
            self.assertEqual(live_cfg.read_bytes(), live_cfg_bytes)

            # All-or-nothing refusal on collision (zero overwrites)
            existing_cfg_bytes = (prop_dir / "config.json").read_bytes()
            with self.assertRaises(DiscoverProjectError) as ctx_exists:
                write_proposal_bundle(report, repo, prop_dir)
            self.assertEqual(ctx_exists.exception.code, "ERR_DISCOVERY_PROPOSAL_EXISTS")
            self.assertEqual((prop_dir / "config.json").read_bytes(), existing_cfg_bytes)

            # Partial collision in a fresh dir leaves zero extra files written
            partial_dir = Path(tmpdir) / "partial"
            partial_dir.mkdir()
            (partial_dir / "overview.md").write_text("USER_CONTENT", encoding="utf-8")
            with self.assertRaises(DiscoverProjectError):
                write_proposal_bundle(report, repo, partial_dir)
            self.assertEqual(sorted(p.name for p in partial_dir.iterdir()), ["overview.md"])
            self.assertEqual((partial_dir / "overview.md").read_text(encoding="utf-8"), "USER_CONTENT")


if __name__ == "__main__":
    unittest.main()
