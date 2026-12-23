# Prompt-Driven Parallel Task Orchestrator Contract

Canonical specification for prompt-driven parallel task orchestration, decomposition, DAG dependency scheduling, pre-execution file ownership enforcement, workspace isolation, and integrated verification.

---

## 1. Single Source of Truth & Authority

This document is the **single canonical source of truth** for prompt-driven orchestration behavior across repositories using the Universal Core.
All framework entry points ([`AI_RULES.md`](../../AI_RULES.md), [`PLATFORM.md`](../../PLATFORM.md)) and subtask plans reference this specification.

This specification coordinates work; it **does not override or replace** existing authoritative policy documents:
- Mandatory Safety & Prohibited Actions: [`ai/core/safety.md`](safety.md)
- Plan Approval & Subtask Protocols: [`ai/core/plan-approval.md`](plan-approval.md)
- Zero-Triviality Production Code Protection & Baseline Guardrails: [`ai/core/production-code.md`](production-code.md)
- Definition of Done & Module Unit Test Invariants: [`ai/core/definition-of-done.md`](definition-of-done.md)
- Platform Contract & Precedence Hierarchy: [`PLATFORM.md`](../../PLATFORM.md)

### Applicability to Read-Only Investigations & Audits
This orchestrator contract applies to multi-scope, independent read-only investigations and audits (Category A) that benefit from parallel inspection, alongside implementation and test-remediation tasks:
- **Contract Reuse**: The same DAG representation, artifact registration, cost-benefit analysis, scheduler dispatch (`scripts/schedule_task_dag.py`), worker telemetry, and coordinator verification contracts apply.
- **Read-Only Boundaries**: Read-only investigation subtasks must define strict `Allowed Files` / `Forbidden Files` matching their inspection scope and must never modify production or test code.
- **Workspace Isolation**: Worktree provisioning is not imposed unconditionally on read-only tasks; file-scoped shared workspaces or advisory inspection boundaries are fully permitted per Section 6.
- **Scheduler Availability & Fallback**: Scheduler availability alone does not justify parallel execution; the coordination cost-benefit model (Section 5) must be satisfied. If parallel execution is unsuitable or scheduler invocation is unavailable, synchronous fallback (`SYNCHRONOUS_FALLBACK`) per `ai/core/flows/investigate.md` is valid.

---

## 2. Orchestration End-to-End Lifecycle & Single-Approval Product Invariant

For every prompt submitted by a user, the Orchestrator executes or coordinates through the following 12 lifecycle stages following a strict **Single-Approval Product Invariant**:

$$\text{ONE HUMAN APPROVAL} \longrightarrow \text{AUTONOMOUS FRAMEWORK EXECUTION} \longrightarrow \text{VERIFIED DELIVERY}$$

The user specifies WHAT needs to be done and approves the resulting implementation plan **EXACTLY ONCE** through the interactive approval CLI or equivalent IDE approval action. The framework autonomously evaluates execution strategy, materializes subtasks, manages dependencies, provisions worktrees, coordinates execution, runs tests, and delivers verified results without requesting secondary approvals for CLI execution, worker creation, DAG scheduling, or routine recovery.

The framework requires one genuine interactive human approval for each run. The approved IAD is bound to the repository, branch, coordinator HEAD, run ID, plan, subtasks, governance, and worker count. The HMAC manifest (`.approval_manifest.json`, Schema v2.1.0) provides **Plan Hash Immutability, Scope Boundary Locking (`Allowed Files`), and Post-Approval Tamper Protection**. It does not claim independent cryptographic human identity authentication.

```mermaid
graph TD
    A["1. Understand"] --> B["2. Inspect"]
    B --> C["3. Decompose & Strategy Eval"]
    C --> D["4. Classify & Strategy Decision"]
    D --> E["5. Represent & Materialize"]
    E --> F["6. Single Approval Gate"]
    F --> G["7. Schedule (Waves)"]
    G --> H["8. Delegate Bridge"]
    H --> I["9. Monitor"]
    I --> J["10. Integrate"]
    J --> K["11. Verify"]
    K --> L["12. Report Delivery"]
```

