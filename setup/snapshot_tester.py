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
import re
import sys
import tempfile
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


def _index_to_letter(i: int) -> str:
    """1 -> 'A', 26 -> 'Z', 27 -> 'AA', 28 -> 'AB', ..."""
    s = ""
    n = i
    while n > 0:
        n -= 1
        s = chr(ord("A") + (n % 26)) + s
        n //= 26
    return s


def _letter_to_index(label: str) -> Optional[int]:
    """'A' -> 1, 'Z' -> 26, 'AA' -> 27. None if not a valid letter label."""
    label = label.strip().upper()
    if not label or not label.isalpha():
        return None
    n = 0
    for ch in label:
        n = n * 26 + (ord(ch) - ord("A") + 1)
    return n


def _ask_multi_select_letters(prompt: str, count: int) -> List[int]:
    """Letter-based multi-select. Returns 1-based indices. Accepts:
    'A,C,E' or 'A C E' or 'A-C' or 'all'. Empty input = []."""
    if count < 1:
        return []
    max_label = _index_to_letter(count)
    while True:
        raw = input(prompt).strip()
        if not raw:
            return []
        if raw.lower() == "all":
            return list(range(1, count + 1))
        tokens: List[int] = []
        bad = False
        for chunk in raw.replace(",", " ").split():
            if "-" in chunk:
                try:
                    a, b = chunk.split("-", 1)
                except ValueError:
                    bad = True; break
                a_i = _letter_to_index(a)
                b_i = _letter_to_index(b)
                if a_i is None or b_i is None or a_i < 1 or b_i > count or a_i > b_i:
                    bad = True; break
                tokens.extend(range(a_i, b_i + 1))
            else:
                v = _letter_to_index(chunk)
                if v is None or v < 1 or v > count:
                    bad = True; break
                tokens.append(v)
        if bad or not tokens:
            print(
                f"  invalid selection. Enter letters A..{max_label} "
                f"(e.g. 'A,C' or 'A-C' or 'all')."
            )
            continue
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


def _choose_server(session, prompt="Step - Choose server", *, only_targets: bool = False):
    from orchestrator.models.enums import ServerRole
    from orchestrator.models.orm import ServerORM
    q = session.query(ServerORM).order_by(ServerORM.hostname)
    if only_targets:
        q = q.filter(ServerORM.role == ServerRole.target)
    servers = q.all()
    if not servers:
        raise CheckFailed(
            "No target servers in DB" if only_targets else "No servers in DB"
        )
    _section(prompt)
    for i, s in enumerate(servers, start=1):
        os_tag = f"{s.os_vendor_family}/{s.os_major_ver}" if s.os_vendor_family else "<os undiscovered>"
        role = s.role.value if s.role else "?"
        _emit(f"  {i}. {s.hostname}  ({s.ip_address}, role={role}, {os_tag})")
    n = _ask_int(f"  Select (1-{len(servers)}): ", 1, len(servers))
    return servers[n - 1]


def _pick_writable_run_root() -> Path:
    """Return a user-writable directory for per-run transcripts/logs.
    Intentionally NOT under setup/ — if anyone ever ran a sibling
    verify_*.py under sudo, their _runs/ dir would be root-owned and
    block future non-root runs. Prefer $HOME/.snapshot_tester_runs;
    fall back to tempfile.gettempdir()/snapshot_tester_runs.
    Never raises — returns whichever path worked."""
    candidates = [
        Path.home() / ".snapshot_tester_runs",
        Path(tempfile.gettempdir()) / "snapshot_tester_runs",
    ]
    for candidate in candidates:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            probe = candidate / ".write_probe"
            probe.touch()
            probe.unlink()
            return candidate
        except (PermissionError, OSError):
            continue
    # Last-ditch: current working directory (always user-writable
    # unless the user cd'd into something weird).
    cwd_fallback = Path.cwd() / ".snapshot_tester_runs"
    cwd_fallback.mkdir(parents=True, exist_ok=True)
    return cwd_fallback


