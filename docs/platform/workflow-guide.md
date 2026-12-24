# Operational Workflow

## 1. Define the Plan

Create `ai/work/<branch-slug>/plan.md` and materialize its subtasks.

## 2. Interactive File-Based Plan Review (Mandatory Before New Approvals)

Create a separate feedback file (never overwrites an existing review):

```bash
python3 -B scripts/review_plan.py init --repo-root . --branch-slug <branch-slug>
```

1. Open `ai/work/<branch-slug>/plan_review.md` in any Markdown editor to add `### C-NNN` comments, questions, requested changes, or risks, and set `Review Decision: CHANGES_REQUESTED` when revisions are needed.
2. Before revising `plan.md`, archive the prior version (non-overwriting):
   ```bash
   python3 -B scripts/review_plan.py snapshot --repo-root . --branch-slug <branch-slug>
   ```
3. Revise `plan.md` (and re-materialize subtasks if changed). In `plan_review.md`, preserve the human's original comments, fill `Agent Response`, and set `Status: ADDRESSED` only — never mark comments `RESOLVED`.
4. Inspect revision differences and review readiness (read-only):
   ```bash
   python3 -B scripts/review_plan.py diff --repo-root . --branch-slug <branch-slug>
   python3 -B scripts/review_plan.py check --repo-root . --branch-slug <branch-slug>
   ```
5. The human confirms each item (`RESOLVED`, `WONTFIX`, or `DEFERRED` with rationale for `WONTFIX`/`DEFERRED`), updates `Target Plan SHA-256` and `Target IAD SHA-256` to match the final plan, and sets `Review Decision: READY_FOR_APPROVAL`.

`plan_review.md` never authorizes execution or signs `.approval_manifest.json`; `READY_FOR_APPROVAL` only unlocks the interactive TTY approval step below.

## 3. Validate

```bash
python3 -B scripts/validate_platform_state.py --repo-root . --require-plan
```

## 4. Human Approval

```bash
python3 -B scripts/approve_plan.py --repo-root . --branch-slug <branch-slug>
```

`approve_plan.py` enforces the mandatory `plan_review.md` gate, displays the review summary alongside the IAD and complete context, prints a run ID, and requests exactly one dynamic confirmation:

```text
APPROVE <approval-context-digest-prefix>
```

No CLI/environment token or synthetic approval is accepted. Existing already-issued valid Schema v2.1.0 manifests without `plan_review.md` remain backward-compatible during validation.

## 5. Autonomous Execution

```bash
python3 -B scripts/run_orchestrated_plan.py \
  --plan-file ai/work/<branch-slug>/plan.md \
  --branch <branch-slug> \
  --repo-root . \
  --run-id <printed-run-id>
```

The bridge validates and atomically claims the approval before scheduling. It does not sign or prompt.

## 6. Delivery

The existing scheduler:

- provisions isolated worktrees;
- executes and verifies subtasks;
- commits verified outputs;
- merges and verifies coordinator integration;
- generates reports;
- cleans or quarantines worktrees.

The same run ID supports recovery. A new run requires a new approval.
