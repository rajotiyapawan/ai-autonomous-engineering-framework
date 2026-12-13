# Conventions

## Coding Standards
- **Python Standard Library Only**: All runtime and validation scripts in `scripts/` MUST rely strictly on Python 3 standard library modules.
- **Fail-Closed Contract Validation**: Missing configuration files, malformed JSON, schema violations, unsafe relative paths (`..` or absolute paths), or empty verification commands MUST fail closed with explicit `ERR_*` codes.
- **No Shell Interpolation**: Verification commands MUST be configured and executed as explicit argv token arrays.
- **Non-Destructive Git**: Never run `git reset --hard`, `git clean -fd`, or automatic branch deletion.

## Testing Standards
- Use `unittest` with `tempfile.TemporaryDirectory` for filesystem isolation.
- Never write `__pycache__` or `.pyc` files into inspected repositories during read-only checks (`python3 -B`).
