# Context & Token Management

Canonical universal rules for preserving evidence, decisions, and state across phases, workers, and sessions while managing token budgets safely.

## Authoritative Source-of-Truth Reload Order
When starting a session, switching workers, or recovering from context truncation, reload state in this exact order:
1. **Live VCS Baseline**: `git --no-pager status --short`, current branch, and `HEAD` SHA.
2. **Governance Entry**: `AI_RULES.md` and `PLATFORM.md`.
3. **Active Plan**: `ai/work/<branch-slug>/plan.md` (approved scope, baseline, locked contracts, `STRATEGY_DECISION_RECORD`).
4. **Latest Handoff**: Most recent file in `ai/work/<branch-slug>/handoffs/`.
5. **Active Scope Only**: Current subtask `plan.md` (for workers) and only the specific source/test files in scope.

## Context Checkpoints (Phases & Workers)
At the end of each phase and in every subtask handoff, record a compact **Context Checkpoint** in `handoff.md` targeting **15 lines**:
- **HEAD / Baseline**: Active branch, full or short SHA, and pre-existing dirty paths.
- **Verified Facts**: Concrete observations with `file:line` references.
- **Locked Decisions / Contracts**: Approved scope, interfaces, and invariants.
- **Active Constraints / Blockers**: Safety gates, open questions, or `UNVERIFIED` items.
- **Next Immediate Step**: Single concrete action for the next phase or worker.

> **Hard Invariant**: The 15-line target is a conciseness guideline, never a truncation rule. Expand concisely when needed so you **never discard essential evidence, approvals, constraints, or failure traces**.

## Token-Budget Management & Summarization
- Prefer targeted searches and line-range reads before loading whole files.
- Do not paste full raw logs or diffs into `plan.md` or handoffs; record concise summaries with the exact command, exit code, and key passing/failing lines (preserving Proof-of-Failure excerpts).
- When summarizing, never drop safety rules, approval status, baseline diffs, or `UNVERIFIED` markers.

## Truncated or Missing Context Recovery
If context is truncated, stale, or uncertain:
1. **Stop guessing immediately** — do not rely on unverified memory of file contents, approvals, or test results.
2. Execute the **Authoritative Source-of-Truth Reload Order** above.
3. Cross-check assumptions against live files and `git --no-pager status --short`.
4. Explicitly list any missing or inaccessible artifact and ask the user before proceeding.
