#!/usr/bin/env python3
"""Interactive snapshot tester — create / delete / revert test snapshots.

Snapshot naming convention: test_{hostname}_{runname}_{agentsetname}

This script is meant for developer/admin-driven snapshot hygiene — stage
a VM, take a labelled snapshot for every agent_set combo you want to
preserve, then later delete or revert to any of them by name. Only
snapshots whose name starts with 'test_' are ever touched by delete or
revert — production baselines are off-limits.

Modes (pass as first arg OR pick from prompt):
  create  — prompt runname + server + agent_set(s). For each agent_set
            verify ALL agents' services are running on the live VM (using
            service_regex from AgentDetectionRuleORM matching server OS),
            then create one snapshot per selected agent_set with the
            conventional name.
  delete  — list every test_ snapshot across every server, multi-select,
            confirm, delete.
  revert  — list test_ snapshots, multi-select (one per server at most),
            revert each. User logs in afterwards to verify state.

No DB writes from this script except the snapshot rows that the
SnapshotManager.take_snapshot helper writes when creating.

Usage:
    python snapshot_tester.py                # menu prompt
    python snapshot_tester.py create         # jump straight to create
    python snapshot_tester.py delete         # jump straight to delete
    python snapshot_tester.py revert         # jump straight to revert
"""

from __future__ import annotations

import os
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
ORCH_SRC = os.path.join(REPO_ROOT, "orchestrator", "src")
if ORCH_SRC not in sys.path:
    sys.path.insert(0, ORCH_SRC)


# ---------------------------------------------------------------------------
# Transcript + printing (mirror of verify_*.py)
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
        try: self.fp.close()
        except Exception: pass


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


def _ok(msg: str) -> None: _emit(f"  [OK]   {msg}")
def _info(msg: str) -> None: _emit(f"  [INFO] {msg}")
def _warn(msg: str) -> None: _emit(f"  [WARN] {msg}")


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
        try: n = int(raw)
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


def _ask_multi_select(prompt: str, count: int) -> List[int]:
    """Return a list of 1-based indices. Accepts: '1,3,5' or '1 3 5' or '1-3' or 'all'.
    Empty input = []."""
    while True:
        raw = input(prompt).strip().lower()
        if not raw:
            return []
        if raw == "all":
            return list(range(1, count + 1))
        tokens: List[int] = []
        bad = False
        for chunk in raw.replace(",", " ").split():
            if "-" in chunk:
                try:
                    a, b = chunk.split("-", 1)
                    a_i = int(a)
                    b_i = int(b)
                except ValueError:
                    bad = True; break
                if a_i < 1 or b_i > count or a_i > b_i:
                    bad = True; break
                tokens.extend(range(a_i, b_i + 1))
            else:
                try:
                    v = int(chunk)
                except ValueError:
                    bad = True; break
                if v < 1 or v > count:
                    bad = True; break
                tokens.append(v)
        if bad or not tokens:
            print(f"  invalid selection. Enter comma/space separated 1-{count}, range like 1-3, or 'all'.")
            continue
        # Deduplicate preserving order
        seen = set()
        result = []
        for t in tokens:
            if t not in seen:
                seen.add(t)
                result.append(t)
        return result


def _ask_nonempty(prompt: str) -> str:
    while True:
        v = input(prompt).strip()
        if v:
            return v
        print("  value required")


class CheckFailed(Exception):
    pass


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------
def _sanitize(name: str) -> str:
    """Make a name safe for snapshot naming across hypervisors. Replace
    anything that isn't [A-Za-z0-9._-] with underscore."""
    import re as _re
    return _re.sub(r"[^A-Za-z0-9._-]+", "_", name.strip())


def _build_provider(session, credentials, server):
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


def _all_servers(session):
    from orchestrator.models.orm import ServerORM
    return session.query(ServerORM).order_by(ServerORM.hostname).all()


def _choose_server(session, prompt="Step - Choose server") -> "ServerORM":
    from orchestrator.models.orm import ServerORM
    servers = _all_servers(session)
    if not servers:
        raise CheckFailed("No servers in DB")
    _section(prompt)
    for i, s in enumerate(servers, start=1):
        os_tag = f"{s.os_vendor_family}/{s.os_major_ver}" if s.os_vendor_family else "<os undiscovered>"
        role = s.role.value if s.role else "?"
        _emit(f"  {i}. {s.hostname}  ({s.ip_address}, role={role}, {os_tag})")
    n = _ask_int(f"  Select (1-{len(servers)}): ", 1, len(servers))
    return servers[n - 1]


