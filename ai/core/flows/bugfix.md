# Bugfix Flow

## When to use
Use when fixing a defect, crash, or unintended behavior.

## Inputs needed
- Bug description, log output, stack traces, or reproduction steps.
- `ai/core/debugging.md` for the systematic debugging methodology.
- `ai/project/build-and-test.md` for test suite execution.

## Steps
1. Triage, reproduce, and investigate root cause following `ai/core/debugging.md` (read-only phase), recording the **Failure-Trail Record** and satisfying the **Root-Cause Confirmation Standard** before proposing a fix.
2. Perform **Downstream Impact Analysis** and record it in `plan.md`: callers/consumers, contracts/schemas, shared state/side effects, and affected/new regression tests.
3. Present the fix as a plan with all production edits listed in the `Production changes` section (`ai/core/production-code.md`), and get approval (`ai/core/plan-approval.md`).
4. Execute approved fix: For multi-subtask plans requiring orchestration, delegate execution to the unified orchestrator CLI (`python3 scripts/run_orchestrated_plan.py --plan-file <path> --branch <slug>`). For simple single-task bugfixes (e.g. modifying a production class and adding a regression test sequentially), apply the minimal approved fix and test following `ai/core/flows/test.md`.
5. Verify the fix and impacted downstream callers, confirming all existing tests pass per `ai/project/build-and-test.md`.

## Outputs
- Bugfix code changes.
- Automated regression test proving the fix per `ai/core/flows/test.md`.

## Done checklist
- [ ] Debugging methodology in `ai/core/debugging.md` followed strictly
- [ ] Root cause identified and minimal fix applied
- [ ] All changes were covered by an approved plan
- [ ] Production files changed are exactly the approved ones (checked with a diff)
- [ ] Regression test added and passing per `ai/core/flows/test.md`
- [ ] Test suite passing per `ai/project/build-and-test.md`
- [ ] Meets ai/core/definition-of-done.md.
