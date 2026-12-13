# Quick Start Guide: Adopting the Framework in Any Repository

This guide walks developers through adopting the **AI Autonomous Engineering Framework** in an existing (or brand-new) repository using the single non-destructive bootstrap command, configuring the contract, validating governance, running an approved plan, recovering from failures, and safely upgrading Universal Core releases.

---

## Prerequisites

- **Python 3.9+** (standard library only — no `pip install` or virtual environment required)
- **Git 2.30+** (`git worktree`, `git merge-base`, `git status --porcelain=z`)
- A local clone of [`ai-autonomous-engineering-framework`](https://github.com/rajotiyapawan/ai-autonomous-engineering-framework) (`git clone https://github.com/rajotiyapawan/ai-autonomous-engineering-framework.git`)

---

## 1. Initial Setup (Single Bootstrap Command)

From the root of your existing target repository (or using `--target-repo`), run the single bootstrap command:

```bash
python3 -B /path/to/ai-autonomous-engineering-framework/scripts/bootstrap_project.py \
  --target-repo .
```

Optional preview before writing:

```bash
python3 -B /path/to/ai-autonomous-engineering-framework/scripts/bootstrap_project.py \
  --target-repo . \
  --dry-run \
  --json
```

### What This Creates (and Never Overwrites)

- **Universal Core**: `AI_RULES.md`, `PLATFORM.md`, `ai/core/`, `scripts/`, `templates/project/`
- **Agent Pointers (create-if-missing)**: `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`
- **Project Integration Templates (create-if-missing)**: `ai/project/config.json`, `overview.md`, `architecture.md`, `conventions.md`, `build-and-test.md`, `test-blockers.md`, `testing-guide.md`, `glossary.md`, `decisions/README.md`
- **Runtime Work Directory (create-if-missing)**: `ai/work/README.md`, `ai/work/.gitignore`

> **Non-Destructive Guarantee**: Initial bootstrap never overwrites any pre-existing file in your repository—including existing source code, `README.md`, `LICENSE`, `.gitignore`, `AGENTS.md`, or any existing files under `ai/project/` and `ai/work/`.

Add local runtime ignore entries to your repository's `.gitignore` if not already ignored:

```gitignore
.worktrees/
.artifacts/
ai/work/.local/
.scheduler_state.lock
.git/approval.key
```

---

## 2. Configuration (`ai/project/config.json` & Docs)

Edit `ai/project/config.json` so the Universal Core knows your repository's branch, source paths, and verification commands. Missing or placeholder verification commands fail closed by design.

1. Set `project.name`, `project.default_branch`, `project.primary_languages`, and `project.build_system`.
2. Configure `paths.production_paths`, `paths.test_paths`, `paths.non_production_paths`, and `paths.default_forbidden_paths`.
3. Replace the starter placeholder under `verification.post_integration_commands` with explicit `argv` arrays (never shell strings):
   - See the complete Python example in [`examples/python-service/`](../../examples/python-service/).
   - See the complete Android/Gradle example in [`examples/android-gradle/`](../../examples/android-gradle/).
   - See additional stack recipes in [`docs/platform/project-adoption-guide.md`](project-adoption-guide.md).
4. Replace `<...>` placeholders in `ai/project/overview.md`, `architecture.md`, `conventions.md`, `build-and-test.md`, and `test-blockers.md` with observed facts from your repository.

---

## 3. Validation

Before authoring or executing any autonomous plan, verify the machine-readable contract and platform state validator both exit `0`:

```bash
python3 -B scripts/project_contract.py --repo-root . --verify-docs --json
python3 -B scripts/validate_platform_state.py --repo-root .
```

Common fail-closed setup diagnostics:
- `ERR_PROJECT_CONFIG_MISSING`: `ai/project/config.json` does not exist.
- `ERR_VERIFICATION_COMMAND_PLACEHOLDER`: starter `<your-test-runner>` tokens were not replaced in `ai/project/config.json`.
- `ERR_PROJECT_DOCS_MISSING`: one or more paths listed in `documentation.required_paths` are absent.

---

## 4. Execution (`ONE HUMAN APPROVAL → VERIFIED DELIVERY`)

Assume your current Git branch is `feature/example` (branch slug: `feature-example`).

1. **Author the Plan**: Copy `ai/core/templates/plan.md` to `ai/work/feature-example/plan.md`, declare a `Production changes` table if modifying production paths, and define subtasks (`### Subtask st-01 (...)`) under `## Proposed Changes`.
2. **Materialize Subtasks**:
   ```bash
   python3 -B scripts/materialize_plan.py \
     --plan-file ai/work/feature-example/plan.md \
     --branch feature-example \
     --repo-root .
   ```
3. **Validate Plan & Subtask Contracts**:
   ```bash
   python3 -B scripts/validate_platform_state.py --repo-root . --require-plan
   ```
4. **Approve Once (Interactive SEC-03 Human Gate)**:
   ```bash
   python3 -B scripts/approve_plan.py --repo-root . --branch-slug feature-example
   ```
   Or preview orchestration preflight safely first:
   ```bash
   python3 -B scripts/run_orchestrated_plan.py \
     --plan-file ai/work/feature-example/plan.md \
     --branch feature-example \
     --repo-root . \
     --dry-run
   ```
5. **Execute Autonomous Orchestration**:
   ```bash
   python3 -B scripts/run_orchestrated_plan.py \
     --plan-file ai/work/feature-example/plan.md \
     --branch feature-example \
     --repo-root .
   ```
   Review verified evidence in `ai/work/feature-example/execution_report.md` and `execution_report.json`.

---

## 5. Recovery

All recovery paths are non-destructive (never calling `git reset --hard`, `git clean -fd`, or `git restore`):

- **Interrupted Run / Ledger Replay**: Re-running `scripts/schedule_task_dag.py --repo-root . --branch-slug <slug> --schedule` automatically executes the 4-phase recovery protocol (truncate incomplete EOF, verify HMAC/SHA-256 hash chain, cross-check `LEDGER_ANCHOR`, replay delta events).
- **Coordinator Merge Conflict (`NEEDS_REVIEW`)**: Coordinator runs `git merge --abort` and preserves the worker branch/worktree. Inspect the preserved worktree, resolve conflicts against the coordinator branch, commit, and re-run integration.
- **Dirty Working Tree (`ERR_PREFLIGHT_BASELINE_DIRTY`)**: Commit, stash manually, or exclude non-overlapping paths cleanly before re-running preflight—the framework refuses to touch pre-existing developer edits.
- **Expired or Invalidated Approval (`ERR_APPROVAL_MANIFEST_EXPIRED` / `ERR_APPROVAL_MANIFEST_INVALIDATED`)**: If `plan.md` or subtask files changed after signing, re-run `scripts/approve_plan.py --repo-root . --branch-slug <slug> --overwrite`.
- **Stale Worktree or Lock Contention (`ERR_STATE_LOCK_ACQUISITION_FAILED`)**: Verify no active `schedule_task_dag.py` process holds `.scheduler_state.lock` (`ps aux | grep schedule_task_dag`); remove stale orphan worktrees explicitly via `git worktree remove` only after reviewing unmerged commits.

---

## 6. Framework Updates (Upgrading Universal Core Safely)

When upgrading to a newer release of `ai-autonomous-engineering-framework`, run `--upgrade`:

```bash
python3 -B /path/to/updated/ai-autonomous-engineering-framework/scripts/bootstrap_project.py \
  --target-repo . \
  --upgrade
```

### What `--upgrade` Guarantees

1. **Updates Only Universal Core Files**: Refreshes `AI_RULES.md`, `PLATFORM.md`, `ai/core/**` (including `ai/core/FRAMEWORK_VERSION`), `scripts/*.py` matching Core modules, and `templates/project/**`.
2. **Preserves Project Integration Byte-for-Byte**: Takes a SHA-256 snapshot of every file under `ai/project/**` and `ai/work/**` before updating and verifies every digest matches after completion (failing closed with `ERR_PROJECT_INTEGRATION_MUTATED` on any unexpected change).
3. **Preserves Custom Repo Files**: Never overwrites your `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, custom scripts under `scripts/`, source files, `README.md`, `LICENSE`, or `.gitignore`.

After upgrading, inspect diffs and re-run contract validation:

```bash
git --no-pager diff ai/project/
python3 -B scripts/project_contract.py --repo-root . --verify-docs --json
python3 -B scripts/validate_platform_state.py --repo-root .
```
