# Project Integration Directory Template

Copy the contents of `templates/project/` into `<your-repo>/ai/project/` and customize each file for your repository.

## Required Configuration & Documentation
- [`config.json`](config.json): Machine-readable contract consumed by the Universal Core. Replace placeholder commands and paths before running orchestration.
- [`overview.md`](overview.md): Project summary, module/package inventory, and tech stack facts.
- [`architecture.md`](architecture.md): High-level architecture, boundaries, and runtime entry points.
- [`conventions.md`](conventions.md): Production vs. non-production paths, naming conventions, and coding/testing rules.
- [`build-and-test.md`](build-and-test.md): Canonical build, test, and verification commands.
- [`test-blockers.md`](test-blockers.md): Single canonical registry of known test blockers and environment issues.

## Optional Documentation
- [`glossary.md`](glossary.md): Domain terminology and project abbreviations.
- [`testing-guide.md`](testing-guide.md): Reusable mocking, fixture, or test-isolation patterns (wire via `documentation.testing_guide_path` in `config.json`).
- [`decisions/`](decisions/README.md): Architecture Decision Records (`0001-<slug>.md`).
