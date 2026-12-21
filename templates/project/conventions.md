# Code & Testing Conventions

## Production vs. Non-Production Paths

Keep these rules synchronized with `paths` in [`config.json`](config.json).

### Production Paths
- **Source Code**: `<e.g., src/>`
- **Build & Dependency Config**: `<e.g., pyproject.toml, package.json, Cargo.toml>`
- **CI Workflows**: `<e.g., .github/workflows/>`

### Non-Production Paths
- **Automated Tests**: `<e.g., tests/>`
- **Framework & Docs**: `ai/`, `docs/`

### Generated or Machine-Local Paths
- **Build & Cache**: `<e.g., build/, dist/, .venv/, node_modules/>` (configured in `cleanup.ignored_build_paths`)

## Coding Standards
- `<Formatting, linting, typing, and error-handling conventions>`
- `<Backward-compatibility or legacy-code rules>`
- `<Language-specific doc-comment style, e.g., Google Python docstrings, KDoc, Dartdoc>`

## Commit & Documentation Conventions
*(Configure machine-readable defaults in [`config.json`](config.json) under `commit_policy` and `documentation.feature_docs_dir`.)*
- **Commit Format**: `<e.g., conventional (type(scope): summary)>`
- **Ticket ID Pattern**: `<e.g., ^[A-Z]+-\d+$ or null>`
- **Feature Docs Location**: `<default: docs/>`

## Testing Standards
- `<Required test structure, e.g. Arrange-Act-Assert>`
- `<Mocking, fixture, and isolation policies>`
- `<Minimum behavioral coverage expectations>`
