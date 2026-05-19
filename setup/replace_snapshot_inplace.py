#!/usr/bin/env python3
"""Replace a server's existing snapshot IN-PLACE with one captured from current live state.

Use case
--------
Operator has manually prepared a Windows / Linux target on the LIVE VM
(e.g. added a local '.\\labadmin' admin, disabled the AD machine-account
password rotation, applied a registry change, etc.). The existing root
snapshot in the DB / hypervisor is now stale -- reverting to it would
wipe the manual prep.

This script:
  1. Runs the SAME verification + cleanup that the Admin UI "Prepare &
     Snapshot" button runs (steps 2-10 of admin.py:_prepare_snapshot_bg):
       - WinRM/SSH connectivity verify (REQUIRED)
       - OS detect
       - Fix passwordless sudo (Linux)
       - Open firewall (port 8080)
       - Install Java 17 prerequisites
       - Setup /data disk (Linux)
       - Ensure WinRM autostart (Windows)
       - Cleanup processes + emulator/jmeter dirs
       - No-configured-agents-running check (REQUIRED -- with auto-uninstall
         + re-check, refuses to snapshot if anything is still detected)
  2. Then replaces the EXISTING SnapshotORM row IN-PLACE -- same DB PK
     (.id), only provider_snapshot_id / provider_ref / name / snapshot_tree
     / created_at change. server.root_snapshot_id is NOT touched.
     SnapshotBaselineORM / SnapshotGroupORM / SnapshotProfileDataORM rows
     are NOT touched. Every existing baseline test, child test, group,
     subgroup that referenced this snapshot keeps working transparently
     -- the FK resolves to the same row, which now points at a freshly
     captured hypervisor snapshot.

What this script DOES NOT do
----------------------------
- Does NOT revert to the existing snapshot first (would wipe manual prep).
- Does NOT delete any other snapshots, DB rows, test runs, or groups.
- Does NOT create new SnapshotORM / SnapshotBaselineORM / SnapshotGroupORM
  rows -- everything stays referenced by the same PKs.
- Does NOT touch server.root_snapshot_id / server.clean_snapshot_id.

Requires
--------
- server.root_snapshot_id must already be set. If not, run "Prepare &
  Snapshot" first to create the initial baseline.

Usage
-----
  python setup/replace_snapshot_inplace.py
  python setup/replace_snapshot_inplace.py --server 7
  python setup/replace_snapshot_inplace.py --server 7 --yes   # skip confirm
"""
from __future__ import annotations

import argparse
import sys
import traceback
from datetime import datetime
from pathlib import Path
from typing import List, Optional

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))

from sqlalchemy import create_engine                                  # noqa: E402
from sqlalchemy.orm import Session                                    # noqa: E402

from orchestrator.config.credentials import CredentialsStore          # noqa: E402
from orchestrator.config.settings import load_config                  # noqa: E402
from orchestrator.infra.hypervisor import create_hypervisor_provider  # noqa: E402
from orchestrator.infra.remote_executor import create_executor        # noqa: E402
from orchestrator.core.baseline_execution import (                    # noqa: E402
    post_revert_wait_for_ssh,
)
from orchestrator.models.orm import (                                 # noqa: E402
    LabORM,
    ServerORM,
    SnapshotORM,
)

# Re-use the EXACT same inline helpers the UI "Prepare & Snapshot" button
# uses (admin.py:_prepare_snapshot_bg). Importing them here keeps the
# verification logic in lock-step -- no parallel implementations to drift.
from orchestrator.api.admin import (                                  # noqa: E402
    _check_no_agents_running_inline,
    _cleanup_server_inline,
    _ensure_winrm_autostart_inline,
    _fix_sudo_inline,
    _install_prereqs_inline,
    _open_firewall_inline,
    _setup_data_disk_inline,
)


# ---------------------------------------------------------------------------
# Pretty printing
# ---------------------------------------------------------------------------
def _section(title: str) -> None:
    bar = "=" * 78
    print(f"\n{bar}\n{title}\n{bar}")


def _step(n: int, total: int, msg: str) -> None:
    print(f"  [{n:>2}/{total}] {msg}")


def _info(msg: str) -> None:
    print(f"  [INFO] {msg}")


def _ok(msg: str) -> None:
    print(f"  [ OK ] {msg}")


