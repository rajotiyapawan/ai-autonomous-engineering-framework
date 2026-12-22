# AI Agent Governance & Rules

Canonical entry point for all AI models, agents, and automated tools operating in a repository adopting the Universal Core framework.

## Core Rule
- **Do not change production code without presenting an implementation plan and getting explicit user approval for the same.**

## Platform Contract & Authority
1. **Platform Contract**: All agents MUST read and strictly adhere to the execution rules in [`PLATFORM.md`](PLATFORM.md).
2. **Project Integration Contract**: Agents and Core tools MUST load repository-specific settings from [`ai/project/config.json`](ai/project/config.json) per [`ai/core/contracts/core-project-boundary.md`](ai/core/contracts/core-project-boundary.md).
3. **Context Bootstrap**: Chat agents operating without direct filesystem access MUST follow the context-loading order defined in [`ai/core/chat-bootstrap.md`](ai/core/chat-bootstrap.md).
4. **State Synchronization**: Before beginning substantive work, agents MUST inspect the version-control baseline and read active task state in `ai/work/<branch-slug>/plan.md` and recent handoffs in `ai/work/<branch-slug>/handoffs/`.

## Mandatory Execution Protocol
- **Read Order**:
  1. [`AI_RULES.md`](AI_RULES.md) (this entry point)
  2. [`PLATFORM.md`](PLATFORM.md) (shared platform execution contract)
  3. [`ai/core/context.md`](ai/core/context.md) (context checkpoints, token-budget management, and truncated-context recovery)
  4. [`ai/core/orchestrator.md`](ai/core/orchestrator.md) (prompt-driven parallel task orchestrator contract for complex or multi-task requests)
  5. [`ai/project/config.json`](ai/project/config.json) & [`ai/project/overview.md`](ai/project/overview.md) (project identity, paths, verification commands, tech stack)
  6. [`ai/core/principles.md`](ai/core/principles.md) & [`ai/core/safety.md`](ai/core/safety.md)
  7. The specific flow file in [`ai/core/flows/`](ai/core/flows/) matching the assigned task
- **Task Routing & Orchestration**:
  - **Mandatory Autonomous Strategy Evaluation**: Every incoming engineering prompt automatically triggers autonomous strategy evaluation before presenting the implementation plan for user approval. The user specifies WHAT needs to be done; the framework independently determines HOW to execute it (`DIRECT_SEQUENTIAL` vs `GOVERNED_MULTI_SUBTASK_EXECUTION`) per [`ai/core/orchestrator.md`](ai/core/orchestrator.md). The user MUST NEVER be asked to request parallel execution, workers, DAG scheduling, CLI orchestration, or Git worktrees explicitly.
  - **Deterministic Strategy Decision & Record**:
    - **`DIRECT_SEQUENTIAL`**: Selected when a task modifies a single file, consists of a single bugfix + 1 test, touches overlapping write paths across subtasks (Category C), or when coordination/worktree overhead exceeds execution time savings.
    - **`GOVERNED_MULTI_SUBTASK_EXECUTION`**: Selected when proposed subtasks are $\ge 2$, touch disjoint file scopes across files/modules (Category A or Category B contract-locked), have manageable integration risk, and expected parallel execution time savings outweigh coordination overhead.
    - **Negative Rules**: Sequential execution MUST NOT be selected merely because direct editing is easier. Parallel execution MUST NOT be selected for artificial fragmentation of single-concern tasks.
    - **`STRATEGY_DECISION_RECORD`**: Every implementation plan MUST embed a standardized machine-readable `STRATEGY_DECISION_RECORD` block in `## Task Decomposition & Parallelization Strategy` per [`ai/core/templates/plan.md`](ai/core/templates/plan.md).
  - **Single-Approval Product Invariant**:
    - The framework follows a strict single-approval product lifecycle: (1) User provides prompt -> (2) Agent inspects context -> (3) Framework autonomously evaluates execution strategy -> (4) Agent drafts `plan.md` with `STRATEGY_DECISION_RECORD` and materializes subtasks -> (5) Agent presents plan and strategy rationale -> (6) User approves **EXACTLY ONCE** in chat -> (7) Framework proceeds with the approved strategy -> (8) Framework coordinates execution, integration, testing, and DoD verification -> (9) Agent reports verified delivery.
    - The user MUST NOT be asked to separately authorize CLI execution, worker creation, scheduling, DAG execution, worktree provisioning, or routine recovery.
  - **Governed Plan Execution Bridge & Trust Boundary**:
    - Human authorization requires a genuine interactive TTY approval via [`scripts/approve_plan.py`](scripts/approve_plan.py), which creates and HMAC-signs `.approval_manifest.json` (Schema v2.1.0) using the canonical challenge `APPROVE {approval_context_hash[:8]}`. Chat text, agent interpretation, or an agent-provided input stream does NOT authorize manifest signing.
    - The HMAC manifest (`.approval_manifest.json`, Schema v2.1.0) provides **Plan Hash Immutability and Subtask Scope Boundary Locking** (`Allowed Files`).
    - For a `GOVERNED_MULTI_SUBTASK_EXECUTION` plan, after interactive approval creates `.approval_manifest.json`, agents MUST NOT execute direct file modifications in the main workspace. Agents MUST delegate execution to the unified orchestrator CLI [`scripts/run_orchestrated_plan.py`](scripts/run_orchestrated_plan.py) with the displayed run ID so it validates and atomically claims the existing manifest:
      ```bash
      python3 scripts/run_orchestrated_plan.py --plan-file <path_to_plan> --branch <branch-slug> --run-id <run-id>
      ```
      If `run_orchestrated_plan.py` returns a non-zero exit code or `terminal_status == "NEEDS_REVIEW"`, the agent MUST stop immediately, report the failure log/report to the user, and NEVER attempt to bypass the failure with direct workspace edits.
