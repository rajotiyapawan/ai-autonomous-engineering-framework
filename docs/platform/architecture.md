# Engineering Platform v2.0 Architecture

This document describes the concrete system architecture, component interactions, and lifecycle invariants of **Engineering Platform v2.0** (Universal Core).

---

## 1. System Overview & Core Philosophy

Engineering Platform v2.0 is an evidence-backed, contract-driven execution orchestrator for software engineering across any technology stack. It bridges human developer intent and automated AI agent execution through:

1. **Cryptographic Human Authority (SEC-03):** Automated agents cannot self-authorize code implementation. Implementation mandates an interactive, challenge-bound human signature (or explicit Model B approval manifest binding).
2. **Repository-Level Worktree Isolation:** Independent subtasks execute in isolated Git worktrees (per `worktree.strategy` in `ai/project/config.json`: sibling `<repo-parent>/<repo-name>-<task-id>` or nested `<nested_dir>/<task-id>`) on dedicated task branches (`worktree/<slug>/<task-id>`), preventing file-system collisions and dirtying of the developer's coordinator root.
3. **Rigorous Completion Verification (Gates 1–4):** Task success requires empirical runtime command execution, explicit agent claims, correlated dispatch IDs, and clean boundary inspection.
4. **Verified Coordinator Integration (DEFECT-04 & DEFECT-05):** Merges into the primary coordinator branch require pre/post HEAD advance checks, commit object validation, and Git ancestry confirmation before dependent tasks can be scheduled.
5. **Fail-Closed Content-Aware Cleanup (DEFECT-02 & DEFECT-03):** Worktrees are removed if and only if all committed outputs are cryptographically verified to exist in the coordinator root with matching SHA-256 hashes.

---

## 2. Component Architecture

```mermaid
graph TD
    subgraph Human Boundary
        Human[Human Operator] -->|Interactive TTY / getpass| AP[scripts/approve_plan.py]
    end

    subgraph Governance & Planning Layer
        Plan[ai/work/slug/plan.md]
        Subtasks[ai/work/slug/subtasks/*/plan.md]
        Manifest[ai/work/slug/.approval_manifest.json]
        AP -->|HMAC-SHA256 Sign| Manifest
        Validator[scripts/validate_platform_state.py] -->|Audit Contracts| Plan
        Validator -->|Audit Boundaries| Subtasks
    end

    subgraph Core Scheduler Layer
        Scheduler[scripts/schedule_task_dag.py - TaskScheduler]
        Lock[Lock Manager: .scheduler_state.lock]
        State[.scheduler_state.json]
        Ledger[.scheduler_events.jsonl]
        
        Scheduler --- Lock
        Scheduler --- State
        Scheduler --- Ledger
        Manifest -->|Load & Verify Token| Scheduler
    end

    subgraph Git Worktree & Execution Layer
        WT1[.worktrees/st-01]
        WT2[.worktrees/st-02]
        Coordinator[Coordinator Root: feature-branch]
        
        Scheduler -->|Provision Wave 1| WT1
        WT1 -->|Gate 1-4 Verify & Commit| WT1
        Scheduler -->|Integrate --no-ff| Coordinator
        Coordinator -->|Provision Wave 2 from HEAD| WT2
    end
```

### Major Components & Responsibilities

| Component | Source Location | Primary Responsibility |
| :--- | :--- | :--- |
| **Interactive Approval Tool** | `scripts/approve_plan.py` | Displays IAD summary, prompts human for dynamic challenge confirmation (`APPROVE <hash8>`), and generates Schema v2.1.0 `.approval_manifest.json`. |
| **Platform State Validator** | `scripts/validate_platform_state.py` | Audits canonical project configuration, Markdown plan structures, file boundary ownership (allowed/forbidden files), and telemetry schema compliance. |
| **Task DAG Scheduler** | `scripts/schedule_task_dag.py` (`TaskScheduler`) | Evaluates DAG dependencies, enforces concurrency limits (`max_workers`), manages lock hierarchy, verifies authorization tokens, and transitions task states. |
| **Worktree Subsystem** | `scripts/schedule_task_dag.py` | Provisions isolated worktrees, checks branch slug invariants, stages authorized files, validates commits, and captures immutable blob hashes. |
| **Coordinator Integrator** | `scripts/schedule_task_dag.py` | Orchestrates 4-phase integration: pre-merge HEAD capture, Git merge (`--no-ff`), post-merge HEAD advance verification, and commit ancestry check. |
| **Artifact Manager** | `scripts/manage_ai_artifacts.py` | Tracks active vs archival artifacts, workspace ownership, and retention policies. |

---

## 3. End-to-End Task Lifecycle

The platform executes tasks through nine strictly ordered phases:

```mermaid
sequenceDiagram
    autonumber
    actor Human as Human Operator
    participant Plan as Plan & Subtasks (ai/work/)
    participant Auth as approve_plan.py
    participant Sched as TaskScheduler
    participant WT as Git Worktree
    participant Coord as Coordinator Branch

    Human->>Plan: 1. Author plan.md and subtask plan.md files
    Human->>Auth: 2. Run approve_plan.py (enter 256-bit token + challenge)
    Auth->>Plan: 3. Write .approval_manifest.json (0600 permissions)
    
    Human->>Sched: 4. Invoke scheduler with verification token
    Sched->>Plan: 5. Verify HMAC signature & plan hash integrity
    Sched->>Sched: 6. Resolve DAG & compute execution waves
    
    Sched->>WT: 7. Provision .worktrees/<task-id> on task branch
    WT->>WT: 8. Worker implements change & runs verification command
    WT->>Sched: 9. Ingest DISPATCH_ACK, WORKER_START, WORKER_COMPLETED
    Sched->>WT: 10. Evaluate Gate 1-4 verification commands & boundaries
    Sched->>WT: 11. Commit authorized outputs (capture blob SHA-256)
    
    Sched->>Coord: 12. Merge task commit into coordinator HEAD (--no-ff)
    Sched->>Coord: 13. Verify coordinator HEAD strictly advanced & ancestry holds
    Sched->>WT: 14. Evaluate 5-Condition Cleanup Predicate & prune worktree
    Sched->>Sched: 15. Advance dependent tasks to READY for subsequent wave
```