### Stage 1: Understand
- **Role**: Coordinator
- **Inputs**: Raw user prompt, active chat context, user constraints.
- **Outputs**: High-level problem statement, target goals, explicit exclusions, and acceptance criteria; structured specification draft (`spec.json`).
- **Preconditions**: Prompt received.
- **Decision Rules**: For complex or multi-part requests, load and apply the prompt drafting template in [`ai/core/templates/spec-prompt.md`](templates/spec-prompt.md) to draft a structured specification conforming to `ai/core/schemas/specification.schema.json`. Preserve the original prompt verbatim, and validate/persist it via `python scripts/validate_platform_state.py --generate-spec --prompt-file <path> --draft-file <path> --workspace <path>`.
- **Failure/Recovery**: If user intent is ambiguous or contradictory (`clarification_required: true`), stop automatic retries and ask the user for clarification before proceeding.

### Stage 2: Inspect
- **Role**: Coordinator / Read-only Auditor
- **Inputs**: Target goals, repository files, Git baseline status (`git status --short`), project conventions (`ai/project/`).
- **Outputs**: Inspected file list, pre-existing baseline changes, integration boundaries, relevant test suites, registered manifest entries, validated `spec.json`.
- **Preconditions**: Read-only access to repository.
- **Decision Rules**: Record pre-existing modified, staged, or untracked files as the protected baseline. If specification validation fails, parse machine-readable JSON diagnostics and perform bounded agent redrafting utilizing [`ai/core/templates/spec-prompt.md`](templates/spec-prompt.md) (maximum 3 iterations). Register active plans and subtasks in `ai/work/<branch-slug>/manifest.json` via `python scripts/manage_ai_artifacts.py register`. Creating loose audit files in repository root is strictly forbidden.
- **Failure/Recovery**: If files or context are missing, use search tools (`find_files`, `grep`) to discover assets before decomposing.

### Stage 3: Decompose & Autonomous Strategy Evaluation
- **Role**: Coordinator
- **Inputs**: Inspected context, goals, architecture boundaries, affected file count, file ownership overlap, dependency relationships, shared interface coupling, risk assessment, and expected execution overhead vs benefit.
- **Outputs**: Minimal set of subtasks and mandatory autonomous strategy evaluation (`DIRECT_SEQUENTIAL` vs `GOVERNED_MULTI_SUBTASK_EXECUTION`).
- **Preconditions**: Mandatory for every prompt before presenting the implementation plan for approval. Analyze whether the request can be decomposed into independent subtasks. Avoid artificial task fragmentation.
- **Failure/Recovery**: Re-combine over-fragmented subtasks if coordination cost outweighs execution benefit.

### Stage 4: Classify & Strategy Decision
- **Role**: Coordinator
- **Inputs**: Proposed subtasks, file modification scopes, coupling analysis, and strategy decision criteria (Section 5).
- **Outputs**: Task category assigned to each subtask (Category A/B/C/D) and machine-readable `STRATEGY_DECISION_RECORD` embedded in `plan.md`.
- **Preconditions**: Subtasks defined and file scopes inspected.
- **Decision Rules**: Categorize into Category A (*Independent*), Category B (*Contract-dependent*), Category C (*Sequential*), or Category D (*Unsafe/Ambiguous*). Apply deterministic criteria (Section 5) to select `DIRECT_SEQUENTIAL` or `GOVERNED_MULTI_SUBTASK_EXECUTION`.
- **Failure/Recovery**: If a subtask has overlapping write paths or ambiguous boundaries with another task, assign Category B or C to serialize or lock contracts first.

