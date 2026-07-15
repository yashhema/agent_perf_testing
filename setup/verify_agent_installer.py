#!/usr/bin/env python3
"""Interactive AgentInstaller validator (non-managed agent flow).

Sibling of verify_package_group.py. Lets an admin dry-run the exact
sequence the Phase A worker would run, against a real target, so broken
command lists are caught BEFORE a Grouped Test is submitted.

Three modes:

  MODE 1 -- full round-trip:
    1. Pick server     -- only servers with role=target are shown
    2. Pick agent      -- from agents table
    3. Auto-resolve installer -- exactly one agent_installers row must
                                have agent_id=<agent> and os_match_regex
                                that matches the server's OS. 0 or >1 -> fail.
    4. Auto-find OS snapshot -- SnapshotORM row with server_id=<server>
                                and parent_id IS NULL. Exactly one expected.
    5. Revert the server to that OS snapshot.
    6. Round-trip verify, stop-on-first-failure:
         a) pre-check detection     -- expect CLEAN (no agent present)
         b) download_agent
         c) extract_agent           -- skipped when extraction_command empty
         d) download_script / extract_script (if installer has script package)
         e) install_command
         f) status_command          -- expect success
         g) post-install detection  -- verify_running-equivalent: expect the
                                       agent's service in the RUNNING state
                                       (same gate the real run uses)
         h) uninstall_command       -- if installer defines one
         i) post-uninstall detection -- expect CLEAN

  MODE 2 -- install only (no uninstall at the end):
    Same as MODE 1 stages a-g, then stops. The agent is left installed
    on the target. Useful when you want a target prepared with a known
    agent build for downstream manual testing without immediately tearing
    it back down.

  MODE 3 -- uninstall only (target must already have the agent installed):
    1. Pick server
    2. Pick agent
    3. Auto-resolve installer (must define uninstall_command)
    4. NO revert (revert would undo what we're testing)
    5. Pre-check detection -- expect DETECTED (warn if clean)
    6. Run uninstall_command with verbose logs
    7. Post-uninstall detection -- expect CLEAN

No DB writes at any point.

Every command prints its full stdout, stderr, downloaded log file (if
log_path is set on the step), exit code, duration, and regex-match
verdict. A full transcript plus per-step log artifacts are persisted
under ~/.verify_agent_installer_runs/<timestamp>/ (per-user home, so
sudo runs don't leave root-owned dirs in the repo).

Flags (this script is interactive; these are read from argv):
    --snapshot-revert-check   after install+verify, snapshot the installed state,
                              REVERT to it, and re-check the agent -- reproduces
                              the real test's disk-only revert and catches
                              "installed but not auto-start" (e.g. Tanium comes
                              back stopped) before a real run. Temporary snapshot
                              is deleted afterwards.
    --keep-snapshot           keep that temporary snapshot instead of deleting it.

Usage:
    python verify_agent_installer.py
    python verify_agent_installer.py --snapshot-revert-check   # mode 1/2/4
"""

from __future__ import annotations

import os
import re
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
    """Mirrors everything printed to stdout into a log file."""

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


def _ask_yes_no(prompt: str, default_yes: bool = True) -> bool:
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


def _print_resolved_credentials(credentials, server, cred_path: str) -> None:
    """Print which credential entry will be used and the connection target.

    Intended to give the operator a chance to manually verify the username/
    password against the box (e.g. via a separate WinRM / SSH tool) BEFORE
    the script reverts the snapshot. Prints the password in clear text on
    purpose -- this script is interactive and only run by an admin who has
    DB access anyway. Run from a private terminal.
    """
    os_family = server.os_family.value if server.os_family else "linux"
    raw = credentials.raw_data
    servers_section = raw.get("servers", {}) if isinstance(raw, dict) else {}
    by_id_keys = sorted((servers_section.get("by_server_id") or {}).keys())
    by_os_keys = sorted((servers_section.get("by_os_type") or {}).keys())

    cred = credentials.get_server_credential(server.id, os_family)
    # Identify which key in credentials.json actually matched.
    matched = None
    by_id = servers_section.get("by_server_id", {}) or {}
    by_os = servers_section.get("by_os_type", {}) or {}
    if str(server.id) in by_id:
        matched = f"by_server_id[{server.id}]"
    elif os_family in by_os:
        matched = f"by_os_type[{os_family}]"

    _section("Credentials resolution (manual verification)")
    _info(f"credentials.json: {cred_path}")
    _info(f"lookup cascade tried: by_server_id[{server.id}] -> by_os_type[{os_family}]")
    _info(f"available keys: by_server_id={by_id_keys}, by_os_type={by_os_keys}")
    if cred is None:
        _warn("NO credential resolved for this server. Probe will fail with "
              "auth/connect errors. Fix credentials.json before continuing.")
        return
    _info(f"matched entry:    {matched}")
    _info(f"username:         {cred.username}")
    _info(f"password:         {cred.password}")
    _info(f"target host:      {server.ip_address}")
    _info(f"os_family:        {os_family}")
    if os_family == "windows":
        _info(f"will connect via: WinRM http://{server.ip_address}:5985/wsman  (transport=ntlm)")
        _info("manual test (from another shell on the orchestrator):")
        _info(f"  python setup/troubleshoot_credentials.py --server {server.id}")
    else:
        _info(f"will connect via: SSH {cred.username}@{server.ip_address}:22")
        _info("manual test (from another shell on the orchestrator):")
        _info(f"  ssh {cred.username}@{server.ip_address}")
        _info(f"  python setup/troubleshoot_credentials.py --server {server.id}")
    _warn("Verify the above credentials work against the target NOW. After "
          "revert (mode 1) the snapshot's local account state is restored; "
          "if the snapshot has a stale password and credentials.json has a "
          "newer one (or vice versa), every subsequent WinRM/SSH call will "
          "fail with 401 / auth-rejected.")
    input("  >>> Press Enter to continue, or Ctrl-C to abort: ")


class CheckFailed(Exception):
    """Stops the script on first problem with a clear message."""


# ---------------------------------------------------------------------------
# OS-string helper (same shape as verify_package_group.build_os_string)
# ---------------------------------------------------------------------------
def build_os_string(server) -> str:
    if not server.os_vendor_family:
        raise CheckFailed(
            f"Server '{server.hostname}' has no os_vendor_family discovered. "
            "Run discovery before validating an installer."
        )
    parts = [server.os_vendor_family]
    if server.os_major_ver:
        parts.append(server.os_major_ver)
    if server.os_minor_ver:
        parts.append(server.os_minor_ver)
    return "/".join(parts)


def installer_os_str(server) -> str:
    """Format: '{vendor_family}/{major_ver}'. Matches the string that
    test_batch_worker._pick_installer and test_batch_precheck use to
    resolve agent_installers.os_match_regex. Examples: 'rhel/9',
    'windows/2022'."""
    vendor = (server.os_vendor_family or "").strip()
    major = (server.os_major_ver or "").strip()
    return f"{vendor}/{major}"


def detection_os_str(server) -> str:
    """Format: '{vendor_family} {os_family}', lower-cased. Matches the
    string that api.baseline_test_runs._verify_agents_on_server uses to
    resolve agent_detection_rules.os_regex. Example: 'rhel linux',
    'windows windows'."""
    os_family = server.os_family.value if server.os_family else ""
    os_vendor = server.os_vendor_family or ""
    return f"{os_vendor} {os_family}".strip().lower()


# ---------------------------------------------------------------------------
# Menu steps
# ---------------------------------------------------------------------------
def choose_server(session):
    from orchestrator.models.enums import ServerRole
    from orchestrator.models.orm import ServerORM

    servers = (
        session.query(ServerORM)
        .filter(ServerORM.role == ServerRole.target)
        .order_by(ServerORM.hostname)
        .all()
    )
    if not servers:
        raise CheckFailed("No servers with role=target in DB")

    _section("Step 1 - Choose target server")
    for i, s in enumerate(servers, start=1):
        os_tag = (
            f"{s.os_vendor_family}/{s.os_major_ver}"
            if s.os_vendor_family else "<os undiscovered>"
        )
        _emit(
            f"  {i}. {s.hostname}  ({s.ip_address}, "
            f"{s.os_family.value if s.os_family else '?'}, {os_tag})"
        )
    n = _ask_int(f"  Select (1-{len(servers)}): ", 1, len(servers))
    return servers[n - 1]


def choose_agent(session):
    from orchestrator.models.orm import AgentORM

    agents = session.query(AgentORM).order_by(AgentORM.name).all()
    if not agents:
        raise CheckFailed("No agents configured in DB")

    _section("Step 2 - Choose agent")
    for i, a in enumerate(agents, start=1):
        active = "" if getattr(a, "is_active", True) else " [inactive]"
        vendor = f" / {a.vendor}" if a.vendor else ""
        _emit(f"  {i}. {a.name}{vendor}  ({a.agent_type}){active}")
    n = _ask_int(f"  Select (1-{len(agents)}): ", 1, len(agents))
    return agents[n - 1]


