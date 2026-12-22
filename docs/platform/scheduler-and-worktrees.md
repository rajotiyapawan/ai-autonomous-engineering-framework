# Task Scheduler & Git Worktree Lifecycle

This document provides a technical guide to the DAG scheduler, worktree isolation mechanism, commit verification, coordinator integration engine, automatic cleanup/recovery lifecycle, bounded compaction, and the 9-condition cleanup predicate in **Engineering Platform v2.1.0**.

---

## 1. DAG Scheduling & Concurrency Model

The scheduler is implemented in [`TaskScheduler`](../../scripts/schedule_task_dag.py). It orchestrates tasks declared in `ai/work/<branch-slug>/subtasks/`.

### 1.1 Dependency Graph Resolution
- Subtask dependencies are parsed from `Depends On` fields in subtask `plan.md` files.
- The dependency graph is validated for acyclicity and prerequisite validity.
- Execution waves are derived topologically. Tasks with no unmet dependencies are evaluated for scheduling.

### 1.2 Concurrency Allocation
- Maximum worker concurrency is bounded by `max_workers` (default `4`, configurable via `ai/project/config.json`, CLI, or plan).
- Pre-dispatch ownership audit (`check_candidate_ownership`) checks:
  1. Task state is `READY`.
  2. Available worker slot (`active_workers < max_workers`).
  3. Zero file path overlap with currently running tasks (disjoint write scopes).
  4. All DAG prerequisites are `SUCCEEDED`/`VERIFIED_INTEGRATED` and integrated.
  5. Worker ID is non-empty and unique.

---

## 2. Worktree Provisioning & Isolation

For subtasks declaring `Workspace Isolation Strategy: Git worktree`:

### 2.1 Directory & Branch Hierarchy
- **Worktree Directory:** Resolved from `worktree.strategy` in `ai/project/config.json`:
  - `"sibling"` (default): `<repo-parent>/<repo-name>-<task-id>`
  - `"nested"`: `<repo-root>/<nested_dir>/<task-id>` (default `<nested_dir>`: `.worktrees`)
- **Task Branch:** `<branch_prefix>/<branch-slug>/<task-id>` (default `worktree/<branch-slug>/<task-id>`, e.g. `worktree/feature-auth/st-d-01`).
- **Base Commit:** Current coordinator branch HEAD (`git rev-parse HEAD`).

Command executed by `setup_worktree()`:
```bash
git worktree add -b worktree/<branch-slug>/<task-id> <worktree-dir> <coordinator_head>
```

### 2.2 Worktree Validation
Before dispatch and before commit, `verify_worktree_state()` asserts:
1. Worktree directory exists on disk.
2. It is listed in `git worktree list --porcelain`.
3. Its active branch matches `<branch_prefix>/<branch-slug>/<task-id>` exactly.
4. Its HEAD is a valid Git commit.

---

## 3. Integration-Gated Dependency Readiness (DEFECT-05)

In sequential or multi-wave workflows where subtask B depends on subtask A:

```
[st-01 (Wave 1)] === (Commit & Merge) ===> [Coordinator HEAD updated]
                                                     |
                                           (Inherit outline.md)
                                                     v
                                            [st-02 (Wave 2)]
```

### The DEFECT-05 Invariant
A prerequisite task is **not** considered complete for downstream dependents when it merely reaches `internal_state == "SUCCEEDED"`. If the prerequisite uses Git worktree isolation, `schedule_next_wave()` enforces:
1. `internal_state` in `("SUCCEEDED", "VERIFIED_INTEGRATED")`
2. `integration_status == "INTEGRATED"`
3. Authoritative non-empty `task_commit_sha`
4. Post-merge ancestry verification:
   ```bash
   git merge-base --is-ancestor <prereq_commit_sha> <coordinator_head>
   ```

If the prerequisite has not been integrated into the coordinator branch, the dependent task remains `PENDING`. This guarantees that when the dependent task's worktree is provisioned from the coordinator HEAD, it physically inherits the prerequisite's merged outputs.

---

## 4. Subtask Commit Validation & Blob Hash Capture

When a worker completes implementation, `commit_worktree_subtask()` stages and commits deliverables:

### 4.1 Strict Change Set Inspection
- Pre-existing staged changes are prohibited (prevents committing developer changes).
- The complete diff in the worktree is inspected.
- Only paths explicitly listed in `allowed_files` are staged via `git add <path>`. Broad `git add .` is strictly prohibited.
- If any change touches a `forbidden_files` pattern, commit fails closed with `ERR_WORKTREE_FORBIDDEN_FILE_MODIFIED`.

