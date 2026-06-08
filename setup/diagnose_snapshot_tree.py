#!/usr/bin/env python3
r"""Diagnose a server's snapshot tree — why extra ROOT snapshots accumulate and
break tools that expect "exactly one root = the OS baseline".

Background: Phase A of a grouped test takes a per-(batch x agent_set) snapshot.
Those are meant to be CHILDREN of the OS baseline. The UI 'clean snapshot'
precheck (test_batch_precheck Rule 4) only removes NON-root snapshots, so any
that end up at ROOT level (parent_id IS NULL) are never cleaned and pile up —
e.g. verify_agent_installer's resolve_os_snapshot then sees N roots and fails.

This script gives the clean picture:
  • DB side: every snapshot for the server (id, name, parent, archived,
    provider id, created), the reconstructed tree, every ROOT classified as
    OS-baseline vs leftover/orphan, and what each snapshot is REFERENCED by
    (so you know what deleting one would break).
  • Hypervisor side (--hypervisor): the live snapshot tree from the provider,
    cross-checked against the DB. The key signal: a DB row that is ROOT
    (parent_id NULL) but whose hypervisor snapshot HAS a parent => sync_tree
    orphaned it (the root cause of the accumulation). Also flags DB rows missing
    on the hypervisor (should be archived) and hypervisor snapshots missing from
    the DB (un-synced).

READ-ONLY: no DB writes, no snapshot create/delete/revert.

    python setup/diagnose_snapshot_tree.py --server-name s4wl2tstapp0008
    python setup/diagnose_snapshot_tree.py --server-id 11 --hypervisor
"""
from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))

from sqlalchemy import create_engine                                  # noqa: E402
from sqlalchemy.orm import Session                                    # noqa: E402

from orchestrator.config.settings import load_config                 # noqa: E402
from orchestrator.models.orm import (                                # noqa: E402
    BaselineTestRunTargetORM,
    LabORM,
    ServerORM,
    SnapshotORM,
    TestBatchServerSnapshotStatusORM,
)


def _section(title: str) -> None:
    print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")


def _row(*cols, widths=(6, 40, 8, 9, 22, 20)) -> None:
    cells = []
    for c, w in zip(cols, widths):
        s = "" if c is None else str(c)
        cells.append(s[:w].ljust(w))
    print("  " + " ".join(cells))


# ---------------------------------------------------------------------------
# Reference map — what points at each snapshot id
# ---------------------------------------------------------------------------
def build_reference_map(session, server) -> Dict[int, List[str]]:
    refs: Dict[int, List[str]] = defaultdict(list)
    if getattr(server, "root_snapshot_id", None):
        refs[server.root_snapshot_id].append("server.root_snapshot_id (OS baseline)")
    if getattr(server, "clean_snapshot_id", None):
        refs[server.clean_snapshot_id].append("server.clean_snapshot_id")

    for t in (session.query(BaselineTestRunTargetORM)
              .filter(BaselineTestRunTargetORM.target_id == server.id).all()):
        for fld in ("test_snapshot_id", "compare_snapshot_id", "prev_run_snapshot_id"):
            sid = getattr(t, fld, None)
            if sid:
                refs[sid].append(f"run #{t.baseline_test_run_id} target.{fld}")

    for s in (session.query(TestBatchServerSnapshotStatusORM)
              .filter(TestBatchServerSnapshotStatusORM.server_id == server.id).all()):
        if s.snapshot_id:
            refs[s.snapshot_id].append(
                f"batch #{s.batch_id}/set {s.agent_set_id} status.snapshot_id")
    return refs


