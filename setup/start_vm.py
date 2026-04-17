#!/usr/bin/env python3
"""Start (power on) a VMware VM by hostname.

Uses the same credentials.json + CredentialsStore pattern as the rest of
the setup scripts.

Usage:
    python start_vm.py --hostname srv-rocky1
    python start_vm.py --hostname srv-rocky1,srv-rocky2
    python start_vm.py --hostname srv-rocky1 --dry-run
"""

import argparse
import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
ORCH_SRC = os.path.join(REPO_ROOT, "orchestrator", "src")
if ORCH_SRC not in sys.path:
    sys.path.insert(0, ORCH_SRC)


def _find_matches(provider, wanted_lower):
    """Yield (vm, field_name, tier) for every VM in the provider whose
    vm.name, vm.config.name, or vm.guest.hostName matches wanted_lower.

    tier: "exact" | "short-name" | "substring"
    field_name: "name" | "config.name" | "guest.hostName"
    """
    from pyVmomi import vim
    content = provider._content
    container = content.viewManager.CreateContainerView(
        content.rootFolder, [vim.VirtualMachine], True
    )
    w = wanted_lower
    w_short = w.split(".", 1)[0]
    try:
        for vm in container.view:
            candidates = [("name", vm.name or "")]
            if vm.config and vm.config.name:
                candidates.append(("config.name", vm.config.name))
            if vm.guest and vm.guest.hostName:
                candidates.append(("guest.hostName", vm.guest.hostName))
            for field, val in candidates:
                v_lower = val.lower()
                if not v_lower:
                    continue
                v_short = v_lower.split(".", 1)[0]
                if v_lower == w:
                    yield vm, field, "exact"
                    break
                if v_short == w or v_short == w_short:
                    yield vm, field, "short-name"
                    break
                if w in v_lower or (w_short and w_short in v_short):
                    yield vm, field, "substring"
                    break
    finally:
        container.Destroy()


def main():
    parser = argparse.ArgumentParser(description="Power on VMware VM(s) by hostname")
    parser.add_argument("--hostname", default=None,
                        help="Comma-separated hostnames to power on "
                             "(not required when --list-all is used)")
    parser.add_argument("--dry-run", action="store_true",
                        help="List VMs that fuzzy-match across vSphere labs and exit "
                             "without powering on (exact, short/FQDN, and substring).")
    parser.add_argument("--list-all", action="store_true",
                        help="List every VM visible in each vSphere lab (with power "
                             "state) and exit. Ignores --hostname matching. Useful to "
                             "check service-account visibility and naming conventions.")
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

    if not args.hostname and not args.list_all:
        parser.error("--hostname is required unless --list-all is used")
    requested = [h.strip() for h in (args.hostname or "").split(",") if h.strip()]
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

    # --list-all: dump every VM visible in each vSphere lab and exit
    if args.list_all:
        from pyVmomi import vim
        vsphere_labs = [l for l in session.query(LabORM).all()
                        if l.hypervisor_type.value == "vsphere"]
        for lab in vsphere_labs:
            print(f"\n=== Lab: {lab.name} ({lab.hypervisor_manager_url}) ===")
            try:
                provider = get_provider(lab)
            except Exception as e:
                print(f"  [WARN] Could not connect: {e}")
                continue
            content = provider._content
            container = content.viewManager.CreateContainerView(
                content.rootFolder, [vim.VirtualMachine], True
            )
            try:
                vms = sorted(container.view, key=lambda v: v.name.lower())
                print(f"  {len(vms)} VM(s) visible to service account:")
                print(f"  {'power':<14} {'inventory name':<40} "
                      f"{'config.name':<30} guest.hostName")
                for vm in vms:
                    cfg_name = vm.config.name if vm.config else ""
                    guest_host = (vm.guest.hostName or "") if vm.guest else ""
                    print(f"    {str(vm.runtime.powerState):<12} "
                          f"{vm.name:<40} {cfg_name:<30} {guest_host}")
            finally:
                container.Destroy()
        sys.exit(0)

    # Dry-run mode: fuzzy-match across all vSphere VMs, print, exit
    if args.dry_run:
        wanted = [h.lower() for h in requested]
        any_match = False
        vsphere_labs = [l for l in session.query(LabORM).all()
                        if l.hypervisor_type.value == "vsphere"]
        for lab in vsphere_labs:
            try:
                provider = get_provider(lab)
            except Exception as e:
                print(f"[WARN] Could not connect to lab={lab.name}: {e}")
                continue
            for w in wanted:
                for vm, field, tier in _find_matches(provider, w):
                    print(f"  [MATCH/{field}/{tier}] input='{w}'  "
                          f"vm.name='{vm.name}'  lab={lab.name}  "
                          f"power={vm.runtime.powerState}")
                    any_match = True
        if not any_match:
            print("No matching VMs found across vSphere labs.")
            sys.exit(1)
        sys.exit(0)

    # Power on DB-matched servers
    for name, ref, lab in matched:
        try:
            print(f"Powering on {name} [lab={lab.name}]...")
            get_provider(lab).power_on(ref)
            print(f"  [OK] {name}")
        except Exception as e:
            print(f"  [ERROR] {name}: {e}")
            rc = 1

    # Fallback: search vm.name / config.name / guest.hostName across vSphere labs.
    # Only act on EXACT or SHORT-NAME matches (never substring — too risky for
    # a power operation). If multiple VMs match, refuse and tell the user to
    # disambiguate with --dry-run.
    if unmatched:
        vsphere_labs = [l for l in session.query(LabORM).all()
                        if l.hypervisor_type.value == "vsphere"]
        for h in unmatched:
            print(f"Hostname '{h}' not in DB — searching vSphere labs "
                  f"(name / config.name / guest.hostName)...")
            hits = []  # list of (lab, vm, field, tier)
            for lab in vsphere_labs:
                try:
                    provider = get_provider(lab)
                except Exception as e:
                    print(f"  [WARN] Could not connect to lab={lab.name}: {e}")
                    continue
                for vm, field, tier in _find_matches(provider, h.lower()):
                    if tier in ("exact", "short-name"):
                        hits.append((lab, vm, field, tier))
            if not hits:
                print(f"  [ERROR] {h}: no VM found "
                      f"(try --dry-run to see substring matches)")
                rc = 1
                continue
            if len(hits) > 1:
                print(f"  [ERROR] {h}: multiple VMs match — refusing to power on:")
                for lab, vm, field, tier in hits:
                    print(f"      lab={lab.name}  vm.name='{vm.name}'  "
                          f"matched-via={field}  tier={tier}")
                rc = 1
                continue
            lab, vm, field, tier = hits[0]
            try:
                print(f"  Powering on vm.name='{vm.name}' "
                      f"[lab={lab.name}, matched-via={field}/{tier}]")
                get_provider(lab).power_on({"vm_name": vm.name})
                print(f"  [OK] {h} -> {vm.name}")
            except Exception as e:
                print(f"  [ERROR] {h}: {e}")
                rc = 1

    sys.exit(rc)


if __name__ == "__main__":
    main()
