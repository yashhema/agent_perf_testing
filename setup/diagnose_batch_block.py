#!/usr/bin/env python3
r"""Diagnose why a Grouped Test (test batch) submission is blocked.

Covers the two precheck failures seen together:
  * Rule 1  "snapshot ... is not a root snapshot (parent_id=N)"
  * Rule 3  "N active batch(es) already own one or more of the selected servers"

Sections:
  A. ACTIVE BATCHES  - every batch the precheck treats as owning servers
     (pending / generating_snapshots / creating_tests / ready / running), with
     snapshot-slot + child-run state and a verdict on WHY it is still
     non-terminal. None of these show on the admin dashboard, which only
     counts test_runs + baseline_test_runs.
  B. RECENTLY EXECUTED TESTS - runs that actually started, newest first, with
     the OS-baseline snapshot each target used (new_baseline -> test snapshot,
     compare -> compare snapshot) and whether that snapshot is a root.
  C. PER-SERVER BASELINE - for each server, the OS baseline used by its most
     recently executed test, its ancestor chain, and which OS parent tests
     point at it (i.e. which parent to pick for the next Grouped Test).

READ-ONLY: no DB writes, no hypervisor calls.

    python setup/diagnose_batch_block.py
    python setup/diagnose_batch_block.py --server-ids 7 9 11 --recent 15
"""
from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "orchestrator" / "src"))

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _readonly_guard import guard_engine, guard_session              # noqa: E402
from sqlalchemy import create_engine                                  # noqa: E402
from sqlalchemy.orm import Session                                    # noqa: E402

from orchestrator.config.settings import load_config                 # noqa: E402
from orchestrator.models.orm import (                                # noqa: E402
    BaselineTestRunORM,
    BaselineTestRunTargetORM,
    ServerORM,
    SnapshotORM,
    TestBatchChildRunORM,
    TestBatchORM,
    TestBatchServerSnapshotStatusORM,
)

# Must match test_batch_precheck._NON_TERMINAL_BATCH_STATUSES
NON_TERMINAL = ["pending", "generating_snapshots", "creating_tests", "ready", "running"]
# What app.py startup recovery fails on restart (pending/ready are NOT covered)
RESTART_RECOVERED = {"generating_snapshots", "creating_tests", "running"}


def _v(x):
    return getattr(x, "value", x)


def _section(title: str) -> None:
    print(f"\n{'=' * 90}\n{title}\n{'=' * 90}")


def _age(ts) -> str:
    if not ts:
        return "-"
    d = datetime.utcnow() - ts
    h = d.total_seconds() / 3600
    return f"{ts:%Y-%m-%d %H:%M} ({h:.1f}h ago)" if h < 72 else f"{ts:%Y-%m-%d %H:%M} ({h / 24:.1f}d ago)"


def _snap_desc(session, sid, server=None) -> str:
    if not sid:
        return "None"
    s = session.get(SnapshotORM, sid)
    if s is None:
        return f"#{sid} <MISSING ROW>"
    flags = []
    flags.append("ROOT" if s.parent_id is None else f"child-of #{s.parent_id}")
    if s.is_archived:
        flags.append("ARCHIVED")
    srv = server or session.get(ServerORM, s.server_id)
    if srv is not None:
        if srv.id != s.server_id:
            flags.append(f"WRONG-SERVER(server_id={s.server_id})")
        if srv.root_snapshot_id == s.id:
            flags.append("= server.root_snapshot_id")
    return f"#{s.id} '{s.name}' [{', '.join(flags)}]"


def _chain(session, sid) -> str:
    parts, seen = [], set()
    while sid and sid not in seen:
        seen.add(sid)
        s = session.get(SnapshotORM, sid)
        if s is None:
            parts.append(f"#{sid}<missing>")
            break
        parts.append(f"#{s.id} '{s.name}'{' (archived)' if s.is_archived else ''}")
        sid = s.parent_id
    return "  <-  ".join(parts)


def _os_baseline_snapshot_id(run, target):
    """Snapshot that represents the clean OS baseline for this target."""
    if _v(run.test_type) == "new_baseline":
        return target.test_snapshot_id
    return target.compare_snapshot_id


