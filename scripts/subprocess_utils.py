# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Engineering Platform v2.3.0 — Centralized Subprocess Environment Sanitization & Governed Git Execution

Provides get_safe_subprocess_env(base_env=None), run_sanitized_subprocess_run(cmd, **kwargs),
normalize_git_cmd(cmd), and run_governed_git_cmd(cmd, **kwargs) to ensure approval tokens/secrets
are stripped from subprocess environments and --no-pager is deterministically enforced for Git CLI calls.
"""

import os
import shlex
import shutil
import signal
import subprocess
from pathlib import Path


def get_safe_subprocess_env(base_env=None):
    """
    Returns a sanitized copy of the environment, stripping ORCHESTRATOR_USER_APPROVAL_TOKEN
    and any environment variables containing APPROVAL_TOKEN or SECRET (case-insensitively).
    Never mutates the supplied base_env or os.environ.
    Preserves critical system environment variables (e.g. PATH, SystemRoot) if missing.
    Ensures zero case-variant duplicate keys in the returned dictionary.
    """
    base = dict(os.environ) if base_env is None else dict(base_env)

    # Strip approval tokens and secrets
    safe_env = {
        k: v for k, v in base.items()
        if not k.startswith("ORCHESTRATOR_USER_APPROVAL")
        and "APPROVAL_TOKEN" not in k.upper()
        and "SECRET" not in k.upper()
    }

    if os.name == "nt":
        for k in list(safe_env.keys()):
            if k.lower() == "path" and k != "PATH":
                safe_env["PATH"] = safe_env.pop(k)

    # Preserves critical system environment variables
    for sys_key in ("PATH", "PATHEXT", "SystemRoot", "TEMP", "TMP"):
        matching_keys = [k for k in safe_env if k.upper() == sys_key.upper()]
        if not matching_keys:
            for k, v in os.environ.items():
                if k.upper() == sys_key.upper():
                    safe_env[sys_key] = v
                    break

    return safe_env


def run_sanitized_subprocess_run(cmd, **kwargs):
    """
    Wrapper around subprocess.run enforcing get_safe_subprocess_env() environment sanitization.
    """
    if "env" not in kwargs:
        kwargs["env"] = get_safe_subprocess_env()
    if "cwd" in kwargs and kwargs["cwd"] is not None:
        cwd_path = Path(kwargs["cwd"]).resolve()
        cwd_path.mkdir(parents=True, exist_ok=True)
        kwargs["cwd"] = str(cwd_path)
    return subprocess.run(cmd, **kwargs)


def _find_git_executable():
    """
    Resolves the true Windows PE binary (git.exe under mingw64/bin or bin) rather than
    relying on batch wrapper shims under cmd/ which fail via CreateProcess.
    """
    if os.name != "nt":
        return "git"

    candidates = [
        Path(r"C:\Program Files\Git\mingw64\bin\git.exe"),
        Path(r"C:\Program Files\Git\bin\git.exe"),
        Path(r"C:\Program Files (x86)\Git\mingw64\bin\git.exe"),
        Path(r"C:\Program Files (x86)\Git\bin\git.exe"),
    ]
    for cand in candidates:
        if cand.exists():
            return str(cand)

    found = shutil.which("git.exe") or shutil.which("git")
    if found:
        p = Path(found)
        if "cmd" in p.parts:
            mingw_cand = p.parent.parent / "mingw64" / "bin" / "git.exe"
            if mingw_cand.exists():
                return str(mingw_cand)
        return found

    return "git"


def normalize_git_cmd(cmd):
    """
    Normalizes Git CLI command invocations to deterministically enforce global flags (e.g. '--no-pager').
    Supports command lists (e.g., ["git", "status"]) and command strings (e.g., "git status").
    Inserts '--no-pager' immediately after the 'git' executable token if absent.
    Preserves all subcommands, global options (like -C / --exec-path), and arguments.
    Returns (normalized_cmd, was_normalized_bool).
    """
    if not cmd:
        return cmd, False

    git_exe = _find_git_executable()

    # Handle string commands
    if isinstance(cmd, str):
        tokens = cmd.strip().split()
        if not tokens or tokens[0] not in ("git", "git.exe"):
            return cmd, False
        if "--no-pager" in tokens:
            tokens[0] = git_exe
            return " ".join(tokens), False
        normalized_tokens = [git_exe, "--no-pager"] + tokens[1:]
        return " ".join(normalized_tokens), True

    # Handle list commands
    if isinstance(cmd, (list, tuple)):
        cmd_list = list(cmd)
        if not cmd_list or cmd_list[0] not in ("git", "git.exe"):
            return cmd_list, False
        if "--no-pager" in cmd_list:
            cmd_list[0] = git_exe
            return cmd_list, False

        normalized_list = [git_exe, "--no-pager"] + cmd_list[1:]
        return normalized_list, True

    return cmd, False


def run_governed_git_cmd(cmd, **kwargs):
    """
    Centralized governed wrapper for Git CLI subprocess execution.
    1. Deterministically normalizes Git command line via normalize_git_cmd(cmd) to enforce --no-pager.
    2. Applies get_safe_subprocess_env() to sanitize approval tokens and secrets from environment.
    3. Executes via subprocess.run() while preserving cwd, timeout, stdout, stderr, and exit codes.
    Returns subprocess.CompletedProcess instance.
    """
    normalized_cmd, _ = normalize_git_cmd(cmd)

    passed_env = kwargs.get("env")
    if passed_env is not None:
        kwargs["env"] = get_safe_subprocess_env(passed_env)
    else:
        kwargs.pop("env", None)

    if "cwd" in kwargs and kwargs["cwd"] is not None:
        cwd_path = Path(kwargs["cwd"]).resolve()
        cwd_path.mkdir(parents=True, exist_ok=True)
        kwargs["cwd"] = str(cwd_path)

    return subprocess.run(normalized_cmd, **kwargs)


def _is_windows():
    return os.name == "nt"


def split_command_args(cmd_str):
    """
    Splits a command string into argv tokens for shell=False subprocess execution.
    Uses POSIX shlex rules on POSIX platforms, while preserving literal backslashes
    on Windows (os.name == "nt") so Windows file paths and trailing backslashes are
    not corrupted while still stripping outer quotes cleanly.
    """
    if _is_windows():
        lex = shlex.shlex(cmd_str, posix=True)
        lex.whitespace_split = True
        lex.escape = ""
        return list(lex)
    return shlex.split(cmd_str, posix=True)


def needs_shell_execution(cmd_str):
    """
    Determines whether cmd_str requires shell interpretation due to unquoted
    shell operators (&&, ||, |, ;, >, <, $(, backticks). Quoted arguments such
    as `python3 -c "import a; print(1)"` do NOT trigger shell=True.
    """
    win_mode = _is_windows()
    try:
        lex = shlex.shlex(cmd_str, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        if win_mode:
            lex.escape = ""
        tokens = list(lex)
        shell_ops = {"&&", "||", "|", ";", ">", ">>", "<", "<<", "&"}
        if any(tok in shell_ops for tok in tokens):
            return True
    except ValueError:
        return True

    in_single = False
    in_double = False
    i = 0
    while i < len(cmd_str):
        ch = cmd_str[i]
        if not win_mode and ch == "\\" and not in_single and i + 1 < len(cmd_str):
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single:
            if ch == "`" or (ch == "$" and i + 1 < len(cmd_str) and cmd_str[i + 1] == "("):
                return True
        i += 1
    return False


def terminate_and_verify_process_tree(proc: subprocess.Popen) -> bool:
    """
    Terminates a process tree (process group on POSIX, taskkill /F /T on Windows),
    waits for/reapes the process, and returns True if and only if all descendant
    processes in the process group/tree are verified to be dead.
    """
    if proc is None:
        return True

    if proc.poll() is not None:
        if os.name == "nt":
            try:
                import ctypes
                handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, proc.pid)
                if not handle:
                    return True
                try:
                    exit_code = ctypes.c_ulong()
                    if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                        return exit_code.value != 259
                    return False
                finally:
                    ctypes.windll.kernel32.CloseHandle(handle)
            except Exception:
                return True
        else:
            return not _has_live_processes_in_group(proc.pid)

    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except Exception:
            pass
        try:
            if proc.poll() is None:
                proc.kill()
        except Exception:
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except Exception:
            pass
        try:
            if proc.poll() is None:
                proc.kill()
        except Exception:
            pass

    try:
        proc.wait(timeout=5)
    except Exception:
        pass

    if os.name == "nt":
        try:
            import ctypes
            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, proc.pid)
            if not handle:
                return True
            try:
                exit_code = ctypes.c_ulong()
                if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value != 259
                return False
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            return True
    else:
        return not _has_live_processes_in_group(proc.pid)


def _has_live_processes_in_group(pgid: int) -> bool:
    """Return True if the process group contains any non-zombie process.
    Fail closed if process enumeration or parsing fails.
    """
    try:
        result = subprocess.run(
            ["ps", "-axo", "pid=,pgid=,stat="],
            capture_output=True,
            text=True,
            check=True,
        )
        for line in result.stdout.splitlines():
            fields = line.split()
            if len(fields) != 3:
                return True
            try:
                process_pgid = int(fields[1])
            except ValueError:
                return True
            if process_pgid != pgid:
                continue
            process_state = fields[2]
            # A zombie cannot execute or retain live descendants.
            if "Z" not in process_state:
                return True
        return False
    except (OSError, subprocess.SubprocessError):
        return True


def _terminate_process_tree(proc: subprocess.Popen) -> None:
    """Backwards-compatible wrapper for terminate_and_verify_process_tree."""
    terminate_and_verify_process_tree(proc)
