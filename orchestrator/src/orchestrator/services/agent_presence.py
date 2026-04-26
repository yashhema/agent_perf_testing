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
from dataclasses import dataclass
from typing import List, Optional

logger = logging.getLogger(__name__)


@dataclass
class AgentPresence:
    """Result of detecting a single agent on a live target."""
    agent_id: int
    agent_name: str
    running: bool
    rule_id: Optional[int] = None      # which detection rule matched
    evidence: str = ""                  # service names that matched
    raw_probe_output: str = ""          # full stdout from probe command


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

    os_str = (
        f"{(server.os_vendor_family or '').strip()} "
        f"{server.os_family.value if hasattr(server.os_family, 'value') else server.os_family}"
    ).strip().lower()

    rules = (
        session.query(AgentDetectionRuleORM)
        .filter(AgentDetectionRuleORM.agent_id == agent.id)
        .all()
    )
    matched_rules = []
    for r in rules:
        try:
            if re.search(r.os_regex, os_str, re.IGNORECASE):
                matched_rules.append(r)
        except re.error:
            continue

    last_raw = ""
    for rule in matched_rules:
        os_family = (
            server.os_family.value
            if hasattr(server.os_family, "value") else server.os_family
        )
        cmd = _build_probe_command(os_family, rule.service_regex)
        try:
            result = executor.execute(cmd, timeout_sec=30)
            last_raw = (result.stdout or "")
        except Exception as e:
            logger.warning(
                "Agent probe raised for %s rule#%d: %s", agent.name, rule.id, e,
            )
            last_raw = f"<exception: {e}>"
            continue
        running, evidence = _parse_probe_output(os_family, last_raw)
        if running:
            return AgentPresence(
                agent_id=agent.id, agent_name=agent.name,
                running=True, rule_id=rule.id, evidence=evidence,
                raw_probe_output=last_raw,
            )

    return AgentPresence(
        agent_id=agent.id, agent_name=agent.name,
        running=False, raw_probe_output=last_raw,
    )


def detect_all_agents(session, executor, server) -> List[AgentPresence]:
    """Walk every AgentORM, probe each. Returns full list (running and not).
    Caller filters as needed.
    """
    from orchestrator.models.orm import AgentORM
    return [detect_agent(session, executor, server, a)
            for a in session.query(AgentORM).all()]


def enumerate_processes(executor, os_family: str) -> str:
    """Dump the full process table as plain text, for log/debug purposes.
    Never raises — returns the exception string on failure.
    """
    if os_family == "windows":
        cmd = (
            'powershell -Command "'
            "Get-Process | Sort-Object -Property CPU -Descending | "
            "Select-Object -First 200 Id, ProcessName, CPU, WorkingSet64 | "
            'Format-Table -AutoSize | Out-String"'
        )
    else:
        cmd = "ps -eo pid,user,pcpu,pmem,rss,comm --sort=-pcpu | head -200"
    try:
        result = executor.execute(cmd, timeout_sec=30)
        return result.stdout or ""
    except Exception as e:
        return f"<process enumeration failed: {e}>"
