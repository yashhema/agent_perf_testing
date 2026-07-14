"""Executor for agent installer command lists (non-managed flow only).

Dumb pipe: commands run verbatim on the target. No sudo injection, no
shell wrapping by this module, no string rewriting beyond placeholder
substitution. Admin is fully responsible for the `cmd` string.

(The Linux SSH executor layer applies a standard PATH export prefix
before running any command — existing infra behavior shared with the
managed package flow; not specific to this module.)

Command object shape (per GROUPED_TEST_DESIGN.md §3.1):

    {
      "cmd":                  "bash /opt/agent_scripts/install.sh",
      "where":                "target",            # "target" (default) or "orchestrator"
      "cwd":                  "/tmp",              # honored only for where=orchestrator
      "log_path":             "/var/log/install.log",  # target-only; downloaded after run
      "success_regex":        "Install OK",        # optional
      "expected_reboots":     0,                   # optional, default 0; see below
      "post_reboot_wait_sec": 300                  # optional, default 300
    }

`expected_reboots` (multi-reboot installers): when N > 0, after the
command finishes the runner loops N times calling the caller-supplied
`reboot_handler(wait_sec)` — each iteration waits for SSH/WinRM to
come back via the canonical post-revert ladder, then recreates the
executor. Subsequent commands in the list use the fresh executor.
For Windows installers that issue 2–3 reboots, set this to 2 or 3.
For long Windows boots (kernel updates), bump `post_reboot_wait_sec`
above the 300s default — 600–900 is typical.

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
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from orchestrator.infra.remote_executor import CommandResult, RemoteExecutor

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SEC = 1800
_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*(?::[a-zA-Z0-9_.-]+)?)\}")


class CommandValidationError(ValueError):
    """Raised when a command list or object is malformed."""


@dataclass
class CommandExecution:
    """Outcome of one command/script in an install/uninstall list."""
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
    # Install/uninstall steps can now be a command OR a script, with the SAME
    # env/param-dictionary injection as SingleTime/Live Action steps (the
    # placeholder + multi-reboot + log_path machinery is unchanged on top).
    kind: str = "command"                       # "command" | "script"
    injected_env: Optional[Dict[str, str]] = None  # redacted env handed to step
    executed_cmd: Optional[str] = None          # full executed cmd (command steps)
    script_path: Optional[str] = None           # saved copy of the run script
    preamble_lines: int = 0                      # injected-preamble line count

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

_KNOWN_KEYS = {"cmd", "script", "language", "where", "cwd", "log_path",
               "success_regex", "expected_reboots", "post_reboot_wait_sec",
               "on_failure"}


def _validate(obj: Any, index: int) -> dict:
    if not isinstance(obj, dict):
        raise CommandValidationError(f"command[{index}] is not an object: {obj!r}")
    has_cmd = isinstance(obj.get("cmd"), str) and bool(obj.get("cmd").strip())
    has_script = isinstance(obj.get("script"), str) and bool(obj.get("script").strip())
    if has_cmd == has_script:
        raise CommandValidationError(
            f"command[{index}] must have exactly one of 'cmd' or 'script'"
        )
    kind = "script" if has_script else "command"
    cmd = obj.get("cmd")
    where = obj.get("where", "target")
    if where not in ("target", "orchestrator"):
        raise CommandValidationError(
            f"command[{index}].where must be 'target' or 'orchestrator', got {where!r}"
        )
    language = obj.get("language")
    if kind == "script":
        if language not in _LANGS:
            raise CommandValidationError(
                f"command[{index}].language must be one of {sorted(_LANGS)} for a script step"
            )
    else:
        language = None
        # Same trap as step lists: a multi-line 'cmd' on a where='target' step
        # only runs its first line over WinRM (can exit 0 doing nothing). Force
        # a 'script' step for multi-line logic, or join with '&&'.
        if where == "target" and "\n" in (cmd or "").strip():
            raise CommandValidationError(
                f"command[{index}]: multi-line 'cmd' on a where='target' step is "
                f"unreliable (over WinRM only the first line runs; the step can exit "
                f"0 without doing anything). Use a 'script' step for multi-line logic, "
                f"or collapse it to a single line joined with '&&'."
            )
    on_failure = obj.get("on_failure", "abort")
    if on_failure not in _ON_FAILURE:
        raise CommandValidationError(
            f"command[{index}].on_failure must be 'abort' or 'continue', got {on_failure!r}"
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
    expected_reboots = obj.get("expected_reboots", 0)
    if not isinstance(expected_reboots, int) or expected_reboots < 0:
        raise CommandValidationError(
            f"command[{index}].expected_reboots must be a non-negative integer"
        )
    if expected_reboots > 0 and where != "target":
        raise CommandValidationError(
            f"command[{index}].expected_reboots is only valid when where='target'"
        )
    post_reboot_wait_sec = obj.get("post_reboot_wait_sec", 300)
    if not isinstance(post_reboot_wait_sec, int) or post_reboot_wait_sec <= 0:
        raise CommandValidationError(
            f"command[{index}].post_reboot_wait_sec must be a positive integer"
        )
    unknown = set(obj.keys()) - _KNOWN_KEYS
    if unknown:
        raise CommandValidationError(
            f"command[{index}] has unknown keys: {sorted(unknown)}"
        )
    return {"kind": kind, "cmd": cmd, "script": obj.get("script"),
            "language": language, "where": where, "cwd": cwd, "log_path": log_path,
            "success_regex": success_regex,
            "expected_reboots": expected_reboots,
            "post_reboot_wait_sec": post_reboot_wait_sec,
            "on_failure": on_failure}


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

def _prior_outputs_json(prior: list[CommandExecution]) -> str:
    return json.dumps([
        {"index": e.index, "cmd": e.cmd_redacted, "exit_code": e.exit_code,
         "stdout": e.stdout, "stderr": e.stderr, "log_content": e.log_content}
        for e in prior
    ])


def _run_orchestrator(
    cmd: str,
    cwd: Optional[str],
    prior: list[CommandExecution],
    timeout_sec: int,
    extra_env: Optional[dict] = None,
) -> CommandResult:
    """Run on orchestrator host via subprocess. cwd honored here. extra_env
    carries the injected parameter dictionary (per-key params, AGENT_PARAMS_JSON,
    MONITORED_DIRS_JSON, file_archive_url, target creds for orchestrator steps)."""
    env = os.environ.copy()
    env.update(extra_env or {})
    env["PRIOR_OUTPUTS"] = _prior_outputs_json(prior)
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
    reboot_handler: Optional[Callable[[int], RemoteExecutor]] = None,
    os_family: str = "linux",
    env: Optional[Dict[str, str]] = None,
    param_types: Optional[Dict[str, str]] = None,
    redact_values: Optional[List[str]] = None,
    target_credential: Optional[Tuple[str, str]] = None,
    target_host: Optional[str] = None,
    monitored_directories: Optional[List[str]] = None,
    file_archive_url: Optional[str] = None,
) -> CommandListResult:
    """Execute an install/uninstall list. Each entry is a command OR a script
    (cmd XOR script + language), on target or orchestrator. Stops on the first
    on_failure='abort' failure; on_failure='continue' records and proceeds.

    Two parameter systems apply together:
    - {placeholder}/{secret:*} substitution into the cmd/script body (package
      paths, secrets) — unchanged from before.
    - the SAME env/param dictionary as SingleTime/Live Action: per-key params +
      AGENT_PARAMS_JSON (via `env`), MONITORED_DIRS_JSON (`monitored_directories`),
      `file_archive_url`, and — for where=orchestrator steps only — target_host
      + winrm/linux creds (so an orchestrator script can reach the target).
      Script steps additionally get a typed language preamble built from
      `param_types`; secrets in `redact_values` are masked from output.

    Install-specific behaviour is retained:
    - `where=orchestrator` commands run as subprocess with `cwd` honored and
      `PRIOR_OUTPUTS` carrying earlier outputs.
    - `log_path` (target-only) is downloaded after each step.
    - `success_regex` applied to stdout+stderr+log_content.
    - `expected_reboots` (N>0): calls `reboot_handler(post_reboot_wait_sec)` N
      times, recreating the executor; subsequent steps use the new one.
    """
    result = CommandListResult()
    if not commands:
        return result

    placeholders = placeholders or {}
    env = dict(env or {})
    if monitored_directories:
        env[MONITORED_DIRS_ENV] = json.dumps(list(monitored_directories))
    if file_archive_url:
        env[FILE_ARCHIVE_URL_ENV] = file_archive_url
    # target_host (the host address) is NOT a secret and is useful to BOTH
    # target and orchestrator steps, so it goes in the base env (available
    # everywhere as env var + {placeholder}). Only the CREDENTIALS stay
    # orchestrator-only (via cred_env below) — we never ship the connection
    # user/password to the target itself.
    if target_host:
        env["target_host"] = str(target_host)
    param_types = param_types or {}
    redact_values = list(redact_values or [])
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)

    # Credentials for orchestrator-side steps only (password redacted).
    cred_env, cred_types, cred_redact = _orchestrator_credential_env(
        os_family, target_credential, target_host)
    if cred_redact:
        redact_values = redact_values + cred_redact

    normalized = [_validate(obj, i) for i, obj in enumerate(commands)]

    for index, obj in enumerate(normalized):
        start = time.monotonic()
        kind = obj["kind"]
        where = obj["where"]
        is_orch = (where == "orchestrator")
        # Only orchestrator steps see the target creds/host.
        step_env = {**env, **cred_env} if (is_orch and cred_env) else env
        step_types = ({**param_types, **cred_types}
                      if (is_orch and cred_types) else param_types)

        body = obj["cmd"] if kind == "command" else obj["script"]
        if kind == "command":
            # {placeholder} substitution applies to COMMAND bodies only. Injected
            # runtime values resolve as {name} too (step_env merged in), so both
            # {target_host} and {agent_package} work. step_env is context-aware
            # (target steps omit creds/host). Secrets pulled in via a placeholder
            # are masked from all logs/saved copies via redact_values.
            try:
                substituted, redacted = _substitute(
                    body, {**placeholders, **step_env}, secrets)
            except CommandValidationError as e:
                result.success = False
                result.failed_index = index
                result.failure_reason = str(e)
                return result
        else:
            # SCRIPT bodies are NEVER placeholder-substituted — script source
            # legitimately contains { } (f-strings, dicts, format specs, e.g.
            # `{exc}`), which would otherwise be misread as placeholders. Scripts
            # receive EVERY value via the environment + the typed preamble. Make
            # the install placeholders (agent_package etc.) available to scripts
            # as env vars too, alongside the injected runtime dictionary.
            substituted = body
            redacted = body
            step_env = {**placeholders, **step_env}

        # Visibility (redacted): the injected env + the actual executed command.
        redacted_env = {k: _redact(str(v), redact_values)
                        for k, v in step_env.items()}
        executed_cmd: Optional[str] = None
        if kind == "command":
            if is_orch:
                executed_cmd = _redact(substituted, redact_values)
            else:
                _pfx = _target_env_prefix(os_family, step_env)
                executed_cmd = _redact(f"{_pfx}{substituted}", redact_values)
        logger.info("command[%d] where=%s kind=%s injected_env=%s",
                    index, where, kind, redacted_env)
        if executed_cmd is not None:
            logger.info("command[%d] executed_cmd: %s", index, executed_cmd)

        script_path: Optional[str] = None
        preamble_lines = 0
        full: Optional[str] = None

        if where == "target":
            if executor is None:
                result.success = False
                result.failed_index = index
                result.failure_reason = (
                    f"command[{index}] has where='target' but no RemoteExecutor provided"
                )
                return result
            try:
                if kind == "command":
                    prefix = _target_env_prefix(os_family, step_env)
                    cmd_result = executor.execute(f"{prefix}{substituted}",
                                                  timeout_sec=timeout_sec)
                else:
                    preamble = _build_preamble(obj["language"], step_types)
                    preamble_lines = preamble.count("\n")
                    full = preamble + substituted
                    cmd_result = _run_target_script(
                        executor, full, obj["language"], os_family,
                        step_env, index, timeout_sec)
            except Exception:
                # A reboot-triggering step may drop the connection mid-call
                # (e.g. Restart-Computer -Force). Treat as the first expected
                # reboot; the reboot_handler loop below absorbs the disconnect.
                if obj["expected_reboots"] > 0 and reboot_handler is not None:
                    logger.info(
                        "command[%d] connection lost mid-call; treating as "
                        "the first of %d expected reboots",
                        index, obj["expected_reboots"],
                    )
                    cmd_result = CommandResult(
                        exit_code=0,
                        stdout="<connection dropped during reboot>",
                        stderr="",
                    )
                else:
                    raise
        else:
            if kind == "command":
                cmd_result = _run_orchestrator(
                    substituted, obj["cwd"], result.executions, timeout_sec,
                    extra_env=step_env)
            else:
                preamble = _build_preamble(obj["language"], step_types)
                preamble_lines = preamble.count("\n")
                full = preamble + substituted
                orch_env = {**step_env,
                            "PRIOR_OUTPUTS": _prior_outputs_json(result.executions)}
                cmd_result = _run_orchestrator_script(
                    full, obj["language"], orch_env, timeout_sec)

        log_content: Optional[str] = None
        log_local_path: Optional[str] = None
        if obj["log_path"] and where == "target" and executor is not None and log_dir is not None:
            log_content, log_local_path = _download_log(executor, obj["log_path"], log_dir, index)

        stdout = _redact(cmd_result.stdout or "", redact_values)
        stderr = _redact(cmd_result.stderr or "", redact_values)

        if log_dir is not None:
            try:
                (log_dir / f"{index}.stdout").write_text(stdout, encoding="utf-8")
                (log_dir / f"{index}.stderr").write_text(stderr, encoding="utf-8")
            except Exception as e:
                logger.debug("per-command log persistence failed: %s", e)
            # Save a copy of the exact script that ran (preamble + body) so
            # traceback line numbers are inspectable.
            if kind == "script" and full is not None:
                try:
                    effective_os = _orchestrator_os() if is_orch else os_family
                    _, ext = _interp_and_ext(obj["language"], effective_os)
                except Exception:  # noqa: BLE001
                    ext = ".txt"
                try:
                    sp = log_dir / f"{index}.script{ext}"
                    # Redact secrets that a {placeholder} may have inlined into
                    # the body, so they don't land on disk. _redact preserves
                    # line count, so traceback line mapping still holds.
                    sp.write_text(_redact(full, redact_values), encoding="utf-8")
                    script_path = str(sp)
                except Exception as e:  # noqa: BLE001
                    logger.debug("step script persistence failed: %s", e)

        # success_regex runs against RAW output (redaction could remove a match).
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
            index=index, where=where, kind=kind,
            cmd_pre_sub=body,
            cmd_redacted=(_redact(redacted, redact_values) if kind == "command"
                          else f"<{obj['language']} script>"),
            exit_code=cmd_result.exit_code,
            stdout=stdout, stderr=stderr,
            log_content=log_content, log_local_path=log_local_path,
            regex_matched=regex_matched,
            duration_sec=time.monotonic() - start,
            failure_reason=failure_reason,
            injected_env=redacted_env, executed_cmd=executed_cmd,
            script_path=script_path, preamble_lines=preamble_lines,
        ))

        if failure_reason:
            # Surface WHY inline in the orchestrator log (not just the saved
            # step files), so a failed install/uninstall step is diagnosable
            # without digging. stdout/stderr are already redacted.
            logger.error(
                "command[%d] FAILED (%s) where=%s kind=%s exit=%d%s\n"
                "--- stdout ---\n%s\n--- stderr ---\n%s",
                index, failure_reason, where, kind, cmd_result.exit_code,
                (f" script={script_path}" if script_path else ""),
                stdout or "(empty)", stderr or "(empty)",
            )
            if obj["on_failure"] == "abort":
                result.success = False
                result.failed_index = index
                result.failure_reason = failure_reason
                return result
            logger.warning("command[%d] on_failure=continue; proceeding past failure", index)
            continue  # do not run reboot handling for a failed step
        logger.info("command[%d] exit=%d ok (%.2fs)", index, cmd_result.exit_code,
                    result.executions[-1].duration_sec)

        # Multi-reboot: wait through the expected number of reboots before
        # running the next command. Each iteration recreates the executor.
        n = obj["expected_reboots"]
        if n > 0:
            if reboot_handler is None:
                result.success = False
                result.failed_index = index
                result.failure_reason = (
                    f"command[{index}] has expected_reboots={n} but caller "
                    f"provided no reboot_handler"
                )
                return result
            wait_sec = obj["post_reboot_wait_sec"]
            for i in range(n):
                logger.info(
                    "command[%d] expected reboot %d/%d (wait_sec=%d)",
                    index, i + 1, n, wait_sec,
                )
                try:
                    executor = reboot_handler(wait_sec)
                except Exception as e:
                    result.success = False
                    result.failed_index = index
                    result.failure_reason = (
                        f"reboot {i + 1}/{n} after command[{index}] failed: {e}"
                    )
                    return result

    # Any on_failure='continue' failures still mark the run failed, but we ran
    # every step. Report the first failure for diagnostics.
    failed = [e for e in result.executions if not e.success]
    if failed:
        result.success = False
        result.failed_index = failed[0].index
        result.failure_reason = failed[0].failure_reason
    return result


def validate_command_list(commands: Any) -> None:
    """Validate an install_command / uninstall_command list shape without
    executing. Raises CommandValidationError on a bad shape. None/empty is OK
    (uninstall_command is optional)."""
    if commands is None:
        return
    if not isinstance(commands, list):
        raise CommandValidationError("command list must be a list")
    for i, obj in enumerate(commands):
        _validate(obj, i)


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


# ===========================================================================
# Step list — SingleTime Setup / Live Action
# (AGENT_SETUP_AND_LIVE_ACTION_DESIGN.md §4.0/§6)
#
# A "step" is a command one-liner OR a pasted script, runs on target or
# orchestrator, has its own success_regex and on_failure policy. Per-agent
# parameters are injected as environment variables (per-key + the combined
# AGENT_PARAMS_JSON); script steps get a generated language preamble that
# maps those env vars into native, typed variables. Secret values are
# redacted from all captured output.
# ===========================================================================

_STEP_KNOWN_KEYS = {"cmd", "script", "language", "where", "success_regex",
                    "timeout_sec", "on_failure"}
_LANGS = {"python", "bash", "powershell"}
_ON_FAILURE = {"abort", "continue"}


@dataclass
class StepExecution:
    index: int
    kind: str                        # "command" | "script"
    where: str
    label: str                       # the cmd (redacted) or "<lang> script"
    exit_code: int
    stdout: str
    stderr: str
    regex_matched: Optional[bool]
    on_failure: str
    duration_sec: float
    failure_reason: Optional[str] = None
    # Diagnostics (script steps only). script_path = an inspectable copy of the
    # exact combined script (preamble + operator body) saved next to the step
    # logs; byte-identical to what executed, so traceback line numbers line up
    # with it. preamble_lines = how many leading lines the injected preamble
    # occupies, so a file line L maps to operator-script line (L - preamble_lines).
    script_path: Optional[str] = None
    preamble_lines: int = 0
    # Visibility into what was injected/run for this step (both redacted).
    # injected_env = the env map handed to the step (per-key params,
    # AGENT_PARAMS_JSON, MONITORED_DIRS_JSON, file_archive_url, and — for
    # orchestrator steps — target_host/creds). executed_cmd = the actual command
    # line that ran for a command step, INCLUDING the `set "K=V"&&`/`export`
    # env prefix for target steps (None for script steps; see script_path).
    injected_env: Optional[Dict[str, str]] = None
    executed_cmd: Optional[str] = None

    @property
    def success(self) -> bool:
        return self.failure_reason is None


@dataclass
class StepListResult:
    executions: List[StepExecution] = field(default_factory=list)
    success: bool = True
    failed_index: Optional[int] = None
    failure_reason: Optional[str] = None


def _orchestrator_os() -> str:
    return "windows" if os.name == "nt" else "linux"


def _validate_step(obj: Any, index: int) -> dict:
    if not isinstance(obj, dict):
        raise CommandValidationError(f"step[{index}] is not an object: {obj!r}")
    has_cmd = bool(obj.get("cmd"))
    has_script = bool(obj.get("script"))
    if has_cmd == has_script:
        raise CommandValidationError(
            f"step[{index}] must have exactly one of 'cmd' or 'script'"
        )
    where = obj.get("where", "target")
    if where not in ("target", "orchestrator"):
        raise CommandValidationError(
            f"step[{index}].where must be 'target' or 'orchestrator', got {where!r}"
        )
    # A multi-line 'cmd' on a where='target' step is a silent trap: over WinRM
    # (run_cmd -> WinRS cmd.exe) only the FIRST physical line runs, so the step
    # can exit 0 having done nothing (curl/extract/etc. on later lines never
    # execute). Force operators to use a 'script' step (whole body is uploaded
    # and run by an interpreter) or collapse the logic onto one line with '&&'.
    if has_cmd and where == "target" and "\n" in (obj.get("cmd") or "").strip():
        raise CommandValidationError(
            f"step[{index}]: multi-line 'cmd' on a where='target' step is unreliable "
            f"(over WinRM only the first line runs; the step can exit 0 without "
            f"doing anything). Use a 'script' step for multi-line logic, or collapse "
            f"it to a single line joined with '&&'."
        )
    language = obj.get("language")
    if has_script:
        if language not in _LANGS:
            raise CommandValidationError(
                f"step[{index}].language must be one of {sorted(_LANGS)} for a script step"
            )
    success_regex = obj.get("success_regex")
    if success_regex is not None:
        if not isinstance(success_regex, str):
            raise CommandValidationError(f"step[{index}].success_regex must be a string or null")
        try:
            re.compile(success_regex)
        except re.error as e:
            raise CommandValidationError(
                f"step[{index}].success_regex is not a valid regex: {e}"
            )
    on_failure = obj.get("on_failure", "abort")
    if on_failure not in _ON_FAILURE:
        raise CommandValidationError(
            f"step[{index}].on_failure must be 'abort' or 'continue', got {on_failure!r}"
        )
    timeout_sec = obj.get("timeout_sec")
    if timeout_sec is not None and (not isinstance(timeout_sec, int) or timeout_sec <= 0):
        raise CommandValidationError(f"step[{index}].timeout_sec must be a positive integer or null")
    unknown = set(obj.keys()) - _STEP_KNOWN_KEYS
    if unknown:
        raise CommandValidationError(f"step[{index}] has unknown keys: {sorted(unknown)}")
    return {
        "kind": "script" if has_script else "command",
        "cmd": obj.get("cmd"),
        "script": obj.get("script"),
        "language": language,
        "where": where,
        "success_regex": success_regex,
        "on_failure": on_failure,
        "timeout_sec": timeout_sec,
    }


def _build_preamble(language: str, param_types: Dict[str, str]) -> str:
    """Generate a language preamble that reads each parameter from the
    environment into a native, typed variable. bash needs none (env is
    already present).

    For python the preamble ALWAYS begins with `from __future__ import
    annotations` (even when there are no params) so operator scripts may use
    modern annotation syntax (`list[str]`, `dict[...]`, `X | Y`) even when the
    orchestrator/target runs an older python (<3.9): annotations become lazy
    strings and are never evaluated at runtime. It must be the file's first
    statement, which is exactly why it has to live in the generated preamble —
    an operator can't place it above the preamble themselves."""
    param_types = param_types or {}
    if language == "python":
        lines = ["from __future__ import annotations",
                 "import os as _os, json as _json"]
        for key, dt in param_types.items():
            if dt == "int":
                lines.append(f'{key} = int(_os.environ["{key}"]) if _os.environ.get("{key}", "") != "" else None')
            elif dt == "float":
                lines.append(f'{key} = float(_os.environ["{key}"]) if _os.environ.get("{key}", "") != "" else None')
            elif dt == "bool":
                lines.append(f'{key} = _os.environ.get("{key}", "").strip().lower() in ("true","1","yes","on")')
            else:
                lines.append(f'{key} = _os.environ.get("{key}")')
        return "\n".join(lines) + "\n# ---- operator script below ----\n"
    if language == "powershell":
        if not param_types:
            return ""
        lines = []
        for key, dt in param_types.items():
            if dt == "int":
                lines.append(f'[int]${key} = $env:{key}')
            elif dt == "float":
                lines.append(f'[double]${key} = $env:{key}')
            elif dt == "bool":
                lines.append(f'${key} = @("true","1","yes","on") -contains ($env:{key}).ToString().ToLower()')
            else:
                lines.append(f'${key} = $env:{key}')
        return "\n".join(lines) + "\n# ---- operator script below ----\n"
    # bash and anything else: values already in the environment
    return ""


