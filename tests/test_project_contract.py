#!/usr/bin/env python3
# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Focused Schema & Configuration Validation Tests for Phase 2A Project Integration Contract.
Verifies JSON schema compliance, fail-closed guarantees, path safety, worktree/verification
resolution, template readiness, and absence of proprietary legacy references.
"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

FRAMEWORK_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = FRAMEWORK_ROOT / "scripts"
if str(FRAMEWORK_ROOT) not in sys.path:
    sys.path.insert(0, str(FRAMEWORK_ROOT))

from scripts.project_contract import (  # noqa: E402
    DEFAULT_CONFIG_REL_PATH,
    DEFAULT_SCHEMA_REL_PATH,
    ProjectContractError,
    _match_path_rule,
    is_allowlisted_cleanup_path,
    is_production_path,
    is_test_path,
    load_project_config,
    load_schema,
    main as contract_cli_main,
    resolve_verification_commands,
    resolve_worktree_dir,
)

# SHA-256 digests of lowercase proprietary/internal identifiers prohibited across
# the public framework repository (stored as (length, sha256_hexdigest) pairs
# so no plaintext identifier appears in source or tests).
FORBIDDEN_TOKEN_SHA256_SPECS: tuple[tuple[int, str], ...] = (
    (9, "06d7464af89e7d8fb0bbb167c0ce3cf6699e268ccf075dde52678bd9e5f06715"),
    (11, "ab6b2696f36ae57ca37bebc1a219e648123b29c0404fc9e4d2a1ec325b3c5c4b"),
    (13, "ceb4649531df598f01ceb1d2cade20a111900afdb71121743805bc04f9ba1517"),
    (18, "1b7e9c69e832202be6807b588b0ba9b87125d70ff584277e5239a1c79b35f37b"),
    (22, "130dad7f2c5520087da2c575d0098573febf136f406bcdae39beccc61f5b9af8"),
)

# SHA-256 digest of a personal local home-directory username prohibited in leaked
# machine paths (/Users/<name>, /home/<name>, \Users\<name>), while allowing the
# confirmed copyright holder's legal name in attribution notices and headers.
FORBIDDEN_LOCAL_HOME_USER_DIGESTS: tuple[tuple[int, str], ...] = (
    (8, "13791adf188fb8d86943bd4eee6c59152ba2a38bfff07d0f61c92c7efcdda22a"),
)
_LOCAL_HOME_PATH_RE = re.compile(r"(?:/users/|/home/|\\users\\)([a-z0-9._-]+)")


def _find_forbidden_digest_matches(
    text: str,
    specs: tuple[tuple[int, str], ...] = FORBIDDEN_TOKEN_SHA256_SPECS,
    home_user_digests: tuple[tuple[int, str], ...] = FORBIDDEN_LOCAL_HOME_USER_DIGESTS,
) -> list[tuple[int, str]]:
    """Detect prohibited substrings and leaked local home-directory paths via SHA-256."""
    normalized = text.lower()
    matches: list[tuple[int, str]] = []
    seen: set[tuple[int, str]] = set()

    if specs:
        digests_by_len: dict[int, set[str]] = {}
        for length, digest in specs:
            digests_by_len.setdefault(length, set()).add(digest)
        min_len = min(digests_by_len)
        lengths = sorted(digests_by_len)
        span_re = re.compile(rf"[a-z_]{{{min_len},}}")
        for span_match in span_re.finditer(normalized):
            span = span_match.group(0)
            span_len = len(span)
            for length in lengths:
                if length > span_len:
                    break
                expected_digests = digests_by_len[length]
                for start in range(span_len - length + 1):
                    candidate = span[start : start + length]
                    digest = hashlib.sha256(candidate.encode("utf-8")).hexdigest()
                    if digest in expected_digests:
                        hit = (length, digest)
                        if hit not in seen:
                            seen.add(hit)
                            matches.append(hit)

    if home_user_digests:
        home_digest_set = set(home_user_digests)
        for home_match in _LOCAL_HOME_PATH_RE.finditer(normalized):
            username = home_match.group(1)
            digest = hashlib.sha256(username.encode("utf-8")).hexdigest()
            hit = (len(username), digest)
            if hit in home_digest_set and hit not in seen:
                seen.add(hit)
                matches.append(hit)

    return matches


