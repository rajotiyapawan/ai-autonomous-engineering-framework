# Sample Python Service Build and Verification

- **Full Verification Suite** (configured in `ai/project/config.json`):
  ```bash
  python3 -B -m unittest discover -s tests -p "test_*.py"
  ```
- **Targeted Single-Module Test**:
  ```bash
  python3 -B -m unittest tests.test_calculator
  ```