def _warn(msg: str) -> None:
    print(f"  [WARN] {msg}")


def _fail(msg: str) -> None:
    print(f"  [FAIL] {msg}")


# ---------------------------------------------------------------------------
# Server selection
# ---------------------------------------------------------------------------
def _prompt_pick_server(servers: List[ServerORM]) -> Optional[ServerORM]:
    print("\nServers with an existing root snapshot (eligible for in-place replace):")
    for i, s in enumerate(servers, start=1):
        os_label = f"{s.os_family.value}/{s.os_vendor_family or '?'}/{s.os_major_ver or '?'}"
        snap_label = f"snap_id={s.root_snapshot_id}"
        print(f"  {i}. {s.hostname:30s}  ({s.ip_address}, {os_label}, {snap_label})")
    raw = input("\nPick a server number (or blank to abort): ").strip()
    if not raw:
        return None
    try:
        idx = int(raw) - 1
    except ValueError:
        return None
    if 0 <= idx < len(servers):
        return servers[idx]
    return None


# ---------------------------------------------------------------------------
# Main flow
# ---------------------------------------------------------------------------
def replace_in_place(server: ServerORM, session: Session,
                     credentials: CredentialsStore, skip_confirm: bool) -> int:
    if not server.root_snapshot_id:
        _fail(f"Server '{server.hostname}' has no root_snapshot_id set. "
              "Run 'Prepare & Snapshot' from the Admin UI first to create "
              "the initial baseline. Aborting.")
        return 1

    snap = session.get(SnapshotORM, server.root_snapshot_id)
    if snap is None:
        _fail(f"server.root_snapshot_id={server.root_snapshot_id} points at "
              "a missing SnapshotORM row. DB integrity issue -- aborting.")
        return 1

    os_family = server.os_family.value

    # ---- Set up hypervisor provider + creds ----
    lab = session.get(LabORM, server.lab_id)
    hyp_cred = credentials.get_hypervisor_credential(lab.hypervisor_type.value)
    provider = create_hypervisor_provider(
        hypervisor_type=lab.hypervisor_type.value,
        url=lab.hypervisor_manager_url,
        port=lab.hypervisor_manager_port,
        credential=hyp_cred,
    )

    cred = credentials.get_server_credential(server.id, os_family)
    if not cred:
        _fail(f"No credentials resolved for server '{server.hostname}' "
              f"(id={server.id}, os_family={os_family}). Fix credentials.json "
              "and retry. Aborting.")
        return 1

    _section(
        f"In-place snapshot replace: {server.hostname}  "
        f"(server_id={server.id}, snap_id={snap.id})"
    )
    _info(f"hypervisor:           {lab.hypervisor_type.value} @ "
          f"{lab.hypervisor_manager_url}:{lab.hypervisor_manager_port}")
    _info(f"existing snapshot:    name='{snap.name}'  "
          f"provider_snapshot_id={snap.provider_snapshot_id}")
    _info(f"DB row to update:     SnapshotORM(id={snap.id}) -- PK preserved")
    _info(f"NO REVERT will be performed -- live state is what gets captured")

    if not skip_confirm:
        ans = input(
            "\nProceed? The OLD hypervisor snapshot will be DELETED and a "
            "NEW one taken from current live state.\n  [y/N] "
        ).strip().lower()
        if ans not in ("y", "yes"):
            _info("User declined. Exiting (no changes made).")
            return 0

    TOTAL = 10

    # ---- Step 1: WinRM/SSH verify ----
    _step(1, TOTAL, f"Verifying {('WinRM' if os_family == 'windows' else 'SSH')} "
                    f"connectivity to {server.ip_address} ...")
    try:
        post_revert_wait_for_ssh(
            provider, server.server_infra_ref,
            server.ip_address, os_family, timeout_sec=120,
        )
    except Exception as e:
        _fail(f"Connectivity check failed: {e}. Aborting -- no changes made.")
        return 1
    _ok("Connectivity verified")

    executor = create_executor(
        os_family=os_family,
        host=server.ip_address,
        username=cred.username,
        password=cred.password,
    )

    try:
        # ---- Step 2: Detect OS info ----
        _step(2, TOTAL, "Detecting OS info ...")
        if os_family == "linux":
            res = executor.execute(
                "cat /etc/os-release 2>/dev/null | grep -E '^(ID|VERSION_ID)='"
            )
            os_info = {}
            for line in res.stdout.strip().splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    os_info[k.strip()] = v.strip().strip('"')
            vendor = os_info.get("ID", "").lower()
            version_id = os_info.get("VERSION_ID", "")
            major = version_id.split(".")[0] if version_id else ""
            minor = (version_id.split(".")[1]
                     if "." in version_id else "")
        else:
            res = executor.execute(
                'powershell -Command "'
                "$os = Get-CimInstance Win32_OperatingSystem; "
                'Write-Host $os.Caption; Write-Host $os.Version"'
            )
            lines = res.stdout.strip().splitlines()
            caption = lines[0] if lines else ""
            ver = lines[1] if len(lines) > 1 else ""
            vendor = "windows_server"
            if "2022" in caption:
                major = "2022"
            elif "2019" in caption:
                major = "2019"
            elif "2016" in caption:
                major = "2016"
            else:
                major = ver.split(".")[0] if ver else ""
            minor = ""

        if vendor:
            server.os_vendor_family = vendor
        if major:
            server.os_major_ver = major
        if minor:
            server.os_minor_ver = minor
        session.commit()
        _ok(f"OS detected: vendor={vendor!r} major={major!r} minor={minor!r}")

        # ---- Step 3: Fix sudo (Linux only -- no-op on Windows) ----
        _step(3, TOTAL, "Fixing passwordless sudo ...")
        _fix_sudo_inline(executor, cred.password, cred.username, os_family)
        _ok("Sudo OK")

        # ---- Step 4: Open firewall ----
        _step(4, TOTAL, "Opening firewall port 8080 ...")
        _open_firewall_inline(executor, os_family)
        _ok("Firewall OK")

        # ---- Step 5: Java 17 prereqs ----
        _step(5, TOTAL, "Installing Java 17 prerequisites ...")
        _install_prereqs_inline(executor, os_family)
        _ok("Prereqs OK")

        # ---- Step 6: /data disk (Linux only) ----
        _step(6, TOTAL, "Setting up /data disk ...")
        _setup_data_disk_inline(executor, os_family, cred.username)
        _ok("Data disk OK")

        # ---- Step 7: WinRM autostart (Windows only) ----
        _step(7, TOTAL, "Ensuring WinRM autostart (Windows) ...")
        _ensure_winrm_autostart_inline(executor, os_family)
        _ok("WinRM autostart OK")

        # ---- Step 8: Cleanup processes + emulator/jmeter dirs ----
        _step(8, TOTAL, "Cleaning up processes and directories ...")
        _cleanup_server_inline(executor, os_family, server.role.value)
        _ok("Cleanup OK")

        # ---- Step 9: No-agents-running check (REQUIRED) ----
        _step(9, TOTAL, "Checking that no configured agents are running ...")
        _check_no_agents_running_inline(
            executor, os_family, server.os_vendor_family, session,
        )
        _ok("Agent check passed -- baseline is clean")

    finally:
        executor.close()

    # ---- Step 10: IN-PLACE snapshot replace ----
    _step(10, TOTAL, "Replacing snapshot IN-PLACE on hypervisor + DB ...")

    os_label = f"{server.os_vendor_family}{server.os_major_ver}" \
        if server.os_vendor_family else os_family
    new_name = (
        f"root-{server.hostname}-{os_label}-"
        f"{datetime.utcnow().strftime('%Y%m%d')}"
    )
    new_description = (
        f"Root snapshot -- in-place replace "
        f"{datetime.utcnow().strftime('%Y-%m-%d')}"
    )

    _info(f"old hypervisor snapshot: name='{snap.name}'  "
          f"provider_snapshot_id={snap.provider_snapshot_id}")
    _info(f"new hypervisor snapshot: name='{new_name}'")

    # (a) Delete old hypervisor snapshot. DB row is NOT touched yet -- if
    # this fails, the DB still resolves to the (still-present) old hypervisor
    # snap.
    try:
        provider.delete_snapshot(server.server_infra_ref, snap.provider_ref)
        _ok("Old hypervisor snapshot deleted")
    except Exception as e:
        _fail(f"Failed to delete old hypervisor snapshot: {e}")
        _info("DB row is unchanged. No further action needed -- the old "
              "hypervisor snapshot may still be present (verify manually).")
        return 1

    # (b) Take new hypervisor snapshot. If this fails AFTER delete succeeded,
    # we're in a degraded state -- DB row still points at the now-deleted
    # provider_ref. Surface this loudly so operator can recover.
    try:
        result = provider.create_snapshot(
            server.server_infra_ref,
            snapshot_name=new_name,
            description=new_description,
        )
        new_provider_id = (
            result.get("snapshot_moref_id")
            or result.get("snapshot_id")
            or result.get("snapshot_name")
        )
        snapshot_tree = [
            s.to_dict() for s in
            provider.list_snapshots(server.server_infra_ref)
        ]
    except Exception as e:
        _fail("OLD snapshot deleted, NEW snapshot creation FAILED. "
              f"DB row id={snap.id} still references the deleted "
              f"provider_ref={snap.provider_ref}. Manual recovery needed: "
              f"re-run this script (it will see no hypervisor snapshot and "
              f"can re-create), OR run 'Prepare & Snapshot' from the UI.")
        _fail(f"Hypervisor error: {e}")
        return 2

    _ok(f"New hypervisor snapshot created: provider_id={new_provider_id}")

    # (c) Update SAME SnapshotORM row in-place. Same PK = same .id.
    # No FK row anywhere needs updating.
    old_provider_id = snap.provider_snapshot_id
    snap.provider_snapshot_id = str(new_provider_id)
    snap.provider_ref = result
    snap.name = new_name
    snap.description = new_description
    snap.snapshot_tree = snapshot_tree
    snap.created_at = datetime.utcnow()
    session.commit()
    _ok(f"DB row SnapshotORM(id={snap.id}) updated in-place "
        f"(provider_snapshot_id: {old_provider_id} -> {new_provider_id})")

    _section("DONE")
    _ok(f"Snapshot replaced for {server.hostname}.")
    _info(f"DB SnapshotORM.id={snap.id} (UNCHANGED)")
    _info(f"new name:                {new_name}")
    _info(f"new provider_snapshot_id: {new_provider_id}")
    _info("Every test, child test, group, subgroup that referenced this "
          "snapshot now resolves to the freshly captured live state. No "
          "DB references needed updating.")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--config",
                   default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    p.add_argument("--db-url", default=None)
    p.add_argument("--credentials", default=None,
                   help="path to credentials.json (default: "
                        "REPO/orchestrator/config/credentials.json)")
    p.add_argument("--server", type=int, default=None,
                   help="server id to replace snapshot for "
                        "(skip interactive picker)")
    p.add_argument("--yes", action="store_true",
                   help="skip the confirmation prompt before deleting the "
                        "old hypervisor snapshot")
    args = p.parse_args()

    cfg = load_config(args.config)
    db_url = args.db_url or cfg.database.url
    default_cred = REPO / "orchestrator" / "config" / "credentials.json"
    cred_path = args.credentials or str(default_cred)
    cred_path_obj = Path(cred_path).resolve()
    print(f"# config:       {Path(args.config).resolve()}")
    print(f"# db url:       {db_url}")
    print(f"# credentials:  {cred_path_obj} (exists={cred_path_obj.exists()})")

    credentials = CredentialsStore(cred_path)

    engine = create_engine(db_url)
    with Session(engine) as session:
        eligible = (
            session.query(ServerORM)
            .filter(ServerORM.root_snapshot_id.isnot(None))
            .order_by(ServerORM.hostname)
            .all()
        )
        if not eligible:
            print("No servers have root_snapshot_id set. Run 'Prepare & "
                  "Snapshot' from the Admin UI first to create initial "
                  "baselines.")
            return 1

        if args.server is not None:
            target = next((s for s in eligible if s.id == args.server), None)
            if target is None:
                print(f"Server id={args.server} not found (or has no "
                      "root_snapshot_id set).")
                return 1
        else:
            target = _prompt_pick_server(eligible)
            if target is None:
                print("No server picked. Exiting.")
                return 0

        try:
            return replace_in_place(target, session, credentials, args.yes)
        except Exception:
            print("\nUNEXPECTED ERROR:")
            traceback.print_exc()
            return 3


if __name__ == "__main__":
    sys.exit(main())
