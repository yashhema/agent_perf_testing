#!/usr/bin/env python3
r"""One-shot health check + recovery plan for OS baselines / Grouped Tests.

READ-ONLY: queries the orchestrator DB and lists vSphere snapshot trees.
Never creates, deletes, reverts or writes anything.

What it does:
  1. ACTIVE BATCHES   - batches that lock servers (precheck Rule 3) + why.
  2. LAST GOOD FAMILY - newest completed OS baseline test (new_baseline) that
                        has >= N completed child tests (default 4). Its
                        per-server test snapshot is "the baseline we want".
  3. PER SERVER       - that baseline snapshot in the DB and on vSphere,
                        matched by the stable vSphere _moId (then id, then
                        name), its vSphere ancestors, and what blocks it.
  4. PLAN             - the recommended way back to OK, per server.

Output is kept short (screen-photo friendly).

    python setup/recover_baseline.py
    python setup/recover_baseline.py --children 4 --family 56    # force parent test
    python setup/recover_baseline.py --no-vsphere                # DB only
"""
from __future__ import annotations

import argparse
import sys
import warnings
from datetime import datetime
from pathlib import Path

warnings.filterwarnings("ignore")
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "orchestrator" / "src"))

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _readonly_guard import (                                        # noqa: E402
    ReadOnlyHypervisor, guard_engine, guard_session,
)
from sqlalchemy import create_engine                                  # noqa: E402
from sqlalchemy.orm import Session                                    # noqa: E402

from orchestrator.config.settings import load_config                 # noqa: E402
from orchestrator.models.orm import (                                # noqa: E402
    BaselineTestRunORM,
    BaselineTestRunTargetORM,
    LabORM,
    ServerORM,
    SnapshotORM,
    SnapshotProfileDataORM,
    TestBatchChildRunORM,
    TestBatchORM,
)

NON_TERMINAL = ["pending", "generating_snapshots", "creating_tests", "ready", "running"]
DONE = ("completed", "failed", "cancelled")


def _v(x):
    return getattr(x, "value", x)


def _d(ts) -> str:
    return f"{ts:%m-%d %H:%M}" if ts else "-"


def hdr(t: str) -> None:
    print(f"\n== {t} " + "=" * max(3, 70 - len(t)))


# ---------------------------------------------------------------------------
# 1. Active batches
# ---------------------------------------------------------------------------
def active_batches(s: Session):
    hdr("1. ACTIVE BATCHES (lock servers)")
    rows = (s.query(TestBatchORM).filter(TestBatchORM.status.in_(NON_TERMINAL))
            .order_by(TestBatchORM.id).all())
    if not rows:
        print("none")
    for b in rows:
        states = []
        for ln in s.query(TestBatchChildRunORM).filter(TestBatchChildRunORM.batch_id == b.id):
            c = s.get(BaselineTestRunORM, ln.baseline_test_run_id)
            states.append(_v(c.state) if c else "missing")
        live = [x for x in states if x not in DONE + ("created",)]
        if live:
            why = "child really running - leave it"
        elif b.status == "pending":
            why = "worker never started -> Cancel"
        elif b.status == "generating_snapshots":
            why = "Phase A (check batch page for progress)"
        elif b.status == "creating_tests":
            why = "click Create Tests (or Cancel)"
        elif b.status == "ready":
            why = ("click Run" if all(x == "created" for x in states)
                   else "children run outside batch -> Cancel")
        else:
            why = ("Phase C thread dead -> Cancel" if states and all(x in DONE for x in states)
                   else "running")
        done = sum(1 for x in states if x == "completed")
        print(f"B{b.id} {b.status} {_d(b.created_at)} srv={b.server_ids} parent={b.os_parent_test_id} "
              f"child={done}/{len(states)} -> {why}")
    return rows


# ---------------------------------------------------------------------------
# 2. Last good family
# ---------------------------------------------------------------------------
def find_family(s: Session, min_children: int, forced: int | None):
    hdr(f"2. LAST GOOD TEST FAMILY (parent + >={min_children} completed children)")
    parents = (s.query(BaselineTestRunORM)
               .filter(BaselineTestRunORM.test_type == "new_baseline")
               .order_by(BaselineTestRunORM.id.desc()).all())
    cands = []
    for p in parents:
        if forced and p.id != forced:
            continue
        kids = (s.query(BaselineTestRunORM)
                .filter(BaselineTestRunORM.parent_run_id == p.id).all())
        ok = [k for k in kids if _v(k.state) == "completed"]
        last = max([k.completed_at for k in ok if k.completed_at] or [p.completed_at or p.created_at])
        cands.append((p, kids, ok, last))
    good = [c for c in cands
            if _v(c[0].state) == "completed" and len(c[2]) >= min_children]
    good.sort(key=lambda c: c[3], reverse=True)

    # Show top candidates so a wrong pick is obvious
    shown = sorted(cands, key=lambda c: c[3], reverse=True)[:4]
    for p, kids, ok, last in shown:
        mark = "*" if good and p.id == good[0][0].id else " "
        print(f"{mark}P{p.id} {_v(p.state)[:4]} kids={len(ok)}/{len(kids)} last={_d(last)} "
              f"name={(p.name or '')[:28]}")
    if not good:
        print(f"NO parent test with >={min_children} completed children. "
              f"Retry with --children 3 or --family <id>.")
        return None, []
    p, kids, ok, last = good[0]
    print(f"PICKED P{p.id}  children ok: {','.join(str(k.id) for k in ok)}")
    return p, ok