def _choose_agent_sets_multi(session):
    """Let the admin multi-select SubgroupDefinitions. Returns list of
    rows sorted by ascending agent count (tie-break: id asc) — matches
    the order Phase B uses for child test creation, and ensures
    snapshot creation processes smallest cohorts first."""
    from orchestrator.models.orm import SubgroupDefinitionORM
    sets = session.query(SubgroupDefinitionORM).all()
    if not sets:
        raise CheckFailed("No agent_sets (SubgroupDefinitions) in DB")
    sets.sort(key=lambda a: (len(a.agents or []), a.id))
    _section("Step - Choose agent set(s) [multi-select, sorted by agent count]")
    for i, s in enumerate(sets, start=1):
        agent_count = len(s.agents or [])
        label = _index_to_letter(i)
        _emit(f"  {label}. #{s.id}  {s.name!r}  agents={agent_count}")
    max_label = _index_to_letter(len(sets))
    _info(f"Enter letters (e.g. 'A,C' or 'A-{max_label}' or 'all')")
    indices = _ask_multi_select_letters(f"  Select (A-{max_label}): ", len(sets))
    # Preserve the sort order in the returned selection — mode_create
    # iterates this list, so smallest cohorts get snapshotted first.
    return [sets[i - 1] for i in indices]


def _server_os_string(server) -> str:
    fam = server.os_family.value if server.os_family else ""
    vendor = server.os_vendor_family or ""
    return f"{vendor} {fam}".strip().lower()


def _enumerate_processes_for_match(executor, os_family: str) -> List[Tuple[str, str]]:
    """Return [(process_name, raw_line), ...] from the live target.
    process_name is what the emulator's psutil-based collector would
    see in proc.info['name'] — that's what service_monitor_patterns is
    matched against at runtime."""
    if os_family == "windows":
        cmd = (
            'powershell -Command "'
            "Get-Process | Sort-Object -Property CPU -Descending | "
            "Select-Object Id, ProcessName, CPU, "
            "@{N=\\\"WS_MB\\\";E={[math]::Round($_.WorkingSet64/1MB,1)}} | "
            'Format-Table -AutoSize | Out-String"'
        )
        try:
            r = executor.execute(cmd, timeout_sec=30)
        except Exception as e:
            return [("<probe-failed>", f"{e}")]
        out = []
        for line in (r.stdout or "").splitlines():
            line = line.rstrip()
            if not line.strip() or line.lstrip().startswith("Id ") or line.lstrip().startswith("--"):
                continue
            parts = line.split()
            if len(parts) >= 2 and parts[0].isdigit():
                # cols: Id ProcessName CPU WS_MB
                out.append((parts[1], line))
        return out
    cmd = "ps -eo pid,pcpu,pmem,rss,comm --sort=-pcpu | head -300"
    try:
        r = executor.execute(cmd, timeout_sec=30)
    except Exception as e:
        return [("<probe-failed>", f"{e}")]
    out = []
    for line in (r.stdout or "").splitlines()[1:]:  # skip header
        parts = line.split(None, 4)
        if len(parts) >= 5:
            out.append((parts[4].strip(), line))
    return out


