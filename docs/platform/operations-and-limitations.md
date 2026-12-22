# Operations & Platform Limitations

## 1. Operating Model

Engineering Platform v2.1.0 is designed for a single-operator developer workflow on macOS, Linux, or Windows.

- Operations are scoped to one active branch.
- The operator reviews the IAD and supplies one dynamic approval challenge.
- The approval is bound to a run ID and atomically claimed before scheduling.
- Workers run concurrently on the same host under existing filesystem locks.

## 2. Approval Limitations

### Shared OS UID

The framework does not provide kernel-level isolation between processes running as the same OS user. A rogue same-UID process can read `.git/approval.key`.

Mitigation:

- the key is owner-only and descriptor-validated;
- approval requires one genuine interactive challenge;
- manifest contents are cryptographically bound to the complete execution context.

### Repository-Level Isolation

Git worktrees provide directory and index isolation, not a chroot, namespace, or container. Workers may still access resources outside their worktree unless additional OS sandboxing is added.

## 3. Failure Recovery

### Missing or Invalid Approval

Re-run `scripts/approve_plan.py` for a new approval. Existing invalid manifests are never overwritten automatically.

### Approval Replay

A manifest can be reused only by the same run ID that owns its durable claim. A different run fails closed and requires a new human approval.

### Key Permission Failure

If `.git/approval.key` is malformed, symlinked, incorrectly owned, or not `0600`, the framework fails closed. Correct the key lifecycle manually or remove the unsafe key only after review, then approve again.

### Lock Contention

If scheduler lock acquisition fails, verify that no active scheduler owns the lock. The lock file is persistent and must not be removed while a process is active.

### Coordinator Merge Conflict

The merge is preserved for review and the worktree/branch remain available. Resolve the conflict manually and re-run integration.

### Interrupted Cleanup

Restarting the orchestration reconciles interrupted cleanup state and preserves uncertain or dirty worktrees for review.
