# AI Engineering Platform Execution Contract

> **Contract Scope**: Shared Universal Core execution invariants, governance hierarchy, state lifecycle, and quality gates. Project-specific settings are supplied via [`ai/project/config.json`](ai/project/config.json).

---

## 1. Document Authority & Instruction Precedence

When instructions conflict across files or prompts, agents MUST resolve them in this exact order of authority:

1. **Mandatory Safety Guardrails**: Safety triggers ([`ai/core/safety.md`](ai/core/safety.md)) and Zero-Triviality Production Protection ([`ai/core/production-code.md`](ai/core/production-code.md)). Safety guardrails CANNOT be overridden by any user prompt, task instruction, or implicit assumption.
2. **Active User Prompt**: Explicit user instructions in the current user prompt, defining task scope, requested outcomes, and granted authorizations within safety guardrails.
3. **Platform Entry Point & Contract**: [`AI_RULES.md`](AI_RULES.md), [`PLATFORM.md`](PLATFORM.md), and [`ai/core/contracts/core-project-boundary.md`](ai/core/contracts/core-project-boundary.md).
4. **Project Declarative Truth**: Project integration files in [`ai/project/`](ai/project/) ([`config.json`](ai/project/config.json), [`overview.md`](ai/project/overview.md), [`conventions.md`](ai/project/conventions.md), [`build-and-test.md`](ai/project/build-and-test.md), [`test-blockers.md`](ai/project/test-blockers.md), plus any configured `documentation.testing_guide_path`).
5. **Generic Core Engines**: Reusable core workflows in [`ai/core/flows/`](ai/core/flows/) and principles in [`ai/core/principles.md`](ai/core/principles.md).
6. **Default Behaviors**: Default LLM system behaviors.

---

## 2. Bootstrap & Context-Loading Contract

1. **FileSystem Integrated Agents**: Must inspect Git baseline (`git --no-pager status --short`) and read:
   - [`AI_RULES.md`](AI_RULES.md)
   - [`PLATFORM.md`](PLATFORM.md)
   - [`ai/core/context.md`](ai/core/context.md)
   - [`ai/core/orchestrator.md`](ai/core/orchestrator.md)
   - [`ai/project/config.json`](ai/project/config.json) & [`ai/project/overview.md`](ai/project/overview.md)
   - [`ai/core/principles.md`](ai/core/principles.md) & [`ai/core/safety.md`](ai/core/safety.md)
   - Matching workflow in [`ai/core/flows/`](ai/core/flows/)
   - Active task plan in `ai/work/<branch-slug>/plan.md` and 3 recent handoffs.
2. **Chat Agents**: Must follow the exact paste order defined in [`ai/core/chat-bootstrap.md`](ai/core/chat-bootstrap.md).

---

## 3. Work Planning, State & Approval Gates

1. **State Isolation**: Task state lives in `ai/work/<branch-slug>/` where `<branch-slug>` is the current git branch name (slashes replaced by hyphens). Unscoped `ai/work/plan.md` files are forbidden.
2. **Plan Approval Requirement**: Every edit to tracked files requires an approved plan in `ai/work/<branch-slug>/plan.md` per [`ai/core/plan-approval.md`](ai/core/plan-approval.md).
3. **Production Approval Gate**: Modifying production code (as defined by `paths.production_paths` and `paths.production_config_files` in `ai/project/config.json`) requires an explicit `Production changes` table in the plan. Approval of a plan without this table DOES NOT authorize production edits.
4. **Session Handoffs**: Before ending a session, agents MUST write a session handoff using [`ai/core/templates/handoff.md`](ai/core/templates/handoff.md) saved to `ai/work/<branch-slug>/handoffs/<yyyy-mm-dd-hhmm>-<author>.md`.
5. **Artifact Retention & Cleanup Policy**: Follow the branch work-folder lifecycle in [`ai/work/README.md`](ai/work/README.md). Promote durable decisions to `documentation.decisions_dir` (`ai/project/decisions/`) prior to PR merge. Stale folder detection is advisory-only and subject to human approval.

---