def _print_post_revert_monitoring(session, credentials, server) -> None:
    """After reverting to a test_* snapshot, show — per agent that has a
    detection rule matching this OS — which currently-running processes
    the emulator's process_stats collector WILL pick up at test time
    (regex matched against psutil process name) and which monitored
    directories will be written to. If a regex matches zero running
    processes, that's the warning the operator needs to see now, not
    after a 30-min test run produces empty stats."""
    from orchestrator.infra.remote_executor import create_executor
    from orchestrator.models.orm import AgentORM

    os_family = server.os_family.value
    cred = credentials.get_server_credential(server.id, os_family)
    if not cred:
        _warn(f"No credentials for {server.hostname}; cannot enumerate processes")
        return

    executor = create_executor(
        os_family=os_family, host=server.ip_address,
        username=cred.username, password=cred.password,
    )
    try:
        procs = _enumerate_processes_for_match(executor, os_family)
    finally:
        try: executor.close()
        except Exception: pass

    if not procs:
        _warn("Process table came back empty — nothing to match against.")
        return

    os_str = _server_os_string(server)
    agents = session.query(AgentORM).all()
    _section(f"Post-revert: monitored processes on {server.hostname}")
    _info(
        f"Enumerated {len(procs)} processes. Matching each agent's "
        f"service_regex against psutil-style process names — this is what "
        f"the emulator process_stats collector will see during real tests."
    )

    any_agent_relevant = False
    for agent in agents:
        rules = list(agent.detection_rules or [])
        matching_rules = [r for r in rules if _os_regex_matches(r.os_regex, os_str)]
        if not matching_rules:
            continue
        any_agent_relevant = True
        for rule in matching_rules:
            try:
                pat = re.compile(rule.service_regex)
            except re.error as ee:
                _warn(
                    f"  {agent.name} rule#{rule.id}: invalid service_regex "
                    f"{rule.service_regex!r}: {ee}"
                )
                continue
            hits = [(name, raw) for (name, raw) in procs if pat.search(name)]
            if hits:
                _ok(
                    f"  {agent.name} rule#{rule.id} "
                    f"service_regex={rule.service_regex!r} -> "
                    f"{len(hits)} process(es) match"
                )
                for name, raw in hits[:25]:
                    _emit(f"      {raw.strip()}")
                if len(hits) > 25:
                    _emit(f"      ... and {len(hits) - 25} more")
            else:
                _warn(
                    f"  {agent.name} rule#{rule.id} "
                    f"service_regex={rule.service_regex!r} -> 0 matches. "
                    f"Tests will record EMPTY CPU/mem for this agent. "
                    f"Either the regex is wrong, or the agent isn't running."
                )
            dirs = rule.monitored_directories or []
            if dirs:
                _info(
                    f"      monitored_directories={dirs} (file workload "
                    f"target — emulator will write here during tests)"
                )
    if not any_agent_relevant:
        _info(
            "  No agents have a detection rule matching this server's OS. "
            "Nothing will be monitored at test time. Add a rule on the "
            "Agents page."
        )


