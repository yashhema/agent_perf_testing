#!/usr/bin/env python3
"""Interactive service_monitor_patterns validator.

Checks that the regex patterns used by the emulator to capture agent
performance data are (a) valid and (b) actually match running processes
on a target. Works for the new agent-set-based workflow where patterns
are derived at test-submit time from the agents configured in a test
batch, NOT from the old servers.service_monitor_patterns UI column.

Derivation chain:
    TestBatchORM.agent_set_ids (or a directly-chosen SubgroupDefinition)
      -> SubgroupAgentORM  -> AgentORM  -> AgentDetectionRuleORM
      where AgentDetectionRuleORM.os_regex matches "{vendor} {family}"
      (server's OS, lower-cased, case-insensitive match)
    -> service_regex values -> those are the patterns.

Stages (stop-on-first-failure):
    1. Pick a server (any role, any OS).
    2. Pick source: test batch or agent set directly.
    3. Derive patterns by walking agents + OS-matching detection rules.
    4. Compare derived patterns against servers.service_monitor_patterns
       (old UI column); warn if they differ — that column may be stale.
    5. Optional: revert to OS baseline snapshot (same prompt / flow as
       verify_winrm.py). Off by default; run against live state.
    6. Static validity — re.compile each pattern.
    7. Live match — enumerate processes on the target and check each
       pattern finds at least one match. FAIL on any dead pattern.

No DB writes. No installs. Assumes the target already has the agent
present (either via a prior install or baked into the snapshot).

Usage:
    python verify_monitor_patterns.py
"""

from __future__ import annotations

import os
import re
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Tuple

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
ORCH_SRC = os.path.join(REPO_ROOT, "orchestrator", "src")
if ORCH_SRC not in sys.path:
    sys.path.insert(0, ORCH_SRC)


# ---------------------------------------------------------------------------
# Transcript + pretty-printing (mirror of verify_winrm.py)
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
# Server + source selection
# ---------------------------------------------------------------------------
def choose_server(session):
    from orchestrator.models.orm import ServerORM

    servers = session.query(ServerORM).order_by(ServerORM.hostname).all()
    if not servers:
        raise CheckFailed("No servers in DB")

    _section("Step 1 - Choose server")
    for i, s in enumerate(servers, start=1):
        os_tag = (
            f"{s.os_vendor_family}/{s.os_major_ver}"
            if s.os_vendor_family else "<os undiscovered>"
        )
        role = s.role.value if s.role else "?"
        os_fam = s.os_family.value if s.os_family else "?"
        _emit(
            f"  {i}. {s.hostname}  ({s.ip_address}, role={role}, "
            f"os={os_fam}, {os_tag})"
        )
    n = _ask_int(f"  Select (1-{len(servers)}): ", 1, len(servers))
    return servers[n - 1]


def choose_pattern_source(session, server):
    """Return (source_label, list of agent_set_ids) from either a
    TestBatch or a directly-picked SubgroupDefinition (agent set)."""
    _section("Step 2 - Choose pattern source")
    _emit("  1. Test batch (uses the batch's agent_set_ids)")
    _emit("  2. Agent set directly (SubgroupDefinition)")
    n = _ask_int("  Select (1-2): ", 1, 2)
    if n == 1:
        return _choose_test_batch(session, server)
    return _choose_agent_set(session)


def _choose_test_batch(session, server):
    from orchestrator.models.orm import TestBatchORM

    batches = (
        session.query(TestBatchORM)
        .filter(TestBatchORM.lab_id == server.lab_id)
        .order_by(TestBatchORM.id.desc())
        .all()
    )
    if not batches:
        raise CheckFailed(
            f"No test batches in lab_id={server.lab_id}. Pick option 2 "
            f"(agent set) instead, or create a batch first."
        )
    _section("Step 2a - Pick test batch")
    for i, b in enumerate(batches, start=1):
        set_count = len(b.agent_set_ids or [])
        server_count = len(b.server_ids or [])
        in_scope = "in-scope" if server.id in (b.server_ids or []) else "other-server"
        _emit(
            f"  {i}. #{b.id}  name={b.name!r}  status={b.status}  "
            f"agent_sets={set_count}  servers={server_count}  ({in_scope})"
        )
    idx = _ask_int(f"  Select (1-{len(batches)}): ", 1, len(batches))
    batch = batches[idx - 1]
    ids = list(batch.agent_set_ids or [])
    if not ids:
        raise CheckFailed(
            f"Test batch #{batch.id} has no agent_set_ids — nothing to verify."
        )
    if server.id not in (batch.server_ids or []):
        _warn(
            f"Server #{server.id} is NOT in batch.server_ids. Continuing "
            f"anyway — checking what patterns WOULD apply if it were."
        )
    return f"test_batch #{batch.id} ({batch.name!r})", ids