# ---------------------------------------------------------------------------
# Tree print
# ---------------------------------------------------------------------------
def print_tree(snaps: List[SnapshotORM], refs: Dict[int, List[str]],
               server) -> None:
    children: Dict[Optional[int], List[SnapshotORM]] = defaultdict(list)
    for s in snaps:
        children[s.parent_id].append(s)
    by_id = {s.id: s for s in snaps}
    os_id = getattr(server, "root_snapshot_id", None)

    def label(s: SnapshotORM) -> str:
        tags = []
        if s.id == os_id:
            tags.append("OS-BASELINE")
        if s.is_archived:
            tags.append("archived")
        if refs.get(s.id):
            tags.append(f"{len(refs[s.id])} ref(s)")
        suffix = ("  [" + ", ".join(tags) + "]") if tags else ""
        return f"#{s.id} {s.name!r}{suffix}"

    def walk(node: SnapshotORM, depth: int) -> None:
        print("  " + "    " * depth + "└─ " + label(node))
        for c in sorted(children.get(node.id, []), key=lambda x: x.id):
            walk(c, depth + 1)

    roots = sorted(children.get(None, []), key=lambda x: x.id)
    for r in roots:
        walk(r, 0)
    # orphans whose parent_id points to a missing/other-server snapshot
    orphan_parents = [s for s in snaps
                      if s.parent_id is not None and s.parent_id not in by_id]
    if orphan_parents:
        print("\n  (parent_id points outside this server's snapshot set:)")
        for s in orphan_parents:
            print(f"    {label(s)}  parent_id={s.parent_id} (not found here)")


