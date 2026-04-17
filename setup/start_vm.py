#!/usr/bin/env python3
"""Start (power on) a VMware VM by hostname.

Uses the same credentials.json + CredentialsStore pattern as the rest of
the setup scripts.

Usage:
    python start_vm.py --hostname srv-rocky1
    python start_vm.py --hostname srv-rocky1,srv-rocky2
"""

import argparse
import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
ORCH_SRC = os.path.join(REPO_ROOT, "orchestrator", "src")
if ORCH_SRC not in sys.path:
    sys.path.insert(0, ORCH_SRC)


def main():
    parser = argparse.ArgumentParser(description="Power on VMware VM(s) by hostname")
    parser.add_argument("--hostname", required=True,
                        help="Comma-separated hostnames to power on")
    args = parser.parse_args()

    from orchestrator.models.database import SessionLocal, init_db
    from orchestrator.models.orm import ServerORM, LabORM
    from orchestrator.config.settings import load_config
    from orchestrator.config.credentials import CredentialsStore
    from orchestrator.infra.hypervisor import create_hypervisor_provider

    config_path = os.path.join(REPO_ROOT, "orchestrator", "config", "orchestrator.yaml")
    config = load_config(config_path)
    init_db(config.database.url)

    cred_path = os.path.join(REPO_ROOT, "orchestrator", "config", "credentials.json")
    credentials = CredentialsStore(cred_path)
    session = SessionLocal()

    hostnames = {h.strip().lower() for h in args.hostname.split(",")}
    servers = [s for s in session.query(ServerORM).all()
               if s.hostname.lower() in hostnames]
    if not servers:
        print(f"No servers matching: {args.hostname}")
        sys.exit(1)

    missing = hostnames - {s.hostname.lower() for s in servers}
    if missing:
        print(f"[WARN] Not found: {', '.join(missing)}")

    lab = session.get(LabORM, servers[0].lab_id)
    hyp_cred = credentials.get_hypervisor_credential(lab.hypervisor_type.value)
    provider = create_hypervisor_provider(
        hypervisor_type=lab.hypervisor_type.value,
        url=lab.hypervisor_manager_url,
        port=lab.hypervisor_manager_port,
        credential=hyp_cred,
    )

    print(f"Lab: {lab.name} ({lab.hypervisor_type.value})")
    rc = 0
    for s in servers:
        try:
            print(f"Powering on {s.hostname} ({s.ip_address})...")
            provider.power_on(s.server_infra_ref)
            print(f"  [OK] {s.hostname}")
        except Exception as e:
            print(f"  [ERROR] {s.hostname}: {e}")
            rc = 1
    sys.exit(rc)


if __name__ == "__main__":
    main()
