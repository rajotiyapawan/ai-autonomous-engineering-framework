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

## Communication & State
- If requirements are ambiguous, ask all clarifying questions in a single batch.
- Maintain branch task state in `ai/work/<branch-slug>/`.
- Keep `ai/` documentation concise; do not add files without clear necessity.
