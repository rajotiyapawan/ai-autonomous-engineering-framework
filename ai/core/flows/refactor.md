# Refactor Flow

## When to use
Use when restructuring existing code without altering external behavior.

## Inputs needed
- Scope of refactoring task.
- `ai/project/conventions.md` for project patterns.
- `ai/project/build-and-test.md` for test execution commands.

## Steps
1. Verify all existing tests for the target code pass before touching code.
2. Draft refactoring plan using `ai/core/templates/plan.md`, listing all production modifications in the `Production changes` section (`ai/core/production-code.md`).
3. Present the plan and get approval (`ai/core/plan-approval.md`).
4. Apply refactoring in small, atomic, approved steps.
5. Re-run tests after each step to ensure behavior is preserved.
6. Clean up unused imports, dead code, or obsolete helpers.

## Outputs
- Refactored source files.
- Passing test suite confirming zero behavioral changes.

## Done checklist
- [ ] All tests green before starting
- [ ] External behavior remains 100% identical
- [ ] All changes were covered by an approved plan
- [ ] Production files changed are exactly the approved ones (checked with a diff)
- [ ] Code structured according to `ai/project/conventions.md`
- [ ] All tests green after completion per `ai/project/build-and-test.md`
- [ ] Meets ai/core/definition-of-done.md.