def _print_monitoring_preview(server, agent_sets) -> None:
    """For each (agent_set, agent), show which detection rule's
    service_regex + monitored_directories will be used during real
    tests. Helps the operator catch a missing rule, a wrong regex,
    or empty monitored_directories BEFORE creating snapshots.
    Pure-display helper; no DB writes, no remote commands."""
    os_str = _server_os_string(server)
    for s in agent_sets:
        _emit("")
        _emit(f"  agent_set: {s.name!r}  ({len(s.agents)} agent(s))")
        for rel in s.agents:
            agent = rel.agent
            rules = list(agent.detection_rules or [])
            matched = [
                r for r in rules
                if _os_regex_matches(r.os_regex, os_str)
            ]
            if not matched:
                _warn(
                    f"    {agent.name}: NO detection rule matches "
                    f"server OS {os_str!r}. Tests will not capture this "
                    f"agent's CPU/mem. Add a rule on the Agents page."
                )
                continue
            for r in matched:
                dirs = r.monitored_directories or []
                dirs_str = (
                    "[" + ", ".join(repr(d) for d in dirs) + "]"
                    if dirs else "(none — syscall-hooking agent / no file workload)"
                )
                _emit(
                    f"    {agent.name}  rule#{r.id}  "
                    f"service_regex={r.service_regex!r}  "
                    f"monitored_directories={dirs_str}"
                )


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

    _info(
        f"OS string for detection-rule matching: {os_str!r}  "
        f"(format: '{{os_vendor_family}} {{os_family}}' lower-cased)"
    )
    _info(
        f"  built from server.os_vendor_family={server.os_vendor_family!r}, "
        f"server.os_family={os_family!r}"
    )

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
            all_rules = list(agent.detection_rules)
            _emit(
                f"  agent {agent.name!r} (id={agent.id}): "
                f"{len(all_rules)} detection rule(s) on file"
            )
            # Per-rule match verdict so admin can see exactly which regex
            # was tried and whether it hit or missed.
            matched_rules = []
            for r in all_rules:
                verdict = "MATCH" if _os_regex_matches(r.os_regex, os_str) else "no match"
                _emit(
                    f"    rule#{r.id}  os_regex={r.os_regex!r}  "
                    f"service_regex={r.service_regex!r}  ->  {verdict} "
                    f"(against {os_str!r})"
                )
                if verdict == "MATCH":
                    matched_rules.append(r)

            if not matched_rules:
                tried = [r.os_regex for r in all_rules]
                failures.append(
                    f"agent {agent.name!r}: no detection rule os_regex matched "
                    f"server OS {os_str!r}. Tried os_regex(es): {tried}. "
                    f"Fix the agent's detection rules or the server's "
                    f"os_vendor_family/os_family so they line up."
                )
                continue
            any_hit = False
            for rule in matched_rules:
                ok, evidence = _probe_service(executor, rule, os_family)
                if ok:
                    _ok(f"agent {agent.name!r} rule#{rule.id} service_regex={rule.service_regex!r}: RUNNING")
                    _emit(f"      evidence: {evidence}")
                    any_hit = True
                    break
                else:
                    _fail(f"agent {agent.name!r} rule#{rule.id} service_regex={rule.service_regex!r}: NOT detected")
                    _emit(f"      evidence: {evidence}")
            if not any_hit:
                failures.append(
                    f"agent {agent.name!r}: no matching service running on target "
                    f"(service_regex(es) tried: "
                    f"{[r.service_regex for r in matched_rules]})"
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
    """Run the detection probe for one rule. Always emits the RAW
    enumeration output (systemctl list-units / Get-Service) to the
    transcript so admin can eyeball whether the service is really
    there vs. the regex just missed. Returns (detected, evidence_str).
    """
    if os_family == "windows":
        # First: full Get-Service dump (admin sees what's there).
        # Then: filtered view matching the regex, with status.
        dump_cmd = (
            'powershell -Command "Get-Service | '
            "Select-Object Name, Status, DisplayName | Format-Table -AutoSize | "
            'Out-String -Width 4096"'
        )
        probe_cmd = (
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
        dump_cmd = (
            "systemctl list-units --type=service --all --no-pager --no-legend 2>/dev/null"
        )
        probe_cmd = (
            "systemctl list-units --type=service --state=running --no-pager --no-legend "
            f"2>/dev/null | grep -iE '{rule.service_regex}' || echo NONE"
        )

    # Dump raw enumeration first — always, regardless of match outcome.
    try:
        dump = executor.execute(dump_cmd, timeout_sec=30)
        dump_out = (dump.stdout or "").rstrip()
    except Exception as e:
        dump_out = f"(enumeration raised: {e})"
    _emit(f"      --- service enumeration ({'Get-Service' if os_family == 'windows' else 'systemctl list-units --all'}) ---")
    lines = dump_out.splitlines() or ["(empty)"]
    # Cap at ~60 lines to keep transcript readable; show the full dump
    # on-disk if we ever need more.
    for line in lines[:60]:
        _emit(f"        {line}")
    if len(lines) > 60:
        _emit(f"        ... ({len(lines) - 60} more line(s) truncated)")

    # Now the probe itself.
    try:
        result = executor.execute(probe_cmd, timeout_sec=30)
    except Exception as e:
        return False, f"probe execute raised: {e}"
    stdout = (result.stdout or "").strip()
    if os_family == "windows":
        running_lines = [l for l in stdout.splitlines() if l.startswith("RUNNING:")]
        if running_lines:
            return True, "; ".join(running_lines)
        return False, stdout or "(empty)"
    else:
        if not stdout or stdout == "NONE":
            return False, "no running service matched regex"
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
def _resolve_os_root_snapshot(session, server):
    """Return the single root snapshot (parent_id IS NULL) for this
    server. Same contract as verify_agent_installer.resolve_os_snapshot.
    Hard fails on 0 or >1."""
    from orchestrator.models.orm import SnapshotORM
    rows = (
        session.query(SnapshotORM)
        .filter(SnapshotORM.server_id == server.id, SnapshotORM.parent_id.is_(None))
        .all()
    )
    if not rows:
        raise CheckFailed(
            f"No OS baseline snapshot (parent_id IS NULL) for server "
            f"'{server.hostname}'. Run server-prep first."
        )
    if len(rows) > 1:
        raise CheckFailed(
            f"Server '{server.hostname}' has {len(rows)} root snapshots "
            f"(ids={[r.id for r in rows]}); expected exactly 1."
        )
    return rows[0]


def _revert_and_wait(provider, server, snap, os_family):
    """Restore to `snap`, wait for VM ready with hard_reset fallback,
    then post_revert_wait_for_ssh (grace + ladder)."""
    from orchestrator.core.baseline_execution import post_revert_wait_for_ssh
    _info(f"Reverting {server.hostname} -> {snap.name!r} (provider_ref={snap.provider_ref})")
    new_ip = provider.restore_snapshot(server.server_infra_ref, snap.provider_ref)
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
            raise CheckFailed("hard_reset recovery also failed")
    if new_ip and new_ip != server.ip_address:
        _warn(f"IP changed {server.ip_address!r} -> {new_ip!r} (in-memory only)")
        server.ip_address = new_ip
    post_revert_wait_for_ssh(
        provider, server.server_infra_ref,
        server.ip_address, os_family, timeout_sec=120,
    )
    _ok(f"Reverted and reachable at {server.ip_address}")


def _pick_installer_for_agent(session, agent, server):
    """Resolve the single AgentInstaller row whose os_match_regex
    matches `{vendor}/{major}`. Same contract as
    verify_agent_installer.resolve_installer (production-exact matching,
    case-sensitive)."""
    from orchestrator.models.orm import AgentInstallerORM
    target_os = f"{(server.os_vendor_family or '').strip()}/{(server.os_major_ver or '').strip()}"
    candidates = (
        session.query(AgentInstallerORM)
        .filter(AgentInstallerORM.agent_id == agent.id)
        .all()
    )
    if not candidates:
        raise CheckFailed(
            f"No agent_installers row for agent {agent.name!r} "
            f"(agent_id={agent.id}). Configure one first."
        )
    matches = []
    for inst in candidates:
        try:
            if re.search(inst.os_match_regex, target_os):
                matches.append(inst)
        except re.error as e:
            _warn(f"installer #{inst.id} has invalid os_match_regex {inst.os_match_regex!r}: {e}")
    if not matches:
        raise CheckFailed(
            f"Agent {agent.name!r}: no installer matches OS {target_os!r}. "
            f"Tried: {[i.os_match_regex for i in candidates]}"
        )
    if len(matches) > 1:
        raise CheckFailed(
            f"Agent {agent.name!r}: multiple installers match OS {target_os!r} "
            f"(ids={[i.id for i in matches]}). Tighten os_match_regex."
        )
    return matches[0]


def _check_agent_not_already_installed(executor, server, agent) -> None:
    """Pre-install guard. For each detection rule on this agent matching
    the server OS, probe services on the target. If any rule detects a
    running service, abort with evidence — an existing install will
    cause MSI exit 1638 (Windows) or bake duplicate agents into the
    resulting snapshot (Linux). Snapshot should be clean pre-install.
    """
    os_str = _server_os_string(server)
    os_family = server.os_family.value
    _section(f"  Pre-install check: {agent.name!r} must NOT be present")

    matched_rules = []
    for rule in agent.detection_rules:
        if _os_regex_matches(rule.os_regex, os_str):
            matched_rules.append(rule)
        else:
            _emit(
                f"    rule#{rule.id}  os_regex={rule.os_regex!r}  ->  skip "
                f"(no match against {os_str!r})"
            )

    if not matched_rules:
        _warn(
            f"Agent {agent.name!r} has no detection rule matching "
            f"OS {os_str!r}. Cannot pre-check; proceeding blindly. "
            f"Consider fixing agent_detection_rules.os_regex."
        )
        return

    evidence: List[str] = []
    for rule in matched_rules:
        detected, info = _probe_service(executor, rule, os_family)
        if detected:
            _fail(
                f"Pre-install: agent {agent.name!r} already running "
                f"(rule#{rule.id} service_regex={rule.service_regex!r})"
            )
            _emit(f"      evidence: {info}")
            evidence.append(f"rule#{rule.id} {rule.service_regex!r}: {info}")
        else:
            _ok(
                f"Pre-install: rule#{rule.id} "
                f"service_regex={rule.service_regex!r} not running (clean)"
            )
            _emit(f"      evidence: {info}")

    if evidence:
        raise CheckFailed(
            f"Agent {agent.name!r} is ALREADY installed on {server.hostname} "
            f"before install. {'; '.join(evidence)}. "
            f"Your OS baseline snapshot is dirty — either the previous "
            f"snapshot_tester run left state behind, or the baseline was "
            f"baked with this agent already installed. Fix the baseline "
            f"before retrying."
        )


def _render_executions(executions, step_label: str):
    """Print each CommandExecution verbatim — cmd, exit, duration,
    stdout, stderr, downloaded log. Mirrors verify_agent_installer.
    _render_executions so install output is legible in the transcript."""
    for ex in executions:
        _emit("")
        _emit(f"  --- {step_label} [cmd {ex.index}] ---")
        _emit(f"    [CMD]      {ex.cmd_redacted}")
        _emit(f"    [WHERE]    {ex.where}")
        _emit(f"    [EXIT]     {ex.exit_code}")
        _emit(f"    [DURATION] {ex.duration_sec:.2f}s")
        if getattr(ex, "regex_matched", None) is not None:
            _emit(f"    [REGEX]    matched={ex.regex_matched}")
        _emit("    --- stdout ---")
        for line in (ex.stdout or "").splitlines() or ["(empty)"]:
            _emit(f"      {line}")
        _emit("    --- stderr ---")
        for line in (ex.stderr or "").splitlines() or ["(empty)"]:
            _emit(f"      {line}")
        if getattr(ex, "log_content", None) is not None:
            _emit(f"    --- log file ({getattr(ex, 'log_local_path', '?')}) ---")
            for line in (ex.log_content or "").splitlines() or ["(empty)"]:
                _emit(f"      {line}")
        if getattr(ex, "failure_reason", None):
            _emit(f"    [FAIL]     {ex.failure_reason}")


def _install_agent(executor, installer, run_root: Path, stage_prefix: str):
    """Run the full install command list for one installer. Writes per-
    step logs under run_root/<stage_prefix>/ AND prints each command's
    verbatim output to the transcript. Raises CheckFailed on failure."""
    from orchestrator.core.agent_installer_runner import (
        DEFAULT_TIMEOUT_SEC, run_command_list, run_single,
    )
    from urllib.parse import urlparse

    def _url_basename(url: str) -> str:
        return os.path.basename(urlparse(url).path) or "pkg"

    agent_pkg = (
        installer.agent_package_extraction_path.rstrip("/")
        + "/" + _url_basename(installer.agent_package_url)
    )
    placeholders = {
        "agent_package_url": installer.agent_package_url,
        "agent_package": agent_pkg,
        "agent_extract_dir": installer.agent_package_extraction_path,
    }
    if installer.script_package_url:
        script_pkg = (
            installer.script_package_extraction_path.rstrip("/")
            + "/" + _url_basename(installer.script_package_url)
        )
        placeholders.update({
            "script_package_url": installer.script_package_url,
            "script_package": script_pkg,
            "script_extract_dir": installer.script_package_extraction_path,
        })
    timeout = installer.command_timeout_sec or DEFAULT_TIMEOUT_SEC
    base = run_root / stage_prefix

    def _do(label, fn):
        log_dir = base / label
        log_dir.mkdir(parents=True, exist_ok=True)
        _section(f"{stage_prefix} / {label}")
        result = fn(log_dir)
        # Always render executions — admins need to see what the
        # command actually printed, whether the step passed or failed.
        _render_executions(result.executions, label)
        if not result.success:
            raise CheckFailed(
                f"{stage_prefix}/{label}: {result.failure_reason} "
                f"(failed_index={result.failed_index}). See command output above."
            )
        _ok(f"{stage_prefix}/{label}: {len(result.executions)} command(s) passed")

    _do("01_download_agent", lambda d: run_single(
        installer.agent_package_download_command,
        executor=executor, placeholders=placeholders, log_dir=d, timeout_sec=timeout,
    ))
    if installer.agent_package_extraction_command and installer.agent_package_extraction_command.strip():
        _do("02_extract_agent", lambda d: run_single(
            installer.agent_package_extraction_command,
            executor=executor, placeholders=placeholders, log_dir=d, timeout_sec=timeout,
        ))
    if installer.script_package_url:
        _do("03_download_script", lambda d: run_single(
            installer.script_package_download_command,
            executor=executor, placeholders=placeholders, log_dir=d, timeout_sec=timeout,
        ))
        _do("04_extract_script", lambda d: run_single(
            installer.script_package_extraction_command,
            executor=executor, placeholders=placeholders, log_dir=d, timeout_sec=timeout,
        ))
    _do("05_install", lambda d: run_command_list(
        installer.install_command,
        executor=executor, placeholders=placeholders, log_dir=d, timeout_sec=timeout,
    ))
    _do("06_status", lambda d: run_single(
        installer.status_command,
        executor=executor, placeholders=placeholders, log_dir=d, timeout_sec=timeout,
    ))


def mode_create(session, credentials, run_root: Path):
    _section("MODE: Create test snapshot(s)")
    runname = _sanitize(_ask_nonempty("  Run name (used in snapshot name): "))
    server = _choose_server(
        session, "Step - Choose target server", only_targets=True,
    )
    agent_sets = _choose_agent_sets_multi(session)
    if not agent_sets:
        raise CheckFailed("No agent_sets selected")

    os_family = server.os_family.value
    hostname_safe = _sanitize(server.hostname)
    os_snap = _resolve_os_root_snapshot(session, server)

    _section("Summary")
    _info(f"Target server: {server.hostname} ({server.ip_address}, {os_family})")
    _info(f"OS baseline snapshot: #{os_snap.id} {os_snap.name!r}")
    _info(f"Run name: {runname!r}")
    _info(f"Selected agent_sets: {[s.name for s in agent_sets]}")
    _info(
        "For each agent_set: revert to OS baseline -> install each agent -> "
        "verify services -> take snapshot test_{host}_{runname}_{setname}."
    )

    _section("Monitoring coverage preview")
    _info(
        "What the emulator will track during tests against these snapshots. "
        "service_regex feeds process_stats CPU/mem aggregation; "
        "monitored_directories tells the emulator where to write file workload "
        "for file-watching agents (CTE, PKWare, etc.)."
    )
    _print_monitoring_preview(server, agent_sets)

    if not _ask_yes_no("Proceed?", default_yes=False):
        _info("User cancelled.")
        return

    from orchestrator.infra.remote_executor import create_executor
    from orchestrator.models.orm import LabORM
    from orchestrator.services.snapshot_manager import SnapshotManager

    lab = session.get(LabORM, server.lab_id)
    provider = _build_provider(session, credentials, server)
    mgr = SnapshotManager(credentials)
    created: List[Tuple[str, dict]] = []

    for agent_set in agent_sets:
        set_safe = _sanitize(agent_set.name)
        snap_name = f"test_{hostname_safe}_{runname}_{set_safe}"
        _section(f"AGENT SET: {agent_set.name!r}  (snapshot name -> {snap_name})")

        # 1. Revert to OS baseline (clean slate per agent_set)
        _info("Step 1/5: Revert to OS baseline")
        _revert_and_wait(provider, server, os_snap, os_family)

        # 2. Fresh executor post-revert
        session.refresh(server)
        cred = credentials.get_server_credential(server.id, os_family)
        if not cred:
            raise CheckFailed(f"No credentials for {server.hostname}")
        executor = create_executor(
            os_family=os_family, host=server.ip_address,
            username=cred.username, password=cred.password,
        )
        try:
            # 3. Install each agent in this set
            _info("Step 2/5: Install agents")
            for i, rel in enumerate(agent_set.agents, start=1):
                agent = rel.agent
                _section(f"  Installing agent {i}/{len(agent_set.agents)}: {agent.name!r}")
                # Pre-install: refuse if the agent is already running.
                # MSI would exit 1638; Linux would duplicate-install.
                # Either way the resulting snapshot would be invalid.
                _check_agent_not_already_installed(executor, server, agent)
                installer = _pick_installer_for_agent(session, agent, server)
                _info(f"  installer #{installer.id} os_match_regex={installer.os_match_regex!r}")
                _install_agent(
                    executor, installer, run_root,
                    stage_prefix=f"{set_safe}/agent_{_sanitize(agent.name)}",
                )
        finally:
            try: executor.close()
            except Exception: pass

        # 4. Verify ALL services running for this set
        _info("Step 3/5: Verify services running for this agent_set")
        failures = _verify_agent_services_running(credentials, server, agent_set)
        if failures:
            for f in failures:
                _fail(f"{agent_set.name}: {f}")
            raise CheckFailed(
                f"Agent set {agent_set.name!r}: services not all running after "
                f"install. Not taking snapshot. Fix installer(s) or DB."
            )
        _ok("All agents in this set have a running service")

        # 5. Take snapshot
        _info(f"Step 4/5: Take snapshot {snap_name!r}")
        try:
            snap_row = mgr.take_snapshot(
                session=session, server=server, lab=lab,
                name=snap_name,
                description=(
                    f"test snapshot: runname={runname} agent_set={agent_set.name} "
                    f"created={datetime.utcnow().isoformat()}Z"
                ),
            )
            if snap_row is None:
                raise RuntimeError("take_snapshot returned None")
            _ok(f"Created snapshot id={snap_row.id} provider_ref={snap_row.provider_ref}")
            created.append((snap_name, snap_row.provider_ref))
        except Exception as e:
            _fail(f"create_snapshot failed for {snap_name}: {e}")
            _warn("Aborting. Use mode 2 (delete) to clean up any partial snapshots.")
            raise

        _info(
            f"Step 5/5: Agent_set {agent_set.name!r} done. "
            f"Next agent_set (if any) will revert back to OS baseline."
        )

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
            try:
                _print_post_revert_monitoring(session, credentials, server)
            except Exception as me:
                _warn(f"Could not enumerate monitored processes: {me}")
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
    base = _pick_writable_run_root()
    run_root = base / ts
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
            mode_create(session, credentials, run_root)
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