def _interp_and_ext(language: str, effective_os: str) -> tuple:
    """Return (interpreter_command_str, file_extension) for a script step."""
    if language == "python":
        interp = "python" if effective_os == "windows" else "python3"
        return interp, ".py"
    if language == "bash":
        return "bash", ".sh"
    if language == "powershell":
        interp = ("powershell -ExecutionPolicy Bypass -File"
                  if effective_os == "windows" else "pwsh -File")
        return interp, ".ps1"
    raise CommandValidationError(f"no interpreter for language {language!r}")


def _sh_single_quote(v: str) -> str:
    return "'" + v.replace("'", "'\\''") + "'"


def _target_env_prefix(os_family: str, env: Dict[str, str]) -> str:
    """Shell prefix that sets env vars for a target command/interpreter."""
    if not env:
        return ""
    if os_family == "windows":
        # cmd.exe: `set "K=V"&& ...`
        return "".join(f'set "{k}={v}"&& ' for k, v in env.items())
    # linux/unix bash: `export K='V'; ...`
    return "".join(f"export {k}={_sh_single_quote(v)}; " for k, v in env.items())


def _redact(text: str, values: List[str]) -> str:
    if not text or not values:
        return text or ""
    for v in values:
        if v:
            text = text.replace(v, "<redacted>")
    return text


