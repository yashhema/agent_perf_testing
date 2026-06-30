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

import csv
import io
import logging
import re
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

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


def detect_agent_version(session, executor, server, agent) -> Optional[str]:
    """Run the agent's matching AgentDetectionRule.version_cmd and return the
    version string (first non-empty stdout line), or None. Never raises.

    Mirrors setup/verify_agent_installer._run_version_check: version_cmd lives
    on the detection rule whose os_regex matches "{vendor} {os_family}". This is
    the agent's SELF-REPORTED version, distinct from the operator-assigned
    package_version label on the installer — storing both lets a bad install
    (label says X, agent reports Y) be spotted, and lets results be grouped by
    real version for version-to-version comparison.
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
    for r in rules:
        if not r.version_cmd:
            continue
        try:
            if not re.search(r.os_regex, os_str, re.IGNORECASE):
                continue
        except re.error:
            continue
        try:
            res = executor.execute(r.version_cmd, timeout_sec=30)
        except Exception as e:
            logger.warning("version_cmd raised for %s rule#%d: %s",
                           agent.name, r.id, e)
            continue
        out = (res.stdout or "").strip()
        if getattr(res, "exit_code", 0) == 0 and out:
            return out.splitlines()[0].strip()
    return None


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


# ===========================================================================
# Stats-collection readiness
# ---------------------------------------------------------------------------
# A per-agent CPU/memory value of 0 in the reports almost always means the
# stats-monitoring patterns matched NO running process (sum over nothing =
# 0.0), NOT that capture failed. The collector (emulator/app/stats/collector.py
# `_collect_process_stats`) records a process into `process_stats` only if its
# psutil name matches one of the configured patterns, and the report attributes
# a captured process to an agent via the SAME pattern set
# (api/timeseries.py `_resolve_agent_patterns`). So before we bake a target into
# a snapshot we confirm here that each monitored agent's patterns actually match
# a live process — otherwise that snapshot would silently yield 0 stats forever.
#
# NOTE on naming: the collector matches psutil's process name (Windows includes
# ".exe", Linux is the 15-char comm). Here we match against `Get-Process
# ProcessName` (no ".exe") / `ps comm`. Report patterns are start-anchored and
# use re.search, so they match the base name either way; a pattern that depends
# on the ".exe" suffix is the rare exception.
# ===========================================================================


@dataclass
class ProcInfo:
    """One live process as listed by list_processes()."""
    name: str
    pid: int
    cpu: float          # Windows: cumulative CPU seconds; Linux: %CPU
    mem_mb: float       # working-set / RSS in MB


@dataclass
class AgentStatReadiness:
    """Whether an agent's stats-monitoring patterns match a live process."""
    agent_id: int
    agent_name: str
    patterns: List[str]
    source_label: str               # where the patterns came from
    matched: List[ProcInfo] = field(default_factory=list)
    ok: bool = False
    remediation: str = ""           # how to fix, when not ok


@dataclass
class StatsReadinessResult:
    """Aggregate result for a (server, agent-set) stats-readiness check."""
    ok: bool
    per_agent: List[AgentStatReadiness]
    process_table: str              # raw enumerate_processes() output
    report_text: str                # full human-readable report (logged/printed)


def _server_os_candidates(server) -> List[str]:
    """OS strings an AgentDetectionRuleORM.os_regex is matched against.

    Mirrors api/timeseries._server_os_candidates so this readiness check uses
    EXACTLY the same pattern resolution the report/Excel uses.
    """
    if server is None:
        return []
    fam = server.os_family.value if getattr(server, "os_family", None) else ""
    vendor = (server.os_vendor_family or "").lower()
    return [c for c in (fam, vendor, f"{vendor} {fam}".strip()) if c]


def resolve_stat_patterns(session, agent, server) -> Tuple[List[str], str]:
    """Pick the regex list used to attribute captured processes to `agent`.

    Mirrors api/timeseries._resolve_agent_patterns (the canonical report-side
    copy) so the readiness check validates the SAME patterns the report uses:
    detection-rule service_regex (when os_regex matches the server OS) first,
    else AgentORM.process_patterns. Replicated here (not imported) to keep the
    services layer free of the api/fastapi import chain.
    """
    from orchestrator.models.orm import AgentDetectionRuleORM

    candidates = _server_os_candidates(server)
    if candidates:
        rules = (session.query(AgentDetectionRuleORM)
                 .filter(AgentDetectionRuleORM.agent_id == agent.id).all())
        matched: List[str] = []
        for rule in rules:
            try:
                rx = re.compile(rule.os_regex, re.IGNORECASE)
            except re.error:
                continue
            if any(rx.search(c) for c in candidates) and rule.service_regex:
                matched.append(rule.service_regex)
        if matched:
            os_label = server.os_family.value if getattr(server, "os_family", None) else "?"
            return matched, f"detection_rule:{os_label}"
    return (agent.process_patterns or []), "agent.process_patterns"


def _build_list_processes_command(os_family: str) -> str:
    """Parseable process list (name, pid, cpu, mem) — CSV on Windows, columnar
    on Linux. Distinct from build_enumerate_command() which is human-readable."""
    if os_family == "windows":
        return (
            'powershell -Command "'
            "Get-Process | Select-Object ProcessName,Id,CPU,WorkingSet64 | "
            'ConvertTo-Csv -NoTypeInformation"'
        )
    return "ps -eo comm,pid,pcpu,rss --no-headers"


