# Debugging Methodology

## Multi-Issue Triage
When encountering multiple issues:
1. List each issue separately: symptom, evidence, and reproduction steps.
2. Order issues by priority: blocking and shared-cause issues first, followed by severity.
3. Inform the user of the ordered list before starting work.

## Single Issue Resolution Cycle
Work on ONE issue at a time. Do not batch fixes. Reproducing and finding the root cause are read-only and need no approval. Before applying a fix, present it as a plan (`ai/core/plan-approval.md`). With several issues, each issue's fix is its own approved step; do not start the next fix without approval. Execute in exact sequence:
1. **Reproduce**: Establish a consistent reproduction setup or test (read-only).
2. **Collect Evidence**: Gather logs, stack traces, and input payloads (read-only).
3. **Hypothesize**: List ranked hypotheses for the cause (read-only).
4. **Experiment**: Test one hypothesis at a time using the smallest experiment.
5. **Identify Root Cause**: Keep asking "why" until identifying the underlying root cause, not the symptom.
6. **Plan & Get Approval**: Present proposed fix in a plan and get user approval (`ai/core/plan-approval.md`).
7. **Minimal Fix**: Apply the minimal approved fix.
8. **Regression Test**: Add or run regression tests per `ai/core/flows/test.md`.
9. **Verify**: Confirm the issue is gone and all related tests pass.
10. **Record**: Log the resolution result.

## Failure-Trail Record
For bugfixes and root-cause investigations, record a concise failure trail before proposing a fix:
- **Symptom**: Observed incorrect behavior or error message.
- **Environment & Command**: Exact command, branch/HEAD, config, or test fixture.
- **Trace Chain**: `entry/input -> intermediate state -> divergence point -> failing assertion/stack trace`.
- **Ruled-Out Hypotheses**: Each tested hypothesis with the experiment result that refuted it.

## Root-Cause Confirmation Standard
A root cause is `CONFIRMED` only when:
1. It explains **all** observed symptoms and logs with no unexplained contradictions.
2. It is backed by **reproducible evidence**, OR — when reproduction is impossible — **documented equivalent direct evidence** (e.g., exact production stack trace plus code-path trace proving the mechanism, recording why reproduction is blocked).
3. Any unverified link is explicitly labeled `UNVERIFIED`. Do not propose a fix on an unconfirmed root cause without calling out the gap and asking the user.

## Iteration & Cleanliness
- After each fix, re-check remaining triaged issues (they may be resolved or changed). Update the list before starting the next issue.
- Keep changes for each issue separable so they can be reviewed and reverted independently.
- Do not fix unrelated problems found along the way in the same change; add them to the issue list or session handoff.

## Circuit Breakers
- Stop and report with gathered evidence if 3 hypotheses fail in a row or if the issue cannot be reproduced. Do not guess and patch.
- Never "fix" an issue by suppressing errors, widening catch blocks, adding retries, or deleting failing checks unless proven to be the root cause.
