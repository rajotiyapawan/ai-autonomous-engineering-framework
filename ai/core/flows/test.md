# Test Flow

## When to use
Use when adding new test suites, fixing flaky tests, or adding test coverage. Tests only. Do not modify production code; if a change seems needed, stop and propose it per `ai/core/production-code.md`.

## Inputs needed
- Target code files or features needing test coverage.
- `ai/project/conventions.md` for project test conventions.
- `ai/project/build-and-test.md` for test runner commands.

## Steps
1. Before writing each test, state the behavior under test and WHY it matters (what breaks for a user or business if it regresses). Put it in the test name or a short comment. Do not write the test if you cannot state a why.
2. Draft test plan using `ai/core/templates/plan.md`.
3. Present the plan and get approval (`ai/core/plan-approval.md`).
4. Ensure tests test behavior and outcomes, not implementation details, so tests survive refactoring.
5. Avoid forbidden practices: tests written only to raise coverage numbers; assertion-free tests; asserting on mocks of the unit under test; tautologies; re-implementing production logic inside tests; testing trivial getters/setters/pass-through delegation, or framework code; over-mocking so tests pass regardless of real implementation.
6. Cover main paths, boundaries, error/empty cases, and fixed bugs.
7. Prove each test can fail: prefer proof by test-side means when possible. If a temporary production edit is required, list it in the plan, obtain approval, revert the edit, and verify clean with a diff. If tests cannot be run, mark "not verified to fail".
8. Project test conventions (`ai/project/conventions.md`) add framework-specific detail and never relax these rules.

## Outputs
- New or updated test files.
- Summary listing: each test with its one-line why; what is deliberately NOT tested and why; how each test was proven to fail (or "not verified").

## Done checklist
- [ ] Every test includes an explicit one-line behavior & why statement
- [ ] Tests verify behavior and outcomes, not implementation details
- [ ] All changes were covered by an approved plan
- [ ] Production files changed: none (or exactly the approved temporary ones, reverted and verified with diff)
- [ ] Each test proven to fail by breaking behavior (or marked "not verified")
- [ ] No forbidden test patterns used (coverage-padding, tautologies, over-mocking)
- [ ] Tests pass deterministically per `ai/project/build-and-test.md`
- [ ] Meets ai/core/definition-of-done.md.
