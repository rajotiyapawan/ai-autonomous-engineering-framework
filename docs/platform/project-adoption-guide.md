# Adopting the Autonomous Engineering Framework in Any Repository

This guide explains how a **new (empty)** or **existing** repository integrates with the Universal Core using the **Project Integration Contract** ([`ai/core/contracts/core-project-boundary.md`](../../ai/core/contracts/core-project-boundary.md)).

See also the developer-focused [`docs/platform/quick-start.md`](quick-start.md), [`docs/platform/feature-parity-matrix.md`](feature-parity-matrix.md), and working examples under [`examples/`](../../examples/).

---

## 1. Quick Start (Single-Command Bootstrap)

1. **Bootstrap Universal Core & Project Integration** (never overwrites existing files):
   ```bash
   python3 -B /path/to/ai-autonomous-engineering-framework/scripts/bootstrap_project.py --target-repo .
   ```
2. **Optional — Read-Only Project Discovery (Evidence-Based Assistance)**:
   Inspect repository structure, build manifests, source/test paths, and candidate verification commands before editing configuration manually:
   ```bash
   # Default dry-run (zero filesystem writes; add --json for structured evidence/confidence output)
   python3 -B scripts/discover_project.py --target-repo . --json

   # Write proposal drafts into a separate directory (never overwrites existing files or live ai/project/)
   python3 -B scripts/discover_project.py --target-repo . --write-proposal ai/work/adopt-proposal
   ```
   - **Read-only & non-destructive**: Default mode produces zero disk writes. `--write-proposal <dir>` rejects the repo root, symlinked directories, and live `ai/project/`, and fails closed on any filename collision without overwriting existing files.
   - **No command execution**: Inferred verification commands are derived statically and never executed; review every `(not run)` command before adopting it.
   - **Strict check (`--strict`)**: Exits non-zero if the generated proposal has schema/semantic errors, unresolved `<...>` placeholders, or multi-stack ambiguity.
   - **Sensitive-file & symlink safety**: Skips `.env*`, `local.properties`, key/keystore files, `.git/`, and escaping symlinks.
3. **Verify Starter Structure**: Inspect the generated `ai/project/` files (seeded from [`templates/project/`](../../templates/project/)).
4. **Configure `ai/project/config.json`**:
   Update:
   - `project.name`, `project.default_branch`, `project.primary_languages`, `project.build_system`
   - `paths.production_paths`, `paths.test_paths`, `paths.production_config_files`, `paths.default_forbidden_paths`
   - `verification.post_integration_commands` with at least one real `argv` test command (no shell strings)
   - `cleanup.ignored_build_paths` and `cleanup.ignored_file_extensions`
   - `worktree.strategy` (`"sibling"` recommended for clean repo trees, or `"nested"` with `.worktrees` in `.gitignore`)
5. **Fill In Declarative Docs**:
   Replace `<...>` placeholders in `ai/project/overview.md`, `architecture.md`, `conventions.md`, `build-and-test.md`, and `test-blockers.md`.
6. **Validate Fail-Closed Contract**:
   ```bash
   python3 -B scripts/project_contract.py --repo-root . --verify-docs
   ```
   A `0` exit code confirms schema compliance, path safety, non-empty verification commands, and presence of all required documentation.

---

## 2. Example Configurations by Technology Stack

### A. Python Repository (`unittest` / `pytest`)

```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "schema_version": "1.0.0",
  "project": {
    "name": "billing-service",
    "default_branch": "main",
    "primary_languages": ["python"],
    "build_system": "python"
  },
  "paths": {
    "production_paths": ["src/"],
    "test_paths": ["tests/"],
    "non_production_paths": ["ai/", "docs/"],
    "production_config_files": ["pyproject.toml"],
    "default_forbidden_paths": ["src/"]
  },
  "verification": {
    "post_integration_commands": [
      {
        "name": "pytest",
        "command": ["python3", "-B", "-m", "pytest", "-q"],
        "timeout_seconds": 300
      }
    ],
    "targeted_test_command_hint": "python3 -B -m pytest tests/test_example.py"
  },
  "documentation": {
    "required_paths": [
      "ai/project/overview.md",
      "ai/project/architecture.md",
      "ai/project/conventions.md",
      "ai/project/build-and-test.md",
      "ai/project/test-blockers.md"
    ],
    "testing_guide_path": null
  },
  "cleanup": {
    "ignored_build_paths": ["__pycache__/", ".pytest_cache/", "build/", "dist/"],
    "ignored_file_extensions": [".pyc", ".pyo", ".log", ".tmp"]
  },
  "worktree": {
    "strategy": "sibling",
    "branch_prefix": "worktree",
    "max_workers": 4
  }
}
```

