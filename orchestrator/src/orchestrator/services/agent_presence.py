"""Active agent-presence detection on a live target.

Shared by:
  - api/admin.py server-prep (_detect_running_agents) — checks all agents
  - core/test_batch_worker.py — verifies expected agents are running
    after install, before snapshot
  - setup/snapshot_tester.py — pre/post install verification

The detection rule lives in agent_detection_rules:
  - os_regex     — matched against "{vendor_family} {os_family}" lower-cased
  - service_regex — matched against running-service names on the target

Multi-process agents (Tanium, Falcon) MUST author service_regex as an
alternation that covers every child process, e.g.
    ^(falcon-sensor|falconctl|falcon-doctor)
Otherwise the emulator's process_stats and the orchestrator's CPU
aggregation will under-count.
"""

import logging
import re
from dataclasses import dataclass, field
from typing import List, Optional

logger = logging.getLogger(__name__)


@dataclass
class AgentPresence:
    """Result of detecting a single agent on a live target."""
    agent_id: int
    agent_name: str
    running: bool
    rule_id: Optional[int] = None      # which detection rule matched (first RUNNING)
    evidence: str = ""                  # service names that matched
    raw_probe_output: str = ""          # full stdout from probe command
    # --- diagnostics: make the verify_running log self-explanatory ---
    os_str_used: str = ""               # the "{vendor} {os_family}" string os_regex was matched against
    matched_rule_ids: List[int] = field(default_factory=list)  # all rules whose os_regex matched
    probe_commands: List[str] = field(default_factory=list)    # every probe command actually fired
    diagnostics: str = ""               # full human-readable trace: matched-against, rules, commands, output


def _build_probe_command(os_family: str, service_regex: str) -> str:
    if os_family == "windows":
        return (
            'powershell -Command "'
            f"$matches = Get-Service | Where-Object {{ $_.Name -match '{service_regex}' }}; "
            "$running = $matches | Where-Object { $_.Status -eq 'Running' }; "
            "if ($running) { foreach ($s in $running) { Write-Host ('RUNNING: ' + $s.Name) } } "
            "else { Write-Host 'NONE' }"
            '"'
        )
    return (
        "systemctl list-units --type=service --state=running --no-pager --no-legend "
        f"2>/dev/null | grep -iE '{service_regex}' || echo NONE"
    )


def _parse_probe_output(os_family: str, stdout: str) -> tuple[bool, str]:
    stdout = (stdout or "").strip()
    if os_family == "windows":
        running = [l for l in stdout.splitlines() if l.startswith("RUNNING:")]
        if running:
            return (True, "; ".join(running))
        return (False, "")
    if stdout and stdout != "NONE":
        return (True, stdout.splitlines()[0])
    return (False, "")