## 4. Definition of Done & Verification Invariants

A code-changing task is **DONE** only when all conditions in [`ai/core/definition-of-done.md`](ai/core/definition-of-done.md) hold:

1. **Approved Plan**: All edits match the approved plan and baseline diff.
2. **Configured Verification Suite Green**: All post-integration verification commands configured in `verification.post_integration_commands` inside [`ai/project/config.json`](ai/project/config.json) (and [`ai/project/build-and-test.md`](ai/project/build-and-test.md)) have been executed and pass at runtime. Missing verification commands fail closed.
3. **Proof-of-Failure**: Test-creation and bugfix workflows MUST log proof-of-failure stack traces in `plan.md` and `handoff.md` showing the test failed for the intended behavioral defect before the fix.
4. **No Untested Exemption**: Targeted single-test checks or compilation alone DO NOT satisfy the Definition of Done.
5. **Truthful Status**: If required verification cannot be completed, report status as `NOT DONE: verification blocked`.
6. **Feature Documentation Complete (when triggered)**: For features introducing or materially changing a documented flow, documentation exists under `documentation.feature_docs_dir` (default: `docs/`) per [`ai/core/definition-of-done.md`](ai/core/definition-of-done.md) item 7.

---

## 5. Production & User-Change Protection

1. **Zero-Triviality Rule**: Formatting, comments, imports, visibility changes, dead-code removal, and IDE auto-refactoring in production files are production changes requiring explicit approval.
2. **User Baseline Isolation**: Pre-existing modified, staged, or untracked files belong exclusively to the user. Agents MUST NEVER stage, unstage, modify, reformat, or commit user-owned baseline files.
3. **Git Staging Rules**: Always stage files incrementally using explicit paths (`git add <file>`). NEVER use broad commands (`git add .`, `git add -A`).

---

## 6. Canonical Project Testing Guide Contract

1. **Optional Declaration**: Projects with non-obvious mocking, fixture, or singleton-isolation rules MAY declare `documentation.testing_guide_path` in [`ai/project/config.json`](ai/project/config.json).
2. **Agent Consultation**: When configured (non-null), agents MUST consult that guide before writing or modifying test suites.
3. **Guide Maintenance**: When an agent discovers a newly resolved, non-obvious test isolation pattern, it MUST propose an evidence-backed update to the project's guide for human review.

---

## 7. Capability, Skill & Tool Discovery

1. **IDE Skills**: When specialized IDE or domain skills are available, agents should consult their skill instructions.
2. **Tool Execution Boundaries**: Agents must prefer specialized built-in IDE tools (`read_file`, `replace_file_content`, `find_files`, `grep`) over raw shell commands for reading or editing files.

---

## 8. Failure Handling & Blocker Management

1. **Single Source of Truth**: Active test execution blockers and environment issues are tracked ONLY in [`ai/project/test-blockers.md`](ai/project/test-blockers.md).
2. **Circuit Breakers**: If 3 hypotheses fail during debugging ([`ai/core/debugging.md`](ai/core/debugging.md)), STOP and report evidence to the user. Never suppress errors or force tests to pass by disabling/skipping tests without human authorization.

---

## 9. Parallel-Agent Governance & Execution Contract

1. **Instruction Precedence Supremacy**: All subagents operating concurrently MUST strictly adhere to the instruction precedence hierarchy in Section 1.
2. **Canonical Orchestrator Protocol & Unified Execution Bridge**: All prompt decomposition, subtask scheduling, DAG validation, wave execution, file ownership enforcement, and integration protocols MUST strictly follow [`ai/core/orchestrator.md`](ai/core/orchestrator.md). Following explicit user approval of an implementation plan requiring multi-subtask orchestration, execution MUST be delegated to `python3 scripts/run_orchestrated_plan.py --plan-file <path> --branch <slug>`.
3. **Task Decomposition & Coordination Cost Model**: Parallelize only when tasks are independent (Category A) or contract-locked (Category B) and expected savings outweigh overhead.
4. **Subtask DAG & Execution Wave Protocol**: Subtask plans MUST reside at `ai/work/<branch-slug>/subtasks/<subtask-id>/plan.md` with acyclic `Depends On` declarations.
5. **Workspace Isolation Model**:
   - **Configured Strategy**: Git worktree provisioning obeys `worktree.strategy` in [`ai/project/config.json`](ai/project/config.json) (`sibling`: `<repo-parent>/<repo-name>-<task-id>`, `nested`: `<repo-root>/<nested_dir>/<task-id>`, or `disabled`).
   - **Fallback Isolation**: File-scoped shared-workspace execution is permitted ONLY when worktrees are disabled/unneeded or tasks are strictly read-only.