def resolve_installer(session, agent, server):
    """Return the single agent_installers row matching (agent, server OS).
    Fails if 0 or >1 match."""
    from orchestrator.models.orm import AgentInstallerORM

    candidates = (
        session.query(AgentInstallerORM)
        .filter(AgentInstallerORM.agent_id == agent.id)
        .all()
    )
    if not candidates:
        raise CheckFailed(
            f"No agent_installers row for agent '{agent.name}'. "
            f"Configure one at /admin/agent-installers first."
        )

    target_os = installer_os_str(server)
    _info(
        f"Matching installer os_match_regex against: {target_os!r}  "
        f"(format: '{{vendor_family}}/{{major_ver}}')"
    )
    _info(
        f"  (os_vendor_family={server.os_vendor_family!r}, "
        f"os_family={server.os_family.value if server.os_family else None!r}, "
        f"os_major_ver={server.os_major_ver!r})"
    )
    matches = []
    for inst in candidates:
        try:
            # Production path (test_batch_worker._pick_installer,
            # test_batch_precheck) matches case-sensitively; match that.
            hit = re.search(inst.os_match_regex, target_os)
            verdict = "MATCH" if hit else "no match"
            _emit(
                f"    installer #{inst.id}  os_match_regex="
                f"{inst.os_match_regex!r}  ->  {verdict}"
            )
            if hit:
                matches.append(inst)
        except re.error as e:
            _warn(
                f"installer #{inst.id} has invalid os_match_regex "
                f"{inst.os_match_regex!r}: {e}"
            )

    if not matches:
        raise CheckFailed(
            f"No installer for agent '{agent.name}' matches OS "
            f"string {target_os!r}. Tried regexes: "
            f"{[i.os_match_regex for i in candidates]}. See per-regex "
            f"verdicts above. Fix by updating os_match_regex on the "
            f"intended installer so it matches {target_os!r}."
        )
    if len(matches) > 1:
        raise CheckFailed(
            f"Multiple installers for agent '{agent.name}' match OS "
            f"string {target_os!r}: ids={[i.id for i in matches]} "
            f"with regexes {[i.os_match_regex for i in matches]}. "
            f"Tighten so exactly one applies."
        )
    inst = matches[0]
    _ok(
        f"Installer resolved: #{inst.id} os_match_regex="
        f"{inst.os_match_regex!r}"
    )
    _info(f"agent_package_url = {inst.agent_package_url}")
    if inst.script_package_url:
        _info(f"script_package_url = {inst.script_package_url}")
    _info(
        f"install_command has {len(inst.install_command or [])} step(s); "
        f"uninstall_command has "
        f"{len(inst.uninstall_command or []) if inst.uninstall_command else 0} "
        f"step(s)"
    )
    return inst


def resolve_os_snapshot(session, server):
    """Return the OS baseline (root) snapshot for the server.

    Robust resolution that matches how the orchestrator run path identifies the
    OS baseline, so the verifier no longer chokes on leftover/orphaned root
    snapshots a real run tolerates (see GROUPED_TEST: the UI 'clean snapshot'
    precheck only removes NON-root snapshots, so extra roots can pile up):

      1. server.root_snapshot_id — the canonical OS-baseline pointer set by
         'Prepare & Snapshot'. Authoritative when present, on this server, and
         not archived.
      2. else roots (parent_id IS NULL), EXCLUDING archived. Exactly one -> use.
      3. else disambiguate by the OS-baseline naming convention (name starts
         with 'root-'; test snapshots are 'batch{N}-...'). Unique match -> use.
      4. else fail, listing the candidates to clean up.
    """
    from orchestrator.models.orm import SnapshotORM

    # 1. Canonical pointer wins.
    rsid = getattr(server, "root_snapshot_id", None)
    if rsid:
        snap = session.get(SnapshotORM, rsid)
        if (snap is not None and snap.server_id == server.id
                and not getattr(snap, "is_archived", False)):
            _ok(f"OS snapshot: #{snap.id} name={snap.name!r} "
                f"(via server.root_snapshot_id)")
            return snap
        _info(f"server.root_snapshot_id={rsid} unusable "
              f"(missing / wrong server / archived) — falling back to root scan")

    # 2. Live (non-archived) roots.
    roots = (
        session.query(SnapshotORM)
        .filter(
            SnapshotORM.server_id == server.id,
            SnapshotORM.parent_id.is_(None),
            SnapshotORM.is_archived.isnot(True),
        )
        .all()
    )
    if not roots:
        raise CheckFailed(
            f"No OS baseline snapshot (parent_id IS NULL, not archived) for "
            f"server '{server.hostname}'. Run 'Prepare & Snapshot' first."
        )
    if len(roots) == 1:
        snap = roots[0]
        _ok(f"OS snapshot: #{snap.id} name={snap.name!r}")
        return snap

    # 3. Multiple roots — pick the one matching the OS-baseline naming.
    named = [r for r in roots if (r.name or "").startswith("root-")]
    if len(named) == 1:
        snap = named[0]
        leftovers = [(r.id, r.name) for r in roots if r.id != snap.id]
        _info(f"{len(roots)} live root snapshots present; picked the OS baseline "
              f"by 'root-' naming. Leftover/orphaned roots to clean up "
              f"(run setup/diagnose_snapshot_tree.py): {leftovers}")
        _ok(f"OS snapshot: #{snap.id} name={snap.name!r} (by 'root-' name)")
        return snap

    # 4. Still ambiguous.
    raise CheckFailed(
        f"Server '{server.hostname}' has {len(roots)} live root snapshots "
        f"(ids={[r.id for r in roots]}) and none/several match the OS-baseline "
        f"'root-...' naming, and server.root_snapshot_id is not set. Run "
        f"setup/diagnose_snapshot_tree.py to see the tree, then clean up so "
        f"only the OS baseline remains rooted (or set root_snapshot_id)."
    )


# ---------------------------------------------------------------------------
# Revert
# ---------------------------------------------------------------------------
def revert_to_os(session, credentials, server, snap):
    from orchestrator.core.baseline_execution import wait_for_ssh
    from orchestrator.infra.hypervisor import create_hypervisor_provider
    from orchestrator.models.orm import LabORM

    lab = session.get(LabORM, server.lab_id)
    hyp_cred = credentials.get_hypervisor_credential(lab.hypervisor_type.value)
    provider = create_hypervisor_provider(
        hypervisor_type=lab.hypervisor_type.value,
        url=lab.hypervisor_manager_url,
        port=lab.hypervisor_manager_port,
        credential=hyp_cred,
    )

    _info(
        f"Reverting '{server.hostname}' to OS snapshot "
        f"'{snap.name}' (provider_ref={snap.provider_ref!r})"
    )
    try:
        new_ip = provider.restore_snapshot(
            server.server_infra_ref, snap.provider_ref,
        )
        provider.wait_for_vm_ready(server.server_infra_ref)
    except Exception as e:
        raise CheckFailed(f"Snapshot revert failed: {e}")
    if new_ip and new_ip != server.ip_address:
        _info(f"IP changed on revert: {server.ip_address} -> {new_ip}")
        server.ip_address = new_ip
    try:
        wait_for_ssh(
            server.ip_address,
            os_family=server.os_family.value,
            timeout_sec=180,
        )
    except Exception as e:
        raise CheckFailed(
            f"Server unreachable after revert: {e}. Check hypervisor console."
        )
    _ok("Revert complete, server reachable.")
    return provider


