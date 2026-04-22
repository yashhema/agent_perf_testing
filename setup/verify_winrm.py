#!/usr/bin/env python3
"""Interactive WinRM health validator for Windows targets.

Sibling of verify_agent_installer.py. Confirms a Windows target's WinRM
plumbing is healthy end-to-end:

  1. Pick target     -- only servers with os_family=windows are shown
  2. TCP probe        -- socket.connect on 5985 (no auth, fastest fail)
  3. Auth probe       -- run a trivial PowerShell command via pywinrm;
                         proves credentials + listener + shell execution
  4. Service probe    -- Get-Service WinRM; report Status + StartType
                         (Running + Automatic = healthy; Manual/Disabled
                         will cause snapshot-revert tests to fail on the
                         next reboot)
  5. Listener probe   -- winrm enumerate winrm/config/listener;
                         confirm a listener on 5985 with Address=*

No DB writes. No snapshot revert. Runs against whatever state the VM is
in right now.

Usage:
    python verify_winrm.py
"""

from __future__ import annotations

import os
import socket
import sys
import traceback
from datetime import datetime
from pathlib import Path
from typing import Optional

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
ORCH_SRC = os.path.join(REPO_ROOT, "orchestrator", "src")
if ORCH_SRC not in sys.path:
    sys.path.insert(0, ORCH_SRC)


# ---------------------------------------------------------------------------
# Transcript + pretty printing
# ---------------------------------------------------------------------------
class Transcript:
    def __init__(self, root: Path):
        root.mkdir(parents=True, exist_ok=True)
        self.root = root
        self.fp = (root / "transcript.log").open("w", encoding="utf-8")

    def emit(self, line: str) -> None:
        print(line)
        self.fp.write(line + "\n")
        self.fp.flush()

    def close(self) -> None:
        try:
            self.fp.close()
        except Exception:
            pass


T: Optional[Transcript] = None


def _emit(line: str = "") -> None:
    if T is not None:
        T.emit(line)
    else:
        print(line)


def _section(title: str) -> None:
    _emit("")
    _emit("=" * 78)
    _emit(title)
    _emit("=" * 78)


def _ok(msg: str) -> None:
    _emit(f"  [OK]   {msg}")


def _info(msg: str) -> None:
    _emit(f"  [INFO] {msg}")


def _warn(msg: str) -> None:
    _emit(f"  [WARN] {msg}")


def _fail(msg: str, detail=None, hint=None) -> None:
    _emit(f"  [FAIL] {msg}")
    if detail:
        for line in str(detail).rstrip().splitlines():
            _emit(f"         {line}")
    if hint:
        _emit(f"  >>>    fix: {hint}")


def _ask_int(prompt: str, low: int, high: int) -> int:
    while True:
        raw = input(prompt).strip()
        try:
            n = int(raw)
        except ValueError:
            print(f"  invalid input - enter a number between {low} and {high}")
            continue
        if n < low or n > high:
            print(f"  out of range - enter {low}..{high}")
            continue
        return n


class CheckFailed(Exception):
    """Stops the script on first problem with a clear message."""


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------
def choose_windows_server(session):
    """List only Windows servers (any role). Tests, loadgens, and targets
    can all hit this failure mode."""
    from orchestrator.models.enums import OSFamily
    from orchestrator.models.orm import ServerORM

    servers = (
        session.query(ServerORM)
        .filter(ServerORM.os_family == OSFamily.windows)
        .order_by(ServerORM.hostname)
        .all()
    )
    if not servers:
        raise CheckFailed("No Windows servers in DB (os_family=windows)")

    _section("Step 1 - Choose Windows server")
    for i, s in enumerate(servers, start=1):
        os_tag = (
            f"{s.os_vendor_family}/{s.os_major_ver}"
            if s.os_vendor_family else "<os undiscovered>"
        )
        role = s.role.value if s.role else "?"
        _emit(
            f"  {i}. {s.hostname}  ({s.ip_address}, role={role}, {os_tag})"
        )
    n = _ask_int(f"  Select (1-{len(servers)}): ", 1, len(servers))
    return servers[n - 1]


