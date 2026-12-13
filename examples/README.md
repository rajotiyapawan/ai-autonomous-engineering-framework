# Framework Integration Examples

This directory contains self-contained, project-neutral reference integrations showing how existing repositories adopt the **AI Autonomous Engineering Framework** via [`scripts/bootstrap_project.py`](../scripts/bootstrap_project.py).

## Available Examples

| Example | Build System & Tests | Key Contract Features Demonstrated |
| :--- | :--- | :--- |
| [`examples/python-service/`](python-service/) | Python 3 stdlib (`unittest`) | Pre-populated `ai/project/` contract, real unit test verification command, `sibling` worktree isolation, custom `__pycache__/` cleanup allowlist |
| [`examples/android-gradle/`](android-gradle/) | Gradle Kotlin DSL (`./gradlew`, JUnit4 + MockK) | Multi-language (`kotlin`) paths, `build_serialization` (`gradle_build_lock`), `testing_guide_path`, `static_mock_cleanup` & `compilation_error_detection` adapters |

## Try Any Example in a Standalone Sample Repository

```bash
# 1. Copy the example into a standalone temporary repository
SAMPLE_DIR="$(mktemp -d)"
cp -R examples/python-service/. "$SAMPLE_DIR/"
git -C "$SAMPLE_DIR" init -b main
git -C "$SAMPLE_DIR" add -A
git -C "$SAMPLE_DIR" commit -m "Initial baseline commit"

# 2. Bootstrap the Universal Core non-destructively (never overwrites existing project files)
python3 -B scripts/bootstrap_project.py --target-repo "$SAMPLE_DIR"

# 3. Validate contract, docs, and platform state
python3 -B "$SAMPLE_DIR/scripts/project_contract.py" --repo-root "$SAMPLE_DIR" --verify-docs --json
python3 -B "$SAMPLE_DIR/scripts/validate_platform_state.py" --repo-root "$SAMPLE_DIR"

# 4. Run the configured verification command directly
python3 -B -m unittest discover -s "$SAMPLE_DIR/tests" -t "$SAMPLE_DIR" -p "test_*.py" -v
```

Automated tests covering bootstrap, non-destructive preservation, standalone execution, and `--upgrade` survival live in [`tests/test_bootstrap_and_examples.py`](../tests/test_bootstrap_and_examples.py).