---

## 4. Key Lifecycle Invariants

### 4.1 Consolidated Approval Gate
Dependency satisfaction does **not** grant execution authorization. A task whose prerequisites are met transitions from `BLOCKED` to `READY`. However, it cannot be admitted to `ready_queue` or provisioned into a worktree unless covered by a valid, cryptographically signed `.approval_manifest.json` whose HMAC signature matches the independent verification credential.

### 4.2 Integration-Gated Dependency Readiness (DEFECT-05)
For Git-worktree tasks, prerequisite completion requires coordinator integration:
- `internal_state == "SUCCEEDED"`
- `integration_status == "INTEGRATED"`
- Authoritative non-empty `task_commit_sha`
- `git merge-base --is-ancestor <task_commit_sha> <coordinator_head>` returns 0.

Dependent subtasks remain strictly `PENDING` until the prerequisite commit is physically merged into the coordinator branch. When provisioned, the dependent worktree inherits prerequisite deliverables directly from the updated coordinator HEAD.

### 4.3 5-Condition Worktree Cleanup Predicate (DEFECT-02 & DEFECT-03)
A worktree directory (`.worktrees/<task-id>`) is never deleted merely because a subtask reported success. Deletion is authorized if and only if all five conditions pass:
1. **Verified Integration & Ancestry:** `integration_status == "INTEGRATED"`, `task_commit_sha` is present and verified as an ancestor of current coordinator HEAD.
2. **Gate Verification Passed:** `verification_passed == True`.
3. **Zero Unresolved Error State:** `internal_state != "NEEDS_REVIEW"` and `cleanup_status != "NEEDS_REVIEW"`.
4. **Identity Match:** Worktree path and branch match expected slug (`worktree/<slug>/<task-id>`).
5. **Content-Aware Preservation:** The worktree contains zero unpreserved unique files, and every file listed in `task_commit_files` exists in the coordinator root with raw-byte SHA-256 matching the immutable Git blob hash recorded at commit time.

If any condition fails, cleanup fails closed and the worktree is preserved on disk for manual operator inspection.

### 4.4 Coordinator Merge Verification (DEFECT-04)
The coordinator integration lifecycle prevents no-op merges and phantom success:
1. Capture coordinator pre-merge HEAD (`rev-parse HEAD`).
2. Run `git merge --no-ff <task_commit_sha> -m "Integrate completed subtask <task-id>"`.
3. Capture coordinator post-merge HEAD.
4. Verify that post-merge HEAD strictly differs from pre-merge HEAD.
5. Verify that `task_commit_sha` is an ancestor of post-merge HEAD (`merge-base --is-ancestor`).
6. If any step fails, abort merge if possible, record `integration_status = "NEEDS_REVIEW"`, and preserve all worktrees and branches.

---

## 5. Task State Machine

```mermaid
stateDiagram-v2
    [*] --> BLOCKED: Prerequisites Unmet
    [*] --> PENDING: Prerequisites Met (Unapproved)
    BLOCKED --> PENDING: Prerequisites Merged & Ancestor Verified
    PENDING --> READY: Manifest Approved & Token Verified
    READY --> DISPATCH_RESERVED: Slot Allocated
    DISPATCH_RESERVED --> DISPATCHED: Worktree Provisioned & DISPATCH_ACK Ingested
    DISPATCHED --> IN_PROGRESS: WORKER_START Ingested
    IN_PROGRESS --> COMPLETED_PENDING_VERIFICATION: WORKER_COMPLETED & Gates 1-4 Validated
    IN_PROGRESS --> UNKNOWN_TERMINATION: Gate 1-4 Failed
    COMPLETED_PENDING_VERIFICATION --> SUCCEEDED: VERIFIED_COMPLETION Ingested
    SUCCEEDED --> INTEGRATED: Merged into Coordinator HEAD & Ancestry Verified
    SUCCEEDED --> NEEDS_REVIEW: Coordinator Merge Conflict / Failure
    INTEGRATED --> REMOVED: 5-Condition Cleanup Predicate Satisfied
    UNKNOWN_TERMINATION --> NEEDS_REVIEW: Operator Triage Required
```

---

## 6. Worktree vs Coordinator Responsibilities

| Responsibility | Subtask Worktree (`.worktrees/<task-id>`) | Coordinator Workspace (`repo_root`) |
| :--- | :--- | :--- |
| **Git Branch** | Dedicated branch: `worktree/<slug>/<task-id>` | Active feature branch: `<slug>` (e.g. `feature-auth`) |
| **Working Directory** | Isolated worktree path configured via `worktree.strategy` | Repository root |
| **File Modifications** | Strictly limited to declared `allowed_files` | Prohibited during subtask execution; updated only via merge |
| **Staging & Commit** | Incremental explicit staging via `commit_worktree_subtask()` | Coordinator integration commit (`--no-ff`) via scheduler |
| **Baseline Check** | Validated against worktree HEAD | Validated against `.baseline_manifest.json` (porcelain-z delta) |
| **Branch Lifecycle** | Retained in `.git/refs/heads/worktree/` post-cleanup | Maintained throughout feature development |
