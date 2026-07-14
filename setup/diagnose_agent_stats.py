#!/usr/bin/env python3
"""Standalone agent-presence + stats-capture diagnostic (Tanium by default).

Answers "why did only 1 of N targets capture agent stats?". For each selected
target it does TWO things, in order, and prints a verdict:

  1. PRESENCE  -- is the agent actually running on the box?
       services.agent_presence.detect_agent() (detection-rule service_regex).
  2. STATS CAPTURE -- will/did the emulator record it, and will the report
       attribute it? services.agent_presence.check_stats_monitoring_ready()
       runs the SAME two gates production uses:
         COLLECTION  gate = emulator service_monitor_patterns, derived from the
                     agent's detection-rule service_regex ONLY. If this is empty
                     or matches no live process -> emulator records NOTHING ->
                     CPU/mem = 0 (this is the usual "captured on only 1 server").
         ATTRIBUTION gate = report patterns (detection service_regex, else
                     agents.process_patterns). If this misses -> data recorded
                     but not labelled to the agent.
       capture_agent_process_metrics() then shows the point-in-time CPU/mem of
       the matched processes.

Because it calls the real production helpers, the verdict cannot drift from what
a live run does.

Target selection (first that is given wins):
  --run-id N     use that baseline run's targets (and each target's tested_agent)
  --servers 3,7  explicit server ids
  --hosts 0019   hostname/ip substrings (comma-separated)
  (default)      all target-role servers

Run from the repo root (agent_perf_testing/):

    python setup/diagnose_agent_stats.py                          # all targets, Tanium
    python setup/diagnose_agent_stats.py --run-id 44
    python setup/diagnose_agent_stats.py --hosts 0019,0015,0006,0007
    python setup/diagnose_agent_stats.py --agent falcon --show-procs
    python setup/diagnose_agent_stats.py --hosts 0008 --run-startup   # live-test Agent Startup, no revert
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import List, Optional

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))

from sqlalchemy import create_engine                                    # noqa: E402
from sqlalchemy.orm import Session                                      # noqa: E402

from orchestrator.config.credentials import CredentialsStore            # noqa: E402
from orchestrator.config.settings import load_config                    # noqa: E402
from orchestrator.infra.remote_executor import create_executor         # noqa: E402
from orchestrator.models.enums import ServerRole                        # noqa: E402
from orchestrator.models.orm import (                                   # noqa: E402
    AgentORM, ServerORM, BaselineTestRunTargetORM, BaselineExecutionResultORM,
)
from orchestrator.services.agent_presence import (                      # noqa: E402
    detect_agent, check_stats_monitoring_ready, capture_agent_process_metrics,
    resolve_stat_patterns,
)


def _section(title: str) -> None:
    bar = "=" * 78
    print(f"\n{bar}\n{title}\n{bar}")


def _check(label: str, status: str, detail: str = "") -> None:
    tag = {"ok": "[ OK ]", "fail": "[FAIL]", "warn": "[WARN]", "info": "[INFO]"}.get(status, "[ ?? ]")
    print(f"  {tag}  {label}")
    if detail:
        for line in str(detail).rstrip().splitlines():
            print(f"          {line}")


def _parse_ids(raw: str) -> List[int]:
    return [int(t) for t in (raw or "").replace(" ", "").split(",") if t]


def resolve_agent(session, name_sub: str, agent_id: Optional[int]) -> Optional[AgentORM]:
    if agent_id is not None:
        return session.get(AgentORM, agent_id)
    q = session.query(AgentORM).all()
    matches = [a for a in q
               if name_sub.lower() in (a.name or "").lower()
               or name_sub.lower() in (a.vendor or "").lower()]
    if not matches:
        print(f"No agent matches '{name_sub}'. Known agents: "
              + ", ".join(f"{a.id}:{a.name}" for a in q))
        return None
    if len(matches) > 1:
        print(f"'{name_sub}' matched several agents; pass --agent-id:")
        for a in matches:
            print(f"  id={a.id}  {a.name} (vendor={a.vendor})")
        return None
    return matches[0]


def select_targets(session, args) -> List[tuple]:
    """Return list of (ServerORM, tested_agent_id_or_None)."""
    if args.run_id is not None:
        rows = (session.query(BaselineTestRunTargetORM)
                .filter(BaselineTestRunTargetORM.baseline_test_run_id == args.run_id).all())
        out = []
        for r in rows:
            srv = session.get(ServerORM, r.target_id)
            if srv:
                out.append((srv, r.tested_agent_id))
        return out
    if args.servers:
        ids = set(_parse_ids(args.servers))
        return [(s, None) for s in session.query(ServerORM)
                .filter(ServerORM.id.in_(ids)).order_by(ServerORM.hostname).all()]
    if args.hosts:
        subs = [h.strip().lower() for h in args.hosts.split(",") if h.strip()]
        all_srv = session.query(ServerORM).order_by(ServerORM.hostname).all()
        return [(s, None) for s in all_srv
                if any(sub in (s.hostname or "").lower() or sub in (s.ip_address or "")
                       for sub in subs)]
    # default: all target-role servers
    return [(s, None) for s in session.query(ServerORM)
            .filter(ServerORM.role == ServerRole.target)
            .order_by(ServerORM.hostname).all()]


def diagnose_one(session, credentials, server, agent, show_procs: bool,
                 run_startup: bool = False) -> dict:
    os_family = server.os_family.value if server.os_family else "linux"
    _section(f"{server.hostname}  (id={server.id}, {server.ip_address}, {os_family})  "
             f"agent='{agent.name}' (id={agent.id})")

    verdict = {"server": server.hostname, "present": None,
               "collection": None, "attribution": None, "nprocs": 0,
               "captured": False, "note": ""}

    cred = credentials.get_server_credential(server.id, os_family)
    if cred is None:
        _check("credentials", "fail", "no credentials resolved (credentials.json)")
        verdict["note"] = "no creds"
        return verdict

    executor = create_executor(os_family=os_family, host=server.ip_address,
                               username=cred.username, password=cred.password)
    try:
        # connectivity
        try:
            h = executor.execute("hostname", timeout_sec=15)
            if not (h and h.success and (h.stdout or "").strip()):
                _check("connectivity", "fail", "could not run hostname (auth/ssh)")
                verdict["note"] = "unreachable"
                return verdict
        except Exception as e:
            _check("connectivity", "fail", str(e))
            verdict["note"] = "unreachable"
            return verdict

        # ---- Step 1: PRESENCE ----
        print("\n  -- Step 1: agent present / running? --")
        pres = detect_agent(session, executor, server, agent)
        verdict["present"] = pres.running
        _check(f"{agent.name} running", "ok" if pres.running else "fail",
               (f"evidence: {pres.evidence}" if pres.running
                else "no matching RUNNING service found"))
        if not pres.running:
            # the diagnostics trace explains WHY (no rule / os_regex miss / not running)
            _check("presence diagnostics", "info", pres.diagnostics)

        # ---- Step 1b: run Agent Startup steps LIVE (no revert) + re-check ----
        # Lets an operator validate the installer's Agent Startup command starts
        # the agent, exactly as the run would after a revert -- but on the live
        # box, no snapshot revert. Windows command steps run in cmd.exe (use
        # sc/net start), Linux in bash (systemctl start).
        if run_startup:
            print("\n  -- Step 1b: run Agent Startup steps (no revert) + re-check --")
            from orchestrator.core.agent_startup import run_agent_startup, _pick_installer
            inst = _pick_installer(session, agent.id, server)
            steps = ((inst.agent_startup or {}).get("steps")
                     if (inst and isinstance(inst.agent_startup, dict)) else None)
            if not steps:
                _check("Agent Startup steps defined", "warn",
                       "none for this agent/OS — add them in the installer's "
                       "'Agent Startup' section (or start the service manually).")
            else:
                _check(f"Agent Startup steps defined: {len(steps)}", "info")
                ok, reason = run_agent_startup(session, executor, server, agent.id, cred)
                _check("ran Agent Startup steps", "ok" if ok else "fail",
                       reason or "steps executed (exit 0)")
                pres = detect_agent(session, executor, server, agent)
                verdict["present"] = pres.running
                _check(f"{agent.name} running AFTER startup",
                       "ok" if pres.running else "fail",
                       f"evidence: {pres.evidence}" if pres.running
                       else "still NOT running — check the command/shell (Windows "
                            "command steps run in cmd.exe, NOT PowerShell) and creds.")

        # ---- Step 2: STATS CAPTURE (two gates) ----
        print("\n  -- Step 2: will stats be captured + attributed? --")
        rdy = check_stats_monitoring_ready(session, executor, server, [agent])
        pa = rdy.per_agent[0] if rdy.per_agent else None
        if pa is None:
            _check("stats readiness", "fail", "no readiness result")
            return verdict
        verdict["collection"] = pa.collection_ok
        verdict["attribution"] = pa.attribution_ok
        _check("COLLECTION gate (emulator will record?)",
               "ok" if pa.collection_ok else "fail",
               f"patterns={pa.collection_patterns or '(EMPTY)'}  source={pa.collection_source}\n"
               + ("matched: " + ", ".join(f"{m.name}(pid={m.pid})" for m in pa.collection_matched[:8])
                  if pa.collection_matched else "matched: none"))
        _check("ATTRIBUTION gate (report will label to agent?)",
               "ok" if pa.attribution_ok else "fail",
               f"patterns={pa.attribution_patterns or '(none)'}  source={pa.attribution_source}\n"
               + ("matched: " + ", ".join(f"{m.name}(pid={m.pid})" for m in pa.attribution_matched[:8])
                  if pa.attribution_matched else "matched: none"))
        if pa.remediation:
            _check("remediation", "warn", pa.remediation)

        # ---- Step 3: point-in-time capture ----
        print("\n  -- Step 3: capture agent CPU/mem now --")
        cap = capture_agent_process_metrics(session, executor, server, [agent])
        procs = cap.get(agent.id, {}).get("procs", [])
        verdict["nprocs"] = len(procs)
        if procs:
            total_cpu = sum(p.cpu for p in procs)
            total_mem = sum(p.mem_mb for p in procs)
            _check(f"captured {len(procs)} process(es)  cpu~{total_cpu:.1f}  mem~{total_mem:.1f}MB", "ok",
                   "\n".join(f"{p.name} pid={p.pid} cpu={p.cpu} mem={p.mem_mb}MB" for p in procs[:15]))
        else:
            _check("captured 0 processes for this agent", "fail",
                   "nothing to sample -> this target contributes 0 stats.")

        verdict["captured"] = bool(pa.collection_ok and pa.attribution_ok and procs)
        if show_procs or not verdict["captured"]:
            print("\n  -- raw process table --")
            print(rdy.process_table)
        return verdict
    finally:
        try:
            executor.close()
        except Exception:
            pass


def _peek_stats_file(path: str, patterns: List[str]) -> dict:
    """Open a run's stats JSON and count how many process_stats entries match
    the agent's patterns. This is what the report actually sums per agent."""
    compiled = []
    for p in patterns:
        try:
            compiled.append(re.compile(p))
        except re.error:
            pass
    try:
        with open(path) as f:
            data = json.load(f)
    except Exception as e:
        return {"error": str(e)}
    samples = data.get("samples") or []
    names = {}
    agent_hits = 0
    for s in samples:
        for ps in s.get("process_stats", []) or []:
            nm = ps.get("name", "")
            names[nm] = names.get(nm, 0) + 1
            if any(c.search(nm) for c in compiled):
                agent_hits += 1
    return {"samples": len(samples), "distinct_names": names,
            "agent_procstat_rows": agent_hits}


