# Sample Python Service (Integration Example)

A minimal Python 3 standard-library project demonstrating how an existing Python repository integrates with the **AI Autonomous Engineering Framework**.

## Layout

- `src/calculator.py` — Production code (`paths.production_paths: ["src/"]`)
- `tests/test_calculator.py` — `unittest` suite (`paths.test_paths: ["tests/"]`)
- `pyproject.toml` — Production config (`paths.production_config_files`)
- `ai/project/` — Project Integration configuration (`config.json`) and declarative docs

## Adoption Commands

From a copy of this repository (initialized with `git init -b main`):

```bash
python3 -B /path/to/ai-autonomous-engineering-framework/scripts/bootstrap_project.py --target-repo .
python3 -B scripts/project_contract.py --repo-root . --verify-docs --json
python3 -B scripts/validate_platform_state.py --repo-root .
python3 -B -m unittest discover -s tests -p "test_*.py" -v
```