def probe_tcp(host: str, port: int = 5985, timeout_sec: int = 5) -> None:
    _section(f"Step 2 - TCP probe ({host}:{port})")
    try:
        sock = socket.create_connection((host, port), timeout=timeout_sec)
        sock.close()
        _ok(f"TCP connect to {host}:{port} succeeded")
    except (socket.timeout, ConnectionRefusedError, OSError) as e:
        raise CheckFailed(
            f"TCP connect to {host}:{port} failed: {e}. "
            f"Either WinRM listener is not bound, firewall is blocking, or "
            f"the VM isn't on. Next: log into the host console, run "
            f"'Test-NetConnection -ComputerName localhost -Port 5985', "
            f"and check 'Get-Service WinRM'."
        )


def probe_command_execution(credentials, server):
    """Run a trivial command via pywinrm. Proves auth + listener + shell
    pipeline before we try to interpret Get-Service output."""
    _section(f"Step 3 - Command execution probe")
    from orchestrator.infra.remote_executor import create_executor

    cred = credentials.get_server_credential(server.id, server.os_family.value)
    if not cred:
        raise CheckFailed(
            f"No Windows credentials for server '{server.hostname}' "
            f"(id={server.id}). Add to credentials.json."
        )
    _info(f"Auth user: {cred.username}")

    try:
        executor = create_executor(
            os_family="windows",
            host=server.ip_address,
            username=cred.username,
            password=cred.password,
        )
    except Exception as e:
        raise CheckFailed(
            f"Could not create WinRM executor: {e}. TCP is open but "
            f"pywinrm session setup failed. Usually means auth config "
            f"(TrustedHosts on orchestrator side) or WinRM auth mode "
            f"mismatch on target."
        )

    try:
        result = executor.execute(
            'powershell -Command "Write-Host WINRM_OK_$env:COMPUTERNAME"',
            timeout_sec=30,
        )
        out = (result.stdout or "").strip()
        err = (result.stderr or "").strip()
        _info(f"exit={result.exit_code}")
        for line in out.splitlines() or ["(empty stdout)"]:
            _emit(f"    stdout: {line}")
        if err:
            for line in err.splitlines():
                _emit(f"    stderr: {line}")
        if result.exit_code != 0 or "WINRM_OK_" not in out:
            raise CheckFailed(
                f"Command executed but did not produce expected marker. "
                f"exit={result.exit_code}, stdout={out!r}, stderr={err!r}. "
                f"WinRM session is reachable but shell pipeline is broken."
            )
        _ok(f"Command executed cleanly: {out.splitlines()[-1]}")
        return executor
    except CheckFailed:
        try: executor.close()
        except Exception: pass
        raise
    except Exception as e:
        try: executor.close()
        except Exception: pass
        raise CheckFailed(
            f"Command execution raised: {e}. TCP open + session created, "
            f"but running a trivial command failed. Check WinRM operational "
            f"log on target: Get-WinEvent -LogName 'Microsoft-Windows-WinRM/Operational'."
        )


def probe_service_state(executor):
    """Check WinRM service Status + StartType. Manual/Disabled is the
    silent killer for snapshot-revert tests."""
    _section("Step 4 - WinRM service state")
    result = executor.execute(
        'powershell -Command "'
        "$s = Get-Service WinRM -ErrorAction SilentlyContinue; "
        "if (-not $s) { Write-Host 'NOTFOUND'; exit }; "
        "Write-Host \"$($s.Status)|$($s.StartType)\""
        '"',
        timeout_sec=15,
    )
    lines = [l.strip() for l in (result.stdout or "").splitlines() if l.strip()]
    last = lines[-1] if lines else ""

    if last == "NOTFOUND":
        raise CheckFailed(
            "WinRM service not installed on target. This Windows image is "
            "missing WinRM entirely — reimage or install the WinRM feature."
        )
    if "|" not in last:
        raise CheckFailed(
            f"Could not parse Get-Service output: {last!r}. "
            f"stdout={(result.stdout or '').strip()!r}"
        )

    status, start_type = last.split("|", 1)
    _info(f"Status={status}  StartType={start_type}")

    if status == "Running" and start_type == "Automatic":
        _ok("WinRM is Running and set to Automatic startup — survives reboots")
        return
    if status == "Running" and start_type != "Automatic":
        raise CheckFailed(
            f"WinRM is Running but StartType={start_type!r}. Every reboot "
            f"(and every test-run snapshot revert) will come up with 5985 "
            f"closed until someone logs in. Fix: "
            f"Set-Service -Name WinRM -StartupType Automatic  "
            f"(or re-run server-prep, which now does this automatically)."
        )
    raise CheckFailed(
        f"WinRM is not running. Status={status!r}, StartType={start_type!r}. "
        f"Fix: Start-Service WinRM; Set-Service -Name WinRM -StartupType Automatic"
    )