def _minimal_valid_config() -> dict:
    return {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "schema_version": "1.0.0",
        "project": {
            "name": "sample-service",
            "description": "Generic sample project",
            "default_branch": "main",
            "primary_languages": ["python"],
            "build_system": "python",
        },
        "paths": {
            "production_paths": ["src/"],
            "test_paths": ["tests/"],
            "non_production_paths": ["ai/", "docs/"],
            "production_config_files": ["pyproject.toml"],
            "default_forbidden_paths": ["src/"],
        },
        "verification": {
            "post_integration_commands": [
                {
                    "name": "unit-tests",
                    "command": ["python3", "-B", "-m", "unittest", "discover", "-s", "tests"],
                    "timeout_seconds": 180,
                }
            ],
            "targeted_test_command_hint": "python3 -B -m unittest tests/test_sample.py",
            "build_serialization": {"enabled": False, "lock_name": "default_build_lock"},
        },
        "documentation": {
            "required_paths": [
                "ai/project/overview.md",
                "ai/project/architecture.md",
                "ai/project/conventions.md",
                "ai/project/build-and-test.md",
                "ai/project/test-blockers.md",
            ],
            "optional_paths": ["ai/project/glossary.md"],
            "testing_guide_path": None,
            "decisions_dir": "ai/project/decisions/",
        },
        "cleanup": {
            "ignored_build_paths": ["build/", "__pycache__/"],
            "ignored_file_extensions": [".pyc", ".log", ".tmp"],
            "path_extension_allowlists": {"build/": [".whl", ".tar.gz", ".log"]},
            "always_ignored_files": [".DS_Store", "Thumbs.db"],
        },
        "worktree": {
            "strategy": "sibling",
            "nested_dir": ".worktrees",
            "branch_prefix": "worktree",
            "max_workers": 4,
            "cleanup_require_operator_auth": False,
        },
        "validation_adapters": {
            "static_mock_cleanup": {"enabled": False},
            "compilation_error_detection": {"enabled": False},
            "custom_validators": [],
        },
    }


