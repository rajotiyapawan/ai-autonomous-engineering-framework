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

### 2.4 Retained Branch & Quarantined Worktree Review (RISK-03)
- **Constraint:** Verified-integrated subtask branches (`<branch_prefix>/<branch-slug>/<task-id>`) are automatically retired via non-forced `git branch -d` after worktree removal when `worktree.retire_integrated_branches` is `true` (default). However, non-integrated terminal branches (`RETAINED_NOT_INTEGRATED`), branches with unmerged commits (`RETAINED_NEEDS_REVIEW`), and dirty/uncertain worktrees (`CLEANUP_NEEDS_REVIEW`) are intentionally preserved on disk for human triage.
- **Implication:** Failed, cancelled, timed-out, or `NEEDS_REVIEW` subtasks preserve their worktrees and branches until an operator reviews or cleans them up.
- **Maintenance Procedure:** Inspect preserved worktrees via `git worktree list` and `execution_report.md`; remove reviewed clean worktrees using non-forced `git worktree remove <worktree-path>` and retire fully merged branches via `git branch -d <branch>`. Never force-delete unreviewed work (`git worktree remove --force` or `git branch -D`) without first inspecting uncommitted/unmerged changes.

### 2.5 Cross-Platform Runtime & Lock Nuances (RISK-05)
- **Constraint:** File locking (`fcntl` on POSIX vs `msvcrt` on Windows) and kernel process-containment supervision (Linux cgroups v2 vs Windows Job Objects) depend on host OS interfaces.
- **Implication:** Local execution on macOS validates POSIX locking and core logic while skipping Linux cgroup v2 and Windows Job Object containment tests; native Linux and Windows CI verification is required to validate OS-specific kernel containment and Windows `msvcrt`/path behavior.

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
- **Safety Guarantee:** The framework aborts the merge (`git merge --abort`) and leaves the worktree directory intact on disk (`CLEANUP_NEEDS_REVIEW`).
- **Recovery:**
  1. Inspect the preserved worktree path from `git worktree list` or `execution_report.json`.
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

### 3.4 Worktree Collision & Quarantined Cleanup (`ERR_WORKTREE_PATH_EXISTS` / `CLEANUP_NEEDS_REVIEW`)
- **Symptom:** Worktree provisioning fails because the configured worktree path already exists, or a task finishes with `cleanup_status = "CLEANUP_NEEDS_REVIEW"`.
- **Cause:** An earlier subtask failed, timed out, crashed, left untracked/dirty files, or failed cleanup reporting.
- **Automatic Recovery:** Re-running `AutonomousOrchestrationEngine.run_orchestration_cycle()` automatically reconciles interrupted `CLEANUP_IN_PROGRESS` and eligible `CLEANUP_PENDING` tasks via `WorkspaceCleaner.recover_interrupted_cleanups()`, and cleans up or quarantines terminal worktrees according to `worktree.*` config.
- **Manual Review Recovery:**
  1. Inspect `git worktree list` and `git --no-pager status` inside the quarantined worktree directory.
  2. Save or commit any recoverable changes if needed, then remove a clean worktree safely via non-forced `git worktree remove <worktree-path>`.
  3. Re-schedule or re-run the plan.

### 3.5 Interrupted Ledger Compaction & Artifact Retention
- **Ledger Compaction (`LEDGER_ANCHOR`):** When `.scheduler_events.jsonl` reaches `cleanup.retention.ledger_compaction_threshold_events` (default `500`), compaction records `compaction_in_progress=True`, writes the `LEDGER_ANCHOR` + `snapshot_watermark`, and swaps the ledger atomically. On crash mid-compaction, `TaskScheduler.load_state()` automatically completes or reconciles recovery while preserving strict `ERR_WATERMARK_MISMATCH` tamper detection.
- **Dry-Run Cleanup & Bounded Pruning:**
  - `python3 -B scripts/manage_ai_artifacts.py cleanup --branch <slug> --dry-run` performs **strictly zero filesystem writes** (no archive bundles, `index.json` edits, or temporary files).
  - `python3 -B scripts/manage_ai_artifacts.py prune --dry-run` (or `--execute`) bounds `ai/work/archive/` bundles per `max_archived_bundles` / `retention_max_age_days` while protecting active, unmerged, pinned, corrupt, or uncertain archives.
  - `python3 -B scripts/validate_platform_state.py` surfaces `evaluate_artifact_retention_age()` retention advisories (`ARCHIVAL_REVIEW_ELIGIBLE`, `CLEANUP_REVIEW_ELIGIBLE`) without modifying any files.