### 4.2 Handling Renames and Deletions (DEFECT-03)
The framework supports complex deliverable types:
- **Created/Modified Files:** Recorded as `{"<path>": "<sha256>"}`.
- **Deleted Files:** Staged via `git rm <path>` and recorded in metadata as `{"status": "DELETED", "sha256": None}`.
- **Renamed Files:** Staged via `git mv <old> <new>` and recorded as `{"status": "RENAMED", "new_path": "<new>", "sha256": None}`.

### 4.3 Immutable Git Blob Hash Derivation
Content hashes are **not** read from transient filesystem files. They are derived directly from the immutable Git tree object of the newly created commit:
```bash
git ls-tree -r <task_commit_sha>
git cat-file -p <blob_sha>
```
The resulting SHA-256 hashes are persisted into `.scheduler_state.json` under `task_commit_output_hashes`.

---

## 5. Coordinator Integration Engine (DEFECT-04)

`orchestrate_coordinator_integration()` integrates verified task commits into the active feature branch:

1. **Pre-Merge Baseline Capture:** Resolves `coordinator_head_pre_merge = git rev-parse HEAD`.
2. **Merge Execution:**
   ```bash
   git merge --no-ff <task_commit_sha> -m "Integrate completed subtask <task-id>"
   ```
3. **Advance Verification:** Resolves `coordinator_head_post_merge`. If `post_merge == pre_merge`, integration fails closed (`ERR_COORDINATOR_MERGE_NO_HEAD_ADVANCE`).
4. **Ancestry Verification:** Executes `git merge-base --is-ancestor <task_commit_sha> <post_merge>`.
5. **State Transition:** On success, marks `integration_status = "INTEGRATED"`. On conflict or error, marks `integration_status = "NEEDS_REVIEW"`, preserves worktree files, and aborts merge.

---

## 6. 9-Condition Worktree Cleanup Predicate & Automatic Lifecycle

Worktree cleanup eligibility is evaluated by [`WorkspaceCleanupEvaluator.can_cleanup_worktree()`](../../scripts/workspace_cleanup.py) and executed by [`WorkspaceCleaner`](../../scripts/workspace_cleanup.py). Integrated worktrees are removed if and only if **all nine conditions** pass:

| Condition | Requirement | Failure Consequence |
| :--- | :--- | :--- |
| **1. Operator Auth & Terminal State** | Explicit `operator_cleanup_authorization.status == "AUTHORIZED"` when `worktree.cleanup_require_operator_auth` is `true`, and `internal_state` is `SUCCEEDED` or `VERIFIED_INTEGRATED`. | Preserved (`CLEANUP_PENDING` if awaiting auth, or `CLEANUP_NEEDS_REVIEW`). |
| **2. Process Termination Evidence** | `worker_process_termination.containment_status == "CONTAINED"` (no uncontained/uncertain or live worker PID). | Quarantined (`CLEANUP_NEEDS_REVIEW`); worktree preserved. |
| **3. Git Integration Completed** | `integration_status == "INTEGRATED"` with authoritative non-empty `task_commit_sha`. | Worktree preserved (`CLEANUP_NEEDS_REVIEW`). |
| **4. Post-Integration Verification** | `post_integration_verification_status == "VERIFIED_INTEGRATED"` (enforced when post-integration verification or operator auth gate is active). | Worktree preserved (`CLEANUP_NEEDS_REVIEW`). |
| **5. Completion Gates 1–4** | `verification_passed == True`. | Worktree preserved (`CLEANUP_NEEDS_REVIEW`). |
| **6. Coordinator HEAD & Ancestry** | Current coordinator HEAD matches `coordinator_verified_head` and `git merge-base --is-ancestor <task_commit_sha> <coordinator_head>` succeeds. | Worktree preserved (`CLEANUP_NEEDS_REVIEW`). |
| **7. Worktree & Branch Identity** | Resolved path does not escape repo parent, is registered in `git worktree list --porcelain`, and checks out `<branch_prefix>/<branch-slug>/<task-id>`. | Worktree preserved (`CLEANUP_NEEDS_REVIEW`). |
| **8. Cleanliness, Allowlist & Content Preservation** | `git status --porcelain=v1 --untracked-files=all` is clean; any ignored files (`git ls-files --others --ignored --exclude-standard`) match `cleanup.*` allowlists; every `task_commit_files` entry matches `task_commit_output_hashes` SHA-256 in coordinator root. | Quarantined (`CLEANUP_NEEDS_REVIEW`); dirty/unpreserved files kept intact. |
| **9. Zero Review / Stale Error State** | `internal_state != "NEEDS_REVIEW"`, `cleanup_status != "NEEDS_REVIEW"`, and directory is not missing while still registered in Git. | Worktree/registration preserved (`CLEANUP_NEEDS_REVIEW`). |

