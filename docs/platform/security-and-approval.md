# Security & Approval Architecture (SEC-03)

## 1. Human Approval Boundary

The framework requires exactly one genuine human approval for each execution run:

1. `scripts/approve_plan.py` requires an interactive terminal.
2. It generates and displays the Implementation Approval Document (IAD).
3. It establishes and displays the run ID before requesting approval.
4. It displays the complete canonical approval-context digest.
5. It requests exactly one dynamic confirmation:

   ```text
   APPROVE <approval-context-digest-prefix>
   ```

6. It writes the signed approval manifest and returns control to the operator.

There is no approval token prompt, CLI/environment token, synthetic input, or second overwrite prompt. A manifest that already exists is not overwritten unless the operator explicitly supplies `--overwrite`; that reapproval still uses exactly one challenge.

## 2. Approval Key Lifecycle

The framework uses a random 256-bit HMAC key stored at `.git/approval.key`.

Key creation:

- Uses exclusive, atomic file creation.
- Writes exactly 32 bytes.
- Calls `fsync` before publishing the key.
- Reopens the file and verifies the exact bytes.
- Applies owner-only `0600` permissions on POSIX systems.

Key validation:

- Opens the file with no-follow semantics.
- Verifies the opened descriptor is a regular file.
- Verifies ownership by the current OS user.
- Verifies exact `0600` permissions.
- Rejects malformed, unreadable, symlinked, or incorrectly protected keys.

The framework fails closed when secure descriptor-based ownership or permission enforcement is unavailable. It does not silently repair insecure permissions or fall back to a less-protected key.

## 3. Manifest Binding

Schema v2.1.0 `.approval_manifest.json` files are validated imperatively by `TaskScheduler.load_approval_manifest()` in `scripts/schedule_task_dag.py` (no separate JSON Schema file exists under `ai/core/schemas/`). Required emitted top-level and `approval_record` fields:

- `schema_version` (`"2.1.0"`)
- `approval_id`
- `authorization_method` (`"INTERACTIVE_IAD_CHALLENGE"`)
- `key_id`
- `repository_identity`
- `approval_context_hash`
- `parent_plan_hash`
- `subtask_manifests`
- `iad_document_hash`
- `governance_sources_hash` *(emitted when resolved; mandatory under strict RC-06 governance resolution)*
- `branch_slug`
- `coordinator_head` *(empty string `""` if HEAD cannot be resolved at signing time)*
- `max_workers`
- `run_id`
- `approval_record.status` (`"APPROVED"`), `approval_record.approver`, `approval_record.nonce`, `approval_record.approved_utc`, `approval_record.expires_utc`, `approval_record.user_approval_signature` (HMAC-SHA256)

The approval-context digest covers the complete execution context. A change to any bound field invalidates the approval.

## 4. Run Claim and Replay Prevention

Before scheduling, `run_orchestrated_plan.py` (and `scripts/schedule_task_dag.py --schedule`) calls `claim_approval_manifest()`, which validates the manifest, enforces `manifest.run_id == scheduler.run_id` (`ERR_APPROVAL_RUN_ID_MISMATCH`), and atomically persists a single `state["approval_claim"]` record in the active scheduler state file (`.scheduler_state.json` or run-scoped `scheduler_run_<run_id>.json`) under the existing scheduler lock.

The durable claim records:

- approval ID (`approval_id`);
- approval-context hash (`approval_context_hash`);
- key ID (`key_id`);
- nonce (`nonce`);
- run ID (`run_id`);
- claim timestamp (`claimed_utc`).

Within that state file, recovering the same claim for the same run is idempotent, while a different run, changed context, or different approval fails closed with `ERR_APPROVAL_REPLAY_REJECTED`. Concurrent claims on the same state file are serialized by the existing scheduler lock and persisted with the state checksum.

*Boundary note:* `state["approval_claim"]` is a single-claim lock per scheduler state file — **not** a global historical nonce revocation registry across separate run-scoped state files.

## 5. Model A and Model B

### Model A

The operator runs `scripts/approve_plan.py`, reviews the IAD, and supplies the one dynamic challenge. Execution is then started separately with the approval-bound run ID.

### Model B

The IDE invokes the same human approval action and obtains the same one genuine interactive approval. Chat text or an agent-provided input stream does not authorize a manifest. After approval, the IDE invokes `run_orchestrated_plan.py` with the displayed run ID.

Neither model permits an agent to sign or self-authorize a manifest.

## 6. Autonomous Execution

After a valid manifest is claimed:

- no additional approval prompt is required;
- workers execute under the existing scheduler and worktree architecture;
- recovery uses the same run ID and durable claim;
- a new run requires a new human approval.

## 7. Security Limitations

This remains a local same-user HMAC trust model:

- a process running as the same OS user may read `.git/approval.key`;
- a compromised terminal or agent with direct terminal control may satisfy the challenge;
- POSIX descriptor checks protect against accidental disclosure and unrelated users, but not a fully compromised same-UID process.

The implementation intentionally uses the Python standard library and existing scheduler state. It does not introduce native signer applications, IPC, external cryptography dependencies, or a privileged signing service.