# ---------------------------------------------------------------------------
# 3. vSphere lookup
# ---------------------------------------------------------------------------
_providers = {}


def provider_for(s: Session, server: ServerORM):
    lab = s.get(LabORM, server.lab_id)
    if lab.id not in _providers:
        from orchestrator.config.credentials import CredentialsStore
        from orchestrator.infra.hypervisor import create_hypervisor_provider
        creds = CredentialsStore(str(REPO / "orchestrator" / "config" / "credentials.json"))
        _providers[lab.id] = ReadOnlyHypervisor(create_hypervisor_provider(
            hypervisor_type=lab.hypervisor_type.value,
            url=lab.hypervisor_manager_url, port=lab.hypervisor_manager_port,
            credential=creds.get_hypervisor_credential(lab.hypervisor_type.value),
        ))
    return _providers[lab.id]


def match_on_hyp(snap: SnapshotORM, hyp):
    """Return (node, how) for the DB snapshot on the hypervisor list."""
    ref = snap.provider_ref or {}
    moid = ref.get("snapshot_moid")
    if moid:
        for h in hyp:
            if h.moid == moid:
                return h, "moid"
    for h in hyp:
        if h.id == snap.provider_snapshot_id:
            if h.name == snap.name:
                return h, "id"
            return None, f"ID-REUSED(pid {h.id} is now '{h.name[:18]}')"
    named = [h for h in hyp if h.name == snap.name]
    if len(named) == 1:
        return named[0], "name-only"
    if len(named) > 1:
        return None, f"NAME-AMBIGUOUS({len(named)})"
    return None, "not-found"


def per_server(s: Session, parent: BaselineTestRunORM, use_vsphere: bool):
    hdr("3. BASELINE PER SERVER (DB vs vSphere)")
    results = []
    targets = (s.query(BaselineTestRunTargetORM)
               .filter(BaselineTestRunTargetORM.baseline_test_run_id == parent.id).all())
    for t in targets:
        srv = s.get(ServerORM, t.target_id)
        snap = s.get(SnapshotORM, t.test_snapshot_id)
        r = {"srv": srv, "snap": snap, "code": None, "anc": [], "hyp": None}
        if snap is None:
            print(f"S{srv.id} {srv.hostname}: baseline row #{t.test_snapshot_id} DELETED from DB")
            r["code"] = "DB_ROW_GONE"
            results.append(r)
            continue
        pd = (s.query(SnapshotProfileDataORM)
              .filter(SnapshotProfileDataORM.snapshot_id == snap.id).count())
        print(f"S{srv.id} {srv.hostname[:22]} base=#{snap.id} '{snap.name[:26]}' c={_d(snap.created_at)}")
        print(f"   DB : par={snap.parent_id or 0} arch={'Y' if snap.is_archived else 'N'} "
              f"pid={snap.provider_snapshot_id} data_rows={pd} srv.root={srv.root_snapshot_id}")

        if not use_vsphere:
            r["code"] = "DB_ONLY"
            results.append(r)
            continue
        try:
            hyp = provider_for(s, srv).list_snapshots(srv.server_infra_ref)
        except Exception as e:
            print(f"   VS : ERROR {str(e)[:70]}")
            r["code"] = "VS_ERROR"
            results.append(r)
            continue
        by_id = {h.id: h for h in hyp}
        roots = [h for h in hyp if not h.parent]
        node, how = match_on_hyp(snap, hyp)
        if node is None:
            print(f"   VS : NOT FOUND ({how}); vSphere has {len(hyp)} snaps, {len(roots)} roots")
            r["code"] = "GONE"
            results.append(r)
            continue
        anc, p = [], node.parent
        while p and p in by_id:
            anc.append(by_id[p])
            p = by_id[p].parent
        kids = [h for h in hyp if h.parent == node.id]
        r.update(hyp=node, anc=anc, how=how)
        chain = " <- ".join(f"'{a.name[:16]}'" for a in anc) or "(ROOT)"
        print(f"   VS : FOUND by {how} id={node.id} kids={len(kids)} total={len(hyp)} roots={len(roots)}")
        print(f"   VS : ancestors {chain}")
        db_ok = (not snap.is_archived and snap.provider_snapshot_id == node.id
                 and ((snap.parent_id is None) == (not anc)))
        if not anc:
            r["code"] = "ROOT_OK" if db_ok else "ROOT_DB_STALE"
        else:
            r["code"] = "CHILD"
        # DB rows for the ancestors (so the operator knows what they are)
        db_by_pid = {x.provider_snapshot_id: x for x in
                     s.query(SnapshotORM).filter(SnapshotORM.server_id == srv.id)}
        r["anc_db"] = [db_by_pid.get(a.id) for a in anc]
        results.append(r)
    return results