### Stage 5: Represent & Subtask Materialization
- **Role**: Coordinator
- **Inputs**: Classified subtasks, file scope declarations, category assignments, strategy decision record.
- **Outputs**: Task plans written to `ai/work/<branch-slug>/subtasks/<subtask-id>/plan.md` matching `scripts/materialize_plan.py` schema, and DAG representation in `ai/work/<branch-slug>/plan.md`.
- **Preconditions**: Subtask classification and strategy decision complete.
- **Decision Rules**: Format subtasks using `### Subtask st-id (Title)` headings containing mandatory fields (`Goal`, `Category`, `Depends On`, `Allowed Files`, `Forbidden Files`, `Workspace Isolation Strategy`, `Verification Commands`). Graph MUST be acyclic.
- **Failure/Recovery**: If dependency cycle or missing reference is detected, re-plan DAG before proceeding.

### Stage 6: Single Approval Gate
- **Role**: Coordinator / User
- **Inputs**: Parent plan, subtask DAG, `STRATEGY_DECISION_RECORD`, production changes list, ask-first items.
- **Outputs**: Explicit user approval record in plan Approval Log.
- **Preconditions**: Plan written, subtasks materialized, and presented to user in chat.
- **Decision Rules**: STOP and wait for explicit user approval in chat EXACTLY ONCE before executing any file modifications. User approval authorizes the framework to proceed with the selected strategy.
- **Failure/Recovery**: If user requests changes or denies approval, adjust plan and re-submit.

### Stage 7: Schedule (Execution Waves)
- **Role**: Coordinator
- **Inputs**: Approved subtask DAG, validator state (`validate_platform_state.py`).
- **Outputs**: Validated execution waves (Wave 1, Wave 2, ...).
- **Preconditions**: Plan approved by user in chat and DAG validated free of cycles/missing refs.
- **Decision Rules**: Derive waves programmatically: Wave 1 contains tasks with `Depends On: None`. Wave N contains tasks whose prerequisites all completed in Waves < N. Never trust manual wave assignments.
- **Failure/Recovery**: If prerequisite in Wave K fails, block dependent tasks in Wave K+1 and evaluate if independent sub-graphs can proceed.

### Stage 8: Delegate & Execute Bridge
- **Role**: Coordinator / Execution Bridge
- **Inputs**: Approved parent plan Markdown file (`ai/work/<branch-slug>/plan.md`), target branch slug, and existing human-signed `.approval_manifest.json` created by interactive `scripts/approve_plan.py`.
- **Outputs**: Governed CLI invocation of `python3 scripts/run_orchestrated_plan.py --plan-file <path> --branch <slug> --run-id <run-id>`.
- **Preconditions**: Human completes interactive TTY approval through `scripts/approve_plan.py` (`APPROVE {approval_context_hash[:8]}`). Chat text or agent-provided input streams do not authorize manifest signing.
- **Decision Rules**: For `GOVERNED_MULTI_SUBTASK_EXECUTION` plans, `scripts/run_orchestrated_plan.py` validates and atomically claims the existing `.approval_manifest.json` (Schema v2.1.0) bound to approved plan hashes and delegates execution. Direct file modifications in the main repository are forbidden during orchestrated execution.
- **Failure/Recovery**: If `run_orchestrated_plan.py` returns a non-zero exit code or `NEEDS_REVIEW`, stop and report failure evidence from `EXECUTION_REPORT.md` to the user without attempting direct workspace edits.

### Stage 9: Monitor
- **Role**: Coordinator
- **Inputs**: Active task status, task execution logs, handoffs.
- **Outputs**: Updated task statuses (`Planned`, `Ready`, `Running`, `Completed`, `Failed`, `Blocked`).
- **Preconditions**: Subtasks dispatched.
- **Decision Rules**: Track completion status. Verify subtask modified files match declared `Allowed Files`.
- **Failure/Recovery**: Mark scope violations or failing tasks as `Failed` or `Blocked`.

