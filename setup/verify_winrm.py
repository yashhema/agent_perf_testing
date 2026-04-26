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
import time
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


def _ask_yes_no(prompt: str, default_yes: bool = False) -> bool:
    suffix = "[Y/n]" if default_yes else "[y/N]"
    while True:
        raw = input(f"{prompt} {suffix} ").strip().lower()
        if not raw:
            return default_yes
        if raw in ("y", "yes"):
            return True
        if raw in ("n", "no"):
            return False
        print("  please answer yes or no")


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


def build_provider(session, credentials, server):
    """Create the hypervisor provider for this server's lab.
    Cached on main() so sub-steps can call it without rebuilding."""
    from orchestrator.infra.hypervisor import create_hypervisor_provider
    from orchestrator.models.orm import LabORM
    lab = session.get(LabORM, server.lab_id)
    hyp_cred = credentials.get_hypervisor_credential(lab.hypervisor_type.value)
    return create_hypervisor_provider(
        hypervisor_type=lab.hypervisor_type.value,
        url=lab.hypervisor_manager_url,
        port=lab.hypervisor_manager_port,
        credential=hyp_cred,
    )


def offer_hard_reset(provider, server, stage_label: str) -> bool:
    """On a probe failure, offer to hypervisor-hard-reset the VM and
    continue. Returns True if reset was performed and caller should
    retry the probe; False if user declined or reset failed."""
    _emit("")
    _info(
        f"Stage '{stage_label}' failed. Hypervisor hard_reset (power-off "
        f"then power-on — guest OS is NOT asked nicely) may recover a "
        f"hung VM or stuck service."
    )
    try:
        vm = provider.get_vm_status(server.server_infra_ref)
        _info(f"  current VM state: name={vm.name} status={vm.status} uptime_sec={vm.uptime_sec}")
    except Exception as e:
        _warn(f"  get_vm_status failed: {e}")

    if not _ask_yes_no("Perform hypervisor hard_reset and retry?", default_yes=False):
        _info("User declined hard_reset.")
        return False

    _info("Issuing provider.hard_reset...")
    try:
        provider.hard_reset(server.server_infra_ref)
    except Exception as e:
        _fail(f"hard_reset raised: {e}")
        return False

    _info("Waiting up to 300s for VM to report running...")
    try:
        ready = provider.wait_for_vm_ready(server.server_infra_ref, timeout_sec=300)
    except Exception as e:
        _fail(f"wait_for_vm_ready raised: {e}")
        return False
    if not ready:
        _fail("VM did not reach running state within 300s after hard_reset.")
        return False

    _info("VM is running. Sleeping 30s for WinRM listener to bind...")
    time.sleep(30)
    _ok("Hard reset complete. Retrying probe.")
    return True


def resolve_os_snapshot(session, server):
    """Return the single OS baseline snapshot (parent_id IS NULL) for the
    server. Fails if 0 or >1 exist — same contract as
    verify_agent_installer.resolve_os_snapshot."""
    from orchestrator.models.orm import SnapshotORM

    rows = (
        session.query(SnapshotORM)
        .filter(
            SnapshotORM.server_id == server.id,
            SnapshotORM.parent_id.is_(None),
        )
        .all()
    )
    if not rows:
        raise CheckFailed(
            f"No OS baseline snapshot (parent_id IS NULL) for server "
            f"'{server.hostname}'. Run server-prep first to take one."
        )
    if len(rows) > 1:
        raise CheckFailed(
            f"Server '{server.hostname}' has {len(rows)} root snapshots "
            f"(ids={[r.id for r in rows]}); expected exactly 1."
        )
    snap = rows[0]
    _section("Step 1b - OS baseline snapshot resolved")
    _ok(f"Will revert to #{snap.id} name={snap.name!r}  provider_ref={snap.provider_ref}")
    return snap