def list_processes(executor, os_family: str) -> List[ProcInfo]:
    """Structured live process list (name/pid/cpu/mem). Never raises — returns
    [] on any failure (callers also keep the raw enumerate dump for forensics)."""
    cmd = _build_list_processes_command(os_family)
    try:
        result = executor.execute(cmd, timeout_sec=30)
        out = result.stdout or ""
    except Exception as e:
        logger.warning("list_processes failed on %s: %s", os_family, e)
        return []

    procs: List[ProcInfo] = []
    if os_family == "windows":
        try:
            reader = csv.DictReader(io.StringIO(out.strip()))
            for r in reader:
                try:
                    name = (r.get("ProcessName") or "").strip()
                    if not name:
                        continue
                    cpu = float(r["CPU"]) if (r.get("CPU") or "").strip() else 0.0
                    ws = float(r["WorkingSet64"]) if (r.get("WorkingSet64") or "").strip() else 0.0
                    procs.append(ProcInfo(name=name, pid=int(r.get("Id") or 0),
                                          cpu=cpu, mem_mb=round(ws / (1024 * 1024), 2)))
                except (ValueError, KeyError):
                    continue
        except csv.Error:
            return []
    else:
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 4:
                continue
            # comm may contain no spaces (ps comm is the basename); the last
            # three columns are pid pcpu rss, the rest is the name.
            name = " ".join(parts[:-3])
            try:
                pid = int(parts[-3])
                cpu = float(parts[-2])
                rss_kb = float(parts[-1])
            except ValueError:
                continue
            procs.append(ProcInfo(name=name, pid=pid, cpu=cpu,
                                  mem_mb=round(rss_kb / 1024, 2)))
    return procs


def check_stats_monitoring_ready(session, executor, server, agents) -> StatsReadinessResult:
    """Confirm each agent's stats-monitoring patterns match >=1 live process.

    `agents` is an iterable of AgentORM. Never raises; on enumeration failure it
    reports ok=False with the failure recorded so the caller can fail the gate.
    """
    os_family = (
        server.os_family.value
        if hasattr(server.os_family, "value") else server.os_family
    )
    raw_table = enumerate_processes(executor, os_family)
    procs = list_processes(executor, os_family)

    per_agent: List[AgentStatReadiness] = []
    for agent in agents:
        patterns, source = resolve_stat_patterns(session, agent, server)
        compiled = []
        bad_patterns = []
        for pat in patterns:
            try:
                compiled.append(re.compile(pat))
            except re.error as e:
                bad_patterns.append(f"{pat!r} ({e})")
        matched = [p for p in procs
                   if any(c.search(p.name) for c in compiled)]
        ok = len(matched) > 0
        remediation = ""
        if not ok:
            os_str = (
                f"{(server.os_vendor_family or '').strip()} {os_family}"
            ).strip().lower()
            lines = [
                f"  patterns tried (source={source}): {patterns or '(none configured)'}",
            ]
            if bad_patterns:
                lines.append(f"  INVALID regex skipped: {bad_patterns}")
            lines += [
                "  => this agent's CPU/memory will be recorded as 0 in EVERY report.",
                "  FIX — make ONE pattern match a real ProcessName/comm from the",
                "        process table above, then re-run:",
                f"    1. agent_detection_rules.service_regex  [preferred]  (UI: Agents -> "
                f"{agent.name} -> Detection Rules; set os_regex to match {os_str!r} "
                "and service_regex to the process name, e.g. '^<ProcessName>')",
                f"    2. agents.process_patterns  [fallback]  (UI: Agents -> {agent.name} "
                "-> Process Patterns)",
                "  ALSO ensure the target's service_monitor_patterns (the collection",
                "  gate sent to the emulator) includes the same process, else it is",
                "  never recorded even if attribution is correct.",
            ]
            remediation = "\n".join(lines)
        per_agent.append(AgentStatReadiness(
            agent_id=agent.id, agent_name=agent.name,
            patterns=patterns, source_label=source,
            matched=matched, ok=ok, remediation=remediation,
        ))

    overall_ok = bool(per_agent) and all(a.ok for a in per_agent)

    # ---- human-readable report ----
    rep: List[str] = []
    rep.append("===== stats-collection readiness =====")
    rep.append(f"process list command: {_build_list_processes_command(os_family)}")
    rep.append(f"live processes parsed: {len(procs)}")
    rep.append("")
    for a in per_agent:
        if a.ok:
            shown = ", ".join(
                f"{m.name}(pid={m.pid}, mem={m.mem_mb}MB)" for m in a.matched[:8]
            )
            rep.append(
                f"[OK]   {a.agent_name} (id={a.agent_id}): "
                f"{len(a.matched)} process(es) matched -> {shown}"
            )
        else:
            rep.append(
                f"[FAIL] {a.agent_name} (id={a.agent_id}): NO live process matched "
                "its stats-monitoring patterns:"
            )
            rep.append(a.remediation)
        rep.append("")
    rep.append("===== raw process table (what we matched against) =====")
    rep.append(raw_table or "<empty>")
    report_text = "\n".join(rep)

    return StatsReadinessResult(
        ok=overall_ok, per_agent=per_agent,
        process_table=raw_table, report_text=report_text,
    )


def capture_agent_process_metrics(session, executor, server, agents):
    """Point-in-time CPU/mem of each agent's matched processes.

    Returns {agent_id: {"agent_name": str, "procs": [ProcInfo, ...]}}.
    Used by the verifier to snapshot stats before/after Live Action so the
    operator can see the agent's impact. Never raises.
    """
    os_family = (
        server.os_family.value
        if hasattr(server.os_family, "value") else server.os_family
    )
    procs = list_processes(executor, os_family)
    out = {}
    for agent in agents:
        patterns, _ = resolve_stat_patterns(session, agent, server)
        compiled = []
        for pat in patterns:
            try:
                compiled.append(re.compile(pat))
            except re.error:
                continue
        matched = [p for p in procs if any(c.search(p.name) for c in compiled)]
        out[agent.id] = {"agent_name": agent.name, "procs": matched}
    return out