def inspect_run_capture(session, run_id: int, server, agent) -> dict:
    """What did THIS run actually record for this target/agent? Reads the stored
    per-target monitor patterns + execution-result rows + stats files -- the
    ground truth behind the report (distinct from the live check above)."""
    print(f"\n  -- Step 4: what run {run_id} ACTUALLY captured (stored data) --")
    tgt = (session.query(BaselineTestRunTargetORM)
           .filter(BaselineTestRunTargetORM.baseline_test_run_id == run_id,
                   BaselineTestRunTargetORM.target_id == server.id).first())
    if tgt is None:
        _check("target not part of this run", "warn",
               f"no BaselineTestRunTarget row for run {run_id} / server {server.id}")
        return {"run_captured": None, "note": "not in run"}

    ta = session.get(AgentORM, tgt.tested_agent_id) if tgt.tested_agent_id else None
    _check("run's tested_agent for this target",
           "ok" if (ta and ta.id == agent.id) else "warn",
           f"tested_agent_id={tgt.tested_agent_id} "
           f"({ta.name if ta else 'NULL'}); checking against '{agent.name}'"
           + ("" if (ta and ta.id == agent.id)
              else "  <-- MISMATCH: run attributes stats to a DIFFERENT agent"))
    _check("stored service_monitor_patterns (sent to emulator at run time)",
           "ok" if tgt.service_monitor_patterns else "fail",
           str(tgt.service_monitor_patterns) if tgt.service_monitor_patterns
           else "EMPTY -> emulator recorded NOTHING for this target in the run")

    patterns, _src = resolve_stat_patterns(session, agent, server)
    rows = (session.query(BaselineExecutionResultORM)
            .filter(BaselineExecutionResultORM.baseline_test_run_id == run_id,
                    BaselineExecutionResultORM.server_id == server.id)
            .order_by(BaselineExecutionResultORM.load_profile_id,
                      BaselineExecutionResultORM.cycle).all())
    if not rows:
        _check("execution-result rows for this target", "fail",
               "NONE -> this target produced no results in the run.")
        return {"run_captured": False, "note": "no exec rows"}

    any_capture = False
    for er in rows:
        tag = "ok" if (er.cpu_avg or 0) > 0 else "fail"
        peek = _peek_stats_file(er.stats_path, patterns) if er.stats_path else {"error": "no stats_path"}
        if "error" in peek:
            peekstr = f"stats file: {peek['error']}"
        else:
            hits = peek["agent_procstat_rows"]
            any_capture = any_capture or hits > 0
            top = sorted(peek["distinct_names"].items(), key=lambda kv: -kv[1])[:6]
            peekstr = (f"stats file: {peek['samples']} samples, "
                       f"{hits} process_stats rows match {patterns}; "
                       f"names seen: {', '.join(n for n, _ in top) or '(none)'}")
        _check(f"LP={er.load_profile_id} cycle={er.cycle} status={er.status} "
               f"cpu_avg={er.cpu_avg} mem_avg={er.mem_avg}", tag, peekstr)

    return {"run_captured": any_capture,
            "note": "" if any_capture else "run recorded 0 agent process_stats"}


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    p.add_argument("--db-url", default=None)
    p.add_argument("--credentials", default=None)
    p.add_argument("--agent", default="tanium", help="agent name/vendor substring (default: tanium)")
    p.add_argument("--agent-id", type=int, default=None, help="explicit agent id (overrides --agent)")
    p.add_argument("--run-id", type=int, default=None, help="use this baseline run's targets")
    p.add_argument("--servers", default=None, help="explicit server ids, comma-separated")
    p.add_argument("--hosts", default=None, help="hostname/ip substrings, comma-separated")
    p.add_argument("--show-procs", action="store_true", help="always dump the raw process table")
    p.add_argument("--run-startup", action="store_true",
                   help="LIVE-TEST the installer's Agent Startup steps on the target "
                        "(no revert): run them, then re-check the agent is running. "
                        "This RUNS the startup commands on the box.")
    args = p.parse_args()

    cfg = load_config(args.config)
    db_url = args.db_url or cfg.database.url
    cred_path = args.credentials or str(REPO / "orchestrator" / "config" / "credentials.json")
    print(f"# config:      {Path(args.config).resolve()}")
    print(f"# db url:      {db_url}")
    print(f"# credentials: {Path(cred_path).resolve()} (exists={Path(cred_path).exists()})")
    credentials = CredentialsStore(cred_path)

    engine = create_engine(db_url)
    verdicts = []
    with Session(engine) as session:
        default_agent = resolve_agent(session, args.agent, args.agent_id)
        targets = select_targets(session, args)
        if not targets:
            print("No targets selected.")
            return 1
        print(f"\nChecking {len(targets)} target(s) for agent '{args.agent}'...")

        for server, tested_agent_id in targets:
            # per-target tested_agent (from --run-id) overrides the default
            agent = session.get(AgentORM, tested_agent_id) if tested_agent_id else default_agent
            if agent is None:
                _section(f"{server.hostname} (id={server.id})")
                _check("no agent to check", "fail",
                       "target has no tested_agent_id and --agent matched nothing")
                verdicts.append({"server": server.hostname, "present": None,
                                 "collection": None, "attribution": None,
                                 "nprocs": 0, "captured": False, "note": "no agent"})
                continue
            try:
                v = diagnose_one(session, credentials, server, agent, args.show_procs,
                                 run_startup=args.run_startup)
            except Exception as e:
                _check("UNEXPECTED ERROR", "fail", str(e))
                v = {"server": server.hostname, "present": None,
                     "collection": None, "attribution": None,
                     "nprocs": 0, "captured": False, "note": f"error: {e}"}
            # Ground truth from the run's stored data (independent of live box).
            if args.run_id is not None:
                try:
                    rc = inspect_run_capture(session, args.run_id, server, agent)
                    v["run_captured"] = rc.get("run_captured")
                    if rc.get("note") and not v.get("note"):
                        v["note"] = rc["note"]
                except Exception as e:
                    _check("run-capture inspection error", "warn", str(e))
            verdicts.append(v)

    # ---- summary ----
    show_run = args.run_id is not None
    _section("SUMMARY  (why only some targets capture)")
    hdr = f"  {'server':32s} {'present':8s} {'collect':8s} {'attrib':8s} {'#proc':6s}"
    if show_run:
        hdr += f" {'run_cap':8s}"
    print(hdr + " verdict (LIVE)")
    print(f"  {'-'*32:32s} {'-'*8:8s} {'-'*8:8s} {'-'*8:8s} {'-'*6:6s}"
          + (f" {'-'*8:8s}" if show_run else "") + " -------")

    def _b(v):
        return "-" if v is None else ("yes" if v else "NO")

    ncap = 0
    for v in verdicts:
        if v["captured"]:
            ncap += 1
        line = (f"  {v['server'][:32]:32s} {_b(v['present']):8s} {_b(v['collection']):8s} "
                f"{_b(v['attribution']):8s} {str(v['nprocs']):6s}")
        if show_run:
            line += f" {_b(v.get('run_captured')):8s}"
        line += (f" {'CAPTURED' if v['captured'] else 'NOT CAPTURED'}"
                 + (f"  ({v['note']})" if v.get('note') else ""))
        print(line)
    print(f"\n  {ncap}/{len(verdicts)} target(s) would capture LIVE for this agent.")
    if show_run:
        print("  run_cap = what run actually recorded (stored process_stats). LIVE=yes")
        print("  but run_cap=NO means the box is fine NOW but the run's snapshot/config")
        print("  (stored service_monitor_patterns, tested_agent, or a Tanium-less snapshot)")
        print("  was not -> re-snapshot with the agent running, or fix the run config.")
    print("  A 'NO' in collect = emulator records nothing (fix the agent's "
          "detection-rule service_regex/os_regex to match this box).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