def do_revert(provider, server, snap):
    """Revert the VM to the chosen snapshot via its hypervisor provider.
    Updates server.ip_address in-session (not committed) if Vultr returns
    a new IP — this is a read-only diagnostic tool, we don't want to
    mutate the DB."""
    _section(f"Step 1c - Revert to snapshot #{snap.id} ({snap.name!r})")
    _info(
        f"Calling restore_snapshot on {server.hostname} "
        f"(provider_ref={snap.provider_ref!r})"
    )
    try:
        new_ip = provider.restore_snapshot(server.server_infra_ref, snap.provider_ref)
    except Exception as e:
        raise CheckFailed(
            f"restore_snapshot raised: {e}. Cannot test WinRM against "
            f"the reverted state."
        )

    try:
        ready = provider.wait_for_vm_ready(server.server_infra_ref, timeout_sec=300)
    except Exception as e:
        ready = False
        _warn(f"wait_for_vm_ready raised: {e}")

    if not ready:
        # Invariant: post-revert, if the VM doesn't come up, always try
        # ONE automatic hard_reset. No prompt — this is the same
        # unconditional recovery the sanity-check path uses.
        _warn(
            "VM did not reach running state within 300s after revert. "
            "Automatically issuing hypervisor hard_reset (one-shot)."
        )
        try:
            vm = provider.get_vm_status(server.server_infra_ref)
            _info(f"  current VM state: name={vm.name} status={vm.status} uptime_sec={vm.uptime_sec}")
        except Exception as e:
            _warn(f"  get_vm_status failed: {e}")
        try:
            provider.hard_reset(server.server_infra_ref)
        except Exception as e:
            raise CheckFailed(f"hard_reset failed: {e}. Check hypervisor UI.")
        try:
            ready2 = provider.wait_for_vm_ready(server.server_infra_ref, timeout_sec=300)
        except Exception as e:
            raise CheckFailed(f"wait_for_vm_ready after hard_reset raised: {e}")
        if not ready2:
            raise CheckFailed(
                "VM did not reach running state within 300s even after "
                "hard_reset. Check hypervisor UI."
            )
        _ok("VM recovered via hard_reset.")
        _info("Sleeping 30s for WinRM listener to bind...")
        time.sleep(30)
        skip_grace_sleep = True
    else:
        skip_grace_sleep = False

    if new_ip and new_ip != server.ip_address:
        _warn(
            f"Hypervisor returned new IP {new_ip!r} "
            f"(was {server.ip_address!r}). Using {new_ip!r} for WinRM "
            f"probes. DB not updated — this is a diagnostic run."
        )
        server.ip_address = new_ip  # in-memory only, session NOT committed

    _ok(f"Revert complete. VM is running at {server.ip_address}")
    if not skip_grace_sleep:
        _info(
            "Giving guest 30s to finish early-boot services "
            "(WinRM listener binds late on fresh boot)."
        )
        time.sleep(30)

    # Post-revert SSH/WinRM gate. Invariant: after revert, if ssh/winrm
    # doesn't come up, try hard_reset. If that also fails, give up.
    from orchestrator.core.baseline_execution import wait_for_ssh as _wait
    port = 5985 if server.os_family.value == "windows" else 22
    try:
        _wait(server.ip_address, os_family=server.os_family.value, timeout_sec=120)
        _ok(f"Post-revert reachability confirmed on {server.ip_address}:{port}")
        return
    except Exception as e:
        _warn(f"Post-revert wait for {port} failed: {e}")

    # Escalate: try hard_reset (skipping power_on — VM already confirmed
    # running above, so power_on would be a no-op).
    try:
        vm = provider.get_vm_status(server.server_infra_ref)
        _info(f"  current VM state: name={vm.name} status={vm.status} uptime_sec={vm.uptime_sec}")
    except Exception as e:
        _warn(f"  get_vm_status failed: {e}")
    _info("Issuing hypervisor hard_reset as escalation...")
    try:
        provider.hard_reset(server.server_infra_ref)
    except Exception as e:
        raise CheckFailed(f"hard_reset failed: {e}")
    try:
        ready3 = provider.wait_for_vm_ready(server.server_infra_ref, timeout_sec=300)
    except Exception as e:
        raise CheckFailed(f"wait_for_vm_ready after hard_reset raised: {e}")
    if not ready3:
        raise CheckFailed(
            "VM did not reach running state within 300s after hard_reset."
        )
    _info("Sleeping 30s for WinRM listener...")
    time.sleep(30)
    try:
        _wait(server.ip_address, os_family=server.os_family.value, timeout_sec=120)
    except Exception as e:
        raise CheckFailed(
            f"Post-revert + hard_reset still failing on {server.ip_address}:"
            f"{port}: {e}. Ladder exhausted — failing."
        )
    _ok(f"Recovered via hard_reset. {server.ip_address}:{port} now reachable.")


