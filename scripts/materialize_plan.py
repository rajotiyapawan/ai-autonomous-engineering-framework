# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Engineering Platform v2.1.0 — Plan Materializer Engine (Phase 2)

Parses an approved Markdown implementation plan (from chat or artifact),
validates Category A/B/C/D metadata, Allowed/Forbidden file boundaries,
DAG dependencies, security invariants, and path traversal protections,
and materializes canonical subtask directories and `plan.md` files
for TaskScheduler execution.
"""

import argparse
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

BRANCH_SLUG_REGEX = re.compile(r'^[a-zA-Z0-9_-]{1,128}$')
SUBTASK_ID_REGEX = re.compile(r'^[a-zA-Z0-9_-]{1,64}$')

# Matches ### Subtask st-id (Title) or ### st-id (Title) or ### Subtask st-id
SUBTASK_HEADER_REGEX = re.compile(
    r'^###\s+(?:Subtask\s+)?([^\s\(]+)(?:\s*\((.*?)\))?$', re.IGNORECASE
)

# Matches markdown file links: - `[NEW]` [Filename](file:///path/to/file) or similar
FILE_LINK_REGEX = re.compile(
    r'\[(?:NEW|MODIFY|DELETE)\]\s*\[(.*?)\]\((?:file:///|https?://)?([^#\)]+)',
    re.IGNORECASE
)


class PlanMaterializerError(ValueError):
    """
    Raised when plan materialization fails closed due to parsing,
    validation, security, or collision invariants.
    """
    pass


def find_repo_root(start_path: Optional[Path] = None) -> Path:
    """
    Discovers repository root directory walking upward from start_path.
    """
    curr = (start_path or Path.cwd()).resolve()
    for p in [curr] + list(curr.parents):
        if (p / ".git").exists():
            return p
    return curr


def validate_branch_slug(branch_slug: str) -> str:
    """
    Validates branch slug format.
    """
    if not branch_slug or not isinstance(branch_slug, str):
        raise PlanMaterializerError("ERR_BRANCH_SLUG_INVALID: Authoritative branch_slug is required.")
    slug = branch_slug.strip()
    if not BRANCH_SLUG_REGEX.match(slug):
        raise PlanMaterializerError(
            f"ERR_BRANCH_SLUG_INVALID: Branch slug '{slug}' contains invalid characters, whitespace, or exceeds 128 chars limit."
        )
    return slug


def validate_subtask_id(st_id: str) -> str:
    """
    Validates subtask ID format and path traversal.
    """
    if not st_id or not isinstance(st_id, str):
        raise PlanMaterializerError("ERR_SUBTASK_ID_INVALID: Subtask ID cannot be empty.")
    clean_id = st_id.strip()
    if ".." in clean_id or "/" in clean_id or "\\" in clean_id:
        raise PlanMaterializerError(
            f"ERR_PATH_TRAVERSAL_ATTEMPT: Subtask ID '{clean_id}' contains path traversal sequence or slashes."
        )
    if not SUBTASK_ID_REGEX.match(clean_id):
        raise PlanMaterializerError(
            f"ERR_SUBTASK_ID_INVALID: Subtask ID '{clean_id}' is invalid. Must match [a-zA-Z0-9_-]{{1,64}}."
        )
    return clean_id


def sanitize_file_path(raw_path: str) -> str:
    """
    Sanitizes and normalizes file path, rejecting path traversal attempts.
    """
    if not raw_path or not isinstance(raw_path, str):
        return ""

    clean = raw_path.strip("`\"' \t\r\n")
    if not clean:
        return ""

    if ".." in clean:
        raise PlanMaterializerError(
            f"ERR_PATH_TRAVERSAL_ATTEMPT: Path '{clean}' contains path traversal sequence '..'."
        )

    # Remove leading list markers if present
    clean = re.sub(r'^[-\*•]\s*', '', clean).strip("`\"' \t\r\n")

    # Convert Windows backslashes
    norm = clean.replace("\\", "/").strip("/")

    # Strip URI prefix if any remaining
    if norm.startswith("file:/"):
        norm = re.sub(r'^file:/+', '', norm)

    # Normalize glob endings
    if norm.endswith("/**"):
        norm = os.path.normpath(norm[:-3]).replace("\\", "/") + "/**"
    elif norm.endswith("/*"):
        norm = os.path.normpath(norm[:-2]).replace("\\", "/") + "/*"
    else:
        norm = os.path.normpath(norm).replace("\\", "/")

    return norm


def check_dependency_cycles(subtasks: Dict[str, Dict[str, Any]]) -> None:
    """
    Validates that subtask dependencies exist and form a DAG without cycles or self-dependencies.
    """
    subtask_ids = set(subtasks.keys())

    for st_id, info in subtasks.items():
        deps = info.get("depends_on", [])
        for dep in deps:
            if dep == st_id:
                raise PlanMaterializerError(
                    f"ERR_DEPENDENCY_CYCLE: Subtask '{st_id}' cannot depend on itself."
                )
            if dep not in subtask_ids:
                raise PlanMaterializerError(
                    f"ERR_INVALID_DEPENDENCY: Subtask '{st_id}' references undeclared dependency '{dep}'."
                )

    # Cycle detection via DFS
    visited: Set[str] = set()
    rec_stack: Set[str] = set()

    def dfs(node: str) -> None:
        visited.add(node)
        rec_stack.add(node)
        for neighbor in subtasks.get(node, {}).get("depends_on", []):
            if neighbor not in visited:
                dfs(neighbor)
            elif neighbor in rec_stack:
                raise PlanMaterializerError(
                    f"ERR_DEPENDENCY_CYCLE: Dependency cycle detected involving subtask '{node}' and '{neighbor}'."
                )
        rec_stack.remove(node)

    for st_id in subtasks.keys():
        if st_id not in visited:
            dfs(st_id)


def parse_plan_markdown(plan_content: str) -> Dict[str, Dict[str, Any]]:
    """
    Parses Markdown plan content into structured subtask metadata dictionary.
    """
    lines = plan_content.splitlines()

    has_proposed_changes = any(
        l.strip().lower().startswith("## proposed changes") for l in lines
    )

    subtasks: Dict[str, Dict[str, Any]] = {}
    current_subtask_id: Optional[str] = None
    current_subtask_data: Optional[Dict[str, Any]] = None
    current_list_field: Optional[str] = None

    for line in lines:
        line_s = line.strip()
        if not line_s:
            continue

        # Check for subtask header
        m_head = SUBTASK_HEADER_REGEX.match(line_s)
        if m_head:
            st_id_raw = m_head.group(1)
            title = (m_head.group(2) or "").strip()

            st_id = validate_subtask_id(st_id_raw)
            if st_id in subtasks:
                raise PlanMaterializerError(
                    f"ERR_DUPLICATE_SUBTASK_ID: Duplicate subtask ID '{st_id}' found in plan."
                )

            current_subtask_id = st_id
            current_subtask_data = {
                "task_id": st_id,
                "title": title or f"Subtask {st_id}",
                "category": "Category A (Independent)",
                "depends_on": [],
                "allowed_files": [],
                "forbidden_files": [],
                "workspace_isolation": "Git worktree",
                "verification_commands": [],
                "goal": title or f"Subtask goal for {st_id}"
            }
            subtasks[st_id] = current_subtask_data
            current_list_field = None
            continue

        # Top-level ## sections outside known subtask sub-headers terminate the active subtask block
        if line_s.startswith("## ") and not line_s.startswith("### "):
            header_title = line_s[3:].strip().lower()
            subtask_subheaders = {
                "goal",
                "category",
                "depends on",
                "prerequisites",
                "allowed files",
                "forbidden files",
                "workspace isolation",
                "workspace isolation strategy",
                "verification commands",
                "verification command",
            }
            if header_title not in subtask_subheaders:
                current_subtask_id = None
                current_subtask_data = None
                current_list_field = None
                continue

        if not current_subtask_data:
            # Check strategy/classification section for fallback definitions
            if line_s.startswith("- `") or line_s.startswith("• `") or line_s.startswith("- **") or line_s.startswith("• **"):
                m_class = re.search(r'`([a-zA-Z0-9_-]+)`\s*:\s*(Category\s+[ABCD](?:\s*\([^)]*\))?)', line_s, re.IGNORECASE)
                if m_class:
                    c_id = m_class.group(1)
                    c_cat = m_class.group(2)
                    if c_id in subtasks:
                        subtasks[c_id]["category"] = c_cat
            continue

        # Inside subtask block
        line_lower = line_s.lower()
        stripped_bullet_lower = line_lower.lstrip("-*• \t")

        # Check Goal
        if stripped_bullet_lower.startswith("goal:") or line_lower in ["## goal", "### goal"]:
            goal_val = line_s.split(":", 1)[1].strip("*-`| ") if ":" in line_s else ""
            if goal_val and goal_val.lower() not in ["none", "n/a", "nil"]:
                current_subtask_data["goal"] = goal_val
                current_list_field = None
            else:
                current_list_field = "goal"
            continue

        # Check Category
        if "category:" in line_lower or line_lower in ["## category", "### category"]:
            cat_val = line_s.split(":", 1)[1].strip("*-`| ") if ":" in line_s else ""
            if cat_val:
                current_subtask_data["category"] = cat_val
                current_list_field = None
            else:
                current_list_field = "category"
            continue

        # Check Depends On / Prerequisites
        if "depends on:" in line_lower or "prerequisites:" in line_lower or line_lower in ["## depends on", "### depends on", "## prerequisites", "### prerequisites"]:
            dep_val = line_s.split(":", 1)[1].strip("*-`| ") if ":" in line_s else ""
            if dep_val:
                if dep_val.lower() not in ["none", "n/a", "no dependencies", "nil"]:
                    tokens = [t.strip("`* ") for t in dep_val.split(",") if t.strip("`* ")]
                    for tok in tokens:
                        m_tok = re.search(r'\b([a-zA-Z0-9_-]+)\b', tok)
                        if m_tok:
                            dep_id = m_tok.group(1)
                            if dep_id.lower() not in ["none", "n/a", "nil"] and dep_id not in current_subtask_data["depends_on"]:
                                current_subtask_data["depends_on"].append(dep_id)
                current_list_field = None
            else:
                current_list_field = "depends_on"
            continue

        # Check Workspace Isolation
        if "workspace isolation" in line_lower:
            iso_val = line_s.split(":", 1)[1].strip("*-`| ") if ":" in line_s else ""
            if iso_val:
                current_subtask_data["workspace_isolation"] = iso_val
                current_list_field = None
            else:
                current_list_field = "workspace_isolation"
            continue

        # Check Allowed Files header
        if "allowed files:" in line_lower or line_lower in ["## allowed files", "### allowed files"]:
            val = line_s.split(":", 1)[1].strip() if ":" in line_s else ""
            if val and val.lower() not in ["none", "n/a", "nil"]:
                norm_p = sanitize_file_path(val)
                if norm_p and norm_p not in current_subtask_data["allowed_files"]:
                    current_subtask_data["allowed_files"].append(norm_p)
            current_list_field = "allowed_files"
            continue

        # Check Forbidden Files header
        if "forbidden files:" in line_lower or line_lower in ["## forbidden files", "### forbidden files"]:
            val = line_s.split(":", 1)[1].strip() if ":" in line_s else ""
            if val and val.lower() not in ["none", "n/a", "nil"]:
                norm_p = sanitize_file_path(val)
                if norm_p and norm_p not in current_subtask_data["forbidden_files"]:
                    current_subtask_data["forbidden_files"].append(norm_p)
            current_list_field = "forbidden_files"
            continue

        # Check Verification Commands header
        if "verification commands:" in line_lower or line_lower in ["## verification commands", "### verification commands"]:
            val = line_s.split(":", 1)[1].strip() if ":" in line_s else ""
            if val and val.lower() not in ["none", "n/a", "nil"]:
                cmd_clean = val.strip("` ")
                if cmd_clean and cmd_clean not in current_subtask_data["verification_commands"]:
                    current_subtask_data["verification_commands"].append(cmd_clean)
            current_list_field = "verification_commands"
            continue

        # Check markdown file links
        m_link = FILE_LINK_REGEX.search(line_s)
        if m_link:
            raw_link_path = m_link.group(2)
            norm_link = sanitize_file_path(raw_link_path)
            if norm_link and norm_link not in current_subtask_data["allowed_files"]:
                current_subtask_data["allowed_files"].append(norm_link)
            continue

        # Bullet or indented list items
        if line_s.startswith("-") or line_s.startswith("*") or line_s.startswith("•") or current_list_field is not None:
            item_text = line_s.lstrip("-*• \t").strip()
            if not item_text:
                continue

            if current_list_field == "goal":
                if item_text.lower() not in ["none", "n/a", "nil"]:
                    current_subtask_data["goal"] = item_text
                current_list_field = None
            elif current_list_field == "category":
                if item_text.lower() not in ["none", "n/a", "nil"]:
                    current_subtask_data["category"] = item_text.strip("*-`| ")
                current_list_field = None
            elif current_list_field == "depends_on":
                if item_text.lower() not in ["none", "n/a", "no dependencies", "nil"]:
                    tokens = [t.strip("`* ") for t in item_text.split(",") if t.strip("`* ")]
                    for tok in tokens:
                        m_tok = re.search(r'\b([a-zA-Z0-9_-]+)\b', tok)
                        if m_tok:
                            dep_id = m_tok.group(1)
                            if dep_id.lower() not in ["none", "n/a", "nil"] and dep_id not in current_subtask_data["depends_on"]:
                                current_subtask_data["depends_on"].append(dep_id)
            elif current_list_field == "workspace_isolation":
                if item_text.lower() not in ["none", "n/a", "nil"]:
                    current_subtask_data["workspace_isolation"] = item_text.strip("*-`| ")
                current_list_field = None
            elif current_list_field == "allowed_files":
                if item_text.lower() not in ["none", "n/a", "nil"]:
                    norm_p = sanitize_file_path(item_text)
                    if norm_p and norm_p not in current_subtask_data["allowed_files"]:
                        current_subtask_data["allowed_files"].append(norm_p)
            elif current_list_field == "forbidden_files":
                if item_text.lower() not in ["none", "n/a", "nil"]:
                    norm_p = sanitize_file_path(item_text)
                    if norm_p and norm_p not in current_subtask_data["forbidden_files"]:
                        current_subtask_data["forbidden_files"].append(norm_p)
            elif current_list_field == "verification_commands":
                cmd_clean = item_text.strip("` ")
                if cmd_clean and cmd_clean not in current_subtask_data["verification_commands"]:
                    current_subtask_data["verification_commands"].append(cmd_clean)

    if not subtasks:
        if not has_proposed_changes:
            raise PlanMaterializerError("ERR_PLAN_MALFORMED: Markdown plan is missing '## Proposed Changes' section.")
        raise PlanMaterializerError("ERR_PLAN_INVALID: No valid '### Subtask <id>' sections discovered in plan.")

    # Validate each subtask metadata
    for st_id, info in subtasks.items():
        if not info["allowed_files"]:
            raise PlanMaterializerError(
                f"ERR_SUBTASK_ALLOWED_FILES_MISSING: Subtask '{st_id}' must specify at least one allowed file."
            )

        if not info["verification_commands"]:
            first_file = info["allowed_files"][0]
            info["verification_commands"].append(
                f"python3 -c \"from pathlib import Path; assert Path('{first_file}').exists()\""
            )

    check_dependency_cycles(subtasks)
    return subtasks


def materialize_plan(
    plan_file: Path,
    branch_slug: str,
    repo_root: Optional[Path] = None,
    output_dir: Optional[Path] = None,
    overwrite: bool = False
) -> Dict[str, Any]:
    """
    Main entrypoint to materialize an approved implementation plan file into
    subtask plan directories.
    """
    plan_path = Path(plan_file).resolve()
    if not plan_path.exists() or not plan_path.is_file():
        raise PlanMaterializerError(f"ERR_PLAN_NOT_FOUND: Plan file '{plan_file}' does not exist or is not a file.")

    clean_branch = validate_branch_slug(branch_slug)
    root = (repo_root or find_repo_root(plan_path)).resolve()

    if output_dir is not None:
        subtasks_dir = Path(output_dir).resolve()
    else:
        subtasks_dir = root / "ai" / "work" / clean_branch / "subtasks"

    plan_content = plan_path.read_text(encoding="utf-8")
    parsed_subtasks = parse_plan_markdown(plan_content)

    # Collision Check before creating any directory
    for st_id in parsed_subtasks.keys():
        st_dir = subtasks_dir / st_id
        st_plan_file = st_dir / "plan.md"
        if st_plan_file.exists() and not overwrite:
            raise PlanMaterializerError(
                f"ERR_SUBTASK_COLLISION: Subtask plan '{st_plan_file}' already exists and overwrite is False."
            )

    subtasks_dir.mkdir(parents=True, exist_ok=True)
    materialized_ids = []

    for st_id, info in parsed_subtasks.items():
        st_dir = subtasks_dir / st_id
        st_dir.mkdir(parents=True, exist_ok=True)
        st_plan_file = st_dir / "plan.md"

        allowed_str = "\n".join(f"- `{p}`" for p in info["allowed_files"])
        forbidden_str = "\n".join(f"- `{p}`" for p in info["forbidden_files"]) if info["forbidden_files"] else "- None"
        deps_str = "\n".join(f"- {d}" for d in info["depends_on"]) if info["depends_on"] else "- None"
        ver_cmds_str = "\n".join(f"- `{cmd}`" for cmd in info["verification_commands"])

        subtask_md = f"""# Subtask Plan - {st_id}

