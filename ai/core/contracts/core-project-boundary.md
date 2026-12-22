# Universal Core <-> Project Integration Boundary Contract (v1.0.0)

> **Status**: Authoritative Phase 2A Contract
> **Schema**: [`ai/core/schemas/project-config.schema.json`](../schemas/project-config.schema.json)
> **Loader & Validator**: [`scripts/project_contract.py`](../../../scripts/project_contract.py)

---

## 1. Architectural Separation of Concerns

The framework enforces a strict separation between four layers so the Universal Core can operate in any software repository—from an empty bootstrap repo to a multi-module monorepo—without modifying Core code:

| Layer | Repository Paths | Ownership | Project-Specific Knowledge Allowed? |
| :--- | :--- | :--- | :--- |
| **Universal Core** | `ai/core/`, `scripts/` | Framework maintainers | **No.** Zero repo names, personal paths, branch literals, or build-tool hardcoding. |
| **Shared Contract** | `ai/core/schemas/project-config.schema.json`, `ai/core/contracts/core-project-boundary.md`, `scripts/project_contract.py` | Framework maintainers | **No.** Defines the schema, typed configuration model, and fail-closed validation rules. |
| **Project Integration** | `ai/project/config.json`, `ai/project/*.md`, `ai/project/decisions/` | Adopting repository | **Yes.** Declares repo identity, branches, source/test paths, build/test commands, cleanup rules, and optional adapters. |
| **Runtime State** | `ai/work/` | Ephemeral per-branch execution | **Yes (local/task-scoped).** Never shipped in the Core distribution. |

### Boundary Invariant
Universal Core engines MUST read project-specific behavior **only** through `load_project_config()` in [`scripts/project_contract.py`](../../../scripts/project_contract.py) and declarative Markdown under `ai/project/`. Universal Core MUST NEVER infer build commands, branch names, production source prefixes, or language-specific linting rules via hardcoded defaults.

---

## 2. Machine-Readable Contract (`ai/project/config.json`)

Every adopting repository MUST provide `ai/project/config.json` conforming to `schema_version: "1.0.0"` in [`ai/core/schemas/project-config.schema.json`](../schemas/project-config.schema.json) (`additionalProperties: false` at root and all structured objects).

### Top-Level Sections

1. **`project`** — Identity and Git baseline
   - `name` (`string`, required): Machine-safe repository identifier.
   - `default_branch` (`string`, required): Canonical integration target branch (e.g., `main`).
   - `description` (`string`, optional): Short repository summary.
   - `primary_languages` (`string[]`, optional): Languages used in the repository.
   - `build_system` (`string`, optional): Primary toolchain (`python`, `gradle`, `npm`, `cargo`, `go`, `make`, `custom`, `none`).

2. **`paths`** — Source, test, governance, and subtask guard classification
   - `production_paths` (`string[]`, required, `minItems: 1`): Relative prefixes or globs treated as production code.
   - `test_paths` (`string[]`, required, `minItems: 1`): Relative prefixes or globs treated as automated tests.
   - `non_production_paths` (`string[]`, optional): Relative prefixes or files treated as non-production governance/docs (default: `["ai/", "docs/", "scripts/"]`).
   - `production_config_files` (`string[]`, optional): Files outside `production_paths` (e.g., `pyproject.toml`, `build.gradle.kts`) whose edits require production approval.
   - `default_forbidden_paths` (`string[]`, optional): Default protected paths enforced on subtasks when a subtask plan omits an explicit override.

3. **`verification`** — Post-integration and build serialization configuration
   - `post_integration_commands` (`VerificationCommand[]`, required, `minItems: 1`): Ordered commands executed by the Coordinator after `--no-ff` merge integration. Each entry specifies:
     - `name` (`string`, required, unique)
     - `command` (`string[]`, required, `minItems: 1`): Direct `argv` token list (no `shell=True` strings)
     - `timeout_seconds` (`integer`, optional, `1..7200`, default `600`)
     - `working_dir` (`string`, optional): Repository-relative working directory
     - `unset_env_vars` (`string[]`, optional): Environment variables stripped before execution
   - `targeted_test_command_hint` (`string | null`, optional): Agent guidance for single-test iteration.
   - `build_serialization` (`object`, optional): `{ "enabled": bool, "lock_name": string }`.

