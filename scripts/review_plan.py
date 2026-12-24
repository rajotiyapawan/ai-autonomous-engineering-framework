#!/usr/bin/env python3
# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Interactive File-Based Implementation Plan Review Tool (Engineering Platform v2.3.0)

Provides a stdlib-only Markdown review workflow for `ai/work/<branch-slug>/plan_review.md`
alongside `plan.md`. Comments and `READY_FOR_APPROVAL` never sign, create, claim, or
authorize `.approval_manifest.json`; execution authorization remains strictly governed
by interactive TTY `scripts/approve_plan.py` and `.git/approval.key` HMAC signing.

Commands:
    init      Create `plan_review.md` bound to current plan/IAD hashes (never overwrites).
    check     Read-only validation of review schema, hashes, decision, and comments.
    summary   Read-only human-readable review summary.
    snapshot  Archive current `plan.md` to `reviews/plan-rev-<NNN>.md` (never overwrites).
    diff      Read-only unified diff between an archived plan snapshot and `plan.md`.
"""

import argparse
import datetime
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from typing import Any, Dict, List, Optional, Tuple

REPO_PKG_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_PKG_ROOT))

from scripts.schedule_task_dag import (
    BRANCH_SLUG_REGEX,
    _is_symlink_or_reparse_point,
    canonicalize_iad_content,
)
from scripts.validate_platform_state import get_git_branch, get_git_root

REVIEW_FILENAME = "plan_review.md"
REVIEWS_DIRNAME = "reviews"
PLAN_FILENAME = "plan.md"
IAD_FILENAME = "implementation_approval_document.md"

VALID_DECISIONS = {"PENDING", "CHANGES_REQUESTED", "READY_FOR_APPROVAL"}
VALID_COMMENT_STATUSES = {"OPEN", "ADDRESSED", "RESOLVED", "WONTFIX", "DEFERRED"}
CLOSED_COMMENT_STATUSES = {"RESOLVED", "WONTFIX", "DEFERRED"}
VALID_COMMENT_TYPES = {"CHANGE_REQUEST", "QUESTION", "RISK", "NOTE"}
VALID_COMMENT_SEVERITIES = {"BLOCKING", "ADVISORY"}

REQUIRED_HEADER_KEYS = (
    "Plan Path",
    "Plan Revision",
    "Target Plan SHA-256",
    "Target IAD SHA-256",
    "Review Decision",
    "Reviewer",
    "Updated UTC",
)
REQUIRED_COMMENT_KEYS = (
    "Status",
    "Type",
    "Severity",
    "Target",
    "Plan Revision",
    "Author",
    "Comment",
)
OPTIONAL_COMMENT_KEYS = ("Quote", "Agent Response", "Resolution")
ALL_COMMENT_KEYS = set(REQUIRED_COMMENT_KEYS) | set(OPTIONAL_COMMENT_KEYS)

SHA256_REGEX = re.compile(r"^[0-9a-f]{64}$")
COMMENT_ID_REGEX = re.compile(r"^C-[0-9]{3,}$")
KV_BULLET_REGEX = re.compile(r"^-\s+\*\*([^*]+)\*\*:\s*(.*)$")
LINE_TARGET_REGEX = re.compile(r"^L([1-9][0-9]*)(?:-L([1-9][0-9]*))?$")
SNAPSHOT_FILE_REGEX = re.compile(r"^plan-rev-([0-9]{3,})\.md$")


def _strip_backticks(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text.startswith("`") and text.endswith("`"):
        return text[1:-1].strip()
    return text


def _is_within_dir(target: Path, parent: Path) -> bool:
    try:
        resolved_target = target.resolve()
        resolved_parent = parent.resolve()
        return resolved_parent in resolved_target.parents
    except OSError:
        return False


def _validate_non_symlink(path: Path, label: str) -> Optional[str]:
    if _is_symlink_or_reparse_point(path):
        return f"ERR_PLAN_REVIEW_INSECURE: {label} '{path}' must not be a symlink or reparse point."
    return None


def _safe_read_utf8(path: Path, label: str) -> Tuple[Optional[str], Optional[str]]:
    sym_err = _validate_non_symlink(path, label)
    if sym_err:
        return None, sym_err
    flags = os.O_RDONLY
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    if no_follow:
        flags |= no_follow
    elif os.name != "nt":
        return None, f"ERR_PLAN_REVIEW_INSECURE: Platform lacks O_NOFOLLOW to safely read {label}."
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        return None, f"ERR_PLAN_REVIEW_UNREADABLE: Cannot open {label} '{path}': {exc}"
    try:
        chunks = bytearray()
        while True:
            chunk = os.read(fd, 8192)
            if not chunk:
                break
            chunks.extend(chunk)
        return bytes(chunks).decode("utf-8"), None
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"ERR_PLAN_REVIEW_UNREADABLE: Cannot read {label} '{path}': {exc}"
    finally:
        os.close(fd)


def _safe_write_exclusive_utf8(path: Path, content: str, label: str) -> Optional[str]:
    if path.exists() or _is_symlink_or_reparse_point(path):
        return f"ERR_PLAN_REVIEW_EXISTS: Refusing to overwrite existing {label} at '{path}'."
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    if no_follow:
        flags |= no_follow
    elif os.name != "nt":
        return f"ERR_PLAN_REVIEW_INSECURE: Platform lacks O_NOFOLLOW to safely create {label}."
    payload = content.encode("utf-8")
    try:
        fd = os.open(str(path), flags, 0o600)
    except FileExistsError:
        return f"ERR_PLAN_REVIEW_EXISTS: Refusing to overwrite existing {label} at '{path}'."
    except OSError as exc:
        return f"ERR_PLAN_REVIEW_WRITE_FAILED: Cannot create {label} '{path}': {exc}"
    try:
        written = 0
        while written < len(payload):
            written += os.write(fd, payload[written:])
        os.fsync(fd)
    except OSError as exc:
        try:
            path.unlink()
        except OSError:
            pass
        return f"ERR_PLAN_REVIEW_WRITE_FAILED: Cannot write {label} '{path}': {exc}"
    finally:
        os.close(fd)
    return None


def _parse_iso_utc(raw: str) -> Optional[datetime.datetime]:
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(datetime.timezone.utc)


def _validate_work_paths(work_dir: Path, repo_root: Path) -> Optional[str]:
    repo_root = Path(repo_root)
    work_dir = Path(work_dir)
    if not BRANCH_SLUG_REGEX.match(work_dir.name):
        return f"ERR_BRANCH_SLUG_INVALID: Invalid work directory slug '{work_dir.name}'."
    for check_path, label in ((work_dir, "work directory"),):
        err = _validate_non_symlink(check_path, label)
        if err:
            return err
    if not _is_within_dir(work_dir, repo_root):
        return f"ERR_PLAN_REVIEW_PATH_TRAVERSAL: Work directory '{work_dir}' escapes repo root '{repo_root}'."
    return None


def compute_canonical_plan_sha256(plan_path: Path) -> Tuple[Optional[str], Optional[str]]:
    """Computes canonical SHA-256 over `plan.md` without stripping timestamps."""
    text, err = _safe_read_utf8(Path(plan_path), PLAN_FILENAME)
    if err or text is None:
        return None, err or f"ERR_PLAN_MISSING: Missing {plan_path}"
    canon = canonicalize_iad_content(text)
    return hashlib.sha256(canon).hexdigest(), None


def _render_iad_text_readonly(work_dir: Path) -> str:
    """
    Mirrors `schedule_task_dag.generate_iad_document()` purely in memory so
    `check` and `summary` remain strictly read-only when IAD does not exist yet.
    """
    work_dir = Path(work_dir)
    plan_file = work_dir / PLAN_FILENAME
    plan_content = plan_file.read_text(encoding="utf-8") if plan_file.exists() else "# Master Implementation Plan\n"

    subtasks_dir = work_dir / "subtasks"
    subtask_sections: List[str] = []
    if subtasks_dir.exists() and not _is_symlink_or_reparse_point(subtasks_dir):
        for st_dir in sorted(subtasks_dir.iterdir()):
            if st_dir.is_dir() and not st_dir.name.startswith(".") and not _is_symlink_or_reparse_point(st_dir):
                st_plan = st_dir / PLAN_FILENAME
                if st_plan.exists() and not _is_symlink_or_reparse_point(st_plan):
                    subtask_sections.append(f"### Subtask: {st_dir.name}\n{st_plan.read_text(encoding='utf-8')}\n")

    verification_lines = [
        "- Run all unit and regression test suites.",
        "- Enforce strict pre-dispatch cryptographic validation (Schema v2.1.0).",
    ]
    config_candidate = work_dir.parent.parent.parent / "ai" / "project" / "config.json"
    if config_candidate.exists() and not _is_symlink_or_reparse_point(config_candidate):
        try:
            cfg_data = json.loads(config_candidate.read_text(encoding="utf-8"))
            for cmd_entry in cfg_data.get("verification", {}).get("post_integration_commands", []):
                cmd_name = cmd_entry.get("name", "unnamed")
                cmd_argv = " ".join(str(tok) for tok in cmd_entry.get("command", []))
                if cmd_argv:
                    verification_lines.append(f"- Configured command `{cmd_name}`: `{cmd_argv}`")
        except Exception:
            pass
    verification_lines.append(
        "- Satisfy all Definition of Done conditions in `ai/core/definition-of-done.md` (including blocking feature docs when triggered)."
    )
    verification_text = "\n".join(verification_lines)
    subtasks_text = "\n".join(subtask_sections) if subtask_sections else "No subtasks declared."
    return f"""# Implementation Approval Document (IAD) — Schema v2.1.0