def snapshot_revert_check(session, credentials, server, agent, installer, cred,
                          cred_path, executor_box, os_family, keep_snapshot):
    """Reproduce the REAL test's disk-only-snapshot round trip on the installed
    box: snapshot the current (installed+running) state, REVERT to it, then
    re-check whether the agent is still running -- catching "installed but not
    set to auto-start" (e.g. Tanium comes back stopped while CrowdStrike, which
    is Automatic, comes back running) BEFORE a real run ever does. Cleans up the
    snapshot afterwards (unless keep_snapshot)."""
    from datetime import datetime
    from orchestrator.core.baseline_execution import wait_for_ssh
    from orchestrator.infra.hypervisor import create_hypervisor_provider
    from orchestrator.infra.remote_executor import create_executor
    from orchestrator.models.orm import LabORM
    from orchestrator.core.agent_installer_runner import run_step_list
    from orchestrator.services.agent_presence import detect_agent, enumerate_processes

    _section("Stage: snapshot-revert-check (reproduce the real test's disk-only revert)")
    lab = session.get(LabORM, server.lab_id)
    hyp_cred = credentials.get_hypervisor_credential(lab.hypervisor_type.value)
    provider = create_hypervisor_provider(
        hypervisor_type=lab.hypervisor_type.value,
        url=lab.hypervisor_manager_url, port=lab.hypervisor_manager_port,
        credential=hyp_cred)

    ts = datetime.now().strftime("%Y%m%d%H%M%S")
    snap_name = f"verify-revertcheck-{server.hostname}-{ts}"
    _info(f"Taking snapshot '{snap_name}' of the current installed state "
          "(disk-only / memory=False -- identical to the real test)...")
    # create_snapshot returns the provider ref DICT (snapshot_name /
    # snapshot_moref_id / snapshot_id) — restore_snapshot & delete_snapshot both
    # expect that dict, NOT the extracted id string.
    snap_ref = provider.create_snapshot(
        server.server_infra_ref, snapshot_name=snap_name,
        description="verify_agent_installer snapshot-revert-check (temporary)")
    ref_disp = (snap_ref.get("snapshot_moref_id") or snap_ref.get("snapshot_id")
                or snap_ref.get("snapshot_name"))
    _ok(f"snapshot created (ref={ref_disp!r})")

    try:
        _info("Reverting to that snapshot -- exactly what baseline_orchestrator does...")
        new_ip = provider.restore_snapshot(server.server_infra_ref, snap_ref)
        provider.wait_for_vm_ready(server.server_infra_ref)
        if new_ip and new_ip != server.ip_address:
            _info(f"IP changed on revert: {server.ip_address} -> {new_ip}")
            server.ip_address = new_ip
        wait_for_ssh(server.ip_address, os_family=os_family, timeout_sec=180)
        _ok("reverted + reachable.")
        try:
            executor_box[0].close()
        except Exception:
            pass
        executor_box[0] = create_executor(
            os_family=os_family, host=server.ip_address,
            username=cred.username, password=cred.password)
        ex = executor_box[0]

        # THE KEY CHECK — is the agent running AFTER the revert?
        pres = detect_agent(session, ex, server, agent)
        if pres.running:
            _ok(f"AFTER REVERT: {agent.name} is RUNNING ({pres.evidence}) -> it survives "
                "a disk-only revert; a real run WILL capture it.")
            return
        _fail(
            f"AFTER REVERT: {agent.name} is NOT running -- the real-test failure "
            "reproduced right here.",
            detail="A disk-only snapshot doesn't preserve the running process; the "
                   "service isn't set to auto-start. (A peer agent that comes back "
                   "running has its service = Automatic.)",
            hint="fill this installer's 'Agent Startup' section with the start command, "
                 "or set the service to auto-start at install and re-snapshot.")
        _emit("  process table after revert (is it installed-but-stopped?):")
        for ln in (enumerate_processes(ex, os_family) or "").splitlines()[:40]:
            _emit(f"    {ln}")

        # If Agent Startup steps exist, prove whether they recover it.
        su = ((installer.agent_startup or {}).get("steps")
              if isinstance(installer.agent_startup, dict) else None)
        if su:
            _info("Running the installer's Agent Startup steps to see if they recover it...")
            r = run_step_list(
                su, executor=ex, log_dir=None,
                timeout_sec=installer.command_timeout_sec or 120,
                **_param_injection_kwargs(session, server, agent, cred, cred_path))
            _render_step_executions(r.executions, "agent_startup (recover)")
            pres2 = detect_agent(session, ex, server, agent)
            if pres2.running:
                _ok(f"After Agent Startup: {agent.name} is now RUNNING -> that command "
                    "FIXES it. Make sure the Agent Startup section is filled for real runs.")
            else:
                _fail(f"After Agent Startup: {agent.name} STILL not running -- the startup "
                      "command didn't work (check shell: Windows uses cmd.exe / sc start; "
                      "Linux uses systemctl start) or the service name.")
        else:
            _warn("No Agent Startup steps defined -> a real run would fail the presence "
                  "gate here. Add the start command in the installer's Agent Startup "
                  "section (or set the service to auto-start + re-snapshot).")
    finally:
        if keep_snapshot:
            _info(f"--keep-snapshot: leaving '{snap_name}' (ref={ref_disp!r}) "
                  "on the hypervisor; delete it manually when done.")
        else:
            try:
                provider.delete_snapshot(server.server_infra_ref, snap_ref)
                _ok(f"cleanup: deleted temporary snapshot '{snap_name}'")
            except Exception as e:
                _warn(f"could not delete snapshot '{snap_name}': {e} -- delete it manually")


# ---------------------------------------------------------------------------
# Detection (service_regex rule + installer.status_command)
# ---------------------------------------------------------------------------
def _run_detection_rules(session, executor, server, agent):
    """Run all AgentDetectionRuleORM rows for this agent whose os_regex
    matches the server OS. Returns (present_bool, evidence_str)."""
    from orchestrator.models.orm import AgentDetectionRuleORM

    rules = (
        session.query(AgentDetectionRuleORM)
        .filter(AgentDetectionRuleORM.agent_id == agent.id)
        .all()
    )
    matched = []
    os_str = detection_os_str(server)
    _info(
        f"Agent '{agent.name}' has {len(rules)} detection rule(s). "
        f"Matching detection rule os_regex against: {os_str!r}  "
        f"(format: '{{vendor_family}} {{os_family}}', lower-cased)"
    )
    for r in rules:
        try:
            hit = re.search(r.os_regex, os_str, re.IGNORECASE)
            verdict = "MATCH" if hit else "no match"
            _emit(
                f"    rule #{r.id}  os_regex={r.os_regex!r}  "
                f"service_regex={r.service_regex!r}  ->  {verdict}"
            )
            if hit:
                matched.append(r)
        except re.error as e:
            _warn(
                f"rule #{r.id} has invalid os_regex "
                f"{r.os_regex!r}: {e}"
            )

    if not matched:
        return (
            None,
            f"no detection rule's os_regex matched OS string {os_str!r} "
            f"(see per-rule verdicts above)",
        )

    evidence_parts = []
    present = False
    for rule in matched:
        if rule.cmd_type == "bash":
            check_cmd = (
                f"systemctl list-units --type=service --all --no-pager "
                f"2>/dev/null | grep -iE '{rule.service_regex}' || true"
            )
        else:
            check_cmd = (
                "Get-Service | Where-Object {{ $_.Name -match "
                f"'{rule.service_regex}' }} | Format-Table -AutoSize"
            )
        try:
            res = executor.execute(check_cmd, timeout_sec=30)
            out = (res.stdout or "").strip()
            if out:
                present = True
                evidence_parts.append(
                    f"service_regex={rule.service_regex!r} -> matched"
                )
            else:
                evidence_parts.append(
                    f"service_regex={rule.service_regex!r} -> no match"
                )
        except Exception as e:
            evidence_parts.append(
                f"service_regex={rule.service_regex!r} -> check error: {e}"
            )
    return (present, "; ".join(evidence_parts))


def _run_version_check(session, executor, server, agent):
    """Run AgentDetectionRuleORM.version_cmd for every rule whose os_regex
    matches the server OS and that has a non-empty version_cmd.

    Prints each command's exit, stdout, stderr. Read-only: no failure
    raised — operators just want to see the version string the installer
    actually produced. Returns the number of commands run.
    """
    from orchestrator.models.orm import AgentDetectionRuleORM

    os_str = detection_os_str(server)
    rules = (
        session.query(AgentDetectionRuleORM)
        .filter(AgentDetectionRuleORM.agent_id == agent.id)
        .all()
    )
    runnable = []
    for r in rules:
        try:
            if re.search(r.os_regex, os_str, re.IGNORECASE) and r.version_cmd:
                runnable.append(r)
        except re.error:
            continue

    if not runnable:
        _info(
            "No detection rule with a version_cmd matched this server's OS "
            f"({os_str!r}) for agent '{agent.name}'. Skipping version check. "
            "Set version_cmd on the matching AgentDetectionRule to enable."
        )
        return 0

    for r in runnable:
        _emit(f"  rule #{r.id}  version_cmd: {r.version_cmd}")
        try:
            res = executor.execute(r.version_cmd, timeout_sec=30)
            _emit(f"    exit={res.exit_code}")
            for line in (res.stdout or "").splitlines():
                _emit(f"    [stdout] {line}")
            for line in (res.stderr or "").splitlines():
                _emit(f"    [stderr] {line}")
            if res.exit_code == 0 and (res.stdout or "").strip():
                _ok("Version captured.")
            elif res.exit_code != 0:
                _warn(f"version_cmd exited non-zero ({res.exit_code}).")
            else:
                _warn("version_cmd produced no stdout.")
        except Exception as e:
            _warn(f"version_cmd raised: {e}")

    return len(runnable)


def _run_status_command(executor, installer):
    """Run installer.status_command. Return (success_bool, stdout+stderr)."""
    try:
        res = executor.execute(installer.status_command, timeout_sec=60)
        combined = (
            f"exit={res.exit_code}\n--- stdout ---\n"
            f"{res.stdout or ''}\n--- stderr ---\n{res.stderr or ''}"
        )
        return (res.exit_code == 0, combined)
    except Exception as e:
        return (False, f"exception: {e}")


