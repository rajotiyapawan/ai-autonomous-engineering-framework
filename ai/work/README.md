# Shared Work Scratchpad & Branch State Governance

Use this directory to track task plans and session handoffs per branch.

## Layout & File Structure
- `ai/work/<branch-slug>/plan.md`: Canonical, living task plan for the active branch.
- `ai/work/<branch-slug>/handoffs/<yyyy-mm-dd-hhmm>-<author>.md`: Immutable session handoff notes.
- `ai/work/.local/`: Personal local scratch directory (git-ignored).
- `/.artifacts/`: IDE AI assistant local scratch directory (git-ignored in root `.gitignore`).

`<branch-slug>` is the current branch name with slashes `/` replaced by dashes `-` (e.g., `feature/login-ui` -> `feature-login-ui`). Get it via `git branch --show-current`.

## Branch State & Artifact Protocol
- **Canonical Plan Location**: Plans MUST reside strictly at `ai/work/<branch-slug>/plan.md`. Creating unscoped plan files directly at `ai/work/plan.md` is forbidden and flagged as a structural error by platform validators.
- **Manifest Registration**: Every branch workspace MUST maintain `ai/work/<branch-slug>/manifest.json` tracking all active plans, subtasks, and handoffs. Register entries using `python scripts/manage_ai_artifacts.py register`.
- **Start of Work**: Incoming agents MUST read `ai/work/<branch-slug>/plan.md` and up to 3 most recent handoffs in `handoffs/`.
- **Plan Updates**: `plan.md` is the single living plan file per branch. Update phase statuses, approvals, and proof-of-failure logs as work progresses. Never silently delete active plans.
- **Handoffs**: Write a new session handoff at session end or context reset using `ai/core/templates/handoff.md`. Never edit existing handoff files.
- **No Secrets**: Plans and handoffs are version-controlled in Git and MUST NEVER contain credentials, tokens, secrets, or personal data.
- **Transient vs Canonical**: Keep temporary logs (`*.log`), intermediate reports (`*.tmp`), and agent scratch outputs strictly inside `ai/work/.local/` or `/.artifacts/`. Never commit temporary scratch outputs to canonical plan or handoff directories.

## Retention, Decision Archival & Cleanup Policy
1. **Four Artifact Classifications**:
   - `PERMANENT`: Platform contracts, project conventions, approved ADRs (`ai/project/decisions/`).
   - `ACTIVE`: Active branch plans, subtask plans, baseline and approval manifests, specifications, and closure records.
   - `ARCHIVAL`: Branch closure metadata (`ai/work/archive/<branch-slug>.json`) and central index (`ai/work/archive/index.json`).
   - `TEMPORARY`: Intermediate scratch files in `ai/work/.local/` or IDE `.artifacts/`.
2. **Configurable Age-Based Retention Defaults**:
   - Completed work-package evidence is retained by default in `ai/work/<branch-slug>/`.
   - Age is calculated from verified work-package completion date, NOT branch creation date.
   - Active, blocked, or unresolved work packages are ALWAYS protected from cleanup.
   - 0–89 days: Retained as active work-package evidence.
   - 90–179 days: Eligible for manual archival review upon explicit user request.
   - 180+ days: Eligible for manual cleanup review after confirmed target branch merge or approved abandonment.
   - Merging carries committed artifacts into target branch; deleting feature branches MUST NOT delete merged artifacts.
   - Completed work-package directories MUST NOT be automatically relocated after merge.
   - Temporary scratch files (`spec_draft.json`, `.local/`) remain local-only by default.
3. **Durable Decision Promotion**: Before branch completion or PR merge, promote enduring architectural decisions into canonical project documentation (`ai/project/decisions/`) using `python scripts/manage_ai_artifacts.py promote`.
4. **Branch Closure Archiving**: Upon verified completion, record branch closure metadata and update the central archive index using `python scripts/manage_ai_artifacts.py archive --branch <branch-slug>`.
5. **Nine Cleanup Safety Invariants**:
   Workspace directory cleanup via `manage_ai_artifacts.py cleanup` requires ALL 9 safety invariants to pass:
   - Target branch integration confirmed (`git merge-base --is-ancestor`).
   - Execution completion confirmed (all tasks in terminal `COMPLETED` state).
   - Approval completion confirmed (`.approval_manifest.json`).
   - Scheduler inactivity confirmed (no active lock `.scheduler_state.lock`).
   - Worktree inactivity confirmed (no active `.worktrees/`).
   - Developer change protection confirmed (no uncommitted workspace changes).
   - Ownership certainty confirmed (all files registered in `manifest.json`).
   - Reference safety confirmed (no active dependencies).
   - Archive integrity confirmed (closure metadata & index verified).
6. **Human Approval & Protection**: If any safety invariant fails, the status is set to `NEEDS_REVIEW` and the workspace is preserved. Uncommitted developer files and untracked user files are strictly protected and never automatically deleted. Git branches are never automatically deleted.