## 1. Objective & Problem Statement
Implement and verify all approved engineering tasks in work directory `{work_dir.name}`.

## 2. Master Implementation Plan
{plan_content}

## 3. Subtask Specifications
{subtasks_text}

## 4. Verification & Validation Plan
{verification_text}

## 5. Security & Governance Invariants
- Cryptographic binding of parent plan hash, subtask signatures, governance hash, and IAD document hash.
- Fail-closed verification on tampering or missing IAD.
"""


def compute_current_iad_sha256(work_dir: Path) -> Tuple[Optional[str], Optional[str]]:
    """
    Computes SHA-256 over the canonicalized IAD without writing files.
    Renders the authoritative IAD text in memory and, when
    `implementation_approval_document.md` already exists on disk, fails closed
    if the on-disk IAD is symlinked, unreadable, or diverges from current inputs.
    """
    work_dir = Path(work_dir)
    rendered_sha = hashlib.sha256(canonicalize_iad_content(_render_iad_text_readonly(work_dir))).hexdigest()
    iad_path = work_dir / IAD_FILENAME
    if iad_path.exists() or _is_symlink_or_reparse_point(iad_path):
        raw, err = _safe_read_utf8(iad_path, IAD_FILENAME)
        if err or raw is None:
            return None, err
        disk_sha = hashlib.sha256(canonicalize_iad_content(raw)).hexdigest()
        if disk_sha != rendered_sha:
            return None, (
                "ERR_PLAN_REVIEW_STALE: On-disk implementation_approval_document.md differs from "
                "current plan.md, subtask plans, or project config."
            )
    return rendered_sha, None


def parse_plan_review(text: str) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """
    Strictly parses `plan_review.md` into structured header metadata and comments.
    Returns `(parsed_dict, errors)`.
    """
    errors: List[str] = []
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")

    header: Dict[str, str] = {}
    section: Optional[str] = None
    summary_lines: List[str] = []
    comments_raw_lines: List[str] = []

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("## ") and not stripped.startswith("### "):
            sec_title = stripped[3:].strip()
            if sec_title == "Summary":
                section = "summary"
            elif sec_title == "Comments":
                section = "comments"
            else:
                errors.append(f"ERR_PLAN_REVIEW_MALFORMED: Unknown top-level section '## {sec_title}'.")
                section = "unknown"
            continue

        if section is None:
            if not stripped or stripped.startswith("# "):
                continue
            m_kv = KV_BULLET_REGEX.match(stripped)
            if not m_kv:
                errors.append(f"ERR_PLAN_REVIEW_MALFORMED: Unexpected header line '{stripped}'.")
                continue
            key = m_kv.group(1).strip()
            val = _strip_backticks(m_kv.group(2))
            if key in header:
                errors.append(f"ERR_PLAN_REVIEW_MALFORMED: Duplicate header field '{key}'.")
                continue
            if key not in REQUIRED_HEADER_KEYS:
                errors.append(f"ERR_PLAN_REVIEW_MALFORMED: Unknown header field '{key}'.")
                continue
            header[key] = val
        elif section == "summary":
            summary_lines.append(line)
        elif section == "comments":
            comments_raw_lines.append(line)

    for req_key in REQUIRED_HEADER_KEYS:
        if req_key not in header:
            errors.append(f"ERR_PLAN_REVIEW_MALFORMED: Missing required header field '{req_key}'.")

    plan_path_val = header.get("Plan Path", "")
    if "Plan Path" in header and plan_path_val != PLAN_FILENAME:
        errors.append(
            f"ERR_PLAN_REVIEW_MALFORMED: 'Plan Path' must equal '{PLAN_FILENAME}' (got '{plan_path_val}')."
        )

    plan_revision: Optional[int] = None
    if "Plan Revision" in header:
        rev_raw = header["Plan Revision"]
        if not rev_raw.isdigit() or int(rev_raw) < 1:
            errors.append(f"ERR_PLAN_REVIEW_MALFORMED: 'Plan Revision' must be a positive integer (got '{rev_raw}').")
        else:
            plan_revision = int(rev_raw)

    for hash_key in ("Target Plan SHA-256", "Target IAD SHA-256"):
        if hash_key in header and not SHA256_REGEX.match(header[hash_key]):
            errors.append(
                f"ERR_PLAN_REVIEW_MALFORMED: '{hash_key}' must be a 64-character lowercase hex SHA-256 digest."
            )

    decision = header.get("Review Decision", "")
    if "Review Decision" in header and decision not in VALID_DECISIONS:
        errors.append(
            f"ERR_PLAN_REVIEW_MALFORMED: Invalid 'Review Decision' '{decision}'. Allowed: {sorted(VALID_DECISIONS)}."
        )

    if "Reviewer" in header and not header["Reviewer"].strip():
        errors.append("ERR_PLAN_REVIEW_MALFORMED: 'Reviewer' cannot be empty.")

    if "Updated UTC" in header and _parse_iso_utc(header["Updated UTC"]) is None:
        errors.append(
            f"ERR_PLAN_REVIEW_MALFORMED: 'Updated UTC' must be a timezone-aware ISO-8601 UTC timestamp (got '{header['Updated UTC']}')."
        )

    # Parse comment blocks under ## Comments (skip top-level HTML hint comments before first ### block).
    comments: List[Dict[str, Any]] = []
    seen_ids = set()
    current_id: Optional[str] = None
    current_fields: Dict[str, str] = {}
    in_html_comment = False

    def _finalize_comment(cid: str, fields: Dict[str, str]) -> None:
        for req_k in REQUIRED_COMMENT_KEYS:
            if req_k not in fields:
                errors.append(f"ERR_PLAN_REVIEW_MALFORMED: Comment '{cid}' missing required field '{req_k}'.")
        status = fields.get("Status", "")
        if "Status" in fields and status not in VALID_COMMENT_STATUSES:
            errors.append(
                f"ERR_PLAN_REVIEW_MALFORMED: Comment '{cid}' has invalid Status '{status}'."
            )
        ctype = fields.get("Type", "")
        if "Type" in fields and ctype not in VALID_COMMENT_TYPES:
            errors.append(
                f"ERR_PLAN_REVIEW_MALFORMED: Comment '{cid}' has invalid Type '{ctype}'."
            )
        sev = fields.get("Severity", "")
        if "Severity" in fields and sev not in VALID_COMMENT_SEVERITIES:
            errors.append(
                f"ERR_PLAN_REVIEW_MALFORMED: Comment '{cid}' has invalid Severity '{sev}'."
            )
        target = fields.get("Target", "").strip()
        if "Target" in fields and not _is_valid_target_syntax(target):
            errors.append(
                f"ERR_PLAN_REVIEW_MALFORMED: Comment '{cid}' has invalid Target '{target}'."
            )
        c_rev: Optional[int] = None
        if "Plan Revision" in fields:
            raw_r = fields["Plan Revision"]
            if not raw_r.isdigit() or int(raw_r) < 1:
                errors.append(
                    f"ERR_PLAN_REVIEW_MALFORMED: Comment '{cid}' Plan Revision must be a positive integer."
                )
            else:
                c_rev = int(raw_r)
                if plan_revision is not None and c_rev > plan_revision:
                    errors.append(
                        f"ERR_PLAN_REVIEW_MALFORMED: Comment '{cid}' Plan Revision ({c_rev}) exceeds header Plan Revision ({plan_revision})."
                    )
        if "Author" in fields and not fields["Author"].strip():
            errors.append(f"ERR_PLAN_REVIEW_MALFORMED: Comment '{cid}' Author cannot be empty.")
        if "Comment" in fields and not fields["Comment"].strip():
            errors.append(f"ERR_PLAN_REVIEW_MALFORMED: Comment '{cid}' Comment text cannot be empty.")
        if status == "ADDRESSED" and not fields.get("Agent Response", "").strip():
            errors.append(
                f"ERR_PLAN_REVIEW_MALFORMED: Comment '{cid}' with Status ADDRESSED requires a non-empty Agent Response."
            )
        if status in {"WONTFIX", "DEFERRED"} and not fields.get("Resolution", "").strip():
            errors.append(
                f"ERR_PLAN_REVIEW_MALFORMED: Comment '{cid}' with Status {status} requires a non-empty Resolution rationale."
            )

        comments.append(
            {
                "id": cid,
                "status": status,
                "type": ctype,
                "severity": sev,
                "target": target,
                "quote": fields.get("Quote", ""),
                "plan_revision": c_rev,
                "author": fields.get("Author", ""),
                "comment": fields.get("Comment", ""),
                "agent_response": fields.get("Agent Response", ""),
                "resolution": fields.get("Resolution", ""),
            }
        )

    for raw_line in comments_raw_lines:
        stripped = raw_line.strip()
        if current_id is None:
            if in_html_comment:
                if "-->" in stripped:
                    in_html_comment = False
                continue
            if stripped.startswith("<!--"):
                if "-->" not in stripped:
                    in_html_comment = True
                continue
            if not stripped or stripped.lower() in {"- none", "none"}:
                continue
        if stripped.startswith("### "):
            if current_id is not None:
                _finalize_comment(current_id, current_fields)
            cid = stripped[4:].strip()
            if not COMMENT_ID_REGEX.match(cid):
                errors.append(
                    f"ERR_PLAN_REVIEW_MALFORMED: Invalid comment heading '### {cid}'. Expected '### C-NNN'."
                )
                current_id = None
                current_fields = {}
                continue
            if cid in seen_ids:
                errors.append(f"ERR_PLAN_REVIEW_MALFORMED: Duplicate comment ID '{cid}'.")
                current_id = None
                current_fields = {}
                continue
            seen_ids.add(cid)
            current_id = cid
            current_fields = {}
            continue
        if not stripped:
            continue
        if current_id is None:
            errors.append(f"ERR_PLAN_REVIEW_MALFORMED: Unexpected line in Comments section: '{stripped}'.")
            continue
        m_kv = KV_BULLET_REGEX.match(stripped)
        if not m_kv:
            errors.append(
                f"ERR_PLAN_REVIEW_MALFORMED: Unexpected line inside comment '{current_id}': '{stripped}'."
            )
            continue
        key = m_kv.group(1).strip()
        val = _strip_backticks(m_kv.group(2))
        if key not in ALL_COMMENT_KEYS:
            errors.append(f"ERR_PLAN_REVIEW_MALFORMED: Comment '{current_id}' has unknown field '{key}'.")
            continue
        if key in current_fields:
            errors.append(f"ERR_PLAN_REVIEW_MALFORMED: Comment '{current_id}' has duplicate field '{key}'.")
            continue
        current_fields[key] = val

    if in_html_comment:
        errors.append("ERR_PLAN_REVIEW_MALFORMED: Unclosed HTML comment in Comments section.")
    if current_id is not None:
        _finalize_comment(current_id, current_fields)

    if errors:
        return None, errors

    return {
        "header": header,
        "plan_revision": plan_revision,
        "summary": "\n".join(summary_lines).strip(),
        "comments": comments,
    }, []


def _is_valid_target_syntax(target: str) -> bool:
    if not target:
        return False
    if target.lower() == "general":
        return True
    if re.match(r"^#{1,6}\s+\S", target):
        return True
    m_line = LINE_TARGET_REGEX.match(target)
    if m_line:
        start = int(m_line.group(1))
        end = int(m_line.group(2)) if m_line.group(2) else start
        return 1 <= start <= end
    return False


def _target_exists_in_plan(target: str, plan_text: str) -> bool:
    if target.lower() == "general":
        return True
    plan_lines = plan_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    m_line = LINE_TARGET_REGEX.match(target)
    if m_line:
        end = int(m_line.group(2)) if m_line.group(2) else int(m_line.group(1))
        return end <= len(plan_lines)
    norm_target = target.strip().lower()
    for line in plan_lines:
        if line.strip().lower() == norm_target:
            return True
    return False


def validate_plan_review(
    work_dir: Path,
    repo_root: Path,
    *,
    require_ready: bool = True,
) -> Dict[str, Any]:
    """
    Validates `plan_review.md` against current `plan.md` and IAD without modifying any file.
    Returns a structured dict with `ok`, `exit_code`, `errors`, `warnings`, `malformed`,
    `status_counts`, `current_plan_sha256`, `current_iad_sha256`, `review_sha256`, and `parsed`.
    """
    work_dir = Path(work_dir)
    repo_root = Path(repo_root)
    result: Dict[str, Any] = {
        "ok": False,
        "exit_code": 1,
        "errors": [],
        "warnings": [],
        "malformed": False,
        "missing": False,
        "review_path": str(work_dir / REVIEW_FILENAME),
        "review_sha256": "",
        "current_plan_sha256": "",
        "current_iad_sha256": "",
        "decision": "",
        "plan_revision": None,
        "status_counts": {k: 0 for k in sorted(VALID_COMMENT_STATUSES)},
        "parsed": None,
    }

    path_err = _validate_work_paths(work_dir, repo_root)
    if path_err:
        result["errors"].append(path_err)
        result["malformed"] = True
        return result

    plan_path = work_dir / PLAN_FILENAME
    plan_text, plan_err = _safe_read_utf8(plan_path, PLAN_FILENAME)
    if plan_err or plan_text is None:
        result["errors"].append(plan_err or f"ERR_PLAN_MISSING: Missing {plan_path}")
        return result
    curr_plan_sha = hashlib.sha256(canonicalize_iad_content(plan_text)).hexdigest()
    result["current_plan_sha256"] = curr_plan_sha

    curr_iad_sha, iad_err = compute_current_iad_sha256(work_dir)
    if iad_err or not curr_iad_sha:
        result["errors"].append(iad_err or "ERR_IAD_DOCUMENT_UNREADABLE: Cannot compute IAD SHA-256.")
        return result
    result["current_iad_sha256"] = curr_iad_sha

    review_path = work_dir / REVIEW_FILENAME
    if not review_path.exists() and not _is_symlink_or_reparse_point(review_path):
        result["missing"] = True
        result["errors"].append(
            f"ERR_PLAN_REVIEW_MISSING: Mandatory plan review file missing at '{review_path}'. "
            "Run 'python3 -B scripts/review_plan.py init' to start review."
        )
        result["exit_code"] = 2
        return result

    review_text, review_err = _safe_read_utf8(review_path, REVIEW_FILENAME)
    if review_err or review_text is None:
        result["errors"].append(review_err or f"ERR_PLAN_REVIEW_UNREADABLE: Cannot read '{review_path}'.")
        result["malformed"] = True
        return result
    result["review_sha256"] = hashlib.sha256(review_text.encode("utf-8")).hexdigest()

    parsed, parse_errors = parse_plan_review(review_text)
    if parse_errors or parsed is None:
        result["errors"].extend(parse_errors)
        result["malformed"] = True
        result["exit_code"] = 1
        return result

    result["parsed"] = parsed
    result["decision"] = parsed["header"]["Review Decision"]
    result["plan_revision"] = parsed["plan_revision"]

    blocking_errors: List[str] = []
    if parsed["header"]["Target Plan SHA-256"] != curr_plan_sha:
        blocking_errors.append(
            "ERR_PLAN_REVIEW_STALE: 'Target Plan SHA-256' does not match current canonical plan.md "
            f"(review={parsed['header']['Target Plan SHA-256'][:12]}, current={curr_plan_sha[:12]})."
        )
    if parsed["header"]["Target IAD SHA-256"] != curr_iad_sha:
        blocking_errors.append(
            "ERR_PLAN_REVIEW_STALE: 'Target IAD SHA-256' does not match current IAD "
            f"(review={parsed['header']['Target IAD SHA-256'][:12]}, current={curr_iad_sha[:12]})."
        )

    for comment in parsed["comments"]:
        status = comment["status"]
        result["status_counts"][status] = result["status_counts"].get(status, 0) + 1
        target_exists = _target_exists_in_plan(comment["target"], plan_text)
        if status in {"OPEN", "ADDRESSED"}:
            if not target_exists:
                blocking_errors.append(
                    f"ERR_PLAN_REVIEW_TARGET_INVALID: Comment '{comment['id']}' targets missing plan location '{comment['target']}'."
                )
            blocking_errors.append(
                f"ERR_PLAN_REVIEW_UNRESOLVED_COMMENTS: Comment '{comment['id']}' is still {status}; "
                "explicit human confirmation (RESOLVED, WONTFIX, or DEFERRED) is required."
            )
        elif not target_exists:
            result["warnings"].append(
                f"Historical target '{comment['target']}' on closed comment '{comment['id']}' no longer exists in plan.md."
            )

    if require_ready and result["decision"] != "READY_FOR_APPROVAL":
        blocking_errors.append(
            f"ERR_PLAN_REVIEW_NOT_READY: Review Decision is '{result['decision']}' (must be 'READY_FOR_APPROVAL')."
        )

    if blocking_errors:
        result["errors"].extend(blocking_errors)
        result["exit_code"] = 2
        return result

    result["ok"] = True
    result["exit_code"] = 0
    return result


def init_plan_review(
    work_dir: Path,
    repo_root: Path,
    reviewer: str = "",
) -> Tuple[Optional[Path], Optional[str]]:
    """Creates a new `plan_review.md` bound to current plan and IAD hashes. Never overwrites."""
    work_dir = Path(work_dir)
    repo_root = Path(repo_root)
    path_err = _validate_work_paths(work_dir, repo_root)
    if path_err:
        return None, path_err

    plan_sha, plan_err = compute_canonical_plan_sha256(work_dir / PLAN_FILENAME)
    if plan_err or not plan_sha:
        return None, plan_err

    iad_sha, iad_err = compute_current_iad_sha256(work_dir)
    if iad_err or not iad_sha:
        return None, iad_err

    review_path = work_dir / REVIEW_FILENAME
    reviewer_val = reviewer.strip() or "human-reviewer"
    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    content = f"""# Plan Review