def detection_stage(session, executor, server, agent, installer, *, expect_clean: bool, label: str):
    """Assert the expected agent state, mirroring the EXACT production gate
    for each case so a green verifier predicts a green real run:

      * expect_clean=False (post-install): identical to orchestration's
        verify_running — services.agent_presence.detect_agent, which requires a
        service in the RUNNING state matching service_regex. status_command is
        shown for info only; prod's verify_running does NOT use it as the gate.

      * expect_clean=True (pre-install / post-uninstall): mirrors the prod clean
        gate (services.clean_os_check) — 'detected' if EITHER a detection rule
        OR the installer status_command fires. Prefer false positives so we
        never proceed on a dirty box.
    """
    _section(f"Detection - {label}")

    if not expect_clean:
        # ---- post-install: byte-for-byte the same check the real run uses ----
        from orchestrator.services.agent_presence import detect_agent
        _emit("  [post-install check == orchestration verify_running "
              "(agent_presence.detect_agent, --state=running)]")
        presence = detect_agent(session, executor, server, agent)
        for line in (presence.diagnostics or "").splitlines():
            _emit(f"    {line}")
        # status_command is shown as an extra signal but is NOT the gate here,
        # exactly as prod verify_running ignores it.
        status_ok, status_ev = _run_status_command(executor, installer)
        _emit(f"  (info only) status_command exit {'OK' if status_ok else 'FAIL'} "
              f"— NOT used by verify_running:")
        for line in status_ev.splitlines():
            _emit(f"    {line}")
        if not presence.running:
            raise CheckFailed(
                f"{label}: agent NOT running per the verify_running probe — this "
                f"is the SAME gate the real run uses, so the run would fail here "
                f"too. matched_rule_ids={presence.matched_rule_ids}, "
                f"running_rule_id={presence.rule_id}, "
                f"os_str={presence.os_str_used!r}. Per the trace above: the "
                f"service is not running, OR service_regex does not match the "
                f"running unit's name, OR no detection rule matched the OS "
                f"string. (status_command was "
                f"{'OK' if status_ok else 'FAIL'} but verify_running ignores it.)"
            )
        _ok(f"{label}: agent RUNNING via rule #{presence.rule_id} "
            f"({presence.evidence}) — matches orchestration's verify_running.")
        return

    # ---- pre-install / post-uninstall: mirror services.clean_os_check ----
    rule_present, rule_ev = _run_detection_rules(session, executor, server, agent)
    _emit(f"  detection rules: {rule_ev}")
    status_ok, status_ev = _run_status_command(executor, installer)
    _emit(f"  status_command exit {'OK' if status_ok else 'FAIL'}:")
    for line in status_ev.splitlines():
        _emit(f"    {line}")
    # detected = (rule fired) OR (status_command success); None rule -> status only
    detected = bool(rule_present) or status_ok
    if detected:
        raise CheckFailed(
            f"{label}: agent is present on server (detection rule or "
            f"status_command returned positive). Clean the server before "
            f"running the script."
        )
    _ok(f"{label}: clean — no agent detected (detected={detected}).")


# ---------------------------------------------------------------------------
# Running a step with verbose output
# ---------------------------------------------------------------------------
def _render_executions(executions, step_label: str):
    """Pretty-print every CommandExecution in a CommandListResult."""
    for ex in executions:
        _emit("")
        _emit(f"  --- {step_label} [step {ex.index}] ---")
        kind = getattr(ex, "kind", "command")
        _emit(f"    [CMD]     {ex.cmd_redacted}  (kind={kind})")
        _emit(f"    [WHERE]   {ex.where}")
        env = getattr(ex, "injected_env", None)
        if env:
            for k, v in env.items():
                _emit(f"    [ENV]     {k}={v}")
        xc = getattr(ex, "executed_cmd", None)
        if xc and xc != ex.cmd_redacted:
            _emit(f"    [EXEC]    {xc}")
        sp = getattr(ex, "script_path", None)
        if sp:
            pre = getattr(ex, "preamble_lines", 0) or 0
            _emit(f"    [SCRIPT]  executed copy: {sp}")
            if pre:
                _emit(f"    [SCRIPT]  your code starts at file line {pre + 1} "
                      f"(file line L -> your line L-{pre})")
        _emit(f"    [EXIT]    {ex.exit_code}")
        _emit(f"    [DURATION] {ex.duration_sec:.2f}s")
        if ex.regex_matched is not None:
            _emit(f"    [REGEX]   matched={ex.regex_matched}")
        _emit("    --- stdout ---")
        for line in (ex.stdout or "").splitlines() or ["(empty)"]:
            _emit(f"      {line}")
        _emit("    --- stderr ---")
        for line in (ex.stderr or "").splitlines() or ["(empty)"]:
            _emit(f"      {line}")
        if ex.log_content is not None:
            _emit(f"    --- log file ({ex.log_local_path}) ---")
            for line in ex.log_content.splitlines() or ["(empty)"]:
                _emit(f"      {line}")
        if ex.failure_reason:
            _emit(f"    [FAIL]    {ex.failure_reason}")


def run_step(label: str, log_dir: Path, fn):
    """Run one stage; render outputs; raise CheckFailed on failure."""
    _section(f"Stage: {label}")
    log_dir.mkdir(parents=True, exist_ok=True)
    result = fn(log_dir)
    _render_executions(result.executions, label)
    if not result.success:
        raise CheckFailed(
            f"Stage '{label}' failed: {result.failure_reason} "
            f"(failed_index={result.failed_index})"
        )
    _ok(f"Stage '{label}' passed ({len(result.executions)} command(s))")


def _param_injection_kwargs(session, server, agent, cred, cred_path):
    """Build the parameter-dictionary kwargs shared by install/uninstall
    (run_command_list) and SingleTime/Live Action (run_step_list): per-agent
    params + AGENT_PARAMS_JSON, MONITORED_DIRS_JSON, file_archive_url, and the
    target host + creds (the creds are exposed only to where=orchestrator
    steps inside the runner)."""
    from orchestrator.config.agent_parameters import (
        AgentParameterStore, build_injection, default_store_path,
    )
    from orchestrator.services.agent_set_config import derive_directories_for_agent
    from orchestrator.core.agent_installer_runner import make_file_archive_url
    os_family = server.os_family.value if server.os_family else "linux"
    store = AgentParameterStore(default_store_path(cred_path))
    env, ptypes, redact = build_injection(store, agent.id)
    dirs = derive_directories_for_agent(session, server, agent.id)
    return dict(
        os_family=os_family, env=env, param_types=ptypes, redact_values=redact,
        target_credential=(cred.username, cred.password),
        target_host=server.ip_address,
        monitored_directories=dirs,
        file_archive_url=make_file_archive_url(),
    )


def _explain_script_error(ex):
    """For a failed script step, map the interpreter's reported line number back
    to the operator's own script line and surface a one-line [ERROR] summary.

    The executed file is `preamble + operator body`, so a traceback that says
    `File "...0.script.py", line L` corresponds to operator-script line
    (L - preamble_lines). Returns a list of lines to print, or [] if nothing
    useful could be extracted (the raw stderr is always shown separately)."""
    stderr = ex.stderr or ""
    script_path = getattr(ex, "script_path", None)
    preamble = getattr(ex, "preamble_lines", 0) or 0
    out = []

    # Find the deepest traceback frame that points at the executed script file
    # (ignore frames inside libraries). Match on basename so a path rewritten by
    # the interpreter still lines up.
    file_line = None
    base = os.path.basename(script_path) if script_path else None
    for m in re.finditer(r'File "([^"]+)", line (\d+)', stderr):
        path, ln = m.group(1), int(m.group(2))
        if base is None or os.path.basename(path) == base:
            file_line = ln  # keep the last (deepest) match
    # Final exception line is the last non-empty stderr line (e.g. "KeyError: x").
    exc = ""
    for ln in reversed(stderr.splitlines()):
        if ln.strip():
            exc = ln.strip()
            break

    if file_line is not None:
        op_line = file_line - preamble
        where = f"line {op_line}" if op_line >= 1 else f"file line {file_line} (in injected preamble)"
        out.append(f"    [ERROR]   {step_name(ex)} {where}: {exc}" if exc
                   else f"    [ERROR]   {step_name(ex)} {where}")
    elif exc:
        out.append(f"    [ERROR]   {exc}")
    return out


def step_name(ex):
    return f"{ex.kind} step {ex.index}"


def _render_step_executions(executions, step_label: str):
    """Pretty-print StepExecution items (SingleTime Setup / Live Action)."""
    for ex in executions:
        _emit("")
        _emit(f"  --- {step_label} [step {ex.index}] ---")
        _emit(f"    [STEP]    {ex.label}  (kind={ex.kind}, where={ex.where}, "
              f"on_failure={ex.on_failure})")
        env = getattr(ex, "injected_env", None)
        if env:
            for k, v in env.items():
                _emit(f"    [ENV]     {k}={v}")
        xc = getattr(ex, "executed_cmd", None)
        if xc and xc != ex.label:
            _emit(f"    [EXEC]    {xc}")
        _emit(f"    [EXIT]    {ex.exit_code}")
        _emit(f"    [DURATION] {ex.duration_sec:.2f}s")
        if ex.regex_matched is not None:
            _emit(f"    [REGEX]   matched={ex.regex_matched}")
        sp = getattr(ex, "script_path", None)
        if sp:
            pre = getattr(ex, "preamble_lines", 0) or 0
            _emit(f"    [SCRIPT]  executed copy: {sp}")
            if pre:
                _emit(f"    [SCRIPT]  your code starts at file line {pre + 1} "
                      f"(file line L -> your line L-{pre})")
        _emit("    --- stdout ---")
        for line in (ex.stdout or "").splitlines() or ["(empty)"]:
            _emit(f"      {line}")
        _emit("    --- stderr ---")
        for line in (ex.stderr or "").splitlines() or ["(empty)"]:
            _emit(f"      {line}")
        if ex.failure_reason:
            for line in _explain_script_error(ex):
                _emit(line)
            _emit(f"    [FAIL]    {ex.failure_reason}")


