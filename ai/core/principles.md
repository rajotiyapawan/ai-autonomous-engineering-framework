# Core Engineering Principles

## Core Rule
- **Do not change production code without presenting an implementation plan and getting an approval for the same.**

## Understanding First
- Read relevant documentation and source code before making edits.
- Consult `ai/project/architecture.md` and `ai/project/conventions.md`.
- Never invent facts. Mark unverified assumptions as "unverified".

## Project Testing Guide Mandate
- Projects with specialized mocking, singleton, or fixture patterns MAY declare a canonical testing guide via `documentation.testing_guide_path` in `ai/project/config.json` (and reference it in `ai/project/conventions.md`).
- When configured, agents MUST consult that guide before creating or modifying test suites.
- The guide is project-specific and must not be replaced by invented generic assumptions about available test utilities or libraries.
- When an agent discovers a newly resolved, non-obvious test isolation pattern, it must propose an evidence-backed update to the project's guide.

## Minimal & Approved Changes
- Production code is sacred: **Do not change production code without presenting an implementation plan and getting an approval for the same** (`ai/core/production-code.md`).
- Never edit tracked files before the plan is approved (`ai/core/plan-approval.md`).
- Make the smallest change that completely satisfies the request.
- Do not refactor unrelated code or alter code style outside your task.
- Follow existing surrounding code conventions over personal preferences.

## Verification Integrity
- Never claim a build or test passed without executing it.
- Explicitly state if an environment limitation prevented running builds or tests.
- Verify changes using instructions in `ai/project/build-and-test.md`.
- Any flow that writes tests follows `ai/core/flows/test.md` quality rules.

## Code-Comment Quality Rules
- **Approval Safety**: Applies only to new code and already-approved edits. Per `ai/core/production-code.md`, never add or rewrite comments in unrelated existing production code without explicit approval in the `Production changes` table.
- **What / Why / How Balance**:
  - **Public APIs**: Concise summary of *what* it does, preconditions/invariants, and failure behavior (using the language format in `ai/project/conventions.md`).
  - **Inline Comments**: Explain ***why*** (rationale, invariants, platform/async quirks, workarounds) — never narrate *what* obvious code does.
  - **How**: Document only for non-obvious algorithms, concurrency ordering, or security invariants.

## Mandatory Per-Work-Unit Commit Policy
Every session, feature, and bug fix is an independent work unit. Ticket discovery and user confirmation are universal core behavior:
1. Check the current branch and task context for a Jira/ticket ID (using `commit_policy.ticket_pattern` in `ai/project/config.json` when configured).
2. If a ticket ID is detected, ask the user to confirm it.
3. If no ticket ID is detected, ask the user whether one exists for this work unit.
4. If the user confirms no ticket ID exists, proceed without one.
5. Never invent a ticket ID or automatically reuse one from another work unit.
6. Prepare the complete commit message using `commit_policy.format` (default: `"conventional"`) and the confirmed ticket ID, if available.
7. Present the proposed message and explicitly ask whether the user approves it.
8. If approved, use the exact approved message.
9. If rejected, ask whether the user wants to provide another message, wants another proposal, intends to commit themselves, or prefers another approach.
10. Never commit with an unapproved message or silently modify an approved message.
11. Preserve all existing explicit staging and commit authorization requirements in `ai/core/safety.md`.

## Communication & State
- If requirements are ambiguous, ask all clarifying questions in a single batch.
- Maintain branch task state in `ai/work/<branch-slug>/`.
- Keep `ai/` documentation concise; do not add files without clear necessity.