def _choose_agent_set(session):
    from orchestrator.models.orm import SubgroupDefinitionORM

    sets = (
        session.query(SubgroupDefinitionORM)
        .order_by(SubgroupDefinitionORM.name)
        .all()
    )
    if not sets:
        raise CheckFailed("No SubgroupDefinitions (agent sets) in DB")
    _section("Step 2a - Pick agent set")
    for i, s in enumerate(sets, start=1):
        agent_count = len(s.agents or [])
        _emit(f"  {i}. #{s.id}  name={s.name!r}  agents={agent_count}")
    idx = _ask_int(f"  Select (1-{len(sets)}): ", 1, len(sets))
    chosen = sets[idx - 1]
    return f"agent_set #{chosen.id} ({chosen.name!r})", [chosen.id]


# ---------------------------------------------------------------------------
# Derive patterns
# ---------------------------------------------------------------------------
def _server_detection_os_string(server) -> str:
    """Build the OS string that agent_detection_rules.os_regex matches
    against. Same shape as api.baseline_test_runs._verify_agents_on_server
    and verify_agent_installer.detection_os_str."""
    fam = server.os_family.value if server.os_family else ""
    vendor = server.os_vendor_family or ""
    return f"{vendor} {fam}".strip().lower()


def derive_patterns_and_dirs(session, server, agent_set_ids: List[int]):
    """Walk agent_sets -> agents -> detection rules matching server OS.
    Returns two lists:
        patterns:    list of (service_regex, agent_name, agent_id, rule_id)
        directories: list of (directory_path, agent_name, agent_id, rule_id)
    Both come from the SAME matching rules so they can't drift."""
    from orchestrator.models.orm import (
        AgentDetectionRuleORM, AgentORM, SubgroupAgentORM,
    )

    os_str = _server_detection_os_string(server)
    _info(f"Matching detection rule os_regex against: {os_str!r}")

    rows = (
        session.query(SubgroupAgentORM)
        .filter(SubgroupAgentORM.subgroup_def_id.in_(agent_set_ids))
        .all()
    )
    agent_ids = sorted({r.agent_id for r in rows})
    if not agent_ids:
        raise CheckFailed(
            f"Agent set(s) {agent_set_ids} contain no agents."
        )

    agents = session.query(AgentORM).filter(AgentORM.id.in_(agent_ids)).all()
    patterns: List[Tuple[str, str, int, int]] = []
    directories: List[Tuple[str, str, int, int]] = []

    _section("Step 3 - Derive patterns and monitored directories")
    for agent in agents:
        rules = (
            session.query(AgentDetectionRuleORM)
            .filter(AgentDetectionRuleORM.agent_id == agent.id)
            .all()
        )
        if not rules:
            _warn(f"Agent #{agent.id} ({agent.name!r}) has no detection rules — skipped")
            continue
        matched = 0
        for rule in rules:
            try:
                hit = re.search(rule.os_regex, os_str, re.IGNORECASE)
            except re.error as e:
                _warn(
                    f"Agent #{agent.id} rule #{rule.id} os_regex "
                    f"{rule.os_regex!r} is invalid: {e}"
                )
                continue
            if hit:
                matched += 1
                patterns.append((rule.service_regex, agent.name, agent.id, rule.id))
                dirs_list = rule.monitored_directories or []
                for d in dirs_list:
                    directories.append((d, agent.name, agent.id, rule.id))
                dirs_str = f", dirs={dirs_list}" if dirs_list else " (no monitored dirs — syscall-hooking agent)"
                _emit(
                    f"    + agent={agent.name!r} rule#{rule.id} "
                    f"os_regex={rule.os_regex!r} matches -> "
                    f"service_regex={rule.service_regex!r}{dirs_str}"
                )
        if matched == 0:
            _warn(
                f"Agent #{agent.id} ({agent.name!r}) has {len(rules)} rule(s) "
                f"but none match OS {os_str!r}"
            )

    if not patterns:
        raise CheckFailed(
            f"No detection rules matched server OS {os_str!r} across "
            f"agent_set(s) {agent_set_ids}. No patterns to verify."
        )
    _ok(
        f"Derived {len(patterns)} pattern(s) and {len(directories)} "
        f"directory entry(ies) from {len(agents)} agent(s)"
    )
    return patterns, directories