def _run_orchestrator_with_env(cmd: str, env: Dict[str, str],
                               cwd: Optional[str], timeout_sec: int) -> CommandResult:
    full_env = os.environ.copy()
    full_env.update(env or {})
    try:
        proc = subprocess.run(cmd, shell=True, cwd=cwd, env=full_env,
                              capture_output=True, text=True, timeout=timeout_sec)
        return CommandResult(exit_code=proc.returncode,
                             stdout=proc.stdout or "", stderr=proc.stderr or "")
    except subprocess.TimeoutExpired:
        return CommandResult(exit_code=124, stdout="", stderr=f"timeout after {timeout_sec}s")


def _run_orchestrator_script(full_script: str, language: str, env: Dict[str, str],
                             timeout_sec: int) -> CommandResult:
    interp, ext = _interp_and_ext(language, _orchestrator_os())
    # where=orchestrator python steps must run under the SAME interpreter as the
    # orchestrator service (sys.executable), NOT a bare `python3` on PATH. On the
    # host `python3` is often an old system python (e.g. 3.6.8) that lacks
    # `from __future__ import annotations` / PEP 585 generics, while the service
    # runs a modern python (e.g. 3.11). Other languages keep their PATH interp.
    if language == "python":
        argv0 = [sys.executable]
    else:
        argv0 = interp.split()
    full_env = os.environ.copy()
    full_env.update(env or {})
    tmp = tempfile.NamedTemporaryFile("w", suffix=ext, delete=False, encoding="utf-8")
    try:
        tmp.write(full_script)
        tmp.close()
        argv = argv0 + [tmp.name]
        proc = subprocess.run(argv, env=full_env, capture_output=True,
                              text=True, timeout=timeout_sec)
        return CommandResult(exit_code=proc.returncode,
                             stdout=proc.stdout or "", stderr=proc.stderr or "")
    except subprocess.TimeoutExpired:
        return CommandResult(exit_code=124, stdout="", stderr=f"timeout after {timeout_sec}s")
    finally:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass


def _run_target_script(executor: RemoteExecutor, full_script: str, language: str,
                       os_family: str, env: Dict[str, str], index: int,
                       timeout_sec: int) -> CommandResult:
    interp, ext = _interp_and_ext(language, os_family)
    if os_family == "windows":
        remote = f"C:\\Windows\\Temp\\agent_step_{index}{ext}"
    else:
        remote = f"/tmp/agent_step_{index}{ext}"
    local = tempfile.NamedTemporaryFile("w", suffix=ext, delete=False, encoding="utf-8")
    try:
        local.write(full_script)
        local.close()
        executor.upload(local.name, remote)
    finally:
        try:
            os.unlink(local.name)
        except OSError:
            pass
    prefix = _target_env_prefix(os_family, env)
    return executor.execute(f"{prefix}{interp} {remote}", timeout_sec=timeout_sec)


# Reserved parameter keys auto-injected ONLY for where=orchestrator steps, so an
# orchestrator-side script can reach the target. NOT stored in the dictionary;
# resolved per-run from the target server's credentials. The param store rejects
# these as user datakeys (config/agent_parameters.py RESERVED_DATAKEYS).
RESERVED_ORCH_KEYS = ("target_host", "winrmuser", "winrmpassword",
                      "linuxuser", "linuxpassword")