### B. Node.js / TypeScript Repository (`npm` / `vitest`)

```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "schema_version": "1.0.0",
  "project": {
    "name": "web-portal",
    "default_branch": "main",
    "primary_languages": ["typescript"],
    "build_system": "npm"
  },
  "paths": {
    "production_paths": ["src/", "packages/"],
    "test_paths": ["tests/", "**/*.test.ts", "**/*.spec.ts"],
    "production_config_files": ["package.json", "tsconfig.json"],
    "default_forbidden_paths": ["src/"]
  },
  "verification": {
    "post_integration_commands": [
      {
        "name": "typecheck",
        "command": ["npm", "run", "typecheck"],
        "timeout_seconds": 180
      },
      {
        "name": "unit-tests",
        "command": ["npm", "test", "--", "--run"],
        "timeout_seconds": 300
      }
    ]
  },
  "documentation": {
    "required_paths": [
      "ai/project/overview.md",
      "ai/project/architecture.md",
      "ai/project/conventions.md",
      "ai/project/build-and-test.md",
      "ai/project/test-blockers.md"
    ]
  },
  "cleanup": {
    "ignored_build_paths": ["dist/", ".turbo/", "coverage/"],
    "ignored_file_extensions": [".js", ".d.ts", ".map", ".log", ".json"]
  },
  "worktree": {
    "strategy": "nested",
    "nested_dir": ".worktrees",
    "max_workers": 4
  }
}
```

### C. Multi-Module Gradle / JVM Repository (with Optional Validation Adapters)

```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "schema_version": "1.0.0",
  "project": {
    "name": "mobile-client",
    "default_branch": "develop",
    "primary_languages": ["kotlin", "java"],
    "build_system": "gradle"
  },
  "paths": {
    "production_paths": ["app/src/main/", "core/src/main/"],
    "test_paths": ["*/src/test*", "*/src/androidTest*"],
    "production_config_files": ["build.gradle.kts", "settings.gradle.kts", "gradle/libs.versions.toml"],
    "default_forbidden_paths": ["app/src/main/"]
  },
  "verification": {
    "post_integration_commands": [
      {
        "name": "unit-tests",
        "command": ["./gradlew", ":app:testDebugUnitTest"],
        "timeout_seconds": 900,
        "unset_env_vars": ["ANDROID_PREFS_ROOT"]
      }
    ],
    "build_serialization": {
      "enabled": true,
      "lock_name": "gradle_build_lock"
    }
  },
  "documentation": {
    "required_paths": [
      "ai/project/overview.md",
      "ai/project/architecture.md",
      "ai/project/conventions.md",
      "ai/project/build-and-test.md",
      "ai/project/test-blockers.md"
    ],
    "testing_guide_path": "ai/project/testing-guide.md"
  },
  "cleanup": {
    "ignored_build_paths": ["build/", ".gradle/", ".idea/shelf/"],
    "ignored_file_extensions": [".class", ".jar", ".aar", ".log", ".tmp"],
    "path_extension_allowlists": {
      ".gradle/": [".bin", ".lock", ".lck", ".properties", ".cache", ".log"]
    }
  },
  "worktree": {
    "strategy": "sibling",
    "max_workers": 4
  },
  "validation_adapters": {
    "static_mock_cleanup": {
      "enabled": true,
      "file_extensions": [".kt", ".java"],
      "test_path_patterns": ["*/src/test/*", "*/src/androidTest/*"],
      "setup_patterns": ["mockkStatic(", "mockkObject("],
      "cleanup_patterns": ["unmockkAll(", "unmockkStatic(", "unmockkObject("]
    },
    "compilation_error_detection": {
      "enabled": true,
      "error_patterns": ["Unresolved reference", "BUILD FAILED", "KAPT FAILED"]
    }
  }
}
```

---

## 3. Troubleshooting Fail-Closed Validation Errors

- **`ERR_PROJECT_CONFIG_MISSING`**: `ai/project/config.json` does not exist. Copy `templates/project/config.json`.
- **`ERR_VERIFICATION_COMMANDS_MISSING`**: `verification.post_integration_commands` is empty or has an empty `command` array. Supply at least one real command.
- **`ERR_UNSAFE_PATH_CONFIG`**: A configured path starts with `/`, contains `..`, or uses a Windows drive letter. Replace with a repository-relative path.
- **`ERR_PROJECT_DOCS_MISSING`**: Run with `--verify-docs` reported missing files from `documentation.required_paths`. Create them from `templates/project/`.
