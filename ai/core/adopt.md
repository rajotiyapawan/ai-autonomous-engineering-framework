# Adoption Guide

Instructions for adopting this AI framework in a new or existing repository.

## Step 1: Bootstrap Universal Core & Project Templates
Run the non-destructive bootstrap command from your target repository root:

```bash
python3 -B /path/to/ai-autonomous-engineering-framework/scripts/bootstrap_project.py --target-repo .
```

This copies `AI_RULES.md`, `PLATFORM.md`, `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `ai/core/`, `ai/work/README.md`, `ai/work/.gitignore`, `scripts/`, and starter `templates/project/` files into `ai/project/` **without overwriting any pre-existing repository files**.

## Step 2: Configure Project Integration
Configure [`ai/project/config.json`](../project/config.json) per [`docs/platform/quick-start.md`](../../docs/platform/quick-start.md) and [`docs/platform/project-adoption-guide.md`](../../docs/platform/project-adoption-guide.md). To upgrade Universal Core files later without altering `ai/project/` or `ai/work/`, re-run with `--upgrade`.

## Step 3: Populate Declarative Project Docs
Instruct an automated agent to inspect the codebase and populate the files under `ai/project/`:
- **Facts Only**: Verify every claim against code or build files. Tag unconfirmed items as "(unverified)".
- **Do Not Invent Policy**: Describe existing patterns as observed. Where multiple patterns exist, document both.
- **Open Decisions**: Place unresolved choices in an "Open decisions" section for human review.
- **Link Existing Docs**: Link to existing documentation by path instead of copying content.
- **Commands**: Mark every command "(not run)" unless verified.

### Required Files
- `ai/project/config.json`: Machine-readable contract validated by `python3 -B scripts/project_contract.py --repo-root . --verify-docs`.
- `ai/project/overview.md`: Project purpose, component inventory, tech stack facts, documentation map.
- `ai/project/architecture.md`: Architectural patterns, package layout, entry points, dependency boundaries.
- `ai/project/conventions.md`: Code style, naming, language policy, and testing standards (defer path classification to `ai/project/config.json`).
- `ai/project/build-and-test.md`: Build/test commands matching `verification.post_integration_commands` in `config.json`, CI config, blockers link.
- `ai/project/test-blockers.md`: Known test blockers and environment issues table.
- `ai/project/decisions/README.md`: Index of Architectural Decision Records (ADRs).
