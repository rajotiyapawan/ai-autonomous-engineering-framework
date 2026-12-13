# Contributing to AI Autonomous Engineering Framework

Thank you for contributing to the Universal Core, JSON schemas, generic project templates, and documentation.

## Core Design Principles

1. **Universal Core Neutrality**: Keep [`ai/core/`](ai/core/), [`scripts/`](scripts/), [`templates/`](templates/), [`docs/`](docs/), and [`tests/`](tests/) strictly project-agnostic. Never hardcode repository names, internal URLs, personal filesystem paths, private credentials, or mandatory language/build-tool assumptions.
2. **Python 3 Standard Library Only**: All runtime and test modules under `scripts/` and `tests/` MUST run on Python 3.9+ using only the Python standard library (zero external `pip` dependencies).
3. **Fail-Closed Safety Invariants**: Never weaken approval checks, baseline dirty-tree protections, allowed/forbidden path enforcement, non-destructive Git rules, or fail-closed verification errors (`ERR_*`).
4. **No Shell String Interpolation**: Subprocess commands executed by verification or custom validation adapters must remain explicit `argv` lists executed without `shell=True`.

## Local Development & Verification

Run all checks below before submitting a pull request:

```bash
# 1. Bytecode compile check
python3 -B -m py_compile scripts/*.py tests/*.py

# 2. Validate repository integration contract and required docs
python3 -B scripts/project_contract.py --repo-root . --verify-docs --json

# 3. Run platform state validator
python3 -B scripts/validate_platform_state.py --repo-root .

# 4. Run full unit & E2E integration test suite
python3 -B -m unittest discover -s tests -p "test_*.py" -v
```

### Platform-Specific Tests

- **macOS / Linux / Windows host skips**: `TestLinuxCgroupV2Containment.test_linux_cgroup_kernel_backed_integration` skips on macOS and Windows; the 5 Windows Job Object tests in `TestWindowsJobObjectContainment` skip on Linux and macOS when the host OS lacks that kernel facility.
- **GitHub Actions CI Matrix**: `.github/workflows/ci.yml` executes the complete suite across `ubuntu-24.04` (Python 3.9), `ubuntu-latest` (Python 3.10, 3.12), `macos-latest` (Python 3.10, 3.12), and `windows-latest` (Python 3.10, 3.12), enforcing that Linux cgroup v2 tests run unskipped on Ubuntu and all 5 `TestWindowsJobObjectContainment` tests run unskipped on Windows.

## Pull Request Checklist

- [ ] No third-party Python dependencies added to `scripts/` or `tests/`.
- [ ] All Universal Core changes remain generic and driven by [`ai/project/config.json`](ai/project/config.json).
- [ ] New source files under `scripts/`, `tests/`, and `examples/` include `SPDX-License-Identifier: Apache-2.0` and copyright headers per [`LICENSE`](LICENSE).
- [ ] Documentation and schemas updated when contracts or CLI behavior change.
- [ ] New or modified behavior includes unit or end-to-end `unittest` coverage.
- [ ] All checks above pass cleanly without introducing `__pycache__` or `.artifacts/` clutter.
