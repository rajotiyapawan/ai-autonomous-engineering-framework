# Build and Test Guide

## Contract Validation

Validate `ai/project/config.json` and check that all required documentation exists:

```bash
python3 -B scripts/project_contract.py --repo-root . --verify-docs
```

## Test Execution

Run the contract and framework unit-test suite:

```bash
python3 -B -m unittest discover -s tests -p "test_*.py"
```
