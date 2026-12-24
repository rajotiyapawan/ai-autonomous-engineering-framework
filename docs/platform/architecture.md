# Engineering Platform v2.3.0 Architecture

This document describes the concrete system architecture, component interactions, and lifecycle invariants of **Engineering Platform v2.3.0** (Universal Core).

---

## 1. System Overview & Core Philosophy

Engineering Platform v2.3.0 is an evidence-backed, contract-driven execution orchestrator for software engineering across any technology stack. It bridges human developer intent and automated AI agent execution through:

1. **Cryptographic Human Authority (SEC-03):** Automated agents cannot self-authorize code implementation. Implementation requires one interactive, IAD-bound human challenge and a durable run claim.
2. **Repository-Level Worktree Isolation:** Independent subtasks execute in isolated Git worktrees (per `worktree.strategy` in `ai/project/config.json`: sibling `<repo-parent>/<repo-name>-<task-id>` or nested `<nested_dir>/<task-id>`) on dedicated task branches (`worktree/<slug>/<task-id>`), preventing file-system collisions and dirtying of the developer's coordinator root.
3. **Rigorous Completion Verification (Gates 1–4):** Task success requires empirical runtime command execution, explicit agent claims, correlated dispatch IDs, and clean boundary inspection.
4. **Verified Coordinator Integration (DEFECT-04 & DEFECT-05):** Merges into the primary coordinator branch require pre/post HEAD advance checks, commit object validation, and Git ancestry confirmation before dependent tasks can be scheduled.
5. **Fail-Closed Content-Aware Cleanup (DEFECT-02 & DEFECT-03):** Worktrees are removed if and only if all committed outputs are cryptographically verified to exist in the coordinator root with matching SHA-256 hashes.

---

## 2. Component Architecture

```mermaid
graph TD
    subgraph Human Boundary
        Human[Human Operator] -->|Interactive TTY / one IAD challenge| AP[scripts/approve_plan.py]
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
| **Platform State Validator** | `scripts/validate_platform_state.py` | Audits canonical project configuration, Markdown plan structures, file boundary ownership (allowed/forbidden files), telemetry schemas, and retention advisories. |
| **Task DAG Scheduler** | `scripts/schedule_task_dag.py` (`TaskScheduler`) | Evaluates DAG dependencies, enforces concurrency limits (`max_workers`), manages lock hierarchy, compacts ledgers (`LEDGER_ANCHOR`), bounds run-state files, and retires verified branches (`git branch -d`). |
| **Worktree Subsystem** | `scripts/schedule_task_dag.py` | Provisions isolated worktrees, checks branch slug invariants, stages authorized files, validates commits, captures immutable blob hashes, and removes clean worktrees without `--force`. |
| **Coordinator Integrator** | `scripts/coordinate_integration.py` / `scripts/schedule_task_dag.py` | Orchestrates 4-phase integration: pre-merge HEAD capture, Git merge (`--no-ff`), post-merge HEAD advance verification, ancestry check, and `CoordinatorVerifier`. |
| **Cleanup & Reporting Engine** | `scripts/workspace_cleanup.py` (`WorkspaceCleanupEvaluator`, `WorkspaceCleaner`, `ExecutionReporter`) | Evaluates the 9-condition cleanup predicate, reconciles interrupted cleanups, quarantines dirty/uncertain terminal worktrees, triggers safe branch retirement, and writes atomic JSON/MD execution reports. |
| **Orchestration Engine** | `scripts/autonomous_orchestration_engine.py` | Coordinates startup recovery, wave scheduling, worker execution, integration, verification, automatic terminal cleanup/quarantine, exception recovery, and report persistence. |
| **Artifact Manager** | `scripts/manage_ai_artifacts.py` | Tracks active vs archival artifacts, workspace ownership, zero-write `--dry-run` cleanup simulation, and bounded archive-bundle retention. |

---

## 3. End-to-End Task Lifecycle

The platform executes tasks through ordered, crash-recoverable phases:

```mermaid
sequenceDiagram
    autonumber
    actor Human as Human Operator
    participant Plan as Plan & Subtasks (ai/work/)
    participant Auth as approve_plan.py
    participant Engine as AutonomousOrchestrationEngine
    participant Sched as TaskScheduler
    participant WT as Git Worktree
    participant Coord as Coordinator Branch

    Human->>Plan: 1. Author plan.md and subtask plan.md files
    Human->>Auth: 2. Run approve_plan.py (review IAD and approve context digest)
    Auth->>Plan: 3. Write .approval_manifest.json (0600 permissions)

    Human->>Engine: 4. Run run_orchestrated_plan.py with the printed run ID
    Engine->>Sched: 5. Recover interrupted subtasks, integrations, verifications, cleanups
    Sched->>Plan: 6. Verify HMAC, complete context, and durable approval claim
    Sched->>Sched: 7. Resolve DAG & compute execution waves

    Sched->>WT: 8. Provision worktree on <branch_prefix>/<slug>/<task-id>
    WT->>WT: 9. Worker implements change & runs verification command
    WT->>Sched: 10. Ingest DISPATCH_ACK, WORKER_START, WORKER_COMPLETED
    Sched->>WT: 11. Evaluate Gate 1-4 verification commands & boundaries
    Sched->>WT: 12. Commit authorized outputs (capture blob SHA-256)

    Sched->>Coord: 13. Merge task commit into coordinator HEAD (--no-ff) & verify
    Engine->>WT: 14. Evaluate 9-Condition Predicate, write atomic reports, remove clean worktree
    Engine->>Coord: 15. Conservatively retire verified branch (git branch -d) or quarantine dirty state
    Sched->>Sched: 16. Compact ledger at threshold & advance dependent waves
