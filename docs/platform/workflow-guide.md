# Operational Workflow & Getting Started Guide

This guide walks an engineer through the complete 11-step operational lifecycle for authoring, approving, executing, and integrating tasks using **Engineering Platform v2.0**.

---

## Prerequisites

1. **Python 3.9+**: Standard library only (`json`, `hmac`, `hashlib`, `subprocess`, `pathlib`, `fcntl` / `msvcrt`).
2. **Git 2.30+**: Must support `git worktree`, `git merge-base`, and `git status --porcelain=z`.
3. **Repository Setup**: Active working branch matching the work directory slug (e.g. branch `feature-auth` maps to work directory `ai/work/feature-auth/`).

---

## Step-by-Step Workflow

### Step 1: Define Task Scope & Acceptance Criteria

Create the parent plan file at `ai/work/<branch-slug>/plan.md` using the canonical template (`ai/core/templates/plan.md`). Ensure all 12 required section headers are present:

```markdown
# Implementation Plan - Feature Authentication Enhancement

## Goal
Implement secure token caching and user session recovery.

## Requirements & Constraints
- [REQ-001] Token caching with encryption.
  - [REQ-001-AC-001] Cache expires after 24 hours.

## Out of Scope
- Biometric authentication.

## Baseline (pre-existing changes)
None.

## Proposed Changes
| file or area | what changes | why |
| :--- | :--- | :--- |
| `src/auth/token_cache.py` | Add encrypted storage | REQ-001 |

## Task Decomposition & Parallelization Strategy
| Subtask ID | Category | Target Scope / Files | Depends On | Isolation Strategy | Rationale & Independence Evidence |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `st-01` | Category A (Independent) | `src/auth/token_cache.py` | None | Git worktree | Isolated storage module |
| `st-02` | Category B (Dependent) | `src/auth/session_manager.py` | `st-01` | Git worktree | Consumes `token_cache` |

## Production Changes
None.

## Found, Not Changed
None.

## Ask-First Items
None.

## Testing Plan & Proof-of-Failure Log
- Unit test for TokenCache expiration.

## Risks & Open Questions
None.

## Phased Execution Plan
### Phase 1: Storage Layer
### Phase 2: Session Manager

## Approval Log
- 2026-11-15 - Plan authored.
```

---

### Step 2: Decompose Work into Subtasks

Create individual subtask directories under `ai/work/<branch-slug>/subtasks/<subtask-id>/plan.md`.

