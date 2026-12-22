# Testing & Validation Guide

This document covers how to execute the test suite, run the platform state validator, inspect probe evidence, and understand validation semantics in **Engineering Platform v2.2.0**.

---

## 1. Unit & Integration Test Suite

The framework test suites reside under [`tests/`](../../tests/).

### 1.1 Running All Tests
To execute the complete unit and integration test suite:

```bash
python3 -B -m unittest discover -s tests -p "test_*.py"
```

### 1.2 Running Specific Test Classes
To run targeted test classes for specific subsystems:

- **Project Integration Contract & Schema:**
  ```bash
  python3 -B -m unittest tests.test_project_contract
  ```
- **Worktree Lifecycle & Integration:**
  ```bash
  python3 -B -m unittest tests.test_schedule_task_dag.TestWorktreeLifecycleAndGitSafety
  ```
- **Coordinator Integration & DEFECT-04/05:**
  ```bash
  python3 -B -m unittest tests.test_schedule_task_dag.TestCoordinatorIntegrationGate tests.test_schedule_task_dag.TestDependencyIntegrationGate
  ```
- **9-Condition Worktree Cleanup, Branch Retirement & Atomic Reporting:**
  ```bash
  python3 -B -m unittest tests.test_workspace_cleanup_and_reporting tests.test_autonomous_orchestration_engine
  ```
- **Ledger Compaction, Snapshot/Tombstone Bounds & Artifact Retention:**
  ```bash
  python3 -B -m unittest tests.test_schedule_task_dag.TestPhase3RetentionAndCompaction tests.test_manage_ai_artifacts
  ```
- **Human Approval and Replay Protection:**
  ```bash
  python3 -B -m unittest tests.test_human_approval tests.test_run_orchestrated_plan tests.test_e2e_generic_orchestration
  ```

### 1.3 Platform-Specific Skips (macOS vs. Linux/Windows) & Isolation
The test suite contains 6 tests that are conditionally skipped on macOS based on OS host capabilities:
- **Windows Job Object Containment (5 tests):**
  - Decorated with `@unittest.skipUnless(sys.platform == "win32", ...)` / `sys.platform.startswith("win")`.
  - Skipped on macOS and Linux because `ctypes.windll` is Windows-specific; executed and enforced on `windows-latest` CI.
- **Linux cgroup v2 Kernel Containment (1 test):**
  - Decorated with `@unittest.skipUnless(sys.platform.startswith("linux"), ...)`.
  - Skipped on macOS and Windows because `/sys/fs/cgroup` is Linux-specific; executed and enforced on `ubuntu-latest` CI.

These skips are expected locally on macOS; native Linux and Windows CI runs in [`.github/workflows/ci.yml`](../../.github/workflows/ci.yml) execute the non-skipping OS-specific containment assertions and Windows `msvcrt` locking paths. Tests isolate temporary repositories and run cleanly under `GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1` without mutating host-global Git config.

---

## 2. Platform State Validator

The static and runtime contract validator resides in [`scripts/validate_platform_state.py`](../../scripts/validate_platform_state.py).

### 2.1 Running the Validator
To audit the repository state against platform governance contracts:

```bash
python3 scripts/validate_platform_state.py
```

### 2.2 What the Validator Checks
1. **Canonical Project Files:** Ensures `AI_RULES.md`, `PLATFORM.md`, `README.md`, `ai/project/overview.md`, etc., are present.
2. **Schema Compliance:** Validates that `subtask-telemetry.schema.json` and `specification.schema.json` exist and match version 1.0.0.
3. **Workspace Governance & Retention Advisories:** Scans `ai/work/` for unregistered workspaces, orphaned scratch files, stale branches, and surfaces `evaluate_artifact_retention_age()` advisories (`ARCHIVAL_REVIEW_ELIGIBLE`, `CLEANUP_REVIEW_ELIGIBLE`) while protecting active, locked, corrupt, uncleaned, and pinned workspaces/archives.
4. **Active Plan Headers:** Validates that `plan.md` on the active branch contains all 12 mandatory section headers.
5. **Subtask DAG & File Boundaries:** Validates subtask plan headers, acyclic dependencies, and compares uncommitted changes (`git status -z`) against `.baseline_manifest.json` to detect file boundary violations.
6. **Acceptance Criteria Closure:** Checks that requirements cited in the plan have verified closure evidence.

### 2.3 Interpreting Validator Exit Codes
- **Exit Code 0 (`PASSED`):** All canonical contracts, schemas, plan headers, and file boundary checks are satisfied.
- **Exit Code 1 (`FAILED`):** One or more governance violations were detected. Detailed errors are printed with file paths and line contexts.

---

## 3. Controlled Integration Probes

The framework's capabilities have been empirically validated through three controlled probes:

### Probe B: Independent Parallel Task Scheduling
- **Objective:** Verify DAG decomposition and dispatch for disjoint, independent subtasks (Category A).
- **Outcome:** Validated that tasks with `Depends On: None` and disjoint `allowed_files` are admitted into the same execution wave.
- **Artifact Evidence:** `ai/work/_e2e-test/b/`

### Probe C: Sequential Dependency Serialization
- **Objective:** Verify DAG dependency ordering for sequential subtasks (Category B/C).
- **Outcome:** Validated that dependent subtasks are held in `BLOCKED`/`PENDING` until prerequisite tasks succeed.
- **Artifact Evidence:** `ai/work/_e2e-test/c/`

### Probe D: Two-Wave Worktree Isolation & Integration
- **Objective:** End-to-end verification of worktree provisioning, subtask commits, coordinator merge, DEFECT-05 dependency gating, and 9-condition cleanup.
- **Outcome:**
  1. Wave 1: `st-d-01` executed in `.worktrees/st-d-01`, verified, committed as `19e0a1ab08`, and merged into coordinator HEAD (`dfbc240049`).
  2. Dependency Gate: `st-d-02` held `PENDING` until merge commit `dfbc240049` was created and ancestry verified.
  3. Wave 2: `st-d-02` provisioned in `.worktrees/st-d-02` from updated coordinator HEAD; inherited `outline.md` verified with matching SHA-256 (`04d61cecef...`).
  4. Final Merge: `st-d-02` committed as `b11c68fbc0`, merged into coordinator HEAD (`f5b4838941`), and worktrees cleanly removed.
- **Artifact Evidence:** `ai/work/<branch-slug>/`

---

## 4. What a "PASS" Establishes (and Does Not Establish)

### What a PASS Establishes
- **Algorithmic Correctness:** Scheduler state transitions, DAG wave resolution, lock reentrancy, and merge ancestry logic conform to design contracts.
- **Git State Hygiene:** Worktree directories are cleanly removed without leaking untracked files, and coordinator HEAD advances strictly without fast-forward anomalies.
- **Contract Adherence:** Plan files, telemetry, and approval manifests match their respective JSON and Markdown schemas.

### What a PASS Does NOT Establish
- **Does NOT prove application business logic:** A green platform state validator check indicates the *framework's governance contracts* are satisfied, not that the target application's business logic is bug-free.
- **Does NOT replace project verification suites:** Host application verification requires running all configured commands in `verification.post_integration_commands` inside `ai/project/config.json` per `ai/project/build-and-test.md`.
