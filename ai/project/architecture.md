# Architecture

This repository follows the Universal Core <-> Project Integration two-layer contract specified in [`ai/core/contracts/core-project-boundary.md`](../core/contracts/core-project-boundary.md).

## Layer Boundaries
- **Universal Core (`ai/core/`, `scripts/`)**: Must remain 100% repository-agnostic. No hardcoded repository names, personal filesystem paths, or stack-specific build commands.
- **Project Integration (`ai/project/`)**: Supplies declarative facts and executable verification configuration via `config.json`.
- **Templates (`templates/project/`)**: Clean, generic starter pack copied by external repositories adopting the framework.
- **Runtime State (`ai/work/`)**: Task-scoped plans, specs, manifests, and telemetry excluded from public commits.