def detect_agent(session, executor, server, agent) -> AgentPresence:
    """Probe a single agent on a live target. Never raises.

    Tries every detection rule whose os_regex matches the server's OS
    string. Returns running=True on first matching rule that finds a
    running service. raw_probe_output captures the LAST probe's stdout
    for diagnostics (whether or not it matched).
    """
    from orchestrator.models.orm import AgentDetectionRuleORM

    os_family = (
        server.os_family.value
        if hasattr(server.os_family, "value") else server.os_family
    )
    os_str = (
        f"{(server.os_vendor_family or '').strip()} {os_family}"
    ).strip().lower()

    rules = (
        session.query(AgentDetectionRuleORM)
        .filter(AgentDetectionRuleORM.agent_id == agent.id)
        .all()
    )

    # Build a complete, human-readable trace of exactly what we did, so the
    # verify_running per-agent log explains itself (no source-reading needed).
    trace: List[str] = []
    trace.append(
        f"detection string (what os_regex is matched against): {os_str!r}"
    )
    trace.append(
        f"  built as \"{{os_vendor_family}} {{os_family}}\".lower() from "
        f"os_vendor_family={server.os_vendor_family!r}, os_family={os_family!r}"
    )
    trace.append(
        "  NOTE: this is NOT the installer string "
        "('{vendor}/{major_ver}', e.g. 'windows/2022'). A regex written for "
        "the installer will not match here."
    )
    trace.append(
        f"agent '{agent.name}' (id={agent.id}) has "
        f"{len(rules)} detection rule(s) in agent_detection_rules:"
    )

    matched_rules = []
    for r in rules:
        try:
            hit = re.search(r.os_regex, os_str, re.IGNORECASE)
        except re.error as e:
            trace.append(
                f"  - rule #{r.id}: INVALID os_regex {r.os_regex!r}: {e}"
            )
            continue
        trace.append(
            f"  - rule #{r.id}: os_regex={r.os_regex!r} -> "
            f"{'MATCH' if hit else 'no match'}  "
            f"(service_regex={r.service_regex!r})"
        )
        if hit:
            matched_rules.append(r)

    if not rules:
        trace.append(
            "RESULT: agent has NO detection rules at all -> running=false, "
            "no probe was run. Add an AgentDetectionRule for this agent."
        )
    elif not matched_rules:
        trace.append(
            f"RESULT: no detection rule's os_regex matched {os_str!r} -> "
            "running=false, NO probe command was run (rule_id stays null)."
        )
        trace.append(
            "FIX: edit a rule's os_regex so it matches the detection string "
            f"{os_str!r} — e.g. just the vendor word ('windows', 'rhel'), not "
            "the installer's '{vendor}/{version}' form."
        )

    matched_ids = [r.id for r in matched_rules]
    probe_commands: List[str] = []
    last_raw = ""
    for rule in matched_rules:
        cmd = _build_probe_command(os_family, rule.service_regex)
        probe_commands.append(cmd)
        trace.append("")
        trace.append(
            f"probe for rule #{rule.id} (service_regex={rule.service_regex!r}):"
        )
        trace.append(f"  command fired: {cmd}")
        try:
            result = executor.execute(cmd, timeout_sec=30)
            last_raw = (result.stdout or "")
            trace.append(f"  exit_code={getattr(result, 'exit_code', '?')}")
        except Exception as e:
            logger.warning(
                "Agent probe raised for %s rule#%d: %s", agent.name, rule.id, e,
            )
            last_raw = f"<exception: {e}>"
            trace.append(f"  EXCEPTION running probe: {e}")
            continue
        for line in (last_raw or "").splitlines() or ["(no stdout)"]:
            trace.append(f"  stdout| {line}")
        running, evidence = _parse_probe_output(os_family, last_raw)
        if running:
            trace.append(
                f"  -> matched RUNNING service(s) vs service_regex "
                f"{rule.service_regex!r}: {evidence}"
            )
            trace.append(f"RESULT: running=true (via rule #{rule.id}).")
            return AgentPresence(
                agent_id=agent.id, agent_name=agent.name,
                running=True, rule_id=rule.id, evidence=evidence,
                raw_probe_output=last_raw,
                os_str_used=os_str, matched_rule_ids=matched_ids,
                probe_commands=probe_commands, diagnostics="\n".join(trace),
            )
        trace.append(
            f"  -> no RUNNING service matched service_regex "
            f"{rule.service_regex!r} (probe printed NONE / empty)."
        )

    if matched_rules:
        trace.append(
            "RESULT: rule(s) matched the OS but no probe found a RUNNING "
            "service -> running=false (agent installed but not running, or "
            "service_regex does not match the running unit's name)."
        )

    return AgentPresence(
        agent_id=agent.id, agent_name=agent.name,
        running=False, raw_probe_output=last_raw,
        os_str_used=os_str, matched_rule_ids=matched_ids,
        probe_commands=probe_commands, diagnostics="\n".join(trace),
    )


def detect_all_agents(session, executor, server) -> List[AgentPresence]:
    """Walk every AgentORM, probe each. Returns full list (running and not).
    Caller filters as needed.
    """
    from orchestrator.models.orm import AgentORM
    return [detect_agent(session, executor, server, a)
            for a in session.query(AgentORM).all()]


def build_enumerate_command(os_family: str) -> str:
    """The exact process-listing command enumerate_processes() runs. Exposed so
    callers can record it in the dump header ('what command produced this')."""
    if os_family == "windows":
        return (
            'powershell -Command "'
            "Get-Process | Sort-Object -Property CPU -Descending | "
            "Select-Object -First 200 Id, ProcessName, CPU, WorkingSet64 | "
            'Format-Table -AutoSize | Out-String"'
        )
    return "ps -eo pid,user,pcpu,pmem,rss,comm --sort=-pcpu | head -200"


def enumerate_processes(executor, os_family: str) -> str:
    """Dump the full process table as plain text, for log/debug purposes.
    Never raises — returns the exception string on failure.
    """
    cmd = build_enumerate_command(os_family)
    try:
        result = executor.execute(cmd, timeout_sec=30)
        return result.stdout or ""
    except Exception as e:
        return f"<process enumeration failed: {e}>"
