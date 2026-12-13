# Feature Flow

## When to use
Use when implementing new functional requirements or capabilities.

## Inputs needed
- Feature specification or user prompt.
- `ai/project/architecture.md` for architectural patterns.
- `ai/project/conventions.md` for code style rules.

## Steps
1. Create specification in `ai/work/<branch-slug>/` using `ai/core/templates/spec.md` if complex.
2. Draft implementation plan in `ai/work/<branch-slug>/plan.md` using `ai/core/templates/plan.md`, listing all production modifications in the `Production changes` section (`ai/core/production-code.md`).
3. Present the plan and get approval (`ai/core/plan-approval.md`).
4. Execute approved plan: For multi-subtask plans requiring orchestration, delegate execution to the unified orchestrator CLI (`python3 scripts/run_orchestrated_plan.py --plan-file <path> --branch <slug>`). For simple single-task feature implementations, apply approved changes sequentially.
5. Verify implementation using commands in `ai/project/build-and-test.md`.

## Outputs
- Implemented feature code.
- Associated unit or integration tests.
- Updated plan and handoff notes in `ai/work/<branch-slug>/`.

## Done checklist
- [ ] Feature requirements fully satisfied
- [ ] Code complies with `ai/project/conventions.md`
- [ ] All changes were covered by an approved plan
- [ ] Production files changed are exactly the approved ones (checked with a diff)
- [ ] Tests added and passing per `ai/project/build-and-test.md`
- [ ] Meets ai/core/definition-of-done.md.