def derive_patterns(session, server, agent_set_ids: List[int]) -> List[Tuple[str, str, int, int]]:
    """Legacy shim — returns patterns only. New callers should use
    derive_patterns_and_dirs."""
    patterns, _ = derive_patterns_and_dirs(session, server, agent_set_ids)
    return patterns


def compare_against_server_column(server, derived: List[str]) -> None:
    """Warn if servers.service_monitor_patterns differs from derived."""
    _section("Step 4 - Compare against servers.service_monitor_patterns")
    stored = list(server.service_monitor_patterns or [])
    stored_set = set(stored)
    derived_set = set(derived)
    if not stored:
        _info(
            "servers.service_monitor_patterns is empty/null — this is the "
            "expected state for the new agent-set-based workflow (patterns "
            "derived at test-submit time). No drift to report."
        )
        return
    if stored_set == derived_set:
        _ok(
            f"Stored (UI) column matches derived exactly ({len(stored)} "
            f"pattern(s)). No drift."
        )
        return
    only_stored = stored_set - derived_set
    only_derived = derived_set - stored_set
    _warn("Drift between servers.service_monitor_patterns and derived:")
    if only_stored:
        _emit(f"    only in servers.<col> (UI-set, may be stale): {sorted(only_stored)}")
    if only_derived:
        _emit(f"    only in derived (agent-set based):            {sorted(only_derived)}")
    _info(
        "If the test batch path is the source of truth in your workflow, "
        "the 'only in servers.<col>' entries are dead UI state. "
        "Derived patterns are what the emulator will actually use."
    )


# ---------------------------------------------------------------------------
# Optional revert (reuses verify_winrm.py pattern)
# ---------------------------------------------------------------------------
def build_provider(session, credentials, server):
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


def resolve_os_snapshot(session, server):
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
    return rows[0]


def do_revert(provider, server, snap):
    _section(f"Step 5a - Revert to snapshot #{snap.id} ({snap.name!r})")
    try:
        new_ip = provider.restore_snapshot(server.server_infra_ref, snap.provider_ref)
    except Exception as e:
        raise CheckFailed(f"restore_snapshot raised: {e}")
    try:
        ready = provider.wait_for_vm_ready(server.server_infra_ref, timeout_sec=300)
    except Exception as e:
        raise CheckFailed(f"wait_for_vm_ready raised: {e}")
    if not ready:
        _warn("VM did not reach running in 300s; issuing hard_reset")
        try:
            provider.hard_reset(server.server_infra_ref)
            ready = provider.wait_for_vm_ready(server.server_infra_ref, timeout_sec=300)
        except Exception as e:
            raise CheckFailed(f"hard_reset recovery failed: {e}")
        if not ready:
            raise CheckFailed("VM still not running after hard_reset + 300s")
    if new_ip and new_ip != server.ip_address:
        _warn(f"IP changed {server.ip_address!r} -> {new_ip!r} (in-memory only, DB unchanged)")
        server.ip_address = new_ip
    _info("Sleeping 30s for guest services to finish starting...")
    time.sleep(30)
    _ok(f"Revert complete. VM running at {server.ip_address}")


# ---------------------------------------------------------------------------
# Static + live pattern verification
# ---------------------------------------------------------------------------
def validate_patterns_compile(patterns: List[Tuple[str, str, int, int]]) -> List[Tuple[str, re.Pattern, str, int, int]]:
    """Compile each pattern. Raise if any fails."""
    _section("Step 6 - Static validity (re.compile each pattern)")
    compiled = []
    errors = []
    for pat, agent_name, agent_id, rule_id in patterns:
        try:
            compiled.append((pat, re.compile(pat), agent_name, agent_id, rule_id))
            _ok(f"{pat!r}  (agent={agent_name!r}, rule#{rule_id})")
        except re.error as e:
            _fail(f"invalid regex {pat!r} (agent={agent_name!r}, rule#{rule_id}): {e}")
            errors.append((pat, str(e)))
    if errors:
        raise CheckFailed(
            f"{len(errors)} invalid regex(es). The emulator silently ignores "
            f"invalid regexes — those agents would capture NO process stats. "
            f"Fix agent_detection_rules.service_regex in the DB."
        )
    return compiled


