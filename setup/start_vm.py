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

    requested = [h.strip() for h in args.hostname.split(",") if h.strip()]
    all_servers = session.query(ServerORM).all()
    by_host = {s.hostname.lower(): s for s in all_servers}

    matched = []    # list of (name, server_ref, lab)
    unmatched = []  # list of hostname strings for fallback lookup
    for h in requested:
        s = by_host.get(h.lower())
        if s:
            matched.append((s.hostname, s.server_infra_ref, session.get(LabORM, s.lab_id)))
        else:
            unmatched.append(h)

    # Build a provider cache keyed by lab.id (avoid reconnecting per VM)
    provider_cache = {}
    def get_provider(lab):
        if lab.id in provider_cache:
            return provider_cache[lab.id]
        hyp_cred = credentials.get_hypervisor_credential(lab.hypervisor_type.value)
        p = create_hypervisor_provider(
            hypervisor_type=lab.hypervisor_type.value,
            url=lab.hypervisor_manager_url,
            port=lab.hypervisor_manager_port,
            credential=hyp_cred,
        )
        provider_cache[lab.id] = p
        return p

    rc = 0

    # Power on DB-matched servers
    for name, ref, lab in matched:
        try:
            print(f"Powering on {name} [lab={lab.name}]...")
            get_provider(lab).power_on(ref)
            print(f"  [OK] {name}")
        except Exception as e:
            print(f"  [ERROR] {name}: {e}")
            rc = 1

    # Fallback: look up by vm_name across vSphere labs
    if unmatched:
        vsphere_labs = [l for l in session.query(LabORM).all()
                        if l.hypervisor_type.value == "vsphere"]
        for h in unmatched:
            print(f"Hostname '{h}' not in DB — searching vSphere labs by VM name...")
            found = False
            for lab in vsphere_labs:
                try:
                    provider = get_provider(lab)
                    provider.power_on({"vm_name": h})
                    print(f"  [OK] {h} (found in lab={lab.name})")
                    found = True
                    break
                except ValueError:
                    continue  # not in this lab, try next
                except Exception as e:
                    print(f"  [ERROR] {h} in lab={lab.name}: {e}")
                    found = True  # don't keep trying if provider errored
                    rc = 1
                    break
            if not found:
                print(f"  [ERROR] {h}: not found in any vSphere lab")
                rc = 1

    sys.exit(rc)


if __name__ == "__main__":
    main()
