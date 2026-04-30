#!/usr/bin/env python3
"""Dump every BaselineTestRunORM row in the DB as a flat table.

No filters, no UI hierarchy, no joins hidden — every row that exists
in baseline_test_runs is printed, plus the TestBatchORM rows side-by-
side, so you can spot tests that the list page is failing to render.

Run:
    python setup/dump_all_tests.py
    python setup/dump_all_tests.py --lab MyLab
    python setup/dump_all_tests.py --since 2026-04-01
    python setup/dump_all_tests.py --csv out.csv
"""
from __future__ import annotations

import argparse
import csv
import sys
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "orchestrator" / "src"))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from orchestrator.config.settings import load_config  # noqa: E402
from orchestrator.models import orm as M  # noqa: E402,F401
from orchestrator.models.database import Base  # noqa: E402,F401


COLUMNS = [
    ("id",            6),
    ("created",       19),
    ("state",         14),
    ("test_type",     26),
    ("verdict",       8),
    ("lab",           14),
    ("scenario",      18),
    ("parent",        7),
    ("batch_id",      9),
    ("agent_set",     22),
    ("targets",       7),
    ("lps",           4),
    ("execs",         5),
    ("name",          40),
]


DEFAULT_CONFIG = REPO / "orchestrator" / "config" / "orchestrator.yaml"


def _session(config_path: str) -> Session:
    cfg = load_config(config_path)
    url = cfg.database.url if hasattr(cfg.database, "url") else cfg.database["url"]
    engine = create_engine(url)
    return sessionmaker(bind=engine)()


def _truncate(s, width):
    s = "" if s is None else str(s)
    return s if len(s) <= width else s[: width - 1] + "…"


def _row_to_cells(run, lab_name, scenario_name, batch_link, targets_n, lps_n, execs_n):
    return {
        "id":         run.id,
        "created":    run.created_at.strftime("%Y-%m-%d %H:%M:%S") if run.created_at else "",
        "state":      run.state.value if run.state else "",
        "test_type":  run.test_type.value if run.test_type else "",
        "verdict":    run.verdict.value if run.verdict else "",
        "lab":        lab_name or "",
        "scenario":   scenario_name or "",
        "parent":     run.parent_run_id or "",
        "batch_id":   batch_link.batch_id if batch_link else "",
        "agent_set":  batch_link.agent_set_name if batch_link else "",
        "targets":    targets_n,
        "lps":        lps_n,
        "execs":      execs_n,
        "name":       run.name or "",
    }


