#!/usr/bin/env python3
"""Run setup/diagnose_emulator_hang.ps1 on Windows targets FROM THE (LINUX)
ORCHESTRATOR, over the same pywinrm/NTLM path the orchestrator itself uses.

READ-ONLY on the targets: the .ps1 never kills java, restarts services or
changes the firewall. It only uploads the .ps1 to C:\\Windows\\Temp, runs it,
and downloads the result zip. Does NOT touch the DB (read only) or revert VMs.

Use when a baseline run fails with httpx.ReadTimeout on stop_test /
destroy_pool and `curl http://<target>:8080/health` times out. Run it BEFORE
the next test - the next run reverts the VM and erases the evidence.

Per target it:
  1. probes http://<ip>:<port>/health from the orchestrator (10s)
  2. opens WinRM (creds from orchestrator/config/credentials.json, same lookup
     as the orchestrator: by_server_id -> by_os_type)
  3. uploads diagnose_emulator_hang.ps1 -> C:\\Windows\\Temp\\
  4. runs it (up to --timeout seconds), saves its console report locally
  5. downloads the result zip (skipped if bigger than --max-zip-mb)

Run from the repo root (agent_perf_testing/), inside py311env:

    python setup/run_emulator_hang_diag.py --run-id 107
    python setup/run_emulator_hang_diag.py --host 10.200.157.166,10.200.157.178
    python setup/run_emulator_hang_diag.py --servers 9,11 --no-thread-dump
    python setup/run_emulator_hang_diag.py --run-id 107 --dry-run

Output: ./emulator_hang_diag/<timestamp>/<hostname>/{report.txt, *.zip}
"""
from __future__ import annotations

import argparse
import logging
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import List

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))

from sqlalchemy import create_engine                                  # noqa: E402
from sqlalchemy.orm import Session                                    # noqa: E402

from orchestrator.config.credentials import CredentialsStore          # noqa: E402
from orchestrator.config.settings import load_config                  # noqa: E402
from orchestrator.models.orm import (                                 # noqa: E402
    BaselineTestRunTargetORM, ServerORM,
)

PS1_LOCAL = Path(__file__).resolve().parent / "diagnose_emulator_hang.ps1"
PS1_REMOTE = r"C:\Windows\Temp\diagnose_emulator_hang.ps1"


def _ids(raw: str) -> List[int]:
    return [int(x) for x in raw.replace(" ", "").split(",") if x]


def resolve_servers(session: Session, args) -> List[ServerORM]:
    q = session.query(ServerORM)
    if args.run_id is not None:
        target_ids = [t.target_id for t in session.query(BaselineTestRunTargetORM)
                      .filter(BaselineTestRunTargetORM.baseline_test_run_id == args.run_id).all()]
        if not target_ids:
            print(f"No targets found for baseline run {args.run_id}")
            return []
        return q.filter(ServerORM.id.in_(target_ids)).order_by(ServerORM.hostname).all()
    if args.servers:
        return q.filter(ServerORM.id.in_(_ids(args.servers))).order_by(ServerORM.hostname).all()
    if args.host:
        hosts = [h.strip() for h in args.host.split(",") if h.strip()]
        found = q.filter((ServerORM.ip_address.in_(hosts)) | (ServerORM.hostname.in_(hosts))).all()
        missing = set(hosts) - {s.ip_address for s in found} - {s.hostname for s in found}
        for m in sorted(missing):
            print(f"WARNING: {m} not found in servers table (no credential lookup possible) - skipped")
        return found
    print("Give one of --run-id, --servers or --host")
    return []


def probe_health(ip: str, port: int) -> str:
    import httpx
    t0 = time.time()
    try:
        r = httpx.get(f"http://{ip}:{port}/health", timeout=10)
        return f"HTTP {r.status_code} in {time.time() - t0:.1f}s: {r.text[:200]}"
    except Exception as e:  # report, never fail
        return f"FAILED after {time.time() - t0:.1f}s: {type(e).__name__}: {e}"