# ---------------------------------------------------------------------------
# A. Active batches
# ---------------------------------------------------------------------------
def section_active_batches(session, host):
    _section("A. ACTIVE (NON-TERMINAL) BATCHES — what precheck Rule 3 sees")
    batches = (session.query(TestBatchORM)
               .filter(TestBatchORM.status.in_(NON_TERMINAL))
               .order_by(TestBatchORM.id).all())
    if not batches:
        print("  none — Rule 3 should not fire. If it still does, the UI is talking to a different DB.")
        return []

    for b in batches:
        print(f"\n  Batch B{b.id} '{b.name}'  status={b.status}")
        print(f"    created={_age(b.created_at)}  started={_age(b.started_at)}  completed={_age(b.completed_at)}")
        srv_list = [str(sid) + ":" + host.get(sid, "?") for sid in (b.server_ids or [])]
        print(f"    servers={srv_list}")
        print(f"    agent_set_ids={b.agent_set_ids}  os_parent_test_id={b.os_parent_test_id}")
        if b.failure_reason:
            print(f"    failure_reason={b.failure_reason}")

        slots = (session.query(TestBatchServerSnapshotStatusORM)
                 .filter(TestBatchServerSnapshotStatusORM.batch_id == b.id).all())
        by_status = defaultdict(int)
        last_slot_activity = None
        for r in slots:
            by_status[r.status] += 1
            for ts in (r.started_at, r.completed_at):
                if ts and (last_slot_activity is None or ts > last_slot_activity):
                    last_slot_activity = ts
        print(f"    Phase A slots: {dict(by_status)}  last activity={_age(last_slot_activity)}")
        for r in slots:
            if r.snapshot_id:
                print(f"      server {r.server_id} set {r.agent_set_id}: {r.status} -> {_snap_desc(session, r.snapshot_id)}")

        links = (session.query(TestBatchChildRunORM)
                 .filter(TestBatchChildRunORM.batch_id == b.id)
                 .order_by(TestBatchChildRunORM.execution_order).all())
        child_states = []
        for ln in links:
            c = session.get(BaselineTestRunORM, ln.baseline_test_run_id)
            st = _v(c.state) if c else "<missing>"
            child_states.append(st)
            print(f"    child #{ln.execution_order}: run {ln.baseline_test_run_id} "
                  f"'{ln.agent_set_name}' state={st} started={_age(c.started_at if c else None)} "
                  f"completed={_age(c.completed_at if c else None)}")

        # Verdict
        reasons = []
        if b.status not in RESTART_RECOVERED:
            reasons.append(f"'{b.status}' is NOT cleaned by orchestrator restart recovery (app.py) — stays forever")
        if b.status == "pending" and not b.started_at:
            reasons.append("Phase A worker never started (thread lost, e.g. orchestrator restarted right after submit)")
        if b.status == "creating_tests":
            reasons.append("Phase A done; waiting for someone to click 'Create Tests' (Phase B is manual)")
        if b.status == "ready":
            if child_states and all(s == "created" for s in child_states):
                reasons.append("children created but batch never Run (Phase C is manual)")
            elif child_states:
                reasons.append("children were started OUTSIDE the batch (baseline-tests /start) — "
                               "that path never updates batch.status, so it stays 'ready'")
        if b.status == "running" and child_states and all(
                s in ("completed", "failed", "cancelled") for s in child_states):
            reasons.append("all children terminal but batch still 'running' — Phase C thread died")
        if b.status in ("generating_snapshots", "running") and last_slot_activity is None and not any(
                s not in ("created", "completed", "failed", "cancelled") for s in child_states):
            reasons.append("no live activity found — worker is probably gone")
        live_children = [s for s in child_states if s not in ("created", "completed", "failed", "cancelled")]
        if live_children:
            reasons.append(f"child run(s) genuinely in progress: {live_children} — do NOT cancel blindly")
        print("    VERDICT: " + ("; ".join(reasons) if reasons else "looks genuinely active"))
    return batches