def _tcp_connect(host: str, port: int, timeout_sec: int) -> Optional[str]:
    """Returns None on success, error-string on failure."""
    try:
        sock = socket.create_connection((host, port), timeout=timeout_sec)
        sock.close()
        return None
    except (socket.timeout, ConnectionRefusedError, OSError) as e:
        return str(e)


def probe_tcp(provider, server, port: int = 5985, timeout_sec: int = 5) -> None:
    host = server.ip_address
    _section(f"Step 2 - TCP probe ({host}:{port})")
    err = _tcp_connect(host, port, timeout_sec)
    if err is None:
        _ok(f"TCP connect to {host}:{port} succeeded")
        return

    _fail(f"TCP connect to {host}:{port} failed: {err}")

    if offer_hard_reset(provider, server, "TCP probe"):
        # server.ip_address unchanged (no revert), but hypervisor IP
        # could have changed on Vultr — refresh defensively
        host = server.ip_address
        err2 = _tcp_connect(host, port, timeout_sec)
        if err2 is None:
            _ok(f"TCP connect to {host}:{port} succeeded after hard_reset")
            return
        raise CheckFailed(
            f"TCP connect to {host}:{port} still failing after hard_reset: "
            f"{err2}. Listener is not bound or firewall is blocking. "
            f"Next: log into host console, run 'Test-NetConnection -Port "
            f"5985' and 'Get-Service WinRM'."
        )

    raise CheckFailed(
        f"TCP connect to {host}:{port} failed: {err}. "
        f"Either WinRM listener is not bound, firewall is blocking, or "
        f"the VM isn't on."
    )


def _print_winrm_result(label: str, result) -> None:
    """Render a pywinrm Result object the same way the user's standalone
    test script does: return code, stdout, stderr verbatim."""
    _emit(f"  --- {label} ---")
    _emit(f"    return code: {result.status_code}")
    out = (result.std_out or b"").decode(errors="ignore")
    err = (result.std_err or b"").decode(errors="ignore")
    if out:
        _emit("    STDOUT:")
        for line in out.splitlines() or ["(empty)"]:
            _emit(f"      {line}")
    else:
        _emit("    STDOUT: (empty)")
    if err:
        _emit("    STDERR:")
        for line in err.splitlines():
            _emit(f"      {line}")


def open_winrm_session(credentials, server):
    """Create a pywinrm.Session using the SAME transport + auth + timeouts
    the orchestrator uses at runtime (infra/remote_executor.py:183-190).

    This mirrors the user's standalone test script layout so the output
    is directly comparable.
    """
    _section(f"Step 3 - Open WinRM session")
    import winrm

    cred = credentials.get_server_credential(server.id, server.os_family.value)
    if not cred:
        raise CheckFailed(
            f"No Windows credentials for server '{server.hostname}' "
            f"(id={server.id}). Add to credentials.json."
        )

    endpoint = f"http://{server.ip_address}:5985/wsman"
    transport = "ntlm"
    read_timeout_sec = 120
    operation_timeout_sec = 110
    server_cert_validation = "validate"  # http mode — unused but logged

    _info(f"endpoint: {endpoint}")
    _info(f"auth user: {cred.username}")
    _info(f"transport: {transport}")
    _info(f"read_timeout_sec={read_timeout_sec}  operation_timeout_sec={operation_timeout_sec}")
    _info(f"server_cert_validation: {server_cert_validation}")

    try:
        session = winrm.Session(
            target=endpoint,
            auth=(cred.username, cred.password),
            transport=transport,
            server_cert_validation=server_cert_validation,
            read_timeout_sec=read_timeout_sec,
            operation_timeout_sec=operation_timeout_sec,
        )
    except Exception as e:
        raise CheckFailed(
            f"winrm.Session() raised: {e}. TCP is open but pywinrm "
            f"session setup failed. Usually means auth config "
            f"(TrustedHosts on orchestrator side) or WinRM auth mode "
            f"mismatch on target."
        )
    _ok("Session created.")
    return session


