# Definition of Done

A flow that changes code is DONE only when all of the following conditions hold:

## Mandatory Conditions
1. **Approved Plan**: Every change was covered by an approved plan (`ai/core/plan-approval.md`). Any scope deviation was re-approved by the user.
2. **Production Code Match**: Production files changed match the approved list in the plan exactly relative to the recorded baseline (verified via diff per `ai/core/production-code.md`). The final report includes `Production files changed: <list or none>`.
3. **Flow Checks Complete**: The flow's specific checks are complete (for test tasks: quality rules in `ai/core/flows/test.md`, including proof that each new test can fail).
4. **Configured Verification Suite Green**: All post-integration verification commands configured in `ai/project/config.json` (`verification.post_integration_commands`) and `ai/project/build-and-test.md` have been executed and ALL tests pass at runtime.
5. **State Updated**: Handoff and plan files in `ai/work/<branch-slug>/` are up to date. When phases were used, the final report lists phase status.
6. **Artifact Registration & Lifecycle Validated**: All created or modified documents are registered in `ai/work/<branch-slug>/manifest.json` via `python3 scripts/manage_ai_artifacts.py register` and platform state validation passes (`python3 scripts/validate_platform_state.py`).
7. **Feature Documentation Complete (when triggered)**: For features introducing or materially changing a documented flow, documentation exists under `documentation.feature_docs_dir` (default: `docs/`) covering the 8-section flow structure and HLD/LLD/Mermaid criteria per `ai/core/flows/feature.md` and `ai/core/flows/investigate.md`. Non-flow refactors or bugfixes are exempt and recorded as `N/A` in `plan.md`.

## Running the Configured Verification Suite
- Execute the full verification commands defined in `ai/project/config.json` and `ai/project/build-and-test.md`. Targeted single-test execution alone does NOT satisfy the Definition of Done.
- Compilation or static checks alone are NOT proof that tests pass at runtime. Full runtime test execution is required.
- If a `CONFIRMED` blocker in project configuration prevents running a module suite and lists a verified workaround, apply that workaround. A workaround must be tested once and recorded as verified before an agent relies on it.
- If the agent cannot run the suite (lack of required IDE environment or tools), ask the user to run the module suite and paste the summary: execution method, scope, totals, and names of any failing tests. User-supplied results count as verification when recorded in the handoff with who, when, and how.
- If neither is possible, the status is `NOT DONE: verification blocked`, and the declined/blocked protocol applies.
- A blocker that prevents running the suite is NEVER grounds for `DONE WITH KNOWN BLOCKERS`. That status covers only individual failing tests listed as `CONFIRMED`.

## Existing Test Policy
Never edit, delete, skip, disable, or loosen existing tests to make a suite pass. Fix failing tests at their root cause (follow `ai/core/debugging.md`) or report them. Never add `@Ignore`, assumptions, or conditional skips to make a suite pass. A new skip needs the user's explicit approval and a Test debt row in project configuration.

## Failure Classification
When test execution produces failures, classify each failing test with evidence:
- **Caused by current change**: Fix the issue before declaring done.
- **Listed in project blocker registry**: Permitted exception ONLY if the row status is `CONFIRMED` and verified to fail for the recorded cause with no new failures. An `UNVERIFIED` blocker never excuses a failing test: investigate it first, and if reproduced, mark the row `CONFIRMED` with evidence before relying on it.
- **Flaky tests**: Flaky tests are NOT permitted exceptions. If a flaky test fails, re-run it and report the result honestly with the flake noted.
- **Unknown cause**: Investigate root cause per `ai/core/debugging.md`; do not declare done.

## Declined or Blocked Verification Handling
If the user declines test generation or verification, or an environment/build limitation blocks it:
- Do NOT argue or repeat the question.
- Record the item as **FAILING** (meaning "required test missing or unverified; treat as failing until written and verified").
- Record details in ALL 4 locations:
  1. Handoff (`Test status` section)
  2. `ai/work/<branch-slug>/plan.md`
  3. PR description (`Test status` line)
  4. A new row in the `Test debt` section of project configuration (`ai/project/test-blockers.md`)
- Include: what is unverified, reason, who decided (user name or "user"), date, branch.
- When working later in an area with `FAILING` rows, inform the user. When tests are verified, remove the row and note it in the handoff.

## Final Status Line
Every final task completion report must end with EXACTLY ONE status line (including the skipped-test count and production files list):
- `DONE: all tests pass (skipped: N) | Production files changed: <list or none>`
- `DONE WITH KNOWN BLOCKERS: <ids from project blocker registry> (skipped: N) | Production files changed: <list or none>`
- `NOT DONE: <reason; what remains> (skipped: N) | Production files changed: <list or none>`

*Note: A task with declined or blocked tests is NOT DONE.*

## Integrated Parallel Task Verification Invariant
- **Proportional Verification**: Verification scale MUST be proportional to change impact while preserving mandatory integrated-result verification.
- **Master Integration Requirement**: For tasks executed with parallel subagents, an individual subagent's isolated completion DOES NOT fulfill the overall Definition of Done.
- **Coordinator Verification Duty**: The Coordinator agent MUST:
  1. Integrate all subtask diffs into the target branch.
  2. Perform a mechanical check for overlapping edits (`git diff --name-only`).
  3. Execute the configured verification commands (`verification.post_integration_commands` in `ai/project/config.json`) on the combined codebase.
  4. Produce the final master session handoff and status line confirming integrated correctness.