def probe_listener(executor):
    """Enumerate WinRM listeners — confirm one binds port 5985 on
    Address=*."""
    _section("Step 5 - WinRM listener config")
    result = executor.execute(
        'powershell -Command "winrm enumerate winrm/config/listener"',
        timeout_sec=20,
    )
    out = (result.stdout or "").strip()
    err = (result.stderr or "").strip()
    for line in out.splitlines() or ["(empty stdout)"]:
        _emit(f"    {line}")
    if err:
        for line in err.splitlines():
            _emit(f"    stderr: {line}")

    if result.exit_code != 0 or not out:
        raise CheckFailed(
            f"winrm enumerate returned exit={result.exit_code}. "
            f"WinRM service runs but listener config query failed. Try: "
            f"winrm quickconfig -q"
        )

    has_5985 = "Port = 5985" in out or "Port=5985" in out
    has_wildcard = "Address = *" in out or "Address=*" in out
    if not has_5985:
        _warn(
            "No listener binding port 5985 found in enumerate output. "
            "Target is listening on a non-default port or HTTPS only. "
            "The orchestrator expects 5985 — run 'winrm quickconfig -q' "
            "to create the default HTTP listener."
        )
    elif not has_wildcard:
        _warn(
            "Listener on 5985 exists but Address is not '*'. May reject "
            "connections from the orchestrator's IP."
        )
    else:
        _ok("Listener on 5985 bound to Address=*")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    global T
    from orchestrator.config.credentials import CredentialsStore
    from orchestrator.config.settings import load_config
    from orchestrator.models.database import SessionLocal, init_db

    config_path = os.path.join(
        REPO_ROOT, "orchestrator", "config", "orchestrator.yaml",
    )
    config = load_config(config_path)
    init_db(config.database.url)
    cred_path = os.path.join(
        REPO_ROOT, "orchestrator", "config", "credentials.json",
    )
    credentials = CredentialsStore(cred_path)
    session = SessionLocal()

    ts = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    run_root = Path(SCRIPT_DIR) / "verify_winrm_runs" / ts
    T = Transcript(run_root)
    _section(f"verify_winrm.py  run={ts}")
    _info(f"Transcript: {run_root / 'transcript.log'}")

    executor = None
    try:
        server = choose_windows_server(session)

        _info(f"Target: {server.hostname} ({server.ip_address})")

        probe_tcp(server.ip_address)

        executor = probe_command_execution(credentials, server)

        probe_service_state(executor)

        probe_listener(executor)

        _section("RESULT")
        _ok("WinRM is healthy on this target.")
        _info("Survives reboot + snapshot revert.")
        return 0

    except CheckFailed as e:
        _section("RESULT")
        _fail("Validation stopped on first failure", detail=str(e))
        return 1
    except KeyboardInterrupt:
        _emit("")
        _emit("Interrupted.")
        return 130
    except Exception as e:
        _section("RESULT")
        _fail("Unexpected error", detail=f"{e}\n{traceback.format_exc()}")
        return 2
    finally:
        if executor is not None:
            try:
                executor.close()
            except Exception:
                pass
        try:
            session.close()
        except Exception:
            pass
        if T is not None:
            T.close()


if __name__ == "__main__":
    sys.exit(main())