# Env var carrying the agent's monitored directories (the dirs a file-watching
# agent like CTE/PKWare watches — the SAME paths the emulator writes its file
# workload into). Injected into BOTH target and orchestrator steps as a JSON
# array string, so a SingleTime/Live Action script can read & json.loads it
# (mirrors the AGENT_PARAMS_JSON convention). Also reserved as a datakey.
MONITORED_DIRS_ENV = "MONITORED_DIRS_JSON"

# Injected into BOTH target and orchestrator steps as the env var
# `file_archive_url` — the URL a SingleTime/Live Action script can curl to fetch
# the emulator source-file bundle (the normal/confidential text files the file
# workload uses), served by the orchestrator at FILE_BUNDLE_PATH. Reserved as a
# datakey so a user param can't shadow it.
FILE_ARCHIVE_URL_ENV = "file_archive_url"
FILE_BUNDLE_PATH = "/api/file-bundle.zip"


def _local_orchestrator_url() -> str:
    """Best-effort URL of THIS orchestrator (for callers without one)."""
    import socket
    host = socket.gethostname()
    try:
        ip = socket.gethostbyname(host)
    except socket.gaierror:
        ip = "127.0.0.1"
    return f"http://{ip}:8000"


def make_file_archive_url(orchestrator_url: Optional[str] = None) -> str:
    """Build file_archive_url from an orchestrator base URL (or the local one)."""
    base = (orchestrator_url or _local_orchestrator_url()).rstrip("/")
    return base + FILE_BUNDLE_PATH