# ---------------------------------------------------------------------------
# Hypervisor comparison
# ---------------------------------------------------------------------------
def compare_hypervisor(session, server, snaps, cfg, args) -> None:
    _section("Hypervisor vs DB comparison")
    from orchestrator.config.credentials import CredentialsStore
    from orchestrator.infra.hypervisor import create_hypervisor_provider

    lab = session.get(LabORM, server.lab_id)
    cred_path = args.credentials or str(REPO / "orchestrator" / "config" / "credentials.json")
    credentials = CredentialsStore(cred_path)
    hyp_cred = credentials.get_hypervisor_credential(lab.hypervisor_type.value)
    provider = create_hypervisor_provider(
        hypervisor_type=lab.hypervisor_type.value,
        url=lab.hypervisor_manager_url, port=lab.hypervisor_manager_port,
        credential=hyp_cred,
    )
    hyp = provider.list_snapshots(server.server_infra_ref)
    hyp_by_pid = {h.id: h for h in hyp}
    print(f"  hypervisor reports {len(hyp)} snapshot(s) for {server.hostname}")

    db_by_pid = {s.provider_snapshot_id: s for s in snaps if s.provider_snapshot_id}

    orphaned = []   # DB root but hypervisor has a parent  => the sync bug
    stale = []      # DB live but missing on hypervisor    => should be archived
    for s in snaps:
        h = hyp_by_pid.get(s.provider_snapshot_id)
        if h is None:
            if not s.is_archived:
                stale.append(s)
            continue
        # hypervisor parent -> DB id
        hyp_parent_db = db_by_pid.get(h.parent) if h.parent else None
        if s.parent_id is None and h.parent:
            orphaned.append((s, h, hyp_parent_db))

    unsynced = [h for h in hyp if h.id not in db_by_pid]

    if orphaned:
        print("\n  [ROOT-CAUSE] DB shows these as ROOT but the hypervisor gives "
              "them a PARENT — sync_tree orphaned them (parent_id -> NULL):")
        for s, h, pdb in orphaned:
            pdb_txt = (f"DB #{pdb.id} {pdb.name!r}" if pdb is not None
                       else f"pid={h.parent} (no DB row)")
            print(f"    DB #{s.id} {s.name!r}  hyp parent={pdb_txt}")
    else:
        print("\n  No DB-root/hyp-child orphaning detected.")

    if stale:
        print("\n  [STALE] live in DB but NOT on hypervisor (should be archived):")
        for s in stale:
            print(f"    DB #{s.id} {s.name!r} pid={s.provider_snapshot_id}")
    if unsynced:
        print("\n  [UNSYNCED] on hypervisor but NOT in DB:")
        for h in unsynced:
            print(f"    pid={h.id} name={h.name!r} parent={h.parent}")
    if not (stale or unsynced):
        print("  DB and hypervisor membership are otherwise consistent.")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--server-name", default="s4wl2tstapp0008")
    p.add_argument("--server-id", type=int, default=None)
    p.add_argument("--hypervisor", action="store_true",
                   help="also query the live hypervisor tree and cross-check")
    p.add_argument("--config",
                   default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    p.add_argument("--db-url", default=None)
    p.add_argument("--credentials", default=None)
    args = p.parse_args()

    cfg = load_config(args.config)
    db_url = args.db_url or cfg.database.url
    print(f"# config: {Path(args.config).resolve()}")
    print(f"# db url: {db_url}")

    engine = create_engine(db_url)
    with Session(engine) as session:
        if args.server_id is not None:
            server = session.get(ServerORM, args.server_id)
        else:
            server = (session.query(ServerORM)
                      .filter(ServerORM.hostname == args.server_name).first())
        if server is None:
            print("Server not found.")
            return 1

        _section(f"Snapshot tree — {server.hostname} (id={server.id})")
        print(f"  server.root_snapshot_id  = {getattr(server, 'root_snapshot_id', None)} "
              "(canonical OS baseline)")
        print(f"  server.clean_snapshot_id = {getattr(server, 'clean_snapshot_id', None)}")

        snaps = (session.query(SnapshotORM)
                 .filter(SnapshotORM.server_id == server.id)
                 .order_by(SnapshotORM.id).all())
        if not snaps:
            print("  No snapshots for this server.")
            return 0
        refs = build_reference_map(session, server)

        _section(f"All snapshots ({len(snaps)})")
        _row("id", "name", "parent", "archived", "provider_id", "created")
        _row("--", "----", "------", "--------", "-----------", "-------")
        for s in snaps:
            _row(s.id, s.name, s.parent_id, "yes" if s.is_archived else "no",
                 s.provider_snapshot_id, str(s.created_at)[:19])

        _section("Reconstructed DB tree (roots first)")
        print_tree(snaps, refs, server)

        # Roots classification
        live_roots = [s for s in snaps if s.parent_id is None and not s.is_archived]
        arch_roots = [s for s in snaps if s.parent_id is None and s.is_archived]
        os_id = getattr(server, "root_snapshot_id", None)
        _section("Roots (parent_id IS NULL) — classification")
        print(f"  live roots: {len(live_roots)} | archived roots: {len(arch_roots)}")
        for s in live_roots:
            kind = ("OS BASELINE" if (s.id == os_id or (s.name or "").startswith("root-"))
                    else "LEFTOVER/ORPHAN")
            ref_txt = "; ".join(refs.get(s.id, [])) or "no references (safe to clean)"
            print(f"    #{s.id} {s.name!r}  -> {kind}")
            print(f"         referenced by: {ref_txt}")

        # Verdict
        _section("VERDICT")
        os_candidates = [s for s in live_roots
                         if s.id == os_id or (s.name or "").startswith("root-")]
        leftovers = [s for s in live_roots if s not in os_candidates]
        if len(live_roots) <= 1:
            print("  Exactly one (or zero) live root — tree is clean for the "
                  "verifier's purposes.")
        else:
            print(f"  {len(live_roots)} live roots — the OS baseline should be the "
                  "ONLY root. Likely OS baseline:")
            for s in os_candidates:
                print(f"     • #{s.id} {s.name!r}")
            print(f"  Leftover/orphaned roots ({len(leftovers)}) to clean up "
                  "(verify references above first):")
            for s in leftovers:
                print(f"     • #{s.id} {s.name!r}  "
                      f"({'referenced — re-parent, do not delete' if refs.get(s.id) else 'unreferenced'})")
            print("\n  Run with --hypervisor to confirm whether these are "
                  "sync_tree orphans (hyp parent exists) vs genuinely rootless.")

        if args.hypervisor:
            try:
                compare_hypervisor(session, server, snaps, cfg, args)
            except Exception as e:
                _section("Hypervisor comparison FAILED")
                print(f"  {e}")

    print("\nDone.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