## Goal
{info['goal']}

## Category
{info['category']}

## Depends On
{deps_str}

## Allowed Files
{allowed_str}

## Forbidden Files
{forbidden_str}

## Workspace Isolation Strategy
{info['workspace_isolation']}

## Verification Commands
{ver_cmds_str}
"""
        st_plan_file.write_text(subtask_md, encoding="utf-8")
        materialized_ids.append(st_id)

    return {
        "success": True,
        "branch_slug": clean_branch,
        "subtasks_dir": str(subtasks_dir),
        "materialized_subtasks": materialized_ids,
        "parsed_metadata": parsed_subtasks
    }


def main(argv=None):
    """
    CLI entry point for Plan Materializer Engine.
    """
    parser = argparse.ArgumentParser(description="Plan Materializer Engine (Phase 2)")
    parser.add_argument("--plan-file", required=True, help="Path to input implementation plan Markdown file")
    parser.add_argument("--branch", required=True, help="Target branch slug (e.g., test-feature-slug)")
    parser.add_argument("--repo-root", default=None, help="Repository root directory")
    parser.add_argument("--output-dir", default=None, help="Custom output subtasks directory")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing subtask plans if present")

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    try:
        res = materialize_plan(
            plan_file=Path(args.plan_file),
            branch_slug=args.branch,
            repo_root=Path(args.repo_root) if args.repo_root else None,
            output_dir=Path(args.output_dir) if args.output_dir else None,
            overwrite=args.overwrite
        )
        logger.info(f"Plan materialized successfully: {res['materialized_subtasks']}")
        print(f"Plan materialized successfully: {res['materialized_subtasks']}")
    except Exception as e:
        logger.error(f"Plan materialization failed: {e}")
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