def _choose_agent_sets_multi(session):
    """Let the admin multi-select SubgroupDefinitions. Returns list of rows."""
    from orchestrator.models.orm import SubgroupDefinitionORM
    sets = session.query(SubgroupDefinitionORM).order_by(SubgroupDefinitionORM.name).all()
    if not sets:
        raise CheckFailed("No agent_sets (SubgroupDefinitions) in DB")
    _section("Step - Choose agent set(s) [multi-select]")
    for i, s in enumerate(sets, start=1):
        agent_count = len(s.agents or [])
        _emit(f"  {i}. #{s.id}  {s.name!r}  agents={agent_count}")
    _info("Enter indices (e.g. '1,3' or '1-2' or 'all')")
    indices = _ask_multi_select(f"  Select (1-{len(sets)}): ", len(sets))
    return [sets[i - 1] for i in indices]


def _server_os_string(server) -> str:
    fam = server.os_family.value if server.os_family else ""
    vendor = server.os_vendor_family or ""
    return f"{vendor} {fam}".strip().lower()


# ---------------------------------------------------------------------------
# Service-running check (for CREATE mode)
# ---------------------------------------------------------------------------
def _verify_agent_services_running(credentials, server, agent_set) -> List[str]:
    """For each agent in agent_set, find its detection rule matching this
    server's OS, run the cmd_type-appropriate probe, and verify at least
    one service matching service_regex is present + running.
    Returns a list of failure strings (empty = all good)."""
    import re
    from orchestrator.infra.remote_executor import create_executor
    from orchestrator.models.orm import AgentDetectionRuleORM, AgentORM

    os_str = _server_os_string(server)
    os_family = server.os_family.value

    cred = credentials.get_server_credential(server.id, os_family)
    if not cred:
        return [f"no credentials for server {server.hostname}"]

    executor = create_executor(
        os_family=os_family, host=server.ip_address,
        username=cred.username, password=cred.password,
    )
    failures: List[str] = []
    try:
        for rel in agent_set.agents:
            agent: AgentORM = rel.agent
            rules = [r for r in agent.detection_rules if _os_regex_matches(r.os_regex, os_str)]
            if not rules:
                failures.append(
                    f"agent {agent.name!r}: no detection rule matches OS {os_str!r}"
                )
                continue
            any_hit = False
            for rule in rules:
                ok, evidence = _probe_service(executor, rule, os_family)
                if ok:
                    _ok(f"agent {agent.name!r} rule#{rule.id} service_regex={rule.service_regex!r}: RUNNING")
                    _emit(f"    evidence: {evidence}")
                    any_hit = True
                    break
                else:
                    _fail(f"agent {agent.name!r} rule#{rule.id} service_regex={rule.service_regex!r}: NOT detected")
                    _emit(f"    evidence: {evidence}")
            if not any_hit:
                failures.append(
                    f"agent {agent.name!r}: no matching service running on target "
                    f"(service_regex(es): {[r.service_regex for r in rules]})"
                )
    finally:
        try: executor.close()
        except Exception: pass
    return failures


def _os_regex_matches(os_regex: str, os_str: str) -> bool:
    import re
    try:
        return bool(re.search(os_regex, os_str, re.IGNORECASE))
    except re.error:
        return False


def _probe_service(executor, rule, os_family) -> Tuple[bool, str]:
    """Run the detection probe for one rule. Return (detected, evidence_str)."""
    if os_family == "windows":
        # Windows: Get-Service, match Name with the regex, confirm at
        # least one is Running.
        cmd = (
            'powershell -Command "'
            f"$matches = Get-Service | Where-Object {{ $_.Name -match '{rule.service_regex}' }}; "
            "if (-not $matches) { Write-Host 'NONE'; exit }; "
            "$running = $matches | Where-Object { $_.Status -eq 'Running' }; "
            "if ($running) { "
            "  foreach ($s in $running) { Write-Host ('RUNNING: ' + $s.Name) } "
            "} else { "
            "  foreach ($s in $matches) { Write-Host ('PRESENT_NOT_RUNNING: ' + $s.Name + ' status=' + $s.Status) } "
            "}"
            '"'
        )
    else:
        # Linux: systemctl list-units with --state=running; grep for the regex.
        cmd = (
            "systemctl list-units --type=service --state=running --no-pager --no-legend "
            f"2>/dev/null | grep -iE '{rule.service_regex}' || echo NONE"
        )
    try:
        result = executor.execute(cmd, timeout_sec=30)
    except Exception as e:
        return False, f"execute raised: {e}"
    stdout = (result.stdout or "").strip()
    if os_family == "windows":
        running_lines = [l for l in stdout.splitlines() if l.startswith("RUNNING:")]
        if running_lines:
            return True, "; ".join(running_lines)
        return False, stdout or "(empty)"
    else:
        if not stdout or stdout == "NONE":
            return False, "no running service matched"
        return True, stdout


