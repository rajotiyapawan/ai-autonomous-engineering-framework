# Operational Workflow

## 1. Define the Plan

Create `ai/work/<branch-slug>/plan.md` and materialize its subtasks.

## 2. Validate

```bash
python3 -B scripts/validate_platform_state.py --repo-root . --require-plan
```

## 3. Human Approval

```bash
python3 -B scripts/approve_plan.py --repo-root . --branch-slug <branch-slug>
```

Review the displayed IAD and complete context. The command displays a run ID and requests exactly one dynamic confirmation:

```text
APPROVE <approval-context-digest-prefix>
```

No CLI/environment token or synthetic approval is accepted.

## 4. Autonomous Execution

```bash
python3 -B scripts/run_orchestrated_plan.py \
  --plan-file ai/work/<branch-slug>/plan.md \
  --branch <branch-slug> \
  --repo-root . \
  --run-id <printed-run-id>
```

The bridge validates and atomically claims the approval before scheduling. It does not sign or prompt.

## 5. Delivery

The existing scheduler:

- provisions isolated worktrees;
- executes and verifies subtasks;
- commits verified outputs;
- merges and verifies coordinator integration;
- generates reports;
- cleans or quarantines worktrees.

The same run ID supports recovery. A new run requires a new approval.