### Stage 10: Integrate
- **Role**: Coordinator
- **Inputs**: Completed subtask diffs, worktree branches / shared workspace outputs.
- **Outputs**: Integrated git working tree state on target branch.
- **Preconditions**: All subtasks in execution wave completed successfully.
- **Decision Rules**: Review combined diff (`git diff --name-only`). Reconcile overlapping changes or conflicting assumptions explicitly. Promote durable architectural decisions to `ai/project/decisions/` using `python scripts/manage_ai_artifacts.py promote`.
- **Failure/Recovery**: If merge conflict or architectural mismatch occurs, resolve using project conventions or ask user if ambiguous.

### Stage 11: Verify
- **Role**: Coordinator
- **Inputs**: Integrated working tree, modified module list.
- **Outputs**: Execution test results, platform state validator status.
- **Preconditions**: Integration complete.
- **Decision Rules**: Run configured verification commands from `ai/project/config.json` (`verification.post_integration_commands`) per [`ai/core/definition-of-done.md`](definition-of-done.md). Run `python3 -B scripts/validate_platform_state.py`.
- **Failure/Recovery**: If integrated tests fail, classify failure per DoD and fix root cause before completion.

### Stage 12: Report
- **Role**: Coordinator
- **Inputs**: Verification evidence, status line, changed files list.
- **Outputs**: Final completion report ending with standard DoD status line, branch closure metadata.
- **Preconditions**: Verification complete.
- **Decision Rules**: Report completed tasks, changed files relative to baseline, test evidence, limitations, and explicit DoD status line. Record branch closure metadata using `python scripts/manage_ai_artifacts.py archive --branch <branch-slug>`.
- **Failure/Recovery**: End with `NOT DONE: verification blocked` if required tests could not be executed.

---

## 3. Logical Orchestration Roles

To ensure clear ownership and separation of concerns, the Orchestrator assigns tasks to logical roles:

| Logical Role | Primary Responsibility | Permitted File Modification Scope |
| :--- | :--- | :--- |
| **Coordinator** | Parent plan, prompt decomposition, DAG scheduling, contract locking, integration, final verification, and reporting. | `ai/work/<branch-slug>/` plan and handoff files only. |
| **Read-Only Auditor** | Inspects codebase, architecture, test suites, and configurations without changing state. | **None** (Read-only execution). |
| **Scoped Implementer** | Implements specific code or test changes within assigned subtask scope. | Strictly confined to declared `Allowed Files`. |
| **Test Engineer** | Writes, improves, or runs unit and integration tests. | Assigned test files (`paths.test_paths` in `ai/project/config.json`) and test configurations. |
| **Independent Reviewer** | Reviews integrated diff, verifies DoD compliance, and checks for regressions. | **None** (Read-only verification). |

*Note: Roles are logical responsibilities, not mandatory separate sub-agents. A single agent may fulfill multiple roles sequentially for simple tasks.*

---

## 4. Task Classification Scheme

Every proposed task or subtask MUST be evaluated and assigned exactly one category:

### Category A: Independent (Parallel Eligible)
- **Criteria**: Complete inputs available, distinct non-overlapping file scopes, no unresolved shared contracts, no shared mutable state, and no dependency on other concurrent task outputs.
- **Execution Mode**: Concurrent dispatch in same execution wave using isolated Git worktrees (per configured `worktree.strategy`).

### Category B: Contract-Dependent (Wave-Sequenced)
- **Criteria**: Subtask requires a shared interface, data transfer object (DTO), sealed state hierarchy, or public API definition that must be locked first.
- **Execution Mode**: Parent plan / Wave 0 locks shared contract in Phase 1; subtasks execute concurrently in Wave 1 after contract status is explicitly `Locked`.

### Category C: Sequential (Strictly Coupled)
- **Criteria**: Subtask strictly requires the output, implementation, or test verification result of a prerequisite subtask, touches overlapping write paths across subtasks, or has tight structural coupling.
- **Execution Mode**: Dependency ordered (Wave N+1 waits for Wave N completion) or executed in a single sequential pipeline.

