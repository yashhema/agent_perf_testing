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

_KNOWN_KEYS = {"cmd", "where", "cwd", "log_path", "success_regex",
               "expected_reboots", "post_reboot_wait_sec"}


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
    return {"cmd": cmd, "where": where, "cwd": cwd, "log_path": log_path,
            "success_regex": success_regex,
            "expected_reboots": expected_reboots,
            "post_reboot_wait_sec": post_reboot_wait_sec}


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
    reboot_handler: Optional[Callable[[int], RemoteExecutor]] = None,
) -> CommandListResult:
    """Execute a JSON list of command objects. Stops on first failure.

    - `where=target` commands go to `executor.execute(cmd)` unchanged.
      `cwd` is ignored on target (admin can `cd` inside `cmd` if needed).
    - `where=orchestrator` commands run as subprocess on this host, with
      `cwd` honored and `PRIOR_OUTPUTS` env var carrying earlier outputs.
    - `log_path` (target-only) is downloaded after each command.
    - `success_regex` applied to stdout+stderr+log_content; non-match = fail.
    - `expected_reboots` (when N > 0): after the command finishes,
      calls `reboot_handler(post_reboot_wait_sec)` N times. Each call
      should wait for SSH/WinRM to return, recreate the executor, and
      return the new RemoteExecutor. Subsequent commands in the list
      use the returned executor. If `reboot_handler` is None, raises.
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
            try:
                cmd_result = executor.execute(substituted, timeout_sec=timeout_sec)
            except Exception as e:
                # If the command is expected to reboot the box, the connection
                # may drop mid-call (e.g., Restart-Computer -Force on Windows).
                # Treat that as a successful reboot trigger — we'll absorb the
                # disconnect via the reboot_handler loop below.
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
    already present)."""
    if not param_types:
        return ""
    if language == "python":
        lines = ["import os as _os, json as _json"]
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
    full_env = os.environ.copy()
    full_env.update(env or {})
    tmp = tempfile.NamedTemporaryFile("w", suffix=ext, delete=False, encoding="utf-8")
    try:
        tmp.write(full_script)
        tmp.close()
        argv = interp.split() + [tmp.name]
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
        ))

        if failure_reason:
            if st["on_failure"] == "abort":
                result.success = False
                result.failed_index = index
                result.failure_reason = failure_reason
                return result
            logger.warning("step[%d] failed (%s) but on_failure=continue; proceeding",
                           index, failure_reason)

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