def _stats_readiness_stage(session, executor, server, agent):
    """Evaluate BOTH stats gates (collection + attribution) using the SAME
    functions the real run/report use. Prints the full 2-gate report + process
    table + the exact field to fix. Returns (ok: bool, reason: str). Does NOT
    raise — the final verdict reports stats capture AND live traffic together.
    """
    from orchestrator.services.agent_presence import check_stats_monitoring_ready
    _section("Stage: stats-collection readiness (COLLECTION + ATTRIBUTION gates)")
    result = check_stats_monitoring_ready(session, executor, server, [agent])
    for line in result.report_text.splitlines():
        _emit(f"  {line}")
    a = result.per_agent[0] if result.per_agent else None
    if result.ok:
        _ok(f"{agent.name}: stats WILL be captured (both gates pass).")
        return True, "collection + attribution gates pass"
    # Build a short reason naming the failing gate(s).
    parts = []
    if a and not a.collection_ok:
        parts.append("collection gate: emulator would record nothing "
                     f"(service_monitor_patterns={a.collection_patterns or 'EMPTY'})")
    if a and not a.attribution_ok:
        parts.append("attribution gate: report cannot label it "
                     f"(patterns={a.attribution_patterns or 'none'})")
    reason = "; ".join(parts) or "no live process matched"
    _fail(f"stats will NOT be captured for {agent.name}",
          detail=reason,
          hint="see the 2-gate report + process table above for the exact "
               "detection-rule service_regex / process_patterns to set")
    return False, reason


def _print_final_verdict(agent_name, server_str, stats_ok, stats_reason,
                         live_ok, live_reason):
    """Unambiguous end-of-run summary: will stats be captured? will live traffic
    work? Printed regardless of later-stage outcome."""
    def _yn(v):
        return "YES" if v is True else ("NO" if v is False else "N/A (not configured)")
    _section("FINAL VERDICT")
    _emit(f"  Agent: {agent_name or '?'}   Server: {server_str or '?'}")
    _emit(f"  STATS DATA CAPTURE : {_yn(stats_ok)}"
          + (f"   — {stats_reason}" if stats_ok is False and stats_reason else ""))
    _emit(f"  LIVE TRAFFIC       : {_yn(live_ok)}"
          + (f"   — {live_reason}" if live_ok is False and live_reason else ""))
    if stats_ok is False:
        _emit("  >>> Stats will read 0 in the dashboard until the gate above is fixed.")
    if live_ok is False:
        _emit("  >>> Live Action had a failing step (see the Live Action stage above).")


def _capture_agent_metrics(session, executor, server, agent, when: str):
    """Snapshot the agent's matched processes' CPU/mem at a point in time and
    print them. Returns {pid: ProcInfo}. Used before/after Live Action."""
    from orchestrator.services.agent_presence import capture_agent_process_metrics
    snap = capture_agent_process_metrics(session, executor, server, [agent])
    procs = (snap.get(agent.id) or {}).get("procs", [])
    if procs:
        _info(f"[{when}] {agent.name} monitored processes:")
        for p in procs:
            _emit(f"           {p.name} (pid={p.pid})  cpu={p.cpu}  mem={p.mem_mb}MB")
    else:
        _info(f"[{when}] {agent.name}: no matched processes captured.")
    return {p.pid: p for p in procs}


def _render_metric_delta(before: dict, after: dict, agent_name: str):
    """Show before->after CPU/mem per monitored process, so the operator can
    see Live Action's impact. (Windows CPU is cumulative seconds, so its delta
    is CPU consumed during the action; Linux %CPU is instantaneous.)"""
    _section(f"Live Action impact on {agent_name}'s monitored processes")
    pids = sorted(set(before) | set(after))
    if not pids:
        _info("no monitored processes captured before/after Live Action.")
        return
    for pid in pids:
        b = before.get(pid)
        a = after.get(pid)
        name = (a or b).name
        if b and a:
            _emit(f"  {name} (pid={pid}): cpu {b.cpu} -> {a.cpu} "
                  f"(delta {round(a.cpu - b.cpu, 2)})   "
                  f"mem {b.mem_mb} -> {a.mem_mb} MB "
                  f"(delta {round(a.mem_mb - b.mem_mb, 2)})")
        elif a and not b:
            _emit(f"  {name} (pid={pid}): STARTED during action  "
                  f"cpu={a.cpu} mem={a.mem_mb}MB")
        else:
            _emit(f"  {name} (pid={pid}): ENDED during action  "
                  f"(was cpu={b.cpu} mem={b.mem_mb}MB)")


def _build_live_action_context(session, server, agent, cred_path):
    """Shared setup for running Live Action / Post-Test steps: OS family + the
    per-agent injection (env/param types/redaction) + monitored directories.
    Used by the full round-trip AND the iterate modes so they inject identically."""
    os_family = server.os_family.value if server.os_family else "linux"
    from orchestrator.config.agent_parameters import (
        AgentParameterStore, build_injection, default_store_path,
    )
    from orchestrator.services.agent_set_config import derive_directories_for_agent
    pstore = AgentParameterStore(default_store_path(cred_path))
    env, ptypes, redact = build_injection(pstore, agent.id)
    monitored_dirs = derive_directories_for_agent(session, server, agent.id)
    return os_family, env, ptypes, redact, monitored_dirs


def _run_live_action_iter(session, executor, server, agent, installer, cred,
                          log_dir, ctx, timeout, single_cycle):
    """One Live Action run for iterate mode (with before/after impact capture).
    single_cycle forces number_of_cycles=1 / wait=0 so you're not stuck in a
    long wait while hunting for the right command. Never raises."""
    from orchestrator.core.agent_installer_runner import (
        run_live_action, make_file_archive_url,
    )
    os_family, env, ptypes, redact, monitored_dirs = ctx
    la_cfg = dict(installer.live_action or {})
    if not (isinstance(la_cfg, dict) and la_cfg.get("steps")):
        _info("Installer has no live_action steps to run.")
        return
    if single_cycle:
        la_cfg["number_of_cycles"] = 1
        la_cfg["wait_time_sec"] = 0
        _info("Iterate mode: forcing number_of_cycles=1, wait_time_sec=0 "
              "(edit the installer for full cadence).")
    _section("Live Action (iterate)")
    log_dir.mkdir(parents=True, exist_ok=True)
    before = _capture_agent_metrics(session, executor, server, agent, "before Live Action")
    results = run_live_action(
        la_cfg, executor=executor, os_family=os_family,
        env=env, param_types=ptypes, redact_values=redact,
        log_dir=log_dir / "live_action", timeout_sec=timeout,
        target_credential=(cred.username, cred.password),
        target_host=server.ip_address,
        monitored_directories=monitored_dirs,
        file_archive_url=make_file_archive_url(),
    )
    after = _capture_agent_metrics(session, executor, server, agent, "after Live Action")
    _render_metric_delta(before, after, agent.name)
    for ci, r in enumerate(results, 1):
        _render_step_executions(r.executions, f"live_action cycle {ci}")
    if results and all(r.success for r in results):
        _ok(f"Live Action ran ({len(results)} cycle(s)) — all steps passed.")
    else:
        _fail("Live Action had a failing step — adjust the command and re-run.")


def _run_post_test_iter(session, executor, server, agent, installer, cred,
                        log_dir, ctx, timeout):
    """One Post-Test Report run for iterate mode (validates it yields JSON).
    Never raises."""
    from orchestrator.core.agent_installer_runner import (
        run_step_list, validate_post_run_step, make_file_archive_url,
    )
    os_family, env, ptypes, redact, monitored_dirs = ctx
    try:
        pr_step = validate_post_run_step(installer.post_run_step)
    except Exception as e:
        _warn(f"post_run_step is invalid: {e}")
        return
    if not pr_step:
        _info("Installer has no post_run_step to run.")
        return
    _section("Post-Test Report (iterate)")
    log_dir.mkdir(parents=True, exist_ok=True)
    res = run_step_list(
        [pr_step], executor=executor, os_family=os_family,
        env=env, param_types=ptypes, redact_values=redact,
        log_dir=log_dir / "post_run_step", timeout_sec=timeout,
        target_credential=(cred.username, cred.password),
        target_host=server.ip_address,
        monitored_directories=monitored_dirs,
        file_archive_url=make_file_archive_url(),
    )
    _render_step_executions(res.executions, "post_run_step")
    if not res.success:
        _fail(f"Post-Test Report step failed: {res.failure_reason}")
        return
    raw = (res.executions[-1].stdout or "").strip() if res.executions else ""
    if not raw:
        _warn("Post-Test Report printed no stdout (expected a JSON object).")
        return
    import json as _json
    try:
        report = _json.loads(raw)
    except (ValueError, TypeError) as e:
        _fail(f"Post-Test Report stdout is not valid JSON: {e}")
        return
    _ok("Post-Test Report produced valid JSON:")
    for line in _json.dumps(report, indent=2).splitlines():
        _emit(f"    {line}")


