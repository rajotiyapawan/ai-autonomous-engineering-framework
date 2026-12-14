# Feature-Parity Matrix: Original Framework vs. Extracted Universal Core

This matrix compares the capabilities of the original monolithic repository-embedded framework against the extracted, project-agnostic **Universal Core** (`ai/core/` + `scripts/` + `ai/project/config.json` contract).

**Legend**
- **Full Parity**: Preserved behavioral logic and fail-closed guarantees.
- **Generalized**: Core algorithm preserved; project-specific hardcoding moved into `ai/project/config.json` or opt-in adapters.
- **Excluded by Design**: Repository-specific fixtures, internal URLs/paths, or unsafe patterns intentionally omitted from the public Core.
- **Env-Conditional**: Implemented and test-covered, but full runtime verification depends on host OS facilities or external toolchain availability.

---

## 1. Subsystem Comparison Matrix

| Capability / Component | Original Source Framework | Extracted Universal Core | Status | Notes & Behavioral Differences |
| :--- | :--- | :--- | :--- | :--- |
| **Core ↔ Project Contract** | Implicit assumptions scattered across scripts and markdown rules | Explicit `ai/project/config.json` + Draft-07 `project-config.schema.json` + [`scripts/project_contract.py`](../../scripts/project_contract.py) | **Added / Enhanced** | Enforces fail-closed validation (`ERR_PROJECT_CONFIG_MISSING`, `ERR_VERIFICATION_COMMANDS_MISSING`, `ERR_UNSAFE_PATH_CONFIG`). |
| **Instruction Hierarchy & Entry Points** | `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `AI_RULES.md`, `PLATFORM.md`, `ai/core/` | Same root pointer & governance hierarchy with project facts routed to `ai/project/` | **Full Parity** | Project-specific docs are discovered via `documentation.required_paths` rather than hardcoded names. |
| **Spec Drafting & Closure Verification** | `validate_platform_state.py` + `specification.schema.json` + `closure.schema.json` | Identical spec generation, fingerprint binding, and closure validation | **Full Parity** | Covered by `tests/test_acceptance_criteria_closure.py`. |
| **Plan Materialization & Canonical Headers** | `materialize_plan.py` | Standardized canonical headers (`## Goal`, `## Category`, `## Depends On`, `## Allowed Files`, `## Forbidden Files`, `## Workspace Isolation Strategy`, `## Verification Commands`) | **Full Parity + Fixed** | Fixed header-name parity between `materialize_plan.py` and `validate_platform_state.py`; empty `## Forbidden Files` normalized cleanly. |
| **Platform State Validator** | `validate_platform_state.py` with hardcoded Android/Kotlin/MockK doc and path rules | Reads `documentation.*`, `paths.*`, and opt-in `validation_adapters` from `config.json` | **Generalized** | Static-mock cleanup (`mockkStatic`/`unmockkAll`) and compiler-error checks remain opt-in adapters via `validation_adapters`. |
| **Single Human Approval (SEC-03 & Model B)** | `approve_plan.py` + `TrustedApprovalSigner` (`Schema 2.1.0`, HMAC-SHA256) | Preserved interactive TTY guard, confirmation challenge, scope locking, and Model B key support | **Full Parity** | Covered by `tests/test_human_approval.py`. |
| **DAG Scheduling & Worktree Isolation** | `schedule_task_dag.py` with fixed `.worktrees/` and Gradle lock paths | Configurable `worktree.strategy` (`sibling` / `nested` / `disabled`), `max_workers`, `paths.default_forbidden_paths`, `build_serialization` | **Generalized** | Supports projects with no nested `.worktrees/` directory (default `sibling`) as well as `"nested"` and `"disabled"`. |
| **Crash Recovery & Hash-Chained Ledger** | 4-phase recovery (`EOF` truncate, chain validation, `LEDGER_ANCHOR`, delta replay) | Same recovery protocol plus automatic threshold compaction (`LEDGER_ANCHOR`), crash-safe `compaction_in_progress` recovery, bounded snapshots, and bounded run-state/tombstone retention | **Full Parity + Bounded** | Covered by `tests/test_schedule_task_dag.py` (`TestPhase3RetentionAndCompaction`). |
| **Coordinator `--no-ff` Merge & Verifier** | Gradle-hardcoded `CoordinatorVerifier` running `./gradlew` commands | Generic `CoordinatorVerifier` resolving `verification.post_integration_commands` via `resolve_verification_commands(config)` | **Generalized** | Fails closed if verification commands are missing or contain starter placeholders; uses sanitized `argv`-only execution (`shell=False`). |
| **Subprocess Environment Sanitization** | Ad-hoc env filtering inside worker/scheduler paths | Centralized [`scripts/subprocess_utils.py`](../../scripts/subprocess_utils.py) stripping approval/signing secrets and configured `unset_env_vars` | **Full Parity + Hardened** | Removes unsafe `shell=True` verification execution. |
| **Autonomous Worker Runner (`PREPARE`/`FINALIZE`)** | `autonomous_worker_runner.py` including hardcoded pilot/fixture cases | Generic adapter engine supporting subprocess, custom adapters, and `PREPARE`/`FINALIZE` handoffs | **Generalized** | Hardcoded project pilot fixtures removed from runtime source; non-Android E2E covered in `tests/test_e2e_generic_orchestration.py`. |
| **Workspace Cleanup & Reporting** | `workspace_cleanup.py` with Gradle/IDE path exclusions | 9-condition cleanup predicate, non-forced removal, terminal quarantine, conservative `git branch -d` retirement, interrupted recovery, & atomic `ExecutionReporter` (`execution-report.schema.json`) | **Generalized + Enhanced** | Reads `cleanup.*` and `worktree.*` (`cleanup_require_operator_auth`, `auto_cleanup_on_completion`, `retire_integrated_branches`) from `config.json`. |
| **AI Artifact Lifecycle Manager** | `manage_ai_artifacts.py` (`register`, `promote`, `archive`, `restore`, `cleanup`) | Generalized target merge branch (`config.project.default_branch`), project `decisions_dir`, zero-write `cleanup --dry-run`, & bounded `prune` archive retention | **Generalized + Enhanced** | Preserves all 9 cleanup safety invariants, unmerged/pinned/uncertain archives, and byte-for-byte archive restore (`tests/test_manage_ai_artifacts.py`). |
| **Non-Destructive Adoption & Safe Upgrade CLI** | Manual file copying (not present in source monorepo) | [`scripts/bootstrap_project.py`](../../scripts/bootstrap_project.py) (`--target-repo`, `--upgrade`, `--dry-run`) | **Added** | Copies Core + starter templates without overwriting existing files; `--upgrade` enforces SHA-256 preservation of `ai/project/` and `ai/work/`. |

