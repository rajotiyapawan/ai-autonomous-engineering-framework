# Security & Approval Architecture (SEC-03)

This document details the cryptographic approval architecture, trust model, credential lifecycle, and security boundaries of **Engineering Platform v2.0**.

---

## 1. Threat Model & Design Objectives

Automated AI coding agents executing within local developer environments possess tool capabilities (e.g., executing subshells, modifying files). Without strict cryptographic enforcement, an automated agent could theoretically:
1. Modify an implementation plan after human review.
2. Approve its own changes without human oversight (agent self-authorization).
3. Escape declared file boundaries and modify sensitive production code.
4. Forge approval records in memory or on disk.

**Engineering Platform v2.0** enforces the **SEC-03 Human Authority Protocol** to guarantee that subtasks cannot be dispatched or implemented without explicit, unforgeable human consent.

---

## 2. SEC-03 Interactive Approval Protocol

### 2.1 The Controlling Terminal Boundary
Plan approval originates exclusively from an interactive terminal session where a human developer is present:
- `scripts/approve_plan.py` verifies `sys.stdin.isatty()`.
- If invoked by an automated agent in a non-interactive subshell, the process fails closed immediately with exit code 1:
  ```
  ❌ Error: approve_plan.py requires an interactive terminal session with a human developer.
  Automated agents cannot self-authorize plans. Manifest signing fails closed.
  ```

### 2.2 Secure Secret Entry
The human operator is prompted for an approval signing token using `getpass.getpass()`:
- The token must be exactly 64 hexadecimal characters (256 bits of cryptographically random entropy).
- Keystrokes are not echoed to the terminal.
- The token is never accepted as a command-line argument (`--token`), preventing leakage into `ps`, shell history files (`~/.bash_history`, `~/.zsh_history`), or system process tables.
- The token is never stored in environment variables or persisted to disk.

### 2.3 Dynamic Plan-Bound Challenge
To prevent accidental approval or rubber-stamping, the approval tool presents a human-readable summary of all declared subtasks and requires typing an exact, dynamically computed confirmation challenge:
- Canonical plan hash is computed: `SHA256(plan.md)`.
- Challenge phrase format: `APPROVE <hash[:8]>` (e.g. `APPROVE 2ff2a83f`).
- Any typo, mismatch, or EOF aborts the approval and deletes temporary files.

---

## 3. Cryptographic Manifest Construction (Schema v2.1.0)

Once the challenge is satisfied, `sign_manifest_with_user_confirmation()` generates a canonical JSON representation:

```json
{
  "schema_version": "2.1.0",
  "parent_plan_hash": "2ff2a83f0a0699cc2fd5895f7eee2eaac2a07f8e795c84bb684915edd2d5a116",
  "governance_sources_hash": "5eed2d6fd282a8052f5e08217f9d04b69f82622d6905dd90616fccd85aa079c8",
  "subtask_manifests": {
    "st-d-01": "a1b2c3d4...",
    "st-d-02": "e5f6g7h8..."
  },
  "approval_record": {
    "status": "APPROVED",
    "approver": "User",
    "user_approval_signature": "<hmac_sha256_hex>",
    "approved_utc": "2026-11-14T19:55:44.160000+00:00",
    "expires_utc": "2026-11-15T19:55:44.160000+00:00",
    "nonce": "c4b8e1f08a9d4217b182e21935ac93f1"
  }
}
```

### 3.1 Canonical Fields & Signature Calculation
The HMAC signature is calculated over the canonical serialized JSON of:
- `approver`
- `approved_utc`
- `expires_utc`
- `nonce`
- `parent_plan_hash`
- `schema_version`
- `subtask_manifests` (map of subtask ID to plan signature)
- `governance_sources_hash` (hash of canonical governance rules)

Algorithm:
$$\text{Signature} = \text{HMAC-SHA256}_{\text{secret}}(\text{SHA256}(\text{CanonicalJSON}))$$

### 3.2 Secure Atomic Storage
- The manifest is written via a unique temporary file (`.approval_manifest.json.tmp.<uuid>`).
- File descriptor is opened with `os.O_CREAT | os.O_WRONLY | os.O_TRUNC` and restrictive `0o600` permissions (owner read/write only).
- Atomically replaced into `.approval_manifest.json`.

---

## 4. Verification & Validation Invariants

When `TaskScheduler.load_approval_manifest()` is invoked:

1. **Schema Check:** Must match `"2.1.0"`. Legacy Schema `1.0.0` and `2.0.0` manifests fail closed.
2. **Credential Independence:** The scheduler must be provided with the independent verification credential via `scheduler.set_verification_token()`. The token is held only in memory.
3. **Constant-Time Comparison:** The calculated HMAC is compared against `user_approval_signature` using `hmac.compare_digest()` to prevent timing side-channel attacks.
4. **Temporal Bounds (TTL):**
   - Minimum TTL: 60 seconds.
   - Maximum TTL: 7 days.
   - Clock skew allowance: maximum 300 seconds into the future.
   - Expired manifests (`now_utc >= expires_utc`) fail closed with `ERR_APPROVAL_MANIFEST_EXPIRED`.
5. **Plan & Subtask Integrity:**
   - The current SHA-256 of `plan.md` must match `parent_plan_hash`.
   - Every subtask on disk must exist in `subtask_manifests` with matching content signatures. Any edit to a subtask plan invalidates the signature (`ERR_APPROVAL_MANIFEST_INVALIDATED`).
6. **Governance Integrity:**
   - The canonical governance rules must match `governance_sources_hash`. Modifying platform rules after approval invalidates execution.

---

## 5. Trust Boundaries & Inherent Limitations

To maintain architectural integrity, the platform's security boundaries and non-guarantees are explicitly documented:

### Cryptographic Integrity vs. Human Identity Assurance
- **What is Guaranteed:** The HMAC signature guarantees cryptographic integrity. It proves that whoever held the 32-byte secret explicitly authorized the canonical manifest content.
- **What is NOT Guaranteed:** It does *not* prove physical biometric identity. If an attacker gains access to the human operator's terminal session while the operator is entering the token, the framework cannot distinguish the attacker from the operator.

### Shared OS UID Boundary
- Both the orchestrator process, the worker subshells, and the human developer operate under the same host OS user account.
- The framework does **not** provide kernel-level process isolation between same-UID processes. A rogue process running under the same UID could theoretically inspect other same-UID process memory if OS security policies permit.
- *Mitigation:* Interactive `approve_plan.py` keeps the operator token in memory only; Model B IDE execution stores a `0600` key in `.git/approval.key` for plan-hash immutability and scope boundary locking rather than multi-user OS isolation.

### Nonce & Replay Semantics
- The `nonce` in Schema `2.1.0` guarantees that every approval signing ceremony produces a globally unique signature, even if the plan content is identical.
- Replaying an approval manifest on a different branch or after plan modification fails closed because the file path, parent plan hash, and branch slug must match.
- Within its active TTL window on the same branch without plan modifications, a signed manifest is valid for the scheduled run.

---

## 6. Prohibited Security Practices

The following actions are strictly prohibited by platform policy:
- Storing signing tokens in configuration files, `.env` files, or Git history.
- Passing tokens via command-line arguments.
- Creating reusable or hardcoded approval bypasses in test suites.
- Relaxing manifest file permissions beyond `0600`.
