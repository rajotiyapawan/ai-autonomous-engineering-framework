# Review Flow

## When to use
Use when performing read-only code reviews or auditing pull requests.

## Inputs needed
- Target diff, branch name, or list of files to review.
- `ai/project/conventions.md` for coding standards.
- `ai/project/architecture.md` for structural guidelines.

## Steps
1. Read-only. Make no changes. Deliver suggested changes as a proposed plan.
2. Examine code for correctness, security, performance, and maintainability.
3. Check compliance with `ai/project/conventions.md`.
4. Categorize findings by severity (Critical, Major, Minor, Suggestion).

## Outputs
- Review report grouped by severity level with actionable feedback and proposed plan for fixes.

## Done checklist
- [ ] Review is strictly read-only
- [ ] Findings clearly cite file paths and line numbers
- [ ] Critical safety or correctness issues highlighted
- [ ] Compliance checked against `ai/project/conventions.md`