def probe_whoami(session):
    """Run a cmd-level 'whoami' via pywinrm. Proves auth + listener + shell
    pipeline end to end — mirrors the user's standalone test script
    (result = session.run_cmd('whoami'))."""
    _section("Step 4 - Run 'whoami'")
    try:
        result = session.run_cmd("whoami")
    except Exception as e:
        raise CheckFailed(
            f"session.run_cmd('whoami') raised: {e}. Session opened but "
            f"SOAP round-trip failed. Check target: "
            f"Get-WinEvent -LogName 'Microsoft-Windows-WinRM/Operational'."
        )

    _print_winrm_result("whoami", result)

    if result.status_code != 0:
        raise CheckFailed(
            f"whoami returned exit code {result.status_code} — "
            f"WinRM session is reachable but the shell pipeline is broken."
        )
    out = (result.std_out or b"").decode(errors="ignore").strip()
    if not out:
        raise CheckFailed(
            "whoami exit=0 but stdout was empty — unexpected; "
            "check target WinRM shell / output encoding."
        )
    _ok(f"Command succeeded. Identity: {out.splitlines()[-1].strip()}")


def _run_ps(session, ps_script: str, label: str):
    """Helper: run a PowerShell block via winrm.Session.run_ps and
    print the full result."""
    try:
        result = session.run_ps(ps_script)
    except Exception as e:
        raise CheckFailed(f"{label}: session.run_ps raised: {e}")
    _print_winrm_result(label, result)
    return result


def probe_service_state(session):
    """Check WinRM service Status + StartType. Manual/Disabled is the
    silent killer for snapshot-revert tests."""
    _section("Step 5 - WinRM service state")
    result = _run_ps(
        session,
        "$s = Get-Service WinRM -ErrorAction SilentlyContinue; "
        "if (-not $s) { Write-Host 'NOTFOUND'; exit }; "
        "Write-Host \"$($s.Status)|$($s.StartType)\"",
        "Get-Service WinRM",
    )
    out = (result.std_out or b"").decode(errors="ignore")
    lines = [l.strip() for l in out.splitlines() if l.strip()]
    last = lines[-1] if lines else ""

    if last == "NOTFOUND":
        raise CheckFailed(
            "WinRM service not installed on target. This Windows image is "
            "missing WinRM entirely — reimage or install the WinRM feature."
        )
    if "|" not in last:
        raise CheckFailed(
            f"Could not parse Get-Service output: {last!r}. "
            f"stdout={out.strip()!r}"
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


def probe_listener(session):
    """Enumerate WinRM listeners — confirm one binds port 5985 on
    Address=*."""
    _section("Step 6 - WinRM listener config")
    result = _run_ps(session, "winrm enumerate winrm/config/listener", "winrm enumerate")
    out = (result.std_out or b"").decode(errors="ignore").strip()

    if result.status_code != 0 or not out:
        raise CheckFailed(
            f"winrm enumerate returned exit={result.status_code}. "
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
    # Per-user home so sudo runs don't leave root-owned dirs in the repo.
    run_root = Path(os.path.expanduser("~")) / ".verify_winrm_runs" / ts
    T = Transcript(run_root)
    _section(f"verify_winrm.py  run={ts}")
    _info(f"Transcript: {run_root / 'transcript.log'}")

    try:
        server = choose_windows_server(session)

        _info(f"Target: {server.hostname} ({server.ip_address})")

        _section("Step 1a - Revert to OS snapshot before testing?")
        _emit(
            "  If YES, the VM will be reverted to its OS baseline "
            "(parent_id IS NULL) before WinRM probes run. Use this to "
            "confirm the baked-in snapshot has healthy WinRM config. "
            "Answer NO to test the live VM state as-is."
        )
        provider = build_provider(session, credentials, server)

        if _ask_yes_no("Revert to OS snapshot first?", default_yes=False):
            snap = resolve_os_snapshot(session, server)
            do_revert(provider, server, snap)
        else:
            _info("Skipping revert. Testing current live state.")

        probe_tcp(provider, server)

        # Open session + whoami; on failure, offer hard_reset and retry once.
        try:
            winrm_session = open_winrm_session(credentials, server)
            probe_whoami(winrm_session)
        except CheckFailed as sess_err:
            if offer_hard_reset(provider, server, "session/whoami"):
                # Re-open session (old one is invalidated by the reset) and
                # retry whoami once.
                winrm_session = open_winrm_session(credentials, server)
                probe_whoami(winrm_session)
            else:
                raise

        probe_service_state(winrm_session)

        probe_listener(winrm_session)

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
        try:
            session.close()
        except Exception:
            pass
        if T is not None:
            T.close()


if __name__ == "__main__":
    sys.exit(main())