def _orchestrator_credential_env(
    os_family: str,
    target_credential: Optional[Tuple[str, str]],
    target_host: Optional[str],
) -> Tuple[Dict[str, str], Dict[str, str], List[str]]:
    """Build (env, types, redact) of target-connection variables exposed to
    where=orchestrator steps. `target_credential` is (username, password) or
    None; `target_host` is the target IP/hostname or None. Windows targets get
    winrmuser/winrmpassword, others linuxuser/linuxpassword; target_host is
    added whenever a host is supplied. The password is returned for redaction."""
    env: Dict[str, str] = {}
    redact: List[str] = []
    if target_host:
        env["target_host"] = str(target_host)
    if target_credential:
        user, pw = target_credential
        if os_family == "windows":
            env["winrmuser"] = user or ""
            env["winrmpassword"] = pw or ""
        else:
            env["linuxuser"] = user or ""
            env["linuxpassword"] = pw or ""
        if pw:
            redact.append(pw)
    types = {k: "string" for k in env}
    return env, types, redact


def run_step_list(
    steps: Optional[List[dict]],
    *,
    executor: Optional[RemoteExecutor],
    os_family: str,
    env: Optional[Dict[str, str]] = None,
    param_types: Optional[Dict[str, str]] = None,
    redact_values: Optional[List[str]] = None,
    log_dir: Optional[Path] = None,
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
    target_credential: Optional[Tuple[str, str]] = None,
    target_host: Optional[str] = None,
    monitored_directories: Optional[List[str]] = None,
    file_archive_url: Optional[str] = None,
) -> StepListResult:
    """Execute a SingleTime Setup / Live Action step list.

    - env: per-key environment map (string values) injected into every step;
      typically includes AGENT_PARAMS_JSON.
    - param_types: {datakey: datatype} used to build the script preamble.
    - os_family: the TARGET OS ('linux'/'windows'); orchestrator steps use the
      orchestrator host's own OS.
    - redact_values: secret strings masked in all captured output.
    - target_credential/target_host: the target's connection creds + host.
      Exposed ONLY to where=orchestrator steps (so an orchestrator-side script
      can reach the target) as target_host + winrmuser/winrmpassword (Windows)
      or linuxuser/linuxpassword (other). The password is always redacted from
      output regardless of step location; target steps never receive them.
    - monitored_directories: the agent's watched dirs (CTE/PKWare etc.) — the
      same paths the emulator writes its file workload into. Injected into
      BOTH target and orchestrator steps as MONITORED_DIRS_JSON (a JSON array
      string); scripts json.loads it (like AGENT_PARAMS_JSON). Omitted when the
      list is empty (non-file agent).
    - on_failure per step: 'abort' stops the list (fail); 'continue' records
      the failure and proceeds.
    """
    result = StepListResult()
    if not steps:
        return result
    env = dict(env or {})
    if monitored_directories:
        env[MONITORED_DIRS_ENV] = json.dumps(list(monitored_directories))
    if file_archive_url:
        env[FILE_ARCHIVE_URL_ENV] = file_archive_url
    # target_host (host address, non-secret) available to BOTH target and
    # orchestrator steps; only the credentials stay orchestrator-only.
    if target_host:
        env["target_host"] = str(target_host)
    param_types = param_types or {}
    redact_values = redact_values or []
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)

    # Target-connection vars for orchestrator-side steps. Injected per-step
    # (only when where=orchestrator); password redacted from ALL output.
    cred_env, cred_types, cred_redact = _orchestrator_credential_env(
        os_family, target_credential, target_host)
    if cred_redact:
        redact_values = list(redact_values) + cred_redact

    normalized = [_validate_step(obj, i) for i, obj in enumerate(steps)]

    for index, st in enumerate(normalized):
        start = time.monotonic()
        step_timeout = st["timeout_sec"] or timeout_sec
        where = st["where"]
        is_orch = (where == "orchestrator")
        # Only orchestrator steps see the target creds/host.
        step_env = {**env, **cred_env} if (is_orch and cred_env) else env
        step_types = ({**param_types, **cred_types}
                      if (is_orch and cred_types) else param_types)
        label = (f"<{st['language']} script>" if st["kind"] == "script"
                 else _redact(st["cmd"], redact_values))

        # Visibility: the injected env (redacted) and, for command steps, the
        # exact command line that will run (with the env prefix for target
        # steps). Logged for prod orchestrator runs and carried on the
        # StepExecution so the verifier can render it too.
        redacted_env = {k: _redact(str(v), redact_values)
                        for k, v in step_env.items()}
        executed_cmd: Optional[str] = None
        if st["kind"] == "command":
            if is_orch:
                executed_cmd = _redact(st["cmd"], redact_values)
            else:
                _pfx = _target_env_prefix(os_family, step_env)
                executed_cmd = _redact(f"{_pfx}{st['cmd']}", redact_values)
        logger.info("step[%d] where=%s kind=%s injected_env=%s",
                    index, where, st["kind"], redacted_env)
        if executed_cmd is not None:
            logger.info("step[%d] executed_cmd: %s", index, executed_cmd)

        # Script-step diagnostics (set in the script branch below). Execution is
        # unchanged — these only feed the renderer so a traceback line maps to
        # the operator's own script line.
        script_path: Optional[str] = None
        preamble_lines = 0

        try:
            if st["kind"] == "command":
                if is_orch:
                    res = _run_orchestrator_with_env(st["cmd"], step_env, None, step_timeout)
                else:
                    if executor is None:
                        raise CommandValidationError(
                            f"step[{index}] where='target' but no executor provided")
                    prefix = _target_env_prefix(os_family, step_env)
                    res = executor.execute(f"{prefix}{st['cmd']}", timeout_sec=step_timeout)
            else:  # script
                preamble = _build_preamble(st["language"], step_types)
                preamble_lines = preamble.count("\n")
                full = preamble + (st["script"] or "")
                if is_orch:
                    res = _run_orchestrator_script(full, st["language"], step_env, step_timeout)
                else:
                    if executor is None:
                        raise CommandValidationError(
                            f"step[{index}] where='target' but no executor provided")
                    res = _run_target_script(executor, full, st["language"],
                                             os_family, step_env, index, step_timeout)
        except Exception as e:  # noqa: BLE001 — capture as step failure
            res = CommandResult(exit_code=1, stdout="", stderr=str(e))

        stdout = _redact(res.stdout or "", redact_values)
        stderr = _redact(res.stderr or "", redact_values)

        if log_dir is not None:
            try:
                (log_dir / f"{index}.stdout").write_text(stdout, encoding="utf-8")
                (log_dir / f"{index}.stderr").write_text(stderr, encoding="utf-8")
            except Exception as e:  # noqa: BLE001
                logger.debug("step log persistence failed: %s", e)
            # Save a byte-identical copy of the exact script that ran (preamble
            # + operator body) so traceback line numbers are inspectable. The
            # script embeds no secrets — values come from the environment at
            # runtime — so no redaction is needed. Guarded like the logs above.
            if st["kind"] == "script":
                try:
                    effective_os = _orchestrator_os() if is_orch else os_family
                    _, ext = _interp_and_ext(st["language"], effective_os)
                except Exception:  # noqa: BLE001 — unknown language, fall back
                    ext = ".txt"
                try:
                    sp = log_dir / f"{index}.script{ext}"
                    sp.write_text(full, encoding="utf-8")
                    script_path = str(sp)
                except Exception as e:  # noqa: BLE001
                    logger.debug("step script persistence failed: %s", e)

        regex_matched: Optional[bool] = None
        failure_reason: Optional[str] = None
        if not res.success:
            failure_reason = f"exit={res.exit_code}"
        elif st["success_regex"]:
            combined = stdout + "\n" + stderr
            regex_matched = re.search(st["success_regex"], combined) is not None
            if not regex_matched:
                failure_reason = f"success_regex {st['success_regex']!r} did not match output"

        result.executions.append(StepExecution(
            index=index, kind=st["kind"], where=where, label=label,
            exit_code=res.exit_code, stdout=stdout, stderr=stderr,
            regex_matched=regex_matched, on_failure=st["on_failure"],
            duration_sec=time.monotonic() - start, failure_reason=failure_reason,
            script_path=script_path, preamble_lines=preamble_lines,
            injected_env=redacted_env, executed_cmd=executed_cmd,
        ))

        if failure_reason:
            # Surface WHY inline (stdout/stderr already redacted) so a failed
            # SingleTime/Live Action step is diagnosable from the log directly.
            logger.error(
                "step[%d] FAILED (%s) where=%s kind=%s exit=%d%s\n"
                "--- stdout ---\n%s\n--- stderr ---\n%s",
                index, failure_reason, where, st["kind"], res.exit_code,
                (f" script={script_path}" if script_path else ""),
                stdout or "(empty)", stderr or "(empty)",
            )
            if st["on_failure"] == "abort":
                result.success = False
                result.failed_index = index
                result.failure_reason = failure_reason
                return result
            logger.warning("step[%d] on_failure=continue; proceeding past failure", index)

    # Any continue-mode failures still mark the overall run as failed, but we
    # ran every step. Report the first failed index for diagnostics.
    failed = [e for e in result.executions if not e.success]
    if failed:
        result.success = False
        result.failed_index = failed[0].index
        result.failure_reason = (f"{len(failed)} step(s) failed "
                                 f"(on_failure=continue): "
                                 f"{failed[0].failure_reason}")
    return result


