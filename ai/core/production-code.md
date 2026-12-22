# Production Code Protection Rules

## Core Rule
- **Do not change production code without presenting an implementation plan and getting an approval for the same.**

## Sacred Status
Production code is sacred. Do not modify production files without presenting an implementation plan and receiving explicit, separate approval.

## Scope of Production Code
Production code includes all repository files except test code, project documentation (`ai/project/`), and framework files (`ai/`).
- Includes: source code, resources, manifests, build scripts, dependency configs, shrinkers, signing, and CI scripts.
- Refer to `ai/project/config.json` (`paths.production_paths`, `paths.production_config_files`, `paths.test_paths`, `paths.non_production_paths`) as the authoritative source for project-specific path classification; `ai/project/conventions.md` provides supplementary prose guidance. If unsure, treat files as production.

## Baseline
- Before the first edit of a task, record the version-control status (modified, staged, and untracked files) as the baseline in plan.md.
- Anything already modified, staged or untracked at that point belongs to the user. Never modify, stage, unstage, revert, reformat or commit it. If the task needs a file that is already modified in the baseline, STOP and ask.
- "Production files changed" in the final report means files that differ from the baseline because of this agent's edits.
- When reverting your own change, edit back only your own lines. Never use whole-file revert, restore, checkout or reset on a file that has baseline changes.

## Zero Triviality Rule
Every edit to production code requires explicit approval, regardless of size or intent:
- Formatting, imports, comments, renames, visibility changes, annotations, dead-code removal, IDE auto-refactorings, and version bumps are all production changes.
- There are no exempt or "trivial" production edits.

## Production Plan Section Required
To request authorization for production edits, the implementation plan must contain a `Production Changes` section with no vague entries (e.g., "update scheduler" or "modify orchestration"):
`file path | module / class / function / symbol | new or existing | operation (add/modify/remove) | change & reason | why not avoidable | behavior impact`
- Plan approval without this section DOES NOT authorize production edits.
- Approval covers ONLY the listed items; extra or unexpected edits require new approval.

## Non-Production Scope Boundary
- Test, documentation, review, and investigation tasks are non-production only.
- If a non-production task seems to require a production edit, STOP, do not make the edit, and propose it in the plan. Prefer test-side solutions first.
- **Drive-By Fixes**: Record bugs or smells found in production under `Found, not changed` in the plan and handoff; do not fix them unapproved.
- **Temporary Edits**: Temporary production edits (e.g. proving a test can fail) must be listed in the plan as temporary, approved, reverted, and verified clean with a diff.

## Pre-Report Verification
Before presenting the final report:
1. Inspect version control diff.
2. List changed production files in the report, or state `Production files changed: none`.
3. If an unapproved production file was changed, revert your change immediately and report it.
4. Chat agents without file access present production changes as a proposal and apply them only after explicit approval.

## Parallel File Ownership & Developer Protection Rules
- **One Active Writer Per File**: In shared workspaces, exact file assignments in subtask plans serve as advisory ownership boundaries to prevent concurrent write collisions.
- **Developer Preservation Guardrail**: Pre-existing user modifications, staged changes, or untracked files in the baseline belong exclusively to the developer. Agents MUST NEVER overwrite, reset, stash, reformat, or discard baseline files without explicit user authorization.
- **Shared High-Risk Resource Protection**: Shared build configurations, dependency manifests, application entry points, and root DI/configuration modules (declared via `paths.production_config_files` and `paths.production_paths` in `ai/project/config.json`) require strictly sequential modifications unless isolated in dedicated Git worktrees.
