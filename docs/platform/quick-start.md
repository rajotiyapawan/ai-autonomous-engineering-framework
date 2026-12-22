# Quick Start Guide

## 1. Prerequisites

- Python 3.9+
- Git 2.30+
- A local repository configured with `ai/project/config.json`
- A local clone of [`ai-autonomous-engineering-framework`](https://github.com/rajotiyapawan/ai-autonomous-engineering-framework.git)

## 2. Configure and Validate

For a fresh repository, you can optionally run read-only discovery ([`scripts/discover_project.py`](../../scripts/discover_project.py)) first to gather static facts and open decisions without writing files or executing inferred commands (use `--json`, `--strict`, or `--write-proposal <separate-dir>` for non-overwriting proposal drafts; live `ai/project/` is never modified):

```bash
python3 -B scripts/discover_project.py --target-repo . --json
```

Validate your configured contract and platform state:

```bash
python3 -B scripts/project_contract.py --repo-root . --verify-docs --json
python3 -B scripts/validate_platform_state.py --repo-root .
```

## 3. Author and Materialize

```bash
python3 -B scripts/materialize_plan.py \
  --plan-file ai/work/feature-example/plan.md \
  --branch feature-example \
  --repo-root .
```

## 4. Approve Once

```bash
python3 -B scripts/approve_plan.py \
  --repo-root . \
  --branch-slug feature-example
```

The command:

- displays the IAD;
- establishes and displays the run ID;
- displays the complete approval-context digest;
- asks for exactly one `APPROVE <digest-prefix>` confirmation.

The approval key is created at `.git/approval.key` with exact `0600` permissions and is never accepted through a CLI argument or environment variable.

## 5. Execute Autonomously

Use the run ID printed by the approval command:

```bash
python3 -B scripts/run_orchestrated_plan.py \
  --plan-file ai/work/feature-example/plan.md \
  --branch feature-example \
  --repo-root . \
  --run-id <printed-run-id>
```

Execution does not request another approval. The manifest is validated and atomically claimed before scheduling.

## 6. Recovery

Re-run the same command with the same run ID to recover the same approved run. A different run ID requires a new human approval.

If the approval key is missing, malformed, symlinked, incorrectly owned, or not `0600`, correct the key lifecycle or approve again. Existing invalid manifests are never overwritten automatically.