def run_one(server: ServerORM, credentials: CredentialsStore, args, out_root: Path) -> bool:
    from orchestrator.infra.remote_executor import WinRMExecutor

    host_dir = out_root / server.hostname
    host_dir.mkdir(parents=True, exist_ok=True)
    os_family = server.os_family.value if server.os_family else "linux"
    print(f"\n######## {server.hostname} (id={server.id}, {server.ip_address}, {os_family}) ########")

    health = probe_health(server.ip_address, args.port)
    print(f"  orchestrator -> emulator /health: {health}")
    (host_dir / "remote_health_from_orchestrator.txt").write_text(health + "\n", encoding="utf-8")

    if os_family != "windows":
        print("  SKIP: not a Windows target (this diagnostic is Windows-only)")
        return False
    cred = credentials.get_server_credential(server.id, os_family)
    if cred is None:
        print("  FAIL: no credential in credentials.json for this server")
        return False
    print(f"  credential user: {cred.username}")
    if args.dry_run:
        print("  dry-run: not connecting")
        return True

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    remote_out = rf"C:\Windows\Temp\emulator_hang_{server.hostname}_{stamp}"
    ex = WinRMExecutor(server.ip_address, cred.username, cred.password)
    try:
        print(f"  uploading {PS1_LOCAL.name} -> {PS1_REMOTE}")
        ex.upload(str(PS1_LOCAL), PS1_REMOTE)

        cmd = (f'powershell -NoProfile -ExecutionPolicy Bypass -File "{PS1_REMOTE}" '
               f'-Port {args.port} -OutDir "{remote_out}"')
        if args.no_thread_dump:
            cmd += " -NoThreadDump"
        print(f"  running diagnostic (can take ~2-3 min on a hung box, limit {args.timeout}s)...")
        t0 = time.time()
        res = ex.execute(cmd, timeout_sec=args.timeout)
        print(f"  finished in {time.time() - t0:.0f}s, exit={res.exit_code}")

        report = res.stdout + (("\n---- STDERR ----\n" + res.stderr) if res.stderr.strip() else "")
        (host_dir / "report.txt").write_text(report, encoding="utf-8")

        # show the verdict block on the console
        lines = res.stdout.splitlines()
        idx = next((i for i, ln in enumerate(lines) if "VERDICT" in ln), None)
        if idx is not None:
            print("\n".join("  " + ln for ln in lines[idx:] if ln.strip()))
        else:
            print("  (no VERDICT block in output - see report.txt)")

        zip_remote = remote_out + ".zip"
        sz = ex.execute(
            f'powershell -NoProfile -Command "if (Test-Path \'{zip_remote}\') '
            f'{{ (Get-Item \'{zip_remote}\').Length }} else {{ -1 }}"', timeout_sec=60)
        try:
            zip_bytes = int(sz.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            zip_bytes = -1
        if zip_bytes < 0:
            print(f"  zip not found on target ({zip_remote}) - report.txt saved only")
        elif zip_bytes > args.max_zip_mb * 1024 * 1024:
            print(f"  zip is {zip_bytes / 1048576:.1f} MB > --max-zip-mb {args.max_zip_mb}; "
                  f"left on target: {zip_remote}")
        else:
            local_zip = host_dir / Path(zip_remote.replace("\\", "/")).name
            ex.download(zip_remote, str(local_zip))
            print(f"  downloaded {local_zip} ({zip_bytes / 1024:.0f} KB)")
        print(f"  local results: {host_dir}")
        return True
    except Exception as e:
        print(f"  FAIL: {type(e).__name__}: {e}")
        (host_dir / "error.txt").write_text(f"{type(e).__name__}: {e}\n", encoding="utf-8")
        return False
    finally:
        ex.close()


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--run-id", type=int, help="baseline test run id -> all its targets")
    p.add_argument("--servers", help="comma-separated server ids")
    p.add_argument("--host", help="comma-separated IPs or hostnames (must exist in servers table)")
    p.add_argument("--port", type=int, default=8080, help="emulator port (default 8080)")
    p.add_argument("--timeout", type=int, default=600, help="per-target run limit, seconds")
    p.add_argument("--max-zip-mb", type=int, default=50)
    p.add_argument("--no-thread-dump", action="store_true")
    p.add_argument("--dry-run", action="store_true",
                   help="resolve targets + credentials and probe /health only")
    p.add_argument("--out", default="emulator_hang_diag", help="local output root")
    p.add_argument("--config", default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    p.add_argument("--db-url", default=None)
    p.add_argument("--credentials",
                   default=str(REPO / "orchestrator" / "config" / "credentials.json"))
    args = p.parse_args()

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    if not PS1_LOCAL.exists():
        print(f"Missing {PS1_LOCAL}")
        return 2

    cfg = load_config(args.config)
    db_url = args.db_url or cfg.database.url
    credentials = CredentialsStore(args.credentials)
    engine = create_engine(db_url)
    with Session(engine) as session:
        servers = resolve_servers(session, args)
        if not servers:
            return 1
        out_root = Path(args.out) / datetime.now().strftime("%Y%m%d_%H%M%S")
        ok = 0
        for s in servers:
            ok += run_one(s, credentials, args, out_root)
    print(f"\nDone: {ok}/{len(servers)} target(s) collected. Results under {out_root.resolve()}")
    return 0 if ok == len(servers) else 1


if __name__ == "__main__":
    sys.exit(main())