### 6.1 Non-Forced Removal & Terminal Quarantine
- **Never Forced:** `TaskScheduler.remove_worktree()` uses non-forced `git worktree remove <worktree-dir>` (never `--force`, never `git reset --hard`, never `git clean`).
- **Terminal Non-Integrated Tasks (`FAILED`, `CANCELLED`, `BLOCKED`, `UNKNOWN_TERMINATION`, `NEEDS_REVIEW`):** `WorkspaceCleaner.cleanup_or_quarantine_terminal_worktree()` quarantines (`CLEANUP_NEEDS_REVIEW`) any worktree that has tracked/untracked edits, non-allowlisted ignored files, unmerged commits ahead of coordinator HEAD, uncontained/uncertain process state, or registration mismatches—preserving both the worktree directory and branch ref for review. Only completely clean, contained, zero-unmerged-commit terminal worktrees are reclaimed (`CLEANUP_COMPLETED`), while their non-integrated branch is retained (`RETAINED_NOT_INTEGRATED`).
- **Configurable Policy (`worktree.*`):**
  - `auto_cleanup_on_completion` (default `true`): runs `_finalize_terminal_cleanup()` and atomic `ExecutionReporter` persistence at the end of normal, `NEEDS_REVIEW`, `MAX_WAVES_REACHED`, and unexpected mid-wave exception paths in `AutonomousOrchestrationEngine.run_orchestration_cycle()`.
  - `cleanup_require_operator_auth` (default `false`): when `true`, leaves eligible worktrees in `CLEANUP_PENDING` until `WorkspaceCleanupEvaluator.grant_operator_authorization()` is recorded.
  - `retire_integrated_branches` (default `true`): enables conservative branch retirement after worktree removal.

### 6.2 Conservative Integrated-Branch Retirement
When `retire_integrated_branches` is enabled and worktree removal completes (`CLEANUP_COMPLETED`), `TaskScheduler.retire_worktree_branch()` retires the task branch via non-forced `git branch -d <branch>` (never `git branch -D`) **only after** verifying:
1. `cleanup_status == "CLEANUP_COMPLETED"` and the worktree is absent on disk and unregistered in Git.
2. `integration_status == "INTEGRATED"` and post-integration verification passed (`VERIFIED_INTEGRATED`).
3. Both `task_commit_sha` and `refs/heads/<branch>` are verified ancestors of `coordinator_verified_head` / `HEAD`.

If `git branch -d` fails or any unmerged commit exists, the branch is preserved and recorded as `RETAINED_NEEDS_REVIEW`.

### 6.3 Interrupted Cleanup & Report-Failure Recovery
- Pre-cleanup and post-cleanup report updates via `ExecutionReporter.generate_and_persist_reports()` write `.tmp` + `os.fsync` + `os.replace` under scheduler lock. Pre-cleanup report failures transition the task out of `CLEANUP_IN_PROGRESS` into `CLEANUP_NEEDS_REVIEW` so tasks are never stranded.
- At engine startup (and exception recovery), `WorkspaceCleaner.recover_interrupted_cleanups()` reconciles interrupted `CLEANUP_IN_PROGRESS` and stale `CLEANUP_PENDING` tasks without bypassing operator authorization or discarding non-empty worktrees.

---

## 7. Bounded Ledger Compaction & State Retention

To prevent unbounded growth of scheduler and build-queue artifacts, `cleanup.retention` in `ai/project/config.json` enforces:

| Control | Default | Behavior |
| :--- | :--- | :--- |
| `ledger_compaction_threshold_events` | `500` | Compacts `.scheduler_events.jsonl` into a `LEDGER_ANCHOR` event bound to `snapshot_watermark` via crash-safe `compaction_in_progress` two-phase recovery (`ERR_WATERMARK_MISMATCH` still fails closed on tamper). |
| `max_snapshot_events` | `100` | Bounds `event_log` and `processed_event_ids` inside `.scheduler_state.json`, prioritizing events belonging to active/non-terminal tasks. |
| `max_build_tombstones` | `200` | Bounds `BuildLockManager.finalized_tombstones` by count and `retention_max_age_days` while preserving `active_queue` and `queue_head_seq`. |
| `max_run_state_files` | `20` | `TaskScheduler.prune_terminal_run_state_files()` prunes expired/excess terminal `scheduler_run_*.json` files and sidecars (`.bak`, `.tmp`, `.lock`) while preserving active, locked, corrupt, blocked, `UNKNOWN_TERMINATION`, uncleaned, and `NEEDS_REVIEW` runs. |
| `max_archived_bundles` / `retention_max_age_days` | `20` / `180` | `manage_ai_artifacts.py` (`prune_archived_bundles`) bounds `ai/work/archive/` bundles and atomically updates `index.json`, protecting active workspaces, unmerged commits, pinned/corrupt/bad-timestamp archives. |

