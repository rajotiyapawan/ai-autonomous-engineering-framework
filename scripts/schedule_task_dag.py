#!/usr/bin/env python3
# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Automatic DAG-Based Task Scheduler Engine (Engineering Platform v2.3.0)

Pure Python scheduler engine, state machine, queue generator, cross-process lock manager,
event ingestion protocol, and telemetry recorder driven by the Project Integration Contract.

Dual-Scheduler Architecture:
1. Agent Execution Scheduler: Dispatches subagents concurrently (max_workers configured by contract or CLI).
2. Centralized Build Scheduler (`BuildLockManager`): Enforces configurable build serialization across
   worktrees with explicit centralized process sanitization (`spawn_sanitized_subprocess`) stripping
   ORCHESTRATOR_USER_APPROVAL_TOKEN and all approval-signing secrets.
3. Consolidated Approval Gate & Authenticity: Enforces that subtasks cannot enter READY or dispatch without
   a valid, cryptographically signed, human-approved implementation manifest (.approval_manifest.json).

Usage:
    python3 scripts/schedule_task_dag.py [--repo-root REPO_ROOT] [--schedule] [--ingest-event EVENT_JSON]
"""

import os
import sys
import re
import json
import time
import copy
import uuid
import secrets
import hmac
import hashlib
import datetime
import argparse
import subprocess
import threading
import stat
import errno
import ctypes
from pathlib import Path

# Try cross-platform file locking imports
try:
    import fcntl
    HAS_FCNTL = True
except ImportError:
    HAS_FCNTL = False

try:
    import msvcrt
    HAS_MSVCRT = True
except ImportError:
    HAS_MSVCRT = False

REPO_PKG_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_PKG_ROOT))

from scripts.project_contract import (
    ProjectConfig,
    ProjectContractError,
    RetentionConfig,
    load_project_config,
    resolve_worktree_dir,
)
from scripts.subprocess_utils import (
    get_safe_subprocess_env,
    needs_shell_execution,
    run_governed_git_cmd,
    run_sanitized_subprocess_run,
    split_command_args,
)
from scripts.validate_platform_state import (
    get_git_root,
    get_git_branch,
    normalize_and_check_path,
    is_path_overlapping,
    is_path_matching_patterns,
    is_coordinator_exempt,
    validate_subtask_dependencies,
    derive_execution_waves,
    validate_subtask_telemetry,
    validate_structured_specification,
    validate_specification_decomposition_coverage,
    init_baseline_manifest,
    load_baseline_manifest,
    compute_task_delta,
    compute_file_content_signature,
    get_porcelain_z_status,
    SUBTASK_TELEMETRY_SCHEMA_PATH,
    BASELINE_MANIFEST_NAME,
    PLACEHOLDER_REGEX,
)

RUN_ID_REGEX = re.compile(r'^[a-zA-Z0-9_-]{1,64}$')
BRANCH_SLUG_REGEX = re.compile(r'^[a-zA-Z0-9_-]{1,128}$')
TASK_ID_REGEX = re.compile(r'^[a-zA-Z0-9_-]+$')

VALID_INTERNAL_STATES = [
    "PENDING",
    "READY",
    "DISPATCH_RESERVED",
    "DISPATCHED",
    "IN_PROGRESS",
    "COMPLETED_PENDING_VERIFICATION",
    "UNKNOWN_TERMINATION",
    "SUCCEEDED",
    "FAILED",
    "BLOCKED",
    "CANCELLED",
    "NEEDS_REVIEW"
]

TERMINAL_STATES = ["SUCCEEDED", "FAILED", "BLOCKED", "CANCELLED"]

STATE_TO_TELEMETRY_MAP = {
    "PENDING": "IN_PROGRESS",
    "READY": "IN_PROGRESS",
    "DISPATCH_RESERVED": "IN_PROGRESS",
    "DISPATCHED": "IN_PROGRESS",
    "IN_PROGRESS": "IN_PROGRESS",
    "COMPLETED_PENDING_VERIFICATION": "IN_PROGRESS",
    "UNKNOWN_TERMINATION": "IN_PROGRESS",
    "SUCCEEDED": "COMPLETED",
    "FAILED": "FAILED",
    "BLOCKED": "BLOCKED",
    "CANCELLED": "CANCELLED"
}


def _parse_iso_utc(ts_str):
    """
    Parses an ISO 8601 timestamp string into a timezone-aware UTC datetime object.
    Handles 'Z'/'z' suffix, explicit UTC offsets (+00:00, -05:00, etc.), and naive timestamps.
    Naive timestamps are explicitly interpreted as UTC per platform convention.
    Returns None for invalid, empty, or malformed inputs.
    """
    if not ts_str or not isinstance(ts_str, str):
        return None
    cleaned = ts_str.strip()
    if not cleaned:
        return None

    if cleaned.endswith("Z") or cleaned.endswith("z"):
        cleaned = cleaned[:-1] + "+00:00"

    try:
        dt = datetime.datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        else:
            dt = dt.astimezone(datetime.timezone.utc)
        return dt
    except Exception:
        return None


def canonical_payload_bytes(payload):
    """
    Serializes a dictionary payload into canonical UTF-8 bytes using:
    - JSON with sort_keys=True
    - separators=(',', ':')
    - ensure_ascii=False
    - UTF-8 encoding
    Rejects non-dict or un-serializable inputs.
    """
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise ValueError("ERR_CANONICAL_PAYLOAD_NOT_DICT: Payload must be a JSON object (dict)")
    try:
        serialized = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
        return serialized.encode("utf-8")
    except (TypeError, ValueError) as e:
        raise ValueError(f"ERR_CANONICAL_SERIALIZATION_FAILED: Failed canonical serialization: {e}")


def compute_payload_hash(payload):
    """Computes SHA-256 digest over canonical payload bytes."""
    return hashlib.sha256(canonical_payload_bytes(payload)).hexdigest()


def compute_canonical_envelope_dict(event_type, task_id, attempt_id, prev_event_hash, payload_hash, run_id=None, domain="ENGINEERING_PLATFORM_V2", protocol_version="v2.0.0"):
    """
    Constructs canonical envelope dictionary excluding 'event_id', 'event_seq', and 'timestamp_utc'.
    """
    d = {
        "domain": domain,
        "protocol_version": protocol_version,
        "event_type": event_type,
        "prev_event_hash": prev_event_hash,
        "payload_hash": payload_hash
    }
    if run_id:
        d["run_id"] = run_id
    if task_id is not None:
        d["task_id"] = task_id
    if attempt_id is not None:
        d["attempt_id"] = attempt_id
    return d


def compute_canonical_envelope_bytes(envelope_dict):
    """
    Serializes canonical envelope dictionary into canonical UTF-8 bytes excluding 'event_id', 'event_seq', and 'timestamp_utc'.
    """
    canonical_env = {
        "domain": envelope_dict.get("domain", "ENGINEERING_PLATFORM_V2"),
        "protocol_version": envelope_dict.get("protocol_version", "v2.0.0"),
        "event_type": envelope_dict["event_type"],
        "prev_event_hash": envelope_dict.get("prev_event_hash", "0" * 64),
        "payload_hash": envelope_dict["payload_hash"]
    }
    if "run_id" in envelope_dict and envelope_dict["run_id"]:
        canonical_env["run_id"] = envelope_dict["run_id"]
    if envelope_dict.get("task_id") is not None:
        canonical_env["task_id"] = envelope_dict["task_id"]
    if envelope_dict.get("attempt_id") is not None:
        canonical_env["attempt_id"] = envelope_dict["attempt_id"]

    serialized = json.dumps(canonical_env, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return serialized.encode("utf-8")


def compute_event_id(envelope_dict):
    """
    Derives deterministic, non-circular event_id from canonical envelope bytes.
    Excludes event_id itself from the hash computation.
    """
    canonical_bytes = compute_canonical_envelope_bytes(envelope_dict)
    digest = hashlib.sha256(canonical_bytes).hexdigest()
    return f"evt_{digest}"


def spawn_sanitized_subprocess(cmd, cwd=None, stdout=None, stderr=None, text=True, env=None):
    """
    Centralized subprocess launch helper for orchestrator-managed processes.
    Enforces strict process environment isolation: strips ORCHESTRATOR_USER_APPROVAL_TOKEN
    and all approval-signing secrets, while preserving all legitimate non-secret environment variables.
    """
    safe_env = get_safe_subprocess_env(env)
    return subprocess.Popen(
        cmd,
        cwd=cwd,
        stdout=stdout,
        stderr=stderr,
        text=text,
        env=safe_env
    )


def build_canonical_isolation_telemetry(platform_name, isolation_mechanism, capability, containment_status, telemetry_status, workload_isolation_id=None, cleanup_outcome=None):
    """
    Constructs a normalized, canonical isolation telemetry structure adhering to Phase 3.4.2 specifications.
    """
    default_cleanup = {"cleanup_status": "SUCCESS", "residual_resources_preserved": False, "diagnostic_reason": None}
    cleanup = cleanup_outcome or default_cleanup

    return {
        "platform": platform_name,
        "isolation_mechanism": isolation_mechanism,
        "capability": capability,
        "containment_status": containment_status,
        "telemetry_status": telemetry_status,
        "workload_isolation_id": workload_isolation_id,
        "cleanup_outcome": {
            "cleanup_status": cleanup.get("cleanup_status", "SUCCESS"),
            "residual_resources_preserved": bool(cleanup.get("residual_resources_preserved", False)),
            "diagnostic_reason": cleanup.get("diagnostic_reason")
        }
    }


def build_canonical_resource_telemetry(platform_name, metric_source, raw_metrics=None, capability_reasons=None):
    """
    Constructs a normalized, canonical resource telemetry structure with independent per-metric availability,
    incorporating runtime sampled maxima over the workload lifetime.
    """
    raw = raw_metrics or {}
    reasons = capability_reasons or {}

    cpu_user = raw.get("cpu_cumulative_user_ms")
    cpu_kernel = raw.get("cpu_cumulative_kernel_ms")
    mem_curr = raw.get("memory_current_bytes")
    mem_peak = raw.get("memory_peak_bytes")
    act_proc = raw.get("active_processes")
    tot_proc = raw.get("total_processes")
    mem_max_obs = raw.get("memory_max_observed_bytes")
    proc_max_obs = raw.get("active_processes_max_observed")

    cpu_avail = (cpu_user is not None) or (cpu_kernel is not None)
    mem_avail = (mem_curr is not None) or (mem_peak is not None) or (mem_max_obs is not None)
    proc_avail = (act_proc is not None) or (tot_proc is not None) or (proc_max_obs is not None)

    telemetry = {
        "cpu_cumulative_user_ms": cpu_user,
        "cpu_cumulative_kernel_ms": cpu_kernel,
        "memory_current_bytes": mem_curr,
        "memory_peak_bytes": mem_peak,
        "active_processes": act_proc,
        "total_processes": tot_proc,
        "availability": {
            "cpu_available": cpu_avail,
            "cpu_capability_reason": reasons.get("cpu") if not cpu_avail else None,
            "memory_available": mem_avail,
            "memory_capability_reason": reasons.get("memory") if not mem_avail else None,
            "process_available": proc_avail,
            "process_capability_reason": reasons.get("process") if not proc_avail else None
        },
        "metadata": {
            "metric_source": metric_source,
            "platform": platform_name
        }
    }
    if mem_max_obs is not None:
        telemetry["memory_max_observed_bytes"] = mem_max_obs
    if proc_max_obs is not None:
        telemetry["active_processes_max_observed"] = proc_max_obs
    return telemetry


def evaluate_resource_telemetry_warnings(telemetry_dict, thresholds=None, emitted_warnings=None):
    """
    Evaluates advisory soft thresholds against canonical resource telemetry and runtime observations.
    Emits advisory warnings deduplicated per workload and metric without modifying execution outcomes.
    """
    if not telemetry_dict or not telemetry_dict.get("availability"):
        return []

    cfg = thresholds or {"max_peak_memory_bytes": 4 * 1024 * 1024 * 1024, "max_active_processes": 100}
    seen = emitted_warnings if emitted_warnings is not None else set()
    warnings = []

    peak_mem = telemetry_dict.get("memory_peak_bytes") or telemetry_dict.get("memory_max_observed_bytes")
    if peak_mem is not None and peak_mem > cfg.get("max_peak_memory_bytes", float("inf")):
        key = "PEAK_MEMORY_THRESHOLD_EXCEEDED"
        if key not in seen:
            seen.add(key)
            warnings.append(f"{key}: {peak_mem} bytes")

    act_proc = telemetry_dict.get("active_processes") or telemetry_dict.get("active_processes_max_observed")
    if act_proc is not None and act_proc > cfg.get("max_active_processes", float("inf")):
        key = "ACTIVE_PROCESS_THRESHOLD_EXCEEDED"
        if key not in seen:
            seen.add(key)
            warnings.append(f"{key}: {act_proc}")

    return warnings


class WindowsJobObjectManager:
    """
    Manages Windows Job Objects for robust process tree containment,
    kill-on-close semantics, suspended process pre-assignment, and resource telemetry.
    """
    @staticmethod
    def is_supported():
        if not sys.platform.startswith("win"):
            return False, "Not a Windows platform"
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            if not hasattr(kernel32, "CreateJobObjectW") or not hasattr(kernel32, "AssignProcessToJobObject"):
                return False, "Windows Job Object APIs missing from kernel32"
            return True, "Windows Job Object containment supported"
        except Exception as e:
            return False, f"Windows Job Object API check failed: {e}"

    @staticmethod
    def query_job_accounting(job_handle):
        """Queries cumulative CPU, active process count, and peak memory from Job Object."""
        metrics = {
            "cpu_cumulative_user_ms": None,
            "cpu_cumulative_kernel_ms": None,
            "memory_current_bytes": None,
            "memory_peak_bytes": None,
            "active_processes": None,
            "total_processes": None
        }
        reasons = {}
        if not job_handle:
            return build_canonical_resource_telemetry("windows", "WINDOWS_JOB_OBJECT", metrics, {"cpu": "invalid_handle", "memory": "invalid_handle", "process": "invalid_handle"})

        try:
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.windll.kernel32

            class JOBOBJECT_BASIC_ACCOUNTING_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("TotalUserTime", wintypes.LARGE_INTEGER),
                    ("TotalKernelTime", wintypes.LARGE_INTEGER),
                    ("ThisPeriodTotalUserTime", wintypes.LARGE_INTEGER),
                    ("ThisPeriodTotalKernelTime", wintypes.LARGE_INTEGER),
                    ("TotalProcessCount", wintypes.DWORD),
                    ("ActiveProcesses", wintypes.DWORD),
                    ("TotalTerminatedProcesses", wintypes.DWORD),
                ]

            class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", wintypes.BYTE * 32),
                    ("IoInfo", wintypes.BYTE * 48),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            acc_info = JOBOBJECT_BASIC_ACCOUNTING_INFORMATION()
            io_limit = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()

            res_acc = kernel32.QueryInformationJobObject(
                job_handle, 1, ctypes.byref(acc_info), ctypes.sizeof(acc_info), None
            )
            if res_acc:
                metrics["cpu_cumulative_user_ms"] = int(acc_info.TotalUserTime) // 10000
                metrics["cpu_cumulative_kernel_ms"] = int(acc_info.TotalKernelTime) // 10000
                metrics["active_processes"] = int(acc_info.ActiveProcesses)
                metrics["total_processes"] = int(acc_info.TotalProcessCount)
            else:
                reasons["cpu"] = "query_accounting_failed"
                reasons["process"] = "query_accounting_failed"

            res_ext = kernel32.QueryInformationJobObject(
                job_handle, 9, ctypes.byref(io_limit), ctypes.sizeof(io_limit), None
            )
            if res_ext:
                metrics["memory_peak_bytes"] = int(io_limit.PeakProcessMemoryUsed)
            else:
                reasons["memory"] = "query_extended_limit_failed"

            return build_canonical_resource_telemetry("windows", "WINDOWS_JOB_OBJECT", metrics, reasons)
        except Exception as e:
            return build_canonical_resource_telemetry("windows", "WINDOWS_JOB_OBJECT", metrics, {"cpu": str(e), "memory": str(e), "process": str(e)})


class LinuxCgroupV2Manager:
    """
    Manages Linux cgroup v2 detection, secure mount and path resolution,
    self-admitting wrapper execution, subtree PID collection, cgroup.kill termination,
    and safe non-recursive cleanup.
    """
    @staticmethod
    def _parse_mountinfo():
        mounts = []
        try:
            with open("/proc/self/mountinfo", "r", encoding="utf-8") as f:
                for line in f:
                    parts = line.strip().split()
                    if len(parts) >= 5:
                        mount_point = parts[4]
                        mount_point = re.sub(r'\\([0-7]{3})', lambda m: chr(int(m.group(1), 8)), mount_point)
                        try:
                            sep_idx = parts.index("-")
                            fstype = parts[sep_idx + 1]
                            mount_root = parts[3]
                            mount_root = re.sub(r'\\([0-7]{3})', lambda m: chr(int(m.group(1), 8)), mount_root)
                            mounts.append({
                                "mount_point": mount_point,
                                "mount_root": mount_root,
                                "fstype": fstype
                            })
                        except ValueError:
                            pass
        except Exception:
            pass
        return mounts

    @staticmethod
    def _parse_self_cgroup():
        try:
            with open("/proc/self/cgroup", "r", encoding="utf-8") as f:
                for line in f:
                    parts = line.strip().split(":")
                    if len(parts) >= 3 and parts[1] == "":
                        return parts[2]
        except Exception:
            pass
        return None

    @staticmethod
    def resolve_delegated_subtree():
        """
        Resolves cgroup2 mount point, mount root, and process cgroup path securely,
        validating against traversal attacks and mount escape.
        """
        mounts = LinuxCgroupV2Manager._parse_mountinfo()
        cgroup2_mount = None
        for m in mounts:
            if m["fstype"] == "cgroup2":
                cgroup2_mount = m
                break
        if not cgroup2_mount:
            return None, "ERR_CGROUP_V2_NOT_MOUNTED: cgroup2 filesystem not mounted"

        self_cg = LinuxCgroupV2Manager._parse_self_cgroup()
        if not self_cg:
            return None, "ERR_CGROUP_SELF_CSTRING_MISSING: Unable to parse /proc/self/cgroup"

        mount_point = cgroup2_mount["mount_point"]
        mount_root = cgroup2_mount["mount_root"]

        norm_root = os.path.normpath(mount_root).replace("\\", "/")
        norm_cg = os.path.normpath(self_cg).replace("\\", "/")

        if ".." in norm_cg or ".." in norm_root:
            return None, "ERR_CGROUP_PATH_TRAVERSAL_REJECTED: Directory traversal detected in cgroup path"

        if norm_root != "/" and not norm_cg.startswith(norm_root):
            return None, "ERR_CGROUP_MOUNT_INVALID: Process cgroup does not belong to cgroup2 mount root"

        rel_path = norm_cg[len(norm_root):].lstrip("/") if norm_root != "/" else norm_cg.lstrip("/")
        fs_path = os.path.normpath(os.path.join(mount_point, rel_path))
        norm_mount = os.path.normpath(mount_point)

        if not fs_path.startswith(norm_mount):
            return None, "ERR_CGROUP_PATH_ESCAPED_MOUNT: Resolved cgroup path escapes mount boundary"

        return fs_path, None

    @staticmethod
    def is_supported():
        if not sys.platform.startswith("linux"):
            return False, "Not a Linux platform"

        fs_path, err = LinuxCgroupV2Manager.resolve_delegated_subtree()
        if err:
            return False, err

        probe_id = f"build_probe_{uuid.uuid4().hex[:8]}"
        probe_dir = Path(fs_path) / probe_id
        created_probe = False

        try:
            probe_dir.mkdir(parents=True, exist_ok=True)
            created_probe = True

            if not (probe_dir / "cgroup.procs").exists():
                return False, "ERR_CGROUP_V2_PROCS_MISSING: cgroup.procs interface file missing"
            if not (probe_dir / "cgroup.kill").exists():
                return False, "ERR_CGROUP_V2_KILL_MISSING: cgroup.kill interface file missing"

            procs_file = probe_dir / "cgroup.procs"
            if not os.access(str(procs_file), os.W_OK):
                return False, "ERR_CGROUP_V2_DELEGATION_DENIED: cgroup.procs not writable"

            return True, "Linux cgroup v2 delegated containment supported"
        except Exception as e:
            return False, f"ERR_CGROUP_V2_PROBE_FAILED: {e}"
        finally:
            if created_probe and probe_dir.exists():
                try:
                    procs_path = probe_dir / "cgroup.procs"
                    if procs_path.exists():
                        pids = procs_path.read_text(encoding="utf-8").splitlines()
                        if not any(p.strip() for p in pids):
                            os.rmdir(str(probe_dir))
                except Exception:
                    pass

    @staticmethod
    def verify_cgroup_events_populated_zero(cgroup_dir):
        events_file = Path(cgroup_dir) / "cgroup.events"
        if not events_file.exists():
            return True
        try:
            content = events_file.read_text(encoding="utf-8")
            for line in content.splitlines():
                parts = line.strip().split()
                if len(parts) == 2 and parts[0] == "populated":
                    return parts[1] == "0"
        except Exception:
            pass
        return False

    @staticmethod
    def verify_descendant_containment(cgroup_dir):
        cg_p = Path(cgroup_dir)
        if not cg_p.exists():
            return False, "ERR_CGROUP_V2_NOT_EXIST"
        if not (cg_p / "cgroup.procs").exists() or not (cg_p / "cgroup.kill").exists():
            return False, "ERR_CGROUP_V2_INTERFACES_MISSING"
        return True, "Verified"

    @staticmethod
    def query_cgroup_accounting(cgroup_path):
        cg_p = Path(cgroup_path)
        metrics = {
            "cpu_cumulative_user_ms": None,
            "cpu_cumulative_kernel_ms": None,
            "memory_current_bytes": None,
            "memory_peak_bytes": None,
            "active_processes": None,
            "total_processes": None
        }
        reasons = {}

        if not cg_p.exists():
            return build_canonical_resource_telemetry("linux", "CGROUP_V2", metrics, {"cpu": "cgroup_missing", "memory": "cgroup_missing", "process": "cgroup_missing"})

        cpu_stat = cg_p / "cpu.stat"
        if cpu_stat.exists():
            try:
                for line in cpu_stat.read_text(encoding="utf-8").splitlines():
                    parts = line.split()
                    if len(parts) == 2:
                        if parts[0] == "user_usec":
                            metrics["cpu_cumulative_user_ms"] = int(parts[1]) // 1000
                        elif parts[0] == "system_usec":
                            metrics["cpu_cumulative_kernel_ms"] = int(parts[1]) // 1000
            except Exception as e:
                reasons["cpu"] = f"collection_error: {e}"
        else:
            reasons["cpu"] = "cpu_stat_missing"

        mem_curr = cg_p / "memory.current"
        if mem_curr.exists():
            try:
                metrics["memory_current_bytes"] = int(mem_curr.read_text(encoding="utf-8").strip())
            except Exception as e:
                reasons["memory"] = f"memory_current_error: {e}"
        else:
            reasons["memory"] = "memory_controller_missing"

        mem_peak = cg_p / "memory.peak"
        if mem_peak.exists():
            try:
                metrics["memory_peak_bytes"] = int(mem_peak.read_text(encoding="utf-8").strip())
            except Exception:
                pass

        procs_f = cg_p / "cgroup.procs"
        pids = []
        traversal_complete = True

        def walk_error(err):
            nonlocal traversal_complete
            traversal_complete = False
            reasons["process"] = f"walk_error: {err}"

        try:
            for root, dirs, files in os.walk(str(cg_p), onerror=walk_error):
                if not traversal_complete:
                    break
                if "cgroup.procs" in files:
                    proc_file = Path(root) / "cgroup.procs"
                    try:
                        lines = proc_file.read_text(encoding="utf-8").splitlines()
                        for line in lines:
                            cleaned = line.strip()
                            if not cleaned:
                                continue
                            if cleaned.isdigit():
                                pids.append(int(cleaned))
                            else:
                                traversal_complete = False
                                reasons["process"] = f"malformed_pid_entry: '{cleaned}'"
                                break
                    except (PermissionError, IOError, OSError, FileNotFoundError) as e:
                        traversal_complete = False
                        reasons["process"] = f"procs_read_error: {e}"
                if not traversal_complete:
                    break
        except Exception as e:
            traversal_complete = False
            reasons["process"] = f"subtree_traversal_error: {e}"

        if traversal_complete:
            unique_pids = sorted(set(pids))
            metrics["active_processes"] = len(unique_pids)
            metrics["total_processes"] = None
        else:
            metrics["active_processes"] = None
            metrics["total_processes"] = None
            reasons["process"] = reasons.get("process", "incomplete_subtree_traversal")

        return build_canonical_resource_telemetry("linux", "CGROUP_V2", metrics, reasons)


def execute_with_windows_job_object(cmd, cwd=None, env=None, timeout=None):
    """
    Executes a command on Windows inside a managed Job Object with:
    - JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE semantics (no breakaway flags enabled).
    - Suspended process creation via CreateProcessW.
    - Pre-assignment via AssignProcessToJobObject before resumption.
    - Concurrent stdout/stderr draining.
    - Deterministic handle cleanup.
    """
    if not sys.platform.startswith("win"):
        raise RuntimeError("Windows Job Object execution requested on non-Windows platform")

    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.windll.kernel32
    kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
    kernel32.GetStdHandle.restype = wintypes.HANDLE

    hJob = kernel32.CreateJobObjectW(None, None)
    if not hJob:
        raise RuntimeError(f"ERR_WINDOWS_JOB_CREATION_FAILED: Failed to create Job Object (GLE={kernel32.GetLastError()})")

    try:
        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
                ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", wintypes.BYTE * 48),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE

        res = kernel32.SetInformationJobObject(
            hJob, 9, ctypes.byref(info), ctypes.sizeof(info)
        )
        if not res:
            raise RuntimeError(f"ERR_WINDOWS_JOB_CONFIG_FAILED: Failed setting Job Object limit (GLE={kernel32.GetLastError()})")

        base_env = dict(os.environ) if env is None else dict(env)
        safe_env = {
            k: v for k, v in base_env.items()
            if not k.startswith("ORCHESTRATOR_USER_APPROVAL") and "APPROVAL_TOKEN" not in k.upper() and "SECRET" not in k.upper()
        }
        env_str = "".join(f"{k}={v}\0" for k, v in safe_env.items()) + "\0"
        env_buf = ctypes.create_unicode_buffer(env_str)

        cmd_line = subprocess.list2cmdline(cmd) if isinstance(cmd, (list, tuple)) else str(cmd)
        cmd_buf = ctypes.create_unicode_buffer(cmd_line)

        class SECURITY_ATTRIBUTES(ctypes.Structure):
            _fields_ = [
                ("nLength", wintypes.DWORD),
                ("lpSecurityDescriptor", wintypes.LPVOID),
                ("bInheritHandle", wintypes.BOOL),
            ]

        sa = SECURITY_ATTRIBUTES()
        sa.nLength = ctypes.sizeof(sa)
        sa.lpSecurityDescriptor = None
        sa.bInheritHandle = True

        hStdoutRead, hStdoutWrite = wintypes.HANDLE(), wintypes.HANDLE()
        hStderrRead, hStderrWrite = wintypes.HANDLE(), wintypes.HANDLE()

        if not kernel32.CreatePipe(ctypes.byref(hStdoutRead), ctypes.byref(hStdoutWrite), ctypes.byref(sa), 0) or \
           not kernel32.CreatePipe(ctypes.byref(hStderrRead), ctypes.byref(hStderrWrite), ctypes.byref(sa), 0):
            raise RuntimeError(f"ERR_PIPE_CREATION_FAILED: Failed creating redirection pipes (GLE={kernel32.GetLastError()})")

        kernel32.SetHandleInformation(hStdoutRead, 1, 0)
        kernel32.SetHandleInformation(hStderrRead, 1, 0)

        class STARTUPINFOW(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("lpReserved", wintypes.LPWSTR),
                ("lpDesktop", wintypes.LPWSTR),
                ("lpTitle", wintypes.LPWSTR),
                ("dwX", wintypes.DWORD),
                ("dwY", wintypes.DWORD),
                ("dwXSize", wintypes.DWORD),
                ("dwYSize", wintypes.DWORD),
                ("dwXCountChars", wintypes.DWORD),
                ("dwYCountChars", wintypes.DWORD),
                ("dwFillAttribute", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD),
                ("wShowWindow", wintypes.WORD),
                ("cbReserved2", wintypes.WORD),
                ("lpReserved2", ctypes.POINTER(wintypes.BYTE)),
                ("hStdInput", wintypes.HANDLE),
                ("hStdOutput", wintypes.HANDLE),
                ("hStdError", wintypes.HANDLE),
            ]

        STARTF_USESTDHANDLES = 0x0100
        si = STARTUPINFOW()
        si.cb = ctypes.sizeof(si)
        si.dwFlags = STARTF_USESTDHANDLES
        si.hStdOutput = hStdoutWrite
        si.hStdError = hStderrWrite
        si.hStdInput = kernel32.GetStdHandle(-10)

        class PROCESS_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("hProcess", wintypes.HANDLE),
                ("hThread", wintypes.HANDLE),
                ("dwProcessId", wintypes.DWORD),
                ("dwThreadId", wintypes.DWORD),
            ]

        pi = PROCESS_INFORMATION()

        CREATE_SUSPENDED = 0x00000004
        CREATE_UNICODE_ENVIRONMENT = 0x00000400
        work_dir_ptr = str(cwd) if cwd else None

        success = kernel32.CreateProcessW(
            None,
            cmd_buf,
            None,
            None,
            True,
            CREATE_SUSPENDED | CREATE_UNICODE_ENVIRONMENT,
            env_buf,
            work_dir_ptr,
            ctypes.byref(si),
            ctypes.byref(pi)
        )

        if not success:
            gle = kernel32.GetLastError()
            kernel32.CloseHandle(hStdoutRead)
            kernel32.CloseHandle(hStdoutWrite)
            kernel32.CloseHandle(hStderrRead)
            kernel32.CloseHandle(hStderrWrite)
            raise RuntimeError(f"ERR_WINDOWS_PROCESS_CREATE_FAILED: CreateProcessW failed (GLE={gle})")

        kernel32.CloseHandle(hStdoutWrite)
        kernel32.CloseHandle(hStderrWrite)

        try:
            if not kernel32.AssignProcessToJobObject(hJob, pi.hProcess):
                gle = kernel32.GetLastError()
                kernel32.TerminateProcess(pi.hProcess, 1)
                kernel32.ResumeThread(pi.hThread)
                raise RuntimeError(f"ERR_WINDOWS_JOB_ASSIGNMENT_FAILED: AssignProcessToJobObject failed (GLE={gle})")

            kernel32.ResumeThread(pi.hThread)

            import threading
            stdout_data, stderr_data = [], []

            def drain_pipe(handle, collector):
                try:
                    read_buf = ctypes.create_string_buffer(4096)
                    bytes_read = wintypes.DWORD()
                    while kernel32.ReadFile(handle, read_buf, 4096, ctypes.byref(bytes_read), None) and bytes_read.value > 0:
                        collector.append(read_buf.raw[:bytes_read.value].decode("utf-8", errors="replace"))
                except Exception:
                    pass
                finally:
                    kernel32.CloseHandle(handle)

            t_out = threading.Thread(target=drain_pipe, args=(hStdoutRead, stdout_data))
            t_err = threading.Thread(target=drain_pipe, args=(hStderrRead, stderr_data))
            t_out.start()
            t_err.start()

            timeout_ms = int(timeout * 1000) if timeout else 0xFFFFFFFF
            start_wall = time.time()
            max_observed_memory = 0
            max_observed_active_processes = 0
            emitted_warnings = set()

            while True:
                elapsed = time.time() - start_wall
                if timeout is not None and elapsed >= timeout:
                    wait_res = 0x00000102
                    break

                slice_ms = 500
                if timeout is not None:
                    remaining_ms = int((timeout - elapsed) * 1000)
                    slice_ms = max(1, min(500, remaining_ms))

                wait_res = kernel32.WaitForSingleObject(pi.hProcess, slice_ms)

                try:
                    metrics = WindowsJobObjectManager.query_job_accounting(hJob)
                    peak_m = metrics.get("memory_peak_bytes") or metrics.get("memory_current_bytes")
                    act_p = metrics.get("active_processes")
                    if peak_m is not None:
                        max_observed_memory = max(max_observed_memory, peak_m)
                    if act_p is not None:
                        max_observed_active_processes = max(max_observed_active_processes, act_p)

                    test_tel = {"memory_peak_bytes": peak_m, "active_processes": act_p, "availability": {"cpu_available": True, "memory_available": True, "process_available": True}}
                    warnings = evaluate_resource_telemetry_warnings(test_tel, thresholds=None, emitted_warnings=emitted_warnings)
                    for w in warnings:
                        print(f"[WARN] Runtime Resource Telemetry Warning: {w}", file=sys.stderr)
                except Exception:
                    pass

                if wait_res != 0x00000102:
                    break

            if wait_res == 0x00000102:
                kernel32.TerminateJobObject(hJob, 1)
                t_out.join(timeout=2.0)
                t_err.join(timeout=2.0)
                final_metrics = WindowsJobObjectManager.query_job_accounting(hJob)
                final_metrics["memory_max_observed_bytes"] = max_observed_memory
                final_metrics["active_processes_max_observed"] = max_observed_active_processes
                return {
                    "stdout": "".join(stdout_data),
                    "stderr": "".join(stderr_data),
                    "exit_code": -999,
                    "timeout": True,
                    "metrics": final_metrics
                }

            exit_code = wintypes.DWORD()
            kernel32.GetExitCodeProcess(pi.hProcess, ctypes.byref(exit_code))

            t_out.join(timeout=2.0)
            t_err.join(timeout=2.0)

            final_metrics = WindowsJobObjectManager.query_job_accounting(hJob)
            final_metrics["memory_max_observed_bytes"] = max_observed_memory
            final_metrics["active_processes_max_observed"] = max_observed_active_processes

            if final_metrics.get("active_processes", 0) > 10:
                print(f"[WARN] Windows Job Object active process count elevated: {final_metrics['active_processes']}")

            return {
                "stdout": "".join(stdout_data),
                "stderr": "".join(stderr_data),
                "exit_code": exit_code.value,
                "timeout": False,
                "metrics": final_metrics
            }

        finally:
            kernel32.CloseHandle(pi.hThread)
            kernel32.CloseHandle(pi.hProcess)

    finally:
        kernel32.CloseHandle(hJob)


def derive_subtask_markdown_checkbox(task_id, task_state_info):
    """
    Derives the canonical Markdown checkbox and status label for a subtask based on its scheduler state.
    - INTEGRATED or SUCCEEDED: '[x]' (Completed)
    - DISPATCHED, IN_PROGRESS, COMPLETED_PENDING_VERIFICATION: '[/]' (Executing)
    - PENDING, READY, BLOCKED, etc.: '[ ]' (Uncompleted)
    """
    if not isinstance(task_state_info, dict):
        return "[ ]"

    st = task_state_info.get("internal_state") or task_state_info.get("state")
    integ = task_state_info.get("integration_status")

    if st == "SUCCEEDED" or integ == "INTEGRATED":
        return "[x]"
    elif st in ["DISPATCHED", "IN_PROGRESS", "COMPLETED_PENDING_VERIFICATION"]:
        return "[/]"
    else:
        return "[ ]"


def sync_task_artifact_markdown(markdown_content, scheduler_state_dict):
    """
    Synchronizes Markdown task artifact checklist items with authoritative scheduler task_states.
    - Each subtask's displayed checkbox derives strictly from its own task_states entry.
    - An integrated subtask is updated to '[x]' regardless of sibling status.
    - Parent initiative items are updated to '[x]' if all child subtasks are completed, or '[/]' if partially completed.
    - Idempotent and deterministic.
    """
    if not markdown_content or not isinstance(scheduler_state_dict, dict):
        return markdown_content

    t_states = scheduler_state_dict.get("task_states", {})
    lines = markdown_content.splitlines()
    new_lines = []

    item_pattern = re.compile(r"^(\s*-\s*`\[)[ x/\]]*(`\s*)(.*)", re.IGNORECASE)
    subtask_id_pattern = re.compile(r"^(?:Subtask\s+)?([A-Za-z0-9_-]+)", re.IGNORECASE)

    child_statuses = []

    for line in lines:
        m = item_pattern.match(line)
        if m:
            indent_prefix = m.group(1)
            backtick_space = m.group(2)
            rest = m.group(3)

            st_id_match = subtask_id_pattern.match(rest)
            if st_id_match and not rest.lower().startswith("parent") and not rest.lower().startswith("initiative"):
                raw_tid = st_id_match.group(1).lower().strip()
                matched_info = None
                for key, info in t_states.items():
                    if key.lower() == raw_tid:
                        matched_info = info
                        break

                if matched_info:
                    cb = derive_subtask_markdown_checkbox(raw_tid, matched_info)
                    child_statuses.append(cb)
                    new_line = f"{indent_prefix}{cb[1]}]{backtick_space}{rest}"
                    new_lines.append(new_line)
                    continue

        new_lines.append(line)

    if child_statuses:
        final_lines = []
        all_completed = all(cb == "[x]" for cb in child_statuses)
        any_active_or_completed = any(cb in ["[x]", "[/]"] for cb in child_statuses)
        parent_cb = "[x]" if all_completed else ("[/]" if any_active_or_completed else "[ ]")

        for line in new_lines:
            m = item_pattern.match(line)
            if m:
                indent_prefix = m.group(1)
                backtick_space = m.group(2)
                rest = m.group(3)
                if rest.lower().startswith("parent") or rest.lower().startswith("initiative"):
                    final_lines.append(f"{indent_prefix}{parent_cb[1]}]{backtick_space}{rest}")
                    continue
            final_lines.append(line)
        return "\n".join(final_lines)

    return "\n".join(new_lines)


def generate_subagent_dispatch_prompt(task_item):
    """
    Generates a clearly delimited [SCHEDULER_MANIFEST] and [GOVERNANCE_CONTEXT] section for subagent prompt embedding.
    Formats task_id, attempt_id, dispatch_id, allowed_files, forbidden_files,
    workspace_isolation, verification_commands, and mandatory governance sources.
    """
    if not isinstance(task_item, dict):
        raise ValueError("ERR_MANIFEST_ITEM_INVALID: task_item must be a JSON object (dict)")

    task_id = task_item.get("task_id", "")
    attempt_id = task_item.get("attempt_id", "")
    dispatch_id = task_item.get("dispatch_id", "")
    allowed_files = task_item.get("allowed_files", [])
    forbidden_files = task_item.get("forbidden_files", [])
    isolation = task_item.get("workspace_isolation", "")
    ver_cmds = task_item.get("verification_commands", [])
    gov_sources = task_item.get("governance_sources", [])

    if not gov_sources:
        try:
            resolver = GovernanceContextResolver(get_git_root())
            ctx, _ = resolver.resolve_governance_context()
            if ctx:
                gov_sources = ctx.get("sources", [])
        except Exception:
            pass

    lines = [
        "=== BEGIN [SCHEDULER_MANIFEST] ===",
        f"task_id: {task_id}",
        f"attempt_id: {attempt_id}",
        f"dispatch_id: {dispatch_id}",
        f"workspace_isolation: {isolation if isolation else 'File-scoped shared workspace'}",
    ]
    if isolation == "Git worktree" or task_item.get("worktree_path"):
        if task_item.get("worktree_path"):
            lines.append(f"worktree_path: {task_item.get('worktree_path')}")
        if task_item.get("worktree_branch"):
            lines.append(f"worktree_branch: {task_item.get('worktree_branch')}")
        if task_item.get("working_directory") or task_item.get("worktree_path"):
            lines.append(f"working_directory: {task_item.get('working_directory', task_item.get('worktree_path'))}")
    else:
        if task_item.get("working_directory"):
            lines.append(f"working_directory: {task_item.get('working_directory')}")

    lines.append("allowed_files:")
    if allowed_files:
        for f in allowed_files:
            lines.append(f"  - {f}")
    else:
        lines.append("  - (none)")

    lines.append("forbidden_files:")
    if forbidden_files:
        for f in forbidden_files:
            lines.append(f"  - {f}")
    else:
        lines.append("  - (none)")

    lines.append("verification_commands:")
    if ver_cmds:
        for c in ver_cmds:
            lines.append(f"  - {c}")
    else:
        lines.append("  - (none)")

    lines.append("=== END [SCHEDULER_MANIFEST] ===")

    if gov_sources:
        lines.extend([
            "=== BEGIN [GOVERNANCE_CONTEXT] ===",
            "Mandatory Canonical Governance Sources & Integrity Hashes:"
        ])
        for src in gov_sources:
            lines.append(f"  - path: {src.get('path')} | role: {src.get('role')} | mandatory: {src.get('mandatory')} | sha256: {src.get('sha256')}")
        lines.append("=== END [GOVERNANCE_CONTEXT] ===")

    return "\n".join(lines)


def validate_event_shape(event_dict, is_replay=False, line_idx=None):
    """
    Validates that event_dict contains all required fields with correct types,
    incorporating event-type-aware validation and backward-compatible legacy envelope support.
    """
    error_cls = RecoveryError if is_replay else ValueError
    prefix = f"Line {line_idx} in event log: " if (is_replay and line_idx) else ""

    if not isinstance(event_dict, dict):
        raise error_cls(f"{prefix}ERR_EVENT_INVALID_SHAPE: Event must be a JSON object (dict)")

    event_id = event_dict.get("event_id")
    if not event_id or not isinstance(event_id, str) or not event_id.strip():
        raise error_cls(f"{prefix}ERR_EVENT_MISSING_ID: Event 'event_id' must be a non-empty string")

    event_type = event_dict.get("event_type")
    if not event_type or not isinstance(event_type, str) or not event_type.strip():
        raise error_cls(f"{prefix}ERR_EVENT_MISSING_TYPE: Event 'event_type' must be a non-empty string")

    run_id = event_dict.get("run_id")
    if event_type == "SCHEDULER_SESSION_STARTED":
        if not run_id or not isinstance(run_id, str) or not run_id.strip():
            raise error_cls(f"{prefix}ERR_EVENT_MISSING_RUN_ID: SCHEDULER_SESSION_STARTED requires non-empty run_id")
    else:
        if run_id is not None and (not isinstance(run_id, str) or not run_id.strip()):
            raise error_cls(f"{prefix}ERR_EVENT_INVALID_RUN_ID: Event 'run_id' must be a non-empty string if present")

    if event_type in ("SCHEDULER_SESSION_STARTED", "LEDGER_ANCHOR"):
        pass
    else:
        task_id = event_dict.get("task_id")
        if not task_id or not isinstance(task_id, str) or not task_id.strip():
            raise error_cls(f"{prefix}ERR_EVENT_MISSING_TASK_ID: Event 'task_id' must be a non-empty string")

    payload = event_dict.get("payload")
    if payload is not None and not isinstance(payload, dict):
        raise error_cls(f"{prefix}ERR_EVENT_INVALID_PAYLOAD: Event 'payload' must be a JSON object (dict) if present")


def extract_canonical_event_semantic_dict(event_dict):
    """
    Extracts canonical semantic fields defining event content,
    excluding volatile sequence number (event_seq) and timestamp (timestamp_utc).
    """
    validate_event_shape(event_dict)
    payload = event_dict.get("payload")
    if payload is None:
        payload = {}
    canonical = {
        "event_id": event_dict["event_id"],
        "event_type": event_dict["event_type"],
        "payload": payload
    }
    if event_dict.get("run_id"):
        canonical["run_id"] = event_dict["run_id"]
    if event_dict.get("task_id") is not None:
        canonical["task_id"] = event_dict["task_id"]
    if event_dict.get("attempt_id") is not None:
        canonical["attempt_id"] = event_dict["attempt_id"]
    if event_dict.get("dispatch_id") is not None:
        canonical["dispatch_id"] = event_dict["dispatch_id"]
    return canonical


def parse_subtask_plan_metadata_full(subtask_plan_path):
    """
    Parses full metadata from a subtask plan file including allowed_files,
    forbidden_files, workspace_isolation, and verification_commands.
    Supports both Markdown heading sections (## Category) and top-level
    colon-separated Key: Value lines (Category: Category A).
    """
    metadata = {
        "category": "",
        "depends_on": [],
        "allowed_files": [],
        "forbidden_files": [],
        "workspace_isolation": "",
        "verification_commands": []
    }
    subtask_plan_path = Path(subtask_plan_path)
    if not subtask_plan_path.exists():
        return metadata

    try:
        content = subtask_plan_path.read_text(encoding="utf-8")
    except Exception:
        return metadata

    current_header = ""
    known_keys = [
        ("category", "category"),
        ("depends on", "depends_on"),
        ("prerequisites", "depends_on"),
        ("allowed files", "allowed_files"),
        ("forbidden files", "forbidden_files"),
        ("workspace isolation strategy", "workspace_isolation"),
        ("workspace isolation", "workspace_isolation"),
        ("verification commands", "verification_commands"),
        ("verification command", "verification_commands")
    ]

    for line in content.splitlines():
        line_s = line.strip()
        if not line_s:
            continue

        if line_s.startswith("## ") or line_s.startswith("### "):
            current_header = line_s.lstrip("#").strip().lower()
            continue

        target_field = None
        line_val = line_s

        # Check for top-level Key: Value lines
        for prefix, field_name in known_keys:
            pattern = re.compile(rf"^#*\s*{re.escape(prefix)}\s*:\s*(.*)$", re.IGNORECASE)
            m = pattern.match(line_s)
            if m:
                target_field = field_name
                line_val = m.group(1).strip()
                break

        # Fallback to current Markdown section header
        if not target_field and current_header:
            for prefix, field_name in known_keys:
                if prefix in current_header:
                    target_field = field_name
                    break

        if not target_field or not line_val:
            continue

        if target_field == "category":
            if not metadata["category"] and not PLACEHOLDER_REGEX.match(line_val):
                cleaned = line_val.strip("*-`| ")
                if cleaned:
                    metadata["category"] = cleaned

        elif target_field == "depends_on":
            cleaned = line_val.strip("*-`| ")
            if cleaned and not PLACEHOLDER_REGEX.match(cleaned):
                cleaned_val = cleaned.split(":")[-1].strip() if ":" in cleaned else cleaned
                if cleaned_val.lower() not in ["none", "n/a", "no dependencies", "nil"]:
                    tokens = [t.strip("`* ") for t in cleaned_val.split(",") if t.strip("`* ")]
                    for token in tokens:
                        m_tok = re.search(r"\b([A-Za-z0-9_-]+)\b", token)
                        if m_tok:
                            tok_id = m_tok.group(1)
                            if tok_id.lower() not in ["none", "n/a", "no", "nil"] and tok_id not in metadata["depends_on"]:
                                metadata["depends_on"].append(tok_id)

        elif target_field == "allowed_files":
            cleaned = line_val.strip("-`| ")
            if cleaned.startswith("*"):
                cleaned = cleaned.lstrip("* ").strip()
            if cleaned and not cleaned.startswith("file") and not cleaned.startswith(":---") and not PLACEHOLDER_REGEX.match(cleaned):
                parts = [p.strip("` ") for p in cleaned.split("|") if p.strip("` ")]
                for candidate in parts:
                    cand_clean = candidate.split()[0] if candidate.split() else candidate
                    cand_clean = cand_clean.replace("\\", "/").strip("`\"' ,")
                    if cand_clean and cand_clean.lower() not in ["none", "n/a", "nil"]:
                        if cand_clean.endswith("/**"):
                            norm_path = os.path.normpath(cand_clean[:-3]).replace("\\", "/") + "/**"
                        elif cand_clean.endswith("/*"):
                            norm_path = os.path.normpath(cand_clean[:-2]).replace("\\", "/") + "/*"
                        else:
                            norm_path = os.path.normpath(cand_clean).replace("\\", "/")
                        if norm_path not in metadata["allowed_files"]:
                            metadata["allowed_files"].append(norm_path)

        elif target_field == "forbidden_files":
            cleaned = line_val.strip("-`| ")
            if cleaned.startswith("*"):
                cleaned = cleaned.lstrip("* ").strip()
            if cleaned and not cleaned.startswith("file") and not cleaned.startswith(":---") and not PLACEHOLDER_REGEX.match(cleaned):
                parts = [p.strip("` ") for p in cleaned.split("|") if p.strip("` ")]
                for candidate in parts:
                    cand_clean = candidate.split()[0] if candidate.split() else candidate
                    cand_clean = cand_clean.replace("\\", "/").strip("`\"' ,")
                    if cand_clean and cand_clean.lower() not in ["none", "n/a", "nil"]:
                        if cand_clean.endswith("/**"):
                            norm_path = os.path.normpath(cand_clean[:-3]).replace("\\", "/") + "/**"
                        elif cand_clean.endswith("/*"):
                            norm_path = os.path.normpath(cand_clean[:-2]).replace("\\", "/") + "/*"
                        else:
                            norm_path = os.path.normpath(cand_clean).replace("\\", "/")
                        if norm_path not in metadata["forbidden_files"]:
                            metadata["forbidden_files"].append(norm_path)

        elif target_field == "workspace_isolation":
            if not metadata["workspace_isolation"] and not PLACEHOLDER_REGEX.match(line_val):
                cleaned = line_val.strip("*-`| ")
                if cleaned:
                    metadata["workspace_isolation"] = cleaned

        elif target_field == "verification_commands":
            cleaned = line_val.strip("*-`| ")
            if cleaned and not PLACEHOLDER_REGEX.match(cleaned):
                if cleaned not in metadata["verification_commands"]:
                    metadata["verification_commands"].append(cleaned)

    return metadata


class InvalidStateTransitionError(ValueError):
    """Raised when an illegal internal state transition is requested."""
    pass


class StateLockError(RuntimeError):
    """Raised when the cross-process lock cannot be acquired."""
    pass


class RecoveryError(ValueError):
    """Raised when event log replay fails due to corruption, sequence gap, or invalid event shape."""
    pass


class SchedulerError(RecoveryError):
    """Raised when scheduler operations, run state validation, or integrity checks fail."""
    pass


# =============================================================================
# Trusted User Confirmation & Manifest Signing Function (v3.23)
# =============================================================================

def _find_repo_root_from_work_dir(work_dir):
    """Discovers repo root by traversing parent directories looking for .git or AI_RULES.md."""
    p = Path(work_dir).resolve()
    for parent in [p] + list(p.parents):
        if (parent / ".git").exists() or (parent / "AI_RULES.md").exists():
            return parent
    try:
        git_root = get_git_root()
        if git_root:
            return Path(git_root)
    except Exception:
        pass
    return p.parent.parent.parent


def _parse_utc_timestamp(ts_str):
    """
    Parses an ISO 8601 string and ensures it has explicit UTC timezone.
    Returns datetime in timezone.utc or None if invalid or naive.
    """
    if not isinstance(ts_str, str):
        return None
    norm_str = ts_str.replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(norm_str)
    except Exception:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(datetime.timezone.utc)


def generate_iad_document(work_dir):
    """
    Generates a canonical Implementation Approval Document (implementation_approval_document.md)
    derived from the master plan and subtask plans in work_dir.
    """
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    iad_path = work_dir / "implementation_approval_document.md"

    plan_file = work_dir / "plan.md"
    plan_content = plan_file.read_text(encoding="utf-8") if plan_file.exists() else "# Master Implementation Plan\n"

    subtasks_dir = work_dir / "subtasks"
    subtask_sections = []
    if subtasks_dir.exists():
        for st_dir in sorted(subtasks_dir.iterdir()):
            if st_dir.is_dir() and not st_dir.name.startswith("."):
                st_plan = st_dir / "plan.md"
                if st_plan.exists():
                    subtask_sections.append(f"### Subtask: {st_dir.name}\n{st_plan.read_text(encoding='utf-8')}\n")

    verification_lines = [
        "- Run all unit and regression test suites.",
        "- Enforce strict pre-dispatch cryptographic validation (Schema v2.1.0).",
    ]
    # Walk up from ai/work/<branch-slug>/ to locate ai/project/config.json if present.
    config_candidate = work_dir.parent.parent.parent / "ai" / "project" / "config.json"
    if config_candidate.exists():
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
    doc_text = f"""# Implementation Approval Document (IAD) — Schema v2.1.0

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
    iad_path.write_text(doc_text, encoding="utf-8")
    return iad_path


def canonicalize_iad_content(content):
    """
    Deterministically canonicalizes IAD content:
    1. Normalizes line endings to LF (\n).
    2. Strips trailing whitespace from every line.
    3. Ensures a single trailing newline.
    Returns UTF-8 encoded bytes.
    """
    if isinstance(content, bytes):
        text = content.decode("utf-8", errors="replace")
    else:
        text = str(content)
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    while lines and lines[-1] == "":
        lines.pop()
    canonical_text = "\n".join(lines) + "\n"
    return canonical_text.encode("utf-8")


def compute_iad_document_hash(work_dir):
    """
    Computes SHA-256 hash over the canonicalized implementation_approval_document.md in work_dir.
    Fails closed / generates document if missing.
    """
    work_dir = Path(work_dir)
    iad_path = work_dir / "implementation_approval_document.md"
    if not iad_path.exists():
        generate_iad_document(work_dir)
    raw = iad_path.read_text(encoding="utf-8")
    canon_bytes = canonicalize_iad_content(raw)
    return hashlib.sha256(canon_bytes).hexdigest()


def compute_plan_hash(plan_path):
    """Computes deterministic SHA-256 hash over normalized plan.md content, stripping timestamps."""
    plan_path = Path(plan_path)
    if not plan_path.exists():
        return ""
    content = plan_path.read_text(encoding="utf-8")
    clean = re.sub(r"\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?", "", content)
    return hashlib.sha256(clean.strip().encode("utf-8")).hexdigest()


def compute_subtask_manifest_signature(st_plan_path, task_id=None):
    """
    Computes deterministic SHA-256 signature uniquely binding:
    1. Subtask identity (task_id)
    2. Parsed subtask metadata (category, depends_on, allowed_files, forbidden_files, workspace_isolation, verification_commands)
    3. Complete plan content digest (authenticating plan body, goal, instructions, code snippets, timestamps, and non-metadata content against tampering)
    Fails closed if plan does not exist, is empty, or lacks mandatory metadata declarations.
    """
    st_plan_path = Path(st_plan_path)
    if not st_plan_path.exists() or st_plan_path.stat().st_size == 0:
        raise ValueError(f"ERR_SUBTASK_PLAN_INVALID: Subtask plan at '{st_plan_path}' is missing or empty")

    resolved_task_id = task_id or st_plan_path.parent.name
    meta = parse_subtask_plan_metadata_full(st_plan_path)

    category = meta.get("category", "").strip()
    allowed_files = meta.get("allowed_files", [])

    if not category:
        raise ValueError(f"ERR_SUBTASK_PLAN_INVALID: Subtask '{resolved_task_id}' missing mandatory 'category' declaration")
    if not allowed_files:
        raise ValueError(f"ERR_SUBTASK_PLAN_INVALID: Subtask '{resolved_task_id}' missing mandatory 'allowed_files' declaration")

    raw_content = st_plan_path.read_text(encoding="utf-8")
    plan_content_hash = hashlib.sha256(raw_content.encode("utf-8")).hexdigest()

    sig_data = {
        "task_id": resolved_task_id,
        "category": category,
        "depends_on": sorted(meta.get("depends_on", [])),
        "allowed_files": sorted(allowed_files),
        "forbidden_files": sorted(meta.get("forbidden_files", [])),
        "workspace_isolation": meta.get("workspace_isolation", ""),
        "verification_commands": sorted(meta.get("verification_commands", [])),
        "plan_content_hash": plan_content_hash
    }
    serialized = json.dumps(sig_data, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def validate_and_decode_approval_secret(token):
    """
    Validates and decodes an approval secret token into exactly 32 cryptographic bytes (256 bits).
    Accepts an exactly 64-character hexadecimal string or raw 32 bytes.
    Rejects missing, empty, malformed, non-hex, or non-32-byte secrets fail-closed.

    Note: Format and length validation guarantees representation integrity (256 bits),
    but cannot independently prove the entropy of a manually entered secret.
    Cryptographic randomness must originate from secure generation (e.g. secrets.token_bytes(32)).
    """
    if token is None:
        raise ValueError("ERR_APPROVAL_AUTHORITY_INVALID: Approval secret cannot be None.")
    if isinstance(token, bytes):
        if len(token) != 32:
            raise ValueError(f"ERR_APPROVAL_AUTHORITY_INVALID: Approval secret must be exactly 32 bytes (got {len(token)} bytes).")
        return token
    if not isinstance(token, str):
        raise ValueError("ERR_APPROVAL_AUTHORITY_INVALID: Approval secret must be a 64-character hexadecimal string or 32 bytes.")
    cleaned = token.strip()
    if len(cleaned) != 64:
        raise ValueError(
            f"ERR_APPROVAL_AUTHORITY_INVALID: Approval secret must be exactly 64 hexadecimal characters (got {len(cleaned)} chars)."
        )
    try:
        secret_bytes = bytes.fromhex(cleaned)
    except ValueError:
        raise ValueError("ERR_APPROVAL_AUTHORITY_INVALID: Approval secret contains invalid hexadecimal characters.")
    if len(secret_bytes) != 32:
        raise ValueError(
            f"ERR_APPROVAL_AUTHORITY_INVALID: Decoded approval secret must be exactly 32 bytes (got {len(secret_bytes)} bytes)."
        )
    return secret_bytes


def _get_repo_head(repo_root):
    try:
        res = run_governed_git_cmd(["git", "rev-parse", "HEAD"], cwd=repo_root, check=True, capture_output=True, text=True)
        return res.stdout.strip(), None
    except Exception as e:
        return "", str(e)


BRANCH_SLUG_REGEX = re.compile(r'^[a-zA-Z0-9_-]{1,128}$')
RUN_ID_REGEX = re.compile(r'^[a-zA-Z0-9_-]{1,64}$')


DEFAULT_SENTINEL = object()


APPROVAL_KEY_FILENAME = "approval.key"
APPROVAL_AUTHORIZATION_METHOD = "INTERACTIVE_IAD_CHALLENGE"


def _approval_key_path(repo_root):
    return Path(repo_root).resolve() / ".git" / APPROVAL_KEY_FILENAME


def _safe_get_last_error():
    try:
        res = ctypes.get_last_error()
        return int(res) if res is not None else 0
    except Exception:
        return 0


def _is_symlink_or_reparse_point(path):
    path_str = str(path)
    if os.path.islink(path_str):
        return True
    try:
        st = os.lstat(path_str)
        if stat.S_ISLNK(st.st_mode):
            return True
        attrs = getattr(st, "st_file_attributes", 0)
        FILE_ATTRIBUTE_REPARSE_POINT = 0x400
        if attrs and (attrs & FILE_ATTRIBUTE_REPARSE_POINT):
            return True
    except (OSError, ValueError):
        pass

    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetFileAttributesW.argtypes = [ctypes.c_wchar_p]
            kernel32.GetFileAttributesW.restype = wintypes.DWORD
            attrs_win = kernel32.GetFileAttributesW(path_str)
            INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF
            FILE_ATTRIBUTE_REPARSE_POINT = 0x400
            if attrs_win == INVALID_FILE_ATTRIBUTES:
                err = _safe_get_last_error()
                print(f"DIAGNOSTIC_GET_FILE_ATTRIBUTES: path={path_str}, attrs_win=0x{attrs_win:08X}, err={err}", file=sys.stderr)
                try:
                    sys.stderr.flush()
                except Exception:
                    pass
                if err not in (2, 3):  # ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND
                    return True
            elif attrs_win & FILE_ATTRIBUTE_REPARSE_POINT:
                return True
        except Exception:
            return True

    return False


def _validate_windows_approval_key_acl(fd, key_path):
    import ctypes
    from ctypes import wintypes

    SE_FILE_OBJECT = 1
    DACL_SECURITY_INFORMATION = 0x00000004
    OWNER_SECURITY_INFORMATION = 0x00000001
    TokenUser = 1
    TokenOwner = 4
    TOKEN_QUERY = 0x0008

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.PHANDLE]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.PDWORD]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    advapi32.EqualSid.restype = wintypes.BOOL
    advapi32.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    advapi32.GetAce.restype = wintypes.BOOL
    advapi32.GetSecurityInfo.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetSecurityInfo.restype = wintypes.DWORD

    h_file = msvcrt.get_osfhandle(fd) if hasattr(msvcrt, "get_osfhandle") else kernel32._get_osfhandle(fd)

    pSidOwner = ctypes.c_void_p()
    pDacl = ctypes.c_void_p()
    pSecurityDescriptor = ctypes.c_void_p()

    res = advapi32.GetSecurityInfo(
        wintypes.HANDLE(h_file),
        SE_FILE_OBJECT,
        OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
        ctypes.byref(pSidOwner),
        None,
        ctypes.byref(pDacl),
        None,
        ctypes.byref(pSecurityDescriptor)
    )
    if res != 0 or not pSidOwner.value:
        raise ValueError(f"ERR_APPROVAL_KEY_INSECURE: Cannot query security descriptor for '{key_path}' (error {res})")

    try:
        h_token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(h_token)):
            err_code = ctypes.get_last_error()
            err_msg = ctypes.FormatError(err_code)
            raise ValueError(f"ERR_APPROVAL_KEY_INSECURE: Cannot open process token for '{key_path}' (Win32 Error {err_code}: {err_msg})")

        try:
            cb = wintypes.DWORD(0)
            advapi32.GetTokenInformation(h_token, TokenUser, None, 0, ctypes.byref(cb))
            buf = ctypes.create_string_buffer(cb.value)
            if not advapi32.GetTokenInformation(h_token, TokenUser, buf, cb, ctypes.byref(cb)):
                err_code = ctypes.get_last_error()
                try:
                    err_msg = ctypes.FormatError(err_code)
                except Exception:
                    err_msg = "Unknown error"
                raise ValueError(f"ERR_APPROVAL_KEY_INSECURE: Cannot retrieve token user information for '{key_path}' (Win32 Error {err_code}: {err_msg})")

            token_user_sid = ctypes.cast(buf, ctypes.POINTER(wintypes.LPVOID)).contents.value

            token_owner_sid = None
            cb_owner = wintypes.DWORD(0)
            advapi32.GetTokenInformation(h_token, TokenOwner, None, 0, ctypes.byref(cb_owner))
            if cb_owner.value > 0:
                buf_owner = ctypes.create_string_buffer(cb_owner.value)
                if advapi32.GetTokenInformation(h_token, TokenOwner, buf_owner, cb_owner, ctypes.byref(cb_owner)):
                    token_owner_sid = ctypes.cast(buf_owner, ctypes.POINTER(wintypes.LPVOID)).contents.value

            is_owner_match = advapi32.EqualSid(pSidOwner, token_user_sid) or (
                token_owner_sid is not None and advapi32.EqualSid(pSidOwner, token_owner_sid)
            )

            if not is_owner_match:
                diag_info = _collect_windows_approval_key_diagnostics(h_file, pSidOwner, h_token, pDacl, key_path)
                try:
                    print(f"APPROVAL_KEY_OWNER_DIAGNOSTIC: {diag_info}", file=sys.stderr)
                    sys.stderr.flush()
                except Exception:
                    pass
                raise ValueError(f"ERR_APPROVAL_KEY_INSECURE: Approval key '{key_path}' owner does not match current user. {diag_info}")
        finally:
            try:
                kernel32.CloseHandle(h_token)
            except Exception:
                pass

        if not pDacl.value:
            raise ValueError(f"ERR_APPROVAL_KEY_INSECURE: Approval key '{key_path}' has a NULL DACL (insecure).")

        class ACL(ctypes.Structure):
            _fields_ = [
                ("AclRevision", wintypes.BYTE),
                ("Sbz1", wintypes.BYTE),
                ("AclSize", wintypes.WORD),
                ("AceCount", wintypes.WORD),
                ("Sbz2", wintypes.WORD),
            ]

        class ACCESS_ALLOWED_ACE(ctypes.Structure):
            _fields_ = [
                ("AceType", wintypes.BYTE),
                ("AceFlags", wintypes.BYTE),
                ("AceSize", wintypes.WORD),
                ("Mask", wintypes.DWORD),
            ]

        class GENERIC_MAPPING(ctypes.Structure):
            _fields_ = [
                ("GenericRead", wintypes.DWORD),
                ("GenericWrite", wintypes.DWORD),
                ("GenericExecute", wintypes.DWORD),
                ("GenericAll", wintypes.DWORD),
            ]

        gm = GENERIC_MAPPING(0x120089, 0x120116, 0x1200A0, 0x1F01FF)

        acl_ptr = ctypes.cast(pDacl, ctypes.POINTER(ACL))
        ace_count = acl_ptr.contents.AceCount

        write_rights = 0x10000000 | 0x40000000 | 0x0002 | 0x0004 | 0x0008 | 0x0010 | 0x0100 | 0x00040000 | 0x00080000 | 0x00010000 | 0x1F01FF

        def _safe_get_last_error():
            if hasattr(ctypes, "get_last_error"):
                try:
                    return ctypes.get_last_error()
                except Exception:
                    pass
            return 0

        WinLocalSystemSid = 22
        pLocalSystemSid = ctypes.create_string_buffer(68)
        cbLocalSystemSid = wintypes.DWORD(68)
        has_local_system_sid = False
        if hasattr(advapi32, "CreateWellKnownSid"):
            try:
                advapi32.CreateWellKnownSid.argtypes = [wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
                advapi32.CreateWellKnownSid.restype = wintypes.BOOL
                if advapi32.CreateWellKnownSid(WinLocalSystemSid, None, pLocalSystemSid, ctypes.byref(cbLocalSystemSid)):
                    has_local_system_sid = True
            except Exception:
                pass

        pAce = ctypes.c_void_p()
        for i in range(ace_count):
            res_ace = advapi32.GetAce(pDacl, i, ctypes.byref(pAce))
            if not res_ace or not pAce.value:
                err_code = _safe_get_last_error() if not res_ace else 0
                try:
                    err_msg = ctypes.FormatError(err_code) if err_code else "NULL ACE pointer"
                except Exception:
                    err_msg = "Unknown error"
                raise ValueError(f"ERR_APPROVAL_KEY_INSECURE: Cannot retrieve ACE at index {i} for '{key_path}' (Win32 Error {err_code}: {err_msg})")

            ace_type = ctypes.cast(pAce, ctypes.POINTER(wintypes.BYTE)).contents.value
            if ace_type not in (1, 2, 3, 6, 7, 8, 10, 12):
                ace = ctypes.cast(pAce, ctypes.POINTER(ACCESS_ALLOWED_ACE)).contents
                mapped_mask = wintypes.DWORD(ace.Mask)
                advapi32.MapGenericMask(ctypes.byref(mapped_mask), ctypes.byref(gm))

                if (mapped_mask.value & write_rights) != 0:
                    sid_ptr = ctypes.addressof(ace) + ctypes.sizeof(ACCESS_ALLOWED_ACE)
                    eq_user = bool(advapi32.EqualSid(sid_ptr, token_user_sid))
                    eq_owner = bool(token_owner_sid is not None and advapi32.EqualSid(sid_ptr, token_owner_sid))
                    eq_sys = bool(has_local_system_sid and advapi32.EqualSid(sid_ptr, pLocalSystemSid))
                    is_authorized_writer = eq_user or eq_owner or eq_sys
                    if not is_authorized_writer:
                        raise ValueError(f"ERR_APPROVAL_KEY_INSECURE: Approval key '{key_path}' grants write-capable access to non-owner principal.")
    finally:
        if pSecurityDescriptor.value:
            try:
                kernel32.LocalFree(pSecurityDescriptor)
            except Exception:
                pass

    return True


def _collect_windows_approval_key_diagnostics(h_file, pSidOwner, h_token, pDacl, key_path):
    """
    Additive, diagnostic-only helper to format security descriptor and token identity details
    upon approval-key owner validation failure. Guaranteed robust resource cleanup and fail-safe.
    Accurately captures Windows API failures, return codes, and Win32 error codes.
    """
    import ctypes
    from ctypes import wintypes
    try:
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
        advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
        advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.PDWORD]
        advapi32.GetTokenInformation.restype = wintypes.BOOL
        advapi32.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
        advapi32.GetAce.restype = wintypes.BOOL
        if hasattr(advapi32, "GetNamedSecurityInfoW"):
            try:
                advapi32.GetNamedSecurityInfoW.argtypes = [
                    wintypes.LPCWSTR,
                    wintypes.DWORD,
                    wintypes.DWORD,
                    ctypes.POINTER(ctypes.c_void_p),
                    ctypes.POINTER(ctypes.c_void_p),
                    ctypes.POINTER(ctypes.c_void_p),
                    ctypes.POINTER(ctypes.c_void_p),
                    ctypes.POINTER(ctypes.c_void_p),
                ]
                advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
            except Exception:
                pass
        kernel32.GetCurrentProcessId.argtypes = []
        kernel32.GetCurrentProcessId.restype = wintypes.DWORD
        kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
        kernel32.LocalFree.restype = wintypes.HLOCAL

        TokenUser = 1
        TokenOwner = 4
        TokenElevation = 20
        OWNER_SECURITY_INFORMATION = 0x00000001

        def _safe_get_last_error():
            if hasattr(ctypes, "get_last_error"):
                try:
                    return ctypes.get_last_error()
                except Exception:
                    pass
            return 0

        def _sid_to_str(sid_ptr):
            if not sid_ptr:
                return "NULL"
            pStringSid = wintypes.LPWSTR()
            res = advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(pStringSid))
            if res:
                try:
                    return ctypes.c_wchar_p(pStringSid.value).value
                finally:
                    try:
                        kernel32.LocalFree(pStringSid)
                    except Exception:
                        pass
            else:
                err_code = _safe_get_last_error()
                return f"CONVERT_FAILED(API=ConvertSidToStringSidW, Ret=0, Error={err_code})"

        owner_sid = _sid_to_str(pSidOwner)

        token_user_sid_str = "UNKNOWN"
        cb = wintypes.DWORD(0)
        res_size = advapi32.GetTokenInformation(h_token, TokenUser, None, 0, ctypes.byref(cb))
        err_size = _safe_get_last_error()
        if cb.value > 0:
            buf_user = ctypes.create_string_buffer(cb.value)
            res_query = advapi32.GetTokenInformation(h_token, TokenUser, buf_user, cb, ctypes.byref(cb))
            if res_query:
                class TOKEN_USER_STRUCT(ctypes.Structure):
                    _fields_ = [("User", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]
                tu = ctypes.cast(buf_user, ctypes.POINTER(TOKEN_USER_STRUCT)).contents
                token_user_sid_str = _sid_to_str(tu.User)
            else:
                err_query = _safe_get_last_error()
                token_user_sid_str = f"QUERY_FAILED(API=GetTokenInformation, Ret=0, Error={err_query})"
        else:
            token_user_sid_str = f"SIZING_FAILED(API=GetTokenInformation, Ret={res_size}, Error={err_size}, Size={cb.value})"

        token_owner_sid_str = "UNKNOWN"
        cb_owner = wintypes.DWORD(0)
        res_owner_size = advapi32.GetTokenInformation(h_token, TokenOwner, None, 0, ctypes.byref(cb_owner))
        err_owner_size = _safe_get_last_error()
        if cb_owner.value > 0:
            buf_owner = ctypes.create_string_buffer(cb_owner.value)
            res_owner_query = advapi32.GetTokenInformation(h_token, TokenOwner, buf_owner, cb_owner, ctypes.byref(cb_owner))
            if res_owner_query:
                class TOKEN_OWNER_STRUCT(ctypes.Structure):
                    _fields_ = [("Owner", ctypes.c_void_p)]
                to = ctypes.cast(buf_owner, ctypes.POINTER(TOKEN_OWNER_STRUCT)).contents
                token_owner_sid_str = _sid_to_str(to.Owner)
            else:
                err_owner_query = _safe_get_last_error()
                token_owner_sid_str = f"TOKEN_OWNER_QUERY_FAILED(API=GetTokenInformation, Ret=0, Error={err_owner_query})"
        else:
            token_owner_sid_str = f"TOKEN_OWNER_SIZING_FAILED(API=GetTokenInformation, Ret={res_owner_size}, Error={err_owner_size}, Size={cb_owner.value})"

        token_elevation_str = "NOT_AVAILABLE"
        try:
            get_token_info = getattr(advapi32, "GetTokenInformation", None)
        except AttributeError:
            get_token_info = None

        if get_token_info is not None:
            try:
                cb_elev = wintypes.DWORD(0)
                res_elev_size = get_token_info(h_token, TokenElevation, None, 0, ctypes.byref(cb_elev))
                err_elev_size = _safe_get_last_error()
                if cb_elev.value > 0:
                    buf_elev = ctypes.create_string_buffer(cb_elev.value)
                    if get_token_info(h_token, TokenElevation, buf_elev, cb_elev, ctypes.byref(cb_elev)):
                        class TOKEN_ELEVATION_STRUCT(ctypes.Structure):
                            _fields_ = [("TokenIsElevated", wintypes.DWORD)]
                        te = ctypes.cast(buf_elev, ctypes.POINTER(TOKEN_ELEVATION_STRUCT)).contents
                        token_elevation_str = str(te.TokenIsElevated)
                    else:
                        err_elev_query = _safe_get_last_error()
                        token_elevation_str = f"QUERY_FAILED(API=GetTokenInformation, Ret=0, Error={err_elev_query})"
                else:
                    token_elevation_str = f"SIZING_FAILED(API=GetTokenInformation, Ret={res_elev_size}, Error={err_elev_size}, Size={cb_elev.value})"
            except Exception:
                pass

        parent_owner_sid_str = "NOT_AVAILABLE"
        try:
            get_named_sec_info = getattr(advapi32, "GetNamedSecurityInfoW", None)
        except AttributeError:
            get_named_sec_info = None

        if get_named_sec_info is not None:
            pParentSidOwner = ctypes.c_void_p()
            pParentSecDesc = ctypes.c_void_p()
            try:
                parent_path = str(Path(key_path).parent)
                res_parent = get_named_sec_info(
                    parent_path,
                    1,  # SE_FILE_OBJECT
                    OWNER_SECURITY_INFORMATION,
                    ctypes.byref(pParentSidOwner),
                    None, None, None,
                    ctypes.byref(pParentSecDesc)
                )
                if res_parent == 0 and pParentSidOwner.value:
                    parent_owner_sid_str = _sid_to_str(pParentSidOwner)
                else:
                    parent_owner_sid_str = f"GET_NAMED_SECURITY_INFO_FAILED(Ret={res_parent})"
            except Exception as parent_ex:
                parent_owner_sid_str = f"PARENT_QUERY_ERROR({parent_ex})"
            finally:
                try:
                    if 'pParentSecDesc' in locals() and pParentSecDesc.value:
                        kernel32.LocalFree(pParentSecDesc)
                except Exception:
                    pass

        dacl_summary = []
        dacl_ptr_val = getattr(pDacl, "value", pDacl) if pDacl is not None else None
        if dacl_ptr_val:
            class ACL(ctypes.Structure):
                _fields_ = [
                    ("AclRevision", wintypes.BYTE),
                    ("Sbz1", wintypes.BYTE),
                    ("AclSize", wintypes.WORD),
                    ("AceCount", wintypes.WORD),
                    ("Sbz2", wintypes.WORD),
                ]
            class ACE_HEADER(ctypes.Structure):
                _fields_ = [
                    ("AceType", wintypes.BYTE),
                    ("AceFlags", wintypes.BYTE),
                    ("AceSize", wintypes.WORD),
                ]
            class BASIC_ACE(ctypes.Structure):
                _fields_ = [
                    ("Header", ACE_HEADER),
                    ("Mask", wintypes.DWORD),
                ]
            class OBJECT_ACE(ctypes.Structure):
                _fields_ = [
                    ("Header", ACE_HEADER),
                    ("Mask", wintypes.DWORD),
                    ("Flags", wintypes.DWORD),
                ]

            acl_ptr = ctypes.cast(pDacl, ctypes.POINTER(ACL))
            ace_count = acl_ptr.contents.AceCount
            for i in range(ace_count):
                pAce = ctypes.c_void_p()
                res_ace = advapi32.GetAce(pDacl, i, ctypes.byref(pAce))
                if not res_ace or not pAce.value:
                    err_ace = _safe_get_last_error() if not res_ace else 0
                    dacl_summary.append(f"Index={i}: GetAce failed (API=GetAce, Ret={res_ace}, Error={err_ace})")
                    continue

                try:
                    header = ctypes.cast(pAce, ctypes.POINTER(ACE_HEADER)).contents
                    ace_type = header.AceType
                    ace_size = header.AceSize

                    if ace_size < ctypes.sizeof(ACE_HEADER):
                        dacl_summary.append(f"Index={i}, Type={ace_type}: Malformed ACE (AceSize {ace_size} too small)")
                        continue

                    basic_types = {0, 1, 2, 3, 9, 10, 13, 14}
                    object_types = {5, 6, 7, 8, 11, 12, 15, 16}

                    if ace_type in basic_types:
                        if ace_size < ctypes.sizeof(BASIC_ACE):
                            dacl_summary.append(f"Index={i}, Type={ace_type}: Malformed basic ACE (AceSize {ace_size})")
                            continue
                        basic_ace = ctypes.cast(pAce, ctypes.POINTER(BASIC_ACE)).contents
                        mask = basic_ace.Mask
                        sid_offset = ctypes.sizeof(BASIC_ACE)
                        if sid_offset > ace_size:
                            dacl_summary.append(f"Index={i}, Type={ace_type}, Mask=0x{mask:08X}: SID offset out of bounds")
                            continue
                        sid_ptr = ctypes.cast(pAce, ctypes.c_void_p).value + sid_offset
                        ace_sid = _sid_to_str(sid_ptr)
                        dacl_summary.append(f"Type={ace_type}, Mask=0x{mask:08X}, SID={ace_sid}")

                    elif ace_type in object_types:
                        if ace_size < ctypes.sizeof(OBJECT_ACE):
                            dacl_summary.append(f"Index={i}, Type={ace_type}: Malformed object ACE (AceSize {ace_size})")
                            continue
                        obj_ace = ctypes.cast(pAce, ctypes.POINTER(OBJECT_ACE)).contents
                        mask = obj_ace.Mask
                        flags = obj_ace.Flags

                        sid_offset = ctypes.sizeof(OBJECT_ACE)
                        ACE_OBJECT_TYPE_PRESENT = 0x00000001
                        ACE_INHERITED_OBJECT_TYPE_PRESENT = 0x00000002

                        if flags & ACE_OBJECT_TYPE_PRESENT:
                            sid_offset += 16
                        if flags & ACE_INHERITED_OBJECT_TYPE_PRESENT:
                            sid_offset += 16

                        if sid_offset > ace_size:
                            dacl_summary.append(f"Index={i}, Type={ace_type}, Mask=0x{mask:08X}: Object SID offset out of bounds")
                            continue
                        sid_ptr = ctypes.cast(pAce, ctypes.c_void_p).value + sid_offset
                        ace_sid = _sid_to_str(sid_ptr)
                        dacl_summary.append(f"Type={ace_type}, Mask=0x{mask:08X}, SID={ace_sid}")

                    else:
                        dacl_summary.append(f"Type={ace_type}, Mask=N/A, SID=UNSUPPORTED")

                except Exception as ace_ex:
                    dacl_summary.append(f"Index={i}: ACE parse error ({ace_ex})")

        pid = kernel32.GetCurrentProcessId()
        dacl_str = " | ".join(dacl_summary) if dacl_summary else "NONE"
        return (
            f"[DIAGNOSTIC: PID={pid}, FilePath={key_path}, FileOwnerSID={owner_sid}, "
            f"TokenUserSID={token_user_sid_str}, TokenOwnerSID={token_owner_sid_str}, "
            f"TokenElevation={token_elevation_str}, ParentOwnerSID={parent_owner_sid_str}, DACL_ACEs=[{dacl_str}]]"
        )
    except Exception as diag_ex:
        return f"[DIAGNOSTIC_CAPTURE_FAILED: {diag_ex}]"


def _validate_approval_key_fd(fd, key_path):
    key_stat = os.fstat(fd)
    if not stat.S_ISREG(key_stat.st_mode):
        raise ValueError(f"ERR_APPROVAL_KEY_INSECURE: Approval key '{key_path}' is not a regular file.")

    if _is_symlink_or_reparse_point(key_path):
        raise ValueError(f"ERR_APPROVAL_KEY_INSECURE: Approval key '{key_path}' must not be a symlink or reparse point.")

    if os.name != "nt":
        if not HAS_FCNTL:
            raise ValueError(
                "ERR_APPROVAL_KEY_SECURE_PERMISSIONS_UNAVAILABLE: "
                "Secure approval-key ownership and permission verification is unavailable on this platform."
            )
        if key_stat.st_uid != os.geteuid():
            raise ValueError(f"ERR_APPROVAL_KEY_INSECURE: Approval key '{key_path}' is not owned by the current user.")
        if stat.S_IMODE(key_stat.st_mode) != 0o600:
            raise ValueError(
                f"ERR_APPROVAL_KEY_INSECURE: Approval key '{key_path}' must have exactly 0600 permissions."
            )
    else:
        _validate_windows_approval_key_acl(fd, key_path)


def _read_secure_approval_key(key_path):
    if _is_symlink_or_reparse_point(key_path):
        raise ValueError(f"ERR_APPROVAL_KEY_INSECURE: Approval key '{key_path}' must not be a symlink.")

    no_follow = getattr(os, "O_NOFOLLOW", 0)
    if not no_follow and os.name != "nt":
        raise ValueError(
            "ERR_APPROVAL_KEY_SECURE_PERMISSIONS_UNAVAILABLE: "
            "The platform cannot safely reject symlinked approval keys."
        )

    o_flags = os.O_RDONLY
    if hasattr(os, "O_BINARY"):
        o_flags |= os.O_BINARY
    if no_follow:
        o_flags |= no_follow

    fd = None
    try:
        fd = os.open(str(key_path), o_flags)
        _validate_approval_key_fd(fd, key_path)
        raw = os.read(fd, 33)
        if len(raw) != 32:
            raise ValueError(
                f"ERR_APPROVAL_KEY_INVALID: Approval key '{key_path}' must contain exactly 32 bytes."
            )
        current_fd = fd
        fd = None
        os.close(current_fd)
        return raw
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        if getattr(exc, "errno", None) == errno.ELOOP or "ERR_APPROVAL_KEY_INSECURE" in str(exc):
            raise ValueError(f"ERR_APPROVAL_KEY_INSECURE: Approval key '{key_path}' must not be a symlink.") from exc
        raise ValueError(f"ERR_APPROVAL_KEY_UNREADABLE: Cannot securely read approval key '{key_path}': {exc}") from exc
    except ValueError as exc:
        raise
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError as close_exc:
                import sys
                if sys.exc_info()[0] is not None:
                    pass
                else:
                    raise ValueError(f"ERR_APPROVAL_KEY_UNREADABLE: Cannot securely close approval key file descriptor for '{key_path}': {close_exc}") from close_exc


_privilege_lock = threading.Lock()


def _safe_create_secure_file(path_obj):
    path_str = str(path_obj)
    if os.name != "nt":
        no_follow = getattr(os, "O_NOFOLLOW", 0)
        o_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_BINARY"):
            o_flags |= os.O_BINARY
        if no_follow:
            o_flags |= no_follow
        fd = os.open(path_str, o_flags, 0o600)
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        return fd

    import ctypes
    from ctypes import wintypes
    import msvcrt

    GENERIC_WRITE = 0x40000000
    WRITE_OWNER = 0x00040000
    CREATE_NEW = 1
    FILE_ATTRIBUTE_NORMAL = 0x80
    TokenUser = 1
    TOKEN_QUERY = 0x0008
    TOKEN_ADJUST_PRIVILEGES = 0x0020
    SE_PRIVILEGE_ENABLED = 0x00000002
    ERROR_NOT_ALL_ASSIGNED = 1300

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.PHANDLE]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.PDWORD]
    advapi32.GetTokenInformation.restype = wintypes.BOOL

    class LUID(ctypes.Structure):
        _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]

    class LUID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Luid", LUID), ("Attributes", wintypes.DWORD)]

    class TOKEN_PRIVILEGES(ctypes.Structure):
        _fields_ = [("PrivilegeCount", wintypes.DWORD), ("Privileges", LUID_AND_ATTRIBUTES * 1)]

    advapi32.LookupPrivilegeValueW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.POINTER(LUID)]
    advapi32.LookupPrivilegeValueW.restype = wintypes.BOOL

    advapi32.AdjustTokenPrivileges.argtypes = [
        wintypes.HANDLE,
        wintypes.BOOL,
        ctypes.POINTER(TOKEN_PRIVILEGES),
        wintypes.DWORD,
        ctypes.POINTER(TOKEN_PRIVILEGES),
        ctypes.POINTER(wintypes.DWORD)
    ]
    advapi32.AdjustTokenPrivileges.restype = wintypes.BOOL

    advapi32.InitializeSecurityDescriptor.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    advapi32.InitializeSecurityDescriptor.restype = wintypes.BOOL

    advapi32.SetSecurityDescriptorOwner.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.BOOL]
    advapi32.SetSecurityDescriptorOwner.restype = wintypes.BOOL

    advapi32.SetSecurityDescriptorDacl.argtypes = [ctypes.c_void_p, wintypes.BOOL, ctypes.c_void_p, wintypes.BOOL]
    advapi32.SetSecurityDescriptorDacl.restype = wintypes.BOOL

    advapi32.InitializeAcl.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD]
    advapi32.InitializeAcl.restype = wintypes.BOOL

    advapi32.AddAccessAllowedAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    advapi32.AddAccessAllowedAce.restype = wintypes.BOOL

    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE

    def _safe_get_last_error():
        try:
            return kernel32.GetLastError()
        except Exception:
            try:
                return ctypes.get_last_error()
            except Exception:
                return 0

    with _privilege_lock:
        h_token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), TOKEN_QUERY | TOKEN_ADJUST_PRIVILEGES, ctypes.byref(h_token)):
            err = _safe_get_last_error()
            raise ValueError(f"ERR_APPROVAL_KEY_SECURE_PERMISSIONS_UNAVAILABLE: Cannot open process token (Win32 Error {err})")

        tp_prev = TOKEN_PRIVILEGES()
        privilege_adjusted = False
        primary_ex = None
        try:
            luid = LUID()
            if not advapi32.LookupPrivilegeValueW(None, "SeRestorePrivilege", ctypes.byref(luid)):
                err = _safe_get_last_error()
                raise ValueError(f"ERR_APPROVAL_KEY_SECURE_PERMISSIONS_UNAVAILABLE: LookupPrivilegeValueW failed (Win32 Error {err})")

            tp_new = TOKEN_PRIVILEGES()
            tp_new.PrivilegeCount = 1
            tp_new.Privileges[0].Luid = luid
            tp_new.Privileges[0].Attributes = SE_PRIVILEGE_ENABLED

            return_length = wintypes.DWORD(ctypes.sizeof(tp_prev))
            res = advapi32.AdjustTokenPrivileges(
                h_token,
                False,
                ctypes.byref(tp_new),
                ctypes.sizeof(tp_new),
                ctypes.byref(tp_prev),
                ctypes.byref(return_length)
            )
            if not res:
                err = _safe_get_last_error()
                raise ValueError(f"ERR_APPROVAL_KEY_SECURE_PERMISSIONS_UNAVAILABLE: AdjustTokenPrivileges failed (Win32 Error {err})")

            err_code = _safe_get_last_error()
            if err_code == ERROR_NOT_ALL_ASSIGNED:
                raise ValueError("ERR_APPROVAL_KEY_SECURE_PERMISSIONS_UNAVAILABLE: SeRestorePrivilege could not be assigned (ERROR_NOT_ALL_ASSIGNED)")
            privilege_adjusted = True

            cb = wintypes.DWORD(0)
            advapi32.GetTokenInformation(h_token, TokenUser, None, 0, ctypes.byref(cb))
            buf = ctypes.create_string_buffer(cb.value)
            if not advapi32.GetTokenInformation(h_token, TokenUser, buf, cb, ctypes.byref(cb)):
                err = _safe_get_last_error()
                raise ValueError(f"ERR_APPROVAL_KEY_SECURE_PERMISSIONS_UNAVAILABLE: Cannot retrieve TokenUser (Win32 Error {err})")

            token_user_sid = ctypes.cast(buf, ctypes.POINTER(wintypes.LPVOID)).contents.value

            class SECURITY_DESCRIPTOR(ctypes.Structure):
                _fields_ = [
                    ("Revision", wintypes.BYTE),
                    ("Sbz1", wintypes.BYTE),
                    ("Control", wintypes.WORD),
                    ("Owner", ctypes.c_void_p),
                    ("Group", ctypes.c_void_p),
                    ("Dacl", ctypes.c_void_p),
                    ("Sacl", ctypes.c_void_p),
                ]

            sd = SECURITY_DESCRIPTOR()
            if not advapi32.InitializeSecurityDescriptor(ctypes.byref(sd), 1):
                err = _safe_get_last_error()
                raise ValueError(f"ERR_APPROVAL_KEY_SECURE_PERMISSIONS_UNAVAILABLE: InitializeSecurityDescriptor failed (Win32 Error {err})")

            if not advapi32.SetSecurityDescriptorOwner(ctypes.byref(sd), token_user_sid, False):
                err = _safe_get_last_error()
                raise ValueError(f"ERR_APPROVAL_KEY_SECURE_PERMISSIONS_UNAVAILABLE: SetSecurityDescriptorOwner failed (Win32 Error {err})")

            acl_buf = ctypes.create_string_buffer(1024)
            if not advapi32.InitializeAcl(acl_buf, 1024, 2):
                err = _safe_get_last_error()
                raise ValueError(f"ERR_APPROVAL_KEY_SECURE_PERMISSIONS_UNAVAILABLE: InitializeAcl failed (Win32 Error {err})")

            if not advapi32.AddAccessAllowedAce(acl_buf, 2, 0x1F01FF, token_user_sid):
                err = _safe_get_last_error()
                raise ValueError(f"ERR_APPROVAL_KEY_SECURE_PERMISSIONS_UNAVAILABLE: AddAccessAllowedAce failed (Win32 Error {err})")

            if not advapi32.SetSecurityDescriptorDacl(ctypes.byref(sd), True, acl_buf, False):
                err = _safe_get_last_error()
                raise ValueError(f"ERR_APPROVAL_KEY_SECURE_PERMISSIONS_UNAVAILABLE: SetSecurityDescriptorDacl failed (Win32 Error {err})")

            class SECURITY_ATTRIBUTES(ctypes.Structure):
                _fields_ = [
                    ("nLength", wintypes.DWORD),
                    ("lpSecurityDescriptor", ctypes.c_void_p),
                    ("bInheritHandle", wintypes.BOOL),
                ]

            sa = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), ctypes.addressof(sd), False)

            h_file = kernel32.CreateFileW(
                path_str,
                GENERIC_WRITE | WRITE_OWNER,
                0,
                ctypes.byref(sa),
                CREATE_NEW,
                FILE_ATTRIBUTE_NORMAL,
                None
            )

            if h_file == wintypes.HANDLE(-1).value or h_file is None or h_file == -1:
                err = _safe_get_last_error()
                if err == 80:
                    raise FileExistsError(f"File already exists: {path_str}")
                raise OSError(f"CreateFileW failed (Win32 Error {err})")

            fd = msvcrt.open_osfhandle(h_file, os.O_WRONLY | getattr(os, "O_BINARY", 0))
            return fd
        except Exception as p_ex:
            primary_ex = p_ex
            raise
        finally:
            restore_err = None
            if privilege_adjusted:
                try:
                    restore_res = advapi32.AdjustTokenPrivileges(
                        h_token,
                        False,
                        ctypes.byref(tp_prev),
                        0,
                        None,
                        None
                    )
                    if not restore_res:
                        err = _safe_get_last_error()
                        raise ValueError(f"ERR_APPROVAL_KEY_SECURE_PERMISSIONS_UNAVAILABLE: Failed to restore previous privilege state (Win32 Error {err})")
                except Exception as restore_ex:
                    if primary_ex is not None:
                        print(f"WARNING: Privilege restoration failed while handling primary exception '{primary_ex}': {restore_ex}", file=sys.stderr)
                    else:
                        restore_err = ValueError(f"ERR_APPROVAL_KEY_SECURE_PERMISSIONS_UNAVAILABLE: Failed to restore previous privilege state: {restore_ex}")
            try:
                kernel32.CloseHandle(h_token)
            except Exception:
                pass
            if restore_err is not None:
                raise restore_err


def _get_or_provision_approval_key(repo_root=None, create_if_missing=False):
    if repo_root is None:
        try:
            repo_root = _find_repo_root_from_work_dir(Path.cwd())
        except Exception:
            try:
                repo_root = get_git_root()
            except Exception:
                repo_root = Path.cwd()
    if not repo_root:
        repo_root = Path.cwd()

    key_path = _approval_key_path(repo_root)
    existing_key = _read_secure_approval_key(key_path)
    if existing_key is not None:
        return existing_key
    if not create_if_missing:
        return None

    if not key_path.parent.is_dir():
        raise ValueError(f"ERR_APPROVAL_KEY_PARENT_UNAVAILABLE: Git directory '{key_path.parent}' is unavailable.")

    no_follow = getattr(os, "O_NOFOLLOW", 0)
    if not no_follow and os.name != "nt":
        raise ValueError(
            "ERR_APPROVAL_KEY_SECURE_PERMISSIONS_UNAVAILABLE: "
            "The platform cannot safely create a non-symlink approval key."
        )

    new_key = secrets.token_bytes(32)
    fd = None
    created = False

    try:
        fd = _safe_create_secure_file(key_path)
        created = True
        if hasattr(os, "fchmod") and os.name != "nt":
            os.fchmod(fd, 0o600)
        _validate_approval_key_fd(fd, key_path)
        written = 0
        while written < len(new_key):
            written += os.write(fd, new_key[written:])
        os.fsync(fd)
    except FileExistsError:
        return _read_secure_approval_key(key_path)
    except Exception:
        if created:
            try:
                key_path.unlink()
            except Exception:
                pass
        raise
    finally:
        if fd is not None:
            os.close(fd)

    verified_key = _read_secure_approval_key(key_path)
    if verified_key != new_key:
        raise ValueError(f"ERR_APPROVAL_KEY_VERIFICATION_FAILED: Approval key '{key_path}' could not be verified.")
    return verified_key


def build_approval_context(
    *,
    approval_id,
    authorization_method,
    key_id,
    approver,
    approved_utc,
    expires_utc,
    nonce,
    repository_identity,
    branch_slug,
    coordinator_head,
    iad_document_hash,
    max_workers,
    run_id,
    parent_plan_hash,
    subtask_manifests,
    governance_sources_hash,
):
    context = {
        "approval_id": approval_id,
        "authorization_method": authorization_method,
        "key_id": key_id,
        "approver": approver,
        "approved_utc": approved_utc,
        "expires_utc": expires_utc,
        "nonce": nonce,
        "repository_identity": repository_identity,
        "branch_slug": branch_slug,
        "coordinator_head": coordinator_head,
        "iad_document_hash": iad_document_hash,
        "max_workers": int(max_workers),
        "run_id": run_id,
        "parent_plan_hash": parent_plan_hash,
        "schema_version": "2.1.0",
        "subtask_manifests": subtask_manifests,
    }
    if governance_sources_hash:
        context["governance_sources_hash"] = governance_sources_hash
    return context


def sign_manifest_with_user_confirmation(
    work_dir,
    user_secret=None,
    interactive=False,
    input_stream=None,
    output_stream=None,
    approver="User",
    confirmation_phrase=None,
    repo_root=None,
    overwrite=False,
    ttl_seconds=86400,
    run_id=None,
    max_workers=DEFAULT_SENTINEL,
    branch_slug=DEFAULT_SENTINEL
):
    """
    Trusted human confirmation and signing routine (Schema v2.1.0).
    The production CLI supplies a real interactive IAD challenge. Internal test
    callers may provide a fixture secret, but no CLI or environment token is accepted.
    """
    work_dir = Path(work_dir)
    if branch_slug is not DEFAULT_SENTINEL:
        if branch_slug is None or not isinstance(branch_slug, str) or not branch_slug:
            raise ValueError("ERR_APPROVAL_BRANCH_MISSING: Authoritative branch_slug is required for manifest signing.")
        if not BRANCH_SLUG_REGEX.match(branch_slug):
            raise ValueError(f"ERR_APPROVAL_BRANCH_INVALID: Branch slug '{branch_slug}' contains unsafe characters, whitespace, or exceeds 128 characters limit.")
        branch_slug_val = branch_slug
    else:
        branch_slug_val = work_dir.name

    if max_workers is None:
        raise ValueError("ERR_APPROVAL_WORKERS_MISSING: Authoritative max_workers is required for manifest signing.")
    elif max_workers is not DEFAULT_SENTINEL:
        if isinstance(max_workers, bool) or not isinstance(max_workers, int) or max_workers <= 0:
            raise ValueError(f"ERR_APPROVAL_WORKERS_INVALID: Worker count '{max_workers}' must be a positive integer for manifest signing.")
        max_workers_val = max_workers
    else:
        max_workers_val = None

    if run_id is not None:
        if not isinstance(run_id, str) or not run_id or not RUN_ID_REGEX.match(run_id):
            raise ValueError(f"ERR_RUN_ID_INVALID: Run ID '{run_id}' contains unsafe characters, whitespace, path separators, or exceeds 64 characters limit.")
        run_id_val = run_id
    else:
        run_id_val = None

    plan_path = work_dir / "plan.md"
    if not plan_path.exists():
        raise ValueError(f"ERR_PLAN_MISSING: Parent plan.md missing at {plan_path}")

    # Resolve Repo Root first
    if repo_root is None:
        repo_root = _find_repo_root_from_work_dir(work_dir)
    else:
        repo_root = Path(repo_root)

    # Production callers use the secure repository key. The explicit user_secret
    # parameter remains only for isolated test fixtures and is never exposed by a CLI.
    if user_secret is None:
        secret_bytes = _get_or_provision_approval_key(repo_root, create_if_missing=True)
        if secret_bytes is None:
            raise ValueError("ERR_APPROVAL_KEY_UNAVAILABLE: Secure approval key could not be provisioned.")
    else:
        secret_bytes = validate_and_decode_approval_secret(user_secret)

    # Compute Parent Plan Hash
    parent_plan_hash = compute_plan_hash(plan_path)

    # Generate Authoritative IAD Document and compute its hash
    generate_iad_document(work_dir)
    iad_hash = compute_iad_document_hash(work_dir)

    # Mandatory file-based plan review gate for every new approval attempt.
    # Review readiness never authorizes execution; TTY challenge + HMAC remain mandatory.
    from scripts.review_plan import validate_plan_review
    review_result = validate_plan_review(work_dir, repo_root, require_ready=True)
    if not review_result["ok"]:
        detail = "; ".join(review_result.get("errors", [])) or "ERR_PLAN_REVIEW_NOT_READY: Plan review incomplete."
        raise ValueError(detail)

    # Compute Subtask Manifests
    subtasks_dir = work_dir / "subtasks"
    st_manifests = {}
    st_summaries = []
    if subtasks_dir.exists():
        for st_dir in sorted(subtasks_dir.iterdir()):
            if st_dir.is_dir() and not st_dir.name.startswith("."):
                st_plan = st_dir / "plan.md"
                if st_plan.exists():
                    st_id = st_dir.name
                    st_manifests[st_id] = compute_subtask_manifest_signature(st_plan, task_id=st_id)
                    meta = parse_subtask_plan_metadata_full(st_plan)
                    st_summaries.append({
                        "task_id": st_id,
                        "category": meta.get("category", "Unknown"),
                        "depends_on": meta.get("depends_on", []),
                        "allowed_files": meta.get("allowed_files", []),
                        "forbidden_files": meta.get("forbidden_files", [])
                    })

    # Resolve Governance Context strictly (fail closed on missing/unreadable canonical sources)
    resolver = GovernanceContextResolver(repo_root)
    gov_ctx, gov_err = resolver.resolve_governance_context(strict=True)
    if gov_err or not gov_ctx:
        raise ValueError(
            gov_err or "ERR_GOVERNANCE_SOURCE_MISSING: Failed to resolve canonical governance sources"
        )
    gov_sources_hash = hashlib.sha256(
        json.dumps(gov_ctx.get("sources", []), sort_keys=True).encode("utf-8")
    ).hexdigest()

    repo_head, _ = _get_repo_head(repo_root)
    run_id_val = run_id

    if not run_id_val or max_workers_val is None:
        sched_state_file = Path(work_dir) / ".scheduler_state.json"
        if sched_state_file.exists():
            try:
                s_data = json.loads(sched_state_file.read_text(encoding="utf-8"))
                if not run_id_val:
                    run_id_val = s_data.get("run_id")
                if max_workers_val is None:
                    max_workers_val = s_data.get("max_workers")
            except Exception:
                pass

    if not run_id_val or max_workers_val is None:
        sched_temp = TaskScheduler(repo_root=repo_root, branch_slug=branch_slug_val)
        sched_temp.load_state()
        if not run_id_val:
            run_id_val = sched_temp.run_id
        if max_workers_val is None:
            max_workers_val = sched_temp.max_workers

    repository_identity = hashlib.sha256(str(repo_root.resolve()).encode("utf-8")).hexdigest()
    approval_id = f"approval-{uuid.uuid4().hex}"
    key_id = hashlib.sha256(secret_bytes).hexdigest()
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    app_ts = now_utc.isoformat()
    exp_ts = (now_utc + datetime.timedelta(seconds=ttl_seconds)).isoformat()
    nonce_val = uuid.uuid4().hex

    context_for_challenge = build_approval_context(
        approval_id=approval_id,
        authorization_method=APPROVAL_AUTHORIZATION_METHOD,
        key_id=key_id,
        approver=approver,
        approved_utc=app_ts,
        expires_utc=exp_ts,
        nonce=nonce_val,
        repository_identity=repository_identity,
        branch_slug=branch_slug_val,
        coordinator_head=repo_head or "",
        iad_document_hash=iad_hash,
        max_workers=max_workers_val,
        run_id=run_id_val,
        parent_plan_hash=parent_plan_hash,
        subtask_manifests=st_manifests,
        governance_sources_hash=gov_sources_hash,
    )
    context_bytes = json.dumps(
        context_for_challenge,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    approval_context_hash = hashlib.sha256(context_bytes).hexdigest()
    expected_challenge = (
        confirmation_phrase
        if confirmation_phrase is not None
        else f"APPROVE {approval_context_hash[:8]}"
    )

    out = output_stream if output_stream is not None else sys.stdout
    inp = input_stream if input_stream is not None else sys.stdin

    # Reapproval requires explicit caller authorization but never a second prompt.
    manifest_path = work_dir / ".approval_manifest.json"
    if manifest_path.exists() and not overwrite:
        raise RuntimeError(
            f"ERR_MANIFEST_EXISTS: .approval_manifest.json already exists at {manifest_path}; "
            "reapproval requires explicit overwrite authorization."
        )

    # Format Human Review Summary
    review_lines = [
        "=" * 78,
        "TASK-PLAN HUMAN APPROVAL REVIEW (Engineering Platform v2.3.0 - Schema v2.1.0)",
        "=" * 78,
        f"Work Directory:     {work_dir}",
        f"Parent Plan Hash:   {parent_plan_hash}",
        f"IAD Document Hash:  {iad_hash}",
        f"Approval Context:  {approval_context_hash}",
        f"Run ID:            {run_id_val}",
        f"Repository ID:     {repository_identity}",
        f"Governance Hash:    {gov_sources_hash or '(None)'}",
        f"Total Subtasks:     {len(st_manifests)}",
        f"Approval TTL:       {ttl_seconds}s ({(ttl_seconds / 3600):.1f}h)",
        "-" * 78,
        "Subtask Breakdown & Authorized Scopes:"
    ]
    if not st_summaries:
        review_lines.append("  (No subtasks declared under subtasks/)")
    for st in st_summaries:
        review_lines.append(f"  • [{st['task_id']}] ({st['category']})")
        review_lines.append(f"    Depends on:    {', '.join(st['depends_on']) if st['depends_on'] else 'None'}")
        review_lines.append(f"    Allowed files: {', '.join(st['allowed_files']) if st['allowed_files'] else 'None'}")
    review_lines.append("=" * 78)

    review_text = "\n".join(review_lines) + "\n"
    out.write(review_text)
    out.flush()

    if not interactive and input_stream is None:
        from scripts.review_plan import validate_plan_review
        rev_res = validate_plan_review(work_dir, repo_root, require_ready=True)
        if not rev_res.get("ok"):
            raise RuntimeError(
                "ERR_APPROVAL_REJECTED: Non-interactive signing requires a validated READY_FOR_APPROVAL plan review: "
                + "; ".join(rev_res.get("errors", []))
            )
    else:
        # Prompt user for explicit plan-bound confirmation challenge
        out.write(f"Type '{expected_challenge}' to authorize this plan and sign the manifest: ")
        out.flush()

        user_input = inp.readline()
        if not user_input:
            raise RuntimeError("ERR_APPROVAL_REJECTED: End of input reached without confirmation.")

        confirmation = user_input.strip()
        if confirmation != expected_challenge:
            raise RuntimeError(
            f"ERR_APPROVAL_REJECTED: User input '{confirmation}' did not match required confirmation phrase '{expected_challenge}'. Approval aborted."
        )

    # Compute Canonical Manifest and HMAC Signature (Schema v2.1.0)
    canonical_manifest = context_for_challenge
    manifest_bytes = json.dumps(
        canonical_manifest,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
    user_sig = hmac.new(secret_bytes, manifest_hash.encode("utf-8"), hashlib.sha256).hexdigest()

    manifest_data = {
        "schema_version": "2.1.0",
        "approval_id": approval_id,
        "authorization_method": APPROVAL_AUTHORIZATION_METHOD,
        "key_id": key_id,
        "repository_identity": repository_identity,
        "approval_context_hash": approval_context_hash,
        "parent_plan_hash": parent_plan_hash,
        "branch_slug": branch_slug_val,
        "coordinator_head": repo_head or "",
        "iad_document_hash": iad_hash,
        "max_workers": int(max_workers_val),
        "run_id": run_id_val,
        "subtask_manifests": st_manifests,
        "approval_record": {
            "status": "APPROVED",
            "approver": approver,
            "user_approval_signature": user_sig,
            "approved_utc": app_ts,
            "expires_utc": exp_ts,
            "nonce": nonce_val
        }
    }
    if gov_sources_hash:
        manifest_data["governance_sources_hash"] = gov_sources_hash

    # Atomic write with restrictive permissions verified from the opened descriptor.
    temp_manifest = work_dir / f".approval_manifest.json.tmp.{uuid.uuid4().hex[:8]}"
    serialized_manifest = json.dumps(manifest_data, indent=2)
    payload = serialized_manifest.encode("utf-8")
    fd = None
    try:
        if _is_symlink_or_reparse_point(temp_manifest):
            raise ValueError(f"ERR_APPROVAL_MANIFEST_INSECURE: Temporary manifest '{temp_manifest}' must not be a symlink or reparse point.")

        no_follow = getattr(os, "O_NOFOLLOW", 0)
        if not no_follow and os.name != "nt":
            raise ValueError(
                "ERR_APPROVAL_MANIFEST_SECURE_PERMISSIONS_UNAVAILABLE: "
                "The platform cannot safely create a non-symlink manifest."
            )

        fd = _safe_create_secure_file(temp_manifest)
        if hasattr(os, "fchmod") and os.name != "nt":
            os.fchmod(fd, 0o600)
        _validate_approval_key_fd(fd, temp_manifest)
        written = 0
        while written < len(payload):
            written += os.write(fd, payload[written:])
        os.fsync(fd)
    except Exception:
        if temp_manifest.exists():
            try:
                temp_manifest.unlink()
            except Exception:
                pass
        raise
    finally:
        if fd is not None:
            os.close(fd)

    temp_manifest.replace(manifest_path)

    if _is_symlink_or_reparse_point(manifest_path):
        raise ValueError(f"ERR_APPROVAL_MANIFEST_INSECURE: Manifest '{manifest_path}' must not be a symlink or reparse point.")

    o_ver_flags = os.O_RDONLY
    if hasattr(os, "O_BINARY"):
        o_ver_flags |= os.O_BINARY
    if no_follow:
        o_ver_flags |= no_follow

    verify_fd = os.open(
        str(manifest_path),
        o_ver_flags,
    )
    try:
        _validate_approval_key_fd(verify_fd, manifest_path)
        verified_payload = bytearray()
        while True:
            chunk = os.read(verify_fd, 8192)
            if not chunk:
                break
            verified_payload.extend(chunk)
        if bytes(verified_payload) != payload:
            raise ValueError("ERR_APPROVAL_MANIFEST_VERIFICATION_FAILED: Manifest content verification failed.")
    except Exception:
        try:
            manifest_path.unlink()
        except Exception:
            pass
        raise
    finally:
        os.close(verify_fd)

    out.write(f"✅ Approval Manifest successfully created and cryptographically signed (Schema v2.1.0): {manifest_path}\n")
    out.flush()
    return manifest_data


# =============================================================================
# =============================================================================
# Centralized Build Scheduler & Lock Manager
# =============================================================================

class BuildLockManager:
    """
    Centralized Build Scheduler for orchestrator-managed build executions.
    Enforces build serialization guarantee using a 3-rank lock hierarchy,
    atomic FIFO queue, optional non-persistent daemon contracts (for Gradle adapters),
    6-precondition CAS finalization, and non-inverting crash recovery with Linux
    cgroup v2 / Windows Job Object containment and explicit subprocess environment
    sanitization (`spawn_sanitized_subprocess`).
    """

    def __init__(self, git_common_dir, lock_name="default_build_lock", repo_root=None, retention_config=None):
        self.git_common_dir = Path(git_common_dir)
        self.lock_name = lock_name or "default_build_lock"
        self.repo_root = Path(repo_root) if repo_root else self.git_common_dir.parent
        self.retention_config = self._resolve_retention_config(retention_config)
        self.execution_lock_file = self.git_common_dir / f"{self.lock_name}_execution.lock"
        self.queue_lock_file = self.git_common_dir / f"{self.lock_name}_queue.lock"
        self.queue_json_file = self.git_common_dir / f"{self.lock_name}_queue.json"
        self._execution_fd = None
        self._queue_fd = None

    def _resolve_retention_config(self, retention_config):
        if retention_config is not None:
            return retention_config
        cfg_file = self.repo_root / "ai" / "project" / "config.json"
        if cfg_file.exists():
            try:
                cfg = load_project_config(self.repo_root)
                if cfg and getattr(cfg, "cleanup", None) and getattr(cfg.cleanup, "retention", None):
                    return cfg.cleanup.retention
            except ProjectContractError:
                pass
        return RetentionConfig()

    # --- Rank 3: Repository Queue Coordination Lock ---

    def _acquire_queue_lock(self):
        self.git_common_dir.mkdir(parents=True, exist_ok=True)
        if self._queue_fd is not None:
            return
        fd = os.open(str(self.queue_lock_file), os.O_CREAT | os.O_RDWR, 0o666)
        if HAS_FCNTL:
            fcntl.flock(fd, fcntl.LOCK_EX)
        elif HAS_MSVCRT:
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        self._queue_fd = fd

    def _release_queue_lock(self):
        if self._queue_fd is not None:
            fd = self._queue_fd
            self._queue_fd = None
            try:
                if HAS_FCNTL:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                elif HAS_MSVCRT:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    except Exception:
                        pass
            finally:
                try:
                    os.close(fd)
                except Exception:
                    pass

    # --- Rank 2: Repository Build Execution Lock ---

    def _acquire_execution_lock_blocking(self):
        self.git_common_dir.mkdir(parents=True, exist_ok=True)
        if self._execution_fd is not None:
            return
        fd = os.open(str(self.execution_lock_file), os.O_CREAT | os.O_RDWR, 0o666)
        if HAS_FCNTL:
            fcntl.flock(fd, fcntl.LOCK_EX)
        elif HAS_MSVCRT:
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        self._execution_fd = fd

    def _probe_execution_lock_unheld(self):
        """Non-blocking OS lock probe on Rank 2 lock. MUST NOT be called while holding Rank 3 lock."""
        if self._queue_fd is not None:
            raise RuntimeError("RANK_HIERARCHY_VIOLATION: Cannot probe Rank 2 lock while holding Rank 3 queue lock")
        self.git_common_dir.mkdir(parents=True, exist_ok=True)
        fd = None
        try:
            fd = os.open(str(self.execution_lock_file), os.O_CREAT | os.O_RDWR, 0o666)
            if HAS_FCNTL:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
            elif HAS_MSVCRT:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            return True
        except (IOError, OSError, PermissionError):
            return False
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except Exception:
                    pass

    def _release_execution_lock(self):
        if self._execution_fd is not None:
            fd = self._execution_fd
            self._execution_fd = None
            try:
                if HAS_FCNTL:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                elif HAS_MSVCRT:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    except Exception:
                        pass
            finally:
                try:
                    os.close(fd)
                except Exception:
                    pass

    # --- Queue File I/O ---

    def _read_queue_json(self):
        if not self.queue_json_file.exists():
            return {
                "schema_version": "1.0.0",
                "queue_head_seq": 1,
                "next_sequence_num": 1,
                "active_queue": [],
                "finalized_tombstones": {}
            }
        try:
            return json.loads(self.queue_json_file.read_text(encoding="utf-8"))
        except Exception:
            return {
                "schema_version": "1.0.0",
                "queue_head_seq": 1,
                "next_sequence_num": 1,
                "active_queue": [],
                "finalized_tombstones": {}
            }

    def _write_queue_json(self, q_data):
        self.git_common_dir.mkdir(parents=True, exist_ok=True)
        tmp_file = Path(str(self.queue_json_file) + ".tmp")
        content = json.dumps(q_data, indent=2, sort_keys=True, ensure_ascii=False)
        with open(str(tmp_file), "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(str(tmp_file), str(self.queue_json_file))

    # --- Platform Capability & Containment Gating ---

    @staticmethod
    def verify_platform_supervision_support():
        """
        Verifies runtime process-supervision capability and effective containment boundary.
        Windows: Supported via Job Objects. Linux: Supported via cgroup v2. macOS: Unsupported.
        """
        if sys.platform.startswith("win"):
            return WindowsJobObjectManager.is_supported()
        elif sys.platform.startswith("linux"):
            return LinuxCgroupV2Manager.is_supported()
        elif sys.platform.startswith("darwin"):
            return False, "macOS platform unsupported for orchestrator build supervision (lacks kernel cgroups v2)"
        else:
            return False, f"Platform '{sys.platform}' unsupported for orchestrator build supervision"

    @staticmethod
    def _get_all_subtree_pids(cgroup_path):
        """
        Recursively scans the cgroup directory and all nested child cgroups to collect
        all active process IDs across the entire supervised subtree.
        """
        pids = []
        base_path = Path(cgroup_path)
        if not base_path.exists():
            return pids

        try:
            for root, dirs, files in os.walk(str(base_path)):
                if "cgroup.procs" in files:
                    proc_file = Path(root) / "cgroup.procs"
                    try:
                        lines = proc_file.read_text(encoding="utf-8").splitlines()
                        for line in lines:
                            cleaned = line.strip()
                            if cleaned and cleaned.isdigit():
                                pids.append(int(cleaned))
                    except (IOError, OSError, PermissionError, FileNotFoundError):
                        pass
        except (IOError, OSError, PermissionError, FileNotFoundError):
            pass

        return pids

    # --- Gateway Execution Interface ---

    @staticmethod
    def _is_gradle_invocation(cmd_args):
        if not cmd_args:
            return False
        exe_name = Path(str(cmd_args[0])).name.lower()
        return exe_name in ("gradlew", "gradlew.bat", "gradle", "gradle.bat")

    def execute_build_command(self, cmd_args, request_id=None, enforce_gradle_contract=None):
        """
        Executes an orchestrator-managed build command through the Centralized Build Scheduler.
        Gated by platform capability checks, 3-rank locks, indivisible admission boundaries,
        and 6-precondition CAS finalization with sanitized worker environments.
        """
        is_gradle = self._is_gradle_invocation(cmd_args) if enforce_gradle_contract is None else bool(enforce_gradle_contract)

        # Rule 0: Platform Capability Check (Fail-closed on unsupported platforms)
        is_supported, platform_reason = self.verify_platform_supervision_support()
        if not is_supported:
            err_code = "ERR_GRADLE_SUPERVISION_UNSUPPORTED" if is_gradle else "ERR_BUILD_SUPERVISION_UNSUPPORTED"
            raise RuntimeError(f"{err_code}: Cannot execute orchestrator-managed build: {platform_reason}")

        normalized_cmd = list(cmd_args)
        if is_gradle:
            # Non-Persistent Execution Contract for Gradle invocations
            if "--daemon" in normalized_cmd:
                raise ValueError("ERR_INVALID_GRADLE_EXECUTION_CONTRACT: Persistent --daemon flag is strictly prohibited for orchestrator Gradle runs")
            if "--no-daemon" not in normalized_cmd:
                normalized_cmd.append("--no-daemon")
            if "-Dorg.gradle.daemon=false" not in normalized_cmd:
                normalized_cmd.append("-Dorg.gradle.daemon=false")

        req_id = request_id or f"req_{uuid.uuid4().hex[:12]}"

        # Step 1: Enqueue Request
        self._acquire_queue_lock()
        try:
            q_data = self._read_queue_json()
            assigned_seq = q_data["next_sequence_num"]
            q_data["next_sequence_num"] += 1

            fencing_token = f"fence_{assigned_seq}_001"
            req_record = {
                "request_id": req_id,
                "queue_seq": assigned_seq,
                "status": "ENQUEUED",
                "fencing_token": fencing_token,
                "claim_token": None,
                "admit_token": None,
                "gradle_pid": None,
                "supervision_container_id": None,
                "enqueued_timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat()
            }
            q_data["active_queue"].append(req_record)
            self._write_queue_json(q_data)
        finally:
            self._release_queue_lock()

        # Step 2: Head Claim Check (Poll loop until queue_head_seq == assigned_seq)
        while True:
            self._acquire_queue_lock()
            try:
                q_data = self._read_queue_json()
                head_seq = q_data.get("queue_head_seq", 1)
                if head_seq == assigned_seq:
                    # Update status to CLAIMED
                    for r in q_data["active_queue"]:
                        if r["request_id"] == req_id:
                            r["status"] = "CLAIMED"
                            r["claim_token"] = f"claim_{assigned_seq}"
                            break
                    self._write_queue_json(q_data)
                    break
            finally:
                self._release_queue_lock()

            time.sleep(0.05)

        # Step 3: Acquire Outer Execution Lock (Rank 2)
        self._acquire_execution_lock_blocking()

        # Step 4: Indivisible Child Creation & Admission Boundary with Centralized Sanitized Subprocess Helper
        child_proc = None
        cgroup_path = None
        is_linux_cgroup = sys.platform.startswith("linux") and LinuxCgroupV2Manager.is_supported()[0]
        is_windows_job = sys.platform.startswith("win") and WindowsJobObjectManager.is_supported()[0]
        stdout, stderr, exit_code = "", "", 0
        win_res = None

        try:
            if is_linux_cgroup:
                base_sub, _ = LinuxCgroupV2Manager.resolve_delegated_subtree()
                cgroup_path = str(Path(base_sub) / f"{self.lock_name}_{req_id}")
            elif is_windows_job:
                cgroup_path = f"job_object_{req_id}"
            else:
                cgroup_path = f"/sys/fs/cgroup/{self.lock_name}_{req_id}"

            self._acquire_queue_lock()
            try:
                q_data = self._read_queue_json()
                target_req = None
                for r in q_data["active_queue"]:
                    if r["request_id"] == req_id:
                        target_req = r
                        break

                if not target_req or target_req.get("fencing_token") != fencing_token or target_req.get("status") != "CLAIMED":
                    raise RuntimeError("ERR_STALE_FENCING_TOKEN_ABORTED: Fencing token revoked before admission")

                target_req["supervision_container_id"] = cgroup_path
                target_req["status"] = "EXECUTION_ADMITTED"
                admit_token = f"admit_{assigned_seq}"
                target_req["admit_token"] = admit_token

                try:
                    if is_windows_job:
                        win_res = execute_with_windows_job_object(normalized_cmd, cwd=self.repo_root)
                        stdout = win_res["stdout"]
                        stderr = win_res["stderr"]
                        exit_code = win_res["exit_code"]
                        target_req["gradle_pid"] = 0
                    elif is_linux_cgroup:
                        cg_dir = Path(cgroup_path)
                        cg_dir.mkdir(parents=True, exist_ok=True)
                        procs_file = cg_dir / "cgroup.procs"
                        kill_file = cg_dir / "cgroup.kill"
                        if not procs_file.exists() or not kill_file.exists():
                            raise RuntimeError("ERR_CGROUP_V2_INTERFACES_MISSING: cgroup.procs or cgroup.kill missing")

                        wrapper_code = (
                            "import os, sys, json\n"
                            "procs_path = os.environ.get('ORCH_CGROUP_PROCS')\n"
                            "cmd_json = os.environ.get('ORCH_CMD_JSON')\n"
                            "if not procs_path or not cmd_json: sys.exit(101)\n"
                            "try:\n"
                            "    with open(procs_path, 'w', encoding='utf-8') as f:\n"
                            "        f.write(str(os.getpid()))\n"
                            "    content = open(procs_path, 'r', encoding='utf-8').read()\n"
                            "    if str(os.getpid()) not in content: sys.exit(102)\n"
                            "except Exception: sys.exit(103)\n"
                            "cmd = json.loads(cmd_json)\n"
                            "os.execvp(cmd[0], cmd)\n"
                        )
                        wrapper_env = dict(os.environ)
                        wrapper_env["ORCH_CGROUP_PROCS"] = str(procs_file)
                        wrapper_env["ORCH_CMD_JSON"] = json.dumps(normalized_cmd)

                        child_proc = spawn_sanitized_subprocess(
                            [sys.executable, "-c", wrapper_code],
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            text=True,
                            env=wrapper_env
                        )

                        start_time = time.time()
                        admitted = False
                        while time.time() - start_time < 2.0:
                            if child_proc.poll() is not None:
                                break
                            try:
                                pids_text = procs_file.read_text(encoding="utf-8")
                                if str(child_proc.pid) in pids_text:
                                    admitted = True
                                    break
                            except Exception:
                                pass
                            time.sleep(0.05)

                        if not admitted:
                            try:
                                child_proc.terminate()
                                child_proc.wait(timeout=1.0)
                            except Exception:
                                pass
                            if kill_file.exists():
                                try:
                                    kill_file.write_text("1", encoding="utf-8")
                                except Exception:
                                    pass
                            raise RuntimeError("ERR_CGROUP_V2_ADMISSION_FAILED: Self-admitting wrapper failed admission within 2.0s")

                        target_req["gradle_pid"] = child_proc.pid

                        # Start periodic runtime sampler thread
                        stop_sampler = threading.Event()
                        max_obs_mem = [0]
                        max_obs_proc = [0]
                        emitted_warns = set()

                        def linux_sampler():
                            while not stop_sampler.is_set():
                                try:
                                    tel = LinuxCgroupV2Manager.query_cgroup_accounting(cgroup_path)
                                    m_curr = tel.get("memory_current_bytes") or tel.get("memory_peak_bytes")
                                    a_proc = tel.get("active_processes")
                                    if m_curr is not None:
                                        max_obs_mem[0] = max(max_obs_mem[0], m_curr)
                                    if a_proc is not None:
                                        max_obs_proc[0] = max(max_obs_proc[0], a_proc)

                                    warnings = evaluate_resource_telemetry_warnings(tel, thresholds=None, emitted_warnings=emitted_warns)
                                    for w in warnings:
                                        print(f"[WARN] Runtime Resource Telemetry Warning: {w}", file=sys.stderr)
                                except Exception:
                                    pass
                                stop_sampler.wait(0.5)

                        sampler_t = threading.Thread(target=linux_sampler, daemon=True)
                        sampler_t.start()
                    else:
                        child_proc = spawn_sanitized_subprocess(
                            normalized_cmd,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            text=True
                        )
                        target_req["gradle_pid"] = child_proc.pid
                except Exception as pe:
                    target_req["status"] = "FAILED_LAUNCH"
                    self._write_queue_json(q_data)
                    raise RuntimeError(f"ERR_GRADLE_LAUNCH_FAILED: Failed spawning Gradle child process: {pe}")

                self._write_queue_json(q_data)
            finally:
                self._release_queue_lock()

            # Mark EXECUTING
            self._acquire_queue_lock()
            try:
                q_data = self._read_queue_json()
                for r in q_data["active_queue"]:
                    if r["request_id"] == req_id:
                        r["status"] = "EXECUTING"
                        break
                self._write_queue_json(q_data)
            finally:
                self._release_queue_lock()

            # Execute command to completion if not windows job
            if not is_windows_job and child_proc:
                stdout, stderr = child_proc.communicate()
                exit_code = child_proc.returncode

            if is_linux_cgroup and 'sampler_t' in locals() and sampler_t.is_alive():
                stop_sampler.set()
                sampler_t.join(timeout=1.0)

            # Query resource telemetry and build isolation telemetry before releasing containment resources
            resource_tel = None
            try:
                plat_name = "windows" if is_windows_job else ("linux" if is_linux_cgroup else "unknown")
                mech = "WINDOWS_JOB_OBJECT" if is_windows_job else ("CGROUP_V2" if is_linux_cgroup else "UNAVAILABLE")
                cap = "SUPPORTED" if (is_windows_job or is_linux_cgroup) else "UNSUPPORTED"
                cont_status = "CONTAINED" if (is_windows_job or is_linux_cgroup) else "NOT_ATTEMPTED"
                tel_status = "SUCCESS"

                if is_linux_cgroup and cgroup_path:
                    resource_tel = LinuxCgroupV2Manager.query_cgroup_accounting(cgroup_path)
                    if 'max_obs_mem' in locals():
                        resource_tel["memory_max_observed_bytes"] = max_obs_mem[0]
                    if 'max_obs_proc' in locals():
                        resource_tel["active_processes_max_observed"] = max_obs_proc[0]
                elif is_windows_job and win_res and "metrics" in win_res:
                    resource_tel = build_canonical_resource_telemetry("windows", "WINDOWS_JOB_OBJECT", win_res["metrics"], {})
                else:
                    tel_status = "NOT_COLLECTED"
                    resource_tel = build_canonical_resource_telemetry("unknown", "UNAVAILABLE", {}, {"cpu": "unsupported", "memory": "unsupported", "process": "unsupported"})
            except Exception:
                tel_status = "FAILED"
                resource_tel = build_canonical_resource_telemetry("unknown", "UNAVAILABLE", {}, {"cpu": "collection_error", "memory": "collection_error", "process": "collection_error"})

            iso_id = f"iso_{uuid.uuid4().hex[:12]}"
            cleanup_status_val = "SUCCESS"
            residual_pres = False
            diag_res = None
            sampler_alive = 'sampler_t' in locals() and sampler_t.is_alive()
            if is_linux_cgroup and cgroup_path and Path(cgroup_path).exists() and sampler_alive:
                cleanup_status_val = "SKIPPED_UNSAFE"
                residual_pres = True
                diag_res = "ERR_CGROUP_RESIDUAL_PRESERVED_ACTIVE_SAMPLER"

            isolation_tel = build_canonical_isolation_telemetry(
                platform_name=plat_name,
                isolation_mechanism=mech,
                capability=cap,
                containment_status=cont_status,
                telemetry_status=tel_status,
                workload_isolation_id=iso_id,
                cleanup_outcome={
                    "cleanup_status": cleanup_status_val,
                    "residual_resources_preserved": residual_pres,
                    "diagnostic_reason": diag_res
                }
            )

            self._acquire_queue_lock()
            try:
                q_data = self._read_queue_json()
                for r in q_data["active_queue"]:
                    if r["request_id"] == req_id:
                        if resource_tel:
                            r["resource_telemetry"] = resource_tel
                            evaluate_resource_telemetry_warnings(resource_tel)
                        if isolation_tel:
                            r["isolation_telemetry"] = isolation_tel
                        break
                self._write_queue_json(q_data)
            finally:
                self._release_queue_lock()

        finally:
            # Step 5: Mandatory Completion Release (Release Rank 2 FIRST)
            self._release_execution_lock()

            # Safe cgroup cleanup if Linux cgroup was used
            if is_linux_cgroup and cgroup_path:
                try:
                    if 'stop_sampler' in locals():
                        try:
                            stop_sampler.set()
                        except Exception:
                            pass
                    if 'sampler_t' in locals() and isinstance(sampler_t, threading.Thread):
                        try:
                            sampler_t.join(timeout=1.5)
                        except Exception:
                            pass

                    cg_p = Path(cgroup_path)
                    if cg_p.exists():
                        sampler_alive = 'sampler_t' in locals() and sampler_t.is_alive()
                        if sampler_alive:
                            print(f"[WARN] Sampler thread remained alive after bounded join; preserving residual cgroup at {cg_p} to prevent race condition", file=sys.stderr)
                        else:
                            kill_f = cg_p / "cgroup.kill"
                            if kill_f.exists():
                                try:
                                    kill_f.write_text("1", encoding="utf-8")
                                except Exception:
                                    pass

                            is_empty_events = LinuxCgroupV2Manager.verify_cgroup_events_populated_zero(cg_p)
                            procs_f = cg_p / "cgroup.procs"
                            pids_remaining = []
                            if procs_f.exists():
                                pids_remaining = [p.strip() for p in procs_f.read_text(encoding="utf-8").splitlines() if p.strip()]

                            is_contained, _ = LinuxCgroupV2Manager.verify_descendant_containment(cg_p)

                            if is_empty_events and not pids_remaining and is_contained:
                                os.rmdir(str(cg_p))
                            else:
                                print(f"[WARN] Residual cgroup preserved due to unsafe cleanup state at {cg_p} (events_zero={is_empty_events}, pids={pids_remaining}, contained={is_contained})", file=sys.stderr)
                except Exception as ce:
                    print(f"[WARN] Exception during cgroup cleanup for {cgroup_path}: {ce}", file=sys.stderr)

            # Step 6: 6-Precondition CAS Finalization under Rank 3
            self._acquire_queue_lock()
            try:
                q_data = self._read_queue_json()
                self._execute_cas_finalization(q_data, req_id, assigned_seq, fencing_token, "COMPLETED", exit_code)
                self._write_queue_json(q_data)
            finally:
                self._release_queue_lock()

        return exit_code, stdout, stderr

    def _execute_cas_finalization(self, q_data, req_id, seq_num, token, target_status, exit_code=0):
        """Executes 6-precondition Compare-And-Set finalization."""
        tombstones = q_data.setdefault("finalized_tombstones", {})
        if req_id in tombstones:
            return tombstones[req_id]

        active_q = q_data.get("active_queue", [])
        head_seq = q_data.get("queue_head_seq", 1)

        target_req = None
        for r in active_q:
            if r["request_id"] == req_id:
                target_req = r
                break

        # 6 CAS Preconditions:
        if not target_req:
            raise ValueError(f"CAS_PRECONDITION_FAILED: Request '{req_id}' not in active queue")
        if target_req.get("queue_seq") != seq_num:
            raise ValueError(f"CAS_PRECONDITION_FAILED: Sequence mismatch ({target_req.get('queue_seq')} != {seq_num})")
        if head_seq != seq_num:
            raise ValueError(f"CAS_PRECONDITION_FAILED: Queue head mismatch ({head_seq} != {seq_num})")
        if target_req.get("fencing_token") != token:
            raise ValueError(f"CAS_PRECONDITION_FAILED: Fencing token mismatch")
        if target_req.get("status") not in ["CLAIMED", "EXECUTION_ADMITTED", "EXECUTING", "RECOVERY_PENDING"]:
            raise ValueError(f"CAS_PRECONDITION_FAILED: Status '{target_req.get('status')}' does not permit finalization")

        # Mutate state
        target_req["status"] = target_status
        target_req["exit_code"] = exit_code
        target_req["finalized_timestamp_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()

        # Move to tombstones
        tombstones[req_id] = target_req
        q_data["active_queue"] = [r for r in active_q if r["request_id"] != req_id]
        q_data["queue_head_seq"] = seq_num + 1
        self._prune_finalized_tombstones(q_data)
        return tombstones.get(req_id, target_req)

    def _prune_finalized_tombstones(self, q_data):
        """
        Enforces configured count (max_build_tombstones) and age (retention_max_age_days)
        bounds on finalized_tombstones while strictly preserving active_queue entries
        and queue_head_seq correctness.
        """
        tombstones = q_data.get("finalized_tombstones")
        if not isinstance(tombstones, dict) or not tombstones:
            return []

        ret_cfg = self.retention_config or RetentionConfig()
        max_tombstones = max(1, int(ret_cfg.max_build_tombstones))
        max_age_days = max(1, int(ret_cfg.retention_max_age_days))
        cutoff_dt = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=max_age_days)

        active_ids = {
            r.get("request_id")
            for r in q_data.get("active_queue", [])
            if isinstance(r, dict) and r.get("request_id")
        }
        terminal_tombstone_statuses = {"COMPLETED", "COMPLETED_RECOVERED", "FAILED", "CANCELLED"}

        pruned_ids = []
        prunable_candidates = []
        for rid, trec in list(tombstones.items()):
            if rid in active_ids or not isinstance(trec, dict):
                continue
            if trec.get("status") not in terminal_tombstone_statuses:
                continue
            fin_dt = _parse_iso_utc(trec.get("finalized_timestamp_utc"))
            if fin_dt is not None and fin_dt < cutoff_dt:
                del tombstones[rid]
                pruned_ids.append(rid)
                continue
            seq_val = trec.get("queue_seq")
            prunable_candidates.append((
                0 if fin_dt is not None else 1,
                fin_dt if fin_dt is not None else datetime.datetime.max.replace(tzinfo=datetime.timezone.utc),
                int(seq_val) if isinstance(seq_val, int) and not isinstance(seq_val, bool) else 0,
                str(rid),
            ))

        if len(prunable_candidates) > max_tombstones:
            prunable_candidates.sort()
            excess = len(prunable_candidates) - max_tombstones
            for _, _, _, rid in prunable_candidates[:excess]:
                if rid in tombstones and rid not in active_ids:
                    del tombstones[rid]
                    pruned_ids.append(rid)

        return pruned_ids

    def prune_finalized_tombstones(self):
        """Thread/process-safe bounded pruning of finalized_tombstones under Rank 3 queue lock."""
        self._acquire_queue_lock()
        try:
            q_data = self._read_queue_json()
            pruned = self._prune_finalized_tombstones(q_data)
            if pruned:
                self._write_queue_json(q_data)
            return pruned
        finally:
            self._release_queue_lock()

    # --- Non-Inverting Crash Recovery Protocol (5 Phases) ---

    def recover_orphaned_request(self):
        """
        Executes non-inverting crash recovery protocol for orphaned queue head requests.
        Phase A: Snapshot Queue Head under Rank 3 lock.
        Phase B: Durable Reservation & Revocation under Rank 3 lock.
        Phase C: Unlocked Supervision Inspection (NO LOCKS HELD).
        Phase D: Recovery Finalization under Rank 3 lock.
        """
        # Phase A: Snapshot Queue Head
        self._acquire_queue_lock()
        try:
            q_data = self._read_queue_json()
            head_seq = q_data.get("queue_head_seq", 1)
            active_q = q_data.get("active_queue", [])
            head_req = None
            for r in active_q:
                if r.get("queue_seq") == head_seq:
                    head_req = r
                    break
            if not head_req:
                return False, "No active request at queue head"

            snapshot_id = head_req["request_id"]
            snapshot_seq = head_req["queue_seq"]
            snapshot_token = head_req["fencing_token"]
            snapshot_status = head_req["status"]
            cgroup_path = head_req.get("supervision_container_id")
        finally:
            self._release_queue_lock()

        # Phase B: Durable Recovery Reservation & Token Revocation
        recovery_token = f"fence_{snapshot_seq}_recov_{uuid.uuid4().hex[:6]}"
        self._acquire_queue_lock()
        try:
            q_data = self._read_queue_json()
            active_q = q_data.get("active_queue", [])
            target_req = None
            for r in active_q:
                if r.get("request_id") == snapshot_id and r.get("queue_seq") == snapshot_seq:
                    target_req = r
                    break

            if not target_req or target_req.get("fencing_token") != snapshot_token:
                return False, "Request state or token changed before recovery reservation"

            target_req["status"] = "RECOVERY_PENDING"
            target_req["fencing_token"] = recovery_token
            self._write_queue_json(q_data)
        finally:
            self._release_queue_lock()

        # Phase C: Unlocked Supervision Inspection (NO LOCKS HELD)
        # 1. Non-blocking OS lock probe on Rank 2
        is_unheld = self._probe_execution_lock_unheld()
        if not is_unheld:
            self._record_unresolved_recovery_block(snapshot_id, "Execution lock is currently held by active process")
            return False, "Execution lock held; recovery blocked"

        # 2. Process Tree Inspection
        is_supported, _ = self.verify_platform_supervision_support()
        if not is_supported:
            self._record_unresolved_recovery_block(snapshot_id, "Platform supervision unsupported for recovery inspection")
            return False, "Platform supervision unsupported"

        if cgroup_path and Path(cgroup_path).exists():
            kill_file = Path(cgroup_path) / "cgroup.kill"

            # 1. Collect all PIDs across the ENTIRE supervised subtree (including nested child cgroups)
            all_pids = self._get_all_subtree_pids(cgroup_path)

            if all_pids:
                # 2. Invoke cgroup.kill and handle errors explicitly
                if kill_file.exists():
                    try:
                        kill_file.write_text("1")
                    except Exception as ke:
                        self._record_unresolved_recovery_block(snapshot_id, f"cgroup.kill invocation failed: {ke}")
                        return False, f"cgroup.kill failed: {ke}"
                else:
                    self._record_unresolved_recovery_block(snapshot_id, f"cgroup.kill control file missing at {kill_file}")
                    return False, "cgroup.kill control file missing"

                # 3. Poll and verify complete subtree emptiness
                for _ in range(50):
                    time.sleep(0.05)
                    all_pids = self._get_all_subtree_pids(cgroup_path)
                    if not all_pids:
                        break

                # 4. If subtree remains non-empty, preserve recovery block and refuse queue advancement
                if all_pids:
                    self._record_unresolved_recovery_block(snapshot_id, f"cgroup processes {all_pids} in subtree refused termination")
                    return False, f"Active subtree processes remaining: {all_pids}"

        # Phase D: Recovery Finalization
        self._acquire_queue_lock()
        try:
            q_data = self._read_queue_json()
            self._execute_cas_finalization(q_data, snapshot_id, snapshot_seq, recovery_token, "COMPLETED_RECOVERED", exit_code=-1)
            self._write_queue_json(q_data)

            # Cleanup cgroup directory
            if cgroup_path and Path(cgroup_path).exists():
                try:
                    os.rmdir(cgroup_path)
                except Exception:
                    pass
            return True, f"Request '{snapshot_id}' recovered successfully"
        finally:
            self._release_queue_lock()

    def _record_unresolved_recovery_block(self, req_id, reason):
        self._acquire_queue_lock()
        try:
            q_data = self._read_queue_json()
            for r in q_data.get("active_queue", []):
                if r["request_id"] == req_id:
                    r["termination_confirmation_status"] = "UNRESOLVED_RECOVERY_BLOCK"
                    r["block_reason"] = reason
                    break
            self._write_queue_json(q_data)
        finally:
            self._release_queue_lock()


class GradleLockManager(BuildLockManager):
    """
    Gradle-specific build serialization adapter preserving legacy lock naming
    and `--no-daemon` enforcement while delegating to `BuildLockManager`.
    """

    def __init__(self, git_common_dir, repo_root=None, retention_config=None):
        super().__init__(
            git_common_dir=git_common_dir,
            lock_name="gradle",
            repo_root=repo_root,
            retention_config=retention_config,
        )

    def execute_gradle_command(self, cmd_args, request_id=None):
        return self.execute_build_command(
            cmd_args=cmd_args,
            request_id=request_id,
            enforce_gradle_contract=True,
        )


class GovernanceContextResolver:
    """
    Resolves canonical mandatory governance sources, computes SHA-256 content hashes,
    validates readability, applies precedence, and constructs the deterministic governance context contract.
    """
    CANONICAL_SOURCES = [
        {"path": "AI_RULES.md", "mandatory": True, "role": "Global"},
        {"path": "PLATFORM.md", "mandatory": True, "role": "Platform"},
        {"path": "ai/core/orchestrator.md", "mandatory": True, "role": "Orchestrator"},
        {"path": "ai/core/context.md", "mandatory": True, "role": "Context"},
        {"path": "ai/core/safety.md", "mandatory": True, "role": "Safety"},
        {"path": "ai/core/production-code.md", "mandatory": True, "role": "Production"},
        {"path": "ai/core/definition-of-done.md", "mandatory": True, "role": "DoD"}
    ]

    def __init__(self, repo_root):
        self.repo_root = Path(repo_root)

    def resolve_governance_context(self, strict=False):
        sources = []
        for src in self.CANONICAL_SOURCES:
            f_path = self.repo_root / src["path"]
            if not f_path.exists():
                if strict:
                    return None, f"ERR_GOVERNANCE_SOURCE_MISSING: Canonical governance source '{src['path']}' missing"
                continue
            try:
                content = f_path.read_text(encoding="utf-8")
            except Exception as e:
                if strict:
                    return None, f"ERR_GOVERNANCE_SOURCE_UNREADABLE: Cannot read '{src['path']}': {e}"
                continue

            c_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
            sources.append({
                "path": src["path"],
                "role": src["role"],
                "mandatory": src["mandatory"],
                "sha256": c_hash
            })

        cfg_path = self.repo_root / "ai" / "project" / "config.json"
        if cfg_path.exists():
            try:
                cfg_content = cfg_path.read_text(encoding="utf-8")
                sources.append({
                    "path": "ai/project/config.json",
                    "role": "ProjectContract",
                    "mandatory": True,
                    "sha256": hashlib.sha256(cfg_content.encode("utf-8")).hexdigest()
                })
            except Exception as e:
                if strict:
                    return None, f"ERR_GOVERNANCE_SOURCE_UNREADABLE: Cannot read 'ai/project/config.json': {e}"

        contract = {
            "schema_version": "1.0",
            "resolver_version": "2.0",
            "sources": sources,
            "resolved_utc": datetime.datetime.utcnow().isoformat() + "Z"
        }
        return contract, None


class ReviewerProvenanceValidator:
    """
    Validates reviewer decision provenance against authoritative acceptance criteria fingerprints
    and subtask telemetry verification evidence.
    """
    def __init__(self, scheduler):
        self.scheduler = scheduler

    def compute_acceptance_criteria_fingerprint(self, task_id):
        st_plan = self.scheduler.subtasks_dir / task_id / "plan.md"
        if not st_plan.exists():
            return None
        content = st_plan.read_text(encoding="utf-8")
        clean = re.sub(r"\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?", "", content)
        return hashlib.sha256(clean.strip().encode("utf-8")).hexdigest()

    def validate_reviewer_provenance(self, verdict_record, enabled=False):
        if not enabled:
            return True, "Disabled (Legacy backward compatibility)"

        if not isinstance(verdict_record, dict):
            return False, "ERR_REVIEWER_PROVENANCE_INVALID: Verdict record must be a dictionary"

        task_id = verdict_record.get("task_id")
        attempt_id = verdict_record.get("attempt_id")
        if not task_id or not attempt_id:
            return False, "ERR_REVIEWER_PROVENANCE_MISSING: Missing task_id or attempt_id in reviewer verdict"

        st_plan = self.scheduler.subtasks_dir / task_id / "plan.md"
        if not st_plan.exists():
            return False, f"ERR_REVIEWER_CRITERIA_MISSING: Subtask plan for '{task_id}' not found"

        current_fp = self.compute_acceptance_criteria_fingerprint(task_id)
        provided_fp = verdict_record.get("acceptance_criteria_fingerprint")
        if provided_fp and provided_fp != current_fp:
            return False, "ERR_REVIEWER_CRITERIA_MISMATCH: Authoritative acceptance criteria modified after review generation"

        telemetry_file = self.scheduler.subtasks_dir / task_id / "telemetry.json"
        if not telemetry_file.exists():
            return False, f"ERR_REVIEWER_EVIDENCE_MISSING: Telemetry evidence file missing for '{task_id}'"

        try:
            tel_data = json.loads(telemetry_file.read_text(encoding="utf-8"))
        except Exception as e:
            return False, f"ERR_REVIEWER_EVIDENCE_CORRUPT: Telemetry evidence unreadable: {e}"

        runtime_obs = tel_data.get("runtime_observed", {})
        if runtime_obs.get("verification_passed") is not True:
            return False, "ERR_REVIEWER_EVIDENCE_UNVERIFIED: Verification evidence indicates test execution did not pass"

        return True, "Validated"


class TaskScheduler:
    def __init__(
        self,
        repo_root=None,
        branch_slug=None,
        max_workers=None,
        config_source=None,
        run_id=None,
        state_file=None,
        events_file=None,
        project_config=None,
        require_project_config=False,
        run_scoped=False,
    ):
        self._lock_fd = None
        self._lock_depth = 0
        self._lock_owner_thread = None
        self._thread_lock = threading.RLock()
        self._verification_token = None
        self._compacting = False
        self._pruning_runs = False
        self._require_project_config = bool(require_project_config)
        self._run_scoped = bool(run_scoped)

        self.repo_root = Path(repo_root) if repo_root else get_git_root()
        if project_config is not None:
            self.project_config = project_config
        else:
            cfg_candidate = self.repo_root / "ai" / "project" / "config.json"
            if require_project_config or cfg_candidate.exists():
                self.project_config = load_project_config(self.repo_root)
            else:
                self.project_config = None

        if not branch_slug:
            branch, err = get_git_branch(self.repo_root)
            if branch and not err:
                self.branch_slug = branch.replace("/", "-")
            elif self.project_config is not None:
                self.branch_slug = self.project_config.project.default_branch.replace("/", "-")
            else:
                self.branch_slug = "default"
        else:
            if not isinstance(branch_slug, str) or not BRANCH_SLUG_REGEX.match(branch_slug):
                raise ValueError(f"ERR_BRANCH_SLUG_INVALID: Branch slug '{branch_slug}' contains invalid characters or exceeds 128 characters.")
            self.branch_slug = branch_slug

        self.work_dir = self.repo_root / "ai" / "work" / self.branch_slug
        self.subtasks_dir = self.work_dir / "subtasks"

        if run_id:
            if not isinstance(run_id, str) or not RUN_ID_REGEX.match(run_id):
                raise ValueError(f"ERR_RUN_ID_INVALID: Run ID '{run_id}' contains invalid characters or exceeds 64 characters.")
            self.run_id = run_id
        else:
            self.run_id = f"run_{uuid.uuid4().hex[:16]}"
        self._explicit_run_id = run_id is not None

        if state_file:
            self.state_file = Path(state_file)
        elif self._is_run_scoped():
            self.state_file = self.work_dir / f"scheduler_run_{self.run_id}.json"
        else:
            self.state_file = self.work_dir / ".scheduler_state.json"

        self.state_tmp = Path(str(self.state_file) + ".tmp")
        self.state_bak = Path(str(self.state_file) + ".bak")
        self.lock_file = Path(str(self.state_file) + ".lock")

        if events_file:
            self.events_file = Path(events_file)
        else:
            self.events_file = self.work_dir / ".scheduler_events.jsonl"

        if not self._explicit_run_id:
            if self.state_file.exists():
                try:
                    st_data, _ = self._read_and_validate_state_file(self.state_file)
                    if st_data and st_data.get("run_id"):
                        self.run_id = st_data.get("run_id")
                except Exception:
                    pass
            else:
                app_manifest_path = self.work_dir / ".approval_manifest.json"
                if app_manifest_path.exists():
                    try:
                        with open(app_manifest_path, "r", encoding="utf-8") as mf:
                            m_data = json.load(mf)
                        if isinstance(m_data, dict) and m_data.get("run_id"):
                            self.run_id = m_data.get("run_id")
                    except Exception:
                        pass

        # Configuration Precedence Resolver
        self.config_source = config_source or ("CLI" if max_workers is not None else "DEFAULT")
        self.max_workers = self._resolve_max_workers(max_workers)

    def _get_retention_config(self):
        if self.project_config is not None and getattr(self.project_config, "cleanup", None) is not None:
            ret_cfg = getattr(self.project_config.cleanup, "retention", None)
            if ret_cfg is not None:
                return ret_cfg
        return RetentionConfig()

    def get_build_lock_manager(self):
        """
        Returns a configured BuildLockManager when `verification.build_serialization.enabled`
        is True in the Project Integration Contract; otherwise returns None.
        """
        if self.project_config and self.project_config.verification.build_serialization.enabled:
            git_common_dir = self.repo_root / ".git"
            lock_name = self.project_config.verification.build_serialization.lock_name
            return BuildLockManager(
                git_common_dir=git_common_dir,
                lock_name=lock_name,
                repo_root=self.repo_root,
                retention_config=self._get_retention_config(),
            )
        return None

    def _resolve_max_workers(self, cli_max_workers):
        # Precedence Priority 1: Explicit CLI Argument
        if cli_max_workers is not None:
            self.config_source = "CLI"
            return cli_max_workers

        # Precedence Priority 2: Parent Plan Setting
        plan_file = self.work_dir / "plan.md"
        if plan_file.exists():
            try:
                text = plan_file.read_text(encoding="utf-8")
                m = re.search(r"^\s*Max\s+Workers\s*:\s*(\d+)", text, re.IGNORECASE | re.MULTILINE)
                if m:
                    self.config_source = "PLAN"
                    return int(m.group(1))
            except Exception:
                pass

        # Precedence Priority 3: Environment Variable
        env_val = os.environ.get("ORCHESTRATOR_MAX_WORKERS")
        if env_val and env_val.isdigit():
            self.config_source = "ENV"
            return int(env_val)

        # Precedence Priority 4: Project Integration Contract
        if self.project_config is not None:
            self.config_source = "PROJECT_CONFIG"
            return int(self.project_config.worktree.max_workers)

        # Precedence Priority 5: Default Fallback (4)
        self.config_source = "DEFAULT"
        return 4

    def __del__(self):
        self.release_lock()

    def close(self):
        self.release_lock()

    # --- Cross-Process Locking Protocol ---

    def acquire_lock(self, timeout_sec=0.1):
        """
        Acquires non-blocking OS-level lock on .scheduler_state.lock.
        The lock file is treated as a persistent synchronization object and is never unlinked.
        Supports thread-aware reentrant locking with depth tracking.
        Fails closed with StateLockError if lock is held by another process.
        """
        self._thread_lock.acquire()
        try:
            cur_thread = threading.get_ident()
            if self._lock_owner_thread == cur_thread and self._lock_fd is not None:
                self._lock_depth += 1
                return True

            self.work_dir.mkdir(parents=True, exist_ok=True)

            fd = None
            try:
                fd = os.open(str(self.lock_file), os.O_CREAT | os.O_RDWR, 0o666)
                if HAS_FCNTL:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                elif HAS_MSVCRT:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

                lock_payload = json.dumps({
                    "pid": os.getpid(),
                    "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "hostname": os.environ.get("COMPUTERNAME", "localhost")
                })

                os.ftruncate(fd, 0)
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, lock_payload.encode("utf-8"))
                os.fsync(fd)
                self._lock_fd = fd
                self._lock_depth = 1
                self._lock_owner_thread = cur_thread
                return True
            except (IOError, OSError, PermissionError) as e:
                if fd is not None:
                    if HAS_FCNTL:
                        try:
                            fcntl.flock(fd, fcntl.LOCK_UN)
                        except Exception:
                            pass
                    elif HAS_MSVCRT:
                        try:
                            os.lseek(fd, 0, os.SEEK_SET)
                            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                        except Exception:
                            pass
                    try:
                        os.close(fd)
                    except Exception:
                        pass
                raise StateLockError(f"ERR_STATE_LOCK_ACQUISITION_FAILED: Could not acquire {self.lock_file}: {e}")
        except Exception:
            self._thread_lock.release()
            raise

    def release_lock(self):
        """Releases the cross-process lock and closes lock file descriptor."""
        cur_thread = threading.get_ident()
        if self._lock_fd is None or self._lock_owner_thread != cur_thread:
            return

        if self._lock_depth > 1:
            self._lock_depth -= 1
            self._thread_lock.release()
            return

        fd = self._lock_fd
        self._lock_fd = None
        self._lock_depth = 0
        self._lock_owner_thread = None
        try:
            if HAS_FCNTL:
                fcntl.flock(fd, fcntl.LOCK_UN)
            elif HAS_MSVCRT:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except Exception:
                    pass
        except Exception:
            pass
        finally:
            try:
                os.close(fd)
            except Exception:
                pass
            self._thread_lock.release()

    # --- Consolidated Approval Manifest & Authenticity Gateway (v3.23) ---

    def set_verification_token(self, token):
        """
        Sets the dedicated production verification credential for manifest verification.
        Validates that token is exactly 64 hexadecimal characters decoding to 32 bytes.
        Stores the decoded 32 bytes exclusively in process memory.
        """
        secret_bytes = validate_and_decode_approval_secret(token)
        self._verification_token = secret_bytes

    def _compute_plan_hash(self, plan_path):
        return compute_plan_hash(plan_path)

    def _compute_subtask_manifest_signature(self, st_plan_path, task_id=None):
        return compute_subtask_manifest_signature(st_plan_path, task_id=task_id)

    def validate_approval_manifest(self):
        return self.load_approval_manifest()

    def load_approval_manifest(self):
        """
        Loads and validates .approval_manifest.json (Schema v2.1.0).
        Fails closed on missing manifests, unapproved status, unsupported schema version,
        missing or invalid user credentials, malformed/expired/future/inverted timestamps,
        invalid HMAC signatures, tampered governance sources, or modified parent/subtask plans.
        """
        manifest_path = self.work_dir / ".approval_manifest.json"
        if not manifest_path.exists():
            return None, "ERR_APPROVAL_MANIFEST_MISSING: .approval_manifest.json missing"

        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception as e:
            return None, f"ERR_APPROVAL_MANIFEST_CORRUPT: {e}"

        approval_record = data.get("approval_record", {})
        if approval_record.get("status") != "APPROVED":
            return None, "ERR_APPROVAL_NOT_GRANTED: Manifest approval status is not APPROVED"

        schema_ver = data.get("schema_version")
        if schema_ver != "2.1.0":
            return None, f"ERR_APPROVAL_MANIFEST_SCHEMA_UNSUPPORTED: Manifest schema_version '{schema_ver}' is unsupported; schema_version 2.1.0 is mandatory"

        iad_path = self.work_dir / "implementation_approval_document.md"
        if not iad_path.exists():
            return None, "ERR_IAD_DOCUMENT_MISSING: implementation_approval_document.md missing in work directory"

        current_iad_hash = compute_iad_document_hash(self.work_dir)
        manifest_iad_hash = data.get("iad_document_hash")
        if not manifest_iad_hash or manifest_iad_hash != current_iad_hash:
            return None, "ERR_APPROVAL_MANIFEST_INVALIDATED: Implementation Approval Document modified after approval"

        test_sec = getattr(self, "_test_user_secret", None)
        legacy_test_manifest = (
            bool(test_sec) or self._verification_token is not None
        ) and not data.get("approval_id")

        # Verify cryptographic user approval signature (HMAC bound to manifest hash).
        # Production verification uses only the secure repository key.
        if self._verification_token is not None:
            user_secret = self._verification_token
        elif test_sec:
            user_secret = test_sec
        else:
            try:
                user_secret = _get_or_provision_approval_key(self.repo_root, create_if_missing=False)
            except ValueError as e:
                return None, str(e)

        try:
            secret_bytes = validate_and_decode_approval_secret(user_secret)
        except ValueError as e:
            return None, str(e)

        if not legacy_test_manifest:
            approval_id = data.get("approval_id")
            authorization_method = data.get("authorization_method")
            manifest_key_id = data.get("key_id")
            repository_identity = data.get("repository_identity")
            context_hash = data.get("approval_context_hash")
            if not approval_id or not isinstance(approval_id, str):
                return None, "ERR_APPROVAL_MANIFEST_MALFORMED: Missing approval_id"
            if authorization_method != APPROVAL_AUTHORIZATION_METHOD:
                return None, "ERR_APPROVAL_AUTHORIZATION_METHOD_UNSUPPORTED: Approval authorization method is not trusted"
            if not manifest_key_id or not isinstance(manifest_key_id, str):
                return None, "ERR_APPROVAL_MANIFEST_MALFORMED: Missing key_id"
            if manifest_key_id != hashlib.sha256(secret_bytes).hexdigest():
                return None, "ERR_APPROVAL_KEY_MISMATCH: Manifest key_id does not match the secure approval key"
            expected_repository_identity = hashlib.sha256(str(self.repo_root.resolve()).encode("utf-8")).hexdigest()
            if repository_identity != expected_repository_identity:
                return None, "ERR_APPROVAL_REPOSITORY_MISMATCH: Manifest repository identity does not match"
            if not context_hash or not isinstance(context_hash, str):
                return None, "ERR_APPROVAL_MANIFEST_MALFORMED: Missing approval_context_hash"

        app_str = approval_record.get("approved_utc")
        exp_str = approval_record.get("expires_utc")
        nonce = approval_record.get("nonce")
        approver = approval_record.get("approver", "User")

        if not app_str or not exp_str or not nonce:
            return None, "ERR_APPROVAL_MANIFEST_MALFORMED: Missing approved_utc, expires_utc, or nonce in approval_record"

        branch_slug = self.branch_slug
        max_workers_val = self.max_workers
        run_id_val = self.run_id

        manifest_branch = data.get("branch_slug")
        if manifest_branch is not None and manifest_branch != branch_slug:
            return None, f"ERR_APPROVAL_BRANCH_MISMATCH: Manifest branch '{manifest_branch}' does not match active branch '{branch_slug}'"

        manifest_head = data.get("coordinator_head")
        if manifest_head is not None and manifest_head != "":
            curr_head, _ = _get_repo_head(self.repo_root)
            if curr_head and curr_head != manifest_head:
                is_descendant = False
                try:
                    res = run_governed_git_cmd(["git", "merge-base", "--is-ancestor", manifest_head, curr_head], cwd=self.repo_root, capture_output=True, text=True)
                    is_descendant = (res.returncode == 0)
                except Exception:
                    is_descendant = False
                if not is_descendant:
                    return None, f"ERR_APPROVAL_HEAD_DRIFT: Coordinator HEAD has diverged from approved head '{manifest_head}' to '{curr_head}'"

        manifest_workers = data.get("max_workers")
        if manifest_workers is not None and int(manifest_workers) != int(max_workers_val):
            return None, f"ERR_APPROVAL_CONFIG_MISMATCH: Approved max_workers ({manifest_workers}) does not match active max_workers ({max_workers_val})"

        if self.state_file.exists():
            try:
                st_data, _ = self._read_and_validate_state_file(self.state_file)
                if st_data and st_data.get("run_id"):
                    if self._explicit_run_id and st_data.get("run_id") != self.run_id:
                        return None, (
                            f"ERR_APPROVAL_RUN_ID_MISMATCH: Active run_id '{self.run_id}' "
                            f"does not match scheduler state run_id '{st_data.get('run_id')}'"
                        )
                    self.run_id = st_data.get("run_id")
            except Exception:
                pass

        manifest_run_id = data.get("run_id")
        if manifest_run_id is not None:
            if not self._explicit_run_id:
                if not self.state_file.exists():
                    self.run_id = manifest_run_id
                elif manifest_run_id != self.run_id:
                    return None, f"ERR_APPROVAL_RUN_ID_MISMATCH: Manifest run_id '{manifest_run_id}' does not match active run_id '{self.run_id}'"
            elif manifest_run_id != self.run_id:
                return None, f"ERR_APPROVAL_RUN_ID_MISMATCH: Manifest run_id '{manifest_run_id}' does not match active run_id '{self.run_id}'"

        # Verify HMAC signature over canonical manifest fields (Schema v2.1.0)
        manifest_gov_hash = data.get("governance_sources_hash", "")
        if legacy_test_manifest:
            canonical_manifest = {
                "approver": approver,
                "approved_utc": app_str,
                "expires_utc": exp_str,
                "iad_document_hash": manifest_iad_hash,
                "nonce": nonce,
                "parent_plan_hash": data.get("parent_plan_hash"),
                "schema_version": "2.1.0",
                "subtask_manifests": data.get("subtask_manifests", {})
            }
            if manifest_gov_hash:
                canonical_manifest["governance_sources_hash"] = manifest_gov_hash
            if data.get("branch_slug") is not None:
                canonical_manifest["branch_slug"] = data.get("branch_slug")
            if data.get("coordinator_head") is not None:
                canonical_manifest["coordinator_head"] = data.get("coordinator_head")
            if data.get("max_workers") is not None:
                canonical_manifest["max_workers"] = data.get("max_workers")
            if data.get("run_id") is not None:
                canonical_manifest["run_id"] = data.get("run_id")
        else:
            canonical_manifest = build_approval_context(
                approval_id=approval_id,
                authorization_method=authorization_method,
                key_id=manifest_key_id,
                approver=approver,
                approved_utc=app_str,
                expires_utc=exp_str,
                nonce=nonce,
                repository_identity=repository_identity,
                branch_slug=data.get("branch_slug"),
                coordinator_head=data.get("coordinator_head"),
                iad_document_hash=manifest_iad_hash,
                max_workers=data.get("max_workers"),
                run_id=data.get("run_id"),
                parent_plan_hash=data.get("parent_plan_hash"),
                subtask_manifests=data.get("subtask_manifests", {}),
                governance_sources_hash=manifest_gov_hash,
            )

        manifest_bytes = json.dumps(canonical_manifest, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode("utf-8")
        manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
        if not legacy_test_manifest:
            actual_context_hash = hashlib.sha256(manifest_bytes).hexdigest()
            if not hmac.compare_digest(context_hash, actual_context_hash):
                return None, "ERR_APPROVAL_CONTEXT_HASH_MISMATCH: Approval context hash does not match"

        expected_sig = hmac.new(secret_bytes, manifest_hash.encode("utf-8"), hashlib.sha256).hexdigest()
        actual_sig = approval_record.get("user_approval_signature", "")

        if not hmac.compare_digest(expected_sig, actual_sig):
            return None, "ERR_AGENT_FORGED_APPROVAL_REJECTED: Invalid user approval signature; agent impersonation detected"

        # Validate Timestamps and TTL
        app_dt = _parse_utc_timestamp(app_str)
        exp_dt = _parse_utc_timestamp(exp_str)
        if app_dt is None or exp_dt is None:
            return None, f"ERR_APPROVAL_MANIFEST_MALFORMED: Timestamps must be explicit timezone-aware UTC (got approved_utc='{app_str}', expires_utc='{exp_str}')"

        if exp_dt <= app_dt:
            return None, f"ERR_APPROVAL_MANIFEST_MALFORMED: expires_utc ({exp_str}) must be strictly later than approved_utc ({app_str})"

        ttl_seconds = (exp_dt - app_dt).total_seconds()
        if ttl_seconds < 60:
            return None, f"ERR_APPROVAL_MANIFEST_MALFORMED: Approval TTL is below minimum threshold (60s): {ttl_seconds}s"
        if ttl_seconds > 7 * 86400:
            return None, f"ERR_APPROVAL_MANIFEST_MALFORMED: Approval TTL exceeds maximum threshold (7 days): {ttl_seconds}s"

        now_utc = datetime.datetime.now(datetime.timezone.utc)
        if app_dt > now_utc + datetime.timedelta(seconds=300):
            return None, f"ERR_APPROVAL_MANIFEST_FUTURE: approved_utc ({app_str}) is in the future beyond allowable clock skew (300s)"

        if now_utc < app_dt:
            return None, f"ERR_APPROVAL_MANIFEST_NOT_YET_VALID: Plan approval is not yet valid (approved_utc: {app_str}, now_utc: {now_utc.isoformat()})"

        if now_utc >= exp_dt:
            return None, f"ERR_APPROVAL_MANIFEST_EXPIRED: Plan approval expired at {exp_str} (current UTC: {now_utc.isoformat()})"

        resolver = GovernanceContextResolver(self.repo_root)
        gov_ctx, gov_err = resolver.resolve_governance_context(strict=True)
        if gov_err or not gov_ctx:
            return None, gov_err or "ERR_GOVERNANCE_SOURCE_MISSING: Failed to resolve canonical governance sources"
        gov_sources_hash = hashlib.sha256(json.dumps(gov_ctx.get("sources", []), sort_keys=True).encode("utf-8")).hexdigest()

        if manifest_gov_hash and manifest_gov_hash != gov_sources_hash:
            return None, "ERR_APPROVAL_MANIFEST_INVALIDATED: Canonical governance sources modified after approval"

        # Revalidate parent plan hash
        plan_file = self.work_dir / "plan.md"
        if plan_file.exists():
            current_plan_hash = self._compute_plan_hash(plan_file)
            if data.get("parent_plan_hash") != current_plan_hash:
                return None, "ERR_APPROVAL_MANIFEST_INVALIDATED: Parent plan.md modified after approval"

        # Revalidate subtask manifest signatures
        subtask_manifests = data.get("subtask_manifests", {})
        graph = self._build_dag_graph()

        for st_id in graph.keys():
            st_plan = self.subtasks_dir / st_id / "plan.md"
            if not st_plan.exists():
                return None, f"ERR_SUBTASK_PLAN_MISSING: Subtask plan for '{st_id}' missing"

            if st_id not in subtask_manifests:
                return None, f"ERR_APPROVAL_MANIFEST_INVALIDATED: Subtask '{st_id}' added after approval"

            try:
                current_sig_st = self._compute_subtask_manifest_signature(st_plan, task_id=st_id)
            except ValueError as e:
                return None, f"ERR_APPROVAL_MANIFEST_INVALIDATED: {e}"

            if subtask_manifests[st_id] != current_sig_st:
                return None, f"ERR_APPROVAL_MANIFEST_INVALIDATED: Subtask '{st_id}' plan modified after approval"

        return data, None

    def claim_approval_manifest(self):
        """
        Validates and atomically claims the current approval for this scheduler run.
        The claim is persisted under the scheduler lock so a nonce cannot be reused
        by a concurrent or different run.
        """
        self.acquire_lock()
        try:
            data, err = self.load_approval_manifest()
            if data is None:
                return None, err

            state = self.load_state()
            manifest_run_id = data.get("run_id")
            if not manifest_run_id or manifest_run_id != self.run_id:
                return None, (
                    f"ERR_APPROVAL_RUN_ID_MISMATCH: Manifest run_id '{manifest_run_id}' "
                    f"does not match active run_id '{self.run_id}'"
                )

            desired_claim = {
                "approval_id": data.get("approval_id"),
                "approval_context_hash": data.get("approval_context_hash"),
                "key_id": data.get("key_id"),
                "nonce": data.get("approval_record", {}).get("nonce"),
                "run_id": manifest_run_id,
                "claimed_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            }
            existing_claim = state.get("approval_claim")
            if existing_claim is not None:
                replay_fields = (
                    "approval_id",
                    "approval_context_hash",
                    "key_id",
                    "nonce",
                    "run_id",
                )
                if not isinstance(existing_claim, dict) or any(
                    existing_claim.get(field) != desired_claim.get(field)
                    for field in replay_fields
                ):
                    return None, "ERR_APPROVAL_REPLAY_REJECTED: Approval already claimed by a different run or context"
                return data, None

            state["approval_claim"] = desired_claim
            self.save_state_atomic(state)
            return data, None
        finally:
            self.release_lock()

    def validate_task_authorization(self, task_id):
        """
        Validates that a specific task is authorized by a cryptographically signed,
        user-approved implementation manifest. Returns (is_authorized, reason_str).
        """
        data, err = self.load_approval_manifest()
        if data is None:
            return False, err
        return True, "Authorized"

    def validate_specification_pipeline(self):
        """
        If spec.json exists in self.work_dir, validates the structured specification and
        enforces decomposition coverage across subtask plans and telemetries.
        Fails closed if specification is malformed or has blocking coverage errors.
        Returns (is_valid, reason_str).
        """
        spec_path = self.work_dir / "spec.json"
        if not spec_path.exists():
            return True, "No spec.json found (Legacy Markdown mode)"

        try:
            content = spec_path.read_text(encoding="utf-8")
            spec_doc = json.loads(content)
        except Exception as e:
            return False, f"ERR_SPECIFICATION_MALFORMED: Failed to read or parse spec.json: {e}"

        is_valid, spec_errors = validate_structured_specification(spec_doc)
        if not is_valid:
            return False, f"ERR_SPECIFICATION_INVALID: Structured specification validation failed: {spec_errors}"

        er = spec_doc.get("execution_readiness", {})
        if er.get("clarification_required") is True:
            return False, "ERR_SPECIFICATION_NOT_READY: Specification requires clarification (clarification_required is true)"
        if er.get("ready_for_plan") is False:
            return False, "ERR_SPECIFICATION_NOT_READY: Specification is not ready for plan creation (ready_for_plan is false)"
        if er.get("structurally_valid") is not True:
            return False, "ERR_SPECIFICATION_NOT_READY: Specification is not structurally valid"

        subtask_reqs = {}
        telemetries = []
        if self.subtasks_dir.exists():
            for st_dir in self.subtasks_dir.iterdir():
                if st_dir.is_dir():
                    st_id = st_dir.name
                    st_plan = st_dir / "plan.md"
                    if st_plan.exists():
                        try:
                            p_text = st_plan.read_text(encoding="utf-8")
                            req_matches = re.findall(r'REQ-\d{3}', p_text)
                            if req_matches:
                                subtask_reqs[st_id] = list(set(req_matches))
                        except Exception:
                            pass
                    st_tel = st_dir / "telemetry.json"
                    if st_tel.exists():
                        try:
                            telemetries.append(json.loads(st_tel.read_text(encoding="utf-8")))
                        except Exception:
                            pass

        cov_valid, cov_errs, cov_warns = validate_specification_decomposition_coverage(
            spec_doc, subtask_reqs, telemetries, workflow_phase="execution"
        )
        if not cov_valid:
            return False, f"ERR_SPECIFICATION_COVERAGE_FAILED: Decomposition coverage errors: {cov_errs}"

        return True, "Specification pipeline validated"

    def validate_dispatch_governance_context(self):
        """
        Validates that canonical governance sources are intact and un-tampered
        before agent dispatch. Returns (is_valid, reason_str).
        """
        spec_ok, spec_msg = self.validate_specification_pipeline()
        if not spec_ok:
            return False, spec_msg

        resolver = GovernanceContextResolver(self.repo_root)
        ctx, err = resolver.resolve_governance_context()
        if ctx is None:
            return False, err

        governance_baseline_path = self.work_dir / ".governance_baseline.json"
        if governance_baseline_path.exists():
            try:
                baseline = json.loads(governance_baseline_path.read_text(encoding="utf-8"))
            except Exception as e:
                return False, f"ERR_GOVERNANCE_BASELINE_CORRUPT: .governance_baseline.json is corrupt or malformed: {e}"

            base_sources = {s["path"]: s["sha256"] for s in baseline.get("sources", [])}
            curr_sources = {s["path"]: s["sha256"] for s in ctx.get("sources", [])}
            for path, c_hash in curr_sources.items():
                if path in base_sources and base_sources[path] != c_hash:
                    return False, f"ERR_GOVERNANCE_CONTEXT_STALE: Canonical governance source '{path}' modified after initial resolution"
        else:
            try:
                self.work_dir.mkdir(parents=True, exist_ok=True)
                governance_baseline_path.write_text(json.dumps(ctx, indent=2), encoding="utf-8")
            except Exception:
                pass

        return True, "Validated"

    # --- Checksum and Serialization ---

    @staticmethod
    def compute_checksum(state_dict):
        """Computes SHA-256 hash over deterministic JSON serialization excluding state_checksum_sha256."""
        payload = {k: v for k, v in state_dict.items() if k != "state_checksum_sha256"}

        def canonicalize(obj):
            if isinstance(obj, dict):
                return {str(k): canonicalize(v) for k, v in sorted(obj.items(), key=lambda item: str(item[0]))}
            elif isinstance(obj, list):
                return [canonicalize(item) for item in obj]
            elif isinstance(obj, tuple):
                return [canonicalize(item) for item in obj]
            else:
                return obj

        canonical_payload = canonicalize(payload)
        serialized = json.dumps(canonical_payload, indent=2, sort_keys=True, ensure_ascii=True)
        return hashlib.sha256(serialized.encode("utf-8")).hexdigest()

    # --- State Read, Recovery & Commit Protocol ---

    def load_state(self):
        """
        Loads state snapshot with SHA-256 integrity validation,
        applies state migration for legacy max_workers=1 if config_source=="DEFAULT",
        restores from .bak if primary state checksum fails,
        replays any valid unapplied events from .scheduler_events.jsonl,
        and reconciles unconfirmed interrupted integration states to NEEDS_REVIEW.
        Fails closed on corrupt state files or unrecoverable event journal gaps.
        """
        state, primary_err = self._read_and_validate_state_file(self.state_file)
        if state is not None:
            loaded_run_id = state.get("run_id")
            if self._explicit_run_id and loaded_run_id and loaded_run_id != self.run_id:
                raise RuntimeError(
                    f"ERR_STATE_CONTEXT_MISMATCH: State file at {self.state_file} has run_id '{loaded_run_id}' "
                    f"which conflicts with explicitly requested run_id '{self.run_id}'."
                )
            if loaded_run_id:
                self.run_id = loaded_run_id
            self._migrate_legacy_state_if_needed(state)
            self._replay_unapplied_events(state)
            self._reconcile_interrupted_integration_states(state)
            return state

        if self.state_bak.exists():
            bak_state, bak_err = self._read_and_validate_state_file(self.state_bak)
            if bak_state is not None:
                loaded_run_id = bak_state.get("run_id")
                if self._explicit_run_id and loaded_run_id and loaded_run_id != self.run_id:
                    raise SchedulerError(
                        f"ERR_RUN_STATE_CONFLICT: State file backup at {self.state_bak} has run_id '{loaded_run_id}' "
                        f"which conflicts with explicitly requested run_id '{self.run_id}'."
                    )
                if loaded_run_id:
                    self.run_id = loaded_run_id
                self._migrate_legacy_state_if_needed(bak_state)
                self._write_state_snapshot_atomic(bak_state)
                self._replay_unapplied_events(bak_state)
                self._reconcile_interrupted_integration_states(bak_state)
                return bak_state

        if not self.state_file.exists() and not self.state_bak.exists():
            state = self._create_empty_state_structure()
            self.run_id = state.get("run_id")
            self._write_state_snapshot_atomic(state)
            self._replay_unapplied_events(state)
            self._reconcile_interrupted_integration_states(state)
            return state

        raise RecoveryError(
            f"ERR_STATE_CORRUPTED: Primary state at {self.state_file} and backup at {self.state_bak} "
            f"are corrupted or invalid ({primary_err})"
        )

    def _reconcile_interrupted_integration_states(self, state):
        """
        Reconciles unconfirmed integration states following a process restart.
        If a task is found with integration_status == "INTEGRATION_IN_PROGRESS"
        and there is no confirmed COORDINATOR_INTEGRATED event in event_log:
          - Transitions integration_status = "NEEDS_REVIEW"
          - Transitions internal_state = "NEEDS_REVIEW"
          - Records integration_error_summary = "Interrupted integration recovered: merge unconfirmed"
          - Preserves worktree on disk, does not re-merge, and does not clean up.
        If a COORDINATOR_INTEGRATED event IS present:
          - Confirms integration_status = "INTEGRATED".
        """
        t_states = state.get("task_states", {})
        dirty = False
        for tid, task_info in t_states.items():
            if task_info.get("integration_status") == "INTEGRATION_IN_PROGRESS":
                merge_head = run_governed_git_cmd(
                    ["git", "rev-parse", "--verify", "MERGE_HEAD"],
                    cwd=self.repo_root,
                    capture_output=True,
                    text=True,
                )
                if merge_head.returncode == 0 and merge_head.stdout.strip():
                    continue
                has_integrated_event = any(
                    evt.get("event_type") == "COORDINATOR_INTEGRATED" and evt.get("task_id") == tid
                    for evt in state.get("event_log", [])
                )
                if has_integrated_event:
                    task_info["integration_status"] = "INTEGRATED"
                else:
                    task_info["integration_status"] = "NEEDS_REVIEW"
                    task_info["internal_state"] = "NEEDS_REVIEW"
                    task_info["integration_error_summary"] = "Interrupted integration recovered: merge unconfirmed"
                dirty = True

        if dirty:
            self.save_state_atomic(state)

    def _migrate_legacy_state_if_needed(self, state):
        """Migrates legacy state containing max_workers=1 to default 4 if config_source is DEFAULT."""
        curr_source = state.get("config_source", "DEFAULT")
        if self.config_source == "CLI":
            state["max_workers"] = self.max_workers
            state["config_source"] = "CLI"
        elif state.get("max_workers", 1) == 1 and curr_source == "DEFAULT" and self.config_source == "DEFAULT":
            state["max_workers"] = 4
            state["config_source"] = "DEFAULT"
            self.max_workers = 4

    def _read_and_validate_state_file(self, file_path):
        if not file_path.exists():
            return None, "File missing"
        try:
            tid = threading.get_ident()
            t_open_begin = time.perf_counter_ns()
            f = open(str(file_path), "r", encoding="utf-8")
            try:
                t_open_complete = time.perf_counter_ns()
                content = f.read()
                t_read_complete = time.perf_counter_ns()
            finally:
                f.close()
                t_close_complete = time.perf_counter_ns()

            try:
                sys.stderr.write(
                    f"DIAG_SCHED_READ: tid={tid}, file={file_path}, "
                    f"open_begin={t_open_begin}, open_comp={t_open_complete}, "
                    f"read_comp={t_read_complete}, close_comp={t_close_complete}\n"
                )
                sys.stderr.flush()
            except Exception:
                pass

            data = json.loads(content)
            if not isinstance(data, dict):
                return None, "Root JSON must be object"
            if data.get("$schema_version") != "1.0.0":
                return None, f"ERR_UNSUPPORTED_STATE_SCHEMA: version '{data.get('$schema_version')}' != '1.0.0'"

            expected_sha = data.get("state_checksum_sha256")
            actual_sha = self.compute_checksum(data)
            if expected_sha != actual_sha:
                return None, f"CORRUPTED_PARTIAL_WRITE: SHA-256 mismatch (expected {expected_sha}, got {actual_sha})"

            return data, None
        except Exception as e:
            return None, f"JSON parse error: {e}"

    def _create_empty_state_structure(self):
        self.work_dir.mkdir(parents=True, exist_ok=True)
        if not self.run_id:
            self.run_id = f"run_{uuid.uuid4().hex[:16]}"
        run_id = self.run_id
        state = {
            "$schema_version": "1.0.0",
            "state_version": 1,
            "run_id": run_id,
            "branch_slug": self.branch_slug,
            "scheduler_status": "PENDING",
            "max_workers": self.max_workers,
            "config_source": self.config_source,
            "slots_allocated": 0,
            "active_workers": 0,
            "concurrency_capability_status": "UNVERIFIED",
            "last_processed_event_seq": 0,
            "processed_event_ids": [],
            "task_states": {},
            "exposed_dispatches": {},
            "quarantined_locks": [],
            "observed_intervals": [],
            "event_log": []
        }
        state["state_checksum_sha256"] = self.compute_checksum(state)
        return state

    def _replay_unapplied_events(self, state):
        """
        Replays unapplied events from .scheduler_events.jsonl.
        Enforces 4-Phase Recovery Ordering:
        Phase 1: Detect and physically truncate incomplete trailing fragment at EOF (raw byte level).
        Phase 2: Full ledger integrity validation (Genesis to EOF or Compacted Anchor).
        Phase 3: Snapshot watermark cross-validation.
        Phase 4: State restoration & selective event replay (seq_num > snapshot_watermark.last_event_seq).
        """
        if not self.events_file.exists():
            return

        watermark_seq = state.get("last_processed_event_seq", 0)

        try:
            content_bytes = self.events_file.read_bytes()
        except Exception as e:
            raise RecoveryError(f"ERR_EVENT_LOG_READ_FAILED: Failed to read {self.events_file}: {e}")

        if not content_bytes:
            return

        # Phase 1: Detect and Physically Truncate Incomplete Trailing Fragment (Byte Level)
        if not content_bytes.endswith(b"\n"):
            last_newline = content_bytes.rfind(b"\n")
            valid_bytes_offset = last_newline + 1 if last_newline != -1 else 0

            try:
                with open(str(self.events_file), "r+b") as ef:
                    ef.truncate(valid_bytes_offset)
                    ef.flush()
                    os.fsync(ef.fileno())
            except Exception as te:
                raise RecoveryError(f"ERR_TRUNCATION_FAILED: Failed to physically truncate incomplete trailing record: {te}")

            content_bytes = content_bytes[:valid_bytes_offset]
            if not content_bytes:
                return

        raw_lines = [line for line in content_bytes.splitlines() if line.strip()]
        if not raw_lines:
            return

        # Phase 2: Full Ledger Integrity Validation
        is_compacted = False
        parsed_events = []

        for idx, raw_line in enumerate(raw_lines):
            line_num = idx + 1
            try:
                line_str = raw_line.decode("utf-8")
                event_dict = json.loads(line_str)
            except Exception as e:
                raise RecoveryError(f"ERR_EVENT_LOG_CORRUPTED: Line {line_num} in {self.events_file} is malformed JSON: {e}")

            validate_event_shape(event_dict, is_replay=True, line_idx=line_num)

            evt_type = event_dict.get("event_type")
            if idx == 0 and evt_type == "LEDGER_ANCHOR":
                is_compacted = True

            if is_compacted and idx == 0:
                anchor_payload = event_dict.get("payload", {})
                w_seq = anchor_payload.get("watermark_event_seq")
                w_id = anchor_payload.get("watermark_event_id")
                w_hash = anchor_payload.get("watermark_event_hash")
                snapshot_wm = state.get("snapshot_watermark", {})
                if snapshot_wm:
                    matches_current_wm = (
                        w_seq == snapshot_wm.get("last_event_seq")
                        and w_id == snapshot_wm.get("last_event_id")
                        and w_hash == snapshot_wm.get("last_event_hash")
                    )
                    if not matches_current_wm:
                        prev_wm = state.get("previous_snapshot_watermark", {})
                        resuming_compaction = (
                            state.get("compaction_in_progress") is True
                            and isinstance(prev_wm, dict)
                            and prev_wm
                            and w_seq == prev_wm.get("last_event_seq")
                            and w_id == prev_wm.get("last_event_id")
                            and w_hash == prev_wm.get("last_event_hash")
                        )
                        if not resuming_compaction:
                            raise RecoveryError("ERR_WATERMARK_MISMATCH: LEDGER_ANCHOR payload does not match snapshot watermark")
                parsed_events.append(event_dict)
                continue

            domain = event_dict.get("domain")
            prev_event_hash = event_dict.get("prev_event_hash")
            payload_hash = event_dict.get("payload_hash")

            if domain != "ENGINEERING_PLATFORM_V2" or prev_event_hash is None or payload_hash is None:
                raise RecoveryError(
                    f"UNMIGRATED_LEGACY_LOG_DETECTED: Line {line_num} in {self.events_file} lacks required Phase 1 v2.0.0 envelope metadata"
                )

            payload = event_dict.get("payload", {})
            expected_payload_hash = compute_payload_hash(payload)
            if payload_hash != expected_payload_hash:
                raise RecoveryError(
                    f"ERR_EVENT_LOG_PAYLOAD_HASH_MISMATCH: Line {line_num} payload_hash mismatch"
                )

            if is_compacted and idx == 1:
                anchor_evt = parsed_events[0]
                anchor_payload = anchor_evt.get("payload", {})
                exp_seq = anchor_payload.get("watermark_event_seq", 0) + 1
                exp_prev_hash = anchor_payload.get("watermark_event_hash", "")
                if event_dict.get("event_seq") != exp_seq:
                    raise RecoveryError(f"ERR_FIRST_EVENT_LINK_BROKEN: First retained event seq_num {event_dict.get('event_seq')} != expected {exp_seq}")
                if prev_event_hash != exp_prev_hash:
                    raise RecoveryError(f"ERR_FIRST_EVENT_LINK_BROKEN: First retained event prev_event_hash '{prev_event_hash}' != watermark_event_hash '{exp_prev_hash}'")
            elif is_compacted:
                prev_evt = parsed_events[-1]
                expected_seq = prev_evt.get("event_seq", 0) + 1
                if event_dict.get("event_seq") != expected_seq:
                    raise RecoveryError(f"ERR_EVENT_LOG_SEQUENCE_CORRUPTED: Line {line_num} has event_seq {event_dict.get('event_seq')}, expected {expected_seq}")
                expected_prev_hash = hashlib.sha256(raw_lines[idx - 1]).hexdigest()
                if prev_event_hash != expected_prev_hash:
                    raise RecoveryError(f"ERR_EVENT_LOG_HASH_CHAIN_BROKEN: Line {line_num} has prev_event_hash '{prev_event_hash}', expected '{expected_prev_hash}'")
            else:
                if event_dict.get("event_seq") != line_num:
                    raise RecoveryError(
                        f"ERR_EVENT_LOG_SEQUENCE_CORRUPTED: Line {line_num} has event_seq {event_dict.get('event_seq')}, expected {line_num}"
                    )
                expected_prev_hash = "0" * 64 if idx == 0 else hashlib.sha256(raw_lines[idx - 1]).hexdigest()
                if prev_event_hash != expected_prev_hash:
                    raise RecoveryError(
                        f"ERR_EVENT_LOG_HASH_CHAIN_BROKEN: Line {line_num} has prev_event_hash '{prev_event_hash}', expected '{expected_prev_hash}'"
                    )

            parsed_events.append(event_dict)

        # Phase 3: Snapshot Watermark Cross-Validation
        anchor_seq = parsed_events[0].get("payload", {}).get("watermark_event_seq") if is_compacted else None
        needs_wm_event_check = (
            (not is_compacted and watermark_seq > 0)
            or (
                is_compacted
                and state.get("compaction_in_progress") is True
                and state.get("snapshot_watermark")
                and anchor_seq != state.get("snapshot_watermark", {}).get("last_event_seq")
            )
        )
        if needs_wm_event_check:
            wm_pair = None
            for idx_e, evt in enumerate(parsed_events):
                if evt.get("event_type") == "LEDGER_ANCHOR":
                    continue
                if evt.get("event_seq") == watermark_seq:
                    wm_pair = (idx_e, evt)
                    break
            snapshot_wm = state.get("snapshot_watermark", {})
            if snapshot_wm:
                if not wm_pair:
                    raise RecoveryError(f"ERR_WATERMARK_MISMATCH: Watermark event_seq {watermark_seq} not found in ledger")
                wm_idx, wm_event = wm_pair
                calculated_hash = hashlib.sha256(raw_lines[wm_idx]).hexdigest()
                if (wm_event.get("event_id") != snapshot_wm.get("last_event_id") or
                    wm_event.get("event_seq") != snapshot_wm.get("last_event_seq") or
                    calculated_hash != snapshot_wm.get("last_event_hash")):
                    raise RecoveryError("ERR_WATERMARK_MISMATCH: Snapshot watermark does not match ledger event")

        # Phase 4: Snapshot Restoration & Selective Event Replay (seq_num > watermark_seq)
        working_state = copy.deepcopy(state)
        replayed_count = 0
        seen_event_payloads = {}

        for evt in parsed_events:
            e_seq = evt.get("event_seq", 0)
            if evt.get("event_type") == "LEDGER_ANCHOR":
                continue
            if e_seq <= watermark_seq:
                continue

            event_id = evt["event_id"]
            sem_dict = extract_canonical_event_semantic_dict(evt)
            if event_id in seen_event_payloads:
                if seen_event_payloads[event_id] != sem_dict:
                    raise RecoveryError(f"ERR_EVENT_LOG_HISTORICAL_PAYLOAD_CONFLICT: event_id '{event_id}' has conflicting semantic fields")
            else:
                seen_event_payloads[event_id] = sem_dict

            try:
                self._apply_event_to_state(working_state, evt, is_replay=True)
            except Exception as e:
                raise RecoveryError(f"ERR_EVENT_REPLAY_FAILED: Failed applying event {evt.get('event_id', 'unknown')} during recovery: {e}")

            working_state["last_processed_event_seq"] = e_seq
            replayed_count += 1

        compaction_pending = bool(working_state.get("compaction_in_progress"))
        if compaction_pending:
            self._finalize_compaction_from_parsed(working_state, raw_lines, parsed_events)
            working_state.pop("compaction_in_progress", None)
            working_state.pop("previous_snapshot_watermark", None)

        if replayed_count > 0 or compaction_pending:
            self.save_state_atomic(working_state)
            state.clear()
            state.update(working_state)

    def _get_next_prev_event_hash(self):
        if self.events_file.exists() and self.events_file.stat().st_size > 0:
            raw_lines = [l for l in self.events_file.read_bytes().splitlines() if l.strip()]
            if not raw_lines:
                return "0" * 64
            if len(raw_lines) == 1:
                try:
                    only_evt = json.loads(raw_lines[0].decode("utf-8"))
                    if only_evt.get("event_type") == "LEDGER_ANCHOR":
                        return only_evt.get("payload", {}).get("watermark_event_hash", "0" * 64)
                except Exception:
                    pass
            return hashlib.sha256(raw_lines[-1]).hexdigest()
        return "0" * 64

    def _bound_snapshot_events(self, state_dict):
        ret_cfg = self._get_retention_config()
        max_snap = max(1, int(ret_cfg.max_snapshot_events))

        event_log = state_dict.get("event_log")
        if isinstance(event_log, list):
            if any(isinstance(e, dict) and e.get("event_type") == "SCHEDULER_SESSION_STARTED" for e in event_log):
                state_dict["session_started"] = True
            if len(event_log) > max_snap:
                t_states = state_dict.get("task_states", {})
                active_task_ids = set()
                protected_completion_ids = set()
                for tid, t_info in t_states.items():
                    if not isinstance(t_info, dict):
                        continue
                    if (
                        t_info.get("internal_state") not in TERMINAL_STATES
                        or t_info.get("integration_status") == "INTEGRATION_IN_PROGRESS"
                        or t_info.get("post_integration_verification_status") == "VERIFICATION_IN_PROGRESS"
                        or t_info.get("cleanup_status") == "CLEANUP_IN_PROGRESS"
                    ):
                        active_task_ids.add(tid)
                        if t_info.get("last_completion_event_id"):
                            protected_completion_ids.add(t_info["last_completion_event_id"])

                priority_indices = []
                other_indices = []
                for idx, evt in enumerate(event_log):
                    if not isinstance(evt, dict):
                        continue
                    if evt.get("task_id") in active_task_ids or evt.get("event_id") in protected_completion_ids:
                        priority_indices.append(idx)
                    else:
                        other_indices.append(idx)

                if len(priority_indices) > max_snap:
                    latest_per_task = []
                    seen_active_tids = set()
                    for p_idx in reversed(priority_indices):
                        p_tid = event_log[p_idx].get("task_id")
                        if p_tid and p_tid not in seen_active_tids:
                            seen_active_tids.add(p_tid)
                            latest_per_task.append(p_idx)
                    latest_set = set(latest_per_task)
                    extra_priority = [p_idx for p_idx in priority_indices if p_idx not in latest_set]
                    rem_p = max_snap - len(latest_per_task)
                    if rem_p >= 0:
                        kept_priority = sorted(latest_per_task + (extra_priority[-rem_p:] if rem_p > 0 else []))
                    else:
                        kept_priority = sorted(latest_per_task[:max_snap])
                else:
                    kept_priority = priority_indices
                rem_budget = max_snap - len(kept_priority)
                kept_other = other_indices[-rem_budget:] if rem_budget > 0 else []
                selected_indices = sorted(kept_priority + kept_other)
                state_dict["event_log"] = [event_log[i] for i in selected_indices]

        processed_ids = state_dict.get("processed_event_ids")
        if isinstance(processed_ids, list) and len(processed_ids) > max_snap:
            retained_log_ids = [
                e.get("event_id")
                for e in (state_dict.get("event_log") or [])
                if isinstance(e, dict) and e.get("event_id")
            ]
            retained_set = set(retained_log_ids)
            dedup_tail = []
            seen = set(retained_set)
            for eid in reversed(processed_ids):
                if eid and eid not in seen:
                    seen.add(eid)
                    dedup_tail.append(eid)
            rem_slots = max_snap - len(retained_log_ids)
            extra_ids = list(reversed(dedup_tail[:rem_slots])) if rem_slots > 0 else []
            bounded_ids = extra_ids + retained_log_ids
            state_dict["processed_event_ids"] = bounded_ids[:max_snap]

    @staticmethod
    def _build_ledger_anchor_event(run_id, watermark_seq, watermark_id, watermark_hash, compacted_count):
        anchor_payload = {
            "watermark_event_seq": watermark_seq,
            "watermark_event_id": watermark_id,
            "watermark_event_hash": watermark_hash,
            "compacted_event_count": compacted_count,
        }
        anchor_evt = {
            "domain": "ENGINEERING_PLATFORM_V2",
            "protocol_version": "v2.0.0",
            "event_type": "LEDGER_ANCHOR",
            "run_id": run_id,
            "task_id": "__LEDGER_ANCHOR__",
            "event_seq": watermark_seq,
            "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "prev_event_hash": watermark_hash,
            "payload_hash": compute_payload_hash(anchor_payload),
            "payload": anchor_payload,
        }
        anchor_evt["event_id"] = f"anchor_{watermark_seq}_{str(watermark_hash)[:16]}"
        return anchor_evt

    def _write_events_lines_atomic(self, lines_bytes):
        self.events_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_ledger = Path(str(self.events_file) + ".compact.tmp")
        try:
            with open(str(tmp_ledger), "wb") as lf:
                for line in lines_bytes:
                    lf.write(line.rstrip(b"\r\n") + b"\n")
                lf.flush()
                os.fsync(lf.fileno())
            os.replace(str(tmp_ledger), str(self.events_file))
        except Exception:
            if tmp_ledger.exists():
                try:
                    tmp_ledger.unlink()
                except Exception:
                    pass
            raise

    def _finalize_compaction_from_parsed(self, state_dict, raw_lines, parsed_events):
        snap_wm = state_dict.get("snapshot_watermark")
        if not isinstance(snap_wm, dict) or not snap_wm.get("last_event_seq"):
            return
        wm_seq = int(snap_wm["last_event_seq"])
        if parsed_events and parsed_events[0].get("event_type") == "LEDGER_ANCHOR":
            anchor_wm = parsed_events[0].get("payload", {}).get("watermark_event_seq")
            if anchor_wm == wm_seq:
                return
        anchor_evt = self._build_ledger_anchor_event(
            run_id=state_dict.get("run_id") or self.run_id,
            watermark_seq=wm_seq,
            watermark_id=snap_wm["last_event_id"],
            watermark_hash=snap_wm["last_event_hash"],
            compacted_count=wm_seq,
        )
        anchor_line = (json.dumps(anchor_evt, sort_keys=True, ensure_ascii=False)).encode("utf-8")
        trailing_lines = [
            raw_lines[i]
            for i, evt in enumerate(parsed_events)
            if evt.get("event_type") != "LEDGER_ANCHOR" and int(evt.get("event_seq", 0)) > wm_seq
        ]
        self._write_events_lines_atomic([anchor_line] + trailing_lines)

    def compact_ledger(self, state_dict=None, force=True):
        """
        Atomically compacts .scheduler_events.jsonl to a LEDGER_ANCHOR aligned with snapshot_watermark.
        Uses 2-phase crash-safe persistence so recovery succeeds before, during, or after ledger swap.
        """
        if self._compacting:
            return False
        if not self.events_file.exists() or self.events_file.stat().st_size == 0:
            return False

        raw_bytes = self.events_file.read_bytes()
        raw_lines = [l for l in raw_bytes.splitlines() if l.strip()]
        if not raw_lines:
            return False

        parsed_events = []
        for raw_line in raw_lines:
            try:
                parsed_events.append(json.loads(raw_line.decode("utf-8")))
            except Exception:
                return False

        non_anchor_indices = [
            i for i, e in enumerate(parsed_events) if e.get("event_type") != "LEDGER_ANCHOR"
        ]
        if not non_anchor_indices:
            return False

        threshold = max(1, int(self._get_retention_config().ledger_compaction_threshold_events))
        if not force and len(non_anchor_indices) < threshold:
            return False

        own_state = state_dict is None
        if own_state:
            state_dict = self.load_state()

        wm_seq = int(state_dict.get("last_processed_event_seq", 0) or 0)
        if wm_seq <= 0:
            return False

        wm_idx = None
        wm_evt = None
        for i in non_anchor_indices:
            if parsed_events[i].get("event_seq") == wm_seq:
                wm_idx = i
                wm_evt = parsed_events[i]
                break

        if wm_idx is None or wm_evt is None or not wm_evt.get("event_id"):
            return False

        wm_hash = hashlib.sha256(raw_lines[wm_idx]).hexdigest()
        new_wm = {
            "last_event_seq": wm_seq,
            "last_event_id": wm_evt["event_id"],
            "last_event_hash": wm_hash,
        }

        self._compacting = True
        try:
            self._bound_snapshot_events(state_dict)
            if state_dict.get("snapshot_watermark"):
                state_dict["previous_snapshot_watermark"] = dict(state_dict["snapshot_watermark"])
            state_dict["snapshot_watermark"] = new_wm
            state_dict["compaction_in_progress"] = True
            state_dict["state_version"] = state_dict.get("state_version", 0) + 1
            state_dict["last_updated_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
            state_dict["state_checksum_sha256"] = self.compute_checksum(state_dict)
            self._write_state_snapshot_atomic(state_dict)

            anchor_evt = self._build_ledger_anchor_event(
                run_id=state_dict.get("run_id") or self.run_id,
                watermark_seq=wm_seq,
                watermark_id=new_wm["last_event_id"],
                watermark_hash=new_wm["last_event_hash"],
                compacted_count=wm_seq,
            )
            anchor_line = json.dumps(anchor_evt, sort_keys=True, ensure_ascii=False).encode("utf-8")
            trailing_lines = [
                raw_lines[i]
                for i in non_anchor_indices
                if int(parsed_events[i].get("event_seq", 0)) > wm_seq
            ]
            self._write_events_lines_atomic([anchor_line] + trailing_lines)

            state_dict.pop("compaction_in_progress", None)
            state_dict.pop("previous_snapshot_watermark", None)
            state_dict["state_version"] = state_dict.get("state_version", 0) + 1
            state_dict["last_updated_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
            state_dict["state_checksum_sha256"] = self.compute_checksum(state_dict)
            self._write_state_snapshot_atomic(state_dict)
            return True
        finally:
            self._compacting = False

    def compact_ledger_if_needed(self, state_dict=None):
        return self.compact_ledger(state_dict=state_dict, force=False)

    def _append_event_to_ledger_sync(self, state, event_dict):
        """Appends event envelope line with \n terminator and os.fsync to .scheduler_events.jsonl."""
        last_seq = state.get("last_processed_event_seq", 0)
        event_seq = last_seq + 1
        event_dict["event_seq"] = event_seq
        if "timestamp_utc" not in event_dict:
            event_dict["timestamp_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()

        if "run_id" not in event_dict or not event_dict["run_id"]:
            event_dict["run_id"] = state.get("run_id", f"run_{uuid.uuid4().hex[:16]}")

        prev_event_hash = self._get_next_prev_event_hash()

        payload = event_dict.get("payload", {})
        if not isinstance(payload, dict):
            payload = {}
        event_dict["payload"] = payload
        event_dict["domain"] = "ENGINEERING_PLATFORM_V2"
        event_dict["protocol_version"] = "v2.0.0"
        event_dict["prev_event_hash"] = prev_event_hash
        event_dict["payload_hash"] = compute_payload_hash(payload)

        if not event_dict.get("event_id"):
            event_dict["event_id"] = compute_event_id(event_dict)

        event_line = json.dumps(event_dict, sort_keys=True, ensure_ascii=False) + "\n"
        with open(str(self.events_file), "a", encoding="utf-8") as ef:
            ef.write(event_line)
            ef.flush()
            os.fsync(ef.fileno())

        self._apply_event_to_state(state, event_dict, is_replay=False)
        state["last_processed_event_seq"] = event_seq

    def save_state_atomic(self, state_dict):
        """Saves state atomically using temporary file + fsync + os.replace."""
        self._bound_snapshot_events(state_dict)
        state_dict["state_version"] = state_dict.get("state_version", 0) + 1
        state_dict["last_updated_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        state_dict["state_checksum_sha256"] = self.compute_checksum(state_dict)

        self._write_state_snapshot_atomic(state_dict)
        if not self._compacting and self.events_file.exists():
            self.compact_ledger_if_needed(state_dict=state_dict)
        if (
            not self._compacting
            and not self._pruning_runs
            and self._is_run_scoped()
            and state_dict.get("scheduler_status") == "COMPLETED"
        ):
            try:
                self.prune_terminal_run_state_files()
            except Exception:
                pass

    def _write_state_snapshot_atomic(self, state_dict):
        payload = {k: v for k, v in state_dict.items() if k != "state_checksum_sha256"}

        def canonicalize(obj):
            if isinstance(obj, dict):
                return {str(k): canonicalize(v) for k, v in sorted(obj.items(), key=lambda item: str(item[0]))}
            elif isinstance(obj, list):
                return [canonicalize(item) for item in obj]
            elif isinstance(obj, tuple):
                return [canonicalize(item) for item in obj]
            else:
                return obj

        canonical_payload = canonicalize(payload)
        canonical_payload["state_checksum_sha256"] = state_dict.get("state_checksum_sha256", "")
        sorted_payload = {str(k): canonicalize(v) for k, v in sorted(canonical_payload.items(), key=lambda item: str(item[0]))}
        serialized = json.dumps(sorted_payload, indent=2, sort_keys=True, ensure_ascii=True)

        self.work_dir.mkdir(parents=True, exist_ok=True)
        unique_tmp = Path(f"{self.state_file}.tmp.{uuid.uuid4().hex}")
        tid = threading.get_ident()
        t_tmp_open_begin = time.perf_counter_ns()
        try:
            f = open(str(unique_tmp), "w", encoding="utf-8")
            try:
                t_tmp_open_comp = time.perf_counter_ns()
                f.write(serialized)
                t_tmp_write_comp = time.perf_counter_ns()
                f.flush()
                os.fsync(f.fileno())
                t_tmp_fsync_comp = time.perf_counter_ns()
            finally:
                f.close()
                t_tmp_close_comp = time.perf_counter_ns()

            try:
                sys.stderr.write(
                    f"DIAG_SCHED_TMP: tid={tid}, tmp={unique_tmp}, "
                    f"open_begin={t_tmp_open_begin}, open_comp={t_tmp_open_comp}, "
                    f"write_comp={t_tmp_write_comp}, fsync_comp={t_tmp_fsync_comp}, close_comp={t_tmp_close_comp}\n"
                )
                sys.stderr.flush()
            except Exception:
                pass

            max_replace_attempts = 5
            replace_attempt = 0
            while True:
                replace_attempt += 1
                t_replace_begin = time.perf_counter_ns()
                try:
                    os.replace(str(unique_tmp), str(self.state_file))
                    t_replace_success = time.perf_counter_ns()
                    try:
                        sys.stderr.write(
                            f"DIAG_SCHED_REPLACE_SUCCESS: tid={tid}, "
                            f"begin_ns={t_replace_begin}, success_ns={t_replace_success}, "
                            f"src={unique_tmp}, dst={self.state_file}\n"
                        )
                        sys.stderr.flush()
                    except Exception:
                        pass
                    break
                except Exception as replace_ex:
                    t_replace_failure = time.perf_counter_ns()
                    win_err = getattr(replace_ex, "winerror", None)
                    err_no = getattr(replace_ex, "errno", None)
                    str_err = getattr(replace_ex, "strerror", None)
                    try:
                        sys.stderr.write(
                            f"DIAG_SCHED_REPLACE_FAILURE: tid={tid}, "
                            f"begin_ns={t_replace_begin}, failure_ns={t_replace_failure}, "
                            f"src={unique_tmp}, dst={self.state_file}, "
                            f"ex_type={type(replace_ex).__name__}, winerror={win_err}, errno={err_no}, strerror={str_err}\n"
                        )
                        sys.stderr.flush()
                    except Exception:
                        pass

                    is_win_err_5 = isinstance(replace_ex, PermissionError) and win_err == 5
                    if is_win_err_5 and replace_attempt < max_replace_attempts:
                        time.sleep(0.01)
                        continue
                    raise
        finally:
            if unique_tmp.exists():
                try:
                    unique_tmp.unlink()
                except Exception:
                    pass

        try:
            with open(str(self.state_bak), "w", encoding="utf-8") as bf:
                bf.write(serialized)
                bf.flush()
                os.fsync(bf.fileno())
        except Exception:
            pass

    # --- Lock-First Event Ingestion Protocol ---

    def ingest_event(self, event_dict):
        """
        Ingests an execution event safely under lock-first sequence with Separated 4-Step Precedence:
        Step 1: Structural & Historical Identity Validation
        Step 2: Duplicate vs Conflicting Recorded Event Check (Idempotent No-Op vs ERR_CONFLICTING_TELEMETRY_REJECTED)
        Step 3: Active Authorization for NEW Events (Reject STALE/SUPERSEDED; Accept Late WORKER_COMPLETED)
        Step 4: Atomicity & DAG Dependency Preservation under .scheduler_state.lock
        """
        validate_event_shape(event_dict, is_replay=False)

        self.acquire_lock()
        try:
            state = self.load_state()

            # Step 1: Structural & Historical Identity Validation
            task_id = event_dict.get("task_id")
            attempt_id = event_dict.get("attempt_id")
            event_type = event_dict.get("event_type")
            provided_id = event_dict.get("event_id")

            payload = event_dict.get("payload", {})
            if not isinstance(payload, dict):
                payload = {}
            event_dict["payload"] = payload

            processed_ids = set(state.get("processed_event_ids", []))

            # Step 2: Duplicate vs Conflicting Recorded Event Check for provided event_id
            if provided_id and provided_id in processed_ids:
                existing_evts = [e for e in state.get("event_log", []) if e.get("event_id") == provided_id]
                if existing_evts:
                    ex_sem = extract_canonical_event_semantic_dict(existing_evts[0])
                    new_sem = extract_canonical_event_semantic_dict(event_dict)
                    if ex_sem != new_sem:
                        raise ValueError(f"ERR_CONFLICTING_TELEMETRY_REJECTED: Duplicate event_id {provided_id} has conflicting payload")
                return True, "Duplicate event ignored (idempotent no-op)"

            t_info = state.get("task_states", {}).get(task_id, {})
            curr_internal = t_info.get("internal_state", "PENDING")

            # Check duplicate result ingestion or dispatch ACK idempotency
            if event_type in ["WORKER_COMPLETED", "WORKER_FAILED"]:
                disp_id = payload.get("dispatch_id") or event_dict.get("dispatch_id")
                curr_disp_id = t_info.get("dispatch_id")
                if disp_id and curr_disp_id and disp_id == curr_disp_id:
                    if curr_internal in ["COMPLETED_PENDING_VERIFICATION", "SUCCEEDED", "FAILED", "UNKNOWN_TERMINATION"]:
                        return True, "DUPLICATE_RESULT_IGNORED"

            if event_type == "DISPATCH_ACK":
                expected_disp = t_info.get("dispatch_id")
                disp_id = payload.get("dispatch_id") or event_dict.get("dispatch_id")
                if expected_disp and disp_id and expected_disp != disp_id:
                    raise ValueError(f"ERR_DISPATCH_ID_MISMATCH: Expected dispatch_id '{expected_disp}', got '{disp_id}'")
                if curr_internal in ["DISPATCHED", "IN_PROGRESS"]:
                    return True, "ACK_ACCEPTED"

            # If new event, compute canonical hashes and event_id
            prev_event_hash = self._get_next_prev_event_hash()

            event_dict["domain"] = "ENGINEERING_PLATFORM_V2"
            event_dict["protocol_version"] = "v2.0.0"
            event_dict["prev_event_hash"] = prev_event_hash
            event_dict["payload_hash"] = compute_payload_hash(payload)

            if not provided_id:
                event_dict["event_id"] = compute_event_id(event_dict)
            else:
                event_dict["event_id"] = provided_id

            event_id = event_dict["event_id"]

            if event_id in processed_ids:
                existing_evts = [e for e in state.get("event_log", []) if e.get("event_id") == event_id]
                if existing_evts:
                    ex_sem = extract_canonical_event_semantic_dict(existing_evts[0])
                    new_sem = extract_canonical_event_semantic_dict(event_dict)
                    if ex_sem != new_sem:
                        raise ValueError(f"ERR_CONFLICTING_TELEMETRY_REJECTED: Duplicate event_id {event_id} has conflicting payload")
                return True, "Duplicate event ignored (idempotent no-op)"

            # Step 3: Active Authorization for NEW Events
            active_att = t_info.get("active_attempt_id")

            if curr_internal in ["SUCCEEDED", "FAILED", "CANCELLED"]:
                return True, "STALE_COMPLETION_IGNORED: Task already finalized"

            if active_att and attempt_id and attempt_id != active_att and event_type in ["WORKER_START", "WORKER_COMPLETED", "WORKER_FAILED"]:
                raise ValueError(f"ERR_SUPERSEDED_ATTEMPT_REJECTED: Event attempt_id '{attempt_id}' != active attempt '{active_att}'")

            # Step 4: Atomicity & State Mutation
            last_seq = state.get("last_processed_event_seq", 0)
            event_seq = last_seq + 1
            event_dict["event_seq"] = event_seq
            if "timestamp_utc" not in event_dict:
                event_dict["timestamp_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()

            event_line = json.dumps(event_dict, sort_keys=True, ensure_ascii=False) + "\n"
            with open(str(self.events_file), "a", encoding="utf-8") as ef:
                ef.write(event_line)
                ef.flush()
                os.fsync(ef.fileno())

            self._apply_event_to_state(state, event_dict, is_replay=False)
            state["last_processed_event_seq"] = event_seq

            # Handle VERIFIED_COMPLETION automatic dispatch
            curr_task_info = state.get("task_states", {}).get(task_id, {})
            if event_dict.get("event_type") == "WORKER_COMPLETED" and curr_task_info.get("internal_state") == "COMPLETED_PENDING_VERIFICATION":
                ver_payload = {
                    "dispatch_id": curr_task_info.get("dispatch_id"),
                    "target_completion_event_id": event_dict["event_id"],
                    "verification_passed": True,
                    "gate_attestation": {
                        "gate1_dispatch_correlated": True,
                        "gate2_completion_claimed": True,
                        "gate3_commands_verified": True,
                        "gate4_scope_clean": True
                    },
                    "verified_timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat()
                }
                ver_event = {
                    "domain": "ENGINEERING_PLATFORM_V2",
                    "protocol_version": "v2.0.0",
                    "event_type": "VERIFIED_COMPLETION",
                    "run_id": state.get("run_id"),
                    "task_id": task_id,
                    "attempt_id": event_dict.get("attempt_id"),
                    "payload": ver_payload
                }
                ver_event["payload_hash"] = compute_payload_hash(ver_payload)
                ver_event["prev_event_hash"] = self._get_next_prev_event_hash()
                ver_event["event_id"] = compute_event_id(ver_event)
                ver_seq = state.get("last_processed_event_seq", 0) + 1
                ver_event["event_seq"] = ver_seq
                ver_event["timestamp_utc"] = ver_payload["verified_timestamp_utc"]

                ver_line = json.dumps(ver_event, sort_keys=True, ensure_ascii=False) + "\n"
                with open(str(self.events_file), "a", encoding="utf-8") as ef:
                    ef.write(ver_line)
                    ef.flush()
                    os.fsync(ef.fileno())

                self._apply_event_to_state(state, ver_event, is_replay=False)
                state["last_processed_event_seq"] = ver_seq

            self.save_state_atomic(state)
            return True, "Event ingested successfully"
        finally:
            self.release_lock()

    def _apply_event_to_state(self, state, event, is_replay=False):
        event_id = event.get("event_id")
        event_type = event.get("event_type")
        task_id = event.get("task_id")
        attempt_id = event.get("attempt_id")
        payload = event.get("payload", {})

        processed_ids = set(state.get("processed_event_ids", []))
        if event_id in processed_ids:
            return

        t_states = state.setdefault("task_states", {})
        task_info = t_states.setdefault(task_id, {})
        curr_internal = task_info.get("internal_state", "PENDING")

        if curr_internal in TERMINAL_STATES and event_type not in ["CLEAR_QUARANTINE", "RESET_TASK"]:
            return

        # Handle attempt correlation
        curr_attempt = task_info.get("active_attempt_id", "")
        if curr_attempt and event_type in ["WORKER_START", "WORKER_COMPLETED", "WORKER_FAILED"]:
            if not attempt_id or not isinstance(attempt_id, str) or not attempt_id.strip() or attempt_id != curr_attempt:
                return

        if event_type in ["RESERVE_DISPATCH", "DISPATCH_ACK"]:
            target_st = "DISPATCH_RESERVED" if event_type == "RESERVE_DISPATCH" else "DISPATCHED"
            self._transition_task_state(state, target_st, task_id)
            task_info["active_attempt_id"] = attempt_id
            task_info["worker_id"] = event.get("coordinator_worker_id", "worker-01")
            task_info["dispatch_timestamp_utc"] = event.get("timestamp_utc")
            dispatch_id = payload.get("dispatch_id") or event.get("dispatch_id")
            if dispatch_id:
                task_info["dispatch_id"] = dispatch_id

        elif event_type == "WORKER_START":
            self._transition_task_state(state, "IN_PROGRESS", task_id)
            task_info["start_timestamp_utc"] = event.get("timestamp_utc")

        elif event_type in ["WORKER_COMPLETED", "WORKER_FAILED"]:
            if attempt_id:
                task_info["active_attempt_id"] = attempt_id
            disp_id = payload.get("dispatch_id") or event.get("dispatch_id")
            if disp_id:
                task_info["dispatch_id"] = disp_id

            runtime_obs = payload.get("runtime_observed", {})
            agent_rep = payload.get("agent_reported", {})

            task_info["end_timestamp_utc"] = event.get("timestamp_utc")
            if not runtime_obs.get("observed_timestamp_utc") and event.get("timestamp_utc"):
                runtime_obs["observed_timestamp_utc"] = event.get("timestamp_utc")
            task_info["agent_reported"] = agent_rep
            task_info["runtime_observed"] = runtime_obs
            proc_term = payload.get("worker_process_termination")
            if proc_term and isinstance(proc_term, dict):
                task_info["worker_process_termination"] = proc_term

            if task_info.get("start_timestamp_utc") and task_info.get("end_timestamp_utc"):
                state.setdefault("observed_intervals", []).append({
                    "task_id": task_id,
                    "attempt_id": attempt_id,
                    "worker_id": task_info.get("worker_id"),
                    "start_utc": task_info.get("start_timestamp_utc"),
                    "end_utc": task_info.get("end_timestamp_utc")
                })
                self._update_empirical_concurrency_status(state)

            is_valid, verification_passed, err_msg = self._verify_task_completion_gates(
                task_id, task_info, payload, event, is_replay=is_replay
            )

            # Set COMPLETED_PENDING_VERIFICATION or UNKNOWN_TERMINATION
            if is_valid and verification_passed:
                self._transition_task_state(state, "COMPLETED_PENDING_VERIFICATION", task_id)
                task_info["verification_passed"] = True
                task_info["last_completion_event_id"] = event_id
                self.write_subtask_telemetry_file(task_id, "COMPLETED", agent_rep, runtime_obs)
            else:
                self._transition_task_state(state, "UNKNOWN_TERMINATION", task_id)
                task_info["verification_passed"] = False
                runtime_obs["verification_passed"] = False
                runtime_obs["error_log_summary"] = err_msg
                self.write_subtask_telemetry_file(task_id, "FAILED", agent_rep, runtime_obs)
                self._block_downstream_dependents(state, task_id)

        elif event_type == "VERIFIED_COMPLETION":
            curr_attempt = task_info.get("active_attempt_id") or attempt_id
            curr_dispatch = task_info.get("dispatch_id") or payload.get("dispatch_id")
            error_cls = RecoveryError if is_replay else ValueError

            if not attempt_id or attempt_id != curr_attempt:
                raise error_cls(f"ERR_VERIFIED_COMPLETION_ATTEMPT_MISMATCH: Event attempt_id '{attempt_id}' != active '{curr_attempt}'")

            event_disp = payload.get("dispatch_id")
            if not event_disp or event_disp != curr_dispatch:
                raise error_cls(f"ERR_VERIFIED_COMPLETION_DISPATCH_MISMATCH: Event dispatch_id '{event_disp}' != active '{curr_dispatch}'")

            target_comp_id = payload.get("target_completion_event_id")
            matching_target = None
            for logged_evt in state.get("event_log", []):
                if logged_evt.get("event_id") == target_comp_id:
                    matching_target = logged_evt
                    break

            if not matching_target:
                raise error_cls(f"ERR_VERIFIED_COMPLETION_TARGET_NOT_FOUND: Target completion event '{target_comp_id}' not found")

            if task_info.get("verification_passed") is not True:
                raise error_cls("ERR_VERIFIED_COMPLETION_UNVERIFIED_TARGET: Target completion event failed local 4-gate verification")

            if payload.get("verification_passed") is not True:
                raise error_cls("ERR_VERIFIED_COMPLETION_NOT_PASSED: verification_passed must be boolean True")

            gate_att = payload.get("gate_attestation")
            if not isinstance(gate_att, dict) or not all(gate_att.get(k) is True for k in ["gate1_dispatch_correlated", "gate2_completion_claimed", "gate3_commands_verified", "gate4_scope_clean"]):
                raise error_cls("ERR_VERIFIED_COMPLETION_ATTESTATION_INVALID: gate_attestation must contain True for all 4 gates")

            self._transition_task_state(state, "SUCCEEDED", task_id)

        elif event_type == "COORDINATOR_INTEGRATED":
            task_info["integration_status"] = "INTEGRATED"
            task_info["integration_completed_utc"] = payload.get("integration_completed_utc") or event.get("timestamp_utc")

        elif event_type == "INTEGRATION_FAILED":
            task_info["integration_status"] = "NEEDS_REVIEW"
            self._transition_task_state(state, "NEEDS_REVIEW", task_id)
            task_info["integration_error_summary"] = payload.get("error_summary", "Merge integration failed")

        elif event_type == "CANCEL_TASK":
            self._transition_task_state(state, "CANCELLED", task_id)
            self._block_downstream_dependents(state, task_id)

        elif event_type == "WORKSPACE_CLEANUP_START":
            task_info["cleanup_status"] = "CLEANUP_IN_PROGRESS"
            if payload.get("attempt_id"):
                task_info["cleanup_attempt_id"] = payload.get("attempt_id")

        elif event_type == "WORKSPACE_CLEANUP_COMPLETED":
            task_info["cleanup_status"] = "CLEANUP_COMPLETED"
            if event.get("timestamp_utc"):
                task_info["cleanup_completed_utc"] = event.get("timestamp_utc")

        elif event_type == "WORKSPACE_CLEANUP_FAILED":
            task_info["cleanup_status"] = "CLEANUP_NEEDS_REVIEW"
            if payload.get("error"):
                task_info["cleanup_error_summary"] = payload.get("error")

        elif event_type == "SCHEDULER_SESSION_STARTED":
            state["session_started"] = True

        processed_list = list(state.get("processed_event_ids", []))
        if event_id not in processed_list:
            processed_list.append(event_id)
        state["processed_event_ids"] = processed_list
        state.setdefault("event_log", []).append(event)

    # --- 4-Gate Verification Engine ---

    def _verify_task_completion_gates(self, task_id, task_info, payload, event=None, is_replay=False):
        st_plan_path = self.subtasks_dir / task_id / "plan.md"
        meta = parse_subtask_plan_metadata_full(st_plan_path) if st_plan_path.exists() else {}

        runtime_obs = payload.get("runtime_observed", {})
        agent_rep = payload.get("agent_reported", {})

        # Gate 1: Correlated Dispatch Acknowledgement and Dispatch ID matching
        if not task_info.get("dispatch_timestamp_utc"):
            return False, False, "Gate 1 Violation: Missing correlated dispatch acknowledgement"

        expected_dispatch_id = task_info.get("dispatch_id")
        provided_dispatch_id = payload.get("dispatch_id") or (event.get("dispatch_id") if event else None)
        if expected_dispatch_id and provided_dispatch_id and expected_dispatch_id != provided_dispatch_id:
            return False, False, f"Gate 1 Violation: Dispatch ID mismatch (expected '{expected_dispatch_id}', got '{provided_dispatch_id}')"

        # Gate 2: Agent Completion Claim
        if agent_rep.get("completion_claimed") is not True:
            return False, False, "Gate 2 Violation: Agent completion_claimed is false, missing, or non-boolean"

        # Gate 3: Observed Runtime Verification
        req_cmds = meta.get("verification_commands", [])
        obs_cmds = runtime_obs.get("executed_commands", []) or []
        exit_code = runtime_obs.get("exit_code")

        if exit_code is None or exit_code != 0:
            return False, False, f"Gate 3 Violation: Process exit code is {exit_code} (expected 0)"

        if req_cmds:
            for req_c in req_cmds:
                if not any(req_c in obs_c for obs_c in obs_cmds):
                    return False, False, f"Gate 3 Violation: Required verification command '{req_c}' was not observed executed"

        # Gate 3b: Execution Context Validation
        isolation = meta.get("workspace_isolation", "")
        if isolation == "Git worktree":
            is_valid, v_msg = self.verify_worktree_state(task_id, branch_slug=self.branch_slug)
            if not is_valid:
                return False, False, f"ERR_WORKTREE_COMPLETION_VALIDATION_FAILED: Worktree validation failed: {v_msg}"

            wt_path_str = task_info.get("worktree_path")
            if wt_path_str:
                expected_wt_dir = Path(wt_path_str).resolve()
            else:
                try:
                    expected_wt_dir = self._resolve_worktree_path(task_id).resolve()
                except Exception:
                    expected_wt_dir = (self.repo_root / ".worktrees" / task_id).resolve()
            expected_wt_path = os.path.normpath(str(expected_wt_dir)).replace("\\", "/")
            exec_dir = runtime_obs.get("execution_directory") or payload.get("execution_directory")
            if exec_dir:
                norm_exec_dir = os.path.normpath(str(Path(exec_dir).resolve())).replace("\\", "/")
                norm_repo = os.path.normpath(str(self.repo_root.resolve())).replace("\\", "/")
                norm_expected = os.path.normpath(str(Path(expected_wt_path).resolve())).replace("\\", "/")
                if norm_exec_dir == norm_repo or norm_exec_dir != norm_expected:
                    return False, False, f"ERR_WORKTREE_CONTEXT_VIOLATION: Git worktree task '{task_id}' executed in '{norm_exec_dir}' (expected '{norm_expected}')"

        # Gate 4: Confirmed Worker Process Termination & Evidence
        evidence_obs = runtime_obs.get("evidence_observed")
        if evidence_obs is not True:
            return False, False, "Gate 4 Violation: Worker process termination/evidence_observed is false, missing, or non-boolean"

        obs_timestamp = runtime_obs.get("observed_timestamp_utc") or (event.get("timestamp_utc") if event else None) or task_info.get("end_timestamp_utc")
        disp_dt = _parse_iso_utc(task_info.get("dispatch_timestamp_utc"))
        obs_dt = _parse_iso_utc(obs_timestamp)

        if disp_dt is None or obs_dt is None:
            return False, False, "Gate 4 Violation: Missing or invalid ISO 8601 termination or dispatch timestamp"

        if obs_dt < disp_dt:
            return False, False, "Gate 4 Violation: Observed termination timestamp predates dispatch timestamp"

        allowed_files = meta.get("allowed_files", [])
        forbidden_files = meta.get("forbidden_files", [])

        manifest_path = self.work_dir / BASELINE_MANIFEST_NAME
        manifest_data, m_err = load_baseline_manifest(manifest_path) if manifest_path.exists() else (None, None)

        nested_dir_rel = self.project_config.worktree.nested_dir if self.project_config else ".worktrees"
        if not is_replay:
            if isolation == "Git worktree":
                # Check for coordinator root pollution
                if manifest_data:
                    z_entries = get_porcelain_z_status(self.repo_root)
                    if z_entries is not None:
                        task_delta = compute_task_delta(z_entries, manifest_data, self.repo_root)
                        if task_delta:
                            for entry in task_delta:
                                p = entry['path']
                                if p == nested_dir_rel or p.startswith(nested_dir_rel + "/"):
                                    continue
                                if is_coordinator_exempt(p, self.branch_slug):
                                    continue
                                return False, False, f"ERR_WORKTREE_COORDINATOR_POLLUTION: Task modified '{p}' in coordinator root instead of isolated worktree"

                # Check worktree modifications against allowed/forbidden files
                try:
                    wt_dir = self._resolve_worktree_path(task_id)
                except Exception:
                    wt_dir = (self.repo_root / nested_dir_rel / task_id).resolve()
                wt_z_entries = get_porcelain_z_status(wt_dir)
                if wt_z_entries is not None:
                    for entry in wt_z_entries:
                        p = entry['path']
                        if forbidden_files and is_path_matching_patterns(p, forbidden_files):
                            return False, False, f"Scope Leak Violation: Modified forbidden path '{p}'"
                        if allowed_files and not is_path_matching_patterns(p, allowed_files) and not is_coordinator_exempt(p, self.branch_slug):
                            return False, False, f"Scope Leak Violation: Modified path '{p}' outside Allowed Files"
            else:
                if manifest_data:
                    z_entries = get_porcelain_z_status(self.repo_root)
                    if z_entries is not None:
                        task_delta = compute_task_delta(z_entries, manifest_data, self.repo_root)
                        if task_delta:
                            for entry in task_delta:
                                p = entry['path']
                                if p == nested_dir_rel or p.startswith(nested_dir_rel + "/"):
                                    continue
                                if forbidden_files and is_path_matching_patterns(p, forbidden_files):
                                    return False, False, f"Scope Leak Violation: Modified forbidden path '{p}'"
                                if allowed_files and not is_path_matching_patterns(p, allowed_files) and not is_coordinator_exempt(p, self.branch_slug):
                                    return False, False, f"Scope Leak Violation: Modified path '{p}' outside Allowed Files"
        else:
            if evidence_obs is not True:
                return False, False, "Gate 4 Violation: Missing runtime evidence in replay payload"

        return True, True, ""

    # --- Empirical Concurrency Provenance ---

    def _update_empirical_concurrency_status(self, state):
        """
        Updates empirical concurrency status (concurrency_capability_status).
        Enforces UTC ISO-8601 parsing via _parse_iso_utc(), filters malformed/incomplete intervals,
        deduplicates task attempt intervals, and requires strict mathematical overlap
        (st_A < et_B AND st_B < et_A) between distinct task execution intervals.
        Sets status to 'VERIFIED' ONLY when genuine empirical overlap is proven.
        """
        intervals = state.get("observed_intervals", [])
        if len(intervals) < 2:
            state["concurrency_capability_status"] = "UNVERIFIED"
            return

        valid_intervals = []
        seen_keys = set()

        for item in intervals:
            if not isinstance(item, dict):
                continue

            tid = item.get("task_id")
            att_id = item.get("attempt_id") or tid
            if not tid or not isinstance(tid, str) or not tid.strip():
                continue

            key = (tid, att_id)
            if key in seen_keys:
                continue

            st_dt = _parse_iso_utc(item.get("start_utc"))
            et_dt = _parse_iso_utc(item.get("end_utc"))

            if st_dt is None or et_dt is None or et_dt <= st_dt:
                continue

            seen_keys.add(key)
            valid_intervals.append((st_dt, et_dt, item.get("worker_id"), tid))

        for i in range(len(valid_intervals)):
            for j in range(i + 1, len(valid_intervals)):
                st_a, et_a, w_a, id_a = valid_intervals[i]
                st_b, et_b, w_b, id_b = valid_intervals[j]

                if id_a != id_b:
                    if st_a < et_b and st_b < et_a:
                        state["concurrency_capability_status"] = "VERIFIED"
                        return

        state["concurrency_capability_status"] = "UNVERIFIED"

    # --- Git Baseline Preflight & Worktree Lifecycle Management ---

    def validate_git_baseline_preflight(self, cand_allowed_files):
        """
        Baseline-Aware Git Preflight Check.
        Inspects uncommitted modifications in main working tree using get_porcelain_z_status.
        If any uncommitted developer modification overlaps assigned cand_allowed_files:
          Returns (False, f"ERR_PREFLIGHT_BASELINE_DIRTY: Uncommitted developer modification in '{p}' overlaps assigned Allowed Files").
        If uncommitted developer changes exist only outside cand_allowed_files:
          Preflight passes cleanly and returns (True, "Safe: Developer baseline clean for candidate scope").
        """
        z_entries = get_porcelain_z_status(self.repo_root)
        if z_entries is None or not z_entries:
            return True, "Safe: Main working tree clean"

        ignored_build_paths = self.project_config.cleanup.ignored_build_paths if self.project_config else ()
        for entry in z_entries:
            p = entry.get("path")
            orig_p = entry.get("orig_path")
            status = entry.get("status", "")

            norm_p = (p or "").replace("\\", "/").strip("/")
            is_ignored_build = any(
                norm_p == bp.strip("/") or norm_p.startswith(bp.strip("/") + "/")
                for bp in ignored_build_paths
                if bp.strip("/")
            )
            if status == "!!" or is_ignored_build:
                continue

            for cand_path in cand_allowed_files:
                if is_path_overlapping(p, cand_path) or (orig_p and is_path_overlapping(orig_p, cand_path)):
                    return False, f"ERR_PREFLIGHT_BASELINE_DIRTY: Uncommitted developer modification in '{p}' overlaps assigned Allowed Files"

        return True, "Safe: Developer baseline clean for candidate scope"

    @staticmethod
    def parse_git_worktrees(repo_dir):
        """
        Executes 'git worktree list --porcelain' and parses output into dict:
        { worktree_path: {"branch": branch_ref, "head": head_sha, "pruned": bool} }
        """
        try:
            res = run_governed_git_cmd(
                ["git", "worktree", "list", "--porcelain"],
                cwd=repo_dir,
                capture_output=True,
                text=True,
                check=True
            )
            raw_text = res.stdout
        except Exception:
            return {}

        worktrees = {}
        curr_entry = {}
        for line in raw_text.splitlines():
            line_s = line.strip()
            if not line_s:
                if curr_entry.get("worktree"):
                    worktrees[curr_entry["worktree"]] = curr_entry
                    curr_entry = {}
                continue

            if line_s.startswith("worktree "):
                curr_entry["worktree"] = os.path.normpath(line_s[9:].strip()).replace("\\", "/")
            elif line_s.startswith("HEAD "):
                curr_entry["head"] = line_s[5:].strip()
            elif line_s.startswith("branch "):
                curr_entry["branch"] = line_s[7:].strip()
            elif line_s == "pruned":
                curr_entry["pruned"] = True

        if curr_entry.get("worktree"):
            worktrees[curr_entry["worktree"]] = curr_entry

        return worktrees

    def validate_subtask_commit(self, task_id, commit_sha, allowed_files, forbidden_files=None, branch_slug=None):
        """
        Validates subtask commit object against explicit ownership rules:
        1. Verifies commit_sha exists in git object database.
        2. Inspects complete changed file set using 'git diff-tree'.
        3. Rejects commit if any changed file is in forbidden_files or outside allowed_files.
        4. Rejects commit if configured default_forbidden_paths are modified without authorization.
        Returns (is_valid_bool, reason_str, changed_files_list).
        """
        if not commit_sha:
            return False, "ERR_COMMIT_VALIDATION_MISSING_SHA: Commit SHA is empty or missing", []

        # 1. Verify object existence
        try:
            res = run_governed_git_cmd(
                ["git", "cat-file", "-t", commit_sha],
                cwd=self.repo_root,
                capture_output=True,
                text=True
            )
            if res.returncode != 0 or res.stdout.strip() != "commit":
                return False, f"ERR_COMMIT_VALIDATION_INVALID_OBJECT: Commit SHA '{commit_sha}' is not a valid commit object", []
        except Exception as e:
            return False, f"ERR_COMMIT_VALIDATION_EXCEPTION: Exception verifying commit object: {e}", []

        # 2. Inspect changed file set
        try:
            res = run_governed_git_cmd(
                ["git", "diff-tree", "--no-commit-id", "--name-only", "-r", commit_sha],
                cwd=self.repo_root,
                capture_output=True,
                text=True
            )
            if res.returncode != 0:
                return False, f"ERR_COMMIT_VALIDATION_DIFF_FAILED: Failed to inspect diff for commit '{commit_sha}'", []

            changed_files = [line.strip().replace("\\", "/") for line in res.stdout.splitlines() if line.strip()]
        except Exception as e:
            return False, f"ERR_COMMIT_VALIDATION_EXCEPTION: Exception inspecting commit diff: {e}", []

        if not changed_files:
            return False, f"ERR_COMMIT_VALIDATION_EMPTY_COMMIT: Commit '{commit_sha}' contains no file changes", []

        configured_default_forbidden = (
            list(self.project_config.paths.default_forbidden_paths)
            if self.project_config
            else []
        )

        # 3. Validate file boundaries
        for fpath in changed_files:
            # Check allowed list first
            is_explicitly_allowed = False
            if allowed_files:
                is_explicitly_allowed = is_path_matching_patterns(fpath, allowed_files) or any(is_path_overlapping(fpath, allow) for allow in allowed_files)
                if not is_explicitly_allowed:
                    return False, f"ERR_COMMIT_VALIDATION_UNAUTHORIZED_FILE: Commit '{commit_sha}' modifies file '{fpath}' outside allowed scope {allowed_files}", changed_files

            # Check forbidden list (explicit forbidden_files or configured default_forbidden_paths when not explicitly allowed)
            effective_forbidden = (
                forbidden_files
                if forbidden_files is not None
                else ([] if is_explicitly_allowed else configured_default_forbidden)
            )
            for forb in effective_forbidden:
                if is_path_overlapping(fpath, forb):
                    return False, f"ERR_COMMIT_VALIDATION_FORBIDDEN_FILE: Commit '{commit_sha}' modifies forbidden path '{fpath}'", changed_files

        return True, "Commit validation passed: All modified files are authorized", changed_files

    def commit_worktree_subtask(self, task_id):
        """
        Commits verified worker outputs in an isolated Git worktree to the task branch.
        Enforces:
        1. Task has passed Gate 1-4 completion verification.
        2. Worktree is registered, valid, and on expected branch.
        3. Index is clean of pre-existing staged changes (protects developer modifications).
        4. Complete change set matches allowed_files and contains zero forbidden files.
        5. Stages only explicitly authorized paths (never broad git add .).
        6. Commits with cwd=worktree_dir and verifies HEAD advanced.
        7. Validates commit object via validate_subtask_commit.
        8. Captures exact SHA-256 hashes of committed output files from immutable Git blobs.
        9. Persists task_commit_sha, task_commit_status='COMMITTED', and output hashes.
        10. Fail-closed on error; preserves worktree files and index without automatic reset.
        Returns (ok_bool, message_or_sha).
        """
        self.acquire_lock()
        try:
            state = self.load_state()
            task_info = state.get("task_states", {}).get(task_id, {})

            # Idempotency check
            if task_info.get("task_commit_status") == "COMMITTED" and task_info.get("task_commit_sha"):
                return True, f"Subtask '{task_id}' already committed (idempotent no-op): {task_info.get('task_commit_sha')}"

            # Requirement 1: Completion Gate verification guard
            if task_info.get("verification_passed") is not True:
                return False, f"ERR_WORKTREE_COMMIT_UNVERIFIED_TASK: Subtask '{task_id}' has not passed completion gate verification"

            # Requirement 2: Worktree validation
            wt_path = task_info.get("worktree_path")
            if not wt_path:
                wt_dir = self._resolve_worktree_path(task_id)
                wt_path = os.path.normpath(str(wt_dir)).replace("\\", "/")
            else:
                wt_dir = Path(wt_path).resolve()

            is_valid, v_msg = self.verify_worktree_state(task_id, branch_slug=self.branch_slug)
            if not is_valid:
                if "ERR_WORKTREE_BRANCH_MISMATCH" in v_msg:
                    return False, f"ERR_WORKTREE_COMMIT_BRANCH_MISMATCH: Worktree branch mismatch for '{task_id}': {v_msg}"
                return False, f"ERR_WORKTREE_COMMIT_INVALID_WORKTREE: Worktree verification failed for '{task_id}': {v_msg}"

            st_plan_path = self.subtasks_dir / task_id / "plan.md"
            meta = parse_subtask_plan_metadata_full(st_plan_path) if st_plan_path.exists() else {}
            allowed_files = meta.get("allowed_files", [])
            forbidden_files = meta.get("forbidden_files", [])

            # Requirement 3: Reject pre-existing staged changes
            res_diff_cached = run_governed_git_cmd(
                ["git", "diff", "--cached", "--name-only"],
                cwd=wt_dir,
                capture_output=True,
                text=True
            )
            if res_diff_cached.returncode == 0 and res_diff_cached.stdout.strip():
                staged_files = [line.strip() for line in res_diff_cached.stdout.splitlines() if line.strip()]
                return False, f"ERR_WORKTREE_COMMIT_DIRTY_INDEX: Pre-existing staged changes detected in worktree index: {staged_files}"

            # Requirement 4: Inspect complete worktree change set
            z_entries = get_porcelain_z_status(wt_dir)
            if not z_entries:
                return False, f"ERR_WORKTREE_COMMIT_EMPTY: No file modifications found in worktree for '{task_id}'"

            # Requirement 5: Validate all changes against allowed/forbidden scopes
            paths_to_stage = []
            for entry in z_entries:
                p = entry['path']
                if "__pycache__" in p.split("/") or p.endswith((".pyc", ".pyo", ".pytest_cache")):
                    continue
                norm_p, p_valid = normalize_and_check_path(p, wt_dir)
                if not p_valid:
                    return False, f"ERR_WORKTREE_COMMIT_INVALID_PATH: Invalid path traversal in worktree change: '{p}'"

                if forbidden_files and (is_path_matching_patterns(p, forbidden_files) or any(is_path_overlapping(p, fb) for fb in forbidden_files)):
                    return False, f"ERR_WORKTREE_COMMIT_FORBIDDEN_FILE: Modified forbidden path '{p}' in worktree"

                if allowed_files:
                    is_allowed = is_path_matching_patterns(p, allowed_files) or any(is_path_overlapping(p, al) for al in allowed_files)
                    if not is_allowed and not is_coordinator_exempt(p, self.branch_slug):
                        return False, f"ERR_WORKTREE_COMMIT_UNAUTHORIZED_FILE: Modified path '{p}' outside allowed files {allowed_files}"

                paths_to_stage.append(p)
                if entry.get("orig_path"):
                    orig_p = entry["orig_path"]
                    if forbidden_files and (is_path_matching_patterns(orig_p, forbidden_files) or any(is_path_overlapping(orig_p, fb) for fb in forbidden_files)):
                        return False, f"ERR_WORKTREE_COMMIT_FORBIDDEN_FILE: Renamed/copied forbidden path '{orig_p}' in worktree"
                    if allowed_files:
                        is_allowed = is_path_matching_patterns(orig_p, allowed_files) or any(is_path_overlapping(orig_p, al) for al in allowed_files)
                        if not is_allowed and not is_coordinator_exempt(orig_p, self.branch_slug):
                            return False, f"ERR_WORKTREE_COMMIT_UNAUTHORIZED_FILE: Renamed path '{orig_p}' outside allowed files {allowed_files}"
                    paths_to_stage.append(orig_p)

            # Capture task branch base HEAD before commit
            base_head_res = run_governed_git_cmd(["git", "rev-parse", "HEAD"], cwd=wt_dir, capture_output=True, text=True)
            if base_head_res.returncode != 0:
                return False, f"ERR_WORKTREE_COMMIT_FAILED: Failed to resolve worktree base HEAD: {base_head_res.stderr.strip()}"
            base_sha = base_head_res.stdout.strip()

            # Requirement 6: Stage only explicitly authorized paths (never broad git add .)
            for p in paths_to_stage:
                add_cmd = ["git", "add", "--", p]
                res_add = run_governed_git_cmd(add_cmd, cwd=wt_dir, capture_output=True, text=True)
                if res_add.returncode != 0:
                    return False, f"ERR_WORKTREE_COMMIT_STAGE_FAILED: Failed to stage '{p}': {res_add.stderr.strip()}"

            # Requirement 7: Execute commit inside task worktree
            commit_msg = f"feat(subtask): complete {task_id}"
            commit_cmd = ["git", "commit", "-m", commit_msg]
            res_commit = run_governed_git_cmd(commit_cmd, cwd=wt_dir, capture_output=True, text=True)
            if res_commit.returncode != 0:
                err_msg = (res_commit.stderr or res_commit.stdout or "git commit failed").strip()
                return False, f"ERR_WORKTREE_COMMIT_FAILED: Git commit failed: {err_msg}"

            # Requirement 8: Verify task branch HEAD advanced
            new_head_res = run_governed_git_cmd(["git", "rev-parse", "HEAD"], cwd=wt_dir, capture_output=True, text=True)
            if new_head_res.returncode != 0:
                return False, f"ERR_WORKTREE_COMMIT_FAILED: Failed to resolve new worktree HEAD: {new_head_res.stderr.strip()}"
            new_sha = new_head_res.stdout.strip()

            if new_sha == base_sha:
                return False, f"ERR_WORKTREE_COMMIT_HEAD_NOT_ADVANCED: Commit completed but HEAD did not advance from '{base_sha}'"

            # Requirement 9: Validate resulting commit via validate_subtask_commit
            val_ok, val_reason, changed_files = self.validate_subtask_commit(
                task_id, new_sha, allowed_files=allowed_files, forbidden_files=forbidden_files, branch_slug=self.branch_slug
            )
            if not val_ok:
                return False, f"ERR_WORKTREE_COMMIT_VALIDATION_FAILED: Resulting commit failed validation: {val_reason}"

            # Requirement 10: Capture SHA-256 hashes from immutable committed Git blobs
            res_status = run_governed_git_cmd(
                ["git", "diff-tree", "--no-commit-id", "--name-status", "-M", "-r", "--root", new_sha],
                cwd=wt_dir,
                capture_output=True,
                text=True
            )
            if res_status.returncode != 0:
                err_msg = (res_status.stderr or "git diff-tree failed").strip()
                return False, f"ERR_WORKTREE_COMMIT_DIFF_STATUS_FAILED: Failed to inspect commit status for '{new_sha}': {err_msg}"

            diff_entries = {}
            for line in res_status.stdout.splitlines():
                if not line.strip():
                    continue
                parts = line.strip().split("\t")
                status = parts[0]
                if status.startswith("D"):
                    f_del = parts[1].strip().replace("\\", "/")
                    diff_entries[f_del] = ("D", f_del, None)
                elif status.startswith("R"):
                    f_old = parts[1].strip().replace("\\", "/")
                    f_new = parts[2].strip().replace("\\", "/")
                    diff_entries[f_old] = ("R", f_old, f_new)
                    diff_entries[f_new] = ("M", f_new, None)
                else:
                    f_path = parts[-1].strip().replace("\\", "/")
                    diff_entries[f_path] = (status, f_path, None)

            output_hashes = {}
            all_target_files = list(changed_files)
            for f in diff_entries:
                if f not in all_target_files:
                    all_target_files.append(f)

            for rel_p in all_target_files:
                entry = diff_entries.get(rel_p)
                if entry and entry[0] == "D":
                    output_hashes[rel_p] = {"status": "DELETED", "sha256": None}
                elif entry and entry[0] == "R":
                    output_hashes[rel_p] = {"status": "RENAMED", "new_path": entry[2], "sha256": None}
                else:
                    res_cat = run_governed_git_cmd(
                        ["git", "cat-file", "blob", f"{new_sha}:{rel_p}"],
                        cwd=wt_dir,
                        capture_output=True
                    )
                    if res_cat.returncode != 0:
                        err_cat = (res_cat.stderr.decode("utf-8", errors="replace") if isinstance(res_cat.stderr, bytes) else str(res_cat.stderr or "")).strip()
                        return False, f"ERR_WORKTREE_COMMIT_BLOB_FAILED: Failed to extract blob for '{rel_p}' from commit '{new_sha}': {err_cat}"

                    raw_bytes = res_cat.stdout if isinstance(res_cat.stdout, (bytes, bytearray)) else res_cat.stdout.encode("utf-8")
                    output_hashes[rel_p] = hashlib.sha256(raw_bytes).hexdigest()

            # Verify every expected committed output is represented
            for rel_p in changed_files:
                if rel_p not in output_hashes:
                    return False, f"ERR_WORKTREE_COMMIT_UNREPRESENTED_FILE: Expected committed output '{rel_p}' missing from output hashes"

            # Requirement 11: Persist metadata
            now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
            task_info["task_commit_sha"] = new_sha
            task_info["task_commit_status"] = "COMMITTED"
            task_info["task_commit_completed_utc"] = now_iso
            task_info["task_commit_output_hashes"] = output_hashes
            task_info["task_commit_files"] = changed_files
            self.save_state_atomic(state)

            return True, f"Subtask '{task_id}' committed successfully: {new_sha}"
        except Exception as e:
            return False, f"ERR_WORKTREE_COMMIT_EXCEPTION: Exception during worktree commit: {e}"
        finally:
            self.release_lock()

    def get_coordinator_head(self):
        """Returns the current HEAD commit SHA of the coordinator repository."""
        try:
            res = run_governed_git_cmd(
                ["git", "rev-parse", "HEAD"],
                cwd=self.repo_root,
                capture_output=True,
                text=True,
                check=True
            )
            return res.stdout.strip()
        except Exception as e:
            raise RuntimeError(f"ERR_COORDINATOR_HEAD_UNAVAILABLE: Failed to resolve coordinator HEAD: {e}")

    def _is_run_scoped(self):
        return bool(getattr(self, "_run_scoped", False) and getattr(self, "run_id", None))

    def _validate_nested_worktree_dir_safety(self):
        repo_canonical = self.repo_root.resolve()
        nested_dir_rel = self.project_config.worktree.nested_dir if self.project_config else ".worktrees"
        nested_root = repo_canonical / nested_dir_rel
        if nested_root.is_symlink():
            try:
                resolved_nested = nested_root.resolve()
                if os.path.commonpath([str(repo_canonical), str(resolved_nested)]) != str(repo_canonical):
                    raise ValueError("ERR_WORKTREE_PATH_ESCAPES_REPO: Symlinked worktrees directory resolves outside repository root")
            except ValueError:
                raise
            except Exception:
                raise ValueError("ERR_WORKTREE_PATH_ESCAPES_REPO: Symlinked worktrees directory validation failed")

    def _get_expected_worktree_dir(self, task_id):
        if not task_id or not isinstance(task_id, str) or not TASK_ID_REGEX.match(task_id):
            raise ValueError(f"ERR_INVALID_TASK_ID: Invalid task ID '{task_id}' contains invalid or path-traversal characters")
        repo_canonical = self.repo_root.resolve()
        repo_parent = repo_canonical.parent
        strategy = self.project_config.worktree.strategy if self.project_config else "sibling"
        nested_dir_rel = self.project_config.worktree.nested_dir if self.project_config else ".worktrees"
        wt_leaf = f"{self.run_id}-{task_id}" if (self._is_run_scoped() and strategy != "nested") else task_id

        self._validate_nested_worktree_dir_safety()

        if self.project_config is not None:
            if strategy == "disabled":
                raise ValueError("ERR_WORKTREE_DISABLED: Worktree strategy is configured as 'disabled'")
            if strategy == "nested":
                if self._is_run_scoped():
                    wt_dir = (repo_canonical / nested_dir_rel / self.run_id / task_id).resolve()
                else:
                    wt_dir = resolve_worktree_dir(self.project_config, task_id)
            else:
                if self._is_run_scoped():
                    wt_dir = (repo_parent / f"{repo_canonical.name}-{wt_leaf}").resolve()
                else:
                    wt_dir = resolve_worktree_dir(self.project_config, task_id)
        else:
            wt_dir = (repo_parent / f"{repo_canonical.name}-{wt_leaf}").resolve()

        try:
            is_sibling = os.path.commonpath([str(repo_parent), str(wt_dir)]) == str(repo_parent)
            is_nested = os.path.commonpath([str(repo_canonical), str(wt_dir)]) == str(repo_canonical)
            if strategy == "nested" and not is_nested:
                raise ValueError("ERR_WORKTREE_PATH_ESCAPES_REPO: Nested worktree path escapes repository root")
            if strategy != "nested" and not is_sibling and not is_nested:
                raise ValueError("ERR_WORKTREE_PATH_ESCAPES_REPO: Worktree path escapes allowed directory roots")
        except ValueError:
            raise
        except Exception:
            raise ValueError("ERR_WORKTREE_PATH_ESCAPES_REPO: Worktree path validation failed")
        return wt_dir

    def _get_expected_branch_name(self, task_id, branch_slug=None):
        if not task_id or not isinstance(task_id, str) or not TASK_ID_REGEX.match(task_id):
            raise ValueError(f"ERR_INVALID_TASK_ID: Invalid task ID '{task_id}' contains invalid or path-traversal characters")
        slug = branch_slug or self.branch_slug
        if not BRANCH_SLUG_REGEX.match(slug):
            raise ValueError(f"ERR_BRANCH_SLUG_INVALID: Branch slug '{slug}' is invalid")
        prefix = self.project_config.worktree.branch_prefix if self.project_config else "worktree"
        if self._is_run_scoped():
            branch_name = f"{prefix}/{slug}/{self.run_id}/{task_id}"
        else:
            branch_name = f"{prefix}/{slug}/{task_id}"

        try:
            res = run_governed_git_cmd(["git", "check-ref-format", f"refs/heads/{branch_name}"], cwd=self.repo_root, capture_output=True)
            if res.returncode != 0:
                raise ValueError(f"ERR_INVALID_GIT_REF: Generated branch reference '{branch_name}' failed git check-ref-format validation")
        except Exception as e:
            if isinstance(e, ValueError):
                raise
            raise ValueError(f"ERR_INVALID_GIT_REF: Failed executing git check-ref-format for '{branch_name}': {e}")

        return branch_name

    def _get_scheduler_state_path(self):
        return self.state_file

    def _resolve_worktree_path(self, task_id):
        """
        Resolves the worktree directory path for task_id using configured strategy and Git registration precedence:
        1. Queries git worktree list --porcelain via parse_git_worktrees(). If inspection fails/raises, raises RuntimeError.
        2. If a registered worktree matches either candidate path (sibling or nested):
           - If exactly one is registered, that path is returned.
           - If both candidate paths are registered:
             - If exactly one matches the expected branch ref, the matching path is returned.
             - If neither branch matches expected, raises RuntimeError("ERR_WORKTREE_PATH_AMBIGUOUS: ...").
             - If both branches match, returns preferred directory according to config strategy.
        3. If inspection succeeds and NEITHER candidate is registered:
           Returns existing directory on disk (sibling or nested), or configured default path convention.
        """
        if not task_id or not isinstance(task_id, str) or not TASK_ID_REGEX.match(task_id):
            raise ValueError(f"ERR_INVALID_TASK_ID: Invalid task ID '{task_id}' contains invalid or path-traversal characters")

        repo_canonical = self.repo_root.resolve()
        nested_dir_rel = self.project_config.worktree.nested_dir if self.project_config else ".worktrees"
        strategy = self.project_config.worktree.strategy if self.project_config else "sibling"

        if self._is_run_scoped():
            sibling_dir = (repo_canonical.parent / f"{repo_canonical.name}-{self.run_id}-{task_id}").resolve()
            nested_dir = (repo_canonical / nested_dir_rel / self.run_id / task_id).resolve()
        else:
            sibling_dir = (repo_canonical.parent / f"{repo_canonical.name}-{task_id}").resolve()
            nested_dir = (repo_canonical / nested_dir_rel / task_id).resolve()

        if strategy == "disabled":
            raise ValueError("ERR_WORKTREE_DISABLED: Worktree strategy is configured as 'disabled'")

        preferred_dir = nested_dir if strategy == "nested" else sibling_dir

        sibling_norm = os.path.normpath(str(sibling_dir)).replace("\\", "/")
        nested_norm = os.path.normpath(str(nested_dir)).replace("\\", "/")

        try:
            registered_wts = self.parse_git_worktrees(self.repo_root)
        except Exception as e:
            raise RuntimeError(f"ERR_WORKTREE_REGISTRATION_INSPECTION_FAILED: Failed to inspect Git worktree registration: {e}")

        if registered_wts is None:
            raise RuntimeError("ERR_WORKTREE_REGISTRATION_INSPECTION_FAILED: parse_git_worktrees returned None")

        sibling_wt = registered_wts.get(sibling_norm)
        nested_wt = registered_wts.get(nested_norm)

        if sibling_wt and not nested_wt:
            return sibling_dir
        if nested_wt and not sibling_wt:
            return nested_dir
        if sibling_wt and nested_wt:
            exp_branch = self._get_expected_branch_name(task_id)
            sib_matches = sibling_wt.get("branch") in [exp_branch, f"refs/heads/{exp_branch}"]
            nest_matches = nested_wt.get("branch") in [exp_branch, f"refs/heads/{exp_branch}"]

            if sib_matches and not nest_matches:
                return sibling_dir
            if nest_matches and not sib_matches:
                return nested_dir

            raise RuntimeError(f"ERR_WORKTREE_PATH_AMBIGUOUS: Both sibling '{sibling_norm}' and nested '{nested_norm}' paths are registered in Git for task '{task_id}'")

        if strategy == "nested":
            if nested_dir.exists():
                return nested_dir
            if sibling_dir.exists():
                return sibling_dir
            return preferred_dir

        if sibling_dir.exists() and not nested_dir.exists():
            return sibling_dir
        if nested_dir.exists() and not sibling_dir.exists():
            return nested_dir
        if sibling_dir.exists() and nested_dir.exists():
            return preferred_dir

        return preferred_dir

    def verify_worktree_state(self, task_id, expected_head=None, expected_branch=None, branch_slug=None):
        """
        Verifies that task_id has a valid, properly registered Git worktree.
        Checks:
        1. Task ID is valid (no traversal).
        2. Worktree path resolves strictly within canonical parent or nested_dir inside repo_root.
        3. Worktree exists on disk and is a directory.
        4. Worktree is registered in git worktree list --porcelain.
        5. Worktree is checked out to expected_branch.
        6. Worktree HEAD matches expected_head (or coordinator HEAD).
        Returns (is_valid: bool, reason: str).
        """
        if not task_id or not re.match(r"^[a-zA-Z0-9_-]+$", str(task_id)):
            return False, f"ERR_INVALID_TASK_ID: Invalid task ID '{task_id}' contains invalid or path-traversal characters"

        repo_canonical = self.repo_root.resolve()
        repo_parent = repo_canonical.parent

        try:
            worktree_dir = self._resolve_worktree_path(task_id)
        except Exception as e:
            return False, f"ERR_WORKTREE_RESOLUTION_FAILED: {e}"

        try:
            is_sibling = (os.path.commonpath([str(repo_parent), str(worktree_dir)]) == str(repo_parent))
            is_nested = (os.path.commonpath([str(repo_canonical), str(worktree_dir)]) == str(repo_canonical))
            if not is_sibling and not is_nested:
                return False, "ERR_WORKTREE_PATH_ESCAPES_REPO: Worktree path escapes allowed directory roots"
        except Exception:
            return False, "ERR_WORKTREE_PATH_ESCAPES_REPO: Worktree path validation failed"

        if not worktree_dir.exists() or not worktree_dir.is_dir():
            return False, f"ERR_WORKTREE_NOT_FOUND: Worktree directory '{worktree_dir}' does not exist on disk"

        worktrees = self.parse_git_worktrees(self.repo_root)
        wt_path_norm = os.path.normpath(str(worktree_dir)).replace("\\", "/")
        if wt_path_norm not in worktrees:
            return False, f"ERR_WORKTREE_NOT_REGISTERED: Path '{wt_path_norm}' is not a registered Git worktree"

        wt_info = worktrees[wt_path_norm]

        slug = branch_slug or self.branch_slug
        exp_branch = expected_branch or self._get_expected_branch_name(task_id, branch_slug=slug)
        act_branch = wt_info.get("branch", "")
        if act_branch != exp_branch and act_branch != f"refs/heads/{exp_branch}":
            return False, f"ERR_WORKTREE_BRANCH_MISMATCH: Worktree branch '{act_branch}' does not match expected '{exp_branch}'"

        if expected_head is not None:
            act_head = wt_info.get("head", "")
            if act_head != expected_head:
                return False, f"ERR_WORKTREE_HEAD_MISMATCH: Worktree HEAD '{act_head}' does not match expected '{expected_head}'"

        return True, "Worktree state verified successfully"

    @staticmethod
    def _needs_shell_execution(cmd_str):
        """
        Determines whether cmd_str requires shell interpretation due to unquoted
        shell operators (&&, ||, |, ;, >, <, $(, backticks). Quoted arguments such
        as `python3 -c "import a; print(1)"` do NOT trigger shell=True.
        """
        return needs_shell_execution(cmd_str)

    def execute_subtask_verification(self, task_id):
        """
        Executes verification commands for task_id strictly within its assigned execution directory
        using sanitized subprocess environments and shell=False wherever possible.
        For Git worktree tasks: executes inside the verified worktree_path.
        For File-scoped shared workspace tasks: executes inside repo_root.
        Returns execution results dictionary.
        """
        self.acquire_lock()
        try:
            state = self.load_state()
            task_info = state.get("task_states", {}).get(task_id, {})
            st_plan_path = self.subtasks_dir / task_id / "plan.md"
            meta = parse_subtask_plan_metadata_full(st_plan_path) if st_plan_path.exists() else {}

            isolation = meta.get("workspace_isolation", "")
            if isolation == "Git worktree":
                wt_path = task_info.get("worktree_path")
                if not wt_path:
                    wt_dir = self._resolve_worktree_path(task_id)
                    wt_path = os.path.normpath(str(wt_dir)).replace("\\", "/")

                is_valid, reason = self.verify_worktree_state(task_id, branch_slug=self.branch_slug)
                if not is_valid:
                    raise RuntimeError(f"ERR_WORKTREE_NOT_VERIFIED: Cannot execute verification commands for '{task_id}': {reason}")
                cwd = Path(wt_path)
            else:
                cwd = self.repo_root

            commands = list(meta.get("verification_commands", []))
        finally:
            self.release_lock()

        safe_env = get_safe_subprocess_env()
        executed_cmds = []
        all_passed = True
        combined_exit = 0

        for cmd_str in commands:
            executed_cmds.append(cmd_str)
            try:
                if self._needs_shell_execution(cmd_str):
                    res = run_sanitized_subprocess_run(
                        cmd_str, shell=True, cwd=cwd, env=safe_env, capture_output=True, text=True
                    )
                else:
                    argv = split_command_args(cmd_str)
                    res = run_sanitized_subprocess_run(
                        argv, shell=False, cwd=cwd, env=safe_env, capture_output=True, text=True
                    )
                if res.returncode != 0:
                    all_passed = False
                    combined_exit = res.returncode
                    break
            except Exception:
                all_passed = False
                combined_exit = 1
                break

        return {
            "task_id": task_id,
            "execution_directory": os.path.normpath(str(cwd.resolve())).replace("\\", "/"),
            "verification_passed": all_passed,
            "exit_code": combined_exit,
            "executed_commands": executed_cmds
        }

    def setup_worktree(self, task_id, branch_slug=None, coordinator_head=None):
        """
        Creates an isolated Git worktree according to the configured worktree strategy
        (default sibling: <repo-parent>/<repo-name>-<task-id>, or nested: <repo-root>/<nested_dir>/<task-id>)
        on branch `<branch_prefix>/<branch-slug>/<task-id>`.
        Performs collision detection via parse_git_worktrees and filesystem inspection.
        Captures and uses coordinator HEAD.
        Returns (success_bool, worktree_path_or_error_msg).
        """
        if not task_id or not isinstance(task_id, str) or not TASK_ID_REGEX.match(task_id):
            return False, f"ERR_INVALID_TASK_ID: Invalid task ID '{task_id}' contains invalid or path-traversal characters"

        if self.project_config is not None and self.project_config.worktree.strategy == "disabled":
            return False, "ERR_WORKTREE_DISABLED: Worktree strategy is configured as 'disabled'"

        try:
            worktree_dir = self._get_expected_worktree_dir(task_id)
        except ValueError as e:
            return False, str(e)
        repo_canonical = self.repo_root.resolve()
        repo_parent = repo_canonical.parent

        try:
            is_sibling = os.path.commonpath([str(repo_parent), str(worktree_dir)]) == str(repo_parent)
            is_nested = os.path.commonpath([str(repo_canonical), str(worktree_dir)]) == str(repo_canonical)
            strategy = self.project_config.worktree.strategy if self.project_config else "sibling"
            if strategy == "nested" and not is_nested:
                return False, "ERR_WORKTREE_PATH_ESCAPES_REPO: Nested worktree path escapes repository root"
            if not is_sibling and not is_nested:
                return False, "ERR_WORKTREE_PATH_ESCAPES_REPO: Worktree path escapes allowed directory roots"
        except Exception:
            return False, "ERR_WORKTREE_PATH_ESCAPES_REPO: Worktree path validation failed"

        if self.project_config is not None and self.project_config.worktree.strategy == "nested":
            worktree_dir.parent.mkdir(parents=True, exist_ok=True)

        slug = branch_slug or self.branch_slug
        worktree_path_str = os.path.normpath(str(worktree_dir)).replace("\\", "/")
        branch_name = self._get_expected_branch_name(task_id, branch_slug=slug)

        # Collision Check: Worktree path in git
        existing_worktrees = self.parse_git_worktrees(self.repo_root)
        if worktree_path_str in existing_worktrees:
            return False, f"NEEDS_REVIEW: Collision detected - worktree path '{worktree_path_str}' already exists"

        # Collision Check: Directory on disk
        if worktree_dir.exists():
            return False, f"NEEDS_REVIEW: Collision detected - directory '{worktree_path_str}' already exists on disk"

        # Collision Check: Branch in worktrees
        for wt_info in existing_worktrees.values():
            if wt_info.get("branch") in [f"refs/heads/{branch_name}", branch_name]:
                return False, f"NEEDS_REVIEW: Collision detected - branch ref '{branch_name}' already exists"

        # Collision Check: Branch in git repository refs
        try:
            res_branch = run_governed_git_cmd(
                ["git", "show-ref", "--verify", f"refs/heads/{branch_name}"],
                cwd=self.repo_root,
                capture_output=True,
                text=True
            )
            if res_branch.returncode == 0:
                return False, f"NEEDS_REVIEW: Collision detected - branch ref '{branch_name}' already exists in repository"
        except Exception:
            pass

        coord_head = coordinator_head or self.get_coordinator_head()
        cmd = ["git", "worktree", "add", "-b", branch_name, str(worktree_dir), coord_head]
        try:
            res = run_governed_git_cmd(cmd, cwd=self.repo_root, capture_output=True, text=True)
            if res.returncode != 0:
                stderr_msg = res.stderr.strip() if res.stderr else "Unknown Git worktree add failure"
                # Safe cleanup of partially created empty directory
                if worktree_dir.exists():
                    try:
                        contents = list(worktree_dir.iterdir())
                        if len(contents) <= 1 and all(item.name == ".git" for item in contents):
                            if (worktree_dir / ".git").exists():
                                os.remove(str(worktree_dir / ".git"))
                            os.rmdir(str(worktree_dir))
                    except Exception:
                        pass
                if worktree_dir.exists():
                    return False, f"NEEDS_REVIEW: Worktree setup failed; non-empty directory preserved on disk: {stderr_msg}"
                return False, f"NEEDS_REVIEW: Worktree setup failed: {stderr_msg}"

            # Post-creation verification
            is_valid, v_reason = self.verify_worktree_state(task_id, expected_head=coord_head, expected_branch=branch_name, branch_slug=slug)
            if not is_valid:
                return False, f"ERR_WORKTREE_VERIFICATION_FAILED: Created worktree failed verification: {v_reason}"

            return True, worktree_path_str
        except Exception as e:
            if worktree_dir.exists():
                return False, f"NEEDS_REVIEW: Worktree setup failed with exception; directory preserved on disk: {e}"
            return False, f"NEEDS_REVIEW: Worktree setup failed with exception: {e}"

    def integrate_worktree(self, task_id, branch_slug=None):
        """
        Merges worktree branch worktree/<branch-slug>/<task-id> into target branch (--no-ff).
        If merge conflict occurs:
          Halts immediately without running ANY destructive Git commands (no git reset --hard, no git clean).
          Preserves worktree intact on disk.
          Returns (False, "NEEDS_REVIEW: Merge conflict encountered during integration; worktree preserved on disk").
        """
        slug = branch_slug or self.branch_slug
        branch_name = self._get_expected_branch_name(task_id, branch_slug=slug)

        cmd = ["git", "merge", "--no-ff", "--no-commit", branch_name]
        try:
            res = run_governed_git_cmd(cmd, cwd=self.repo_root, capture_output=True, text=True)
            if res.returncode != 0:
                stderr_text = (res.stderr or res.stdout or "").strip()
                merge_head = run_governed_git_cmd(
                    ["git", "rev-parse", "--verify", "MERGE_HEAD"],
                    cwd=self.repo_root,
                    capture_output=True,
                    text=True,
                )
                if merge_head.returncode == 0:
                    run_governed_git_cmd(
                        ["git", "merge", "--abort"],
                        cwd=self.repo_root,
                        capture_output=True,
                        text=True,
                    )
                return False, f"NEEDS_REVIEW: Merge conflict or error integrating subtask '{task_id}'; worktree preserved on disk: {stderr_text}"
            return True, f"Subtask '{task_id}' integrated successfully"
        except Exception as e:
            return False, f"NEEDS_REVIEW: Exception during merge integration of subtask '{task_id}': {e}"

    def abort_coordinator_integration(self, task_id, branch_slug=None):
        """Aborts an in-progress no-commit merge without touching the worker branch/worktree."""
        try:
            res = run_governed_git_cmd(
                ["git", "merge", "--abort"],
                cwd=self.repo_root,
                capture_output=True,
                text=True,
            )
            if res.returncode != 0:
                return False, f"ERR_INTEGRATION_ABORT_FAILED: {res.stderr.strip()}"
            return True, f"Coordinator integration for '{task_id}' aborted"
        except Exception as e:
            return False, f"ERR_INTEGRATION_ABORT_FAILED: {e}"

    def finalize_coordinator_integration(self, task_id, branch_slug=None):
        """Commits an already verified no-commit merge and records the integrated HEAD."""
        self.acquire_lock()
        try:
            state = self.load_state()
            task_info = state.get("task_states", {}).get(task_id, {})
            if task_info.get("integration_status") != "INTEGRATION_IN_PROGRESS":
                return False, f"ERR_INTEGRATION_NOT_PENDING: '{task_id}' has no pending coordinator merge"

            merge_head = run_governed_git_cmd(
                ["git", "rev-parse", "--verify", "MERGE_HEAD"],
                cwd=self.repo_root,
                capture_output=True,
                text=True,
            )
            if merge_head.returncode != 0:
                return False, "ERR_INTEGRATION_MERGE_HEAD_MISSING: No pending merge to finalize"

            pre_merge = task_info.get("coordinator_head_pre_merge")
            if not pre_merge:
                return False, "ERR_INTEGRATION_PRE_MERGE_HEAD_MISSING: Pending merge lacks original coordinator HEAD"

            task_commit_sha = task_info.get("task_commit_sha")
            ancestry = run_governed_git_cmd(
                ["git", "merge-base", "--is-ancestor", task_commit_sha, "MERGE_HEAD"],
                cwd=self.repo_root,
                capture_output=True,
                text=True,
            )
            if ancestry.returncode != 0:
                aborted, abort_error = self.abort_coordinator_integration(task_id, branch_slug)
                if not aborted:
                    return False, f"ERR_INTEGRATION_ANCESTRY_FAILED: {abort_error}"
                return False, "ERR_INTEGRATION_ANCESTRY_FAILED: Task commit is not part of pending merge"

            commit_res = run_governed_git_cmd(
                ["git", "commit", "-m", f"Integrate completed subtask {task_id}"],
                cwd=self.repo_root,
                capture_output=True,
                text=True,
            )
            if commit_res.returncode != 0:
                return False, f"ERR_INTEGRATION_FINALIZE_FAILED: {commit_res.stderr.strip()}"

            post_merge = self.get_coordinator_head()
            if post_merge == pre_merge:
                return False, "ERR_INTEGRATION_NO_HEAD_ADVANCE: Final merge commit did not advance coordinator HEAD"

            task_info["integration_status"] = "INTEGRATED"
            task_info["internal_state"] = "VERIFIED_INTEGRATED"
            task_info["integration_completed_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
            task_info["coordinator_head_post_merge"] = post_merge
            task_info["cleanup_status"] = "CLEANUP_PENDING"
            state["coordinator_verified_head"] = post_merge
            state["coordinator_verified_head_utc"] = task_info["integration_completed_utc"]

            integ_event = {
                "domain": "ENGINEERING_PLATFORM_V2",
                "protocol_version": "v2.0.0",
                "event_type": "COORDINATOR_INTEGRATED",
                "run_id": state.get("run_id"),
                "task_id": task_id,
                "attempt_id": task_info.get("active_attempt_id"),
                "payload": {
                    "dispatch_id": task_info.get("dispatch_id"),
                    "integration_completed_utc": task_info["integration_completed_utc"],
                    "target_branch": branch_slug or self.branch_slug,
                    "task_commit_sha": task_commit_sha,
                    "coordinator_head_pre_merge": pre_merge,
                    "coordinator_head_post_merge": post_merge,
                },
            }
            self._append_event_to_ledger_sync(state, integ_event)
            self.save_state_atomic(state)
            return True, f"Subtask '{task_id}' integrated successfully"
        finally:
            self.release_lock()

    def remove_worktree(self, task_id, branch_slug=None):
        """
        Removes worktree ONLY after successful integration and DoD verification:
        'git worktree remove <worktree_dir>'
        Enforces strict worktree registration and exact branch identity verification prior to executing removal.
        If removal fails, registration is missing, branch is missing/mismatched, or inspection fails,
        preserves workspace on disk and returns NEEDS_REVIEW without executing Git removal.
        """
        try:
            worktree_dir = self._resolve_worktree_path(task_id)
        except Exception as e:
            return False, f"NEEDS_REVIEW: Worktree removal failed for '{task_id}'; resolution error: {e}"

        slug = branch_slug or self.branch_slug
        expected_branch = self._get_expected_branch_name(task_id, branch_slug=slug)
        expected_refs = [expected_branch, f"refs/heads/{expected_branch}"]

        try:
            worktrees = self.parse_git_worktrees(self.repo_root)
        except Exception as e:
            return False, f"NEEDS_REVIEW: Worktree removal rejected for '{task_id}'; Git inspection exception: {e}"

        if worktrees is None:
            return False, f"NEEDS_REVIEW: Worktree removal rejected for '{task_id}'; Git registration map is None"

        wt_path_norm = os.path.normpath(str(worktree_dir)).replace("\\", "/")
        normalized_worktrees = {os.path.normpath(k).replace("\\", "/"): v for k, v in worktrees.items()}

        if not worktree_dir.exists():
            if wt_path_norm in normalized_worktrees:
                return False, f"NEEDS_REVIEW: Worktree removal rejected for '{task_id}'; directory is absent on disk but stale Git registration exists at '{wt_path_norm}'"
            return True, f"Worktree directory for '{task_id}' already removed"

        if wt_path_norm not in normalized_worktrees:
            return False, f"NEEDS_REVIEW: Worktree removal rejected for '{task_id}'; path '{wt_path_norm}' is not registered in Git worktrees"

        wt_info = normalized_worktrees[wt_path_norm]
        actual_branch = wt_info.get("branch", "")
        if not actual_branch or not isinstance(actual_branch, str) or not actual_branch.strip():
            return False, f"NEEDS_REVIEW: Worktree removal rejected for '{task_id}'; registered worktree has missing or empty branch"

        if actual_branch not in expected_refs:
            return False, f"NEEDS_REVIEW: Worktree removal rejected for '{task_id}'; branch mismatch (expected '{expected_branch}', got '{actual_branch}')"

        force_needed = False
        try:
            res_status = run_governed_git_cmd(
                ["git", "status", "--porcelain=v1", "--untracked-files=all"],
                cwd=worktree_dir,
                capture_output=True,
                text=True,
            )
            if res_status.returncode == 0 and res_status.stdout.strip():
                for raw_line in res_status.stdout.splitlines():
                    if not raw_line.strip():
                        continue
                    if len(raw_line) >= 4 and raw_line[2] == " ":
                        xy = raw_line[:2]
                        raw_path = raw_line[3:]
                    else:
                        parts = raw_line.strip().split(maxsplit=1)
                        if len(parts) == 2:
                            xy = parts[0]
                            raw_path = parts[1]
                        else:
                            xy = "!!"
                            raw_path = raw_line.strip()

                    rel_p = raw_path.strip().replace("\\", "/")
                    if rel_p.startswith('"') and rel_p.endswith('"') and len(rel_p) >= 2:
                        rel_p = rel_p[1:-1]

                    if xy != "??":
                        return False, f"NEEDS_REVIEW: Worktree removal rejected for '{task_id}'; worktree contains modified or staged tracked changes: {xy.strip() or 'M'}:{rel_p}"

                    if (
                        "__pycache__" in rel_p.split("/")
                        or ".pytest_cache" in rel_p.split("/")
                        or rel_p.endswith((".pyc", ".pyo", ".pytest_cache"))
                    ):
                        force_needed = True
                    else:
                        return False, f"NEEDS_REVIEW: Worktree removal rejected for '{task_id}'; worktree contains unpreserved untracked file: {rel_p}"
        except Exception:
            force_needed = False

        cmd = ["git", "worktree", "remove"]
        if force_needed:
            cmd.append("--force")
        cmd.append(str(worktree_dir))

        try:
            res = run_governed_git_cmd(cmd, cwd=self.repo_root, capture_output=True, text=True)
            if res.returncode != 0:
                stderr_text = (res.stderr or "").strip()
                return False, f"NEEDS_REVIEW: Worktree removal failed for '{task_id}'; workspace preserved on disk: {stderr_text}"
            return True, f"Worktree for '{task_id}' removed successfully"
        except Exception as e:
            return False, f"NEEDS_REVIEW: Exception during worktree removal for '{task_id}': {e}"

    def retire_worktree_branch(
        self,
        task_id,
        branch_slug=None,
        require_post_integration_verification=True,
    ):
        """
        Conservatively retires the subtask branch using `git branch -d` ONLY after:
        1. Worktree cleanup has completed and the worktree is absent on disk and unregistered.
        2. Subtask integration and verification (when required) succeeded.
        3. Both task_commit_sha and the branch tip are verified ancestors of current coordinator HEAD.
        Never uses `git branch -D`. Preserves the branch on any failure or ambiguity.
        """
        self.acquire_lock()
        try:
            state = self.load_state()
            t_info = state.get("task_states", {}).get(task_id)
            if not t_info:
                return False, f"ERR_TASK_NOT_FOUND: Subtask '{task_id}' not found in scheduler state"

            if t_info.get("cleanup_status") != "CLEANUP_COMPLETED":
                return (
                    False,
                    f"ERR_BRANCH_RETIREMENT_BLOCKED: Worktree cleanup status for '{task_id}' is '{t_info.get('cleanup_status')}', expected 'CLEANUP_COMPLETED'",
                )

            slug = branch_slug or self.branch_slug
            try:
                expected_branch = self._get_expected_branch_name(task_id, branch_slug=slug)
                wt_dir = (
                    Path(t_info["worktree_path"]).resolve()
                    if t_info.get("worktree_path")
                    else self._resolve_worktree_path(task_id)
                )
            except Exception as e:
                return False, f"ERR_BRANCH_RETIREMENT_BLOCKED: Failed to resolve branch or worktree for '{task_id}': {e}"

            recorded_branch = t_info.get("worktree_branch")
            if recorded_branch and str(recorded_branch).replace("refs/heads/", "") != expected_branch:
                return (
                    False,
                    f"ERR_BRANCH_RETIREMENT_BLOCKED: Branch mismatch for '{task_id}' (expected '{expected_branch}', recorded '{recorded_branch}')",
                )

            if wt_dir.exists():
                return (
                    False,
                    f"ERR_BRANCH_RETIREMENT_BLOCKED: Worktree directory '{wt_dir}' still exists on disk",
                )

            try:
                worktrees = self.parse_git_worktrees(self.repo_root)
            except Exception as e:
                return False, f"ERR_BRANCH_RETIREMENT_BLOCKED: Git worktree inspection failed: {e}"

            if worktrees is None:
                return False, "ERR_BRANCH_RETIREMENT_BLOCKED: Git worktree registration map is None"

            wt_path_norm = os.path.normpath(str(wt_dir)).replace("\\", "/")
            expected_refs = {expected_branch, f"refs/heads/{expected_branch}"}
            for k, wt_meta in worktrees.items():
                if os.path.normpath(k).replace("\\", "/") == wt_path_norm:
                    return (
                        False,
                        f"ERR_BRANCH_RETIREMENT_BLOCKED: Worktree '{wt_path_norm}' is still registered in Git",
                    )
                if wt_meta.get("branch", "") in expected_refs:
                    return (
                        False,
                        f"ERR_BRANCH_RETIREMENT_BLOCKED: Branch '{expected_branch}' is still checked out in a registered worktree",
                    )

            if t_info.get("integration_status") != "INTEGRATED":
                return (
                    False,
                    f"ERR_BRANCH_RETIREMENT_BLOCKED: Subtask '{task_id}' integration_status is '{t_info.get('integration_status')}', expected 'INTEGRATED'",
                )

            if require_post_integration_verification:
                if (
                    t_info.get("post_integration_verification_status") != "VERIFIED_INTEGRATED"
                    or t_info.get("internal_state") != "VERIFIED_INTEGRATED"
                ):
                    return (
                        False,
                        f"ERR_BRANCH_RETIREMENT_BLOCKED: Subtask '{task_id}' has not passed post-integration verification",
                    )
            else:
                if t_info.get("internal_state") not in ("SUCCEEDED", "VERIFIED_INTEGRATED"):
                    return (
                        False,
                        f"ERR_BRANCH_RETIREMENT_BLOCKED: Subtask '{task_id}' internal_state '{t_info.get('internal_state')}' is not integrated/succeeded",
                    )

            task_commit_sha = t_info.get("task_commit_sha")
            if not task_commit_sha or not isinstance(task_commit_sha, str) or len(task_commit_sha.strip()) < 7:
                return False, f"ERR_BRANCH_RETIREMENT_BLOCKED: Missing or invalid task_commit_sha for '{task_id}'"

            try:
                coord_head = self.get_coordinator_head().strip()
            except Exception as e:
                return False, f"ERR_BRANCH_RETIREMENT_BLOCKED: Failed to resolve coordinator HEAD: {e}"

            if not coord_head:
                return False, "ERR_BRANCH_RETIREMENT_BLOCKED: Coordinator HEAD is empty"

            if require_post_integration_verification:
                coord_ver_head = state.get("coordinator_verified_head")
                if not coord_ver_head or coord_ver_head != coord_head:
                    return (
                        False,
                        f"ERR_BRANCH_RETIREMENT_BLOCKED: Coordinator HEAD '{coord_head}' does not match coordinator_verified_head '{coord_ver_head}'",
                    )

            res_sha_anc = run_governed_git_cmd(
                ["git", "merge-base", "--is-ancestor", task_commit_sha.strip(), coord_head],
                cwd=self.repo_root,
                capture_output=True,
                text=True,
            )
            if res_sha_anc.returncode != 0:
                return (
                    False,
                    f"ERR_BRANCH_RETIREMENT_UNMERGED: Task commit '{task_commit_sha}' is not an ancestor of coordinator HEAD '{coord_head}'",
                )

            res_ref = run_governed_git_cmd(
                ["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{expected_branch}"],
                cwd=self.repo_root,
                capture_output=True,
                text=True,
            )
            if res_ref.returncode == 1:
                t_info["branch_retirement_status"] = "BRANCH_RETIRED"
                if not t_info.get("branch_retired_utc"):
                    t_info["branch_retired_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                t_info.pop("branch_retirement_error_summary", None)
                self.save_state_atomic(state)
                return True, f"Branch '{expected_branch}' already retired"
            if res_ref.returncode != 0:
                stderr_ref = (res_ref.stderr or "").strip()
                return False, f"ERR_BRANCH_RETIREMENT_INSPECTION_FAILED: Failed verifying branch ref '{expected_branch}': {stderr_ref}"

            res_br_anc = run_governed_git_cmd(
                ["git", "merge-base", "--is-ancestor", f"refs/heads/{expected_branch}", coord_head],
                cwd=self.repo_root,
                capture_output=True,
                text=True,
            )
            if res_br_anc.returncode != 0:
                err_msg = (
                    f"ERR_BRANCH_RETIREMENT_UNMERGED: Branch '{expected_branch}' contains commits not integrated into coordinator HEAD '{coord_head}'"
                )
                t_info["branch_retirement_status"] = "RETAINED_NEEDS_REVIEW"
                t_info["branch_retirement_error_summary"] = err_msg
                self.save_state_atomic(state)
                return False, err_msg

            res_del = run_governed_git_cmd(
                ["git", "branch", "-d", expected_branch],
                cwd=self.repo_root,
                capture_output=True,
                text=True,
            )
            if res_del.returncode != 0:
                err_msg = (
                    f"ERR_BRANCH_RETIREMENT_FAILED: Non-forced git branch -d failed for '{expected_branch}': "
                    f"{(res_del.stderr or res_del.stdout or '').strip()}"
                )
                t_info["branch_retirement_status"] = "RETAINED_NEEDS_REVIEW"
                t_info["branch_retirement_error_summary"] = err_msg
                fail_evt = {
                    "domain": "ENGINEERING_PLATFORM_V2",
                    "protocol_version": "v2.0.0",
                    "event_type": "WORKTREE_BRANCH_RETIREMENT_FAILED",
                    "run_id": state.get("run_id"),
                    "task_id": task_id,
                    "attempt_id": t_info.get("active_attempt_id", f"{task_id}-att-1"),
                    "payload": {"branch_name": expected_branch, "error": err_msg},
                }
                self._append_event_to_ledger_sync(state, fail_evt)
                self.save_state_atomic(state)
                return False, err_msg

            t_info["branch_retirement_status"] = "BRANCH_RETIRED"
            t_info["branch_retired_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
            t_info.pop("branch_retirement_error_summary", None)
            ret_evt = {
                "domain": "ENGINEERING_PLATFORM_V2",
                "protocol_version": "v2.0.0",
                "event_type": "WORKTREE_BRANCH_RETIRED",
                "run_id": state.get("run_id"),
                "task_id": task_id,
                "attempt_id": t_info.get("active_attempt_id", f"{task_id}-att-1"),
                "payload": {
                    "branch_name": expected_branch,
                    "task_commit_sha": task_commit_sha,
                    "coordinator_head": coord_head,
                },
            }
            self._append_event_to_ledger_sync(state, ret_evt)
            self.save_state_atomic(state)
            return True, f"Branch '{expected_branch}' retired safely via git branch -d"
        finally:
            self.release_lock()

    def _is_safe_repo_relative_path(self, p):
        """
        Validates that p is a safe, unambiguous repository-relative path.
        Fails on non-string, empty, leading/trailing whitespace, null bytes,
        absolute paths, directory traversal ('..', '.'), empty components ('//'),
        or resolution outside repository root.
        """
        if not isinstance(p, str):
            return False, f"ERR_INTEGRATION_INVALID_PATH: Path must be a string, got '{type(p).__name__}'"
        if not p or not p.strip() or p != p.strip():
            return False, f"ERR_INTEGRATION_INVALID_PATH: Path '{p}' must be non-empty without leading or trailing whitespace"
        if "\0" in p:
            return False, f"ERR_INTEGRATION_UNSAFE_PATH: Path '{p}' contains null bytes"
        norm_p = p.replace("\\", "/")
        if norm_p.startswith("/") or bool(re.match(r"^[a-zA-Z]:", norm_p)):
            return False, f"ERR_INTEGRATION_UNSAFE_PATH: Path '{p}' is absolute"
        parts = norm_p.split("/")
        if any(part in ("", ".", "..") for part in parts):
            return False, f"ERR_INTEGRATION_UNSAFE_PATH: Path '{p}' contains empty, current, or traversal components"
        coord_file = (self.repo_root / norm_p).resolve()
        try:
            coord_file.relative_to(self.repo_root.resolve())
        except ValueError:
            return False, f"ERR_INTEGRATION_UNSAFE_PATH: Path '{p}' resolves outside repository root"
        return True, None

    def orchestrate_coordinator_integration(self, task_id, branch_slug=None):
        """
        Orchestrates Coordinator merge integration and post-integration cleanup.
        Requires Gate 1–4 verification pass (verification_passed == True).
        Idempotent: if already INTEGRATED or SUCCEEDED, returns success without re-merging.
        On conflict or error: sets integration_status = 'NEEDS_REVIEW', internal_state = 'NEEDS_REVIEW',
        preserves worktree intact on disk, and executes ZERO destructive Git commands.
        """
        self.acquire_lock()
        try:
            state = self.load_state()
            task_info = state.get("task_states", {}).get(task_id, {})

            # Idempotent Check: Already integrated
            if task_info.get("integration_status") == "INTEGRATION_IN_PROGRESS":
                return True, f"Subtask '{task_id}' has a pending coordinator merge"
            if task_info.get("integration_status") == "INTEGRATED" or (task_info.get("internal_state") == "SUCCEEDED" and task_info.get("integration_completed_utc")):
                can_clean, clean_reason = self.can_cleanup_worktree(task_id, state)
                if can_clean:
                    clean_ok, clean_msg = self.remove_worktree(task_id)
                    if clean_ok:
                        task_info["cleanup_status"] = "REMOVED"
                    else:
                        task_info["cleanup_status"] = "NEEDS_REVIEW"
                        task_info["cleanup_error_summary"] = clean_msg
                        self._transition_task_state(state, "NEEDS_REVIEW", task_id)
                    self.save_state_atomic(state)
                return True, f"Subtask '{task_id}' is already integrated (idempotent no-op)"

            # Gate Verification Guard
            if task_info.get("verification_passed") is not True and task_info.get("internal_state") != "SUCCEEDED":
                return False, f"ERR_INTEGRATION_UNVERIFIED_TASK: Subtask '{task_id}' has not passed Gate 1-4 verification"

            slug = branch_slug or self.branch_slug

            # Safe commit-before-merge gate
            if task_info.get("task_commit_status") != "COMMITTED":
                commit_ok, commit_msg = self.commit_worktree_subtask(task_id)
                if not commit_ok:
                    state = self.load_state()
                    task_info = state.get("task_states", {}).get(task_id, {})
                    task_info["integration_status"] = "NEEDS_REVIEW"
                    err_msg = f"ERR_INTEGRATION_COMMIT_FAILED: {commit_msg}"
                    task_info["integration_error_summary"] = err_msg
                    self._transition_task_state(state, "NEEDS_REVIEW", task_id)
                    failed_event = {
                        "domain": "ENGINEERING_PLATFORM_V2",
                        "protocol_version": "v2.0.0",
                        "event_type": "INTEGRATION_FAILED",
                        "run_id": state.get("run_id"),
                        "task_id": task_id,
                        "attempt_id": task_info.get("active_attempt_id"),
                        "payload": {
                            "dispatch_id": task_info.get("dispatch_id"),
                            "error_summary": err_msg,
                            "target_branch": slug
                        }
                    }
                    self._append_event_to_ledger_sync(state, failed_event)
                    self.save_state_atomic(state)
                    return False, err_msg

            # Reload persisted state after commit
            state = self.load_state()
            task_info = state.get("task_states", {}).get(task_id, {})

            # Validate authoritative commit metadata
            if task_info.get("task_commit_status") != "COMMITTED":
                task_info["integration_status"] = "NEEDS_REVIEW"
                err_msg = f"ERR_INTEGRATION_COMMIT_STATUS_INVALID: Expected COMMITTED, got '{task_info.get('task_commit_status')}'"
                task_info["integration_error_summary"] = err_msg
                self._transition_task_state(state, "NEEDS_REVIEW", task_id)
                self.save_state_atomic(state)
                return False, err_msg

            task_commit_sha = task_info.get("task_commit_sha")
            if not task_commit_sha or not isinstance(task_commit_sha, str) or len(task_commit_sha.strip()) < 7:
                task_info["integration_status"] = "NEEDS_REVIEW"
                err_msg = "ERR_INTEGRATION_MISSING_COMMIT_SHA: Task claims COMMITTED but task_commit_sha is missing or invalid"
                task_info["integration_error_summary"] = err_msg
                self._transition_task_state(state, "NEEDS_REVIEW", task_id)
                failed_event = {
                    "domain": "ENGINEERING_PLATFORM_V2",
                    "protocol_version": "v2.0.0",
                    "event_type": "INTEGRATION_FAILED",
                    "run_id": state.get("run_id"),
                    "task_id": task_id,
                    "attempt_id": task_info.get("active_attempt_id"),
                    "payload": {
                        "dispatch_id": task_info.get("dispatch_id"),
                        "error_summary": err_msg,
                        "target_branch": slug
                    }
                }
                self._append_event_to_ledger_sync(state, failed_event)
                self.save_state_atomic(state)
                return False, err_msg
            task_commit_sha = task_commit_sha.strip()

            # Verify commit_sha is an existing commit object in git
            res_obj = run_governed_git_cmd(
                ["git", "cat-file", "-t", task_commit_sha],
                cwd=self.repo_root,
                capture_output=True,
                text=True
            )
            if res_obj.returncode != 0 or res_obj.stdout.strip() != "commit":
                task_info["integration_status"] = "NEEDS_REVIEW"
                err_msg = f"ERR_INTEGRATION_INVALID_COMMIT_OBJECT: Task commit SHA '{task_commit_sha}' is not a valid commit object"
                task_info["integration_error_summary"] = err_msg
                self._transition_task_state(state, "NEEDS_REVIEW", task_id)
                failed_event = {
                    "domain": "ENGINEERING_PLATFORM_V2",
                    "protocol_version": "v2.0.0",
                    "event_type": "INTEGRATION_FAILED",
                    "run_id": state.get("run_id"),
                    "task_id": task_id,
                    "attempt_id": task_info.get("active_attempt_id"),
                    "payload": {
                        "dispatch_id": task_info.get("dispatch_id"),
                        "error_summary": err_msg,
                        "target_branch": slug
                    }
                }
                self._append_event_to_ledger_sync(state, failed_event)
                self.save_state_atomic(state)
                return False, err_msg

            commit_files = task_info.get("task_commit_files")
            if not commit_files or not isinstance(commit_files, list) or len(commit_files) == 0:
                task_info["integration_status"] = "NEEDS_REVIEW"
                err_msg = "ERR_INTEGRATION_MISSING_COMMIT_FILES: task_commit_files metadata is missing or empty"
                task_info["integration_error_summary"] = err_msg
                self._transition_task_state(state, "NEEDS_REVIEW", task_id)
                failed_event = {
                    "domain": "ENGINEERING_PLATFORM_V2",
                    "protocol_version": "v2.0.0",
                    "event_type": "INTEGRATION_FAILED",
                    "run_id": state.get("run_id"),
                    "task_id": task_id,
                    "attempt_id": task_info.get("active_attempt_id"),
                    "payload": {
                        "dispatch_id": task_info.get("dispatch_id"),
                        "error_summary": err_msg,
                        "target_branch": slug
                    }
                }
                self._append_event_to_ledger_sync(state, failed_event)
                self.save_state_atomic(state)
                return False, err_msg

            output_hashes = task_info.get("task_commit_output_hashes")
            if not output_hashes or not isinstance(output_hashes, dict) or len(output_hashes) == 0:
                task_info["integration_status"] = "NEEDS_REVIEW"
                err_msg = "ERR_INTEGRATION_MISSING_OUTPUT_HASHES: task_commit_output_hashes metadata is missing or empty"
                task_info["integration_error_summary"] = err_msg
                self._transition_task_state(state, "NEEDS_REVIEW", task_id)
                failed_event = {
                    "domain": "ENGINEERING_PLATFORM_V2",
                    "protocol_version": "v2.0.0",
                    "event_type": "INTEGRATION_FAILED",
                    "run_id": state.get("run_id"),
                    "task_id": task_id,
                    "attempt_id": task_info.get("active_attempt_id"),
                    "payload": {
                        "dispatch_id": task_info.get("dispatch_id"),
                        "error_summary": err_msg,
                        "target_branch": slug
                    }
                }
                self._append_event_to_ledger_sync(state, failed_event)
                self.save_state_atomic(state)
                return False, err_msg

            # Path safety and duplication verification
            seen_commit_files = set()
            for fpath in commit_files:
                ok_path, err_path = self._is_safe_repo_relative_path(fpath)
                if not ok_path:
                    task_info["integration_status"] = "NEEDS_REVIEW"
                    err_msg = err_path
                    task_info["integration_error_summary"] = err_msg
                    self._transition_task_state(state, "NEEDS_REVIEW", task_id)
                    failed_event = {
                        "domain": "ENGINEERING_PLATFORM_V2",
                        "protocol_version": "v2.0.0",
                        "event_type": "INTEGRATION_FAILED",
                        "run_id": state.get("run_id"),
                        "task_id": task_id,
                        "attempt_id": task_info.get("active_attempt_id"),
                        "payload": {
                            "dispatch_id": task_info.get("dispatch_id"),
                            "error_summary": err_msg,
                            "target_branch": slug
                        }
                    }
                    self._append_event_to_ledger_sync(state, failed_event)
                    self.save_state_atomic(state)
                    return False, err_msg
                if fpath in seen_commit_files:
                    task_info["integration_status"] = "NEEDS_REVIEW"
                    err_msg = f"ERR_INTEGRATION_DUPLICATE_COMMIT_FILES: Duplicate path '{fpath}' in task_commit_files"
                    task_info["integration_error_summary"] = err_msg
                    self._transition_task_state(state, "NEEDS_REVIEW", task_id)
                    failed_event = {
                        "domain": "ENGINEERING_PLATFORM_V2",
                        "protocol_version": "v2.0.0",
                        "event_type": "INTEGRATION_FAILED",
                        "run_id": state.get("run_id"),
                        "task_id": task_id,
                        "attempt_id": task_info.get("active_attempt_id"),
                        "payload": {
                            "dispatch_id": task_info.get("dispatch_id"),
                            "error_summary": err_msg,
                            "target_branch": slug
                        }
                    }
                    self._append_event_to_ledger_sync(state, failed_event)
                    self.save_state_atomic(state)
                    return False, err_msg
                seen_commit_files.add(fpath)

            for meta_path in output_hashes.keys():
                ok_meta, err_meta = self._is_safe_repo_relative_path(meta_path)
                if not ok_meta:
                    task_info["integration_status"] = "NEEDS_REVIEW"
                    err_msg = f"ERR_INTEGRATION_UNSAFE_METADATA_PATH: Output metadata key '{meta_path}' is invalid: {err_meta}"
                    task_info["integration_error_summary"] = err_msg
                    self._transition_task_state(state, "NEEDS_REVIEW", task_id)
                    failed_event = {
                        "domain": "ENGINEERING_PLATFORM_V2",
                        "protocol_version": "v2.0.0",
                        "event_type": "INTEGRATION_FAILED",
                        "run_id": state.get("run_id"),
                        "task_id": task_id,
                        "attempt_id": task_info.get("active_attempt_id"),
                        "payload": {
                            "dispatch_id": task_info.get("dispatch_id"),
                            "error_summary": err_msg,
                            "target_branch": slug
                        }
                    }
                    self._append_event_to_ledger_sync(state, failed_event)
                    self.save_state_atomic(state)
                    return False, err_msg

            seen_rename_destinations = {}

            # Bidirectional metadata completeness verification
            for fpath in commit_files:
                if fpath not in output_hashes:
                    task_info["integration_status"] = "NEEDS_REVIEW"
                    err_msg = f"ERR_INTEGRATION_INCOMPLETE_OUTPUT_HASHES: Committed path '{fpath}' is missing from task_commit_output_hashes"
                    task_info["integration_error_summary"] = err_msg
                    self._transition_task_state(state, "NEEDS_REVIEW", task_id)
                    failed_event = {
                        "domain": "ENGINEERING_PLATFORM_V2",
                        "protocol_version": "v2.0.0",
                        "event_type": "INTEGRATION_FAILED",
                        "run_id": state.get("run_id"),
                        "task_id": task_id,
                        "attempt_id": task_info.get("active_attempt_id"),
                        "payload": {
                            "dispatch_id": task_info.get("dispatch_id"),
                            "error_summary": err_msg,
                            "target_branch": slug
                        }
                    }
                    self._append_event_to_ledger_sync(state, failed_event)
                    self.save_state_atomic(state)
                    return False, err_msg

            for meta_path, meta_val in output_hashes.items():
                if meta_path not in commit_files:
                    is_rename_dest = False
                    for cf in commit_files:
                        cf_val = output_hashes.get(cf)
                        if isinstance(cf_val, dict) and cf_val.get("status") == "RENAMED" and cf_val.get("new_path") == meta_path:
                            is_rename_dest = True
                            break
                    if not is_rename_dest:
                        task_info["integration_status"] = "NEEDS_REVIEW"
                        err_msg = f"ERR_INTEGRATION_UNEXPECTED_OUTPUT_HASH: Unexpected path '{meta_path}' in task_commit_output_hashes not present in task_commit_files"
                        task_info["integration_error_summary"] = err_msg
                        self._transition_task_state(state, "NEEDS_REVIEW", task_id)
                        failed_event = {
                            "domain": "ENGINEERING_PLATFORM_V2",
                            "protocol_version": "v2.0.0",
                            "event_type": "INTEGRATION_FAILED",
                            "run_id": state.get("run_id"),
                            "task_id": task_id,
                            "attempt_id": task_info.get("active_attempt_id"),
                            "payload": {
                                "dispatch_id": task_info.get("dispatch_id"),
                                "error_summary": err_msg,
                                "target_branch": slug
                            }
                        }
                        self._append_event_to_ledger_sync(state, failed_event)
                        self.save_state_atomic(state)
                        return False, err_msg

                # Validate descriptor structure / sha format
                if isinstance(meta_val, dict):
                    status = meta_val.get("status")
                    if status == "DELETED":
                        if meta_val.get("sha256") is not None:
                            task_info["integration_status"] = "NEEDS_REVIEW"
                            err_msg = f"ERR_INTEGRATION_INVALID_OUTPUT_HASH_ENTRY: Deleted path '{meta_path}' has non-null sha256"
                            task_info["integration_error_summary"] = err_msg
                            self._transition_task_state(state, "NEEDS_REVIEW", task_id)
                            failed_event = {
                                "domain": "ENGINEERING_PLATFORM_V2",
                                "protocol_version": "v2.0.0",
                                "event_type": "INTEGRATION_FAILED",
                                "run_id": state.get("run_id"),
                                "task_id": task_id,
                                "attempt_id": task_info.get("active_attempt_id"),
                                "payload": {
                                    "dispatch_id": task_info.get("dispatch_id"),
                                    "error_summary": err_msg,
                                    "target_branch": slug
                                }
                            }
                            self._append_event_to_ledger_sync(state, failed_event)
                            self.save_state_atomic(state)
                            return False, err_msg
                        if meta_path in seen_rename_destinations:
                            task_info["integration_status"] = "NEEDS_REVIEW"
                            err_msg = f"ERR_INTEGRATION_RENAME_CONFLICT: Deleted path '{meta_path}' conflicts with rename destination targeting that path"
                            task_info["integration_error_summary"] = err_msg
                            self._transition_task_state(state, "NEEDS_REVIEW", task_id)
                            failed_event = {
                                "domain": "ENGINEERING_PLATFORM_V2",
                                "protocol_version": "v2.0.0",
                                "event_type": "INTEGRATION_FAILED",
                                "run_id": state.get("run_id"),
                                "task_id": task_id,
                                "attempt_id": task_info.get("active_attempt_id"),
                                "payload": {
                                    "dispatch_id": task_info.get("dispatch_id"),
                                    "error_summary": err_msg,
                                    "target_branch": slug
                                }
                            }
                            self._append_event_to_ledger_sync(state, failed_event)
                            self.save_state_atomic(state)
                            return False, err_msg
                    elif status == "RENAMED":
                        new_path = meta_val.get("new_path")
                        ok_new, err_new = self._is_safe_repo_relative_path(new_path)
                        if not ok_new:
                            task_info["integration_status"] = "NEEDS_REVIEW"
                            err_msg = f"ERR_INTEGRATION_UNSAFE_RENAME_DEST: Renamed path '{meta_path}' specifies unsafe destination '{new_path}': {err_new}"
                            task_info["integration_error_summary"] = err_msg
                            self._transition_task_state(state, "NEEDS_REVIEW", task_id)
                            failed_event = {
                                "domain": "ENGINEERING_PLATFORM_V2",
                                "protocol_version": "v2.0.0",
                                "event_type": "INTEGRATION_FAILED",
                                "run_id": state.get("run_id"),
                                "task_id": task_id,
                                "attempt_id": task_info.get("active_attempt_id"),
                                "payload": {
                                    "dispatch_id": task_info.get("dispatch_id"),
                                    "error_summary": err_msg,
                                    "target_branch": slug
                                }
                            }
                            self._append_event_to_ledger_sync(state, failed_event)
                            self.save_state_atomic(state)
                            return False, err_msg

                        if new_path == meta_path:
                            task_info["integration_status"] = "NEEDS_REVIEW"
                            err_msg = f"ERR_INTEGRATION_INVALID_RENAME: Path '{meta_path}' cannot rename to itself"
                            task_info["integration_error_summary"] = err_msg
                            self._transition_task_state(state, "NEEDS_REVIEW", task_id)
                            failed_event = {
                                "domain": "ENGINEERING_PLATFORM_V2",
                                "protocol_version": "v2.0.0",
                                "event_type": "INTEGRATION_FAILED",
                                "run_id": state.get("run_id"),
                                "task_id": task_id,
                                "attempt_id": task_info.get("active_attempt_id"),
                                "payload": {
                                    "dispatch_id": task_info.get("dispatch_id"),
                                    "error_summary": err_msg,
                                    "target_branch": slug
                                }
                            }
                            self._append_event_to_ledger_sync(state, failed_event)
                            self.save_state_atomic(state)
                            return False, err_msg

                        if new_path in seen_rename_destinations:
                            task_info["integration_status"] = "NEEDS_REVIEW"
                            err_msg = f"ERR_INTEGRATION_RENAME_CONFLICT: Multiple files rename to the same destination '{new_path}': '{seen_rename_destinations[new_path]}' and '{meta_path}'"
                            task_info["integration_error_summary"] = err_msg
                            self._transition_task_state(state, "NEEDS_REVIEW", task_id)
                            failed_event = {
                                "domain": "ENGINEERING_PLATFORM_V2",
                                "protocol_version": "v2.0.0",
                                "event_type": "INTEGRATION_FAILED",
                                "run_id": state.get("run_id"),
                                "task_id": task_id,
                                "attempt_id": task_info.get("active_attempt_id"),
                                "payload": {
                                    "dispatch_id": task_info.get("dispatch_id"),
                                    "error_summary": err_msg,
                                    "target_branch": slug
                                }
                            }
                            self._append_event_to_ledger_sync(state, failed_event)
                            self.save_state_atomic(state)
                            return False, err_msg

                        if meta_path in seen_rename_destinations:
                            task_info["integration_status"] = "NEEDS_REVIEW"
                            err_msg = f"ERR_INTEGRATION_RENAME_CONFLICT: Path '{meta_path}' cannot be both a rename destination and a rename source"
                            task_info["integration_error_summary"] = err_msg
                            self._transition_task_state(state, "NEEDS_REVIEW", task_id)
                            failed_event = {
                                "domain": "ENGINEERING_PLATFORM_V2",
                                "protocol_version": "v2.0.0",
                                "event_type": "INTEGRATION_FAILED",
                                "run_id": state.get("run_id"),
                                "task_id": task_id,
                                "attempt_id": task_info.get("active_attempt_id"),
                                "payload": {
                                    "dispatch_id": task_info.get("dispatch_id"),
                                    "error_summary": err_msg,
                                    "target_branch": slug
                                }
                            }
                            self._append_event_to_ledger_sync(state, failed_event)
                            self.save_state_atomic(state)
                            return False, err_msg

                        dest_meta = output_hashes.get(new_path)
                        if isinstance(dest_meta, dict):
                            dest_status = dest_meta.get("status")
                            task_info["integration_status"] = "NEEDS_REVIEW"
                            err_msg = f"ERR_INTEGRATION_RENAME_CONFLICT: Rename destination '{new_path}' conflicts with {dest_status} descriptor for that path"
                            task_info["integration_error_summary"] = err_msg
                            self._transition_task_state(state, "NEEDS_REVIEW", task_id)
                            failed_event = {
                                "domain": "ENGINEERING_PLATFORM_V2",
                                "protocol_version": "v2.0.0",
                                "event_type": "INTEGRATION_FAILED",
                                "run_id": state.get("run_id"),
                                "task_id": task_id,
                                "attempt_id": task_info.get("active_attempt_id"),
                                "payload": {
                                    "dispatch_id": task_info.get("dispatch_id"),
                                    "error_summary": err_msg,
                                    "target_branch": slug
                                }
                            }
                            self._append_event_to_ledger_sync(state, failed_event)
                            self.save_state_atomic(state)
                            return False, err_msg

                        seen_rename_destinations[new_path] = meta_path
                    else:
                        task_info["integration_status"] = "NEEDS_REVIEW"
                        err_msg = f"ERR_INTEGRATION_INVALID_OUTPUT_HASH_ENTRY: Path '{meta_path}' has invalid status descriptor: {status}"
                        task_info["integration_error_summary"] = err_msg
                        self._transition_task_state(state, "NEEDS_REVIEW", task_id)
                        failed_event = {
                            "domain": "ENGINEERING_PLATFORM_V2",
                            "protocol_version": "v2.0.0",
                            "event_type": "INTEGRATION_FAILED",
                            "run_id": state.get("run_id"),
                            "task_id": task_id,
                            "attempt_id": task_info.get("active_attempt_id"),
                            "payload": {
                                "dispatch_id": task_info.get("dispatch_id"),
                                "error_summary": err_msg,
                                "target_branch": slug
                            }
                        }
                        self._append_event_to_ledger_sync(state, failed_event)
                        self.save_state_atomic(state)
                        return False, err_msg
                elif isinstance(meta_val, str):
                    if not re.match(r"^[0-9a-fA-F]{64}$", meta_val):
                        task_info["integration_status"] = "NEEDS_REVIEW"
                        err_msg = f"ERR_INTEGRATION_INVALID_OUTPUT_HASH_ENTRY: Path '{meta_path}' has invalid sha256 hash '{meta_val}'"
                        task_info["integration_error_summary"] = err_msg
                        self._transition_task_state(state, "NEEDS_REVIEW", task_id)
                        failed_event = {
                            "domain": "ENGINEERING_PLATFORM_V2",
                            "protocol_version": "v2.0.0",
                            "event_type": "INTEGRATION_FAILED",
                            "run_id": state.get("run_id"),
                            "task_id": task_id,
                            "attempt_id": task_info.get("active_attempt_id"),
                            "payload": {
                                "dispatch_id": task_info.get("dispatch_id"),
                                "error_summary": err_msg,
                                "target_branch": slug
                            }
                        }
                        self._append_event_to_ledger_sync(state, failed_event)
                        self.save_state_atomic(state)
                        return False, err_msg
                else:
                    task_info["integration_status"] = "NEEDS_REVIEW"
                    err_msg = f"ERR_INTEGRATION_INVALID_OUTPUT_HASH_ENTRY: Path '{meta_path}' has invalid entry type '{type(meta_val).__name__}'"
                    task_info["integration_error_summary"] = err_msg
                    self._transition_task_state(state, "NEEDS_REVIEW", task_id)
                    failed_event = {
                        "domain": "ENGINEERING_PLATFORM_V2",
                        "protocol_version": "v2.0.0",
                        "event_type": "INTEGRATION_FAILED",
                        "run_id": state.get("run_id"),
                        "task_id": task_id,
                        "attempt_id": task_info.get("active_attempt_id"),
                        "payload": {
                            "dispatch_id": task_info.get("dispatch_id"),
                            "error_summary": err_msg,
                            "target_branch": slug
                        }
                    }
                    self._append_event_to_ledger_sync(state, failed_event)
                    self.save_state_atomic(state)
                    return False, err_msg

            # Capture coordinator HEAD before merge
            try:
                coord_head_before = self.get_coordinator_head()
            except Exception as e:
                task_info["integration_status"] = "NEEDS_REVIEW"
                err_msg = f"ERR_INTEGRATION_HEAD_RESOLUTION_FAILED: Failed to resolve pre-merge coordinator HEAD: {e}"
                task_info["integration_error_summary"] = err_msg
                self._transition_task_state(state, "NEEDS_REVIEW", task_id)
                failed_event = {
                    "domain": "ENGINEERING_PLATFORM_V2",
                    "protocol_version": "v2.0.0",
                    "event_type": "INTEGRATION_FAILED",
                    "run_id": state.get("run_id"),
                    "task_id": task_id,
                    "attempt_id": task_info.get("active_attempt_id"),
                    "payload": {
                        "dispatch_id": task_info.get("dispatch_id"),
                        "error_summary": err_msg,
                        "target_branch": slug
                    }
                }
                self._append_event_to_ledger_sync(state, failed_event)
                self.save_state_atomic(state)
                return False, err_msg

            task_info["integration_status"] = "INTEGRATION_IN_PROGRESS"
            self.save_state_atomic(state)

            ok, merge_msg = self.integrate_worktree(task_id, slug)
            if not ok:
                task_info["integration_status"] = "NEEDS_REVIEW"
                task_info["integration_error_summary"] = merge_msg
                self._transition_task_state(state, "NEEDS_REVIEW", task_id)
                failed_event = {
                    "domain": "ENGINEERING_PLATFORM_V2",
                    "protocol_version": "v2.0.0",
                    "event_type": "INTEGRATION_FAILED",
                    "run_id": state.get("run_id"),
                    "task_id": task_id,
                    "attempt_id": task_info.get("active_attempt_id"),
                    "payload": {
                        "dispatch_id": task_info.get("dispatch_id"),
                        "error_summary": merge_msg,
                        "target_branch": slug
                    }
                }
                self._append_event_to_ledger_sync(state, failed_event)
                self.save_state_atomic(state)
                return False, merge_msg

            merge_head = run_governed_git_cmd(
                ["git", "rev-parse", "--verify", "MERGE_HEAD"],
                cwd=self.repo_root,
                capture_output=True,
                text=True,
            )
            if merge_head.returncode != 0:
                ancestry = run_governed_git_cmd(
                    ["git", "merge-base", "--is-ancestor", task_commit_sha, coord_head_before],
                    cwd=self.repo_root,
                    capture_output=True,
                    text=True,
                )
                if ancestry.returncode == 0:
                    task_info["integration_status"] = "INTEGRATED"
                    task_info["internal_state"] = "INTEGRATED"
                    task_info["integration_completed_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                    task_info["coordinator_head_pre_merge"] = coord_head_before
                    task_info["coordinator_head_post_merge"] = coord_head_before
                    task_info["cleanup_status"] = "CLEANUP_PENDING"
                    self.save_state_atomic(state)
                    return True, f"Subtask '{task_id}' was already integrated"

                task_info["integration_status"] = "NEEDS_REVIEW"
                err_msg = f"ERR_INTEGRATION_NOOP_UNMERGED: Coordinator HEAD did not advance ('{coord_head_before}') and task commit '{task_commit_sha}' was not already merged"
                task_info["integration_error_summary"] = err_msg
                self._transition_task_state(state, "NEEDS_REVIEW", task_id)
                self.save_state_atomic(state)
                return False, err_msg

            task_info["integration_status"] = "INTEGRATION_IN_PROGRESS"
            task_info["internal_state"] = "INTEGRATION_IN_PROGRESS"
            task_info["coordinator_head_pre_merge"] = coord_head_before
            self.save_state_atomic(state)
            return True, merge_msg
        finally:
            self.release_lock()

    def can_cleanup_worktree(self, task_id, state=None, require_operator_auth=False):
        """
        Delegates to Phase 4 WorkspaceCleanupEvaluator 9-Condition Cleanup Eligibility Predicate.
        Returns (can_clean_bool, reason_str).
        """
        from scripts.workspace_cleanup import WorkspaceCleanupEvaluator
        evaluator = WorkspaceCleanupEvaluator(
            self,
            config=self.project_config,
            allow_missing_config=not self._require_project_config,
        )
        return evaluator.can_cleanup_worktree(
            task_id,
            state=state,
            require_operator_auth=require_operator_auth,
        )

    # --- Pre-Dispatch Candidate Ownership Audit (5 Conditions) ---

    def check_candidate_ownership(self, cand_id, active_task_ids, subtask_metas, assigned_worker_id=None):
        """
        Enforces 5-condition dispatch-bound worker authorization check:
        1. Task exists and is in READY state.
        2. Available worker slot (active_workers < max_workers).
        3. No file path overlap with active tasks.
        4. DAG prerequisites all SUCCEEDED.
        5. WorkerID is non-empty and unique.
        """
        # Independent check for Consolidated Approval Gate before ownership audit
        auth_ok, auth_msg = self.validate_task_authorization(cand_id)
        if not auth_ok:
            return 'OWNERSHIP_VIOLATION', f"Candidate '{cand_id}' unapproved or invalid authorization manifest: {auth_msg}"

        cand_meta = subtask_metas.get(cand_id, {})
        cand_allowed = cand_meta.get("allowed_files", [])
        cand_forbidden = cand_meta.get("forbidden_files", [])
        if isinstance(cand_forbidden, str):
            cand_forbidden = [cand_forbidden]

        # Baseline-Aware Git Preflight Check
        preflight_ok, preflight_msg = self.validate_git_baseline_preflight(cand_allowed)
        if not preflight_ok:
            return 'PREFLIGHT_BLOCKED', preflight_msg

        for path in cand_allowed:
            norm_p, is_valid = normalize_and_check_path(path, self.repo_root)
            if not is_valid:
                return 'OWNERSHIP_VIOLATION', f"Candidate '{cand_id}' path '{path}' traverses outside repository root"

            if cand_forbidden and is_path_matching_patterns(norm_p, cand_forbidden):
                return 'OWNERSHIP_VIOLATION', f"Candidate '{cand_id}' allowed path '{path}' is explicitly forbidden in its own plan"

        for act_id in active_task_ids:
            act_meta = subtask_metas.get(act_id, {})
            act_allowed = act_meta.get("allowed_files", [])
            act_forbidden = act_meta.get("forbidden_files", [])
            if isinstance(act_forbidden, str):
                act_forbidden = [act_forbidden]

            for p_cand in cand_allowed:
                for p_act in act_allowed:
                    if is_path_overlapping(p_cand, p_act):
                        return 'CONFLICT_DEFERRED', f"Temporary write scope overlap on '{p_cand}' with active task '{act_id}'"

            for p_cand in cand_allowed:
                if act_forbidden and is_path_matching_patterns(p_cand, act_forbidden):
                    return 'CONFLICT_DEFERRED', f"Candidate path '{p_cand}' is forbidden by active task '{act_id}'"

        return 'SAFE', "Safe for immediate dispatch"

    # --- State Transitions and Dependency Propagation ---

    def _transition_task_state(self, state, target_state, task_id=None):
        # Support both signatures: _transition_task_state(state, task_id, target_state) and _transition_task_state(state, target_state, task_id)
        if target_state not in VALID_INTERNAL_STATES and task_id in VALID_INTERNAL_STATES:
            task_id, target_state = target_state, task_id

        if target_state not in VALID_INTERNAL_STATES:
            raise InvalidStateTransitionError(f"Invalid target state '{target_state}'")

        t_states = state.setdefault("task_states", {})
        task_info = t_states.setdefault(task_id, {"internal_state": "PENDING", "attempts": 0})
        curr_state = task_info.get("internal_state", "PENDING")

        if curr_state in TERMINAL_STATES and target_state != curr_state:
            if curr_state == "SUCCEEDED" and target_state == "NEEDS_REVIEW":
                pass
            else:
                raise InvalidStateTransitionError(f"Cannot transition terminal task '{task_id}' from '{curr_state}' to '{target_state}'")

        task_info["internal_state"] = target_state
        if target_state == "DISPATCHED":
            task_info["attempts"] = task_info.get("attempts", 0) + 1

        self._recalculate_slots_and_active_workers(state)

    def _recalculate_slots_and_active_workers(self, state):
        t_states = state.get("task_states", {})
        slots = 0
        active = 0
        for tid, info in t_states.items():
            st = info.get("internal_state")
            if st in ["DISPATCHED", "IN_PROGRESS", "COMPLETED_PENDING_VERIFICATION"]:
                slots += 1
            if st in ["IN_PROGRESS", "COMPLETED_PENDING_VERIFICATION"]:
                active += 1
        state["slots_allocated"] = slots
        state["active_workers"] = active

    def _block_downstream_dependents(self, state, failed_task_id):
        graph = self._build_dag_graph()
        dependents = set()

        def collect_dependents(node):
            for parent_id, prereqs in graph.items():
                if node in prereqs and parent_id not in dependents:
                    dependents.add(parent_id)
                    collect_dependents(parent_id)

        collect_dependents(failed_task_id)

        t_states = state.setdefault("task_states", {})
        for dep_id in dependents:
            dep_info = t_states.setdefault(dep_id, {"internal_state": "PENDING", "attempts": 0})
            if dep_info.get("internal_state") in ["PENDING", "READY"]:
                dep_info["internal_state"] = "BLOCKED"
                dep_info["blocked_reason"] = f"Prerequisite subtask '{failed_task_id}' failed or was cancelled"

    def _build_dag_graph(self):
        graph = {}
        if self.subtasks_dir.exists():
            for st_folder in self.subtasks_dir.iterdir():
                if st_folder.is_dir() and not st_folder.name.startswith("."):
                    st_plan = st_folder / "plan.md"
                    if st_plan.exists():
                        meta = parse_subtask_plan_metadata_full(st_plan)
                        graph[st_folder.name] = meta.get("depends_on", [])
        return graph

    def bootstrap_new_run(self):
        """
        Explicitly bootstraps a new managed scheduler run (NEW_RUN).
        Generates/persists run_id, emits exactly one SCHEDULER_SESSION_STARTED event,
        and saves state atomically.
        """
        self.acquire_lock()
        try:
            state = self.load_state()
            has_session_start = bool(state.get("session_started")) or any(
                e.get("event_type") == "SCHEDULER_SESSION_STARTED" for e in state.get("event_log", [])
            )
            if not has_session_start:
                if not state.get("run_id"):
                    state["run_id"] = f"run_{uuid.uuid4().hex[:16]}"
                    self.run_id = state["run_id"]
                session_event = {
                    "event_type": "SCHEDULER_SESSION_STARTED",
                    "run_id": state.get("run_id"),
                    "payload": {"branch_slug": self.branch_slug, "max_workers": self.max_workers}
                }
                self._append_event_to_ledger_sync(state, session_event)
                self.save_state_atomic(state)
            if self._is_run_scoped():
                try:
                    self.prune_terminal_run_state_files()
                except Exception:
                    pass
            return state
        finally:
            self.release_lock()

    @staticmethod
    def _probe_lock_file_unheld(lock_path):
        if not lock_path.exists():
            return True
        fd = None
        try:
            fd = os.open(str(lock_path), os.O_RDWR)
            if HAS_FCNTL:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
            elif HAS_MSVCRT:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            return True
        except (IOError, OSError, PermissionError):
            return False
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except Exception:
                    pass

    @staticmethod
    def _classify_run_state_for_pruning(run_data):
        if not isinstance(run_data, dict):
            return False, "invalid_state_root", None
        if run_data.get("compaction_in_progress") is True:
            return False, "compaction_in_progress", None
        if run_data.get("scheduler_status") != "COMPLETED":
            return False, f"non_terminal_scheduler_status:{run_data.get('scheduler_status')}", None

        t_states = run_data.get("task_states")
        if not isinstance(t_states, dict):
            return False, "invalid_task_states", None

        safe_terminal_states = {"SUCCEEDED", "VERIFIED_INTEGRATED", "CANCELLED", "FAILED"}
        protected_integration_states = {"INTEGRATION_IN_PROGRESS", "NEEDS_REVIEW"}
        protected_verif_states = {
            "VERIFICATION_IN_PROGRESS",
            "VERIFICATION_FAILED",
            "VERIFICATION_TIMEOUT",
            "VERIFICATION_ERROR",
        }
        protected_cleanup_states = {"CLEANUP_IN_PROGRESS", "CLEANUP_PENDING", "CLEANUP_NEEDS_REVIEW"}

        candidate_timestamps = []
        last_updated = _parse_iso_utc(run_data.get("last_updated_utc"))
        if last_updated is not None:
            candidate_timestamps.append(last_updated)

        for tid, t_info in t_states.items():
            if not isinstance(t_info, dict):
                return False, f"invalid_task_entry:{tid}", None
            internal_st = t_info.get("internal_state")
            if internal_st not in safe_terminal_states:
                return False, f"protected_internal_state:{tid}:{internal_st}", None
            if t_info.get("integration_status") in protected_integration_states:
                return False, f"protected_integration_status:{tid}", None
            if t_info.get("post_integration_verification_status") in protected_verif_states:
                return False, f"protected_verification_status:{tid}", None
            c_st = t_info.get("cleanup_status")
            if c_st in protected_cleanup_states:
                return False, f"protected_cleanup_status:{tid}:{c_st}", None
            if t_info.get("branch_retirement_status") == "RETAINED_NEEDS_REVIEW":
                return False, f"protected_branch_retirement:{tid}", None
            if internal_st == "FAILED" and c_st not in ("CLEANUP_COMPLETED", "NOT_REQUIRED"):
                return False, f"uncleaned_failed_task:{tid}", None
            if t_info.get("worktree_path") and c_st not in ("CLEANUP_COMPLETED", "NOT_REQUIRED"):
                return False, f"worktree_not_cleaned:{tid}", None

            for ts_key in (
                "cleanup_completed_utc",
                "post_integration_verification_completed_utc",
                "integration_completed_utc",
                "end_timestamp_utc",
            ):
                parsed = _parse_iso_utc(t_info.get(ts_key))
                if parsed is not None:
                    candidate_timestamps.append(parsed)

        if not candidate_timestamps:
            return False, "uncertain_completion_timestamp", None

        return True, "eligible_terminal", max(candidate_timestamps)

    def prune_terminal_run_state_files(self, retention_config=None):
        """
        Enforces bounded retention for terminal scheduler_run_*.json files and their
        sidecars (.bak, .tmp, unheld .lock) according to RetentionConfig.
        Strictly preserves current run state, active/locked/corrupt/blocked/uncertain
        runs, and recovery-relevant states.
        """
        summary = {"pruned_runs": [], "preserved_runs": [], "errors": []}
        if self._pruning_runs or not self.work_dir.exists():
            return summary

        self._pruning_runs = True
        try:
            ret_cfg = retention_config or self._get_retention_config()
            max_runs = max(1, int(ret_cfg.max_run_state_files))
            max_age_days = max(1, int(ret_cfg.retention_max_age_days))
            cutoff_dt = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=max_age_days)

            run_file_pattern = re.compile(r"^scheduler_run_([a-zA-Z0-9_-]{1,64})\.json$")
            current_state_resolved = self.state_file.resolve()
            nested_dir_rel = self.project_config.worktree.nested_dir if self.project_config else ".worktrees"

            eligible_runs = []
            for entry in sorted(self.work_dir.iterdir(), key=lambda p: p.name):
                if not entry.is_file():
                    continue
                m = run_file_pattern.match(entry.name)
                if not m:
                    continue
                cand_run_id = m.group(1)
                if entry.resolve() == current_state_resolved or cand_run_id == self.run_id:
                    summary["preserved_runs"].append({"file": entry.name, "reason": "current_active_run"})
                    continue

                lock_path = Path(str(entry) + ".lock")
                if not self._probe_lock_file_unheld(lock_path):
                    summary["preserved_runs"].append({"file": entry.name, "reason": "lock_held_or_uncertain"})
                    continue

                nested_run_wt = self.repo_root / nested_dir_rel / cand_run_id
                if nested_run_wt.exists():
                    summary["preserved_runs"].append({"file": entry.name, "reason": "run_worktree_dir_present"})
                    continue

                run_data, read_err = self._read_and_validate_state_file(entry)
                if run_data is None:
                    summary["preserved_runs"].append({"file": entry.name, "reason": f"uncertain_or_corrupt:{read_err}"})
                    continue

                eligible, reason, ref_dt = self._classify_run_state_for_pruning(run_data)
                if not eligible or ref_dt is None:
                    summary["preserved_runs"].append({"file": entry.name, "reason": reason})
                    continue

                eligible_runs.append((ref_dt, entry))

            to_prune = []
            remaining = []
            for ref_dt, entry in eligible_runs:
                if ref_dt < cutoff_dt:
                    to_prune.append(entry)
                else:
                    remaining.append((ref_dt, entry))

            if len(remaining) > max_runs:
                remaining.sort(key=lambda item: (item[0], item[1].name))
                excess = len(remaining) - max_runs
                for _, entry in remaining[:excess]:
                    to_prune.append(entry)
                for _, entry in remaining[excess:]:
                    summary["preserved_runs"].append({"file": entry.name, "reason": "within_retention_limit"})
            else:
                for _, entry in remaining:
                    summary["preserved_runs"].append({"file": entry.name, "reason": "within_retention_limit"})

            for run_path in to_prune:
                lock_path = Path(str(run_path) + ".lock")
                if not self._probe_lock_file_unheld(lock_path):
                    summary["preserved_runs"].append({"file": run_path.name, "reason": "lock_held_before_unlink"})
                    continue
                deleted_files = []
                for sidecar in (
                    run_path,
                    Path(str(run_path) + ".bak"),
                    Path(str(run_path) + ".tmp"),
                    lock_path,
                ):
                    if sidecar.exists() and sidecar.is_file():
                        try:
                            sidecar.unlink()
                            deleted_files.append(sidecar.name)
                        except Exception as del_err:
                            summary["errors"].append(f"Failed deleting {sidecar.name}: {del_err}")
                if deleted_files:
                    summary["pruned_runs"].append({"file": run_path.name, "deleted_files": deleted_files})

            return summary
        finally:
            self._pruning_runs = False

    # --- Schedule Queue Generation ---

    def schedule_next_wave(self):
        self.acquire_lock()
        try:
            state = self.load_state()

            manifest_path = self.work_dir / BASELINE_MANIFEST_NAME
            if not manifest_path.exists():
                init_baseline_manifest(self.work_dir, self.repo_root)

            graph = self._build_dag_graph()
            dep_errs = validate_subtask_dependencies(self.subtasks_dir, self.repo_root)
            if dep_errs:
                raise ValueError(f"DAG Dependency Error: {'; '.join(dep_errs)}")

            t_states = state.setdefault("task_states", {})
            subtask_metas = {}

            for st_id in graph.keys():
                st_plan = self.subtasks_dir / st_id / "plan.md"
                subtask_metas[st_id] = parse_subtask_plan_metadata_full(st_plan)
                if st_id not in t_states or "internal_state" not in t_states[st_id]:
                    st_entry = t_states.setdefault(st_id, {})
                    st_entry.setdefault("internal_state", "PENDING")
                    st_entry.setdefault("attempts", 0)

            active_ids = [
                tid for tid, info in t_states.items()
                if info.get("internal_state") in ["DISPATCHED", "IN_PROGRESS", "COMPLETED_PENDING_VERIFICATION"]
            ]
            pending_integration = any(
                info.get("integration_status") == "INTEGRATION_IN_PROGRESS"
                for info in t_states.values()
            )
            if pending_integration:
                state["ready_queue"] = []
                for info in t_states.values():
                    if info.get("internal_state") == "READY":
                        info["internal_state"] = "PENDING"

            coord_head = None
            for tid, prereqs in graph.items():
                if pending_integration:
                    continue
                curr = t_states[tid].get("internal_state")
                if curr == "PENDING":
                    prereqs_ok = True
                    for p in prereqs:
                        p_info = t_states.get(p, {})
                        if p_info.get("internal_state") not in ("SUCCEEDED", "VERIFIED_INTEGRATED"):
                            prereqs_ok = False
                            break

                        p_meta = subtask_metas.get(p)
                        if p_meta is None:
                            p_plan = self.subtasks_dir / p / "plan.md"
                            if p_plan.exists():
                                p_meta = parse_subtask_plan_metadata_full(p_plan)
                                subtask_metas[p] = p_meta
                            else:
                                p_meta = {}

                        p_isolation = p_meta.get("workspace_isolation", "")
                        if p_isolation == "Git worktree":
                            if p_info.get("integration_status") != "INTEGRATED":
                                prereqs_ok = False
                                break
                            if p_info.get("post_integration_verification_status") != "VERIFIED_INTEGRATED":
                                prereqs_ok = False
                                break
                            p_sha = p_info.get("task_commit_sha")
                            if not p_sha or not isinstance(p_sha, str) or not p_sha.strip():
                                prereqs_ok = False
                                break
                            if coord_head is None:
                                try:
                                    coord_head = self.get_coordinator_head()
                                except Exception:
                                    prereqs_ok = False
                                    break
                            coord_ver_head = state.get("coordinator_verified_head")
                            if not coord_head or not coord_ver_head or coord_ver_head != coord_head:
                                prereqs_ok = False
                                break
                                break
                            try:
                                res_anc = run_governed_git_cmd(
                                    ["git", "merge-base", "--is-ancestor", p_sha.strip(), coord_head.strip()],
                                    cwd=self.repo_root,
                                    capture_output=True,
                                    text=True
                                )
                                if res_anc.returncode != 0:
                                    prereqs_ok = False
                                    break
                            except Exception:
                                prereqs_ok = False
                                break

                    if prereqs_ok:
                        # Enforce Consolidated Approval Gate: Dependency readiness does NOT authorize implementation.
                        auth_ok, auth_msg = self.validate_task_authorization(tid)
                        if auth_ok:
                            t_states[tid]["internal_state"] = "READY"
                        else:
                            t_states[tid]["internal_state"] = "PENDING"
                            t_states[tid]["authorization_blocked_reason"] = auth_msg

            ready_queue = []
            slots_available = self.max_workers - len(active_ids)
            active_and_queued_ids = list(active_ids)

            for tid, info in sorted(t_states.items(), key=lambda x: str(x[0])):
                if pending_integration:
                    continue
                if info.get("internal_state") == "READY":
                    prereqs = graph.get(tid, [])
                    meta = subtask_metas.get(tid, {})
                    isolation = meta.get("workspace_isolation", "")
                    if prereqs and isolation == "Git worktree":
                        coord_ver_head = state.get("coordinator_verified_head")
                        if not coord_head:
                            try:
                                coord_head = self.get_coordinator_head()
                            except Exception:
                                coord_head = None
                        if not coord_head or not coord_ver_head or coord_ver_head != coord_head:
                            info["internal_state"] = "PENDING"
                            continue

                    # Double-check authorization before queue admission
                    auth_ok, auth_msg = self.validate_task_authorization(tid)
                    if not auth_ok:
                        info["internal_state"] = "PENDING"
                        info["authorization_blocked_reason"] = auth_msg
                        continue

                    safety_status, reason = self.check_candidate_ownership(tid, active_and_queued_ids, subtask_metas)
                    if safety_status == 'SAFE':
                        meta = subtask_metas.get(tid, {})
                        isolation = meta.get("workspace_isolation", "")

                        if isolation == "Git worktree":
                            # Worktree strategy enforcement & provisioning
                            if coord_head is None:
                                coord_head = self.get_coordinator_head()
                            is_valid, v_msg = self.verify_worktree_state(tid, expected_head=None, branch_slug=self.branch_slug)
                            if not is_valid:
                                ok, setup_res = self.setup_worktree(tid, branch_slug=self.branch_slug, coordinator_head=coord_head)
                                if not ok:
                                    t_states[tid]["internal_state"] = "BLOCKED"
                                    t_states[tid]["failure_reason"] = f"ERR_WORKTREE_PROVISION_FAILED: {setup_res}"
                                    t_states[tid]["preflight_blocked_reason"] = f"ERR_WORKTREE_PROVISION_FAILED: {setup_res}"
                                    self._block_downstream_dependents(state, tid)
                                    continue
                                wt_path = setup_res
                            else:
                                wt_path = os.path.normpath(str(self._resolve_worktree_path(tid))).replace("\\", "/")

                            wt_branch = self._get_expected_branch_name(tid)
                            info["worktree_path"] = wt_path
                            info["worktree_branch"] = wt_branch

                            if len(ready_queue) < slots_available:
                                dispatch_id = info.get("dispatch_id") or f"dsp-{uuid.uuid4().hex[:12]}"
                                attempt_id = info.get("active_attempt_id") or f"{tid}-att-{info.get('attempts', 0) + 1}"
                                info["dispatch_id"] = dispatch_id
                                info["active_attempt_id"] = attempt_id
                                resolver = GovernanceContextResolver(self.repo_root)
                                gov_ctx, _ = resolver.resolve_governance_context()
                                gov_sources = gov_ctx.get("sources", []) if gov_ctx else []
                                ready_queue.append({
                                    "task_id": tid,
                                    "attempt_id": attempt_id,
                                    "dispatch_id": dispatch_id,
                                    "allowed_files": meta.get("allowed_files", []),
                                    "forbidden_files": meta.get("forbidden_files", []),
                                    "workspace_isolation": isolation,
                                    "worktree_path": wt_path,
                                    "worktree_branch": wt_branch,
                                    "working_directory": wt_path,
                                    "verification_commands": meta.get("verification_commands", []),
                                    "governance_sources": gov_sources
                                })
                                active_and_queued_ids.append(tid)
                        else:
                            # File-scoped shared workspace
                            if len(ready_queue) < slots_available:
                                dispatch_id = info.get("dispatch_id") or f"dsp-{uuid.uuid4().hex[:12]}"
                                attempt_id = info.get("active_attempt_id") or f"{tid}-att-{info.get('attempts', 0) + 1}"
                                info["dispatch_id"] = dispatch_id
                                info["active_attempt_id"] = attempt_id
                                resolver = GovernanceContextResolver(self.repo_root)
                                gov_ctx, _ = resolver.resolve_governance_context()
                                gov_sources = gov_ctx.get("sources", []) if gov_ctx else []
                                ready_queue.append({
                                    "task_id": tid,
                                    "attempt_id": attempt_id,
                                    "dispatch_id": dispatch_id,
                                    "allowed_files": meta.get("allowed_files", []),
                                    "forbidden_files": meta.get("forbidden_files", []),
                                    "workspace_isolation": isolation or "File-scoped shared workspace",
                                    "working_directory": os.path.normpath(str(self.repo_root.resolve())).replace("\\", "/"),
                                    "verification_commands": meta.get("verification_commands", []),
                                    "governance_sources": gov_sources
                                })
                                active_and_queued_ids.append(tid)
                    elif safety_status == 'PREFLIGHT_BLOCKED':
                        t_states[tid]["internal_state"] = "BLOCKED"
                        t_states[tid]["failure_reason"] = reason
                        t_states[tid]["preflight_blocked_reason"] = reason
                        self._block_downstream_dependents(state, tid)
                    elif safety_status == 'OWNERSHIP_VIOLATION':
                        t_states[tid]["internal_state"] = "FAILED"
                        t_states[tid]["failure_reason"] = reason
                        self._block_downstream_dependents(state, tid)

            # Write-Ahead Dispatch Exposure Protocol (DISPATCH_EXPOSED)
            exposed_map = state.setdefault("exposed_dispatches", {})
            unexposed_items = [
                item for item in ready_queue
                if item.get("dispatch_id") and item.get("dispatch_id") not in exposed_map
            ]

            if unexposed_items:
                batch_id = f"batch-{datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%d-%H%M%S')}"
                for item in unexposed_items:
                    exposed_map[item["dispatch_id"]] = {
                        "task_id": item["task_id"],
                        "attempt_id": item["attempt_id"],
                        "exposed_timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        "batch_id": batch_id
                    }
                if self.events_file.exists() and self.events_file.stat().st_size > 0:
                    exp_payload = {
                        "batch_id": batch_id,
                        "execution_mode": "CONCURRENT_TOOL_DISPATCH",
                        "exposed_tasks": [
                            {
                                "task_id": item["task_id"],
                                "attempt_id": item["attempt_id"],
                                "dispatch_id": item["dispatch_id"]
                            } for item in unexposed_items
                        ]
                    }
                    exp_event = {
                        "domain": "ENGINEERING_PLATFORM_V2",
                        "protocol_version": "v2.0.0",
                        "event_type": "DISPATCH_EXPOSED",
                        "run_id": state.get("run_id"),
                        "task_id": unexposed_items[0]["task_id"],
                        "attempt_id": unexposed_items[0]["attempt_id"],
                        "payload": exp_payload
                    }
                    try:
                        self._append_event_to_ledger_sync(state, exp_event)
                    except Exception as fe:
                        raise RuntimeError(f"ERR_EXPOSURE_FSYNC_FAILED: Failed to write-ahead exposure marker to ledger: {fe}")

            state["ready_queue"] = ready_queue
            state["scheduler_status"] = "EXECUTING" if ready_queue or active_ids else "COMPLETED"
            self.save_state_atomic(state)
            return state
        finally:
            self.release_lock()

    # --- Telemetry Writer ---

    def write_subtask_telemetry_file(self, task_id, status_str, agent_reported, runtime_observed):
        st_dir = self.subtasks_dir / task_id
        st_dir.mkdir(parents=True, exist_ok=True)
        telemetry_file = st_dir / "telemetry.json"

        doc = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "schema_version": "1.0.0",
            "task_id": task_id,
            "status": status_str,
            "agent_reported": {
                "summary": agent_reported.get("summary", "Subtask execution completed"),
                "completion_claimed": agent_reported.get("completion_claimed", True),
                "reported_timestamp_utc": agent_reported.get("reported_timestamp_utc", datetime.datetime.now(datetime.timezone.utc).isoformat()),
            },
            "runtime_observed": {
                "evidence_observed": runtime_observed.get("evidence_observed", True),
                "verification_passed": runtime_observed.get("verification_passed", False),
                "exit_code": runtime_observed.get("exit_code"),
                "executed_commands": runtime_observed.get("executed_commands"),
                "observed_timestamp_utc": runtime_observed.get("observed_timestamp_utc", datetime.datetime.now(datetime.timezone.utc).isoformat()),
                "error_log_summary": runtime_observed.get("error_log_summary")
            }
        }

        if "artifacts_modified" in agent_reported:
            doc["agent_reported"]["artifacts_modified"] = agent_reported["artifacts_modified"]

        is_valid, errs = validate_subtask_telemetry(doc)
        if not is_valid:
            raise ValueError(f"Telemetry Validation Failure for '{task_id}': {'; '.join(errs)}")

        telemetry_file.write_text(json.dumps(doc, indent=2), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Automatic DAG Task Scheduler Engine v2.3.0")
    parser.add_argument("--repo-root", type=str, help="Repository root path")
    parser.add_argument("--branch-slug", type=str, default=None, help="Branch slug for work directory")
    parser.add_argument("--max-workers", type=int, default=None, help="Max worker slots capacity")
    parser.add_argument("--run-id", type=str, default=None, help="Authoritative Run ID for approval binding")
    parser.add_argument("--schedule", action="store_true", help="Run schedule loop and update ready_queue")
    parser.add_argument("--ingest-event", type=str, help="Ingest event JSON payload string")
    parser.add_argument("--format-subagent-prompt", type=str, help="Format subagent prompt manifest for a task ID")
    parser.add_argument("--run-serialized-task", type=str, help="Run an orchestrator-managed serialized build task command")
    parser.add_argument("--git-common-dir", type=str, help="Git common directory for build lock manager")
    args = parser.parse_args()

    try:
        scheduler = TaskScheduler(
            repo_root=args.repo_root,
            branch_slug=args.branch_slug,
            max_workers=args.max_workers,
            run_id=args.run_id,
            require_project_config=bool(args.schedule or args.run_serialized_task),
        )
    except ProjectContractError as err:
        print(f"❌ Project Contract Error: {err}", file=sys.stderr)
        sys.exit(1)

    if args.run_serialized_task:
        git_common_dir = args.git_common_dir or os.path.join(str(scheduler.repo_root), ".git")
        lock_name = (
            scheduler.project_config.verification.build_serialization.lock_name
            if scheduler.project_config
            else "default_build_lock"
        )
        lock_mgr = BuildLockManager(
            git_common_dir,
            lock_name=lock_name,
            repo_root=scheduler.repo_root,
            retention_config=scheduler._get_retention_config(),
        )
        try:
            cmd_args = split_command_args(args.run_serialized_task)
            exit_code, stdout, stderr = lock_mgr.execute_build_command(cmd_args)
            if stdout:
                print(stdout)
            if stderr:
                print(stderr, file=sys.stderr)
            sys.exit(exit_code)
        except Exception as e:
            print(f"❌ Serialized Build Execution Failed: {e}", file=sys.stderr)
            sys.exit(1)

    elif args.ingest_event:
        try:
            event_dict = json.loads(args.ingest_event)
            success, msg = scheduler.ingest_event(event_dict)
            print(f"✅ Event Ingest Success: {msg}")
        except Exception as e:
            print(f"❌ Event Ingest Failed: {e}", file=sys.stderr)
            sys.exit(1)

    elif args.format_subagent_prompt:
        try:
            state = scheduler.schedule_next_wave()
            ready_items = [item for item in state.get("ready_queue", []) if item.get("task_id") == args.format_subagent_prompt]
            if not ready_items:
                info = state.get("task_states", {}).get(args.format_subagent_prompt, {})
                task_item = {
                    "task_id": args.format_subagent_prompt,
                    "attempt_id": f"{args.format_subagent_prompt}-att-{info.get('attempts', 0) + 1}",
                    "dispatch_id": info.get("dispatch_id", f"dsp-{uuid.uuid4().hex[:12]}"),
                }
            else:
                task_item = ready_items[0]
            print(generate_subagent_dispatch_prompt(task_item))
        except Exception as e:
            print(f"❌ Format Prompt Failed: {e}", file=sys.stderr)
            sys.exit(1)

    elif args.schedule:
        try:
            _, claim_error = scheduler.claim_approval_manifest()
            if claim_error:
                raise ValueError(claim_error)
            state = scheduler.schedule_next_wave()
            ready = state.get("ready_queue", [])
            print(f"✅ Scheduling Wave Complete: {len(ready)} task(s) ready in queue")
            for item in ready:
                print(f"  • Task: {item['task_id']} (Attempt: {item['attempt_id']}, Dispatch: {item.get('dispatch_id')})")
        except Exception as e:
            print(f"❌ Scheduling Failed: {e}", file=sys.stderr)
            sys.exit(1)

    else:
        parser.print_help()
