# Operations & Platform Limitations

This document outlines the operational model, error recovery procedures, and documented architectural limitations of **Engineering Platform v2.0**.

---

## 1. Operating Model & Intended Use

Engineering Platform v2.0 is designed for a **single-operator developer workflow** running locally on developer workstations (macOS, Linux, Windows).

### 1.1 Supported Operating Context
- **Single Active Branch:** Operations are scoped to the active feature branch matching `ai/work/<branch-slug>/`. Multi-branch concurrent orchestration within the same working copy is not supported.
- **Interactive Human Supervision:** The human engineer reviews task plans, provides SEC-03 cryptographic approval tokens via interactive terminal, and reviews PR diffs.
- **Single-Host Concurrency:** The orchestrator manages multiple worker tasks concurrently across Git worktrees on the same machine, synchronized via local filesystem locks.

---

## 2. Documented Platform Limitations

The following limitations represent deliberate design boundaries and accepted architectural trade-offs:

### 2.1 Shared OS UID Security Boundary (RISK-01)
- **Constraint:** Worker subshells, Python scripts, IDE extensions, and the human developer all execute under the same host operating system user account.
- **Implication:** The framework does not provide OS kernel-level process isolation between same-UID processes. A rogue script or external tool running under the same user identity could theoretically read other processes' unencrypted memory.
- **Mitigation:** In interactive SEC-03 mode (`approve_plan.py`), the 32-byte signing secret is read via `getpass` and kept in memory; in Model B IDE execution (`run_orchestrated_plan.py --ide-approval-mode`), an explicit local `.git/approval.key` (`0600`) provides plan hash immutability and scope locking rather than multi-user OS isolation.

### 2.2 Repository-Level vs. Kernel-Level Isolation (RISK-02)
- **Constraint:** Git worktree isolation creates independent directories and staging indices. It does **not** create a chroot, Linux namespace, or Docker container.
- **Implication:** Worker processes are not physically prevented by the kernel from making network requests or reading files outside their worktree.
- **Mitigation:** The platform enforces strict post-execution verification:
  - Gate 3b verifies that `execution_directory` was inside the designated worktree.
  - Gate 4 checks the coordinator root diff against `.baseline_manifest.json` and fails closed if any unauthorized file outside `.worktrees/` was touched.

### 2.3 Interactive TTY Requirement (RISK-04)
- **Constraint:** `scripts/approve_plan.py` enforces `sys.stdin.isatty()`.
- **Implication:** The approval tool cannot be executed in headless CI/CD environments or non-interactive subshells without a pseudo-terminal.
- **Rationale:** This is an intentional security guardrail to prevent automated AI models from invoking `approve_plan.py` to self-authorize their own plans.

### 2.4 Retained Task Branch Accumulation (RISK-03)
- **Constraint:** When a worktree passes all 5 cleanup conditions and is removed, the associated Git branch (`worktree/<branch-slug>/<task-id>`) is retained in `.git/refs/heads/worktree/`.
- **Implication:** Over long-running feature development with dozens of subtasks, local branch references will accumulate.
- **Maintenance Procedure:** Once the main feature branch is merged into `main` and deleted, prune stale worktree branches:
  ```bash
  git branch --list "worktree/<branch-slug>/*" | xargs git branch -D
  ```

---

## 3. Operational Failures & Recovery Procedures

### 3.1 Lock Contention (`StateLockError`)
- **Symptom:** `ERR_STATE_LOCK_ACQUISITION_FAILED: Could not acquire .scheduler_state.lock`.
- **Cause:** Another orchestrator instance is actively holding the cross-process lock, or an earlier process terminated ungracefully.
- **Recovery:**
  1. Verify if any background scheduler process is running:
     ```bash
     ps aux | grep schedule_task_dag
     ```
  2. If stale, terminate the hung process. The lock descriptor will be automatically released by the OS kernel. Do **not** delete `.scheduler_state.lock` while processes are running.

### 3.2 Coordinator Merge Conflict (`NEEDS_REVIEW`)
- **Symptom:** `orchestrate_coordinator_integration()` returns `False` with `NEEDS_REVIEW`.
- **Cause:** Changes committed on the task branch conflict textually with other changes committed to the coordinator branch in the interim.
- **Safety Guarantee:** The framework aborts the merge (`git merge --abort`) and leaves the worktree directory `.worktrees/<task-id>` intact on disk.
- **Recovery:**
  1. Inspect the worktree directory: `cd .worktrees/<task-id>`.
  2. Rebase or pull changes from the coordinator branch:
     ```bash
     git merge <feature-branch>
     ```
  3. Resolve conflicts, run verification commands, and re-trigger integration via the scheduler.

### 3.3 Missing or Expired Approval Manifest
- **Symptom:** `ERR_APPROVAL_MANIFEST_EXPIRED` or `ERR_APPROVAL_MANIFEST_INVALIDATED`.
- **Cause:** The manifest TTL (default 24h) has elapsed, or a plan file (`plan.md` or subtask `plan.md`) was modified after signing.
- **Recovery:**
  1. Re-run `python3 scripts/approve_plan.py --branch-slug <slug>` in an interactive terminal.
  2. Enter token and type the confirmation challenge.
  3. Re-run the scheduler with the updated token.

### 3.4 Worktree Collision (`ERR_WORKTREE_PATH_EXISTS`)
- **Symptom:** Worktree provisioning fails because `.worktrees/<task-id>` already exists.
- **Cause:** An earlier subtask failed or was terminated before cleanup.
- **Recovery:**
  1. Inspect `git worktree list`.
  2. If the worktree is no longer needed:
     ```bash
     git worktree remove --force .worktrees/<task-id>
     git branch -D worktree/<slug>/<task-id>
     ```
  3. Re-schedule the wave.