# ---------------------------------------------------------------------------
# B. Recently executed tests
# ---------------------------------------------------------------------------
def section_recent_runs(session, host, server_filter, limit):
    _section(f"B. RECENTLY EXECUTED TESTS (started_at set, newest {limit})")
    q = (session.query(BaselineTestRunORM)
         .filter(BaselineTestRunORM.started_at.isnot(None))
         .order_by(BaselineTestRunORM.started_at.desc()))
    shown = 0
    latest_per_server = {}
    for run in q:
        targets = (session.query(BaselineTestRunTargetORM)
                   .filter(BaselineTestRunTargetORM.baseline_test_run_id == run.id).all())
        if server_filter:
            targets = [t for t in targets if t.target_id in server_filter]
            if not targets:
                continue
        link = (session.query(TestBatchChildRunORM)
                .filter(TestBatchChildRunORM.baseline_test_run_id == run.id).first())
        for t in targets:
            latest_per_server.setdefault(t.target_id, (run, t))
        if shown >= limit:
            continue
        shown += 1
        print(f"\n  run {run.id} '{run.name}'  type={_v(run.test_type)} state={_v(run.state)} "
              f"parent_run={run.parent_run_id} batch={'B' + str(link.batch_id) if link else '-'}")
        print(f"    started={_age(run.started_at)}  completed={_age(run.completed_at)}")
        if run.error_message:
            print(f"    error={run.error_message[:200]}")
        for t in targets:
            srv = session.get(ServerORM, t.target_id)
            print(f"    target {t.target_id}:{host.get(t.target_id, '?')}")
            print(f"      test_snapshot    = {_snap_desc(session, t.test_snapshot_id, srv)}")
            print(f"      compare_snapshot = {_snap_desc(session, t.compare_snapshot_id, srv)}")
            print(f"      OS baseline used = {_snap_desc(session, _os_baseline_snapshot_id(run, t), srv)}")
    if shown == 0:
        print("  no executed runs found")
    return latest_per_server


# ---------------------------------------------------------------------------
# C. Per-server baseline recommendation
# ---------------------------------------------------------------------------
def section_per_server(session, host, latest_per_server, server_ids):
    _section("C. PER-SERVER OS BASELINE (from most recently executed test)")
    for sid in server_ids:
        srv = session.get(ServerORM, sid)
        if srv is None:
            continue
        print(f"\n  Server {sid}:{srv.hostname}  root_snapshot_id={srv.root_snapshot_id}")
        roots = (session.query(SnapshotORM)
                 .filter(SnapshotORM.server_id == sid, SnapshotORM.parent_id.is_(None),
                         SnapshotORM.is_archived == False).all())  # noqa: E712 (MSSQL rejects IS 0)
        print(f"    live ROOT snapshots: {[f'#{s.id} {s.name}' for s in roots]}")
        non_root = (session.query(SnapshotORM)
                    .filter(SnapshotORM.server_id == sid, SnapshotORM.parent_id.isnot(None)).count())
        print(f"    non-root snapshot rows (Rule 4, incl. archived): {non_root}")

        if sid not in latest_per_server:
            print("    no executed test found for this server")
            continue
        run, t = latest_per_server[sid]
        base_id = _os_baseline_snapshot_id(run, t)
        print(f"    last executed: run {run.id} '{run.name}' ({_v(run.test_type)}, {_v(run.state)}, {_age(run.started_at)})")
        print(f"    OS baseline it used: {_snap_desc(session, base_id, srv)}")
        print(f"    ancestry: {_chain(session, base_id)}")
        base = session.get(SnapshotORM, base_id) if base_id else None
        if base is not None and base.parent_id is not None:
            print(f"    !! Rule 1 will FAIL with this baseline: it has parent #{base.parent_id}. "
                  f"On vSphere it sits under that snapshot (sync_tree copies hypervisor parentage).")

        # Which completed OS parent tests use this snapshot for this server?
        parents = (session.query(BaselineTestRunORM)
                   .join(BaselineTestRunTargetORM,
                         BaselineTestRunTargetORM.baseline_test_run_id == BaselineTestRunORM.id)
                   .filter(BaselineTestRunORM.test_type == "new_baseline",
                           BaselineTestRunTargetORM.target_id == sid,
                           BaselineTestRunTargetORM.test_snapshot_id == base_id)
                   .order_by(BaselineTestRunORM.id.desc()).all())
        print(f"    OS parent tests on this baseline: "
              f"{[f'run {p.id} {p.name!r} ({_v(p.state)})' for p in parents] or 'none'}")