def verify_monitored_directories(
    credentials, server,
    directories: List[Tuple[str, str, int, int]],
) -> None:
    """For each derived monitored directory, verify it exists on the
    target and is writable. Fail hard on any missing/non-writable dir
    — the emulator would otherwise skip file-workload writes silently
    and the agent would capture zero file-event data."""
    from orchestrator.infra.remote_executor import create_executor
    _section("Step 7c - Verify monitored directories on target")
    if not directories:
        _info(
            "No monitored directories derived — the selected agents "
            "don't watch files on this OS (all are syscall-hooking or "
            "similar). Skipping directory check."
        )
        return

    # Unique paths; preserve owning agent for diagnostic messages.
    seen = {}
    for d, agent_name, agent_id, rule_id in directories:
        if d not in seen:
            seen[d] = (agent_name, agent_id, rule_id)

    os_family = server.os_family.value
    cred = credentials.get_server_credential(server.id, os_family)
    if not cred:
        raise CheckFailed(f"No credentials for server {server.hostname}")
    executor = create_executor(
        os_family=os_family, host=server.ip_address,
        username=cred.username, password=cred.password,
    )

    dead = []
    try:
        for path, (agent_name, agent_id, rule_id) in seen.items():
            if os_family == "windows":
                probe_file = f"{path.rstrip(chr(92)).rstrip('/')}\\_verify_probe.tmp"
                cmd = (
                    'powershell -Command "'
                    f"if (-not (Test-Path -LiteralPath '{path}' -PathType Container)) "
                    f"{{ Write-Host 'MISSING'; exit }}; "
                    f"try {{ New-Item -Path '{probe_file}' -ItemType File -Force "
                    f"-ErrorAction Stop | Out-Null; "
                    f"Remove-Item -Path '{probe_file}' -Force -ErrorAction SilentlyContinue; "
                    f"Write-Host 'OK' }} catch {{ Write-Host ('NOT_WRITABLE: ' + $_.Exception.Message) }}"
                    '"'
                )
            else:
                probe_file = f"{path.rstrip('/')}/_verify_probe.tmp"
                cmd = (
                    f"[ -d '{path}' ] || {{ echo MISSING; exit; }}; "
                    f"touch '{probe_file}' 2>/dev/null && "
                    f"rm -f '{probe_file}' && echo OK || echo NOT_WRITABLE"
                )
            try:
                result = executor.execute(cmd, timeout_sec=20)
                out = (result.stdout or "").strip().splitlines()
                verdict = out[-1].strip() if out else ""
            except Exception as e:
                verdict = f"EXEC_ERROR: {e}"

            label = f"agent={agent_name!r} (rule#{rule_id})"
            if verdict == "OK":
                _ok(f"{path!r}  {label}  -> exists + writable")
            elif verdict == "MISSING":
                _fail(
                    f"{path!r}  {label}  -> directory does NOT exist",
                    hint=(
                        "Either the agent isn't installed on this snapshot, "
                        "or monitored_directories has a typo. Emulator will "
                        "silently skip writes for this path."
                    ),
                )
                dead.append(path)
            elif verdict.startswith("NOT_WRITABLE"):
                _fail(
                    f"{path!r}  {label}  -> exists but NOT writable ({verdict})",
                    hint=(
                        "Emulator needs write perms to create the file-"
                        "workload payload. Check owner/group + mode on "
                        "this dir."
                    ),
                )
                dead.append(path)
            else:
                _fail(f"{path!r}  {label}  -> unknown verdict {verdict!r}")
                dead.append(path)
    finally:
        try: executor.close()
        except Exception: pass

    if dead:
        raise CheckFailed(
            f"{len(dead)} monitored director(ies) missing or not writable. "
            f"Emulator will skip writes to those paths, and the agent will "
            f"record zero file events from them."
        )
    _ok(f"All {len(seen)} monitored director(ies) exist and are writable.")