# ---------------------------------------------------------------------------
# Persist-time validators (no execution) — reused by the API + UI mirror
# ---------------------------------------------------------------------------
def validate_steps(steps: Any) -> None:
    """Validate a step list shape without executing. Raises on error."""
    if steps is None:
        return
    if not isinstance(steps, list):
        raise CommandValidationError("steps must be a list")
    for i, obj in enumerate(steps):
        _validate_step(obj, i)


def validate_singletime_setup(cfg: Any) -> None:
    if cfg is None:
        return
    if not isinstance(cfg, dict):
        raise CommandValidationError("singletime_setup must be an object")
    extra = set(cfg) - {"steps"}
    if extra:
        raise CommandValidationError(f"singletime_setup has unknown keys: {sorted(extra)}")
    validate_steps(cfg.get("steps"))


def validate_agent_startup(cfg: Any) -> None:
    """Validate the Agent Startup section. Same shape as singletime_setup
    ({"steps": [<step>...]}); its steps run on the target after each snapshot
    revert to start the agent before the load test."""
    if cfg is None:
        return
    if not isinstance(cfg, dict):
        raise CommandValidationError("agent_startup must be an object")
    extra = set(cfg) - {"steps"}
    if extra:
        raise CommandValidationError(f"agent_startup has unknown keys: {sorted(extra)}")
    validate_steps(cfg.get("steps"))


