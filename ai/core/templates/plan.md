# Implementation Plan - [Task Title]

## Goal
- High-level task objective.

## Requirements & Constraints
- [REQ-001] Description of requirement or constraint.
  - [REQ-001-AC-001] Acceptance criterion 1.
*(Note: All trackable requirements and constraints must be explicitly tagged with REQ-NNN and REQ-NNN-AC-NNN identifiers for traceability validation and untagged requirement detection.)*

## Out of Scope
- Explicitly excluded items.

## Baseline (pre-existing changes)
- [Recorded version-control status at start of task, or "None"]

## Proposed Changes
| file or area | what changes | why |
| :--- | :--- | :--- |
| `path/to/file` | Description of change | Reason for change |

### Subtask st-01 ([Subtask Title])
- Goal: High-level goal of subtask st-01
- Category: Category A (Independent)
- Depends On: None
- Allowed Files: src/module/file1.ext
- Forbidden Files: None
- Workspace Isolation Strategy: Git worktree
- Verification Commands: <project test command for st-01>

## Task Decomposition & Parallelization Strategy
*(Mandatory autonomous strategy evaluation section per `PLATFORM.md` and `ai/core/orchestrator.md`).*

#### STRATEGY_DECISION_RECORD
- **Selected Execution Strategy**: `DIRECT_SEQUENTIAL` | `GOVERNED_MULTI_SUBTASK_EXECUTION`
- **Task Classification**: `Category A (Independent)` | `Category B (Contract-Dependent)` | `Category C (Sequential)` | `Category D (Unsafe/Ambiguous)`
- **Proposed Subtask Count**: 1
- **Affected File Count**: 1
- **File Overlap Assessment**: `Disjoint` | `Shared/Overlapping`
- **Dependency Assessment**: `Independent (None)` | `Wave-Sequenced (DAG)` | `Strictly Coupled`
- **Risk Assessment**: `Low` | `Medium` | `High`
- **Expected Execution Benefit**: `Optimal single-task execution` | `Parallel wall-time savings (T_par < T_seq)`
- **Selection Reason**: [Exact technical rationale for selected strategy]
- **Alternative Rejection Reason**: [Exact technical reason why alternative strategy was rejected]

### Subtask Breakdown & Execution Waves
| Subtask ID | Category | Target Scope / Files | Depends On | Isolation Strategy | Rationale & Independence Evidence |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `st-01` | Category A (Independent) | `src/module/file1.ext` | None | Git worktree (configured strategy) | Disjoint file scope; parallel eligible in Wave 1. |

- **Strategy Comparison**: [Sequential vs Parallel vs Hybrid evaluation and justification]
- **Cost-Benefit Rationale**: [Parametric wall-time comparison: T_seq vs T_par]

## Production Changes
*Plan approval does not authorize production changes unless this section is approved (`ai/core/production-code.md`). Vague entries (e.g., "update scheduler" or "modify orchestration") are forbidden.*

| file path | module / class / function / symbol | new or existing | operation (add/modify/remove) | change & reason | why not avoidable | behavior impact |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `path/to/prod` | `Module#func` | existing | modify | Exact edit and reason | Why required | Impact on runtime behavior |

## Downstream Impact
*(Required before production fixes or behavior changes per `ai/core/flows/bugfix.md`)*

| area | affected items | verification |
| :--- | :--- | :--- |
| Callers & Consumers | `<call sites / CLI / UI / API>` | `<test or check>` |
| Contracts & Schemas | `<DTOs / schemas / public APIs>` | `<test or check>` |
| Shared State & Side Effects | `<caches / locks / ledgers / migrations>` | `<test or check>` |

## Documentation Impact
*(Required when a feature introduces or materially changes a documented flow per `ai/core/flows/feature.md`; otherwise record `N/A`)*

| doc path (under `documentation.feature_docs_dir`) | type (HLD / LLD / Both / N/A) | Mermaid needed? | summary |
| :--- | :--- | :--- | :--- |
| `docs/<feature>.md` or `N/A` | `N/A` | No | Reason |

## Found, Not Changed
- [List any discovered production bugs or smells left untouched]

## Ask-First Items
- [List any safety triggers from `ai/core/safety.md` as separate lines, or "None"]

## Testing Plan & Proof-of-Failure Log
*(Mandatory for test-creation and bugfix workflows per `ai/core/flows/test.md`)*

- **Module / Component Scope**: `<component_or_package>`
- **Execution Command**: `<configured post_integration_commands from ai/project/config.json>`
- **Tests to Add / Verify**:
  - `test_example_behavior` — [One-line behavior & why]

### Proof-of-Failure Evidence Log
| Test Case | Command | Initial Failure Output / Stack Trace | Behavioral Cause | Post-Fix Result & Report Path |
| :--- | :--- | :--- | :--- | :--- |
| `test_example_behavior` | `<targeted test command>` | `AssertionError: expected X but was Y` | Behavioral defect in SUT | PASS (`<test report or stdout summary>`) |

*Note: Compilation, environment, or test-discovery failures DO NOT count as proof of behavioral failure.*

## Risks & Open Questions
- Technical risks:
- Open questions:

## Phased Execution Plan

### Phase 1: [Phase Name]
- **Changes**: [List changes and reasons]
- **Verification**: [How to verify]
- **Rollback**: [How to revert if needed]
- **Status**: Pending | Approved | In progress | Done
- **Approval**: [Approved by who, when]

## Approval Log
*(Human authorization requires interactive TTY approval via `scripts/approve_plan.py` using `APPROVE {approval_context_hash[:8]}` to create and sign `.approval_manifest.json`; `scripts/run_orchestrated_plan.py` validates and atomically claims that manifest using `--run-id`. Chat text or agent-provided input does not authorize manifest signing.)*
- [Date/Time] - Plan presented to [User]. Status: Pending Approval.