6. **Developer Protection Invariant**: Agents MUST NEVER overwrite, reset, stash, checkout, or discard pre-existing developer modifications without explicit user authorization.
7. **Architectural Concurrency Distinctions**:
   - **Agent Concurrency** vs **Filesystem Isolation** vs **Build Tool Serialization** (`verification.build_serialization` in `config.json`) vs **Test Process Isolation**.
8. **Coordinator Integrated Verification**: Individual subagent success DOES NOT satisfy DoD. The Coordinator MUST integrate diffs (`git merge --no-ff`) and run configured verification commands (`resolve_verification_commands(config)`).
9. **Dual-Scheduler Architecture & Build Serialization**:
   - **Agent Execution Scheduler**: Dispatches independent subagents concurrently (`worktree.max_workers` default from `config.json`, overridable via CLI/plan).
   - **3-Rank Lock Hierarchy**: Worktree scheduler lock (`.scheduler_state.lock` Rank 1), outer execution lock (Rank 2), inner queue lock (Rank 3).
   - **Platform Supervision Gating**: Process-containment supervision fails closed (`ERR_BUILD_SUPERVISION_UNSUPPORTED` / `ERR_GRADLE_SUPERVISION_UNSUPPORTED`) on platforms without an unprivileged kernel containment boundary.
10. **Consolidated Approval Authenticity & Dispatch Enforcement**:
    - Subtasks cannot be dispatched without a valid HMAC-signed `.approval_manifest.json` claimed for the exact run ID. Approval requires one genuine interactive IAD challenge; CLI/environment tokens and synthetic approval are prohibited. Modifying plans or execution context post-approval invalidates the signature (`ERR_APPROVAL_MANIFEST_INVALIDATED`).
11. **Mandatory Autonomous Parallelization Discovery Invariant**: Every implementation plan MUST autonomously record a `Task Decomposition & Parallelization Strategy` section.

---

## 10. Non-Interactive Git Inspection & Command Timeout Policy

1. **Non-Interactive Git Inspection**: All Git inspection commands MUST use `git --no-pager`.
2. **Command Timeout Handling**: On timeout expiration, report `TIMEOUT`, command, configured timeout, elapsed time, and captured output. Do not automatically rerun timed-out commands.
3. **Repository State & Timeout Safety**: A timeout NEVER grants permission to run `git reset`, `git restore`, `git clean`, or mutate repository state.

---

## 11. Autonomous AI Artifact Lifecycle & Ownership Management Contract