- **Plan Path**: `{PLAN_FILENAME}`
- **Plan Revision**: 1
- **Target Plan SHA-256**: `{plan_sha}`
- **Target IAD SHA-256**: `{iad_sha}`
- **Review Decision**: `PENDING`
- **Reviewer**: `{reviewer_val}`
- **Updated UTC**: `{now_utc}`

## Summary
Add overall feedback here. Comments and `READY_FOR_APPROVAL` never authorize execution; final approval requires interactive TTY `scripts/approve_plan.py`.

## Comments
<!--
Add review items below using this structure (remove `- None` when adding comments):

### C-001
- **Status**: `OPEN`
- **Type**: `CHANGE_REQUEST`
- **Severity**: `BLOCKING`
- **Target**: `## Production Changes`
- **Quote**: `optional excerpt from plan.md`
- **Plan Revision**: 1
- **Author**: `human`
- **Comment**: Describe the requested change or question.
- **Agent Response**: (agent fills during revision; agent may set Status to ADDRESSED only)
- **Resolution**: (human confirms RESOLVED, or provides rationale for WONTFIX / DEFERRED)
-->
- None
"""
    write_err = _safe_write_exclusive_utf8(review_path, content, REVIEW_FILENAME)
    if write_err:
        return None, write_err
    return review_path, None


def rebind_plan_review(work_dir: Path, repo_root: Path) -> Tuple[Optional[Path], Optional[str]]:
    """Re-bind an existing `plan_review.md` to current plan/IAD SHA-256 hashes and increment Plan Revision."""
    review_path = work_dir / REVIEW_FILENAME
    if not review_path.exists():
        return None, f"ERR_PLAN_REVIEW_MISSING: '{review_path}' does not exist. Run 'init' first."
    text, read_err = _safe_read_utf8(review_path, REVIEW_FILENAME)
    if read_err or text is None:
        return None, read_err or "ERR_PLAN_REVIEW_UNREADABLE: Failed to read plan_review.md."
    parsed, parse_err = parse_plan_review(text)
    if parse_err or parsed is None:
        return None, parse_err or "ERR_PLAN_REVIEW_MALFORMED: Failed to parse plan_review.md."

    plan_sha, plan_err = compute_canonical_plan_sha256(work_dir / PLAN_FILENAME)
    if plan_err or not plan_sha:
        return None, plan_err or "ERR_PLAN_REVIEW_HASH: Failed to compute current plan hash."
    iad_sha, iad_err = compute_current_iad_sha256(work_dir)
    if iad_err or not iad_sha:
        return None, iad_err or "ERR_PLAN_REVIEW_HASH: Failed to compute current IAD hash."

    new_rev = int(parsed["header"].get("Plan Revision", "1")) + 1
    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    updated = re.sub(r"^(-\s+\*\*Plan Revision\*\*:\s*).*$", rf"\g<1>{new_rev}", text, flags=re.MULTILINE)
    updated = re.sub(r"^(-\s+\*\*Target Plan SHA-256\*\*:\s*).*$", rf"\g<1>`{plan_sha}`", updated, flags=re.MULTILINE)
    updated = re.sub(r"^(-\s+\*\*Target IAD SHA-256\*\*:\s*).*$", rf"\g<1>`{iad_sha}`", updated, flags=re.MULTILINE)
    updated = re.sub(r"^(-\s+\*\*Updated UTC\*\*:\s*).*$", rf"\g<1>`{now_utc}`", updated, flags=re.MULTILINE)
    if parsed["header"].get("Review Decision") == "READY_FOR_APPROVAL":
        updated = re.sub(r"^(-\s+\*\*Review Decision\*\*:\s*).*$", r"\g<1>`PENDING`", updated, flags=re.MULTILINE)
    write_err = _atomic_write_utf8(review_path, updated, REVIEW_FILENAME)
    if write_err:
        return None, write_err
    return review_path, None


def _list_snapshots(reviews_dir: Path) -> List[Tuple[int, Path]]:
    if not reviews_dir.exists() or _is_symlink_or_reparse_point(reviews_dir):
        return []
    found: List[Tuple[int, Path]] = []
    for entry in reviews_dir.iterdir():
        m = SNAPSHOT_FILE_REGEX.match(entry.name)
        if m and entry.is_file() and not _is_symlink_or_reparse_point(entry):
            found.append((int(m.group(1)), entry))
    return sorted(found, key=lambda pair: pair[0])


def snapshot_plan(work_dir: Path, repo_root: Path) -> Tuple[Optional[Path], Optional[str]]:
    """Archives current `plan.md` to `reviews/plan-rev-<NNN>.md` without overwriting."""
    work_dir = Path(work_dir)
    repo_root = Path(repo_root)
    path_err = _validate_work_paths(work_dir, repo_root)
    if path_err:
        return None, path_err

    plan_text, plan_err = _safe_read_utf8(work_dir / PLAN_FILENAME, PLAN_FILENAME)
    if plan_err or plan_text is None:
        return None, plan_err

    reviews_dir = work_dir / REVIEWS_DIRNAME
    sym_err = _validate_non_symlink(reviews_dir, "reviews directory")
    if sym_err:
        return None, sym_err
    reviews_dir.mkdir(parents=True, exist_ok=True)
    if not _is_within_dir(reviews_dir, work_dir):
        return None, f"ERR_PLAN_REVIEW_PATH_TRAVERSAL: Reviews directory '{reviews_dir}' escapes '{work_dir}'."

    existing = _list_snapshots(reviews_dir)
    next_rev = (existing[-1][0] + 1) if existing else 1
    snap_path = reviews_dir / f"plan-rev-{next_rev:03d}.md"
    write_err = _safe_write_exclusive_utf8(snap_path, plan_text, snap_path.name)
    if write_err:
        return None, write_err
    return snap_path, None


def diff_plan_snapshot(
    work_dir: Path,
    repo_root: Path,
    revision: Optional[int] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Returns read-only unified diff between an archived plan snapshot and current `plan.md`."""
    work_dir = Path(work_dir)
    repo_root = Path(repo_root)
    path_err = _validate_work_paths(work_dir, repo_root)
    if path_err:
        return None, path_err

    reviews_dir = work_dir / REVIEWS_DIRNAME
    sym_err = _validate_non_symlink(reviews_dir, "reviews directory")
    if sym_err:
        return None, sym_err

    snapshots = _list_snapshots(reviews_dir)
    if not snapshots:
        return None, f"ERR_PLAN_SNAPSHOT_MISSING: No plan snapshots found under '{reviews_dir}'."

    if revision is not None:
        matches = [pair for pair in snapshots if pair[0] == revision]
        if not matches:
            return None, f"ERR_PLAN_SNAPSHOT_MISSING: Snapshot revision {revision:03d} not found."
        _, snap_path = matches[0]
    else:
        _, snap_path = snapshots[-1]

    snap_text, snap_err = _safe_read_utf8(snap_path, snap_path.name)
    if snap_err or snap_text is None:
        return None, snap_err
    curr_text, curr_err = _safe_read_utf8(work_dir / PLAN_FILENAME, PLAN_FILENAME)
    if curr_err or curr_text is None:
        return None, curr_err

    diff_lines = difflib.unified_diff(
        snap_text.splitlines(keepends=True),
        curr_text.splitlines(keepends=True),
        fromfile=f"{REVIEWS_DIRNAME}/{snap_path.name}",
        tofile=PLAN_FILENAME,
    )
    return "".join(diff_lines), None