def validate_post_run_step(cfg: Any) -> dict:
    """Validate the Post-Test Report step. It is a SINGLE step dict (command or
    pasted script) that runs on the orchestrator after the load test and prints
    a JSON object on stdout. `where` is forced to 'orchestrator' (the step calls
    out to the agent/management API from the orchestrator, not on the target).

    Returns the normalized step dict (where set to 'orchestrator'). Raises
    CommandValidationError on a bad shape. None is allowed (no report)."""
    if cfg is None:
        return None
    if not isinstance(cfg, dict):
        raise CommandValidationError("post_run_step must be an object (a single step)")
    step = dict(cfg)
    where = step.get("where")
    if where is None:
        step["where"] = "orchestrator"
    elif where != "orchestrator":
        raise CommandValidationError(
            "post_run_step.where must be 'orchestrator' — it runs on the "
            "orchestrator after the test (omit it to default to orchestrator)"
        )
    # Validate shape; return the RAW (validated) step, not the normalized dict —
    # _validate_step's output carries a 'kind' key that run_step_list's own
    # validation would later reject as unknown.
    _validate_step(step, 0)
    return step


def validate_live_action(cfg: Any) -> None:
    if cfg is None:
        return
    if not isinstance(cfg, dict):
        raise CommandValidationError("live_action must be an object")
    extra = set(cfg) - {"number_of_cycles", "wait_time_sec", "steps"}
    if extra:
        raise CommandValidationError(f"live_action has unknown keys: {sorted(extra)}")
    n = cfg.get("number_of_cycles", 1)
    if not isinstance(n, int) or n < 1:
        raise CommandValidationError("live_action.number_of_cycles must be an integer >= 1")
    w = cfg.get("wait_time_sec", 0)
    if not isinstance(w, (int, float)) or w < 0:
        raise CommandValidationError("live_action.wait_time_sec must be a number >= 0")
    validate_steps(cfg.get("steps"))


def run_live_action(
    config: Optional[dict],
    *,
    executor: Optional[RemoteExecutor],
    os_family: str,
    env: Optional[Dict[str, str]] = None,
    param_types: Optional[Dict[str, str]] = None,
    redact_values: Optional[List[str]] = None,
    log_dir: Optional[Path] = None,
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
    sleep: Callable[[float], None] = time.sleep,
    stop_check: Optional[Callable[[], bool]] = None,
    target_credential: Optional[Tuple[str, str]] = None,
    target_host: Optional[str] = None,
    monitored_directories: Optional[List[str]] = None,
    file_archive_url: Optional[str] = None,
) -> List[StepListResult]:
    """Run a Live Action config: repeat its step list `number_of_cycles`
    times with `wait_time_sec` between cycles.

    - `stop_check`, if given, is polled before each cycle; returning True
      stops the loop early (used so a caller can bound the action).
    - A cycle that fails on an `abort` step stops the whole action; a
      `continue`-only failure proceeds to the next cycle.
    Returns one StepListResult per cycle actually run.
    """
    if not config:
        return []
    cycles = int(config.get("number_of_cycles", 1))
    wait = config.get("wait_time_sec", 0)
    steps = config.get("steps") or []
    results: List[StepListResult] = []
    for c in range(cycles):
        if stop_check and stop_check():
            logger.info("live action stopped early before cycle %d/%d", c + 1, cycles)
            break
        cycle_log = (log_dir / f"cycle{c + 1}") if log_dir else None
        r = run_step_list(steps, executor=executor, os_family=os_family, env=env,
                          param_types=param_types, redact_values=redact_values,
                          log_dir=cycle_log, timeout_sec=timeout_sec,
                          target_credential=target_credential, target_host=target_host,
                          monitored_directories=monitored_directories,
                          file_archive_url=file_archive_url)
        results.append(r)
        if not r.success and any(
            (not e.success and e.on_failure == "abort") for e in r.executions
        ):
            logger.warning("live action cycle %d/%d hit an abort failure; stopping",
                           c + 1, cycles)
            break
        if c < cycles - 1:
            sleep(wait)
    return results
