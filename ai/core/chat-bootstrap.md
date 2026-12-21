# Chat Bootstrap Guide

For agents operating in chat environments without direct filesystem access.

## Paste This First

Copy and paste the following prompt block at the start of a chat session:

> You are working on a codebase that you cannot read directly. The user will paste files into the chat as needed.
> 1. Follow all rules in the pasted context files strictly.
> 2. Never invent file contents, function implementations, or file paths.
> 3. If information is missing, explicitly ask the user to paste the required file instead of guessing.

## Initial Files to Paste

Paste these files in order when starting a chat session:
1. `AI_RULES.md`
2. `PLATFORM.md`
3. `ai/core/context.md`
4. `ai/core/principles.md`
5. `ai/core/safety.md`
6. `ai/core/production-code.md` (for any task that changes code)
7. `ai/core/plan-approval.md` (for any task that changes code)
8. `ai/core/definition-of-done.md` (for any code-changing task)
9. The flow file from `ai/core/flows/` matching the task
10. `ai/project/overview.md`
11. `ai/work/<branch-slug>/plan.md` and the latest handoff file from `ai/work/<branch-slug>/handoffs/`

Paste other `ai/project/` files (`config.json`, `architecture.md`, `conventions.md`, `build-and-test.md`, `test-blockers.md`, and any configured `testing_guide_path`) only when relevant.

## Session Ending

Before ending the session, write a new session handoff generated from `ai/core/templates/handoff.md` and saved to `ai/work/<branch-slug>/handoffs/<yyyy-mm-dd-hhmm>-<author>.md`.
