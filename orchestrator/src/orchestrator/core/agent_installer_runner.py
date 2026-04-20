"""Executor for agent installer command lists (non-managed flow only).

Dumb pipe: commands run verbatim on the target. No sudo injection, no
shell wrapping by this module, no string rewriting beyond placeholder
substitution. Admin is fully responsible for the `cmd` string.

(The Linux SSH executor layer applies a standard PATH export prefix
before running any command — existing infra behavior shared with the
managed package flow; not specific to this module.)

Command object shape (per GROUPED_TEST_DESIGN.md §3.1):

    {
      "cmd":           "bash /opt/agent_scripts/install.sh",
      "where":         "target",                  # "target" (default) or "orchestrator"
      "cwd":           "/tmp",                    # honored only for where=orchestrator
      "log_path":      "/var/log/install.log",    # target-only; downloaded after run
      "success_regex": "Install OK"               # optional
    }

Placeholders in `cmd`:
  {agent_package}, {agent_extract_dir}, {script_package},
  {script_extract_dir}, {secret:<name>}  (redacted in all persisted output).
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from orchestrator.infra.remote_executor import CommandResult, RemoteExecutor

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SEC = 1800
_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*(?::[a-zA-Z0-9_.-]+)?)\}")


class CommandValidationError(ValueError):
    """Raised when a command list or object is malformed."""


@dataclass
class CommandExecution:
    """Outcome of one command in a list."""
    index: int
    where: str
    cmd_pre_sub: str                 # as stored, with placeholders
    cmd_redacted: str                # substituted, with {secret:*} → <redacted>
    exit_code: int
    stdout: str
    stderr: str
    log_content: Optional[str]       # downloaded log file content, or None
    log_local_path: Optional[str]    # where the downloaded log was persisted
    regex_matched: Optional[bool]    # None if no success_regex set
    duration_sec: float
    failure_reason: Optional[str] = None

    @property
    def success(self) -> bool:
        return self.failure_reason is None


@dataclass
class CommandListResult:
    executions: list[CommandExecution] = field(default_factory=list)
    success: bool = True
    failed_index: Optional[int] = None
    failure_reason: Optional[str] = None


# ---------------------------------------------------------------------------
# Validation + substitution
# ---------------------------------------------------------------------------

_KNOWN_KEYS = {"cmd", "where", "cwd", "log_path", "success_regex"}


def _validate(obj: Any, index: int) -> dict:
    if not isinstance(obj, dict):
        raise CommandValidationError(f"command[{index}] is not an object: {obj!r}")
    cmd = obj.get("cmd")
    if not isinstance(cmd, str) or not cmd.strip():
        raise CommandValidationError(f"command[{index}].cmd must be a non-empty string")
    where = obj.get("where", "target")
    if where not in ("target", "orchestrator"):
        raise CommandValidationError(
            f"command[{index}].where must be 'target' or 'orchestrator', got {where!r}"
        )
    cwd = obj.get("cwd")
    if cwd is not None and not isinstance(cwd, str):
        raise CommandValidationError(f"command[{index}].cwd must be a string or null")
    log_path = obj.get("log_path")
    if log_path is not None:
        if not isinstance(log_path, str):
            raise CommandValidationError(f"command[{index}].log_path must be a string or null")
        if where == "orchestrator":
            raise CommandValidationError(
                f"command[{index}].log_path is only valid when where='target'"
            )
    success_regex = obj.get("success_regex")
    if success_regex is not None:
        if not isinstance(success_regex, str):
            raise CommandValidationError(
                f"command[{index}].success_regex must be a string or null"
            )
        try:
            re.compile(success_regex)
        except re.error as e:
            raise CommandValidationError(
                f"command[{index}].success_regex is not a valid regex: {e}"
            )
    unknown = set(obj.keys()) - _KNOWN_KEYS
    if unknown:
        raise CommandValidationError(
            f"command[{index}] has unknown keys: {sorted(unknown)}"
        )
    return {"cmd": cmd, "where": where, "cwd": cwd, "log_path": log_path,
            "success_regex": success_regex}


def _substitute(
    cmd: str,
    placeholders: dict[str, str],
    secrets: Optional[Callable[[str], str]],
) -> tuple[str, str]:
    """Return (substituted_cmd, redacted_cmd). Unresolved placeholders raise."""
    def _resolve(key: str) -> str:
        if key.startswith("secret:"):
            if secrets is None:
                raise CommandValidationError(
                    f"command references {{{key}}} but no secret resolver was provided"
                )
            return secrets(key[len("secret:"):])
        if key in placeholders:
            return placeholders[key]
        raise CommandValidationError(
            f"command references {{{key}}} but no such placeholder / built-in exists"
        )

    substituted = _PLACEHOLDER_RE.sub(lambda m: _resolve(m.group(1)), cmd)

    def _redact(match: re.Match) -> str:
        key = match.group(1)
        if key.startswith("secret:"):
            return "<redacted>"
        return placeholders.get(key, match.group(0))

    redacted = _PLACEHOLDER_RE.sub(_redact, cmd)
    return substituted, redacted


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------

def _run_orchestrator(
    cmd: str,
    cwd: Optional[str],
    prior: list[CommandExecution],
    timeout_sec: int,
) -> CommandResult:
    """Run on orchestrator host via subprocess. cwd honored here."""
    env = os.environ.copy()
    env["PRIOR_OUTPUTS"] = json.dumps([
        {"index": e.index, "cmd": e.cmd_redacted, "exit_code": e.exit_code,
         "stdout": e.stdout, "stderr": e.stderr, "log_content": e.log_content}
        for e in prior
    ])
    try:
        proc = subprocess.run(
            cmd, shell=True, cwd=cwd, env=env,
            capture_output=True, text=True, timeout=timeout_sec,
        )
        return CommandResult(exit_code=proc.returncode,
                             stdout=proc.stdout or "",
                             stderr=proc.stderr or "")
    except subprocess.TimeoutExpired as e:
        stdout = (e.stdout or b"").decode("utf-8", errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        return CommandResult(exit_code=124, stdout=stdout,
                             stderr=f"timeout after {timeout_sec}s")


def _download_log(executor: RemoteExecutor, log_path: str, local_dir: Path,
                  index: int) -> tuple[Optional[str], Optional[str]]:
    local_file = local_dir / f"{index}.downloaded.log"
    try:
        executor.download(log_path, str(local_file))
    except Exception as e:
        logger.debug("log download failed for %s: %s", log_path, e)
        return None, None
    try:
        return local_file.read_text(encoding="utf-8", errors="replace"), str(local_file)
    except Exception:
        return None, str(local_file)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def run_command_list(
    commands: Optional[list[dict]],
    *,
    executor: Optional[RemoteExecutor],
    placeholders: Optional[dict[str, str]] = None,
    secrets: Optional[Callable[[str], str]] = None,
    log_dir: Optional[Path] = None,
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
) -> CommandListResult:
    """Execute a JSON list of command objects. Stops on first failure.

    - `where=target` commands go to `executor.execute(cmd)` unchanged.
      `cwd` is ignored on target (admin can `cd` inside `cmd` if needed).
    - `where=orchestrator` commands run as subprocess on this host, with
      `cwd` honored and `PRIOR_OUTPUTS` env var carrying earlier outputs.
    - `log_path` (target-only) is downloaded after each command.
    - `success_regex` applied to stdout+stderr+log_content; non-match = fail.
    """
    result = CommandListResult()
    if not commands:
        return result

    placeholders = placeholders or {}
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)

    normalized = [_validate(obj, i) for i, obj in enumerate(commands)]

    for index, obj in enumerate(normalized):
        start = time.monotonic()
        try:
            substituted, redacted = _substitute(obj["cmd"], placeholders, secrets)
        except CommandValidationError as e:
            result.success = False
            result.failed_index = index
            result.failure_reason = str(e)
            return result

        if obj["where"] == "target":
            if executor is None:
                result.success = False
                result.failed_index = index
                result.failure_reason = (
                    f"command[{index}] has where='target' but no RemoteExecutor provided"
                )
                return result
            cmd_result = executor.execute(substituted, timeout_sec=timeout_sec)
        else:
            cmd_result = _run_orchestrator(substituted, obj["cwd"], result.executions, timeout_sec)

        log_content: Optional[str] = None
        log_local_path: Optional[str] = None
        if obj["log_path"] and obj["where"] == "target" and executor is not None and log_dir is not None:
            log_content, log_local_path = _download_log(executor, obj["log_path"], log_dir, index)

        if log_dir is not None:
            try:
                (log_dir / f"{index}.stdout").write_text(cmd_result.stdout or "", encoding="utf-8")
                (log_dir / f"{index}.stderr").write_text(cmd_result.stderr or "", encoding="utf-8")
            except Exception as e:
                logger.debug("per-command log persistence failed: %s", e)

        regex_matched: Optional[bool] = None
        failure_reason: Optional[str] = None
        if not cmd_result.success:
            failure_reason = f"exit={cmd_result.exit_code}"
        elif obj["success_regex"]:
            combined = (cmd_result.stdout or "") + "\n" + (cmd_result.stderr or "")
            if log_content:
                combined += "\n" + log_content
            regex_matched = re.search(obj["success_regex"], combined) is not None
            if not regex_matched:
                failure_reason = f"success_regex {obj['success_regex']!r} did not match output"

        result.executions.append(CommandExecution(
            index=index, where=obj["where"],
            cmd_pre_sub=obj["cmd"], cmd_redacted=redacted,
            exit_code=cmd_result.exit_code,
            stdout=cmd_result.stdout or "", stderr=cmd_result.stderr or "",
            log_content=log_content, log_local_path=log_local_path,
            regex_matched=regex_matched,
            duration_sec=time.monotonic() - start,
            failure_reason=failure_reason,
        ))

        if failure_reason:
            result.success = False
            result.failed_index = index
            result.failure_reason = failure_reason
            return result

    return result


def run_single(
    cmd_str: Optional[str],
    *,
    executor: Optional[RemoteExecutor],
    where: str = "target",
    placeholders: Optional[dict[str, str]] = None,
    secrets: Optional[Callable[[str], str]] = None,
    log_dir: Optional[Path] = None,
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
) -> CommandListResult:
    """Wrap a single command string (e.g., status_command, extraction commands)
    as a 1-element list so callers have one consistent return type."""
    if cmd_str is None or not cmd_str.strip():
        return CommandListResult()
    return run_command_list(
        [{"cmd": cmd_str, "where": where}],
        executor=executor, placeholders=placeholders,
        secrets=secrets, log_dir=log_dir, timeout_sec=timeout_sec,
    )
