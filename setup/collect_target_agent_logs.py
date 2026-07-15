#!/usr/bin/env python3
"""Go through an agent's own logs ON THE TARGET MACHINES over SSH/WinRM.

Read-only. For each selected target it logs in and prints the agent's real
state + logs from the box itself (not the orchestrator's collected copies):
  - service state + start type (running? auto-start?)
  - live process presence
  - the agent's own log files (Tanium / CrowdStrike known locations) — newest
    file tailed
  - Linux: journalctl for the unit

So you can see "was the Tanium install OK / is the service running / what does
its log say" without RDP/SSH-ing to each box by hand.

Target selection (first given wins): --run-id N (the run's targets) |
--hosts 0008,0019 | --servers 9,11 | (default) all target-role servers.

    python setup/collect_target_agent_logs.py --run-id 46
    python setup/collect_target_agent_logs.py --hosts 0006,0007,0008 --agent tanium
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import List

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))

from sqlalchemy import create_engine                                   # noqa: E402
from sqlalchemy.orm import Session                                     # noqa: E402

from orchestrator.config.credentials import CredentialsStore           # noqa: E402
from orchestrator.config.settings import load_config                   # noqa: E402
from orchestrator.infra.remote_executor import create_executor         # noqa: E402
from orchestrator.models.enums import ServerRole                       # noqa: E402
from orchestrator.models.orm import (                                  # noqa: E402
    ServerORM, AgentORM, BaselineTestRunTargetORM,
)

# Per-agent known service names + log locations. Keyed by name substring.
AGENT_LOGS = {
    "tanium": {
        "win_svc": "Tanium",
        "win_proc": "Tanium",
        "win_logs": [r"C:\Program Files (x86)\Tanium\Tanium Client\*.txt",
                     r"C:\Program Files (x86)\Tanium\Tanium Client\Logs\*",
                     r"C:\Program Files\Tanium\Tanium Client\*.txt"],
        "lin_unit": "taniumclient",
        "lin_proc": "TaniumClient",
        "lin_logs": ["/opt/Tanium/TaniumClient/*.txt",
                     "/opt/Tanium/TaniumClient/Logs/*"],
    },
    "falcon": {
        "win_svc": "CSFalcon|csagent",
        "win_proc": "CSFalcon|falcon",
        "win_logs": [r"C:\Windows\Temp\*Falcon*",
                     r"C:\ProgramData\CrowdStrike\*"],
        "lin_unit": "falcon-sensor",
        "lin_proc": "falcon",
        "lin_logs": ["/var/log/falconctl.log", "/var/log/crowdstrike/*"],
    },
}


def _cfg_for(agent_name: str):
    n = (agent_name or "").lower()
    for key, cfg in AGENT_LOGS.items():
        if key in n:
            return cfg
    # generic fallback: use the name's first word as service/process match
    w = (agent_name or "agent").split()[0]
    return {"win_svc": w, "win_proc": w, "win_logs": [],
            "lin_unit": w.lower(), "lin_proc": w, "lin_logs": []}


def _section(t):
    print("\n" + "=" * 78 + f"\n{t}\n" + "=" * 78)


def _run(ex, cmd, timeout=45):
    try:
        r = ex.execute(cmd, timeout_sec=timeout)
        return (r.stdout or "").rstrip(), (r.stderr or "").rstrip(), r.exit_code
    except Exception as e:
        return "", f"<exec error: {e}>", -1


def _emit(label, out, err=""):
    print(f"\n  -- {label} --")
    for ln in (out or "(no output)").splitlines():
        print(f"    {ln}")
    if err:
        for ln in err.splitlines():
            print(f"    [stderr] {ln}")


def collect_windows(ex, cfg):
    svc, proc = cfg["win_svc"], cfg["win_proc"]
    out, err, _ = _run(ex,
        'powershell -Command "Get-CimInstance Win32_Service | Where-Object '
        f"{{ $_.Name -match '{svc}' -or $_.DisplayName -match '{svc}' }} | "
        'Select-Object Name,State,StartMode,PathName | Format-List | Out-String"')
    _emit("service state + start type", out, err)
    out, _, _ = _run(ex,
        f'powershell -Command "Get-Process | Where-Object {{ $_.Name -match \'{proc}\' }} | '
        'Select-Object Id,Name,StartTime | Format-Table -Auto | Out-String"')
    _emit("live processes", out)
    for g in cfg["win_logs"]:
        out, _, _ = _run(ex,
            f'powershell -Command "Get-ChildItem \'{g}\' -Recurse -ErrorAction SilentlyContinue | '
            'Sort-Object LastWriteTime -Desc | Select-Object -First 5 FullName,Length,LastWriteTime | '
            'Format-Table -Auto | Out-String"')
        if out and out.strip():
            _emit(f"log files matching {g}", out)
            newest, _, _ = _run(ex,
                f'powershell -Command "$f=Get-ChildItem \'{g}\' -Recurse -ErrorAction SilentlyContinue | '
                'Sort-Object LastWriteTime -Desc | Select-Object -First 1 -Expand FullName; '
                'if ($f) { Get-Content -Tail 80 $f }"')
            if newest and newest.strip():
                _emit("newest log tail (80)", newest)


def collect_linux(ex, cfg):
    unit, proc = cfg["lin_unit"], cfg["lin_proc"]
    out, _, _ = _run(ex, f"systemctl status {unit} --no-pager 2>&1 | head -20 || true")
    _emit(f"systemctl status {unit}", out)
    out, _, _ = _run(ex, f"systemctl is-enabled {unit} 2>&1; systemctl is-active {unit} 2>&1")
    _emit("is-enabled / is-active", out)
    out, _, _ = _run(ex, f"pgrep -af '[{proc[0]}]{proc[1:]}' || echo none")
    _emit("live processes", out)
    for g in cfg["lin_logs"]:
        out, _, _ = _run(ex, f"ls -lt {g} 2>/dev/null | head -6 || true")
        if out and out.strip():
            _emit(f"log files matching {g}", out)
            out, _, _ = _run(ex, f"tail -80 $(ls -t {g} 2>/dev/null | head -1) 2>/dev/null")
            _emit("newest log tail (80)", out)
    out, _, _ = _run(ex, f"journalctl -u {unit} --no-pager 2>/dev/null | tail -60 || echo '(journalctl unavailable)'")
    _emit(f"journalctl -u {unit} (last 60)", out)


def _parse_ids(raw):
    return [int(t) for t in (raw or "").replace(" ", "").split(",") if t]


def select_targets(session, args) -> List[ServerORM]:
    if args.run_id is not None:
        rows = (session.query(BaselineTestRunTargetORM)
                .filter(BaselineTestRunTargetORM.baseline_test_run_id == args.run_id).all())
        out = []
        for r in rows:
            s = session.get(ServerORM, r.target_id)
            if s:
                out.append(s)
        return out
    if args.servers:
        ids = set(_parse_ids(args.servers))
        return session.query(ServerORM).filter(ServerORM.id.in_(ids)).all()
    if args.hosts:
        subs = [h.strip().lower() for h in args.hosts.split(",") if h.strip()]
        return [s for s in session.query(ServerORM).order_by(ServerORM.hostname).all()
                if any(sub in (s.hostname or "").lower() or sub in (s.ip_address or "")
                       for sub in subs)]
    return (session.query(ServerORM).filter(ServerORM.role == ServerRole.target)
            .order_by(ServerORM.hostname).all())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    ap.add_argument("--db-url", default=None)
    ap.add_argument("--credentials", default=None)
    ap.add_argument("--agent", default="tanium", help="agent name substring (default: tanium)")
    ap.add_argument("--run-id", type=int, default=None)
    ap.add_argument("--hosts", default=None)
    ap.add_argument("--servers", default=None)
    a = ap.parse_args()

    cfg = load_config(a.config)
    db_url = a.db_url or cfg.database.url
    cred_path = a.credentials or str(REPO / "orchestrator" / "config" / "credentials.json")
    creds = CredentialsStore(cred_path)
    agent_cfg = _cfg_for(a.agent)
    print(f"# agent~'{a.agent}'  db={db_url}")

    with Session(create_engine(db_url)) as session:
        # nicer header: show which agent name we resolved to, if present
        ag = next((x for x in session.query(AgentORM).all()
                   if a.agent.lower() in (x.name or "").lower()), None)
        if ag:
            print(f"# resolved agent: {ag.name} (id={ag.id})")
        targets = select_targets(session, a)
        if not targets:
            print("No targets selected.")
            return 1
        for srv in targets:
            osf = srv.os_family.value if srv.os_family else "linux"
            _section(f"{srv.hostname} (id={srv.id}, {srv.ip_address}, {osf})  agent~'{a.agent}'")
            cred = creds.get_server_credential(srv.id, osf)
            if cred is None:
                print("  [FAIL] no credentials resolved.")
                continue
            ex = create_executor(os_family=osf, host=srv.ip_address,
                                 username=cred.username, password=cred.password)
            try:
                out, _, _ = _run(ex, "hostname", timeout=15)
                if not out.strip():
                    print("  [FAIL] could not connect / authenticate.")
                    continue
                if osf == "windows":
                    collect_windows(ex, agent_cfg)
                else:
                    collect_linux(ex, agent_cfg)
            finally:
                try:
                    ex.close()
                except Exception:
                    pass
    print("\nDone.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