---

## 2. Intentionally Removed / Excluded Items

| Item in Original Repo | Disposition | Reason |
| :--- | :--- | :--- |
| Product documentation, module inventories, ADRs, and architecture rules | **Excluded** | Moved to the adopter layer (`ai/project/`); replaced by clean [`templates/project/`](../../templates/project/) and stack examples under [`examples/`](../../examples/). |
| Proprietary test-blockers, legacy mocking guides, and internal CI scripts | **Excluded** | Specific to the source application; pattern preserved generically via `documentation.testing_guide_path` and `validation_adapters.static_mock_cleanup`. |
| Hardcoded pilot worker fixtures in `autonomous_worker_runner.py` | **Removed** | Replaced by repository-neutral unit/E2E test doubles inside `tests/`. |
| Default fallback shell command strings (`shell=True`) | **Removed** | Replaced by strict schema-enforced `argv` command arrays with fail-closed behavior. |

---

## 3. Unverified / Platform-Conditional Behavior

| Area | Current Verification State | Details |
| :--- | :--- | :--- |
| **Linux cgroups v2 Kernel Containment** | **Env-Conditional (Configured in CI)** | Tested via `TestLinuxCgroupV2Containment` in [`tests/test_schedule_task_dag.py`](../../tests/test_schedule_task_dag.py). Skips on macOS due to lack of Linux cgroups v2 kernel interface; `.github/workflows/ci.yml` configures `systemd-run --scope -p Delegate=yes` on `ubuntu-latest` and fails CI if skipped on Ubuntu. Pending live execution in GitHub Actions upon repository push. |
| **Windows Job Object Containment** | **Env-Conditional (Configured in CI)** | 5 tests in `TestWindowsJobObjectContainment` require Windows kernel Job Objects (`nt` / `ctypes.windll`); skipped on macOS and Linux. `.github/workflows/ci.yml` includes a `windows-latest` job (Python 3.10, 3.12) that enforces all 5 tests execute without skipping. Pending live execution in GitHub Actions upon repository push. |
| **Real Android/Gradle Compilation & Instrumentation** | **Example + Mocked Verification** | [`examples/android-gradle/`](../../examples/android-gradle/) demonstrates a complete Gradle/Kotlin project contract, compilation error adapter, and MockK cleanup adapter verified via schema/validator/E2E tests using a portable Gradle test stub; executing a real Android SDK / `./gradlew` build requires an installed JDK + Android SDK toolchain. |
| **Interactive TTY Approval Flow** | **Verified via Test Harness & Contract** | `approve_plan.py` enforces `sys.stdin.isatty()` in production; automated tests exercise TTY gating and HMAC signing/validation (`tests/test_human_approval.py`), while live developer TTY entry is performed manually per run. |
