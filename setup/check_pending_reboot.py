#!/usr/bin/env python3
"""Standalone pending-reboot / boot-stability probe.

Read-only. Does NOT revert snapshots, install agents, or touch the DB. Use it
when a run thrashes with 'connectivity lost mid-call' / 'Connection refused'
shortly after a clean connect -- the classic signature of a snapshot that
reboots itself on boot (pending Windows Update, pending computer-rename /
domain-join, or a pending kernel update on Linux).

It runs the SAME probe the orchestrator now runs after every revert
(orchestrator.core.reboot_state), against the target's CURRENT live state, and
reports which signals are present:

  - BLOCKING (high-confidence -- these auto-reboot the box, and the orchestrator
    fails the run on them):
      Windows: WindowsUpdate-RebootRequired, PendingComputerRename,
               PendingDomainJoin
      Linux:   reboot-required-file, needs-restarting
  - INFO (noisy -- logged, never blocks):
      Windows: CBS-RebootPending, PendingFileRenameOperations

NOTE: this probes the box AS IT IS RIGHT NOW. To judge a *snapshot*, revert to
it first (or use the dashboard Sanity Check button, which reverts then runs this
same check). After fixing a dirty snapshot, re-snapshot with
setup/replace_snapshot_inplace.py.

Run from the repo root (agent_perf_testing/):

    python setup/check_pending_reboot.py
    python setup/check_pending_reboot.py --server 11
    python setup/check_pending_reboot.py --servers 11,12
"""
from __future__ import annotations

import argparse
import sys
import traceback
from pathlib import Path
from typing import List

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))

from sqlalchemy import create_engine                                  # noqa: E402
from sqlalchemy.orm import Session                                    # noqa: E402

from orchestrator.config.credentials import CredentialsStore          # noqa: E402
from orchestrator.config.settings import load_config                  # noqa: E402
from orchestrator.core.reboot_state import probe_pending_reboot       # noqa: E402
from orchestrator.infra.remote_executor import create_executor        # noqa: E402
from orchestrator.models.enums import ServerRole                      # noqa: E402
from orchestrator.models.orm import ServerORM                         # noqa: E402


def _section(title: str) -> None:
    bar = "=" * 78
    print(f"\n{bar}\n{title}\n{bar}")


def _check(label: str, status: str, detail: str = "") -> None:
    tag = {"ok": "[ OK ]", "fail": "[FAIL]", "warn": "[WARN]",
           "info": "[INFO]"}.get(status, "[ ?? ]")
    print(f"  {tag}  {label}")
    if detail:
        for line in str(detail).rstrip().splitlines():
            print(f"          {line}")


def _parse_ids(raw: str) -> List[int]:
    return [int(t) for t in (raw or "").replace(" ", "").split(",") if t]


def probe_server(server: ServerORM, credentials: CredentialsStore) -> None:
    os_family = server.os_family.value if server.os_family else "linux"
    _section(f"Server {server.id}: {server.hostname}  "
             f"({server.ip_address}, os_family={os_family})")

    cred = credentials.get_server_credential(server.id, os_family)
    if cred is None:
        _check("No credentials matched for this server", "fail",
               "Fix credentials.json then re-run.")
        return

    executor = create_executor(
        os_family=os_family, host=server.ip_address,
        username=cred.username, password=cred.password,
    )
    try:
        reachable, blocking, info = probe_pending_reboot(executor, os_family)
    finally:
        try:
            executor.close()
        except Exception:
            pass

    if not reachable:
        _check("probe could not run -- target unreachable right now", "warn",
               "Box may be mid-reboot or down. Re-run once it's up; in a real "
               "run the orchestrator waits for stable transport before probing.")
        return

    if info:
        _check(f"non-blocking signals (logged, do NOT fail a run): "
               f"{', '.join(info)}", "info")
    if blocking:
        _check(f"PENDING REBOOT -- blocking signal(s): {', '.join(blocking)}",
               "fail",
               "This box reboots itself on boot. As a snapshot it will thrash "
               "every run. Re-prep until it boots clean, then re-snapshot "
               "(replace_snapshot_inplace.py).")
    else:
        _check("boot-stable -- no high-confidence pending-reboot signals", "ok")


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--config",
                   default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    p.add_argument("--db-url", default=None)
    p.add_argument("--credentials", default=None,
                   help="path to credentials.json "
                        "(default: REPO/orchestrator/config/credentials.json)")
    p.add_argument("--server", type=int, default=None,
                   help="probe a single server by id")
    p.add_argument("--servers", default=None,
                   help="comma-separated server ids")
    args = p.parse_args()

    cfg = load_config(args.config)
    db_url = args.db_url or cfg.database.url
    cred_path = args.credentials or str(REPO / "orchestrator" / "config" / "credentials.json")
    print(f"# config:       {Path(args.config).resolve()}")
    print(f"# db url:       {db_url}")
    print(f"# credentials:  {Path(cred_path).resolve()}")
    credentials = CredentialsStore(cred_path)

    engine = create_engine(db_url)
    with Session(engine) as session:
        all_targets = (session.query(ServerORM)
                       .filter(ServerORM.role == ServerRole.target)
                       .order_by(ServerORM.hostname).all())
        if not all_targets:
            print("No target-role servers found in DB.")
            return 1

        if args.server is not None:
            picked = [s for s in all_targets if s.id == args.server]
        elif args.servers:
            ids = set(_parse_ids(args.servers))
            picked = [s for s in all_targets if s.id in ids]
        else:
            print("\nTarget servers:")
            for s in all_targets:
                print(f"  {s.id:4d}. {s.hostname:30s}  ({s.ip_address}, "
                      f"{s.os_family.value if s.os_family else '?'})")
            raw = input("\nPick server id(s) (e.g. 11,12 or 'all'): ").strip().lower()
            if raw in ("", "all"):
                picked = list(all_targets)
            else:
                ids = set(_parse_ids(raw))
                picked = [s for s in all_targets if s.id in ids]

        if not picked:
            print("No servers matched. Exiting.")
            return 1

        for server in picked:
            try:
                probe_server(server, credentials)
            except Exception:
                _section(f"UNEXPECTED ERROR probing {server.hostname}")
                print(traceback.format_exc())

    print("\nDone.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