def dump_runs(session: Session, lab_filter: str | None, since: datetime | None,
              csv_path: Path | None) -> None:
    q = session.query(M.BaselineTestRunORM)
    if since:
        q = q.filter(M.BaselineTestRunORM.created_at >= since)
    runs = q.order_by(M.BaselineTestRunORM.id.asc()).all()

    # Pre-fetch every join so we don't N+1.
    labs = {l.id: l.name for l in session.query(M.LabORM).all()}
    scenarios = {s.id: s.name for s in session.query(M.ScenarioORM).all()}
    child_links = {c.baseline_test_run_id: c
                   for c in session.query(M.TestBatchChildRunORM).all()}
    target_counts: dict[int, int] = {}
    for t in session.query(M.BaselineTestRunTargetORM).all():
        target_counts[t.baseline_test_run_id] = target_counts.get(t.baseline_test_run_id, 0) + 1
    lp_counts: dict[int, int] = {}
    for l in session.query(M.BaselineTestRunLoadProfileORM).all():
        lp_counts[l.baseline_test_run_id] = lp_counts.get(l.baseline_test_run_id, 0) + 1
    exec_counts: dict[int, int] = {}
    for e in session.query(M.BaselineExecutionResultORM).all():
        exec_counts[e.baseline_test_run_id] = exec_counts.get(e.baseline_test_run_id, 0) + 1

    rows = []
    for r in runs:
        lab = labs.get(r.lab_id)
        if lab_filter and lab != lab_filter:
            continue
        scn = scenarios.get(r.scenario_id)
        cells = _row_to_cells(
            r, lab, scn, child_links.get(r.id),
            target_counts.get(r.id, 0),
            lp_counts.get(r.id, 0),
            exec_counts.get(r.id, 0),
        )
        rows.append(cells)

    # Header
    print("=" * 200)
    print(f"BaselineTestRunORM rows: {len(rows)}"
          f"{f' (lab={lab_filter})' if lab_filter else ''}"
          f"{f' (since={since.date()})' if since else ''}")
    print("=" * 200)
    header = " | ".join(f"{name:<{w}}" for name, w in COLUMNS)
    print(header)
    print("-" * len(header))
    for cells in rows:
        line = " | ".join(f"{_truncate(cells[name], w):<{w}}" for name, w in COLUMNS)
        print(line)

    # Summary tallies
    print()
    print("-- Counts by state --")
    by_state: dict[str, int] = {}
    for r in rows:
        by_state[r["state"]] = by_state.get(r["state"], 0) + 1
    for k in sorted(by_state):
        print(f"  {k:<20} {by_state[k]}")
    print()
    print("-- Counts by test_type --")
    by_type: dict[str, int] = {}
    for r in rows:
        by_type[r["test_type"]] = by_type.get(r["test_type"], 0) + 1
    for k in sorted(by_type):
        print(f"  {k:<30} {by_type[k]}")

    # Test batches alongside (a missing run could be a batch with no child runs yet)
    print()
    print("=" * 200)
    print("TestBatchORM rows (grouped tests):")
    print("=" * 200)
    bcols = [("id", 5), ("created", 19), ("status", 14), ("lab", 14),
             ("os_parent", 10), ("name", 40), ("os_baseline_snapshot", 32),
             ("servers", 8), ("agent_sets", 12), ("child_runs", 10)]
    bheader = " | ".join(f"{n:<{w}}" for n, w in bcols)
    print(bheader)
    print("-" * len(bheader))
    children_per_batch: dict[int, int] = {}
    for c in child_links.values():
        children_per_batch[c.batch_id] = children_per_batch.get(c.batch_id, 0) + 1
    for b in session.query(M.TestBatchORM).order_by(M.TestBatchORM.id.asc()).all():
        lab = labs.get(b.lab_id)
        if lab_filter and lab != lab_filter:
            continue
        if since and b.created_at and b.created_at < since:
            continue
        cells = {
            "id": b.id,
            "created": b.created_at.strftime("%Y-%m-%d %H:%M:%S") if b.created_at else "",
            "status": b.status if hasattr(b, "status") else "",
            "lab": lab or "",
            "os_parent": b.os_parent_test_id or "",
            "name": b.name or "",
            "os_baseline_snapshot": b.os_baseline_snapshot_name or "",
            "servers": len(b.server_ids or []),
            "agent_sets": len(b.agent_set_ids or []),
            "child_runs": children_per_batch.get(b.id, 0),
        }
        line = " | ".join(f"{_truncate(cells[n], w):<{w}}" for n, w in bcols)
        print(line)

    if csv_path:
        with csv_path.open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=[c[0] for c in COLUMNS])
            writer.writeheader()
            writer.writerows(rows)
        print(f"\nCSV written: {csv_path}")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--lab", help="Filter to a single lab name")
    ap.add_argument("--since", help="Only rows created on/after YYYY-MM-DD")
    ap.add_argument("--csv", type=Path, help="Also write rows as CSV")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG),
                    help="Path to orchestrator.yaml")
    args = ap.parse_args()

    since = datetime.strptime(args.since, "%Y-%m-%d") if args.since else None
    session = _session(args.config)
    try:
        dump_runs(session, args.lab, since, args.csv)
    finally:
        session.close()


if __name__ == "__main__":
    main()