# ---------------------------------------------------------------------------
# --summary: few short lines meant to be re-typed by hand
# ---------------------------------------------------------------------------
def _batch_cause(session, b) -> str:
    links = (session.query(TestBatchChildRunORM)
             .filter(TestBatchChildRunORM.batch_id == b.id).all())
    states = []
    for ln in links:
        c = session.get(BaselineTestRunORM, ln.baseline_test_run_id)
        states.append(_v(c.state) if c else "missing")
    live = [s for s in states if s not in ("created", "completed", "failed", "cancelled")]
    if live:
        return "LIVE_CHILD"
    if b.status == "pending":
        return "NEVER_STARTED" if not b.started_at else "PENDING_RETRY"
    if b.status == "generating_snapshots":
        return "PHASE_A"
    if b.status == "creating_tests":
        return "WAIT_CREATE_TESTS"
    if b.status == "ready":
        return "WAIT_RUN" if all(s == "created" for s in states) else "CHILD_RUN_OUTSIDE"
    if b.status == "running":
        return "PHASE_C_DEAD" if states and all(
            s in ("completed", "failed", "cancelled") for s in states) else "RUNNING"
    return "OTHER"


def _short_date(ts) -> str:
    return f"{ts:%m-%d}" if ts else "-"


def print_summary(session, server_ids) -> None:
    batches = (session.query(TestBatchORM)
               .filter(TestBatchORM.status.in_(NON_TERMINAL))
               .order_by(TestBatchORM.id).all())
    print("\n--- TYPE THESE LINES BACK ---")
    if not batches:
        print("BATCH none")
    for b in batches:
        links = (session.query(TestBatchChildRunORM)
                 .filter(TestBatchChildRunORM.batch_id == b.id).all())
        done = 0
        for ln in links:
            c = session.get(BaselineTestRunORM, ln.baseline_test_run_id)
            if c and _v(c.state) == "completed":
                done += 1
        srv = ",".join(str(s) for s in (b.server_ids or []))
        print(f"BATCH B{b.id} {b.status} {_short_date(b.created_at)} srv={srv} "
              f"parent={b.os_parent_test_id} child={done}/{len(links)} cause={_batch_cause(session, b)}")

    # latest executed run per server
    latest = {}
    for run in (session.query(BaselineTestRunORM)
                .filter(BaselineTestRunORM.started_at.isnot(None))
                .order_by(BaselineTestRunORM.started_at.desc())):
        for t in run.targets:
            latest.setdefault(t.target_id, (run, t))
    ids = server_ids or sorted(latest.keys())

    for sid in ids:
        srv = session.get(ServerORM, sid)
        if srv is None:
            print(f"SRV {sid} notfound")
            continue
        if sid not in latest:
            print(f"SRV {sid} norun rootid={srv.root_snapshot_id}")
            continue
        run, t = latest[sid]
        base_id = _os_baseline_snapshot_id(run, t)
        base = session.get(SnapshotORM, base_id) if base_id else None
        if base is None:
            print(f"SRV {sid} run={run.id} base=missing")
            continue
        par = session.get(SnapshotORM, base.parent_id) if base.parent_id else None
        # Was base re-parented by a later snapshot sync? Evidence: a batch
        # Phase A snapshot on this server created after the base snapshot.
        later_batch = (session.query(TestBatchServerSnapshotStatusORM)
                       .filter(TestBatchServerSnapshotStatusORM.server_id == sid,
                               TestBatchServerSnapshotStatusORM.started_at > base.created_at)
                       .order_by(TestBatchServerSnapshotStatusORM.started_at).first())
        n_roots = (session.query(SnapshotORM)
                   .filter(SnapshotORM.server_id == sid, SnapshotORM.parent_id.is_(None),
                           SnapshotORM.is_archived == False).count())  # noqa: E712
        os_parents = (session.query(BaselineTestRunTargetORM.baseline_test_run_id)
                      .join(BaselineTestRunORM,
                            BaselineTestRunORM.id == BaselineTestRunTargetORM.baseline_test_run_id)
                      .filter(BaselineTestRunORM.test_type == "new_baseline",
                              BaselineTestRunTargetORM.target_id == sid,
                              BaselineTestRunTargetORM.test_snapshot_id == base.id).all())
        print(f"SRV {sid} run={run.id}{_v(run.test_type)[0].upper()}/{_v(run.state)[:4]} "
              f"base={base.id}({_short_date(base.created_at)}) "
              f"par={base.parent_id or 0}({_short_date(par.created_at) if par else '-'}"
              f"{',A' if par and par.is_archived else ''}) "
              f"rootid={srv.root_snapshot_id} roots={n_roots} "
              f"arch={'Y' if base.is_archived else 'N'} "
              f"laterB={'B' + str(later_batch.batch_id) if later_batch else '-'} "
              f"osp={','.join(str(r[0]) for r in os_parents) or '-'}")
    print("--- END ---")


