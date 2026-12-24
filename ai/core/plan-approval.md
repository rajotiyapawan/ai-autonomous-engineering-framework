# Plan Approval Rules

## Core Rule
**Do not change production code without presenting an implementation plan and getting an approval for the same.** Before changing any tracked file, present an implementation plan and wait for the user's explicit approval. No automatic or unapproved edits are permitted. Plan approval does not authorize production changes unless the Production changes section is approved (`ai/core/production-code.md`).

## Approval Exemptions
No prior approval is needed for:
- Reading, searching, or inspecting the codebase.
- Executing build or test commands that do not alter tracked files.
- Writing or updating scratch files inside `ai/work/`.

## Required Plan Elements
Every plan (even for a 1-line change) must contain:
1. **Goal** and **Out of Scope** statements.
2. **Baseline**: baseline of pre-existing changes.
3. **Task Decomposition & Parallelization Strategy**: mandatory subtask breakdown, Category A/B/C/D classification, parametric cost-benefit evaluation, and DAG wave structure (for simple/single-file tasks, record a concise 1-paragraph assessment confirming sequential execution as optimal).
4. **Changes Table**: `file or area | what changes | why`.
5. **Production Changes Section**: `file path | module / class / function / symbol | new or existing | operation (add/modify/remove) | change & reason | why not avoidable | behavior impact` (required for production edits per `ai/core/production-code.md`; vague entries forbidden).
6. **Found, Not Changed**: List any discovered production bugs or smells left untouched.
7. **Ask-First Items**: List every trigger from `ai/core/safety.md` as its own line.
8. **Testing Plan**: Tests to add or run.
9. **Risks** & **Open Questions**.
10. **Phases**: Phased breakdown if the change is large.

## Definition of Large Changes
A change is large by default if it meets any of:
- Touches more than 5 files, or multiple modules/layers/features.
- Has roughly more than 300 changed lines, or mixes concerns (e.g. refactor + feature).
- Deletes/bulk-moves files, migrates data, or changes build/dependency configs.
- Cannot be verified in a single step.

## Phase Rules & Protocol
- Each phase must leave the build working, be reviewable, and be independently revertable.
- Order phases from low-risk/enabling to higher-risk.
- Track phase status (`Pending`, `Approved`, `In progress`, `Done`) and approval (`who`, `when`) in `ai/work/<branch-slug>/plan.md`.
- Execute ONLY the approved phase, verify it, update `plan.md`, report results, then STOP and wait for approval of the next phase (unless the user explicitly approved multiple phases up front).

## Approval Standard
- Approval requires an explicit statement from the user (e.g. "approved" or "proceed"). Silence or questions are not approval.
- If scope changes mid-task, STOP, update the plan with reasons, and request re-approval.
- Chat agents without filesystem access present the plan directly in chat and await approval there.

## Parallel Task Decomposition & Interface Contract Protocol
- Before proposing parallel subtasks, the Coordinator MUST evaluate coordination cost versus expected benefit per [`ai/core/orchestrator.md`](orchestrator.md). Parallelization is recommended only when expected time savings exceed setup and integration overhead.
- **Contract Locking Requirement**: For multi-layer parallel tasks within a module (such as Domain UseCases, Repository implementations, and ViewModel state management), the Coordinator MUST establish and lock interface contracts (DTOs, Repository interfaces, sealed UiState/Intent types) in `ai/work/<branch-slug>/plan.md` in Phase 1 before initiating parallel subagents.
- **Subtask Plan Protocol**: Delegated subtask plans MUST be saved to `ai/work/<branch-slug>/subtasks/<subtask-id>/plan.md`. Each subtask plan MUST specify the following mandatory sections:
  1. High-level goal (`Goal`).
  2. Category (`Category`: Independent | Contract-dependent | Sequential | Unsafe).
  3. Prerequisites (`Depends On`: `None` or list of subtask IDs e.g. `ST-01, ST-02`).
  4. Advisory file ownership list (`Allowed Files` and `Forbidden Files`).
  5. Chosen workspace isolation strategy (`Workspace Isolation Strategy`: Git worktree preferred, file-scoped shared workspace as documented fallback).
  6. Required verification commands and deliverables (`Verification Commands`).

## Consolidated Approval Manifest & Implementation Authorization Gate (v3.23)
- **Dependency Readiness vs. Implementation Authorization**:
  - `PENDING`: Prerequisites or scheduling conditions not satisfied.
  - `READY`: Prerequisites satisfied; task is eligible for queue consideration.
  - `AUTHORIZED`: Task is covered by a valid, explicitly user-approved implementation manifest (`.approval_manifest.json`) recording parent plan hash, subtask plan hashes, and explicit approval.
- **Interactive File-Based Plan Review Gate (Mandatory for New Approvals)**:
  - Before invoking `scripts/approve_plan.py` (or any new approval attempt calling `sign_manifest_with_user_confirmation()`), a separate `ai/work/<branch-slug>/plan_review.md` artifact (template: [`ai/core/templates/plan-review.md`](templates/plan-review.md)) MUST exist, match the current canonical `plan.md` SHA-256 and IAD SHA-256, contain zero `OPEN` or `ADDRESSED` comments, and have `Review Decision: READY_FOR_APPROVAL`. Reviewers may use `python3 -B scripts/review_plan.py ui` for host-independent interactive browser review.
  - **Clean ownership separation**: Do not embed inline human review comments inside `plan.md`. Humans record comments, change requests, and dispositions in `plan_review.md`. When revising `plan.md` (archiving the previous version first via `scripts/review_plan.py snapshot`), agents may only transition comments from `OPEN` to `ADDRESSED` with a non-empty `Agent Response` and MUST preserve the human's original comments. Only the human confirms `RESOLVED`, `WONTFIX`, or `DEFERRED` and updates `Review Decision: READY_FOR_APPROVAL`.
  - **One Human Approval**: Submitting `READY_FOR_APPROVAL` through the Interactive Plan Review UI (with zero `OPEN`/`ADDRESSED` comments and current Plan/IAD hashes) signs `.approval_manifest.json` and constitutes the single required human approval; agents must **not** ask the user to run `scripts/approve_plan.py` again and may proceed directly to `scripts/run_orchestrated_plan.py`. `scripts/approve_plan.py` remains available as the CLI/TTY alternative for workflows without interactive UI approval.
  - **Existing manifest compatibility**: Already-issued valid Schema v2.1.0 manifests without `plan_review.md` remain accepted by `validate_platform_state.py` with an advisory notice.
- **Approval Checkpoint**: Implementation must not begin until the user explicitly approves the complete implementation manifest covering parent plan and all subtask plans.
- **Approval Invalidation**: Adding a subtask, changing subtask goals, allowed/forbidden files, or dependencies invalidates approval (`ERR_APPROVAL_MANIFEST_INVALIDATED`), requiring renewed explicit user approval. Any edit to `plan.md`, subtask plans, or verification commands also marks `plan_review.md` stale (`ERR_PLAN_REVIEW_STALE`).
