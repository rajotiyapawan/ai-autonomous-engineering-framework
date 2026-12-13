# Project Overview

`ai-autonomous-engineering-framework` is a standalone, project-agnostic autonomous AI engineering orchestration framework implementing a two-layer architecture:

1. **Universal Core** (`ai/core/`, `scripts/`): Reusable task planning, HMAC-signed approval manifests, DAG scheduling, worktree isolation, coordinator integration, and verification engines.
2. **Project Integration** (`ai/project/`): Machine-readable (`config.json`) and human/agent-readable declarative project metadata.

## Tech Stack Facts

- **Runtime & Scripting**: Python 3.9+ standard library only (zero external `pip` dependencies).
- **Schema Specification**: JSON Schema Draft-07 (`ai/core/schemas/*.schema.json`).
- **Testing**: `unittest` (`python3 -B -m unittest discover -s tests -p "test_*.py"`).
- **VCS**: Git with non-destructive worktree isolation and `--no-ff` coordinator integration.