4. **`documentation`** — Declarative project truth discovery
   - `required_paths` (`string[]`, required, `minItems: 1`): Docs verified to exist when `--verify-docs` / `verify_docs=True` is enabled.
   - `optional_paths` (`string[]`, optional): Advisory documentation paths.
   - `testing_guide_path` (`string | null`, optional): Optional mocking/testing guide path (replaces hardcoded language-specific filenames).
   - `decisions_dir` (`string`, optional, default `"ai/project/decisions/"`).
   - `feature_docs_dir` (`string`, optional, default `"docs/"`): Repository-relative directory storing durable feature and flow documentation.

5. **`commit_policy`** — Optional commit-message convention and ticket detection
   - `format` (`string`, optional, default `"conventional"`): Commit-message format convention.
   - `ticket_pattern` (`string | null`, optional, default `null`): Optional regex pattern for detecting ticket/Jira IDs in branch names and task context.

6. **`cleanup`** — Ignored build directories, artifact allowlists, and bounded retention
   - `ignored_build_paths` (`string[]`, required): Build/cache directories excluded from main-repo leakage detection.
   - `ignored_file_extensions` (`string[]`, required): Benign extensions allowed inside `ignored_build_paths`.
   - `path_extension_allowlists` (`Record<string, string[]>`, optional): Per-directory extension overrides (consumed by workspace cleanup evaluation).
   - `always_ignored_files` (`string[]`, optional): Exact filenames/paths always treated as benign (default: `[".DS_Store", "Thumbs.db"]`).
   - `retention` (`object`, optional, `additionalProperties: false`): Bounded retention and compaction limits:
     - `ledger_compaction_threshold_events` (`integer`, `1..100000`, default `500`)
     - `max_snapshot_events` (`integer`, `1..10000`, default `100`)
     - `max_build_tombstones` (`integer`, `1..10000`, default `200`)
     - `max_run_state_files` (`integer`, `1..1000`, default `20`)
     - `max_archived_bundles` (`integer`, `1..1000`, default `20`)
     - `retention_max_age_days` (`integer`, `1..3650`, default `180`)

7. **`worker`** — Optional default implementation-capable worker command
   - `worker_cmd` (`string[]`, optional, `minItems: 1`, default `[]`): Default argv command array for subtask implementation execution.

8. **`worktree`** — Subtask filesystem isolation policy
   - `strategy` (`"sibling" | "nested" | "disabled"`, required):
     - `"sibling"`: `<repo_parent>/<repo_name>-<task_id>`
     - `"nested"`: `<repo_root>/<nested_dir>/<task_id>`
     - `"disabled"`: No isolated Git worktrees provisioned (`resolve_worktree_dir()` returns `None`)
   - `nested_dir` (`string`, optional, default `".worktrees"`): Relative path used when `strategy == "nested"`.
   - `branch_prefix` (`string`, optional, default `"worktree"`): Branch namespace for worker commits.
   - `max_workers` (`integer`, optional, `1..32`, default `4`).
   - `cleanup_require_operator_auth` (`boolean`, optional, default `false`).
   - `auto_cleanup_on_completion` (`boolean`, optional, default `true`): Whether normal orchestration automatically cleans up eligible terminal subtask worktrees.
   - `retire_integrated_branches` (`boolean`, optional, default `true`): Whether integrated worker branches are safely retired via non-forced `git branch -d` after worktree removal and ancestry verification.
   - `stale_terminal_worktree_ttl_hours` (`integer | null`, optional, `1..8760`, default `null`): Optional TTL in hours before clean terminal worktrees may be reclaimed (`null` disables age-based reclamation).