def format_review_summary(result: Dict[str, Any]) -> str:
    """Formats a concise human-readable summary of a `validate_plan_review()` result."""
    counts = result.get("status_counts", {})
    lines = [
        f"Plan Review Path:     {result.get('review_path')}",
        f"Plan Review SHA-256:  {result.get('review_sha256') or '(missing)'}",
        f"Plan Revision:        {result.get('plan_revision') if result.get('plan_revision') is not None else '(unknown)'}",
        f"Review Decision:      {result.get('decision') or '(missing)'}",
        f"Current Plan SHA-256: {result.get('current_plan_sha256') or '(unknown)'}",
        f"Current IAD SHA-256:  {result.get('current_iad_sha256') or '(unknown)'}",
        (
            "Comments:             "
            f"OPEN={counts.get('OPEN', 0)}, "
            f"ADDRESSED={counts.get('ADDRESSED', 0)}, "
            f"RESOLVED={counts.get('RESOLVED', 0)}, "
            f"WONTFIX={counts.get('WONTFIX', 0)}, "
            f"DEFERRED={counts.get('DEFERRED', 0)}"
        ),
        f"Ready for TTY Approval: {'YES' if result.get('ok') else 'NO'}",
    ]
    for warn in result.get("warnings", []):
        lines.append(f"Warning: {warn}")
    for err in result.get("errors", []):
        lines.append(f"Error: {err}")
    return "\n".join(lines)