### Category D: Unsafe / Ambiguous
- **Criteria**: Task involves destructive operations, secret handling, broad build configuration changes, conflicting file ownership, or ambiguous user requirements.
- **Execution Mode**: **Blocked** until user provides explicit clarification or authorization.

---

## 5. Autonomous Strategy Selection & Coordination Cost Model

Before presenting an implementation plan for approval, the Coordinator MUST evaluate task characteristics and execute a deterministic strategy decision using this coordination cost model:

```
                  Low File Coupling / Disjoint Files    High File Complexity / Shared Files
                +------------------------------------+------------------------------------+
Independent     | GOVERNED_MULTI_SUBTASK_EXECUTION   | CONTRACT-LOCK THEN PARALLELIZE     |
Subtasks        | (Category A - Parallel Waves)      | (Category B - Sequential Contract) |
                +------------------------------------+------------------------------------+
Dependent /     | WAVE-SEQUENCED SUBTASKS            | DIRECT_SEQUENTIAL                  |
Coupled Tasks   | (Category C - Wave Dependencies)   | (Single Pipeline Execution)        |
                +------------------------------------+------------------------------------+
```

### Deterministic Decision Rules

1. **`GOVERNED_MULTI_SUBTASK_EXECUTION`**: Selected when:
   - Proposed subtasks are $\ge 2$.
   - Subtasks touch disjoint file paths across files/modules (Category A or Category B contract-locked).
   - Integration risk is low to medium.
   - Expected parallel execution time savings significantly outweigh worktree provisioning and coordinator merge overhead ($T_{\text{parallel}} + T_{\text{overhead}} < T_{\text{sequential}}$).

2. **`DIRECT_SEQUENTIAL`**: Selected when:
   - Task modifies a single file or a single bugfix + 1 test suite.
   - Subtasks touch overlapping write paths or share mutable state (Category C).
   - Task has tight structural coupling where subtask separation is artificial.
   - Worktree provisioning and coordinator merge overhead exceeds expected execution time.

3. **Negative Rules**:
   - Sequential execution MUST NOT be selected merely because direct editing is easier or to avoid CLI orchestrator invocation.
   - Parallel execution MUST NOT be selected for artificial fragmentation of single-concern tasks.

### Standardized `STRATEGY_DECISION_RECORD` Requirement
Every implementation plan MUST embed a machine-readable `STRATEGY_DECISION_RECORD` block inside `## Task Decomposition & Parallelization Strategy` per [`ai/core/templates/plan.md`](templates/plan.md). The record captures selected strategy, task classification, subtask count, file count, overlap assessment, dependency assessment, risk assessment, cost-benefit justification, and rejection reason for the alternative strategy.

---

## 6. Pre-Execution File Ownership & Workspace Isolation

### Pre-Execution File Ownership Declarations
Every subtask plan (`ai/work/<branch-slug>/subtasks/<subtask-id>/plan.md`) MUST explicitly declare:
- `Allowed Files`: Exact file paths or path-bounded globs the task is authorized to edit.
- `Forbidden Files`: Explicit list of files or globs the task MUST NOT modify.
- `Workspace Isolation Strategy`: Declared strategy (`Git worktree` or `File-scoped shared workspace`).
- `Verification Commands`: Exact test and validation commands required for task completion.

### Ownership Conflict & Path Normalization Rules
Before launching an execution wave, the validator (`scripts/validate_platform_state.py`) normalizes and compares `Allowed Files` across concurrent subtasks:
1. **Path Normalization**: Canonicalize path separators (`/`), resolve `.` and `..` segments, and lower-case comparison where applicable.
2. **Boundary-Aware Overlap Checks**: Compare paths using exact component boundaries. `app/src/feature` and `app/src/feature-other` MUST NOT be flagged as overlapping merely due to string prefix matching.
3. **Conflict Resolution**:
   - If two concurrent tasks claim the exact same file or directory without documented sequential transfer, the validator emits a conflict warning/error.
   - The Coordinator MUST either serialize the tasks into sequential waves or isolate them in separate Git worktrees.