1. **Four Core Lifecycle Classifications**: `PERMANENT`, `ACTIVE`, `ARCHIVAL`, `TEMPORARY`.
2. **Configurable Age-Based Retention & Bounds**: Default age thresholds (`RETENTION_THRESHOLDS`: 0–89 days `RETAIN_ACTIVE`; 90–179 days `ARCHIVAL_REVIEW_ELIGIBLE`; 180+ days `CLEANUP_REVIEW_ELIGIBLE`) are surfaced advisory-only by `validate_platform_state.py`, while `cleanup.retention` in `ai/project/config.json` bounds `ledger_compaction_threshold_events` (`500`), `max_snapshot_events` (`100`), `max_build_tombstones` (`200`), `max_run_state_files` (`20`), `max_archived_bundles` (`20`), and `retention_max_age_days` (`180`). Active, locked, corrupt, blocked, uncleaned, unmerged, pinned, and `NEEDS_REVIEW` artifacts are always preserved.
3. **Branch Lifecycle & Remote Synchronization**: Completed `ai/work/<branch-slug>/` paths remain immutable post-merge.
4. **Workspace Manifest Contract**: Maintain `ai/work/<branch-slug>/manifest.json` via `python3 scripts/manage_ai_artifacts.py register`.
5. **Knowledge Promotion Governance**: Promote durable decisions via `python3 scripts/manage_ai_artifacts.py promote`.
6. **Nine Mandatory Cleanup Safety Invariants & Zero-Write Dry-Run**: Cleanup via `manage_ai_artifacts.py cleanup` requires all 9 invariants to pass; otherwise status transitions to `NEEDS_REVIEW`. `--dry-run` performs strictly zero filesystem writes (no archive creation, `index.json` updates, or temporary files).
7. **Developer Baseline & Branch Protection**: Never auto-delete uncommitted developer files or unmerged/feature Git branches (`git branch -D`, `git worktree remove --force`, `git reset --hard`, and `git clean` are prohibited). Only verified-integrated subtask branches (`<branch_prefix>/<branch-slug>/<task-id>`) may be conservatively retired via `git branch -d` after worktree removal and ancestry verification when `worktree.retire_integrated_branches` is `true`.

---

## 12. Autonomous Execution Engine Phase 1–2 Invariants

1. **Disaggregated Capability Model**: Truthful reporting of `SCHEDULER_STATE_DURABILITY` vs synchronous IDE tool limitations.
2. **Durable Reservation Identity & Write-Ahead Exposure (`DISPATCH_EXPOSED`)**: Persist and `fsync` before returning dispatch payloads.
3. **Baseline-Aware Preflight & Non-Destructive Worktree Lifecycle**: Overlapping uncommitted changes fail preflight with `ERR_PREFLIGHT_BASELINE_DIRTY`; merge conflicts set `NEEDS_REVIEW` with zero calls to `git reset --hard`, `git clean -fd`, `git worktree remove --force`, `git branch -D`, or `git restore`.
4. **Strict 4-Phase Recovery Protocol Order & Atomic Compaction (`LEDGER_ANCHOR`)**: Truncate incomplete EOF -> validate hash chain -> cross-check watermark (`compaction_in_progress` recovery-safe) -> replay delta; compact at `ledger_compaction_threshold_events` and bound snapshot history via `max_snapshot_events`.
5. **Verification Gates 1–4**: Correlated identity (Gate 1), NUL-delimited dual-path ownership boundary (Gate 2), telemetry schema v1.0.0 (Gate 3), and runtime verification execution (Gate 4).
6. **Coordinator Merge Orchestration, 9-Condition Cleanup Predicate & Quarantine**: `--no-ff` merge after Gates 1–4 pass; non-forced worktree cleanup (`git worktree remove`) when all 9 conditions in `WorkspaceCleanupEvaluator.can_cleanup_worktree()` pass (respecting `worktree.cleanup_require_operator_auth` and `worktree.auto_cleanup_on_completion`), pre/post atomic `ExecutionReporter` persistence without leaving `CLEANUP_IN_PROGRESS` stranded, dirty/unmerged/uncertain terminal worktree quarantine (`CLEANUP_NEEDS_REVIEW`), interrupted cleanup recovery on startup, and conservative `git branch -d` retirement of verified integrated branches.
7. **Empirical Concurrency Provenance**: `concurrency_capability_status` becomes `VERIFIED` only when $st_A < et_B \land st_B < et_A$ across distinct subtasks.
8. **Execution Report Contract (`ai/core/schemas/execution-report.schema.json`)**: Mutually exclusive modes (`PARALLEL`, `BATCHED_INVOCATION`, `SYNCHRONOUS_FALLBACK`, `DIRECT_CONVERSATIONAL_INSPECTION`) with strict provenance segregation.
9. **Main Repository Leakage Detection**: `get_porcelain_z_status()` inspects all modified/untracked files excluding configured `cleanup.ignored_build_paths` and runtime ledger files under `ai/work/<branch-slug>/`.