def _atomic_write_utf8(path: Path, content: str, label: str) -> Optional[str]:
    sym_err = _validate_non_symlink(path, label)
    if sym_err:
        return sym_err
    mode = 0o600
    if path.exists():
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
        except OSError:
            mode = 0o600
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)
            tf.write(content)
            tf.flush()
            os.fsync(tf.fileno())
        os.chmod(str(tmp_path), mode)
        os.replace(str(tmp_path), str(path))
        return None
    except OSError as exc:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        return f"ERR_PLAN_REVIEW_WRITE_FAILED: Cannot write {label} '{path}': {exc}"


def render_plan_review(parsed: Dict[str, Any]) -> str:
    """Renders a parsed `plan_review.md` structure back to canonical Markdown."""
    header = parsed["header"]
    lines = ["# Plan Review", ""]
    for key in REQUIRED_HEADER_KEYS:
        val = header.get(key, "")
        if key == "Plan Revision":
            lines.append(f"- **{key}**: {val}")
        else:
            lines.append(f"- **{key}**: `{val}`")
    lines.extend(["", "## Summary", parsed.get("summary", "").strip() or "Optional overall feedback.", "", "## Comments"])
    comments = parsed.get("comments", [])
    if not comments:
        lines.append("- None")
    else:
        for c in comments:
            lines.extend(["", f"### {c['id']}"])
            lines.append(f"- **Status**: `{c['status']}`")
            lines.append(f"- **Type**: `{c['type']}`")
            lines.append(f"- **Severity**: `{c['severity']}`")
            lines.append(f"- **Target**: `{c['target']}`")
            if c.get("quote"):
                lines.append(f"- **Quote**: `{c['quote']}`")
            lines.append(f"- **Plan Revision**: {c['plan_revision']}")
            lines.append(f"- **Author**: `{c['author']}`")
            lines.append(f"- **Comment**: {c['comment']}")
            if c.get("agent_response"):
                lines.append(f"- **Agent Response**: {c['agent_response']}")
            if c.get("resolution"):
                lines.append(f"- **Resolution**: {c['resolution']}")
    lines.append("")
    return "\n".join(lines)