Example `subtasks/st-01/plan.md`:
```markdown
# Subtask Plan - st-01

## Goal
Implement TokenCache storage utility.

## Category
Category A (Independent)

## Depends On
- None

## Allowed Files
- `src/auth/token_cache.py`

## Forbidden Files
- `src/auth/session_manager.py`
- `scripts/**`

## Workspace Isolation Strategy
Git worktree

## Verification Commands
- `python3 -c "from pathlib import Path; assert Path('src/auth/token_cache.py').is_file()"`
```

---

### Step 3: Define & Validate Dependency DAG

Declare dependencies in subtask plan headers using `Depends On: None` or `Depends On: <prereq-task-id>`. Validate DAG acyclicity using the built-in validator:

```bash
python3 -c "
from pathlib import Path
from scripts.schedule_task_dag import validate_subtask_dependencies

errs = validate_subtask_dependencies(Path('ai/work/feature-auth/subtasks'), Path('.'))
if errs:
    print('Validation Errors:', errs)
else:
    print('DAG Dependencies Validated Successfully')
"
```

---

### Step 4: Establish Task Boundaries & Baseline Manifest

Capture initial repository status to ensure pre-existing developer changes are protected:

```bash
python3 -c "
from pathlib import Path
from scripts.validate_platform_state import init_baseline_manifest

manifest_path, created = init_baseline_manifest(Path('ai/work/feature-auth'), Path('.'), overwrite=True)
print(f'Baseline manifest initialized at {manifest_path}')
"
```

---

### Step 5: Obtain SEC-03 Human Plan Approval

Execute the interactive approval CLI. This command requires an interactive terminal (`sys.stdin.isatty()`):

```bash
python3 scripts/approve_plan.py --branch-slug feature-auth
```

1. Inspect the presented Implementation Approval Document (IAD), subtask breakdown, and canonical plan hash in your interactive terminal (`sys.stdin.isatty()`).
2. Type the dynamic challenge confirmation phrase (e.g., `APPROVE 2ff2a83f`).
3. `approve_plan.py` provisions/loads the local `.git/approval.key` (`0600`) and writes `.approval_manifest.json` (Schema `2.1.0`) with `0600` permissions.

*(For automated testing or controlled driver scripts, pass an explicit confirmation input stream or 64-hex token to `sign_manifest_with_user_confirmation()`, or pass `--ide-approval-mode` on `run_orchestrated_plan.py`. Unattended human sign-off uses `approve_plan.py` or chat approval.)*

---

### Step 6: Execute via TaskScheduler

Initialize the scheduler and execute waves sequentially:

```python
from pathlib import Path
from scripts.schedule_task_dag import TaskScheduler

repo_root = Path(".").resolve()
scheduler = TaskScheduler(repo_root=repo_root, branch_slug="feature-auth")

# Provide verification token matching the signing secret
scheduler.set_verification_token(user_token)

# Schedule Wave 1
state = scheduler.schedule_next_wave()
for item in state.get("ready_queue", []):
    print(f"Dispatched: {item['task_id']} to {item['worktree_path']}")
```

---

### Step 7: Verify Subtask Results (Gates 1–4)

Inside the provisioned worktree, execute the change and run the required verification commands:

```bash
python3 -c "from pathlib import Path; assert Path('src/auth/token_cache.py').is_file()"
```

Ingest lifecycle events into the scheduler ledger:
1. `DISPATCH_ACK` with correlated `dispatch_id`.
2. `WORKER_START`.
3. `WORKER_COMPLETED` containing observed runtime command outputs and exit code 0.
4. `VERIFIED_COMPLETION` confirming all 4 gates pass. The task transitions to `SUCCEEDED`.

---

### Step 8: Commit Subtask Outputs

Commit the verified deliverables to the task branch:

```python
ok, commit_sha = scheduler.commit_worktree_subtask("st-01")
assert ok, f"Commit failed: {commit_sha}"
print(f"✅ Subtask committed: {commit_sha}")
```

The scheduler stages only declared `allowed_files`, validates the commit object, and records exact SHA-256 hashes of immutable Git blobs.

---

### Step 9: Integrate via Coordinator

Merge the completed subtask commit into the coordinator branch:

```python
ok, msg = scheduler.orchestrate_coordinator_integration("st-01")
assert ok, f"Integration failed: {msg}"
print(f"✅ Coordinator integration completed: {msg}")
```

The scheduler captures pre-merge HEAD, runs `git merge --no-ff`, verifies post-merge HEAD advance, and confirms ancestry.

---

### Step 10: Verify Integration, Automatic Cleanup & Quarantine

[`WorkspaceCleanupEvaluator`](../../scripts/workspace_cleanup.py) evaluates the **9-Condition Cleanup Predicate** before any integrated worktree is removed:
1. Operator cleanup authorization (`cleanup_require_operator_auth`) and conclusive terminal state (`SUCCEEDED` / `VERIFIED_INTEGRATED`).
2. Conclusive worker process termination containment (`CONTAINED`).
3. `integration_status == "INTEGRATED"` with authoritative `task_commit_sha`.
4. `post_integration_verification_status == "VERIFIED_INTEGRATED"` (when enforced).
5. Gates 1–4 passed (`verification_passed == True`).
6. Coordinator HEAD matches `coordinator_verified_head` and `task_commit_sha` ancestry holds.
7. Worktree path and branch identity match `<branch_prefix>/<branch-slug>/<task-id>`.
8. Cleanliness, allowlisted ignored-file check (`cleanup.*`), and raw-byte SHA-256 content preservation in coordinator root.
9. Zero unresolved `NEEDS_REVIEW` or stale Git registration error state.

When `worktree.auto_cleanup_on_completion` is `true` (default), `AutonomousOrchestrationEngine` automatically cleans up eligible terminal worktrees via non-forced `git worktree remove` (never `--force`) and conservatively retires verified integrated branches via `git branch -d` (never `-D`) when `worktree.retire_integrated_branches` is `true`. Dirty, unmerged, or uncertain terminal worktrees are quarantined (`CLEANUP_NEEDS_REVIEW`) with both the worktree and branch preserved.

---

### Step 11: Final Validation & Audit

Run the platform state validator to ensure repository hygiene and contract compliance:

```bash
python3 scripts/validate_platform_state.py
```

Expected output:
```
=== Autonomous Engineering Framework State Validator ===
Repository Root: /path/to/your-repo
✅ Canonical project contract & docs verified (your-project)
✅ Canonical Subtask Telemetry Schema v1.0.0 verified: ai/core/schemas/subtask-telemetry.schema.json
✅ Canonical Structured Specification Schema v1.0.0 verified: ai/core/schemas/specification.schema.json
Active Branch: feature-auth (Slug: feature-auth)
✅ Active Task Plan verified
✅ Active Subtask Plans & DAG verified
✅ Baseline-aware file boundaries verified

🎉 Platform State Validation PASSED: All contracts satisfied!
```