### Workspace Isolation Protocols
- **Primary Strategy (Git Worktrees)**:
  `git worktree add <worktree-dir> -b <branch_prefix>/<branch-slug>/<subtask-id>` (with `<worktree-dir>` resolved from `worktree.strategy` in `ai/project/config.json`: `sibling` or `nested`).
  Provides true filesystem and branch isolation for concurrent writers.
- **Fallback Strategy (File-Scoped Shared Workspace)**:
  Permitted ONLY when worktrees are unsupported or unneeded (e.g. read-only tasks).
  File boundaries serve as advisory ownership limits. Overlapping writers MUST be serialized.
  When operating in shared workspace mode with `verification.build_serialization.enabled: true`, subagents MUST NOT execute serialized build or test commands concurrently; all build/test verification tasks MUST be run sequentially or deferred to Stage 11 (Verify).

---

## 7. Integrated Parallel Task Verification Invariant

Per [`ai/core/definition-of-done.md`](definition-of-done.md), an individual subtask's isolated success DOES NOT satisfy the Definition of Done.

The Coordinator MUST:
1. Collect and merge all subtask diffs into the target branch working tree.
2. Run mechanical diff hygiene checks (`git diff --name-only`) to confirm no baseline or unauthorized files were modified.
3. Run the configured post-integration verification commands (`resolve_verification_commands(config)`) on the combined codebase.
4. Run `python3 -B scripts/validate_platform_state.py` to ensure all platform state contracts are satisfied.
5. Generate the master session handoff and report the final DoD status line.

---

## 8. Centralized Build Scheduler & Platform Supervision

### Option B Serialization Guarantee
> **"Exactly one orchestrator-managed build/test execution at a time across all repository worktrees, branch workspaces, and orchestrator processes sharing the same Git common directory, on platforms where the required process-supervision capability is successfully verified (when `verification.build_serialization.enabled` is true). External build executions (such as IDE builds or manual terminal runs bypassing the gateway) remain outside this serialization guarantee."**

### Authoritative 3-Rank Lock Hierarchy
1. **Rank 1**: Worktree Scheduler State Lock (`.scheduler_state.lock` - worktree scoped).
2. **Rank 2**: Repository Build Execution Lock (`<git-common-dir>/<lock_name>_execution.lock` - repository scoped).
3. **Rank 3**: Repository Queue Coordination Lock (`<git-common-dir>/<lock_name>_queue.lock` - repository scoped).

### Platform Supervision Gating & Fail-Closed Behavior
- **Linux, Windows, macOS & Generic POSIX**: **UNSUPPORTED / FAIL-CLOSED** for unprivileged cgroup supervision when strict containment is requested without delegated cgroup v2 or Job Object support. Orchestrator-managed serialized build supervision fails closed BEFORE launching the build tool with `ERR_BUILD_SUPERVISION_UNSUPPORTED` / `ERR_GRADLE_SUPERVISION_UNSUPPORTED` (`ERR_CGROUP_V2_CONTAINMENT_UNSUPPORTED`) unless an OS containment boundary is verified.
- **External Build Executions**: External build/test runs (such as IDE builds or manual terminal runs bypassing the gateway) remain explicitly outside the orchestrator's serialization scope.

---

