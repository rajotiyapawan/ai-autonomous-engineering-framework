# Subtask Telemetry Schema Protocol v1.0.0

## Purpose

The Subtask Telemetry Schema (`ai/core/schemas/subtask-telemetry.schema.json`) defines a standardized, versioned JSON format for machine-readable subtask execution telemetry across the autonomous engineering framework.

Its primary purpose is to **strictly segregate agent-reported completion claims from runtime-observed execution evidence**.

---

## Contract Specification

### Top-Level Fields

* **`$schema`** (`string`, required): `"http://json-schema.org/draft-07/schema#"`
* **`schema_version`** (`string`, required): Explicit semver string (`"1.0.0"`).
* **`task_id`** (`string`, required): Non-empty task identifier matching framework conventions (`"st-01"`, `"st-02"`, `"feature-auth"`).
* **`status`** (`string`, required): Finite enumeration of subtask lifecycle states:
  * `COMPLETED` (Terminal): Subtask executed and verified successfully.
  * `FAILED` (Terminal): Subtask execution or verification failed.
  * `BLOCKED` (Terminal/Non-Terminal): Subtask blocked by missing dependency or governance check.
  * `CANCELLED` (Terminal): Subtask cancelled before or during execution.
  * `IN_PROGRESS` (Non-Terminal): Subtask currently executing.
* **`agent_reported`** (`object`, required): Claims reported by the executing AI agent.
  * `summary` (`string`, required): Human-readable summary of work.
  * `completion_claimed` (`boolean`, required): Agent's assertion of completion.
  * `reported_timestamp_utc` (`string`, required): ISO8601 UTC timestamp.
  * `artifacts_modified` (`array` of `string`, optional): File paths modified.
* **`runtime_observed`** (`object`, required): Objective evidence captured by the framework environment.
  * `evidence_observed` (`boolean`, required): `true` if framework observed execution, `false` otherwise.
  * `verification_passed` (`boolean`, required): `true` if automated verification commands passed.
  * `exit_code` (`integer` or `null`, optional): Observed process exit code.
  * `executed_commands` (`array` of `string`, optional): Observed command executions.
  * `observed_timestamp_utc` (`string`, optional): ISO8601 UTC timestamp.
  * `error_log_summary` (`string`, optional): Failure or error log summary.

---

## Trust Boundary Enforcement

> [!IMPORTANT]
> Agent assertions (`agent_reported`) and runtime evidence (`runtime_observed`) are strictly segregated.
> * **Rule 1**: An agent claiming completion (`completion_claimed: true`) does NOT imply that runtime verification passed.
> * **Rule 2**: If `runtime_observed.evidence_observed` is `false`, `verification_passed` CANNOT be `true`.
> * **Rule 3**: Unexpected properties (`additionalProperties: false`) at root or nested levels are strictly prohibited.

---

## Examples

### Valid Telemetry Document Example
```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "schema_version": "1.0.0",
  "task_id": "st-01",
  "status": "COMPLETED",
  "agent_reported": {
    "summary": "Added behavioral unit tests for BillingService validation.",
    "completion_claimed": true,
    "reported_timestamp_utc": "2026-10-26T10:00:00Z",
    "artifacts_modified": [
      "tests/test_billing_service.py"
    ]
  },
  "runtime_observed": {
    "evidence_observed": true,
    "verification_passed": true,
    "exit_code": 0,
    "executed_commands": [
      "python3 -B -m unittest tests/test_billing_service.py"
    ],
    "observed_timestamp_utc": "2026-10-26T10:00:05Z",
    "error_log_summary": null
  }
}
```

### Invalid Telemetry Document Example (Trust Boundary Violation)
```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "schema_version": "1.0.0",
  "task_id": "st-01",
  "status": "COMPLETED",
  "agent_reported": {
    "summary": "Claimed completion without running tests.",
    "completion_claimed": true,
    "reported_timestamp_utc": "2026-10-26T10:00:00Z"
  },
  "runtime_observed": {
    "evidence_observed": false,
    "verification_passed": true
  }
}
```
* **Failure Reason**: `runtime_observed.verification_passed` cannot be `true` when `evidence_observed` is `false`.

---

## Schema Evolution Strategy

* **Version Format**: `MAJOR.MINOR.PATCH` (e.g. `1.0.0`).
* **Backwards-Compatible Changes** (e.g., adding optional properties to `runtime_observed`): Increment `MINOR` version (`1.1.0`).
* **Breaking Changes** (e.g., removing fields, changing required fields, modifying status enum): Increment `MAJOR` version (`2.0.0`). Old schema files MUST be retained side-by-side for legacy document validation.