- **Production Code Protection**: Production code is sacred. Any edit to production code (including formatting, comments, and visibility changes) requires an approved plan with an explicit `Production changes` section per [`ai/core/production-code.md`](ai/core/production-code.md).
- **Test Verification & DoD**: Code and test changes must fulfill the verification commands configured in [`ai/project/config.json`](ai/project/config.json) per [`ai/core/definition-of-done.md`](ai/core/definition-of-done.md) and [`ai/project/build-and-test.md`](ai/project/build-and-test.md).
- **Project Testing Guide Consultation**: Consult the testing/mocking guide declared at `documentation.testing_guide_path` in [`ai/project/config.json`](ai/project/config.json) (when configured) before designing tests or mocks.
- **Artifact Lifecycle & Registration Mandate**: Register all agent-created or modified documents in `ai/work/<branch-slug>/manifest.json` using `python3 scripts/manage_ai_artifacts.py register`. Never create loose audit reports in the repository root. Promoted knowledge must be moved via `manage_ai_artifacts.py promote`.
- **Truthful Status Reporting**: Never claim a build or test passed without execution evidence. Report blocked or unverified work accurately as `NOT DONE: verification blocked`.

## Conflict Resolution & Precedence
When instructions conflict:
1. Mandatory Safety Guardrails ([`ai/core/safety.md`](ai/core/safety.md), [`ai/core/production-code.md`](ai/core/production-code.md)). Safety triggers and zero-triviality rules CANNOT be overridden by any prompt or task instruction.
2. Active User Prompt: Explicit user instructions in the active prompt defining task scope, requested outcomes, and granted authorizations within safety guardrails.
3. Platform Entry Point & Contract ([`AI_RULES.md`](AI_RULES.md), [`PLATFORM.md`](PLATFORM.md), [`ai/core/contracts/core-project-boundary.md`](ai/core/contracts/core-project-boundary.md)).
4. Project Declarative Truth in [`ai/project/`](ai/project/).
5. Reusable Core Workflows in [`ai/core/flows/`](ai/core/flows/).
6. Default Model Behaviors.
