# Build and Test Guide

Keep commands in this document synchronized with `verification.post_integration_commands` in [`config.json`](config.json).

## Verification Scopes

| Scope | Purpose | Command | Definition of Done Rule |
| :--- | :--- | :--- | :--- |
| **Targeted Check** | Fast iteration on one file or test case | `<e.g., pytest tests/test_foo.py>` | Local iteration only; does NOT replace full verification. |
| **Post-Integration Suite** | Full regression check required after coordinator merge | `<e.g., pytest>` | **MANDATORY** before marking work `DONE`. |

## Build & Lint Commands
- **Build**: `<e.g., npm run build / cargo build>`
- **Lint / Typecheck**: `<e.g., ruff check . / npm run lint>`

## Contract Validation
```bash
python3 -B scripts/project_contract.py --repo-root . --verify-docs
```

## CI Configuration
- `<Describe CI pipeline files or state "None">`