def _now_utc_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def upsert_comment(
    work_dir: Path,
    repo_root: Path,
    *,
    comment_id: Optional[str] = None,
    target: Optional[str] = None,
    comment_type: Optional[str] = None,
    severity: Optional[str] = None,
    author: Optional[str] = None,
    comment_text: Optional[str] = None,
    quote: Optional[str] = None,
    status: Optional[str] = None,
    agent_response: Optional[str] = None,
    resolution: Optional[str] = None,
    expected_review_sha256: Optional[str] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Creates or updates a comment in `plan_review.md` with optimistic concurrency."""
    path_err = _validate_work_paths(work_dir, repo_root)
    if path_err:
        return None, path_err
    review_path = work_dir / REVIEW_FILENAME
    text, read_err = _safe_read_utf8(review_path, REVIEW_FILENAME)
    if read_err or text is None:
        return None, read_err or f"ERR_PLAN_REVIEW_MISSING: Missing '{review_path}'."
    curr_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if expected_review_sha256 and expected_review_sha256 != curr_sha:
        return None, "ERR_CONFLICT: plan_review.md was modified concurrently; reload and retry."
    parsed, parse_errs = parse_plan_review(text)
    if parse_errs or parsed is None:
        return None, "; ".join(parse_errs) if parse_errs else "ERR_PLAN_REVIEW_MALFORMED"

    comments = parsed["comments"]
    existing = next((c for c in comments if c["id"] == comment_id), None) if comment_id else None
    if comment_id and existing is None:
        return None, f"ERR_COMMENT_NOT_FOUND: Comment '{comment_id}' does not exist."

    if existing is None:
        if not target or not _is_valid_target_syntax(target):
            return None, "ERR_INVALID_TARGET: Valid target is required."
        if comment_type not in VALID_COMMENT_TYPES:
            return None, f"ERR_INVALID_TYPE: Type must be one of {sorted(VALID_COMMENT_TYPES)}."
        if severity not in VALID_COMMENT_SEVERITIES:
            return None, f"ERR_INVALID_SEVERITY: Severity must be one of {sorted(VALID_COMMENT_SEVERITIES)}."
        if not comment_text or not comment_text.strip():
            return None, "ERR_INVALID_COMMENT: Comment text must not be empty."
        max_num = 0
        for c in comments:
            try:
                max_num = max(max_num, int(c["id"].split("-")[1]))
            except (IndexError, ValueError):
                pass
        new_id = f"C-{max_num + 1:03d}"
        new_status = status if status in VALID_COMMENT_STATUSES else "OPEN"
        entry: Dict[str, Any] = {
            "id": new_id,
            "status": new_status,
            "type": comment_type,
            "severity": severity,
            "target": target.strip(),
            "quote": (quote or "").strip(),
            "plan_revision": parsed["plan_revision"],
            "author": (author or "human").strip(),
            "comment": comment_text.strip(),
            "agent_response": (agent_response or "").strip(),
            "resolution": (resolution or "").strip(),
        }
        comments.append(entry)
        result_comment = entry
    else:
        if status is not None:
            if status not in VALID_COMMENT_STATUSES:
                return None, f"ERR_INVALID_STATUS: Status must be one of {sorted(VALID_COMMENT_STATUSES)}."
            existing["status"] = status
        if agent_response is not None:
            existing["agent_response"] = agent_response.strip()
        if resolution is not None:
            existing["resolution"] = resolution.strip()
        if comment_text is not None and comment_text.strip():
            existing["comment"] = comment_text.strip()
        result_comment = existing

    parsed["header"]["Updated UTC"] = _now_utc_iso()
    rendered = render_plan_review(parsed)
    write_err = _atomic_write_utf8(review_path, rendered, REVIEW_FILENAME)
    if write_err:
        return None, write_err
    new_sha = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
    return {"comment": result_comment, "review_sha256": new_sha}, None


def update_review_decision(
    work_dir: Path,
    repo_root: Path,
    *,
    decision: str,
    reviewer: Optional[str] = None,
    summary: Optional[str] = None,
    expected_review_sha256: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Updates Review Decision (and optional Reviewer/Summary) in `plan_review.md`."""
    if decision not in VALID_DECISIONS:
        return None, f"ERR_INVALID_DECISION: Decision must be one of {sorted(VALID_DECISIONS)}."
    path_err = _validate_work_paths(work_dir, repo_root)
    if path_err:
        return None, path_err
    review_path = work_dir / REVIEW_FILENAME
    text, read_err = _safe_read_utf8(review_path, REVIEW_FILENAME)
    if read_err or text is None:
        return None, read_err or f"ERR_PLAN_REVIEW_MISSING: Missing '{review_path}'."
    curr_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if expected_review_sha256 and expected_review_sha256 != curr_sha:
        return None, "ERR_CONFLICT: plan_review.md was modified concurrently; reload and retry."
    parsed, parse_errs = parse_plan_review(text)
    if parse_errs or parsed is None:
        return None, "; ".join(parse_errs) if parse_errs else "ERR_PLAN_REVIEW_MALFORMED"

    parsed["header"]["Review Decision"] = decision
    if reviewer is not None and reviewer.strip():
        parsed["header"]["Reviewer"] = reviewer.strip()
    if summary is not None:
        parsed["summary"] = summary.strip()
    parsed["header"]["Updated UTC"] = _now_utc_iso()
    rendered = render_plan_review(parsed)
    write_err = _atomic_write_utf8(review_path, rendered, REVIEW_FILENAME)
    if write_err:
        return None, write_err
    return hashlib.sha256(rendered.encode("utf-8")).hexdigest(), None


def _resolve_repo_and_work_dir(repo_root_arg: Optional[str], branch_slug_arg: Optional[str]) -> Tuple[Path, Path]:
    repo_root = Path(repo_root_arg).resolve() if repo_root_arg else Path(get_git_root()).resolve()
    branch_slug = branch_slug_arg
    if not branch_slug:
        raw_branch, _ = get_git_branch(repo_root)
        branch_slug = raw_branch.replace("/", "-") if raw_branch else "default"
    return repo_root, repo_root / "ai" / "work" / branch_slug


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Interactive File-Based Implementation Plan Review Tool (Engineering Platform v2.3.0)"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def _add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--repo-root", type=str, default=None, help="Repository root path")
        p.add_argument("--branch-slug", type=str, default=None, help="Branch slug for ai/work/<branch-slug>/")

    p_init = sub.add_parser("init", help="Create plan_review.md bound to current plan/IAD hashes (never overwrites)")
    p_rebind = sub.add_parser("rebind", help="Re-bind existing plan_review.md to current plan/IAD hashes and increment revision")
    _add_common(p_rebind)
    _add_common(p_init)
    p_init.add_argument("--reviewer", type=str, default="", help="Initial Reviewer field value")

    p_check = sub.add_parser("check", help="Read-only validation of plan_review.md against current plan/IAD")
    _add_common(p_check)
    p_check.add_argument("--json", action="store_true", help="Emit JSON output")

    p_sum = sub.add_parser("summary", help="Read-only human-readable plan review summary")
    _add_common(p_sum)

    p_snap = sub.add_parser("snapshot", help="Archive current plan.md to reviews/plan-rev-<NNN>.md (never overwrites)")
    _add_common(p_snap)

    p_diff = sub.add_parser("diff", help="Read-only unified diff between an archived plan snapshot and plan.md")
    _add_common(p_diff)
    p_diff.add_argument("--from", dest="from_rev", type=int, default=None, help="Snapshot revision number (defaults to latest)")

    p_ui = sub.add_parser("ui", help="Launch host-independent localhost interactive plan review UI")
    _add_common(p_ui)
    p_ui.add_argument("--port", type=int, default=0, help="Localhost port (default: ephemeral 0)")
    p_ui.add_argument("--no-open", action="store_true", help="Do not automatically open browser")
    p_ui.add_argument("--ttl-seconds", type=int, default=3600, help="Session TTL in seconds (default: 3600)")
    p_ui.add_argument(
        "--bootstrap-ttl-seconds",
        type=int,
        default=60,
        help="Single-use browser bootstrap TTL in seconds (5-300, default: 60)",
    )

    args = parser.parse_args(argv)
    repo_root, work_dir = _resolve_repo_and_work_dir(args.repo_root, args.branch_slug)

    if args.command == "init":
        created, err = init_plan_review(work_dir, repo_root, reviewer=args.reviewer)
        if err:
            print(f"Error: {err}", file=sys.stderr)
            return 1
        print(f"Created plan review: {created}")
        return 0

    if args.command == "check":
        res = validate_plan_review(work_dir, repo_root, require_ready=True)
        if args.json:
            payload = {k: v for k, v in res.items() if k != "parsed"}
            print(json.dumps(payload, indent=2))
        else:
            print(format_review_summary(res))
        return int(res["exit_code"])

    if args.command == "summary":
        res = validate_plan_review(work_dir, repo_root, require_ready=True)
        print(format_review_summary(res))
        return int(res["exit_code"])

    if args.command == "snapshot":
        created, err = snapshot_plan(work_dir, repo_root)
        if err:
            print(f"Error: {err}", file=sys.stderr)
            return 1
        print(f"Created plan snapshot: {created}")
        return 0

    if args.command == "diff":
        diff_text, err = diff_plan_snapshot(work_dir, repo_root, revision=args.from_rev)
        if err:
            print(f"Error: {err}", file=sys.stderr)
            return 1
        if diff_text:
            print(diff_text, end="")
        else:
            print("(No differences between snapshot and current plan.md)")
        return 0

    if args.command == "rebind":
        rebound, err = rebind_plan_review(work_dir, repo_root)
        if err:
            print(f"Error: {err}", file=sys.stderr)
            return 1
        print(f"Re-bound plan review: {rebound}")
        return 0

    if args.command == "ui":
        from scripts.review_plan_ui import (
            MAX_BOOTSTRAP_TTL_SECONDS,
            MIN_BOOTSTRAP_TTL_SECONDS,
            start_review_server,
        )

        if args.bootstrap_ttl_seconds < MIN_BOOTSTRAP_TTL_SECONDS or args.bootstrap_ttl_seconds > MAX_BOOTSTRAP_TTL_SECONDS:
            print(
                f"Error: --bootstrap-ttl-seconds must be between {MIN_BOOTSTRAP_TTL_SECONDS} and {MAX_BOOTSTRAP_TTL_SECONDS}.",
                file=sys.stderr,
            )
            return 2

        return start_review_server(
            work_dir,
            repo_root,
            port=args.port,
            open_browser=not args.no_open,
            ttl_seconds=args.ttl_seconds,
            bootstrap_ttl_seconds=args.bootstrap_ttl_seconds,
        )

    print(f"Error: Unknown command '{args.command}'", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
