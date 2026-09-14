#!/usr/bin/env python3
r"""Re-capture lost OS baseline snapshots INTO THE SAME DB ROW (same id + name).

Why: stored baseline results (snapshot_profile_data), OS parent tests and
compare tests all point at SnapshotORM.id. Re-capturing into the same row
keeps all of that attached instead of orphaning it under a new id.

    # 1. PLAN ONLY (default) - picks the last good test family automatically
    python setup/retake_baseline_keep_name.py --auto
    python setup/retake_baseline_keep_name.py --auto --servers 9 11

    # 2. DO IT (backs up the DB first, then asks you to type YES)
    python setup/retake_baseline_keep_name.py --auto --servers 9 11 --apply

    # 3. UNDO the DB changes from a run
    python setup/retake_baseline_keep_name.py --restore backups/retake_<stamp>/db_rows.json

Order of work per --apply run:
  A. BACKUP (before anything else, abort if it fails):
       - db_rows.json: full copy of the `servers` and `snapshots` tables
         (the only tables this script writes). --restore puts them back.
       - native SQL Server COPY_ONLY backup of the whole database (or
         pg_dump on PostgreSQL) when permissions allow; warning if not.
  B. PER SERVER, stop at the first failure:
       1. checks on the live VM - the SAME ones the UI "Prepare & Snapshot"
          / replace_snapshot_inplace.py run (connectivity, sudo, firewall,
          Java 17, /data disk, WinRM autostart, cleanup, NO AGENTS RUNNING)
          + pending-reboot + leftover emulator artifacts. No vSphere change
          happens before these pass.
       2. vSphere: delete the VM's current snapshot chain (so the new
          snapshot is a ROOT), only snapshots re-verified by id AND name,
          never ones used by test runs/batches; removeChildren=False so no
          other snapshot loses content.
       3. vSphere: create the snapshot with the ORIGINAL name/description,
          verify it exists and is a root.
       4. DB (one transaction): same row -> new vSphere id, parent NULL,
          un-archived; server.root_snapshot_id -> this row.

Refuses a baseline that still EXISTS on vSphere (fix it, don't re-capture;
see setup/recover_baseline.py) unless --replace-intact.

The DB backup can undo DB changes only. Deleted vSphere snapshots cannot be
brought back - that is why the plan lists each one and used ones are refused.

Stored results were measured on the OLD disk. They remain comparable only if
the VM's current state is the same clean OS (same patches/config, no agents).
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import traceback
import warnings
from datetime import date, datetime
from pathlib import Path

warnings.filterwarnings("ignore")
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "orchestrator" / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from sqlalchemy import DateTime, create_engine, select, text          # noqa: E402
from sqlalchemy.engine import make_url                                # noqa: E402
from sqlalchemy.orm import Session                                    # noqa: E402

from orchestrator.config.credentials import CredentialsStore          # noqa: E402
from orchestrator.config.settings import load_config                  # noqa: E402
from orchestrator.infra.hypervisor import create_hypervisor_provider  # noqa: E402
from orchestrator.models.orm import (                                 # noqa: E402
    BaselineTestRunORM,
    BaselineTestRunTargetORM,
    LabORM,
    ServerORM,
    SnapshotORM,
    SnapshotProfileDataORM,
    TestBatchServerSnapshotStatusORM,
)

BACKUP_TABLES = [ServerORM.__table__, SnapshotORM.__table__]


def say(tag: str, msg: str) -> None:
    print(f"[{tag:^5}] {msg}")


# ===========================================================================
# Backup / restore
# ===========================================================================
def _jsonable(v):
    if isinstance(v, (datetime, date)):
        return {"__dt__": v.isoformat()}
    return v


def backup_rows(engine, out_dir: Path) -> Path:
    data = {"created": datetime.now().isoformat(), "tables": {}}
    with engine.connect() as c:
        for t in BACKUP_TABLES:
            rows = c.execute(select(t)).mappings().all()
            data["tables"][t.name] = [{k: _jsonable(v) for k, v in r.items()} for r in rows]
    path = out_dir / "db_rows.json"
    path.write_text(json.dumps(data, indent=1, default=str), encoding="utf-8")
    # read back to prove the file is valid and complete
    chk = json.loads(path.read_text(encoding="utf-8"))
    for t in BACKUP_TABLES:
        if len(chk["tables"][t.name]) != len(data["tables"][t.name]):
            raise RuntimeError(f"backup verification failed for {t.name}")
    say(" OK ", f"row backup: {path}  "
                + ", ".join(f"{t.name}={len(data['tables'][t.name])}" for t in BACKUP_TABLES))
    return path


def backup_native(engine, db_url: str, out_dir: Path) -> None:
    url = make_url(db_url)
    stamp = out_dir.name
    try:
        if url.get_backend_name() == "mssql":
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
                db = c.execute(text("SELECT DB_NAME()")).scalar()
                bdir = c.execute(text(
                    "SELECT CAST(SERVERPROPERTY('InstanceDefaultBackupPath') AS NVARCHAR(4000))")).scalar()
                if not bdir:
                    raise RuntimeError("SQL Server has no default backup path")
                sep = "\\" if "\\" in bdir else "/"
                target = f"{bdir.rstrip(sep)}{sep}{db}_{stamp}.bak"
                c.exec_driver_sql(
                    f"BACKUP DATABASE [{db}] TO DISK = N'{target}' WITH COPY_ONLY, INIT, CHECKSUM")
            say(" OK ", f"native SQL Server backup (on the DB server): {target}")
            (out_dir / "native_backup.txt").write_text(
                f"{target}\nRestore: RESTORE DATABASE [{db}] FROM DISK = N'{target}' WITH REPLACE\n")
        elif url.get_backend_name() == "postgresql":
            target = out_dir / f"{url.database}.dump"
            env = {"PGPASSWORD": url.password or ""}
            subprocess.run(["pg_dump", "-Fc", "-h", url.host or "localhost", "-p", str(url.port or 5432),
                            "-U", url.username or "", "-f", str(target), url.database],
                           check=True, env={**__import__("os").environ, **env})
            say(" OK ", f"native pg_dump: {target}")
        else:
            say("WARN ", f"no native backup for {url.get_backend_name()} (row backup still covers this script)")
    except Exception as e:
        say("WARN ", f"native full-DB backup not possible: {str(e)[:150]}")
        say("WARN ", "continuing: db_rows.json fully covers every row this script changes")


def restore_rows(engine, path: Path) -> int:
    data = json.loads(path.read_text(encoding="utf-8"))
    print(f"Restoring rows from {path} (taken {data['created']})")
    with engine.begin() as c:                       # one transaction
        snaps = SnapshotORM.__table__
        servers = ServerORM.__table__
        # 1. park provider ids so the unique (server_id, provider_snapshot_id) never clashes
        for r in data["tables"][snaps.name]:
            c.execute(snaps.update().where(snaps.c.id == r["id"])
                      .values(provider_snapshot_id=f"~restore~{r['id']}"))
        for t in (snaps, servers):
            dt_cols = {col.name for col in t.columns if isinstance(col.type, DateTime)}
            n = 0
            for r in data["tables"][t.name]:
                vals = {}
                for k, v in r.items():
                    if k == "id" or k not in t.c:
                        continue
                    if isinstance(v, dict) and "__dt__" in v:
                        v = datetime.fromisoformat(v["__dt__"])
                    elif k in dt_cols and isinstance(v, str):
                        v = datetime.fromisoformat(v)
                    vals[k] = v
                n += c.execute(t.update().where(t.c.id == r["id"]).values(**vals)).rowcount
            say(" OK ", f"{t.name}: {n} rows restored")
    say("DONE ", "DB rows restored. (vSphere snapshots are not affected by a DB restore.)")
    return 0


# ===========================================================================
# Helpers
# ===========================================================================
def refs(s, snap_id):
    runs = sorted({r[0] for r in s.query(BaselineTestRunTargetORM.baseline_test_run_id).filter(
        (BaselineTestRunTargetORM.test_snapshot_id == snap_id)
        | (BaselineTestRunTargetORM.compare_snapshot_id == snap_id)
        | (BaselineTestRunTargetORM.prev_run_snapshot_id == snap_id))})
    batches = sorted({r[0] for r in s.query(TestBatchServerSnapshotStatusORM.batch_id).filter(
        TestBatchServerSnapshotStatusORM.snapshot_id == snap_id)})
    return runs, batches


def locate(snap, hyp):
    """Verified vSphere node for a DB row, or (None, reason). Never name-only."""
    moid = (snap.provider_ref or {}).get("snapshot_moid")
    for h in hyp:
        if moid and h.moid == moid:
            return (h, "moid") if h.name == snap.name else (None, "moid-name-mismatch")
    for h in hyp:
        if h.id == snap.provider_snapshot_id:
            return (h, "id") if h.name == snap.name else (None, f"id reused by '{h.name}'")
    return None, "not on vSphere"


def vm_identity(prov, srv):
    """vSphere only: (ok, text). The provider picks the FIRST VM with the name,
    so refuse if the name is not unique or the guest IP disagrees with the DB."""
    content = getattr(prov, "_content", None)
    if content is None:
        return None
    from pyVmomi import vim
    name = (srv.server_infra_ref or {}).get("vm_name", "")
    view = content.viewManager.CreateContainerView(content.rootFolder, [vim.VirtualMachine], True)
    try:
        vms = [vm for vm in view.view if vm.name == name]
    finally:
        view.Destroy()
    if len(vms) != 1:
        return False, f"VM name '{name}' matches {len(vms)} VMs in vCenter"
    vm = vms[0]
    ips = set()
    try:
        ips.add(vm.guest.ipAddress)
        for nic in vm.guest.net or []:
            ips.update(nic.ipAddress or [])
    except Exception:
        pass
    ips.discard(None)
    if ips and srv.ip_address not in ips:
        return False, f"VM '{name}' guest IPs {sorted(ips)} do not include DB ip {srv.ip_address}"
    return True, (f"VM '{name}' moid={vm._moId} unique; ip {srv.ip_address} "
                  f"{'matches' if ips else 'not reported by VMware Tools'}; power={vm.runtime.powerState}")


def chain_up(node_id, by_id):
    out = []
    while node_id and node_id in by_id:
        out.append(by_id[node_id])
        node_id = by_id[node_id].parent
    return out                                         # current first, root last


_providers = {}


def provider_for(s, srv):
    lab = s.get(LabORM, srv.lab_id)
    if lab.id not in _providers:
        creds = CredentialsStore(str(REPO / "orchestrator" / "config" / "credentials.json"))
        _providers[lab.id] = create_hypervisor_provider(
            hypervisor_type=lab.hypervisor_type.value, url=lab.hypervisor_manager_url,
            port=lab.hypervisor_manager_port,
            credential=creds.get_hypervisor_credential(lab.hypervisor_type.value))
    return _providers[lab.id]


def pick_auto(s, min_children, family, servers):
    """Baseline snapshot rows of the last good family (via recover_baseline)."""
    import recover_baseline as rb
    parent, _ = rb.find_family(s, min_children, family)
    if parent is None:
        return []
    ids = []
    for t in s.query(BaselineTestRunTargetORM).filter(
            BaselineTestRunTargetORM.baseline_test_run_id == parent.id):
        if servers and t.target_id not in servers:
            continue
        ids.append(t.test_snapshot_id)
    return ids


# ===========================================================================
# Plan (read-only)
# ===========================================================================
def build_plan(s, snap_id, replace_intact):
    p = {"ok": False, "snap_id": snap_id, "lines": []}
    L = p["lines"].append
    snap = s.get(SnapshotORM, snap_id)
    if snap is None:
        L(("STOP", f"snapshot row #{snap_id} not found"))
        return p
    srv = s.get(ServerORM, snap.server_id)
    pd = s.query(SnapshotProfileDataORM).filter(SnapshotProfileDataORM.snapshot_id == snap.id).count()
    runs, _ = refs(s, snap.id)
    p.update(snap=snap, srv=srv)
    L(("DB", f"S{srv.id} {srv.hostname}: #{snap.id} '{snap.name}' arch={'Y' if snap.is_archived else 'N'} "
             f"par={snap.parent_id or 0} data_rows={pd} runs={runs or '-'} srv.root={srv.root_snapshot_id}"))

    prov = provider_for(s, srv)
    ident = vm_identity(prov, srv)
    if ident:
        L(("VS", ident[1]))
        if not ident[0]:
            L(("STOP", "cannot be sure this is the right VM - not touching it"))
            return p
    hyp = prov.list_snapshots(srv.server_infra_ref)
    by_id = {h.id: h for h in hyp}
    old, how = locate(snap, hyp)
    if old and not replace_intact:
        L(("STOP", f"#{snap.id} still EXISTS on vSphere ({how}) - not re-capturing. "
                   f"Use recover_baseline.py FIX steps."))
        return p
    L(("VS", f"{len(hyp)} snapshots on VM; baseline {'INTACT (' + how + ')' if old else 'LOST (' + how + ')'}"))

    chain = chain_up(prov.get_current_snapshot_id(srv.server_infra_ref), by_id)
    if old:
        chain = [h for h in chain if h.id != old.id]
    db_by_pid = {x.provider_snapshot_id: x for x in
                 s.query(SnapshotORM).filter(SnapshotORM.server_id == srv.id)}
    for h in chain:
        d = db_by_pid.get(h.id)
        r, b = refs(s, d.id) if d else ([], [])
        if r or b:
            L(("STOP", f"'{h.name}' (vs_id={h.id}, db #{d.id}) sits above the VM state and is USED by "
                       f"runs={r} batches={b} - refusing to delete it"))
            return p
    p.update(old=old, chain=chain, provider=prov)
    step = 1
    L(("PLAN", f"{step}. run Prepare&Snapshot checks + pending-reboot + artifacts on the live VM")); step += 1
    if old:
        L(("PLAN", f"{step}. delete old '{old.name}' vs_id={old.id}")); step += 1
    for h in chain:
        d = db_by_pid.get(h.id)
        L(("PLAN", f"{step}. delete vSphere snapshot '{h.name}' vs_id={h.id} (db #{d.id if d else '-'}, "
                   f"unused; children kept)")); step += 1
    L(("PLAN", f"{step}. create '{snap.name}' from live VM as ROOT; DB row #{snap.id} re-pointed, "
               f"srv.root=#{snap.id}"))
    p["ok"] = True
    return p


# ===========================================================================
# Apply one
# ===========================================================================
def run_checks(s, srv, provider):
    from orchestrator.api.admin import (
        _check_no_agents_running_inline, _cleanup_server_inline, _ensure_winrm_autostart_inline,
        _fix_sudo_inline, _install_prereqs_inline, _open_firewall_inline, _setup_data_disk_inline,
    )
    from orchestrator.core.baseline_execution import post_revert_wait_for_ssh
    from orchestrator.core.baseline_orchestrator import BaselineOrchestrator
    from orchestrator.core.reboot_state import check_pending_reboot
    from orchestrator.infra.remote_executor import create_executor

    creds = CredentialsStore(str(REPO / "orchestrator" / "config" / "credentials.json"))
    osf = srv.os_family.value
    cred = creds.get_server_credential(srv.id, osf)
    if not cred:
        raise RuntimeError(f"no credentials for server {srv.id}")
    post_revert_wait_for_ssh(provider, srv.server_infra_ref, srv.ip_address, osf, timeout_sec=120)
    say(" OK ", "connectivity")
    ex = create_executor(os_family=osf, host=srv.ip_address, username=cred.username, password=cred.password)
    try:
        _fix_sudo_inline(ex, cred.password, cred.username, osf); say(" OK ", "sudo")
        _open_firewall_inline(ex, osf); say(" OK ", "firewall 8080")
        _install_prereqs_inline(ex, osf); say(" OK ", "Java 17 prereqs")
        _setup_data_disk_inline(ex, osf, cred.username); say(" OK ", "/data disk")
        _ensure_winrm_autostart_inline(ex, osf); say(" OK ", "WinRM autostart")
        _cleanup_server_inline(ex, osf, srv.role.value); say(" OK ", "cleanup")
        _check_no_agents_running_inline(ex, osf, srv.os_vendor_family, s); say(" OK ", "no agents running")
        check_pending_reboot(ex, osf, srv.hostname, "live-state"); say(" OK ", "no pending reboot")
        BaselineOrchestrator._check_dirty_snapshot(None, ex, srv, "live-state"); say(" OK ", "no emulator leftovers")
    finally:
        ex.close()


def apply_one(s, p) -> None:
    snap, srv, old, chain, prov = p["snap"], p["srv"], p["old"], p["chain"], p["provider"]
    print(f"\n--- S{srv.id} {srv.hostname}: re-capturing #{snap.id} '{snap.name}' ---")
    run_checks(s, srv, prov)

    def verified_delete(node):
        fresh = {h.id: h for h in prov.list_snapshots(srv.server_infra_ref)}
        f = fresh.get(node.id)
        if f is None or f.name != node.name:
            raise RuntimeError(f"refusing delete: vs_id={node.id} is no longer '{node.name}'")
        prov.delete_snapshot(srv.server_infra_ref, {"snapshot_moref_id": node.id,
                                                    "snapshot_name": node.name,
                                                    "snapshot_moid": node.moid})
        after = {h.id for h in prov.list_snapshots(srv.server_infra_ref)}
        if node.id in after:
            raise RuntimeError(f"delete of vs_id={node.id} did not take effect")
        say(" OK ", f"deleted vSphere '{node.name}' vs_id={node.id}")

    if old:
        verified_delete(old)
    for h in chain:
        verified_delete(h)

    listing = prov.list_snapshots(srv.server_infra_ref)
    cur = prov.get_current_snapshot_id(srv.server_infra_ref)
    if cur and cur in {h.id for h in listing}:
        raise RuntimeError(f"VM still sits on snapshot vs_id={cur}; not creating (DB untouched)")

    result = prov.create_snapshot(srv.server_infra_ref, snapshot_name=snap.name,
                                  description=snap.description or "")
    new_pid = str(result.get("snapshot_moref_id") or result.get("snapshot_id") or result.get("snapshot_name"))
    after = prov.list_snapshots(srv.server_infra_ref)
    node = next((h for h in after if h.id == new_pid and h.name == snap.name), None)
    if node is None:
        raise RuntimeError(f"new snapshot vs_id={new_pid} not visible after create (DB untouched)")
    if node.parent:
        raise RuntimeError(f"new snapshot has parent vs_id={node.parent}, not a root (DB untouched)")
    say(" OK ", f"created ROOT '{snap.name}' vs_id={new_pid}")

    # ---- DB: one transaction ----
    gone = {h.id for h in chain} | ({old.id} if old else set())
    try:
        for row in s.query(SnapshotORM).filter(SnapshotORM.server_id == srv.id, SnapshotORM.id != snap.id):
            if row.provider_snapshot_id == new_pid:          # vSphere reused the id: that row is stale
                row.provider_snapshot_id = f"{new_pid}~stale{row.id}"[:100]
                row.is_archived = True
            elif row.provider_snapshot_id in gone:
                row.is_archived = True
        s.flush()
        snap.provider_snapshot_id = new_pid
        snap.provider_ref = result
        snap.parent_id = None
        snap.is_archived = False
        snap.created_at = datetime.utcnow()
        snap.snapshot_tree = [h.to_dict() for h in after]
        srv.root_snapshot_id = snap.id
        clean = s.get(SnapshotORM, srv.clean_snapshot_id) if srv.clean_snapshot_id else None
        if clean is None or clean.is_archived:
            srv.clean_snapshot_id = snap.id
        s.commit()
    except Exception:
        s.rollback()
        say("FAIL ", f"vSphere snapshot vs_id={new_pid} was created but the DB update failed and was "
                     f"rolled back. Re-running this script is safe.")
        raise
    say("DONE ", f"#{snap.id} '{snap.name}' -> vs_id={new_pid}, root; srv.root=#{snap.id}")


# ===========================================================================
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--auto", action="store_true", help="use baselines of the last good test family")
    ap.add_argument("--children", type=int, default=4, help="--auto: min completed child tests")
    ap.add_argument("--family", type=int, default=None, help="--auto: force parent test id")
    ap.add_argument("--servers", type=int, nargs="*", default=None, help="limit to these server ids")
    ap.add_argument("--snapshot-id", type=int, nargs="*", default=None, help="explicit snapshot row ids")
    ap.add_argument("--apply", action="store_true", help="execute (default: plan only)")
    ap.add_argument("--replace-intact", action="store_true", help="allow re-capturing a baseline that still exists")
    ap.add_argument("--yes", action="store_true", help="skip typing YES")
    ap.add_argument("--restore", default=None, help="restore DB rows from a db_rows.json backup")
    ap.add_argument("--backup-dir", default=str(REPO / "backups"))
    ap.add_argument("--config", default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    args = ap.parse_args()

    cfg = load_config(args.config)
    engine = create_engine(cfg.database.url)

    if args.restore:
        if not args.yes and input(f"Restore DB rows from {args.restore}? type YES: ").strip() != "YES":
            print("aborted")
            return 0
        return restore_rows(engine, Path(args.restore))

    s = Session(engine, autoflush=False)
    try:
        print(f"retake_baseline_keep_name  {datetime.now():%Y-%m-%d %H:%M}  "
              f"{'APPLY' if args.apply else 'PLAN ONLY'}")
        if args.snapshot_id:
            ids = args.snapshot_id
        elif args.auto:
            ids = pick_auto(s, args.children, args.family, set(args.servers or []))
        else:
            print("give --auto or --snapshot-id")
            return 1
        if not ids:
            say("STOP ", "no baseline snapshots selected")
            return 1

        print("\n== PLAN " + "=" * 62)
        plans = [build_plan(s, sid, args.replace_intact) for sid in ids]
        for pl in plans:
            for tag, line in pl["lines"]:
                say(tag, line)
        todo = [pl for pl in plans if pl["ok"]]
        skipped = [pl for pl in plans if not pl["ok"]]
        print(f"\n{len(todo)} to re-capture, {len(skipped)} skipped (see STOP lines)")
        if not todo:
            return 0 if not skipped else 2
        if not args.apply:
            say("PLAN ", "nothing changed. Re-run with --apply to execute.")
            return 0

        if not args.yes:
            print("\nvSphere snapshots listed above will be DELETED and cannot be restored.")
            if input("Type YES to back up the DB and proceed: ").strip() != "YES":
                print("aborted - nothing changed")
                return 0

        print("\n== BACKUP " + "=" * 60)
        out_dir = Path(args.backup_dir) / f"retake_{datetime.now():%Y%m%d_%H%M%S}"
        out_dir.mkdir(parents=True, exist_ok=False)
        rows_file = backup_rows(engine, out_dir)            # mandatory: raises -> abort
        backup_native(engine, cfg.database.url, out_dir)
        say("UNDO ", f"python setup/retake_baseline_keep_name.py --restore {rows_file}")

        for pl in todo:
            s.expire_all()
            apply_one(s, pl)
        print("\nAll done. Now run: python setup/recover_baseline.py   (servers should say OK)")
        say("UNDO ", f"python setup/retake_baseline_keep_name.py --restore {rows_file}")
        return 0
    except Exception:
        s.rollback()
        print("\nSTOPPED ON ERROR (current DB transaction rolled back; earlier servers stay done):")
        traceback.print_exc()
        return 3
    finally:
        s.close()
        for p in _providers.values():
            si = getattr(p, "_si", None)
            if si is not None:
                try:
                    from pyVim.connect import Disconnect
                    Disconnect(si)
                except Exception:
                    pass


if __name__ == "__main__":
    sys.exit(main())