def print_snaps(session, snap_ids, server_ids) -> None:
    """One short line per snapshot + per-server provider-id reuse check.

    SNAP <id> s=<server> pid=<vSphere SnapshotTree.id> c=<created> par=<id> arch=<Y/N>
         pd=<snapshot_profile_data rows> use=<runs using it as test/compare> name=<first 20>
    DUP  s=<server> pid=<pid> rows=<ids>   -> same vSphere id registered twice (id reuse)
    ROOTS s=<server> live=<n> ids=<first 8 ids>
    """
    from orchestrator.models.orm import SnapshotProfileDataORM
    print("\n--- TYPE THESE LINES BACK ---")
    for sid in snap_ids:
        s = session.get(SnapshotORM, sid)
        if s is None:
            print(f"SNAP {sid} GONE(row deleted)")
            continue
        pd = (session.query(SnapshotProfileDataORM)
              .filter(SnapshotProfileDataORM.snapshot_id == s.id).count())
        uses = (session.query(BaselineTestRunTargetORM.baseline_test_run_id)
                .filter((BaselineTestRunTargetORM.test_snapshot_id == s.id)
                        | (BaselineTestRunTargetORM.compare_snapshot_id == s.id)).all())
        use = ",".join(sorted({str(u[0]) for u in uses})) or "-"
        print(f"SNAP {s.id} s={s.server_id} pid={s.provider_snapshot_id} "
              f"c={s.created_at:%m-%d %H:%M} par={s.parent_id or 0} "
              f"arch={'Y' if s.is_archived else 'N'} pd={pd} use={use} name={s.name[:20]}")

    for srv_id in server_ids:
        rows = session.query(SnapshotORM).filter(SnapshotORM.server_id == srv_id).all()
        by_pid = defaultdict(list)
        for r in rows:
            by_pid[r.provider_snapshot_id].append(r.id)
        for pid, ids in by_pid.items():
            if len(ids) > 1:
                print(f"DUP s={srv_id} pid={pid} rows={','.join(map(str, sorted(ids)))}")
        live_roots = sorted(r.id for r in rows if r.parent_id is None and not r.is_archived)
        print(f"ROOTS s={srv_id} live={len(live_roots)} total_rows={len(rows)} "
              f"ids={','.join(map(str, live_roots[:8]))}")
    print("--- END ---")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--server-ids", type=int, nargs="*", default=None,
                   help="limit B/C to these servers (default: all target servers)")
    p.add_argument("--recent", type=int, default=10, help="executed runs to list in B")
    p.add_argument("--config", default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    p.add_argument("--db-url", default=None)
    p.add_argument("--summary", action="store_true",
                   help="print only a few short coded lines (easy to re-type)")
    p.add_argument("--snaps", type=int, nargs="+", default=None,
                   help="print one short line per snapshot id (+ DUP/ROOTS for --server-ids)")
    args = p.parse_args()

    cfg = load_config(args.config)
    db_url = args.db_url or cfg.database.url
    engine = create_engine(db_url)
    guard_engine(engine)
    with Session(engine, autoflush=False) as session:
        guard_session(session)
        if args.snaps:
            print_snaps(session, args.snaps, args.server_ids or [])
            return 0
        if args.summary:
            print_summary(session, args.server_ids)
            return 0
        print(f"# db url: {db_url}")
        host = {s.id: s.hostname for s in session.query(ServerORM).all()}
        section_active_batches(session, host)
        server_filter = set(args.server_ids) if args.server_ids else None
        latest = section_recent_runs(session, host, server_filter, args.recent)
        ids = args.server_ids or sorted(latest.keys())
        section_per_server(session, host, latest, ids)
    return 0


if __name__ == "__main__":
    sys.exit(main())
