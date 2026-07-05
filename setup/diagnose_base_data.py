#!/usr/bin/env python3
"""Diagnose WHICH base dataset a compare / grouped-test run is using, and
whether it matches the run's own test window.  READ-ONLY.

Background
----------
A compare run shows two things per (server, load_profile, cycle):
  * "System (base)" — read from snapshot_profile_data, keyed ONLY by
    (compare_snapshot_id, load_profile_id, cycle).  Stored via an UPSERT in
    baseline_orchestrator._do_storing, so there is exactly ONE base dataset
    per snapshot+LP+cycle: the LAST new_baseline run that wrote to that
    snapshot wins.  Duration is NOT part of the key.
  * "System (test)" — this run's own BaselineExecutionResult.

If you ran the base OS-level test twice on the SAME snapshot (e.g. a 15-min
run then a 2-hour run), the second overwrote the first, so the compare reads
the 2-hour base even though this run executed for 15 minutes.  The run still
knows its intended base via parent_run_id, but the base-data read ignores it.

What this prints (per target of the run)
-----------------------------------------
  §1  run + parent_run_id + compare_snapshot_id
  §2  base data ON the compare snapshot (what the compare ACTUALLY reads):
      per LP/cycle -> sample count + time span + source_snapshot_id
  §3  the PARENT run's OWN execution results (what parent_run_id measured):
      per LP/cycle -> sample count + time span
  §4  THIS run's OWN test execution results (the "System (test)" window)
  §5  verdict: does the snapshot base match the parent run?  Does the base
      window match the test window?  If not, points at the mismatch and, if
      it can find a shorter-window base elsewhere, names where it lives.

Usage (run from the repo root; paths resolve relative to results_dir):
    python setup/diagnose_base_data.py            # defaults to run 36
    python setup/diagnose_base_data.py 36
    python setup/diagnose_base_data.py 36 --db-url sqlite:///local_test.db
    python setup/diagnose_base_data.py 36 --results-dir /data/project/orchestrator/results
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))


# ---------------------------------------------------------------------------
# stats file helpers
# ---------------------------------------------------------------------------
def make_resolver(results_dir: str):
    """stats_path is stored relative to results_dir; try the likely bases."""
    bases = [
        Path("."),
        Path(results_dir),
        REPO / "orchestrator",
        REPO / "orchestrator" / results_dir,
        REPO,
    ]

    def resolve(path: str) -> Optional[Path]:
        if not path:
            return None
        p = Path(path)
        if p.is_absolute():
            return p if p.exists() else None
        for b in bases:
            cand = b / path
            if cand.exists():
                return cand
        return None

    return resolve


def stats_meta(path: str, resolve) -> Dict[str, Any]:
    """Return {n, span_s, t_first, t_last} for a stats JSON, or an error marker."""
    p = resolve(path)
    if p is None:
        return {"exists": False, "path": path}
    try:
        data = json.loads(p.read_text())
    except (OSError, json.JSONDecodeError) as e:
        return {"exists": True, "error": str(e), "path": str(p)}
    samples = data.get("samples") or []
    els = [s.get("elapsed_sec", 0.0) for s in samples if s.get("elapsed_sec") is not None]
    return {
        "exists": True,
        "path": str(p),
        "n": len(samples),
        "t_first": min(els) if els else None,
        "t_last": max(els) if els else None,
        "span_s": (max(els) - min(els)) if els else None,
    }


def fmt_meta(m: Dict[str, Any]) -> str:
    if not m.get("exists"):
        return f"FILE MISSING ({m['path']})"
    if m.get("error"):
        return f"UNREADABLE ({m['error']})"
    span = m.get("span_s")
    span_txt = f"{span:.0f}s (~{span/60:.1f} min)" if span is not None else "n/a"
    return f"samples={m['n']:<6} span={span_txt:<18} last_elapsed={m.get('t_last')}"


# ---------------------------------------------------------------------------
def diagnose(session, run_id: int, resolve, os_runs: Optional[List[int]] = None) -> int:
    from orchestrator.models.orm import (  # noqa: E402
        BaselineTestRunORM, BaselineTestRunTargetORM,
        BaselineExecutionResultORM, SnapshotProfileDataORM,
        SnapshotORM, LoadProfileORM, ServerORM,
    )
    os_runs = os_runs or []

    run = session.get(BaselineTestRunORM, run_id)
    if run is None:
        print(f"run #{run_id} not found")
        return 1

    lp_name = {lp.id: lp.name for lp in session.query(LoadProfileORM).all()}
    srv_name = {s.id: s.hostname for s in session.query(ServerORM).all()}

    def key(server_id, lp_id, cycle):
        return f"{srv_name.get(server_id, server_id)} / {lp_name.get(lp_id, lp_id)} / cyc{cycle}"

    print("=" * 78)
    print(f"§1  RUN #{run.id}  name={run.name!r}")
    print(f"    test_type      = {run.test_type.value if run.test_type else None}")
    print(f"    parent_run_id  = {run.parent_run_id}  "
          "(the OS baseline this compare should use as its base)")
    parent = session.get(BaselineTestRunORM, run.parent_run_id) if run.parent_run_id else None
    if parent:
        print(f"    parent run     = #{parent.id} {parent.name!r} "
              f"type={parent.test_type.value if parent.test_type else None}")

    targets = (session.query(BaselineTestRunTargetORM)
               .filter(BaselineTestRunTargetORM.baseline_test_run_id == run_id).all())
    if not targets:
        print("    (no targets)")
        return 1

    findings: List[str] = []

    for t in targets:
        snap = session.get(SnapshotORM, t.compare_snapshot_id) if t.compare_snapshot_id else None
        print("\n" + "-" * 78)
        print(f"TARGET server={srv_name.get(t.target_id, t.target_id)} "
              f"compare_snapshot_id={t.compare_snapshot_id} "
              f"({snap.name if snap else '—'})")

        # §2 base data currently ON the compare snapshot
        print("\n  §2  BASE DATA ON THE COMPARE SNAPSHOT  (what the compare READS):")
        base_rows = []
        if t.compare_snapshot_id:
            base_rows = (session.query(SnapshotProfileDataORM)
                         .filter(SnapshotProfileDataORM.snapshot_id == t.compare_snapshot_id)
                         .order_by(SnapshotProfileDataORM.load_profile_id,
                                   SnapshotProfileDataORM.cycle).all())
        base_meta_by_key: Dict[str, Dict[str, Any]] = {}
        if not base_rows:
            print("      (none — snapshot has no stored profile data)")
        for r in base_rows:
            m = stats_meta(r.stats_data, resolve)
            base_meta_by_key[key(t.target_id, r.load_profile_id, r.cycle)] = m
            print(f"      {key(t.target_id, r.load_profile_id, r.cycle):40} "
                  f"src_snap={r.source_snapshot_id}  {fmt_meta(m)}")

        # §3 the PARENT run's OWN execution results
        print("\n  §3  PARENT RUN'S OWN EXECUTION RESULTS  (parent_run_id, the intended base):")
        parent_meta_by_key: Dict[str, Dict[str, Any]] = {}
        if run.parent_run_id:
            prows = (session.query(BaselineExecutionResultORM)
                     .filter(BaselineExecutionResultORM.baseline_test_run_id == run.parent_run_id,
                             BaselineExecutionResultORM.server_id == t.target_id)
                     .order_by(BaselineExecutionResultORM.load_profile_id,
                               BaselineExecutionResultORM.cycle).all())
            if not prows:
                print("      (parent run has no execution results for this server)")
            for e in prows:
                m = stats_meta(e.stats_path, resolve)
                parent_meta_by_key[key(t.target_id, e.load_profile_id, e.cycle)] = m
                print(f"      {key(t.target_id, e.load_profile_id, e.cycle):40} {fmt_meta(m)}")
        else:
            print("      (run has no parent_run_id)")

        # §3b reference OS-level runs (e.g. the 15-min and 2-hr base tests)
        # so we can see WHICH one the snapshot base data matches.
        os_meta_by_run: Dict[int, Dict[str, Dict[str, Any]]] = {}
        if os_runs:
            print("\n  §3b REFERENCE OS-LEVEL RUNS  (identify which one the snapshot base matches):")
            for orid in os_runs:
                orun = session.get(BaselineTestRunORM, orid)
                label = f"#{orid} {orun.name!r}" if orun else f"#{orid} (not found)"
                print(f"      OS run {label}:")
                erows = (session.query(BaselineExecutionResultORM)
                         .filter(BaselineExecutionResultORM.baseline_test_run_id == orid,
                                 BaselineExecutionResultORM.server_id == t.target_id)
                         .order_by(BaselineExecutionResultORM.load_profile_id,
                                   BaselineExecutionResultORM.cycle).all())
                mk: Dict[str, Dict[str, Any]] = {}
                if not erows:
                    print("        (no execution results for this server)")
                for e in erows:
                    m = stats_meta(e.stats_path, resolve)
                    mk[key(t.target_id, e.load_profile_id, e.cycle)] = m
                    print(f"        {key(t.target_id, e.load_profile_id, e.cycle):38} {fmt_meta(m)}")
                os_meta_by_run[orid] = mk

        # §4 THIS run's own test execution results
        print("\n  §4  THIS RUN'S OWN TEST EXECUTION RESULTS  (the 'System (test)' window):")
        test_meta_by_key: Dict[str, Dict[str, Any]] = {}
        trows = (session.query(BaselineExecutionResultORM)
                 .filter(BaselineExecutionResultORM.baseline_test_run_id == run_id,
                         BaselineExecutionResultORM.server_id == t.target_id)
                 .order_by(BaselineExecutionResultORM.load_profile_id,
                           BaselineExecutionResultORM.cycle).all())
        for e in trows:
            m = stats_meta(e.stats_path, resolve)
            test_meta_by_key[key(t.target_id, e.load_profile_id, e.cycle)] = m
            print(f"      {key(t.target_id, e.load_profile_id, e.cycle):40} {fmt_meta(m)}")

        # §5 per-key verdict
        print("\n  §5  VERDICT (per server/LP/cycle):")
        for k in sorted(set(base_meta_by_key) | set(parent_meta_by_key) | set(test_meta_by_key)):
            b = base_meta_by_key.get(k, {})
            p = parent_meta_by_key.get(k, {})
            ts = test_meta_by_key.get(k, {})
            bn, pn, tn = b.get("n"), p.get("n"), ts.get("n")
            msgs = []
            if bn is not None and tn:
                ratio = bn / tn if tn else 0
                if ratio >= 1.5 or ratio <= 0.67:
                    msgs.append(f"BASE≠TEST window (base {bn} vs test {tn} samples, {ratio:.1f}x)")
            if bn is not None and pn is not None and bn != pn:
                msgs.append(f"snapshot-base ({bn}) != parent-run ({pn}) "
                            "=> snapshot was written by a DIFFERENT run (overwrite)")
            if pn is not None and tn and abs(pn - tn) <= max(3, 0.05 * tn):
                msgs.append(f"parent-run ({pn}) ~matches test ({tn}) "
                            "=> reading base from parent_run_id would FIX it")
            # Which reference OS run does the snapshot base match?
            if bn is not None and os_meta_by_run:
                for orid, mk in os_meta_by_run.items():
                    on = mk.get(k, {}).get("n")
                    if on is not None and abs(on - bn) <= max(3, 0.05 * bn):
                        msgs.append(f"snapshot-base matches OS run #{orid} ({on} samples)")
            verdict = "  ||  ".join(msgs) if msgs else "ok (base ~ test window)"
            print(f"      {k:40} base={bn} parent={pn} test={tn}  -> {verdict}")
            if msgs:
                findings.append(f"{k}: {verdict}")

    print("\n" + "=" * 78)
    print("# SUMMARY")
    if findings:
        print(f"  {len(findings)} mismatch finding(s):")
        for f in findings:
            print(f"    - {f}")
        print("\n  If 'snapshot-base != parent-run' AND 'parent-run ~ test': the base data\n"
              "  on the snapshot was overwritten by a later/other new_baseline run; the\n"
              "  correct base still lives under parent_run_id's own execution results.\n"
              "  Fix direction: read 'System (base)' from parent_run_id's BaselineExecutionResult\n"
              "  instead of snapshot_profile_data (keyed by snapshot only).")
    else:
        print("  No base/test window mismatch detected for this run.")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("run_id", type=int, nargs="?", default=36,
                   help="compare / grouped-test run id (default 36)")
    p.add_argument("--config",
                   default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    p.add_argument("--db-url", default=None)
    p.add_argument("--results-dir", default=None,
                   help="override results_dir for stats-file resolution")
    p.add_argument("--os-runs", default=None,
                   help="comma-separated OS-level run ids to cross-reference, "
                        "e.g. --os-runs 17,24 (the 15-min and 2-hr base tests)")
    args = p.parse_args()

    os_runs = None
    if args.os_runs:
        os_runs = [int(x) for x in args.os_runs.split(",") if x.strip()]

    from sqlalchemy import create_engine  # noqa: E402
    from sqlalchemy.orm import Session  # noqa: E402
    from orchestrator.config.settings import load_config  # noqa: E402

    cfg = None
    if args.db_url:
        url = args.db_url
    else:
        cfg = load_config(args.config)
        url = cfg.database.url
    results_dir = args.results_dir or (cfg.results_dir if cfg else "results")
    resolve = make_resolver(results_dir)

    print(f"# DB          = {url.split('@')[-1] if '@' in url else url}")
    print(f"# results_dir = {results_dir}")
    print(f"# run_id      = {args.run_id}\n")

    engine = create_engine(url)
    with Session(engine) as session:
        return diagnose(session, args.run_id, resolve, os_runs)


if __name__ == "__main__":
    sys.exit(main())
