# Investigate Flow

## When to use
Use when researching codebase architecture, performance issues, or root-causing complex defects.

## Inputs needed
- Investigation topic, bug report, or research question.
- `ai/core/debugging.md` for evidence collection and triage principles.
- `ai/project/architecture.md` and `ai/project/overview.md`.

## Execution Mode & Reporting Rules (Canonical Contract)
When conducting investigations, agents must select exactly one primary execution mode based on the actual execution path:
1. **`DIRECT_CONVERSATIONAL_INSPECTION`**: Used when the research is conducted directly through conversational tool inspection without entering scheduler-backed orchestration or selecting an orchestrated fallback.
2. **`SYNCHRONOUS_FALLBACK`**: Used when an orchestrated workflow explicitly chooses synchronous execution because scheduler or host execution capability was unavailable or unsuitable.
3. **`PARALLEL` / `BATCHED_INVOCATION`**: Reserved strictly for genuine scheduler-backed execution backed by persisted event records (`.scheduler_events.jsonl`).

**Strict Constraints for Conversational & Fallback Investigations**:
- Never fabricate task IDs, attempt IDs, dispatch IDs, event IDs, or scheduler ledger metrics.
- Report missing scheduler evidence as `UNAVAILABLE` and verification gates as `NOT_APPLICABLE`.
- Prohibit conversational and fallback reports from claiming `PASS_OPERATIONAL_WORKFLOW`; assign `PASS_SAFE_FALLBACK` or `CONDITIONALLY_PASS` upon verifying read-only scope adherence and developer state preservation.
- Preserve useful qualitative investigation findings and agent-reported evidence.

## Steps
1. Read-only. Make no changes. Deliver suggested changes as a proposed plan.
2. **Investigation Execution & Mode Selection**: Determine whether the investigation uses `DIRECT_CONVERSATIONAL_INSPECTION` or `SYNCHRONOUS_FALLBACK`.
3. Inspect codebase files, architecture, and documentation.
4. Collect evidence and log data following evidence principles in `ai/core/debugging.md`.
5. Trace data flow and execution paths relevant to the topic.
6. Formulate findings, ranked hypotheses, or proposed solutions in accordance with the canonical execution-report contract.

## Flow Documentation, HLD/LLD & Mermaid Criteria
When documenting a flow, include all 8 sections:
1. **Entry Points** (UI, API, CLI, event, scheduler trigger)
2. **Parameters / Inputs** (types, defaults, validation)
3. **Processing Steps** (ordered transformations)
4. **Decisions & Branches** (conditions, flags, fallbacks)
5. **Dependencies** (internal modules, external services, storage, config)
6. **Outputs & Side Effects** (return values, emitted events, persisted state)
7. **Exit Points** (success, partial, early return, cancellation)
8. **Failure Paths** (exceptions, error codes, retries, fail-closed behavior)

- **HLD vs. LLD Selection**: Use **HLD** for multi-module/service changes, new subsystems, trust/data boundaries, or public contracts. Use **LLD** for single-module features, complex algorithms, state machines, or detailed bugfix sequencing. Use **both** for multi-module features with non-trivial internal logic.
- **Mermaid Diagram Criteria**: Include a Mermaid diagram (`flowchart`, `sequenceDiagram`, `stateDiagram-v2`, or `classDiagram`) when a flow has ≥ 3 decision branches or cross-component hops, or introduces/changes a state machine, async lifecycle, or recovery protocol. Skip for trivial linear changes.

## Outputs
- Findings document outlining evidence, root cause analysis, recommendations, and truthful execution-report metadata.

## Done checklist
- [ ] Investigation is strictly read-only
- [ ] Analysis supported by specific code references and evidence per `ai/core/debugging.md`
- [ ] Unverified assumptions clearly marked
- [ ] Actionable next steps provided
- [ ] Execution mode and evidence provenance truthfully reported per canonical execution-report contract
