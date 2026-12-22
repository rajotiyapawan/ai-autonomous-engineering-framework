# AI Autonomous Engineering Framework

[![CI](https://github.com/rajotiyapawan/ai-autonomous-engineering-framework/actions/workflows/ci.yml/badge.svg)](https://github.com/rajotiyapawan/ai-autonomous-engineering-framework/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)

**ONE HUMAN APPROVAL → AUTONOMOUS FRAMEWORK EXECUTION → VERIFIED DELIVERY**

A project-agnostic, fail-closed autonomous AI engineering framework built on the **Python 3 standard library** and **Git worktree isolation**. It turns a single approved implementation plan into dependency-ordered subtask execution, isolated worktrees, runtime-observed verification, coordinator `--no-ff` integration, and evidence-backed delivery across any language or build system.

---

## Key Capabilities

- **Two-Layer Separation (`Universal Core` ↔ `Project Integration`)**: Core orchestration engines contain zero repository-specific assumptions and read all repository details from a validated [`ai/project/config.json`](ai/project/config.json) contract.
- **Structured Specifications & Acceptance Criteria Closure**: Drafts and validates specifications against [`specification.schema.json`](ai/core/schemas/specification.schema.json) and enforces completion evidence via [`closure.schema.json`](ai/core/schemas/closure.schema.json).
- **Plan Materialization & DAG Scheduling**: Materializes implementation plans into canonical `ai/work/<branch-slug>/subtasks/<id>/plan.md` contracts (`scripts/materialize_plan.py`), detects cycles and ownership overlaps, and dispatches waves (`scripts/schedule_task_dag.py`).
- **Single-Approval Manifest & Scope Locking**: One interactive IAD challenge creates an HMAC-SHA256 `.approval_manifest.json` (Schema `2.1.0`) bound to repository, branch, HEAD, run, plan, subtasks, governance, and worker count (`scripts/approve_plan.py`).
- **Universal Engineering Rules v1**: Root-cause failure trail & confirmation standards ([`ai/core/debugging.md`](ai/core/debugging.md)), downstream impact analysis, 8-section flow/HLD/LLD documentation with Mermaid criteria, blocking new-feature documentation, code-comment quality rules, and mandatory per-work-unit commit/ticket confirmation ([`ai/core/principles.md`](ai/core/principles.md)).
- **Context & Token Management**: Authoritative reload order, 15-line target context checkpoints preserving essential evidence, token-budget summarization, and truncated-context recovery ([`ai/core/context.md`](ai/core/context.md)).
- **Isolated Execution & Sanitized Worker Environments**: Provisions `sibling` or `nested` Git worktrees, strips approval/ambient secrets from worker subprocesses (`scripts/subprocess_utils.py`), and supports two-phase host-assisted `PREPARE` / `FINALIZE` execution (`scripts/autonomous_worker_runner.py`).
- **Coordinator Integration & Generic Verification**: Merges verified worktree commits with `--no-ff`, verifies commit ancestry, and executes configured `argv`-only verification commands (`scripts/coordinate_integration.py`).
- **Crash Recovery & Non-Destructive Cleanup**: Maintains a hash-chained event ledger (`.scheduler_events.jsonl`), recovers interrupted runs deterministically, and preserves uncommitted developer worktrees unless all cleanup predicates and optional operator authorization pass (`scripts/workspace_cleanup.py`).

---

## Architecture

| Layer | Paths | Responsibility |
| :--- | :--- | :--- |
| **Universal Core** | [`ai/core/`](ai/core/), [`scripts/`](scripts/) | Project-agnostic orchestration, validation, DAG scheduling, approval manifests, schemas, workflows, and cleanup engines. |
| **Project Integration** | [`ai/project/`](ai/project/) | Machine-readable [`ai/project/config.json`](ai/project/config.json) contract plus declarative `overview.md`, `architecture.md`, `conventions.md`, `build-and-test.md`, `test-blockers.md`, and ADRs (`decisions/`). |
| **Starter Templates** | [`templates/project/`](templates/project/) | Clean generic starter configuration and docs for bootstrapping new or existing repositories. |
| **Runtime Workspaces** | [`ai/work/`](ai/work/) | Branch-scoped `plan.md`, `subtasks/`, `.approval_manifest.json`, telemetry, and execution reports (ephemeral task state). |

---

## Requirements

- **Python 3.9+** (standard library only — zero external `pip` dependencies)
- **Git 2.30+** (with `git worktree`, `git merge-base`, and `git status --porcelain=z`)

---

## Installation & Quick Verification

Clone the [official repository](https://github.com/rajotiyapawan/ai-autonomous-engineering-framework) (no external Python packages required):

```bash
git clone https://github.com/rajotiyapawan/ai-autonomous-engineering-framework.git
cd ai-autonomous-engineering-framework
```

Verify the framework contract, platform state, and complete test suite:

```bash
python3 -B scripts/project_contract.py --repo-root . --verify-docs --json
python3 -B scripts/validate_platform_state.py --repo-root .
python3 -B -m unittest discover -s tests -p "test_*.py" -v
```

---

## Configuration (`ai/project/config.json`)

Every adopting repository configures its project identity, paths, verification commands, cleanup rules, and worktree policy in [`ai/project/config.json`](ai/project/config.json), validated against [`ai/core/schemas/project-config.schema.json`](ai/core/schemas/project-config.schema.json):

- `project`: `name`, `default_branch`, `primary_languages`, `build_system`
- `paths`: `production_paths`, `test_paths`, `non_production_paths`, `production_config_files`, `default_forbidden_paths`
- `verification`: `post_integration_commands` (explicit `argv` arrays, no shell strings), `targeted_test_command_hint`, `build_serialization`
- `documentation`: `required_paths`, `optional_paths`, `testing_guide_path`, `decisions_dir`
- `cleanup`: `ignored_build_paths`, `ignored_file_extensions`, `path_extension_allowlists`, `always_ignored_files`, and optional `retention` bounds (`ledger_compaction_threshold_events`, `max_snapshot_events`, `max_build_tombstones`, `max_run_state_files`, `max_archived_bundles`, `retention_max_age_days`)
- `worktree`: `strategy` (`"sibling"`, `"nested"`, or `"disabled"`), `nested_dir`, `branch_prefix`, `max_workers`, `cleanup_require_operator_auth`, `auto_cleanup_on_completion`, `retire_integrated_branches`, `stale_terminal_worktree_ttl_hours`
- `validation_adapters`: opt-in `static_mock_cleanup`, `compilation_error_detection`, and `custom_validators`
- `documentation.feature_docs_dir`: optional relative directory for feature documentation (default: `"docs/"`)
- `commit_policy`: optional `format` (default: `"conventional"`) and `ticket_pattern` regex (default: `null`; ticket discovery and user confirmation are universal core behavior)

**Fail-Closed Guarantee**: Missing `ai/project/config.json`, unconfigured `<your-test-runner>` placeholders, empty verification commands, or path-traversal configs (`..`, absolute paths) immediately fail closed with explicit `ERR_*` diagnostics rather than guessing defaults or passing silently.

---

## Adopting in a New or Existing Repository

Run the single non-destructive bootstrap command from your target repository:

```bash
python3 -B /path/to/ai-autonomous-engineering-framework/scripts/bootstrap_project.py --target-repo .
```

This creates `ai/project/` templates, `ai/work/` gitignores, and Universal Core files **without overwriting any pre-existing files** in your repository.

Optionally, run read-only project discovery ([`scripts/discover_project.py`](scripts/discover_project.py)) to gather static repository facts, evidence/confidence metadata, and non-overwriting adoption drafts before configuring `ai/project/config.json`:

```bash
# Dry-run by default (zero writes; never executes inferred commands)
python3 -B scripts/discover_project.py --target-repo . --json
# Optional: --strict (fail on incomplete/ambiguous proposals) and --write-proposal <separate-dir>
```

Next steps:
1. Configure `ai/project/config.json` (see [`examples/python-service/`](examples/python-service/) and [`examples/android-gradle/`](examples/android-gradle/)).
2. Populate declarative docs (`overview.md`, `architecture.md`, `conventions.md`, `build-and-test.md`, `test-blockers.md`).
3. Validate setup:
   ```bash
   python3 -B scripts/project_contract.py --repo-root . --verify-docs --json
   python3 -B scripts/validate_platform_state.py --repo-root .
   ```
4. Later, upgrade the Universal Core cleanly while preserving `ai/project/` and `ai/work/`:
   ```bash
   python3 -B /path/to/updated/ai-autonomous-engineering-framework/scripts/bootstrap_project.py --target-repo . --upgrade
   ```

See the step-by-step [`docs/platform/quick-start.md`](docs/platform/quick-start.md) and [`docs/platform/project-adoption-guide.md`](docs/platform/project-adoption-guide.md).

---

## Usage Workflow

1. **Author or Generate Plan**: Create `ai/work/<branch-slug>/plan.md` from [`ai/core/templates/plan.md`](ai/core/templates/plan.md) with `### Subtask st-xx (...)` blocks under `## Proposed Changes`.
2. **Materialize Subtasks**:
   ```bash
   python3 -B scripts/materialize_plan.py --plan-file ai/work/<branch-slug>/plan.md --branch <branch-slug>
   ```
3. **Validate Contracts & Subtask DAG**:
   ```bash
   python3 -B scripts/validate_platform_state.py --require-plan --repo-root .
   ```
4. **Approve Plan (Interactive Human Boundary)**:
   ```bash
   python3 -B scripts/approve_plan.py --branch-slug <branch-slug>
   ```
   Record the displayed run ID.
5. **Run Autonomous Orchestration Bridge**:
   ```bash
   python3 -B scripts/run_orchestrated_plan.py --plan-file ai/work/<branch-slug>/plan.md --branch <branch-slug> --run-id <printed-run-id>
   ```
   Review outputs in `ai/work/<branch-slug>/execution_report.md` and `ai/work/<branch-slug>/execution_report.json`.

---

## Documentation & Examples

- [`docs/platform/quick-start.md`](docs/platform/quick-start.md) — Quick Start adoption, validation, execution, recovery, and upgrade guide
- [`docs/platform/feature-parity-matrix.md`](docs/platform/feature-parity-matrix.md) — Feature-parity matrix comparing the original framework and Universal Core
- [`examples/python-service/`](examples/python-service/) — Working Python (`unittest`) integration example
- [`examples/android-gradle/`](examples/android-gradle/) — Working Android/Gradle (Kotlin + MockK adapter) integration example
- [`AI_RULES.md`](AI_RULES.md) — Canonical agent entry point and precedence rules
- [`ai/core/context.md`](ai/core/context.md) — Context checkpoints, token-budget management, and truncated-context recovery
- [`ai/core/debugging.md`](ai/core/debugging.md) — Failure-trail record and root-cause confirmation standard
- [`ai/core/principles.md`](ai/core/principles.md) — Engineering principles, code-comment quality, and per-work-unit commit policy
- [`PLATFORM.md`](PLATFORM.md) — Platform execution contract and governance invariants
- [`ai/core/contracts/core-project-boundary.md`](ai/core/contracts/core-project-boundary.md) — Universal Core ↔ Project Integration contract
- [`docs/platform/architecture.md`](docs/platform/architecture.md) — System architecture and state machine
- [`docs/platform/workflow-guide.md`](docs/platform/workflow-guide.md) — Step-by-step operational workflow
- [`docs/platform/security-and-approval.md`](docs/platform/security-and-approval.md) — Approval manifest security model and trust boundaries
- [`docs/platform/scheduler-and-worktrees.md`](docs/platform/scheduler-and-worktrees.md) — DAG scheduling, worktrees, and integration gates
- [`docs/platform/testing-and-validation.md`](docs/platform/testing-and-validation.md) — Test suites, validator usage, and OS-conditional skips
- [`docs/platform/project-adoption-guide.md`](docs/platform/project-adoption-guide.md) — Stack-specific adoption examples and troubleshooting
- [`docs/platform/operations-and-limitations.md`](docs/platform/operations-and-limitations.md) — Operating model, recovery, and limitations

---

## License

Copyright 2026 Pawan Kumar Rajotiya

Released under the [Apache License 2.0](LICENSE) (`SPDX-License-Identifier: Apache-2.0`). See [`NOTICE`](NOTICE) for attribution notices.