9. **`validation_adapters`** — Optional toolchain & language plugins
   - `static_mock_cleanup` (`{ enabled, file_extensions, test_path_patterns, setup_patterns, cleanup_patterns }`, optional): Opt-in check for static/global mock teardown in specified languages. Disabled unless explicitly enabled.
   - `compilation_error_detection` (`{ enabled, error_patterns }`, optional): Opt-in compiler/environment failure signature list rejecting invalid proof-of-failure traces.
   - `custom_validators` (`array`, optional): Project-defined validator commands (`{ id, enabled, description, command, timeout_seconds, fail_on_error }`).

---

## 3. Fail-Closed Guarantees & Error Matrix

Universal Core MUST abort execution and report a structured error rather than guessing defaults, silently passing verification (`sys.exit(0)`), or executing shell strings:

| Error Code | Trigger Condition | Fail-Closed Behavior |
| :--- | :--- | :--- |
| `ERR_PROJECT_CONFIG_MISSING` | `ai/project/config.json` does not exist. | Refuse orchestration/validation; instruct operator to copy `templates/project/config.json`. |
| `ERR_PROJECT_CONFIG_INVALID_JSON` | `config.json` fails JSON parsing. | Reject immediately with line/parse diagnostic. |
| `ERR_PROJECT_CONFIG_SCHEMA_VIOLATION` | Missing required fields, invalid types/patterns, unknown keys (`additionalProperties: false`), or invalid Git ref names. | Reject immediately with field-level schema error list. |
| `ERR_VERIFICATION_COMMANDS_MISSING` | `verification.post_integration_commands` is missing, empty (`[]`), or contains an empty `command` argv array. | Refuse integration verification; **NEVER** fall back to a no-op exit-0 command. |
| `ERR_VERIFICATION_COMMANDS_DUPLICATE` | Two verification commands share the same `name`. | Reject configuration as ambiguous. |
| `ERR_UNSAFE_PATH_CONFIG` | Any configured path contains `..`, NUL bytes, leading `/` or `\`, Windows drive prefixes (`C:\`), or escapes `repo_root`. | Reject before touching filesystem. |
| `ERR_PROJECT_DOCS_MISSING` | One or more `documentation.required_paths` (or configured `testing_guide_path` / `decisions_dir`) is missing when `verify_docs=True`. | Fail governance validation with exact missing path list. |
| `ERR_ADAPTER_CONFIG_INVALID` | Enabled adapter misses required patterns/extensions or `custom_validators` contains duplicate IDs or empty `command`. | Reject configuration cleanly. |
| `ERR_WORKTREE_STRATEGY_INVALID` | Unsupported worktree strategy value. | Refuse worktree resolution. |

---

## 4. Security & Trust Invariants

1. **Standard-Library Execution**: Contract loading and schema validation depend strictly on Python 3 standard library modules (`json`, `re`, `fnmatch`, `pathlib`, `dataclasses`).
2. **Argv-Only Commands**: `verification.post_integration_commands[*].command` and `validation_adapters.custom_validators[*].command` MUST be arrays of executable + argument strings so callers can execute via `subprocess.Popen(cmd, shell=False)`.
3. **Repository Containment**: Every path in `paths`, `documentation`, `cleanup`, and `worktree.nested_dir` is constrained inside `repo_root`.

---

## 5. Phase 2B Core Consumer Mapping

The following existing runtime components (left untouched in Phase 2A) will consume [`scripts/project_contract.py`](../../../scripts/project_contract.py) in Phase 2B:

| Core Module (Phase 2B) | Contract Fields Consumed |
| :--- | :--- |
| `validate_platform_state.py` | `documentation.required_paths`, `documentation.testing_guide_path`, `paths.*`, `validation_adapters.static_mock_cleanup`, `validation_adapters.compilation_error_detection` |
| `coordinate_integration.py` / `run_orchestrated_plan.py` | `verification.post_integration_commands`, `project.default_branch` |
| `schedule_task_dag.py` | `worktree.*`, `paths.default_forbidden_paths`, `verification.build_serialization`, `cleanup.ignored_build_paths` |
| `workspace_cleanup.py` | `cleanup.*`, `worktree.cleanup_require_operator_auth` |
