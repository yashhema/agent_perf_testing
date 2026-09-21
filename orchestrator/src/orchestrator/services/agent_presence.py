"""Active agent-presence detection on a live target.

Shared by:
  - api/admin.py server-prep (_detect_running_agents) — checks all agents
  - core/test_batch_worker.py — verifies expected agents are running
    after install, before snapshot
  - setup/snapshot_tester.py — pre/post install verification

The detection rule lives in agent_detection_rules:
  - os_regex     — matched against "{vendor_family} {os_family}" lower-cased
  - service_regex — matched against running-service names on the target;
                    if no service matches, matched against live PROCESS names
                    (same psutil-faithful matcher as the stats gate). Needed
                    for agents that run as a plain daemon with no systemd unit
                    / Windows service (e.g. PKWARE on Linux).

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
    # Process-table fallback (fetched lazily, once per agent). Some agents
    # register no systemd unit / Windows service and run as a plain daemon
    # (PKWARE on Linux: /usr/pkware/pkzip/bin/package), so the service probe
    # prints NONE even though the agent is up. Same matcher as the stats gate
    # (list_processes + _match_procs) so presence and capture agree.
    procs_cache: Optional[List["ProcInfo"]] = None

    def _procs() -> List["ProcInfo"]:
        nonlocal procs_cache
        if procs_cache is None:
            procs_cache = list_processes(executor, os_family)
        return procs_cache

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
        # Fallback: match the same regex against live process names.
        proc_cmd = _build_list_processes_command(os_family)
        if proc_cmd not in probe_commands:
            probe_commands.append(proc_cmd)
        procs = _procs()
        trace.append(
            f"  process fallback: {len(procs)} live process(es) via {proc_cmd}"
        )
        hits, bad = _match_procs([rule.service_regex], procs, os_family)
        if bad:
            trace.append(f"  process fallback: INVALID regex {bad}")
        if hits:
            evidence = "; ".join(
                f"PROCESS: {h.name} (pid {h.pid})" for h in hits[:5]
            )
            trace.append(
                f"  -> matched RUNNING process(es) vs service_regex "
                f"{rule.service_regex!r}: {evidence}"
            )
            trace.append(
                f"RESULT: running=true (via rule #{rule.id}, process "
                "fallback — agent has no service unit)."
            )
            return AgentPresence(
                agent_id=agent.id, agent_name=agent.name,
                running=True, rule_id=rule.id, evidence=evidence,
                raw_probe_output=last_raw,
                os_str_used=os_str, matched_rule_ids=matched_ids,
                probe_commands=probe_commands, diagnostics="\n".join(trace),
            )
        trace.append(
            f"  -> no live process name matched service_regex "
            f"{rule.service_regex!r} either."
        )

    if matched_rules:
        trace.append(
            "RESULT: rule(s) matched the OS but no probe found a RUNNING "
            "service OR process -> running=false (agent installed but not "
            "running, or service_regex matches neither the unit name nor "
            "the process name)."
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
    """Whether an agent will actually get CPU/memory captured. Two gates, both
    required (either failing => 0 stats):

      COLLECTION gate — the emulator records a process into process_stats only
        if its psutil name matches a `service_monitor_patterns` regex. Those are
        derived (agent_set_config.derive_from_agent_sets) from the agent's
        AgentDetectionRule.service_regex ONLY — `process_patterns` is NOT used.
      ATTRIBUTION gate — the report/dashboard attributes a captured process to
        the agent via detection service_regex, ELSE agent.process_patterns.

    An agent with process_patterns but no matching detection rule passes
    attribution yet the emulator is configured with NO patterns -> nothing is
    ever recorded. That is exactly why a target can "match" but show no data.
    """
    agent_id: int
    agent_name: str
    # collection gate (what the emulator will actually record)
    collection_patterns: List[str] = field(default_factory=list)
    collection_source: str = ""
    collection_matched: List[ProcInfo] = field(default_factory=list)
    collection_ok: bool = False
    # attribution gate (what the report will label)
    attribution_patterns: List[str] = field(default_factory=list)
    attribution_source: str = ""
    attribution_matched: List[ProcInfo] = field(default_factory=list)
    attribution_ok: bool = False
    ok: bool = False                # collection_ok AND attribution_ok
    remediation: str = ""           # how to fix, when not ok


@dataclass
class StatsReadinessResult:
    """Aggregate result for a (server, agent-set) stats-readiness check."""
    ok: bool
    per_agent: List[AgentStatReadiness]
    process_table: str              # raw enumerate_processes() output
    report_text: str                # full human-readable report (logged/printed)


def resolve_stat_patterns(session, agent, server) -> Tuple[List[str], str]:
    """ATTRIBUTION patterns (what the report labels to the agent). Thin wrapper
    over the single source of truth agent_set_config.resolve_attribution_patterns
    — the SAME function api/timeseries uses — so verifier and report can't drift.
    """
    from orchestrator.services.agent_set_config import resolve_attribution_patterns
    return resolve_attribution_patterns(session, agent, server)


def resolve_collection_patterns(session, agent, server) -> Tuple[List[str], str]:
    """COLLECTION patterns (what the emulator is actually configured with, i.e.
    what decides whether a process is recorded at all). Thin wrapper over the
    single source of truth agent_set_config.derive_collection_patterns_for_agent
    — the SAME per-agent derivation the real run's service_monitor_patterns come
    from — so the verifier validates exactly what production sends the emulator.
    """
    from orchestrator.services.agent_set_config import (
        derive_collection_patterns_for_agent,
    )
    patterns, _dirs = derive_collection_patterns_for_agent(session, server, agent.id)
    if patterns:
        return patterns, "detection_rule.service_regex (emulator collection gate)"
    return [], ("NO detection rule matched this OS — the emulator would be sent "
                "an EMPTY service_monitor_patterns and record nothing "
                "(process_patterns is NOT used by the collector)")


def _psutil_name_candidates(name: str, os_family: str) -> List[str]:
    """Names to match a pattern against, mirroring what the collector's psutil
    sees. On Windows psutil name() includes '.exe' but Get-Process ProcessName
    does not, so we test both; on Linux comm ~= psutil name."""
    if os_family == "windows" and not name.lower().endswith(".exe"):
        return [name, name + ".exe"]
    return [name]


def _match_procs(patterns: List[str], procs: List["ProcInfo"], os_family: str):
    """Return (matched ProcInfo, invalid_pattern_strings) using psutil-faithful
    name matching (re.search, same as the collector/report)."""
    compiled = []
    bad = []
    for pat in patterns:
        try:
            compiled.append(re.compile(pat))
        except re.error as e:
            bad.append(f"{pat!r} ({e})")
    matched = []
    for p in procs:
        names = _psutil_name_candidates(p.name, os_family)
        if any(c.search(n) for c in compiled for n in names):
            matched.append(p)
    return matched, bad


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
    os_str = f"{(server.os_vendor_family or '')} {os_family}".strip().lower()

    per_agent: List[AgentStatReadiness] = []
    for agent in agents:
        # --- COLLECTION gate: will the emulator even record it? ---
        coll_patterns, coll_source = resolve_collection_patterns(session, agent, server)
        coll_matched, coll_bad = _match_procs(coll_patterns, procs, os_family)
        collection_ok = len(coll_matched) > 0

        # --- ATTRIBUTION gate: will the report label it to this agent? ---
        attr_patterns, attr_source = resolve_stat_patterns(session, agent, server)
        attr_matched, attr_bad = _match_procs(attr_patterns, procs, os_family)
        attribution_ok = len(attr_matched) > 0

        ok = collection_ok and attribution_ok
        remediation = ""
        if not ok:
            lines = []
            if not collection_ok:
                lines += [
                    f"  [COLLECTION gate FAILED] emulator service_monitor_patterns "
                    f"= {coll_patterns or '(EMPTY)'}  (source: {coll_source})",
                    "    => the emulator records NOTHING for this agent, so CPU/mem",
                    "       is 0 no matter what the report patterns say.",
                    f"    FIX: add/adjust an agent_detection_rules row for {agent.name} "
                    f"whose os_regex matches {os_str!r} and whose service_regex matches",
                    "         a real process name from the table below. The collector",
                    "         uses ONLY detection-rule service_regex — NOT process_patterns.",
                ]
                if coll_bad:
                    lines.append(f"    INVALID collection regex skipped: {coll_bad}")
            if not attribution_ok:
                lines += [
                    f"  [ATTRIBUTION gate FAILED] report patterns "
                    f"= {attr_patterns or '(none)'}  (source: {attr_source})",
                    "    => even if recorded, the report cannot attribute it to this agent.",
                    f"    FIX: detection service_regex (preferred) or agents.process_patterns "
                    f"for {agent.name} must match the process name.",
                ]
                if attr_bad:
                    lines.append(f"    INVALID attribution regex skipped: {attr_bad}")
            remediation = "\n".join(lines)

        per_agent.append(AgentStatReadiness(
            agent_id=agent.id, agent_name=agent.name,
            collection_patterns=coll_patterns, collection_source=coll_source,
            collection_matched=coll_matched, collection_ok=collection_ok,
            attribution_patterns=attr_patterns, attribution_source=attr_source,
            attribution_matched=attr_matched, attribution_ok=attribution_ok,
            ok=ok, remediation=remediation,
        ))

    overall_ok = bool(per_agent) and all(a.ok for a in per_agent)

    # ---- human-readable report ----
    rep: List[str] = []
    rep.append("===== stats-collection readiness (2 gates: COLLECTION + ATTRIBUTION) =====")
    rep.append(f"process list command: {_build_list_processes_command(os_family)}")
    rep.append(f"live processes parsed: {len(procs)}  (os_str={os_str!r})")
    rep.append("")
    for a in per_agent:
        tag = "[OK]  " if a.ok else "[FAIL]"
        rep.append(f"{tag} {a.agent_name} (id={a.agent_id})")
        cshown = ", ".join(f"{m.name}(pid={m.pid})" for m in a.collection_matched[:8])
        ashown = ", ".join(f"{m.name}(pid={m.pid}, mem={m.mem_mb}MB)"
                           for m in a.attribution_matched[:8])
        rep.append(
            f"    collection : {'OK' if a.collection_ok else 'FAIL'} "
            f"patterns={a.collection_patterns or '(EMPTY)'} -> "
            f"{cshown or 'no match'}"
        )
        rep.append(
            f"    attribution: {'OK' if a.attribution_ok else 'FAIL'} "
            f"patterns={a.attribution_patterns or '(none)'} -> "
            f"{ashown or 'no match'}"
        )
        if a.remediation:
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
