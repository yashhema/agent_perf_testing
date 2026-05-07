#!/usr/bin/env python3
"""Interactive script: pick targets + agents, run each agent's version_cmd.

Lists all servers from the orchestrator DB; user picks one or more.
Lists all agents from the orchestrator DB; user picks one or more.
For each (server, agent), resolves the matching AgentDetectionRuleORM by
the server's OS regex and runs `version_cmd` via SSH (Linux) or WinRM
(Windows) using the same RemoteExecutor factory the live orchestrator uses.

Run from the repo root (agent_perf_testing/):

    python setup/fetch_agent_versions.py
    python setup/fetch_agent_versions.py --servers 7,8 --agents 3,5     # non-interactive
    python setup/fetch_agent_versions.py --json out.json
    python setup/fetch_agent_versions.py --csv out.csv

Credentials: looked up via CredentialsStore (servers.by_server_id ->
servers.by_os_type cascade), same as the live test runner.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))

from sqlalchemy import create_engine                                 # noqa: E402
from sqlalchemy.orm import Session                                   # noqa: E402

from orchestrator.config.credentials import CredentialsStore         # noqa: E402
from orchestrator.config.settings import load_config                 # noqa: E402
from orchestrator.infra.remote_executor import create_executor       # noqa: E402
from orchestrator.models import orm as M                             # noqa: E402,F401
from orchestrator.models.database import Base                        # noqa: E402,F401
from orchestrator.models.enums import ServerRole                     # noqa: E402
from orchestrator.models.orm import (                                # noqa: E402
    AgentDetectionRuleORM,
    AgentORM,
    ServerORM,
)


# ---------------------------------------------------------------------------
# Interactive selection
# ---------------------------------------------------------------------------
def _parse_selection(raw: str, n: int) -> List[int]:
    """Parse '1,3,5' or '1-3,7' into 0-based indices, validated against n."""
    raw = (raw or "").strip().lower()
    if not raw or raw == "all":
        return list(range(n))
    out: List[int] = []
    for token in raw.split(","):
        token = token.strip()
        if not token:
            continue
        if "-" in token:
            a, b = token.split("-", 1)
            start, end = int(a), int(b)
            out.extend(range(start - 1, end))
        else:
            out.append(int(token) - 1)
    seen: set = set()
    cleaned: List[int] = []
    for i in out:
        if 0 <= i < n and i not in seen:
            seen.add(i)
            cleaned.append(i)
    return cleaned


def _prompt_pick(items: List[Any], label_fn, prompt: str) -> List[int]:
    print(f"\n{prompt}")
    for i, it in enumerate(items, start=1):
        print(f"  {i:>3}. {label_fn(it)}")
    if not items:
        return []
    while True:
        raw = input(f"Select {prompt.split(':')[0].lower()} (e.g., 1,3,5 or 1-3 or 'all'): ").strip()
        idx = _parse_selection(raw, len(items))
        if idx:
            return idx
        print("  [error] empty / invalid selection — try again.")


# ---------------------------------------------------------------------------
# Version probing
# ---------------------------------------------------------------------------
def _resolve_version_cmd(server: ServerORM, agent: AgentORM,
                         rules: List[AgentDetectionRuleORM]) -> Dict[str, Any]:
    """Pick the AgentDetectionRule.version_cmd that fits this server's OS.

    Returns a diagnostic dict:
      {version_cmd, status, os_candidates, rules_considered, matched_rule_id}
    where status is one of:
      ok                 — matched a rule with a non-empty version_cmd
      no_version_cmd     — rule matched but version_cmd is null/empty
      no_rule_for_os     — agent has rule(s), none match this server's OS
      no_rule_for_agent  — no AgentDetectionRule for this agent_id at all
    """
    fam = server.os_family.value if server.os_family else ""
    vendor = (server.os_vendor_family or "").lower()
    candidates = [c for c in (fam, vendor, f"{vendor} {fam}".strip()) if c]

    agent_rules = [r for r in rules if r.agent_id == agent.id]
    if not agent_rules:
        return {"version_cmd": None, "status": "no_rule_for_agent",
                "os_candidates": candidates, "rules_considered": [],
                "matched_rule_id": None}

    rules_considered = []
    matched_rule = None
    for rule in agent_rules:
        try:
            rx = re.compile(rule.os_regex, re.IGNORECASE)
            ok = any(rx.search(c) for c in candidates)
            err = None
        except re.error as e:
            ok, err = False, str(e)
        rules_considered.append({
            "rule_id": rule.id,
            "os_regex": rule.os_regex,
            "matched": ok,
            "regex_error": err,
            "has_version_cmd": bool(rule.version_cmd),
        })
        if ok and matched_rule is None:
            matched_rule = rule

    if matched_rule is None:
        return {"version_cmd": None, "status": "no_rule_for_os",
                "os_candidates": candidates,
                "rules_considered": rules_considered,
                "matched_rule_id": None}

    if not matched_rule.version_cmd:
        return {"version_cmd": None, "status": "no_version_cmd",
                "os_candidates": candidates,
                "rules_considered": rules_considered,
                "matched_rule_id": matched_rule.id}

    return {"version_cmd": matched_rule.version_cmd, "status": "ok",
            "os_candidates": candidates,
            "rules_considered": rules_considered,
            "matched_rule_id": matched_rule.id}


def _probe_one(server: ServerORM, agent: AgentORM, version_cmd: str,
               creds_store: CredentialsStore) -> Dict[str, Any]:
    os_family = server.os_family.value if server.os_family else "linux"
    cred = creds_store.get_server_credential(server.id, os_family)
    if not cred:
        # Surface the lookup keys that were tried so the user can fix
        # credentials.json without guessing.
        servers_section = creds_store.raw_data.get("servers", {})
        by_id_keys = sorted(servers_section.get("by_server_id", {}).keys())
        by_os_keys = sorted(servers_section.get("by_os_type", {}).keys())
        return {
            "status": "no_credentials",
            "stdout": "",
            "stderr": (f"tried by_server_id[{server.id}] and "
                       f"by_os_type[{os_family}]; "
                       f"available by_server_id={by_id_keys}, "
                       f"by_os_type={by_os_keys}"),
            "exit_code": None,
        }
    try:
        executor = create_executor(
            os_family=os_family,
            host=server.ip_address,
            username=cred.username,
            password=cred.password,
        )
    except Exception as e:
        return {"status": "connect_error", "stdout": "", "stderr": str(e),
                "exit_code": None}
    try:
        res = executor.execute(version_cmd, timeout_sec=30)
        out = (res.stdout or "").strip()
        err = (res.stderr or "").strip()
        status = "ok" if res.success and out else ("empty" if res.success else "command_failed")
        return {"status": status, "stdout": out[:500],
                "stderr": err[:500], "exit_code": res.exit_code}
    except Exception as e:
        return {"status": "exec_error", "stdout": "", "stderr": str(e),
                "exit_code": None}
    finally:
        try:
            executor.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config",
                   default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    p.add_argument("--db-url", default=None)
    p.add_argument("--credentials", default=None,
                   help="path to credentials.json (default: from config)")
    p.add_argument("--servers", default=None,
                   help="comma-separated server ids (skip interactive picker)")
    p.add_argument("--agents", default=None,
                   help="comma-separated agent ids (skip interactive picker)")
    p.add_argument("--json", dest="json_out", default=None,
                   help="write results JSON to this path")
    p.add_argument("--csv", dest="csv_out", default=None,
                   help="write results CSV to this path")
    p.add_argument("--debug", action="store_true",
                   help="print os candidates / rules considered for each probe")
    args = p.parse_args()

    cfg = load_config(args.config)
    db_url = args.db_url or cfg.database.url
    # Match cleanup_targets.py / retake_snapshots.py: anchor credentials.json
    # to REPO/orchestrator/config so the script works regardless of CWD.
    # cfg.credentials_path from the YAML is often relative and resolves
    # against the wrong directory when run from setup/.
    default_cred = REPO / "orchestrator" / "config" / "credentials.json"
    cred_path = args.credentials or str(default_cred)
    cred_path_obj = Path(cred_path).resolve()
    print(f"# config:       {Path(args.config).resolve()}")
    print(f"# db url:       {db_url}")
    print(f"# credentials:  {cred_path_obj} (exists={cred_path_obj.exists()})")
    creds_store = CredentialsStore(cred_path)
    raw = creds_store.raw_data
    servers_section = raw.get("servers", {})
    by_id = sorted(servers_section.get("by_server_id", {}).keys())
    by_os = sorted(servers_section.get("by_os_type", {}).keys())
    print(f"# creds loaded: top-level keys={sorted(raw.keys())}; "
          f"servers.by_server_id keys={by_id}; "
          f"servers.by_os_type keys={by_os}")
    if not by_id and not by_os:
        print("# [warn] credentials.json has no servers.by_server_id or "
              "servers.by_os_type entries — every probe will fail with "
              "no_credentials. Use --credentials /path/to/credentials.json "
              "to point at a populated file.")

    engine = create_engine(db_url)
    with Session(engine) as session:
        # Only target servers — agents aren't installed on load generators.
        all_servers = (session.query(ServerORM)
                       .filter(ServerORM.role == ServerRole.target)
                       .order_by(ServerORM.hostname).all())
        all_agents = (session.query(AgentORM)
                      .order_by(AgentORM.name).all())
        all_rules = session.query(AgentDetectionRuleORM).all()

        # Server selection
        if args.servers:
            wanted = {int(s) for s in args.servers.split(",") if s.strip()}
            servers = [s for s in all_servers if s.id in wanted]
            missing = wanted - {s.id for s in servers}
            if missing:
                print(f"[warn] server ids not found: {sorted(missing)}",
                      file=sys.stderr)
        else:
            idx = _prompt_pick(
                all_servers,
                lambda s: f"#{s.id:<4} {s.hostname:<30} ip={s.ip_address:<15} "
                          f"os={s.os_family.value if s.os_family else '?'}",
                "Servers:")
            servers = [all_servers[i] for i in idx]

        if not servers:
            print("No servers selected.", file=sys.stderr)
            return 2

        # Agent selection
        if args.agents:
            wanted = {int(a) for a in args.agents.split(",") if a.strip()}
            agents = [a for a in all_agents if a.id in wanted]
            missing = wanted - {a.id for a in agents}
            if missing:
                print(f"[warn] agent ids not found: {sorted(missing)}",
                      file=sys.stderr)
        else:
            idx = _prompt_pick(
                all_agents,
                lambda a: f"#{a.id:<4} {a.name}",
                "Agents:")
            agents = [all_agents[i] for i in idx]

        if not agents:
            print("No agents selected.", file=sys.stderr)
            return 2

        # Probe
        results: List[Dict[str, Any]] = []
        print(f"\nProbing {len(servers)} server(s) x {len(agents)} agent(s)...\n")
        for srv in servers:
            for ag in agents:
                resolved = _resolve_version_cmd(srv, ag, all_rules)
                vcmd = resolved["version_cmd"]
                row: Dict[str, Any] = {
                    "server_id": srv.id,
                    "hostname": srv.hostname,
                    "ip": srv.ip_address,
                    "os_family": srv.os_family.value if srv.os_family else None,
                    "os_vendor_family": srv.os_vendor_family,
                    "agent_id": ag.id,
                    "agent_name": ag.name,
                    "version_cmd": vcmd,
                    "matched_rule_id": resolved.get("matched_rule_id"),
                    "os_candidates": resolved.get("os_candidates"),
                    "rules_considered": resolved.get("rules_considered"),
                }
                if not vcmd:
                    # resolver already classified the failure
                    row.update({"status": resolved["status"],
                                "stdout": "", "stderr": "",
                                "exit_code": None})
                else:
                    row.update(_probe_one(srv, ag, vcmd, creds_store))
                results.append(row)
                print(f"  {srv.hostname:<25} {ag.name:<20} "
                      f"-> {row['status']:<18} "
                      f"{(row.get('stdout') or row.get('stderr') or '').splitlines()[0:1]}")
                if args.debug and row["status"] in {
                        "no_rule_for_agent", "no_rule_for_os",
                        "no_version_cmd", "no_credentials"}:
                    print(f"      os_candidates={resolved.get('os_candidates')}")
                    for rc in resolved.get("rules_considered", []):
                        print(f"      rule#{rc['rule_id']} os_regex={rc['os_regex']!r} "
                              f"matched={rc['matched']} has_version_cmd={rc['has_version_cmd']}"
                              + (f" regex_error={rc['regex_error']}" if rc.get('regex_error') else ""))
                    if row["status"] == "no_credentials":
                        print(f"      stderr: {row['stderr']}")

    # Print summary table
    print("\n" + "=" * 100)
    print(f"{'Hostname':<25} {'Agent':<20} {'Status':<20} {'Version / Output'}")
    print("-" * 100)
    for r in results:
        first_line = (r.get("stdout") or r.get("stderr") or "").splitlines()
        first_line = first_line[0] if first_line else ""
        print(f"{r['hostname']:<25} {r['agent_name']:<20} {r['status']:<20} {first_line[:50]}")
    print("=" * 100)

    if args.json_out:
        Path(args.json_out).write_text(json.dumps(results, indent=2))
        print(f"\nJSON written: {args.json_out}")
    if args.csv_out:
        with open(args.csv_out, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=[
                "server_id", "hostname", "ip", "os_family",
                "agent_id", "agent_name", "version_cmd",
                "status", "exit_code", "stdout", "stderr"])
            w.writeheader()
            for r in results:
                w.writerow({k: r.get(k) for k in w.fieldnames})
        print(f"CSV written: {args.csv_out}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