# ---------------------------------------------------------------------------
# Listing test_ snapshots across all servers
# ---------------------------------------------------------------------------
def _list_test_snapshots(session, credentials):
    """Walk every server, call provider.list_snapshots, filter names
    starting with 'test_'. Returns list of (server, hypervisor_snapshot)."""
    servers = _all_servers(session)
    out = []
    for s in servers:
        try:
            provider = _build_provider(session, credentials, s)
            snaps = provider.list_snapshots(s.server_infra_ref)
        except Exception as e:
            _warn(f"list_snapshots failed for {s.hostname}: {e}")
            continue
        for snap in snaps:
            if snap.name and snap.name.startswith("test_"):
                out.append((s, snap))
    return out


# ---------------------------------------------------------------------------
# Mode 1: CREATE
# ---------------------------------------------------------------------------
def mode_create(session, credentials):
    _section("MODE: Create test snapshot(s)")
    runname = _sanitize(_ask_nonempty("  Run name (used in snapshot name): "))
    server = _choose_server(session, "Step - Choose server")
    agent_sets = _choose_agent_sets_multi(session)
    if not agent_sets:
        raise CheckFailed("No agent_sets selected")

    # Pre-flight: verify ALL services across ALL selected agent_sets are
    # running before we touch any snapshot. If one agent_set fails the
    # check, we refuse to snapshot — all selected sets must be valid.
    _section("Step - Verify services running on live VM")
    all_failures: List[str] = []
    for agent_set in agent_sets:
        _info(f"Checking agent_set #{agent_set.id} {agent_set.name!r}")
        failures = _verify_agent_services_running(credentials, server, agent_set)
        if failures:
            for f in failures:
                _fail(f"{agent_set.name}: {f}")
            all_failures.extend(f"{agent_set.name}: {f}" for f in failures)
        else:
            _ok(f"All agents in agent_set {agent_set.name!r} have a running service")

    if all_failures:
        raise CheckFailed(
            f"{len(all_failures)} service check failure(s). Fix the live "
            f"VM (install/start agents) before snapshotting — a snapshot "
            f"taken now would bake in a broken state."
        )

    _section("Step - Create snapshots")
    provider = _build_provider(session, credentials, server)
    from orchestrator.models.orm import SnapshotORM
    from orchestrator.services.snapshot_manager import SnapshotManager

    created: List[Tuple[str, dict]] = []
    mgr = SnapshotManager(credentials)
    hostname_safe = _sanitize(server.hostname)
    from orchestrator.models.orm import LabORM
    lab = session.get(LabORM, server.lab_id)
    for agent_set in agent_sets:
        set_safe = _sanitize(agent_set.name)
        snap_name = f"test_{hostname_safe}_{runname}_{set_safe}"
        _info(f"Creating snapshot {snap_name!r} on {server.hostname}...")
        try:
            # SnapshotManager.take_snapshot handles hypervisor create +
            # DB sync + SnapshotORM lookup so revert can find it later.
            snap_row = mgr.take_snapshot(
                session=session,
                server=server,
                lab=lab,
                name=snap_name,
                description=(
                    f"test snapshot: runname={runname} agent_set={agent_set.name} "
                    f"created={datetime.utcnow().isoformat()}Z"
                ),
            )
            if snap_row is None:
                raise RuntimeError("take_snapshot returned None (sync_tree didn't find it)")
            _ok(f"Created snapshot id={snap_row.id} name={snap_row.name!r} provider_ref={snap_row.provider_ref}")
            created.append((snap_name, snap_row.provider_ref))
        except Exception as e:
            _fail(f"create_snapshot failed for {snap_name}: {e}")
            _warn("Aborting — partial snapshots may exist. Use mode 2 (delete) to clean up.")
            raise

    _section("RESULT — Create")
    _ok(f"Created {len(created)} test snapshot(s):")
    for name, ref in created:
        _emit(f"  - {name}  ref={ref}")