def run_step_stage(label: str, log_dir: Path, fn):
    """Run a SingleTime/Live-Action step list stage (StepListResult)."""
    _section(f"Stage: {label}")
    log_dir.mkdir(parents=True, exist_ok=True)
    result = fn(log_dir)
    _render_step_executions(result.executions, label)
    if not result.success:
        raise CheckFailed(
            f"Stage '{label}' failed: {result.failure_reason} "
            f"(failed_index={result.failed_index})"
        )
    _ok(f"Stage '{label}' passed ({len(result.executions)} step(s))")


# ---------------------------------------------------------------------------
# Placeholders (mirror test_batch_worker._install_agent_once)
# ---------------------------------------------------------------------------
def _url_basename(url: str) -> str:
    from urllib.parse import urlparse
    return os.path.basename(urlparse(url).path) or "pkg"


def build_placeholders(installer):
    agent_pkg_path = (
        installer.agent_package_extraction_path.rstrip("/")
        + "/" + _url_basename(installer.agent_package_url)
    )
    ph = {
        "agent_package_url": installer.agent_package_url,
        "agent_package": agent_pkg_path,
        "agent_extract_dir": installer.agent_package_extraction_path,
    }
    if installer.script_package_url:
        script_pkg_path = (
            installer.script_package_extraction_path.rstrip("/")
            + "/" + _url_basename(installer.script_package_url)
        )
        ph.update({
            "script_package_url": installer.script_package_url,
            "script_package": script_pkg_path,
            "script_extract_dir": installer.script_package_extraction_path,
        })
    return ph


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    global T
    from orchestrator.config.credentials import CredentialsStore
    from orchestrator.config.settings import load_config
    from orchestrator.core.agent_installer_runner import (
        run_command_list, run_single, run_step_list, run_live_action,
        validate_post_run_step, make_file_archive_url, DEFAULT_TIMEOUT_SEC,
    )
    from orchestrator.infra.remote_executor import create_executor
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
    # Per-user home so `sudo python verify_agent_installer.py` does not
    # leave root-owned dirs inside the repo (matches snapshot_tester +
    # verify_winrm_soak conventions).
    run_root = (
        Path(os.path.expanduser("~"))
        / ".verify_agent_installer_runs" / ts
    )
    T = Transcript(run_root)
    _section(f"verify_agent_installer.py  run={ts}")
    _info(f"Transcript and per-stage logs: {run_root}")

    executor = None
    # Clear-cut verdicts accumulated as stages run, printed in the final summary
    # (None = not evaluated / not applicable, True = yes, False = no).
    stats_capture_ok = None
    stats_capture_reason = ""
    live_traffic_ok = None
    live_traffic_reason = ""
    verdict_agent_name = ""
    verdict_server = ""
    try:
        # -------- Mode --------
        _section("Step 0 - Mode")
        _emit("  1. Full round-trip   (install -> verify -> uninstall -> verify clean)")
        _emit("  2. Install only      (install -> verify; agent left installed)")
        _emit("  3. Uninstall only    (assumes agent already installed on target)")
        _emit("  4. Prepare           (revert -> install -> setup -> stats-readiness;")
        _emit("                        STOPS before Live Action; agent left installed+prepped)")
        _emit("  5. Live Action iterate (already-installed, NO revert; loop Live Action /")
        _emit("                        Post-Test Report to find the right command)")
        _emit("  6. Stats check       (already-installed, NO revert; loop the 2-gate")
        _emit("                        stats-readiness check — will stats be captured?)")
        mode = _ask_int("  Select (1-6): ", 1, 6)
        install_only = (mode == 2)
        uninstall_only = (mode == 3)
        prepare_only = (mode == 4)
        live_iterate = (mode == 5)
        stats_iterate = (mode == 6)
        # Optional: after install+verify, snapshot -> revert -> re-check the agent
        # (reproduces the real test's disk-only revert; catches "installed but
        # not auto-start"). CLI flags since this script is interactive.
        srevert_check = "--snapshot-revert-check" in sys.argv
        keep_snapshot = "--keep-snapshot" in sys.argv
        if srevert_check:
            _info("--snapshot-revert-check ON: after install+verify it will snapshot, "
                  "revert to it, and re-check the agent (reproduces the real run).")

        server = choose_server(session)
        agent = choose_agent(session)

        _section("Step 3 - Resolve installer")
        installer = resolve_installer(session, agent, server)
        if uninstall_only and not installer.uninstall_command:
            raise CheckFailed(
                f"Installer #{installer.id} has no uninstall_command - "
                f"nothing to verify in uninstall-only mode."
            )

        if uninstall_only:
            # Skip OS revert in uninstall-only mode -- reverting would wipe
            # the very agent we are trying to verify we can uninstall.
            _info(
                "Uninstall-only mode: skipping OS revert. Target server "
                "is assumed to already have the agent installed."
            )
            session.refresh(server)
            _print_resolved_credentials(credentials, server, cred_path)
            cred = credentials.get_server_credential(
                server.id, server.os_family.value,
            )
            executor = create_executor(
                os_family=server.os_family.value,
                host=server.ip_address,
                username=cred.username,
                password=cred.password,
            )

            timeout = installer.command_timeout_sec or DEFAULT_TIMEOUT_SEC
            placeholders = build_placeholders(installer)

            # Mode 3 has no revert and no hypervisor provider in scope.
            # Uninstall-side reboots use the bare wait_for_ssh + grace
            # pattern -- same as the production uninstall paths
            # (admin._attempt_uninstall_agents, clean_os_check._uninstall_agent_recheck).
            executor_box = [executor]

            def _uninstall_reboot_handler(wait_sec, _server=server):
                from orchestrator.core.baseline_execution import (
                    POST_POWER_GRACE_SEC, wait_for_ssh,
                )
                import time as _time
                try:
                    executor_box[0].close()
                except Exception:
                    pass
                os_fam = (
                    _server.os_family.value
                    if hasattr(_server.os_family, "value") else _server.os_family
                )
                _time.sleep(POST_POWER_GRACE_SEC)
                wait_for_ssh(_server.ip_address, os_family=os_fam, timeout_sec=wait_sec)
                cred2 = credentials.get_server_credential(_server.id, os_fam)
                executor_box[0] = create_executor(
                    os_family=os_fam, host=_server.ip_address,
                    username=cred2.username, password=cred2.password,
                )
                return executor_box[0]

            # Pre-check: warn (but do not fail) if nothing is there to
            # uninstall -- the admin may still want to confirm the
            # uninstall command is a safe no-op.
            _section("Detection - pre-uninstall")
            rule_present, rule_ev = _run_detection_rules(
                session, executor, server, agent,
            )
            _emit(f"  detection rules: {rule_ev}")
            status_ok, status_ev = _run_status_command(executor, installer)
            _emit(f"  status_command exit {'OK' if status_ok else 'FAIL'}:")
            for line in status_ev.splitlines():
                _emit(f"    {line}")
            if not (rule_present or status_ok):
                _warn(
                    "Agent does not appear present. Uninstall command "
                    "will still run but there may be nothing to remove."
                )
                if not _ask_yes_no("Continue anyway?", default_yes=False):
                    _info("User aborted.")
                    return 0
            else:
                _ok("Agent detected - proceeding to uninstall.")

            run_step(
                "uninstall_command", run_root / "01_uninstall",
                lambda d: run_command_list(
                    installer.uninstall_command,
                    executor=executor_box[0], placeholders=placeholders,
                    log_dir=d, timeout_sec=timeout,
                    reboot_handler=_uninstall_reboot_handler,
                    **_param_injection_kwargs(session, server, agent, cred, cred_path),
                ),
            )
            executor = executor_box[0]  # may have been rebuilt
            detection_stage(
                session, executor, server, agent, installer,
                expect_clean=True, label="post-uninstall",
            )

            _section("RESULT")
            _ok("Uninstall verified. Agent no longer detected on target.")
            _info(f"Transcript: {run_root / 'transcript.log'}")
            return 0

        if live_iterate or stats_iterate:
            # Modes 5 & 6: assume the agent is ALREADY installed+prepped (run
            # mode 4 first). NO revert / install / uninstall — connect to the
            # current live state and loop the chosen stage. Re-reads the
            # installer each iteration so DB/UI edits take effect immediately.
            _info(
                "Iterate mode: skipping OS revert + install. Target is assumed "
                "already installed & prepared (run mode 4 first)."
            )
            session.refresh(server)
            _print_resolved_credentials(credentials, server, cred_path)
            cred = credentials.get_server_credential(
                server.id, server.os_family.value,
            )
            executor = create_executor(
                os_family=server.os_family.value,
                host=server.ip_address,
                username=cred.username, password=cred.password,
            )
            timeout = installer.command_timeout_sec or DEFAULT_TIMEOUT_SEC
            it = 0
            while True:
                it += 1
                # Re-read from the DB so edits to live_action / post_run_step /
                # detection rules made between runs take effect now. expire_all()
                # forces the next queries (incl. detection rules) to reload.
                session.expire_all()
                installer = resolve_installer(session, agent, server)
                iter_dir = run_root / f"iter{it}"
                if stats_iterate:
                    _section(f"[iteration {it}] Stats check (2 gates)")
                    _stats_readiness_stage(session, executor, server, agent)
                else:
                    _emit("")
                    _emit("  Run which step(s)?  [1] Live Action   "
                          "[2] Post-Test Report   [3] both   [q] quit")
                    choice = input("  Select: ").strip().lower()
                    if choice in ("q", "quit"):
                        break
                    ctx = _build_live_action_context(session, server, agent, cred_path)
                    if choice in ("1", "3"):
                        _run_live_action_iter(session, executor, server, agent,
                                              installer, cred, iter_dir, ctx,
                                              timeout, single_cycle=True)
                    if choice in ("2", "3"):
                        _run_post_test_iter(session, executor, server, agent,
                                            installer, cred, iter_dir, ctx, timeout)
                    if choice not in ("1", "2", "3"):
                        _warn("Unrecognized choice — enter 1, 2, 3, or q.")
                        continue
                if not _ask_yes_no("Run again?", default_yes=True):
                    break
            _section("RESULT")
            _ok(f"Iterate session ended after {it} iteration(s).")
            _info(f"Transcript: {run_root / 'transcript.log'}")
            return 0

        # -------- Full round-trip (mode 1) / Install-only (2) / Prepare (4) --------
        snap = resolve_os_snapshot(session, server)

        _section("Step 4 - Confirm and revert")
        _info(f"About to revert '{server.hostname}' to OS snapshot '{snap.name}'.")
        _print_resolved_credentials(credentials, server, cred_path)
        if not _ask_yes_no("Proceed?", default_yes=True):
            _info("User declined. Exiting.")
            return 0
        provider = revert_to_os(session, credentials, server, snap)

        # Fresh executor AFTER revert (IP may have changed).
        session.refresh(server)
        cred = credentials.get_server_credential(
            server.id, server.os_family.value,
        )
        executor = create_executor(
            os_family=server.os_family.value,
            host=server.ip_address,
            username=cred.username,
            password=cred.password,
        )

        timeout = installer.command_timeout_sec or DEFAULT_TIMEOUT_SEC
        placeholders = build_placeholders(installer)

        # Reboot-aware execution. Mirror prod exactly:
        #   install path  -> post_revert_wait_for_ssh full ladder
        #                    (matches test_batch_worker._reboot_handler)
        #   uninstall path -> bare wait_for_ssh + grace
        #                    (matches admin._attempt_uninstall_agents +
        #                     clean_os_check._uninstall_agent_recheck)
        # executor_box lets the handler closure rebuild the session
        # in-place; we reassign `executor` after each reboot-capable
        # call so subsequent run_single / detection_stage uses the live one.
        executor_box = [executor]

        def _install_reboot_handler(wait_sec, _server=server, _provider=provider):
            from orchestrator.core.baseline_execution import post_revert_wait_for_ssh
            try:
                executor_box[0].close()
            except Exception:
                pass
            os_fam = (
                _server.os_family.value
                if hasattr(_server.os_family, "value") else _server.os_family
            )
            post_revert_wait_for_ssh(
                _provider, _server.server_infra_ref, _server.ip_address,
                os_fam, timeout_sec=wait_sec,
            )
            cred2 = credentials.get_server_credential(_server.id, os_fam)
            executor_box[0] = create_executor(
                os_family=os_fam, host=_server.ip_address,
                username=cred2.username, password=cred2.password,
            )
            return executor_box[0]

        def _uninstall_reboot_handler_rt(wait_sec, _server=server):
            from orchestrator.core.baseline_execution import (
                POST_POWER_GRACE_SEC, wait_for_ssh,
            )
            import time as _time
            try:
                executor_box[0].close()
            except Exception:
                pass
            os_fam = (
                _server.os_family.value
                if hasattr(_server.os_family, "value") else _server.os_family
            )
            _time.sleep(POST_POWER_GRACE_SEC)
            wait_for_ssh(_server.ip_address, os_family=os_fam, timeout_sec=wait_sec)
            cred2 = credentials.get_server_credential(_server.id, os_fam)
            executor_box[0] = create_executor(
                os_family=os_fam, host=_server.ip_address,
                username=cred2.username, password=cred2.password,
            )
            return executor_box[0]

        # -------- (a) pre-check detection: should be clean --------
        detection_stage(
            session, executor, server, agent, installer,
            expect_clean=True, label="pre-install (post-revert)",
        )

        # -------- (b,c) download + extract agent --------
        run_step(
            "download_agent", run_root / "01_download_agent",
            lambda d: run_single(
                installer.agent_package_download_command,
                executor=executor, placeholders=placeholders,
                log_dir=d, timeout_sec=timeout,
            ),
        )
        if installer.agent_package_extraction_command and installer.agent_package_extraction_command.strip():
            run_step(
                "extract_agent", run_root / "02_extract_agent",
                lambda d: run_single(
                    installer.agent_package_extraction_command,
                    executor=executor, placeholders=placeholders,
                    log_dir=d, timeout_sec=timeout,
                ),
            )
        else:
            _info(
                "Installer has no extraction command - skipping stage 02 "
                "(RPM/DEB/MSI package: install_command installs directly)"
            )

        # -------- (d) script package (optional) --------
        if installer.script_package_url:
            run_step(
                "download_script", run_root / "03_download_script",
                lambda d: run_single(
                    installer.script_package_download_command,
                    executor=executor, placeholders=placeholders,
                    log_dir=d, timeout_sec=timeout,
                ),
            )
            run_step(
                "extract_script", run_root / "04_extract_script",
                lambda d: run_single(
                    installer.script_package_extraction_command,
                    executor=executor, placeholders=placeholders,
                    log_dir=d, timeout_sec=timeout,
                ),
            )
        else:
            _info("Installer has no script package - skipping 03/04 stages")

        # -------- (e) install command list --------
        run_step(
            "install_command", run_root / "05_install",
            lambda d: run_command_list(
                installer.install_command,
                executor=executor_box[0], placeholders=placeholders,
                log_dir=d, timeout_sec=timeout,
                reboot_handler=_install_reboot_handler,
                **_param_injection_kwargs(session, server, agent, cred, cred_path),
            ),
        )
        executor = executor_box[0]  # may have been rebuilt by reboot handler

        # -------- (f) status_command --------
        run_step(
            "status_command", run_root / "06_status_check",
            lambda d: run_single(
                installer.status_command,
                executor=executor, placeholders=placeholders,
                log_dir=d, timeout_sec=timeout,
            ),
        )

        # -------- (g) post-install detection --------
        detection_stage(
            session, executor, server, agent, installer,
            expect_clean=False, label="post-install",
        )

        # -------- (g.5) version check (read-only) --------
        _section("Version check - post-install")
        _run_version_check(session, executor, server, agent)

        # -------- (g.6/g.7) SingleTime Setup + Live Action --------
        # Mirror prod: SingleTime runs after install (before the load test);
        # Live Action runs as a standalone verify pass here (no load test).
        # Per-agent parameters are env-injected exactly as prod does.
        os_family = server.os_family.value if server.os_family else "linux"
        from orchestrator.config.agent_parameters import (
            AgentParameterStore, build_injection, default_store_path,
        )
        _pstore = AgentParameterStore(default_store_path(cred_path))
        la_env, la_ptypes, la_redact = build_injection(_pstore, agent.id)

        # The agent's monitored directories (OS-matched) are injected into every
        # SingleTime/Live Action step as MONITORED_DIRS_JSON — the same dirs the
        # emulator writes its file workload into, so a step script can exercise
        # the file-watching agent against them.
        from orchestrator.services.agent_set_config import (
            derive_directories_for_agent,
        )
        monitored_dirs = derive_directories_for_agent(session, server, agent.id)
        if monitored_dirs:
            _info(f"MONITORED_DIRS_JSON injected into steps: {monitored_dirs}")
        else:
            _info(
                "No monitored directories for this agent/OS — "
                "MONITORED_DIRS_JSON not injected (non-file agent)."
            )

        st_cfg = installer.singletime_setup or {}
        st_steps = st_cfg.get("steps") if isinstance(st_cfg, dict) else None
        if st_steps:
            run_step_stage(
                "singletime_setup", run_root / "08_singletime_setup",
                lambda d: run_step_list(
                    st_steps, executor=executor, os_family=os_family,
                    env=la_env, param_types=la_ptypes, redact_values=la_redact,
                    log_dir=d, timeout_sec=timeout,
                    target_credential=(cred.username, cred.password),
                    target_host=server.ip_address,
                    monitored_directories=monitored_dirs,
                    file_archive_url=make_file_archive_url(),
                ),
            )
        else:
            _info("Installer has no singletime_setup - skipping.")

        # -------- (g.7b) Agent Startup — validate the startup command --------
        # Run the installer's Agent Startup steps on the target (the SAME steps
        # the real run executes after each snapshot revert) so the operator can
        # validate the command SYNTAX actually executes and the agent ends up
        # running. No revert here — this is a live validation.
        # NOTE: Windows command steps run in cmd.exe (use `sc start` / `net
        # start`), Linux in bash (`systemctl start`). A non-zero exit is often
        # just "service already running" after a fresh install; the real gate is
        # the agent-running re-check below.
        su_cfg = installer.agent_startup or {}
        su_steps = su_cfg.get("steps") if isinstance(su_cfg, dict) else None
        if su_steps:
            _section("Stage: agent_startup (validate startup command; no revert)")
            su_dir = run_root / "08b_agent_startup"
            su_dir.mkdir(parents=True, exist_ok=True)
            su_result = run_step_list(
                su_steps, executor=executor, os_family=os_family,
                env=la_env, param_types=la_ptypes, redact_values=la_redact,
                log_dir=su_dir, timeout_sec=timeout,
                target_credential=(cred.username, cred.password),
                target_host=server.ip_address,
                monitored_directories=monitored_dirs,
                file_archive_url=make_file_archive_url(),
            )
            _render_step_executions(su_result.executions, "agent_startup")
            from orchestrator.services.agent_presence import detect_agent as _detect
            su_pres = _detect(session, executor, server, agent)
            if su_pres.running:
                if not su_result.success:
                    _warn("An Agent Startup step returned non-zero (likely "
                          "'service already running') but the agent IS running.")
                _ok(f"Agent running after Agent Startup ({su_pres.evidence}).")
            else:
                _fail(
                    "Agent is NOT running after Agent Startup — the startup "
                    "command did not bring the service up.",
                    detail=(su_result.failure_reason or "see step output above"),
                    hint="Check the command + shell: Windows command steps run in "
                         "cmd.exe (use `sc start \"Tanium Client\"` / `net start "
                         "csagent`), NOT PowerShell; Linux uses bash "
                         "(`systemctl start ...`, add sudo if the SSH account "
                         "isn't privileged). Use a script step with "
                         "language=powershell if you need PowerShell.",
                )
        else:
            _info("Installer has no agent_startup - skipping (a run would then "
                  "require the agent service to auto-start after revert, or it "
                  "will fail the new pre-flight presence gate).")

        # -------- (g.7c) snapshot-revert-check (optional; --snapshot-revert-check) --------
        # Reproduce the real test's disk-only-snapshot round trip: snapshot the
        # installed state, revert to it, and re-check the agent. Catches
        # "installed but not auto-start" (Tanium comes back stopped) BEFORE a run.
        if srevert_check:
            snapshot_revert_check(session, credentials, server, agent, installer,
                                  cred, cred_path, executor_box, os_family, keep_snapshot)
            _section("RESULT")
            _ok("snapshot-revert-check complete. Remaining stages (stats readiness, "
                "Live Action, and UNINSTALL) are SKIPPED for this mode — the box is "
                "left in the REVERTED state so you can inspect the agent yourself.")
            _info(f"Transcript: {run_root / 'transcript.log'}")
            return 0

        # -------- stats-collection readiness (BEFORE Live Action) --------
        # Both gates (collection + attribution) via the SAME functions the real
        # run/report use. Records a verdict (does not abort) so the final
        # summary can state stats AND live-traffic together.
        verdict_agent_name = agent.name
        verdict_server = f"{server.hostname} ({os_family})"
        stats_capture_ok, stats_capture_reason = _stats_readiness_stage(
            session, executor, server, agent)

        if prepare_only:
            # Mode 4: stop BEFORE Live Action. Agent is installed + set up +
            # stats-readiness reported; leave it running for mode 5/6 to iterate.
            _print_final_verdict(
                verdict_agent_name, verdict_server,
                stats_capture_ok, stats_capture_reason,
                live_traffic_ok, live_traffic_reason)
            _section("RESULT")
            _ok("Prepare complete: installed + set up, stopped BEFORE Live "
                "Action. Agent left installed. Use mode 5 (Live Action iterate) "
                "or mode 6 (Stats check) next — they skip revert/install.")
            _info(f"Transcript: {run_root / 'transcript.log'}")
            return 0

        la_cfg = installer.live_action or {}
        if isinstance(la_cfg, dict) and la_cfg.get("steps"):
            _section("Stage: live_action (standalone verify - cycles run back-to-back)")
            la_dir = run_root / "09_live_action"
            la_dir.mkdir(parents=True, exist_ok=True)
            # Capture monitored-process stats BEFORE the action so we can show
            # its real impact on the agent's processes afterwards.
            before_metrics = _capture_agent_metrics(
                session, executor, server, agent, "before Live Action")
            la_results = run_live_action(
                la_cfg, executor=executor, os_family=os_family,
                env=la_env, param_types=la_ptypes, redact_values=la_redact,
                log_dir=la_dir, timeout_sec=timeout,
                target_credential=(cred.username, cred.password),
                target_host=server.ip_address,
                monitored_directories=monitored_dirs,
                file_archive_url=make_file_archive_url(),
            )
            after_metrics = _capture_agent_metrics(
                session, executor, server, agent, "after Live Action")
            _render_metric_delta(before_metrics, after_metrics, agent.name)
            la_failed = False
            for ci, r in enumerate(la_results, 1):
                _render_step_executions(r.executions, f"live_action cycle {ci}")
                if not r.success:
                    la_failed = True
            live_traffic_ok = not la_failed
            if la_failed:
                live_traffic_reason = "a Live Action cycle had a failing step"
                _fail("Live Action verify failed (a cycle had a failing step)")
            else:
                _ok(f"Live Action verified ({len(la_results)} cycle(s)).")
        else:
            live_traffic_ok = None  # not configured
            _info("Installer has no live_action - skipping.")

        # -------- (g.8) Post-Test Report (orchestrator step -> JSON table) --------
        # Mirror prod Phase E: one orchestrator-side step that prints a JSON
        # object (which the dashboard renders as a key/value table). Here we run
        # it standalone (no load test) with the same injection, then json.loads
        # and pretty-print it so the operator can confirm it yields valid table
        # JSON before relying on it in a real run.
        try:
            pr_step = validate_post_run_step(installer.post_run_step)
        except Exception as e:
            pr_step = None
            _warn(f"post_run_step is invalid - skipping: {e}")
        if pr_step:
            _section("Stage: post_run_step (standalone verify - orchestrator step -> JSON)")
            pr_dir = run_root / "10_post_run_step"
            pr_dir.mkdir(parents=True, exist_ok=True)
            pr_res = run_step_list(
                [pr_step], executor=executor, os_family=os_family,
                env=la_env, param_types=la_ptypes, redact_values=la_redact,
                log_dir=pr_dir, timeout_sec=timeout,
                target_credential=(cred.username, cred.password),
                target_host=server.ip_address,
                monitored_directories=monitored_dirs,
                file_archive_url=make_file_archive_url(),
            )
            _render_step_executions(pr_res.executions, "post_run_step")
            if not pr_res.success:
                raise CheckFailed(
                    f"Post-Test Report step failed: {pr_res.failure_reason}")
            raw = (pr_res.executions[-1].stdout or "").strip() if pr_res.executions else ""
            if not raw:
                raise CheckFailed(
                    "Post-Test Report step printed no stdout (expected a JSON object)")
            import json as _json
            try:
                report = _json.loads(raw)
            except (ValueError, TypeError) as e:
                raise CheckFailed(
                    f"Post-Test Report stdout is not valid JSON: {e}. "
                    f"stdout was: {raw[:500]!r}")
            _ok("Post-Test Report produced valid JSON (rendered as a table in prod):")
            for line in _json.dumps(report, indent=2).splitlines():
                _emit(f"    {line}")
        else:
            _info("Installer has no post_run_step - skipping.")

        # -------- (h,i) uninstall and re-detect --------
        if install_only:
            _info(
                "Install-only mode: skipping uninstall stage. Agent remains "
                "installed on this target."
            )
            _print_final_verdict(
                verdict_agent_name, verdict_server,
                stats_capture_ok, stats_capture_reason,
                live_traffic_ok, live_traffic_reason)
            _section("RESULT")
            _ok("Install verified. Agent detected on target (left installed).")
            _info(f"Transcript: {run_root / 'transcript.log'}")
            return 0

        if installer.uninstall_command:
            run_step(
                "uninstall_command", run_root / "07_uninstall",
                lambda d: run_command_list(
                    installer.uninstall_command,
                    executor=executor_box[0], placeholders=placeholders,
                    log_dir=d, timeout_sec=timeout,
                    reboot_handler=_uninstall_reboot_handler_rt,
                    **_param_injection_kwargs(session, server, agent, cred, cred_path),
                ),
            )
            executor = executor_box[0]  # may have been rebuilt
            detection_stage(
                session, executor, server, agent, installer,
                expect_clean=True, label="post-uninstall",
            )
        else:
            _warn(
                "Installer has no uninstall_command - skipping uninstall "
                "round-trip. Agent remains installed on this target."
            )

        _print_final_verdict(
            verdict_agent_name, verdict_server,
            stats_capture_ok, stats_capture_reason,
            live_traffic_ok, live_traffic_reason)
        _section("RESULT")
        _ok("All stages passed. Installer round-trip verified.")
        _info(f"Transcript: {run_root / 'transcript.log'}")
        return 0

    except CheckFailed as e:
        _print_final_verdict(
            verdict_agent_name, verdict_server,
            stats_capture_ok, stats_capture_reason,
            live_traffic_ok, live_traffic_reason)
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
