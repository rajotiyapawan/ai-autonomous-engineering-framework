# Task Scheduler & Git Worktree Lifecycle

This document provides a technical guide to the DAG scheduler, worktree isolation mechanism, commit verification, coordinator integration engine, and 5-condition cleanup predicate in **Engineering Platform v2.0**.

---

## 1. DAG Scheduling & Concurrency Model

The scheduler is implemented in [`TaskScheduler`](../../scripts/schedule_task_dag.py). It orchestrates tasks declared in `ai/work/<branch-slug>/subtasks/`.

### 1.1 Dependency Graph Resolution
- Subtask dependencies are parsed from `Depends On` fields in subtask `plan.md` files.
- The dependency graph is validated for acyclicity and prerequisite validity.
- Execution waves are derived topologically. Tasks with no unmet dependencies are evaluated for scheduling.

### 1.2 Concurrency Allocation
- Maximum worker concurrency is bounded by `max_workers` (default 4, configurable via CLI or plan).
- Pre-dispatch ownership audit (`check_candidate_ownership`) checks:
  1. Task state is `READY`.
  2. Available worker slot (`active_workers < max_workers`).
  3. Zero file path overlap with currently running tasks (disjoint write scopes).
  4. All DAG prerequisites are `SUCCEEDED` and integrated.
  5. Worker ID is non-empty and unique.

---

## 2. Worktree Provisioning & Isolation

For subtasks declaring `Workspace Isolation Strategy: Git worktree`:

### 2.1 Directory & Branch Hierarchy
- **Worktree Directory:** Resolved from `worktree.strategy` in `ai/project/config.json`:
  - `"sibling"` (default): `<repo-parent>/<repo-name>-<task-id>`
  - `"nested"`: `<repo-root>/<nested_dir>/<task-id>` (default `<nested_dir>`: `.worktrees`)
- **Task Branch:** `worktree/<branch-slug>/<task-id>` (e.g. `worktree/feature-auth/st-d-01`).
- **Base Commit:** Current coordinator branch HEAD (`git rev-parse HEAD`).

Command executed by `setup_worktree()`:
```bash
git worktree add -b worktree/<branch-slug>/<task-id> <worktree-dir> <coordinator_head>
```

### 2.2 Worktree Validation
Before dispatch and before commit, `verify_worktree_state()` asserts:
1. Worktree directory exists on disk.
2. It is listed in `git worktree list --porcelain`.
3. Its active branch matches `worktree/<branch-slug>/<task-id>` exactly.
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
1. `internal_state == "SUCCEEDED"`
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

## 6. 5-Condition Worktree Cleanup Predicate

Worktree directories are pruned if and only if all five conditions are satisfied:

| Condition | Requirement | Failure Consequence |
| :--- | :--- | :--- |
| **1. Integration & Ancestry** | `integration_status == "INTEGRATED"`, valid `task_commit_sha`, commit is ancestor of coordinator HEAD. | Worktree preserved on disk. |
| **2. Gate Verification** | `verification_passed == True` (passed Gates 1–4). | Worktree preserved on disk. |
| **3. Clean Review State** | `internal_state != "NEEDS_REVIEW"` and `cleanup_status != "NEEDS_REVIEW"`. | Worktree preserved on disk. |
| **4. Identity Match** | Configured worktree path and branch `worktree/<slug>/<task-id>` match. | Worktree preserved on disk. |
| **5. Content Preservation** | Worktree contains 0 unpreserved unique files; every committed deliverable exists in coordinator root with exact SHA-256 match. | Worktree preserved on disk. |

### Branch Retention Invariant
When a worktree passes all 5 conditions, `remove_worktree()` deletes only the worktree directory (`git worktree remove --force .worktrees/<task-id>`). The underlying task branch (`worktree/<branch-slug>/<task-id>`) is intentionally **retained** in `.git/refs/heads/worktree/` for post-merge historical auditability.