# ---------------------------------------------------------------------------
# 4. Plan
# ---------------------------------------------------------------------------
def plan(s: Session, parent, results, batches):
    hdr("4. SUMMARY + PLAN")
    lock_ids = set()
    for b in batches:
        lock_ids.update(b.server_ids or [])
    for r in results:
        srv, snap, code = r["srv"], r["snap"], r["code"]
        tag = f"S{srv.id}"
        if code == "ROOT_OK":
            print(f"{tag} OK   baseline #{snap.id} is a vSphere root and DB agrees.")
        elif code == "ROOT_DB_STALE":
            print(f"{tag} FIX-DB  #{snap.id} is intact + ROOT on vSphere; DB row is stale.")
            print(f"     -> DB only: parent_id=NULL, is_archived=0, "
                  f"provider_snapshot_id='{r['hyp'].id}'. No VM change needed.")
        elif code == "CHILD":
            names = ", ".join(
                f"'{a.name[:16]}'" + (f"(#{d.id})" if d else "") for a, d in zip(r["anc"], r["anc_db"]))
            print(f"{tag} FIX-VS  #{snap.id} is intact on vSphere but under: {names}")
            print(f"     -> In vCenter DELETE those ancestor snapshot(s) (NOT 'delete children').")
            print(f"        vSphere merges them; #{snap.id} keeps its exact disk state and becomes root.")
            print(f"        Then DB: parent_id=NULL, is_archived=0 for #{snap.id}.")
            for d in r["anc_db"]:
                if d is None:
                    continue
                used = {x[0] for x in s.query(BaselineTestRunTargetORM.baseline_test_run_id)
                        .filter((BaselineTestRunTargetORM.test_snapshot_id == d.id)
                                | (BaselineTestRunTargetORM.compare_snapshot_id == d.id))}
                if d.id == srv.root_snapshot_id or used:
                    print(f"     !! ancestor #{d.id} is "
                          f"{'srv.root_snapshot_id ' if d.id == srv.root_snapshot_id else ''}"
                          f"{'used by runs ' + ','.join(map(str, sorted(used))) if used else ''}"
                          f" - check before deleting")
        elif code in ("GONE", "DB_ROW_GONE"):
            print(f"{tag} LOST  baseline VM snapshot is gone - cannot be restored.")
            print(f"     -> Stored results stay in DB, but new tests need a NEW OS baseline:")
            print(f"        revert to srv.root #{srv.root_snapshot_id}, run a new OS Level Test, "
                  f"then Grouped Test from it.")
        else:
            print(f"{tag} {code} - rerun with vSphere access for a verdict.")
        if srv.id in lock_ids:
            print(f"     !! locked by an active batch (section 1) - resolve that first.")

    codes = {r["code"] for r in results}
    print("\nOVERALL:")
    if codes & {"VS_ERROR", "DB_ONLY"}:
        print("  vSphere could not be checked for some servers - fix access and rerun.")
    elif codes <= {"ROOT_OK"}:
        print(f"  Baselines fine. Create the Grouped Test from parent P{parent.id}.")
    elif codes & {"GONE", "DB_ROW_GONE"}:
        print("  Some baselines are LOST. Run a new OS Level Test for those servers;")
        print(f"  servers marked OK/FIX can keep using P{parent.id} (or join the new one).")
    else:
        print(f"  Baselines are recoverable. Do the FIX steps above, rerun this script until")
        print(f"  every server says OK, then create the Grouped Test from parent P{parent.id}.")
    print("  Nothing was changed by this script.")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--children", type=int, default=4, help="min completed child tests")
    ap.add_argument("--family", type=int, default=None, help="force this parent test id")
    ap.add_argument("--no-vsphere", action="store_true")
    ap.add_argument("--config", default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    args = ap.parse_args()

    cfg = load_config(args.config)
    engine = create_engine(cfg.database.url)
    guard_engine(engine)
    print(f"recover_baseline  {datetime.now():%Y-%m-%d %H:%M}  (read-only)")
    s = Session(engine, autoflush=False)
    guard_session(s)
    try:
        batches = active_batches(s)
        parent, _ = find_family(s, args.children, args.family)
        if parent is None:
            return 1
        results = per_server(s, parent, not args.no_vsphere)
        plan(s, parent, results, batches)
    finally:
        s.rollback()
        s.close()
        for p in _providers.values():
            p.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