def enumerate_processes(credentials, server) -> List[str]:
    """Return list of process names from the target (psutil-equivalent
    short names, matching what the emulator sees)."""
    from orchestrator.infra.remote_executor import create_executor
    os_family = server.os_family.value

    _section("Step 7a - Enumerate live processes on target")
    cred = credentials.get_server_credential(server.id, os_family)
    if not cred:
        raise CheckFailed(f"No credentials for server {server.hostname}")
    executor = create_executor(
        os_family=os_family, host=server.ip_address,
        username=cred.username, password=cred.password,
    )
    try:
        if os_family == "windows":
            result = executor.execute(
                'powershell -Command "Get-Process | '
                'Select-Object -ExpandProperty ProcessName"',
                timeout_sec=30,
            )
        else:
            # `ps -eo comm=` gives the short name (matches psutil proc.info['name']
            # which reads /proc/<pid>/comm, max ~15 chars).
            result = executor.execute("ps -eo comm= 2>/dev/null", timeout_sec=30)
    finally:
        try: executor.close()
        except Exception: pass

    if not result.success:
        raise CheckFailed(
            f"Process enumeration exit={result.exit_code}. "
            f"stderr={(result.stderr or '').strip()!r}"
        )
    names = [
        line.strip() for line in (result.stdout or "").splitlines()
        if line.strip()
    ]
    if not names:
        raise CheckFailed("Process enumeration returned empty stdout")
    _ok(f"Enumerated {len(names)} process(es) on {server.ip_address}")
    return names


def live_match_patterns(
    compiled: List[Tuple[str, re.Pattern, str, int, int]],
    process_names: List[str],
) -> None:
    """For each pattern, count matches against process names. Fail if
    any pattern has zero matches."""
    _section("Step 7b - Live match each pattern against running processes")
    dead_patterns = []
    for pat, cpat, agent_name, agent_id, rule_id in compiled:
        matches = [n for n in process_names if cpat.search(n)]
        if matches:
            unique_sample = sorted(set(matches))[:3]
            _ok(
                f"{pat!r}  agent={agent_name!r} -> "
                f"{len(matches)} match(es), sample={unique_sample}"
            )
        else:
            _fail(
                f"{pat!r}  agent={agent_name!r} (rule#{rule_id}) -> "
                f"0 matches. Emulator will capture ZERO stats for this agent.",
                hint=(
                    "Regex probably matches a SERVICE name but not the "
                    "process name psutil sees. Update "
                    "agent_detection_rules.service_regex. For Linux, try "
                    "matching the short process name from 'ps -eo comm='. "
                    "For Windows, match Get-Process ProcessName (no .exe)."
                ),
            )
            dead_patterns.append((pat, agent_name, rule_id))
    if dead_patterns:
        raise CheckFailed(
            f"{len(dead_patterns)} pattern(s) match zero processes. "
            f"Either the agent isn't actually running on this target, or "
            f"the regex is wrong for process-name matching."
        )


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
    run_root = (
        Path(os.path.expanduser("~")) / ".verify_monitor_patterns_runs" / ts
    )
    T = Transcript(run_root)
    _section(f"verify_monitor_patterns.py  run={ts}")
    _info(f"Transcript: {run_root / 'transcript.log'}")

    try:
        server = choose_server(session)
        _info(f"Target: {server.hostname} ({server.ip_address})")

        source_label, agent_set_ids = choose_pattern_source(session, server)
        _info(f"Pattern source: {source_label}")

        patterns, directories = derive_patterns_and_dirs(
            session, server, agent_set_ids,
        )
        compare_against_server_column(
            server, [p for p, _, _, _ in patterns],
        )

        _section("Step 5 - Revert before probing?")
        _emit(
            "  YES -> revert to OS baseline snapshot (parent_id IS NULL). "
            "Tests that the snapshot you'll deploy actually has the agent "
            "running under a process name matching the regex."
        )
        _emit(
            "  NO  -> run against current live state. Useful when the agent "
            "was just installed manually."
        )
        if _ask_yes_no("Revert to OS snapshot first?", default_yes=False):
            provider = build_provider(session, credentials, server)
            snap = resolve_os_snapshot(session, server)
            do_revert(provider, server, snap)
        else:
            _info("Skipping revert. Testing current live state.")

        compiled = validate_patterns_compile(patterns)
        process_names = enumerate_processes(credentials, server)
        live_match_patterns(compiled, process_names)

        verify_monitored_directories(credentials, server, directories)

        _section("RESULT")
        _ok(
            f"All {len(compiled)} pattern(s) compile AND match at least one "
            f"running process."
        )
        if directories:
            _ok(
                f"All {len({d[0] for d in directories})} monitored "
                f"director(ies) exist and are writable."
            )
        _info("Emulator will capture agent stats AND write file-workload correctly.")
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
        try: session.close()
        except Exception: pass
        if T is not None:
            T.close()


if __name__ == "__main__":
    sys.exit(main())