class TestProjectContract(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.repo_root = Path(self.temp_dir.name)
        (self.repo_root / "ai" / "core" / "schemas").mkdir(parents=True, exist_ok=True)
        (self.repo_root / "ai" / "project" / "decisions").mkdir(parents=True, exist_ok=True)
        shutil.copy2(
            FRAMEWORK_ROOT / DEFAULT_SCHEMA_REL_PATH,
            self.repo_root / DEFAULT_SCHEMA_REL_PATH,
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _write_config(self, data: dict) -> Path:
        cfg_path = self.repo_root / DEFAULT_CONFIG_REL_PATH
        cfg_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return cfg_path

    def _create_required_docs(self, cfg: dict) -> None:
        for rel in cfg["documentation"]["required_paths"]:
            p = self.repo_root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("# Doc\n", encoding="utf-8")
        tguide = cfg["documentation"].get("testing_guide_path")
        if tguide:
            p = self.repo_root / tguide
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("# Guide\n", encoding="utf-8")

    def test_01_schema_file_is_valid_draft07(self) -> None:
        schema = load_schema(FRAMEWORK_ROOT / DEFAULT_SCHEMA_REL_PATH)
        self.assertEqual(schema["$schema"], "http://json-schema.org/draft-07/schema#")
        self.assertEqual(schema["properties"]["schema_version"]["enum"], ["1.0.0"])
        self.assertFalse(schema["additionalProperties"])

    def test_02_framework_self_config_and_docs_pass(self) -> None:
        cfg = load_project_config(FRAMEWORK_ROOT, verify_docs=True)
        self.assertEqual(cfg.project.name, "ai-autonomous-engineering-framework")
        self.assertEqual(cfg.project.default_branch, "main")
        self.assertEqual(cfg.worktree.strategy, "sibling")
        self.assertTrue(is_production_path(cfg, "scripts/project_contract.py"))
        self.assertTrue(is_test_path(cfg, "tests/test_project_contract.py"))
        self.assertFalse(is_production_path(cfg, "tests/test_project_contract.py"))
        self.assertFalse(is_production_path(cfg, "docs/platform/project-adoption-guide.md"))

    def test_03_project_templates_copy_cleanly_and_validate(self) -> None:
        shutil.copytree(
            FRAMEWORK_ROOT / "templates" / "project",
            self.repo_root / "ai" / "project",
            dirs_exist_ok=True,
        )
        cfg = load_project_config(self.repo_root, verify_docs=True)
        self.assertEqual(cfg.project.name, "my-project")
        self.assertEqual(cfg.worktree.strategy, "sibling")

    def test_04_missing_config_fails_closed(self) -> None:
        with self.assertRaises(ProjectContractError) as ctx:
            load_project_config(self.repo_root)
        self.assertEqual(ctx.exception.code, "ERR_PROJECT_CONFIG_MISSING")

    def test_05_malformed_json_fails_closed(self) -> None:
        (self.repo_root / DEFAULT_CONFIG_REL_PATH).write_text("{bad json", encoding="utf-8")
        with self.assertRaises(ProjectContractError) as ctx:
            load_project_config(self.repo_root)
        self.assertEqual(ctx.exception.code, "ERR_PROJECT_CONFIG_INVALID_JSON")

    def test_06_unknown_property_fails_closed(self) -> None:
        cfg = _minimal_valid_config()
        cfg["unexpected_field"] = True
        self._write_config(cfg)
        with self.assertRaises(ProjectContractError) as ctx:
            load_project_config(self.repo_root)
        self.assertEqual(ctx.exception.code, "ERR_PROJECT_CONFIG_SCHEMA_VIOLATION")

    def test_07_empty_verification_commands_fails_closed(self) -> None:
        cfg = _minimal_valid_config()
        cfg["verification"]["post_integration_commands"] = []
        self._write_config(cfg)
        with self.assertRaises(ProjectContractError) as ctx:
            load_project_config(self.repo_root)
        self.assertEqual(ctx.exception.code, "ERR_VERIFICATION_COMMANDS_MISSING")

    def test_08_shell_string_instead_of_argv_array_fails_closed(self) -> None:
        cfg = _minimal_valid_config()
        cfg["verification"]["post_integration_commands"][0]["command"] = "pytest -q"
        self._write_config(cfg)
        with self.assertRaises(ProjectContractError) as ctx:
            load_project_config(self.repo_root)
        self.assertEqual(ctx.exception.code, "ERR_PROJECT_CONFIG_SCHEMA_VIOLATION")

    def test_09_duplicate_verification_command_names_fail_closed(self) -> None:
        cfg = _minimal_valid_config()
        cmd2 = copy.deepcopy(cfg["verification"]["post_integration_commands"][0])
        cfg["verification"]["post_integration_commands"].append(cmd2)
        self._write_config(cfg)
        with self.assertRaises(ProjectContractError) as ctx:
            load_project_config(self.repo_root)
        self.assertEqual(ctx.exception.code, "ERR_VERIFICATION_COMMANDS_DUPLICATE")

    def test_10_path_traversal_and_absolute_paths_fail_closed(self) -> None:
        for bad_path in ("../outside/", "/abs/path/", "C:\\windows\\path"):
            cfg = _minimal_valid_config()
            cfg["paths"]["production_paths"] = [bad_path]
            self._write_config(cfg)
            with self.assertRaises(ProjectContractError, msg=f"Should reject {bad_path}") as ctx:
                load_project_config(self.repo_root)
            self.assertEqual(ctx.exception.code, "ERR_UNSAFE_PATH_CONFIG")

    def test_11_missing_required_docs_fail_closed_when_verify_docs_enabled(self) -> None:
        cfg = _minimal_valid_config()
        self._write_config(cfg)
        with self.assertRaises(ProjectContractError) as ctx:
            load_project_config(self.repo_root, verify_docs=True)
        self.assertEqual(ctx.exception.code, "ERR_PROJECT_DOCS_MISSING")
        self.assertIn("ai/project/overview.md", ctx.exception.details)

    def test_12_enabled_adapters_require_config_fields(self) -> None:
        cfg = _minimal_valid_config()
        cfg["validation_adapters"]["static_mock_cleanup"] = {"enabled": True}
        self._write_config(cfg)
        with self.assertRaises(ProjectContractError) as ctx:
            load_project_config(self.repo_root)
        self.assertEqual(ctx.exception.code, "ERR_ADAPTER_CONFIG_INVALID")

        cfg = _minimal_valid_config()
        cfg["validation_adapters"]["compilation_error_detection"] = {"enabled": True}
        self._write_config(cfg)
        with self.assertRaises(ProjectContractError) as ctx:
            load_project_config(self.repo_root)
        self.assertEqual(ctx.exception.code, "ERR_ADAPTER_CONFIG_INVALID")

    def test_13_classifiers_and_worktree_resolution(self) -> None:
        cfg_raw = _minimal_valid_config()
        cfg_raw["worktree"]["strategy"] = "nested"
        cfg_raw["worktree"]["nested_dir"] = ".wt"
        self._write_config(cfg_raw)
        self._create_required_docs(cfg_raw)
        cfg = load_project_config(self.repo_root, verify_docs=True)

        self.assertTrue(is_production_path(cfg, "src/core/engine.py"))
        self.assertTrue(is_production_path(cfg, "pyproject.toml"))
        self.assertFalse(is_production_path(cfg, "tests/test_engine.py"))
        self.assertFalse(is_production_path(cfg, "build/out.log"))
        self.assertTrue(is_allowlisted_cleanup_path(cfg, "build/artifact.whl"))
        self.assertFalse(is_allowlisted_cleanup_path(cfg, "build/secret.env"))
        self.assertTrue(is_allowlisted_cleanup_path(cfg, ".DS_Store"))

        nested_wt = resolve_worktree_dir(cfg, "st-01")
        self.assertEqual(nested_wt, (self.repo_root / ".wt" / "st-01").resolve())

        cmds = resolve_verification_commands(cfg, ["unit-tests"])
        self.assertEqual(len(cmds), 1)
        with self.assertRaises(ProjectContractError) as ctx:
            resolve_verification_commands(cfg, ["nonexistent"])
        self.assertEqual(ctx.exception.code, "ERR_VERIFICATION_COMMAND_UNKNOWN")

    def test_14_cli_returns_zero_on_valid_and_nonzero_on_invalid(self) -> None:
        rc_ok = contract_cli_main(["--repo-root", str(FRAMEWORK_ROOT), "--verify-docs"])
        self.assertEqual(rc_ok, 0)

        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(SCRIPTS_DIR / "project_contract.py"),
                "--repo-root",
                str(self.repo_root),
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 1)
        payload = json.loads(proc.stdout)
        self.assertFalse(payload["success"])
        self.assertEqual(payload["error_code"], "ERR_PROJECT_CONFIG_MISSING")

    def test_15_template_placeholder_commands_fail_closed_at_resolution(self) -> None:
        shutil.copytree(
            FRAMEWORK_ROOT / "templates" / "project",
            self.repo_root / "ai" / "project",
            dirs_exist_ok=True,
        )
        cfg = load_project_config(self.repo_root, verify_docs=True)
        with self.assertRaises(ProjectContractError) as ctx:
            resolve_verification_commands(cfg)
        self.assertEqual(ctx.exception.code, "ERR_VERIFICATION_COMMAND_PLACEHOLDER")

    def test_16_multi_stack_configs_with_adapters_validate_cleanly(self) -> None:
        gradle_like = _minimal_valid_config()
        gradle_like["project"]["name"] = "mobile-app"
        gradle_like["project"]["default_branch"] = "develop"
        gradle_like["project"]["primary_languages"] = ["kotlin", "java"]
        gradle_like["project"]["build_system"] = "gradle"
        gradle_like["paths"] = {
            "production_paths": ["app/src/main/", "core/src/main/"],
            "test_paths": ["*/src/test*", "*/src/androidTest*"],
            "non_production_paths": ["ai/", "docs/"],
            "production_config_files": ["build.gradle.kts", "settings.gradle.kts"],
            "default_forbidden_paths": ["app/src/main/"],
        }
        gradle_like["verification"]["post_integration_commands"] = [
            {
                "name": "jvm-unit-tests",
                "command": ["./gradlew", ":app:testDebugUnitTest"],
                "timeout_seconds": 900,
                "unset_env_vars": ["ANDROID_PREFS_ROOT"],
            }
        ]
        gradle_like["verification"]["build_serialization"] = {"enabled": True, "lock_name": "gradle_lock"}
        gradle_like["cleanup"] = {
            "ignored_build_paths": ["build/", ".gradle/", ".idea/shelf/"],
            "ignored_file_extensions": [".class", ".jar", ".aar", ".log"],
            "path_extension_allowlists": {".gradle/": [".bin", ".lock", ".properties"]},
            "always_ignored_files": [".DS_Store", ".idea/workspace.xml"],
        }
        gradle_like["validation_adapters"] = {
            "static_mock_cleanup": {
                "enabled": True,
                "file_extensions": [".kt", ".java"],
                "test_path_patterns": ["*/src/test/*", "*/src/androidTest/*"],
                "setup_patterns": ["mockkStatic(", "mockkObject("],
                "cleanup_patterns": ["unmockkAll("],
            },
            "compilation_error_detection": {
                "enabled": True,
                "error_patterns": ["Unresolved reference", "BUILD FAILED"],
            },
            "custom_validators": [
                {
                    "id": "lint-check",
                    "enabled": True,
                    "command": ["./gradlew", ":app:lintDebug"],
                    "timeout_seconds": 300,
                    "fail_on_error": True,
                }
            ],
        }
        self._write_config(gradle_like)
        self._create_required_docs(gradle_like)
        cfg = load_project_config(self.repo_root, verify_docs=True)
        self.assertTrue(cfg.validation_adapters.static_mock_cleanup.enabled)
        self.assertTrue(is_production_path(cfg, "app/src/main/App.kt"))
        self.assertTrue(is_production_path(cfg, "build.gradle.kts"))
        self.assertFalse(is_production_path(cfg, "app/src/test/AppTest.kt"))
        self.assertTrue(is_allowlisted_cleanup_path(cfg, ".gradle/caches/foo.bin"))
        self.assertEqual(resolve_worktree_dir(cfg, "st-02"), (self.repo_root.parent / f"{self.repo_root.name}-st-02").resolve())

    @staticmethod
    def _is_excluded_workspace_artifact(file_path: Path, root: Path) -> bool:
        rel_parts = file_path.relative_to(root).parts
        return len(rel_parts) >= 4 and rel_parts[:2] == ("ai", "work")

    def test_17_no_proprietary_or_personal_references_in_framework_repo(self) -> None:
        for file_path in sorted(FRAMEWORK_ROOT.rglob("*")):
            if not file_path.is_file() or "__pycache__" in file_path.parts or ".git" in file_path.parts:
                continue
            if self._is_excluded_workspace_artifact(file_path, FRAMEWORK_ROOT):
                continue
            content = file_path.read_text(encoding="utf-8", errors="ignore")
            matches = _find_forbidden_digest_matches(content)
            self.assertEqual(
                matches,
                [],
                f"Forbidden identifier digest(s) {matches} matched in public file '{file_path}'",
            )

    def test_18_dot_prefix_paths_and_dot_slash_normalization(self) -> None:
        self.assertFalse(_match_path_rule(".gradle/caches/foo.bin", "gradle/"))
        self.assertFalse(_match_path_rule("gradle/wrapper/gradle-wrapper.properties", ".gradle/"))
        self.assertFalse(_match_path_rule(".idea/workspace.xml", "idea/"))
        self.assertFalse(_match_path_rule("idea/notes.txt", ".idea/"))
        self.assertFalse(_match_path_rule("./gradle/wrapper/gradle-wrapper.properties", "./.gradle/"))

        self.assertTrue(_match_path_rule("./.gradle/caches/foo.bin", ".gradle/"))

    def test_19_public_scan_excludes_only_workspace_subdirectories(self) -> None:
        # Direct files under ai/work/ (3 components) remain scanned
        self.assertFalse(self._is_excluded_workspace_artifact(FRAMEWORK_ROOT / "ai" / "work" / "README.md", FRAMEWORK_ROOT))
        self.assertFalse(self._is_excluded_workspace_artifact(FRAMEWORK_ROOT / "ai" / "work" / ".gitignore", FRAMEWORK_ROOT))
        self.assertFalse(self._is_excluded_workspace_artifact(FRAMEWORK_ROOT / "ai" / "work" / "notes.md", FRAMEWORK_ROOT))
        # Branch workspace directories and nested descendants (4+ components) are excluded
        self.assertTrue(self._is_excluded_workspace_artifact(FRAMEWORK_ROOT / "ai" / "work" / "branch-slug" / "plan.md", FRAMEWORK_ROOT))
        self.assertTrue(self._is_excluded_workspace_artifact(FRAMEWORK_ROOT / "ai" / "work" / "branch-slug" / "sub" / "plan.md", FRAMEWORK_ROOT))
        # Public framework files remain scanned
        for rel in (
            "scripts/review_plan.py",
            "ai/core/orchestrator.md",
            "docs/platform/workflow-guide.md",
            "tests/test_review_plan.py",
            "examples/python-service/app.py",
        ):
            self.assertFalse(self._is_excluded_workspace_artifact(FRAMEWORK_ROOT / rel, FRAMEWORK_ROOT))
        self.assertTrue(_match_path_rule("./.gradle/caches/foo.bin", "./.gradle/"))
        self.assertTrue(_match_path_rule("./src/app.py", "./src/"))
        self.assertTrue(_match_path_rule("././src/sub/app.py", "./src/"))

        cfg_raw = _minimal_valid_config()
        cfg_raw["paths"]["production_paths"] = ["./app/src/main/"]
        cfg_raw["paths"]["production_config_files"] = ["./gradle/", "build.gradle.kts"]
        cfg_raw["cleanup"]["ignored_build_paths"] = ["./.gradle/", "build/"]
        cfg_raw["cleanup"]["path_extension_allowlists"] = {"./.gradle/": [".bin", ".lock"]}
        self._write_config(cfg_raw)
        self._create_required_docs(cfg_raw)
        cfg = load_project_config(self.repo_root, verify_docs=True)

        self.assertTrue(is_production_path(cfg, "gradle/wrapper/gradle-wrapper.properties"))
        self.assertTrue(is_production_path(cfg, "./gradle/wrapper/gradle-wrapper.properties"))
        self.assertTrue(is_production_path(cfg, "./app/src/main/Main.kt"))
        self.assertFalse(is_production_path(cfg, ".gradle/caches/foo.bin"))
        self.assertFalse(is_production_path(cfg, "./.gradle/caches/foo.lock"))

        self.assertFalse(is_allowlisted_cleanup_path(cfg, "gradle/wrapper/gradle-wrapper.properties"))
        self.assertTrue(is_allowlisted_cleanup_path(cfg, ".gradle/caches/foo.bin"))
        self.assertTrue(is_allowlisted_cleanup_path(cfg, "./.gradle/caches/foo.bin"))

    def test_19_forbidden_reference_scanner_precision_and_self_hygiene(self) -> None:
        # 1. Confirm the test file itself contains none of the prohibited plaintext identifiers.
        test_source = Path(__file__).read_text(encoding="utf-8")
        self.assertEqual(_find_forbidden_digest_matches(test_source), [])

        # 2. Confirm digest-based substring detection catches standalone, mixed-case,
        # path-embedded, CamelCase, and snake_case occurrences, and home-path detection
        # catches leaked personal home directories without blocking copyright notices.
        probe_token = "acme_internal_codename"
        probe_specs = ((len(probe_token), hashlib.sha256(probe_token.encode("utf-8")).hexdigest()),)
        for sample in (
            "acme_internal_codename",
            "ACME_INTERNAL_CODENAME",
            "Acme_Internal_Codename",
            "/Users/developer/workspace/acme_internal_codename/app/Main.kt",
            "Myacme_internal_codenameApplication",
            "legacy_acme_internal_codename_guide",
        ):
            self.assertEqual(
                _find_forbidden_digest_matches(sample, specs=probe_specs, home_user_digests=()),
                list(probe_specs),
                f"Expected digest match for sample: {sample!r}",
            )

        home_probe = "acme_dev_user"
        home_probe_specs = ((len(home_probe), hashlib.sha256(home_probe.encode("utf-8")).hexdigest()),)
        for leaked_path in (
            "/Users/acme_dev_user/Documents/project",
            "/home/acme_dev_user/workspace/project",
            "C:\\Users\\acme_dev_user\\workspace\\project",
        ):
            self.assertEqual(
                _find_forbidden_digest_matches(leaked_path, specs=(), home_user_digests=home_probe_specs),
                list(home_probe_specs),
                f"Expected home-path digest match for sample: {leaked_path!r}",
            )

        # Copyright attribution and unrelated generic strings must not match.
        self.assertEqual(
            _find_forbidden_digest_matches("Copyright 2026 Pawan Kumar Rajotiya"),
            [],
        )
        for clean_sample in (
            "acme_internal_code",
            "acme_internal_codenam",
            "sample-android-app",
            "python-service-template",
        ):
            self.assertEqual(
                _find_forbidden_digest_matches(clean_sample, specs=probe_specs, home_user_digests=()),
                [],
            )
            self.assertEqual(_find_forbidden_digest_matches(clean_sample), [])

        # 3. Confirm ordinary generic documentation and examples produce zero false positives.
        doc_and_example_paths = [
            FRAMEWORK_ROOT / "README.md",
            FRAMEWORK_ROOT / "CONTRIBUTING.md",
            FRAMEWORK_ROOT / "LICENSE",
            FRAMEWORK_ROOT / "NOTICE",
            FRAMEWORK_ROOT / "docs" / "platform" / "quick-start.md",
            FRAMEWORK_ROOT / "docs" / "platform" / "project-adoption-guide.md",
        ]
        for example_dir in (
            FRAMEWORK_ROOT / "examples" / "android-gradle",
            FRAMEWORK_ROOT / "examples" / "python-service",
        ):
            if example_dir.exists():
                doc_and_example_paths.extend(
                    sorted(p for p in example_dir.rglob("*") if p.is_file())
                )

        self.assertGreaterEqual(len(doc_and_example_paths), 8)
        for doc_path in doc_and_example_paths:
            self.assertTrue(doc_path.is_file(), f"Missing doc/example path: {doc_path}")
            content = doc_path.read_text(encoding="utf-8", errors="ignore")
            self.assertEqual(
                _find_forbidden_digest_matches(content),
                [],
                f"Unexpected forbidden digest match in generic doc '{doc_path}'",
            )
            self.assertEqual(
                _find_forbidden_digest_matches(content, specs=probe_specs, home_user_digests=()),
                [],
                f"Unexpected probe digest match in generic doc '{doc_path}'",
            )

    def test_20_cleanup_retention_and_worktree_lifecycle_defaults_and_overrides(self) -> None:
        # 1. Backward-compatible defaults when optional retention and lifecycle keys are omitted.
        base_cfg = _minimal_valid_config()
        self._write_config(base_cfg)
        cfg = load_project_config(self.repo_root)
        self.assertTrue(cfg.worktree.auto_cleanup_on_completion)
        self.assertTrue(cfg.worktree.retire_integrated_branches)
        self.assertIsNone(cfg.worktree.stale_terminal_worktree_ttl_hours)
        self.assertEqual(cfg.cleanup.retention.ledger_compaction_threshold_events, 500)
        self.assertEqual(cfg.cleanup.retention.max_snapshot_events, 100)
        self.assertEqual(cfg.cleanup.retention.max_build_tombstones, 200)
        self.assertEqual(cfg.cleanup.retention.max_run_state_files, 20)
        self.assertEqual(cfg.cleanup.retention.max_archived_bundles, 20)
        self.assertEqual(cfg.cleanup.retention.retention_max_age_days, 180)

        # 2. Explicit overrides and partial retention section validate cleanly.
        custom_cfg = _minimal_valid_config()
        custom_cfg["worktree"]["auto_cleanup_on_completion"] = False
        custom_cfg["worktree"]["retire_integrated_branches"] = False
        custom_cfg["worktree"]["stale_terminal_worktree_ttl_hours"] = 48
        custom_cfg["cleanup"]["retention"] = {
            "ledger_compaction_threshold_events": 120,
            "max_run_state_files": 5,
        }
        self._write_config(custom_cfg)
        cfg2 = load_project_config(self.repo_root)
        self.assertFalse(cfg2.worktree.auto_cleanup_on_completion)
        self.assertFalse(cfg2.worktree.retire_integrated_branches)
        self.assertEqual(cfg2.worktree.stale_terminal_worktree_ttl_hours, 48)
        self.assertEqual(cfg2.cleanup.retention.ledger_compaction_threshold_events, 120)
        self.assertEqual(cfg2.cleanup.retention.max_run_state_files, 5)
        self.assertEqual(cfg2.cleanup.retention.max_snapshot_events, 100)
        self.assertEqual(cfg2.cleanup.retention.retention_max_age_days, 180)

        # Explicit null TTL is valid.
        custom_cfg["worktree"]["stale_terminal_worktree_ttl_hours"] = None
        self._write_config(custom_cfg)
        self.assertIsNone(load_project_config(self.repo_root).worktree.stale_terminal_worktree_ttl_hours)

        # 3. Invalid types, unknown keys, or out-of-range limits fail closed.
        invalid_mutations = [
            lambda d: d["worktree"].__setitem__("auto_cleanup_on_completion", "true"),
            lambda d: d["worktree"].__setitem__("stale_terminal_worktree_ttl_hours", 0),
            lambda d: d["cleanup"].__setitem__("retention", {"unknown_limit": 10}),
            lambda d: d["cleanup"].__setitem__("retention", {"ledger_compaction_threshold_events": 0}),
            lambda d: d["cleanup"].__setitem__("retention", {"max_archived_bundles": True}),
            lambda d: d["cleanup"].__setitem__("retention", None),
        ]
        for mutate in invalid_mutations:
            bad = _minimal_valid_config()
            mutate(bad)
            self._write_config(bad)
            with self.assertRaises(ProjectContractError) as ctx:
                load_project_config(self.repo_root)
            self.assertEqual(ctx.exception.code, "ERR_PROJECT_CONFIG_SCHEMA_VIOLATION")

    def test_commit_policy_and_feature_docs_dir_defaults_and_validation(self) -> None:
        # 1. Defaults apply when optional keys are omitted.
        base_cfg = _minimal_valid_config()
        self._write_config(base_cfg)
        cfg = load_project_config(self.repo_root)
        self.assertEqual(cfg.documentation.feature_docs_dir, "docs/")
        self.assertEqual(cfg.commit_policy.format, "conventional")
        self.assertIsNone(cfg.commit_policy.ticket_pattern)

        # 2. Valid explicit overrides pass schema and runtime validation.
        custom_cfg = _minimal_valid_config()
        custom_cfg["documentation"]["feature_docs_dir"] = "docs/features/"
        custom_cfg["commit_policy"] = {
            "format": "jira-prefix",
            "ticket_pattern": r"^[A-Z]+-\d+$",
        }
        self._write_config(custom_cfg)
        cfg2 = load_project_config(self.repo_root)
        self.assertEqual(cfg2.documentation.feature_docs_dir, "docs/features/")
        self.assertEqual(cfg2.commit_policy.format, "jira-prefix")
        self.assertEqual(cfg2.commit_policy.ticket_pattern, r"^[A-Z]+-\d+$")

        # 3. Removed enforcement switches fail closed due to additionalProperties: false.
        for removed_key in ("require_ticket", "ask_once_if_missing"):
            bad = _minimal_valid_config()
            bad["commit_policy"] = {removed_key: True}
            self._write_config(bad)
            with self.assertRaises(ProjectContractError) as ctx:
                load_project_config(self.repo_root)
            self.assertEqual(ctx.exception.code, "ERR_PROJECT_CONFIG_SCHEMA_VIOLATION")

        # 4. Unsafe feature_docs_dir fails closed.
        for unsafe_path in ("../outside/", "/abs/docs/"):
            bad = _minimal_valid_config()
            bad["documentation"]["feature_docs_dir"] = unsafe_path
            self._write_config(bad)
            with self.assertRaises(ProjectContractError):
                load_project_config(self.repo_root)

        # 5. Invalid regex in commit_policy.ticket_pattern fails closed.
        bad_regex = _minimal_valid_config()
        bad_regex["commit_policy"] = {"ticket_pattern": "[unclosed"}
        self._write_config(bad_regex)
        with self.assertRaises(ProjectContractError):
            load_project_config(self.repo_root)


if __name__ == "__main__":
    unittest.main()