## 9. Consolidated Approval Authenticity & Dispatch Enforcement (Schema v2.1.0)
- **Mandatory Pre-Signing Plan Review Gate**: `sign_manifest_with_user_confirmation()` invokes `validate_plan_review(work_dir, repo_root, require_ready=True)`. Missing, malformed, stale, unresolved-comment, or non-`READY_FOR_APPROVAL` reviews fail closed before signing. Reviewers may use `python3 -B scripts/review_plan.py ui` for host-independent interactive review; `READY_FOR_APPROVAL` never grants execution authority.
- **Cryptographic Approval Authenticity**: Subtasks cannot be dispatched for implementation without an explicitly approved and cryptographically signed manifest (`.approval_manifest.json`, Schema `2.1.0`). Implementation agents running under autonomous code execution cannot forge or manufacture approval.
- **Interactive Human Boundary & Credential Entry**:
  - `scripts/approve_plan.py` requires an interactive human developer terminal session (`sys.stdin.isatty()`).
  - The approval key is a random 256-bit repository key stored at `.git/approval.key`; it is never accepted through CLI arguments or environment variables.
  - Key creation and validation enforce exact `0600` permissions, current-user ownership, regular-file type, and no-follow semantics from the opened descriptor.
- **Dynamic Plan-Bound Confirmation Challenge**:
  - Requires exactly one dynamic confirmation: `APPROVE <context_hash8>`, where `<context_hash8>` is the 8-character prefix of the complete canonical approval-context SHA-256 hash. Static confirmation phrases are rejected fail-closed.
- **Canonical Binding (Governance, Parent Plan, Subtask Manifests)**:
  - The HMAC-SHA256 signature authenticates a canonical UTF-8 JSON payload covering `schema_version: "2.1.0"`, `approval_id`, `authorization_method`, `key_id`, `repository_identity`, `branch_slug`, `coordinator_head`, `run_id`, `max_workers`, `parent_plan_hash`, `subtask_manifests`, `iad_document_hash`, `governance_sources_hash`, `approved_utc`, `expires_utc`, and `nonce`.
- **Approval Expiration and TTL Enforcement**:
  - Manifests require explicit timezone-aware UTC timestamps (`approved_utc`, `expires_utc`).
  - Strict TTL window: Minimum TTL is 60 seconds; maximum TTL is 7 days.
  - Clock skew protection: Manifests with `approved_utc` exceeding current time by more than 300 seconds are rejected (`ERR_APPROVAL_MANIFEST_FUTURE`). Approvals not yet valid or expired (`now >= expires_utc`) fail closed.
- **Nonce Authentication Semantics**:
  - A pseudo-random `nonce` is included in the canonical payload and authenticated by the HMAC signature.
  - Before scheduling (`scripts/run_orchestrated_plan.py` and `scripts/schedule_task_dag.py --schedule`), `claim_approval_manifest()` validates the manifest, requires `manifest.run_id == scheduler.run_id` (`ERR_APPROVAL_RUN_ID_MISMATCH`), and atomically persists a single `state["approval_claim"]` record (`approval_id`, `approval_context_hash`, `key_id`, `nonce`, `run_id`, `claimed_utc`) in the active scheduler state file (`.scheduler_state.json` or run-scoped `scheduler_run_<run_id>.json`) under the scheduler lock.
  - Within that state file, reusing the claim with identical fields for the same run is idempotent, while any conflicting claim fails closed with `ERR_APPROVAL_REPLAY_REJECTED`. This is a per-state-file claim lock, **not** a global historical nonce revocation registry across separate run-scoped state files.
- **Dependency Readiness vs. Authorization**: Dependency readiness (`READY`) is strictly distinct from implementation authorization (`AUTHORIZED`). A task meeting dependency conditions remains blocked from dispatch unless covered by a valid, explicitly user-approved manifest.
- **Invalidation**: Modifying plan files, subtask metadata (allowed files, dependencies), or underlying governance files post-approval invalidates the cryptographic signature (`ERR_APPROVAL_MANIFEST_INVALIDATED`), requiring renewed interactive human approval.
- **Atomic File Writing & Restrictive Permissions**: Manifests are written atomically via temporary files with restrictive `0600` POSIX permissions, preventing half-written states and world-readable exposure.
