# Session Handoff State

- **Author**: [Author Name / Agent]
- **Branch**: [Branch Name]
- **Date/Time**: [YYYY-MM-DD HH:MM]

## Goal
- Overall task goal.

## Context Checkpoint
*(Target ≤ 15 lines per `ai/core/context.md`; expand concisely if needed so essential evidence, approvals, constraints, or failure traces are never discarded.)*
- **HEAD / Baseline**: `[branch @ SHA; pre-existing dirty paths]`
- **Verified Facts**: `[key observation (file:line)]`
- **Locked Decisions / Contracts**: `[approved scope, interfaces, invariants]`
- **Active Constraints / Blockers**: `[safety gates, open questions, UNVERIFIED items]`
- **Next Immediate Step**: `[single concrete next action]`

## Current Status
- Summary of current progress.

## Baseline (pre-existing changes)
- [Pre-existing modified, staged, or untracked files at start of task, or "None"]

## Plan and Approval
- **Plan Path**: `ai/work/<branch-slug>/plan.md`
- **Approved By**: [User / "User" / Date/Time]
- **Phases Completed**: [List completed phases]
- **Phases Pending**: [List pending phases]
- **Next Phase Awaiting Approval**: [Phase name / None]

## Production Changes
- **Production Files Changed**: [List files or "none"]
- **Approved By**: [User name and Date/Time, or N/A]

## Found, Not Changed
- [List any production bugs or smells discovered during session but left untouched]

## Test Status & Proof-of-Failure Evidence
- **New / Modified Tests**: [Test Class # Method - One-line behavior & why]
- **Modified Module Scope**: [List of modified modules executed]
- **Module Test Commands**: [`<verification command from ai/project/config.json>`]
- **Proof-of-Failure Log**:
  - `MyTest#shouldDoX`: Failed initially with `AssertionError: expected X but was Y` before fix; passed after fix.
- **Full Suite Result**: [Pass / Fail count / Unverified]
- **FAILING or Blocked Items**: [List of FAILING/blocked items or None]
- **Status Line**: [DONE: all tests pass (skipped: N) | DONE WITH KNOWN BLOCKERS: <ids> (skipped: N) | NOT DONE: <reason> (skipped: N)]

## Done
- [x] Completed item 1
- [x] Completed item 2

## Next Steps
- [ ] Next item 1
- [ ] Next item 2

## Open Questions
- Unresolved questions or blockers.

## Files Touched
- `path/to/file1`
- `path/to/file2`

## How to Verify
- Verification commands and expected results per `ai/project/build-and-test.md`.