# ---------------------------------------------------------------------------
# Mode 2: DELETE
# ---------------------------------------------------------------------------
def mode_delete(session, credentials):
    _section("MODE: Delete test snapshot(s)")
    _info("Scanning all servers for snapshots starting with 'test_'...")
    entries = _list_test_snapshots(session, credentials)
    if not entries:
        _info("No test_ snapshots found on any server. Nothing to delete.")
        return

    _section("Step - Pick snapshots to delete [multi-select]")
    for i, (server, snap) in enumerate(entries, start=1):
        _emit(f"  {i}. {server.hostname}  :: {snap.name!r}  (id={snap.id})")
    _info("Enter indices (e.g. '1,3' or '1-2' or 'all')")
    indices = _ask_multi_select(f"  Select (1-{len(entries)}): ", len(entries))
    if not indices:
        _info("Nothing selected. Exiting.")
        return

    chosen = [entries[i - 1] for i in indices]
    _section("Confirm deletion")
    for server, snap in chosen:
        _emit(f"  WILL DELETE: {server.hostname} :: {snap.name!r}")
    if not _ask_yes_no("Delete all listed?", default_yes=False):
        _info("Cancelled.")
        return

    from orchestrator.models.orm import SnapshotORM
    failed = 0
    for server, snap in chosen:
        provider = _build_provider(session, credentials, server)
        infra_type = server.server_infra_type.value
        if infra_type == "vsphere_vm":
            ref = {"snapshot_name": snap.name, "snapshot_moref_id": snap.id}
        elif infra_type == "proxmox_vm":
            ref = {"snapshot_name": snap.id}
        else:
            ref = {"snapshot_id": snap.id, "snapshot_name": snap.name}
        try:
            provider.delete_snapshot(server.server_infra_ref, ref)
            _ok(f"Deleted {server.hostname} :: {snap.name!r}")
        except Exception as e:
            _fail(f"Delete failed for {server.hostname} :: {snap.name!r}: {e}")
            failed += 1
            continue

        # Also remove the matching SnapshotORM row if one exists.
        db_row = (
            session.query(SnapshotORM)
            .filter(SnapshotORM.server_id == server.id, SnapshotORM.name == snap.name)
            .first()
        )
        if db_row:
            try:
                session.delete(db_row)
                session.commit()
                _info(f"Removed DB row id={db_row.id}")
            except Exception as e:
                session.rollback()
                _warn(f"DB cleanup for {snap.name!r} raised: {e}")

    _section("RESULT — Delete")
    total = len(chosen)
    ok = total - failed
    _ok(f"Deleted {ok}/{total} snapshot(s){'; '+str(failed)+' failed' if failed else ''}")