```

---

## 4. Key Lifecycle Invariants

### 4.1 Consolidated Approval Gate
Dependency satisfaction does **not** grant execution authorization. A task whose prerequisites are met transitions from `BLOCKED` to `READY`. However, it cannot be admitted to `ready_queue` or provisioned into a worktree unless covered by a valid, cryptographically signed `.approval_manifest.json` whose HMAC signature matches the independent verification credential.

### 4.2 Integration-Gated Dependency Readiness (DEFECT-05)
For Git-worktree tasks, prerequisite completion requires coordinator integration:
- `internal_state` in `("SUCCEEDED", "VERIFIED_INTEGRATED")`
- `integration_status == "INTEGRATED"`
- Authoritative non-empty `task_commit_sha`
- `git merge-base --is-ancestor <task_commit_sha> <coordinator_head>` returns 0.

Dependent subtasks remain strictly `PENDING` until the prerequisite commit is physically merged into the coordinator branch. When provisioned, the dependent worktree inherits prerequisite deliverables directly from the updated coordinator HEAD.

### 4.3 9-Condition Worktree Cleanup Predicate & Quarantine (DEFECT-02 & DEFECT-03)
An integrated worktree directory is never deleted merely because a subtask reported success. [`WorkspaceCleanupEvaluator.can_cleanup_worktree()`](../../scripts/workspace_cleanup.py) authorizes deletion if and only if all **9 conditions** pass:
1. **Operator Cleanup Authorization & Terminal State:** `operator_cleanup_authorization.status == "AUTHORIZED"` when `worktree.cleanup_require_operator_auth` is `true`, and `internal_state` is `SUCCEEDED` or `VERIFIED_INTEGRATED`.
2. **Conclusive Process Termination Evidence:** `worker_process_termination.containment_status == "CONTAINED"`.
3. **Git Integration Completed:** `integration_status == "INTEGRATED"` and non-empty `task_commit_sha`.
4. **Post-Integration Verification Passed:** `post_integration_verification_status == "VERIFIED_INTEGRATED"` (when gate/auth enforcement applies).
5. **Completion Gates 1–4 Passed:** `verification_passed == True`.
6. **Verified Coordinator HEAD & Ancestry:** Coordinator HEAD matches `coordinator_verified_head` and `task_commit_sha` is an ancestor of coordinator HEAD.
7. **Worktree & Branch Identity Match:** Worktree path does not escape repo parent, is registered in Git, and matches `<branch_prefix>/<slug>/<task-id>`.
8. **Cleanliness, Allowlist & Content Preservation:** `git status --porcelain=v1 --untracked-files=all` is clean, any Git-ignored files match `cleanup.*` allowlists, and every `task_commit_files` entry exists in the coordinator root with raw-byte SHA-256 matching `task_commit_output_hashes`.
9. **Zero Review / Stale Error State:** `internal_state != "NEEDS_REVIEW"`, `cleanup_status != "NEEDS_REVIEW"`, and directory is not missing while still registered in Git.

If any condition fails (or if a failed/cancelled/timed-out/crashed subtask has dirty files, unmerged commits, or uncertain process containment), cleanup fails closed (`CLEANUP_NEEDS_REVIEW`), preserving both the worktree and branch for inspection. Integrated worktrees that pass removal are removed via non-forced `git worktree remove`, and their verified branches are conservatively retired via `git branch -d` only when `retire_integrated_branches` is enabled and ancestry holds.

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
    IN_PROGRESS --> UNKNOWN_TERMINATION: Gate Failed / Timeout / Crash
    IN_PROGRESS --> FAILED: Execution Failure
    IN_PROGRESS --> CANCELLED: Task Cancelled
    COMPLETED_PENDING_VERIFICATION --> SUCCEEDED: VERIFIED_COMPLETION Ingested
    SUCCEEDED --> VERIFIED_INTEGRATED: Merged & Post-Integration Verified
    SUCCEEDED --> NEEDS_REVIEW: Coordinator Merge Conflict / Failure
    VERIFIED_INTEGRATED --> CLEANUP_COMPLETED: 9-Condition Cleanup & Safe Branch Retirement
    FAILED --> CLEANUP_NEEDS_REVIEW: Dirty/Unmerged Quarantined
    CANCELLED --> CLEANUP_NEEDS_REVIEW: Dirty/Unmerged Quarantined
    UNKNOWN_TERMINATION --> CLEANUP_NEEDS_REVIEW: Uncertain/Dirty Quarantined
```

---

## 6. Worktree vs Coordinator Responsibilities

| Responsibility | Subtask Worktree | Coordinator Workspace (`repo_root`) |
| :--- | :--- | :--- |
| **Git Branch** | Dedicated branch: `<branch_prefix>/<slug>/<task-id>` | Active feature branch: `<slug>` (e.g. `feature-auth`) |
| **Working Directory** | Isolated worktree path configured via `worktree.strategy` | Repository root |
| **File Modifications** | Strictly limited to declared `allowed_files` | Prohibited during subtask execution; updated only via merge |
| **Staging & Commit** | Incremental explicit staging via `commit_worktree_subtask()` | Coordinator integration commit (`--no-ff`) via scheduler |
| **Baseline Check** | Validated against worktree HEAD | Validated against `.baseline_manifest.json` (porcelain-z delta) |
| **Branch Lifecycle** | Verified integrated branches conservatively retired via `git branch -d` when `retire_integrated_branches=true`; non-integrated/unmerged branches retained | Maintained throughout feature development |
