# Sample Python Service Architecture

- **Production Code (`src/`)**: Stateless pure functions with zero external dependencies.
- **Test Code (`tests/`)**: Standard-library `unittest.TestCase` modules exercising behavior and edge cases.
- **Boundary**: Production changes in `src/` or `pyproject.toml` require an approved `Production changes` table in the active plan.