# ---------------------------------------------------------------------------
# Mode 3: REVERT
# ---------------------------------------------------------------------------
def mode_revert(session, credentials):
    _section("MODE: Revert to test snapshot(s)")
    _info("Scanning all servers for test_ snapshots...")
    entries = _list_test_snapshots(session, credentials)
    if not entries:
        _info("No test_ snapshots found. Nothing to revert to.")
        return

    _section("Step - Pick snapshots to revert [multi-select — one per server]")
    for i, (server, snap) in enumerate(entries, start=1):
        _emit(f"  {i}. {server.hostname}  :: {snap.name!r}")
    _info("Multiple selections must each target DIFFERENT servers.")
    indices = _ask_multi_select(f"  Select (1-{len(entries)}): ", len(entries))
    if not indices:
        _info("Nothing selected. Exiting.")
        return
    chosen = [entries[i - 1] for i in indices]

    # Enforce: at most one per server.
    seen = {}
    for server, snap in chosen:
        if server.id in seen:
            raise CheckFailed(
                f"Multiple selections for server {server.hostname!r} "
                f"({seen[server.id].name!r} and {snap.name!r}). "
                f"Only one revert per server per run."
            )
        seen[server.id] = snap

    _section("Confirm revert")
    for server, snap in chosen:
        _emit(f"  WILL REVERT {server.hostname} -> {snap.name!r}")
    _warn("Reverting will drop all current state on those VMs.")
    if not _ask_yes_no("Proceed?", default_yes=False):
        _info("Cancelled.")
        return

    # Revert each in sequence. Use post_revert_wait_for_ssh for the
    # canonical verify_winrm.py-style post-revert gate (grace +
    # wait_for_ssh + hard_reset recovery if needed).
    from orchestrator.core.baseline_execution import post_revert_wait_for_ssh
    results = []
    for server, snap in chosen:
        _section(f"Revert {server.hostname} -> {snap.name!r}")
        provider = _build_provider(session, credentials, server)
        infra_type = server.server_infra_type.value
        if infra_type == "vsphere_vm":
            ref = {"snapshot_name": snap.name, "snapshot_moref_id": snap.id}
        elif infra_type == "proxmox_vm":
            ref = {"snapshot_name": snap.id}
        else:
            ref = {"snapshot_id": snap.id, "snapshot_name": snap.name}
        try:
            new_ip = provider.restore_snapshot(server.server_infra_ref, ref)
            try:
                ready = provider.wait_for_vm_ready(server.server_infra_ref, timeout_sec=300)
            except Exception as e:
                ready = False
                _warn(f"wait_for_vm_ready raised: {e}")
            if not ready:
                _warn("VM not running in 300s; issuing hard_reset")
                provider.hard_reset(server.server_infra_ref)
                ready = provider.wait_for_vm_ready(server.server_infra_ref, timeout_sec=300)
                if not ready:
                    raise RuntimeError("hard_reset recovery also failed")
            if new_ip and new_ip != server.ip_address:
                _warn(f"IP changed {server.ip_address!r} -> {new_ip!r} (in-memory only; DB unchanged)")
                server.ip_address = new_ip
            post_revert_wait_for_ssh(
                provider, server.server_infra_ref,
                server.ip_address, server.os_family.value,
                timeout_sec=120,
            )
            _ok(f"{server.hostname} reverted and reachable at {server.ip_address}")
            results.append((server, snap, "ok", server.ip_address))
        except Exception as e:
            _fail(f"Revert failed: {e}")
            results.append((server, snap, f"fail: {e}", server.ip_address))
            continue

    _section("RESULT — Revert")
    for server, snap, status, ip in results:
        verb = "OK " if status == "ok" else "FAIL"
        _emit(f"  [{verb}] {server.hostname} ({ip}) :: {snap.name!r}  {status if status != 'ok' else ''}")
    _info("Log in to the reverted servers to verify state as needed.")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    global T
    from orchestrator.config.credentials import CredentialsStore
    from orchestrator.config.settings import load_config
    from orchestrator.models.database import SessionLocal, init_db

    config_path = os.path.join(REPO_ROOT, "orchestrator", "config", "orchestrator.yaml")
    config = load_config(config_path)
    init_db(config.database.url)
    cred_path = os.path.join(REPO_ROOT, "orchestrator", "config", "credentials.json")
    credentials = CredentialsStore(cred_path)
    session = SessionLocal()

    ts = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    run_root = Path(SCRIPT_DIR) / "snapshot_tester_runs" / ts
    T = Transcript(run_root)
    _section(f"snapshot_tester.py  run={ts}")
    _info(f"Transcript: {run_root / 'transcript.log'}")

    try:
        # Mode can come from the first CLI arg (create/delete/revert) or
        # from an interactive prompt when no arg is given.
        mode_from_arg = None
        if len(sys.argv) > 1:
            arg = sys.argv[1].strip().lower()
            aliases = {
                "create": "create", "c": "create", "new": "create", "1": "create",
                "delete": "delete", "d": "delete", "del": "delete", "rm": "delete", "2": "delete",
                "revert": "revert", "r": "revert", "restore": "revert", "3": "revert",
            }
            mode_from_arg = aliases.get(arg)
            if mode_from_arg is None:
                _fail(
                    f"Unknown mode {sys.argv[1]!r}. "
                    f"Use one of: create, delete, revert (or omit for menu)."
                )
                return 2
            _info(f"Mode from CLI arg: {mode_from_arg}")

        if mode_from_arg is None:
            _section("Top-level mode")
            _emit("  1. Create test snapshot(s)  (verify services running, then snapshot)")
            _emit("  2. Delete test snapshot(s)  (any whose name starts with 'test_')")
            _emit("  3. Revert to test snapshot(s)  (multi-select, one per server)")
            n = _ask_int("  Select (1-3): ", 1, 3)
            mode = {1: "create", 2: "delete", 3: "revert"}[n]
        else:
            mode = mode_from_arg

        if mode == "create":
            mode_create(session, credentials)
        elif mode == "delete":
            mode_delete(session, credentials)
        elif mode == "revert":
            mode_revert(session, credentials)
        return 0

    except CheckFailed as e:
        _section("RESULT")
        _fail("Aborted", detail=str(e))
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
        try: session.close()
        except Exception: pass
        if T is not None:
            T.close()


if __name__ == "__main__":
    sys.exit(main())
