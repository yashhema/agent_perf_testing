#!/usr/bin/env python3
"""Reprocess baseline-compare results for one or more BaselineTestRun ids
using the new pool-all-cycles logic, WITHOUT re-running the test.

Use case: a test ran under the old per-cycle code and is now sitting
with N noisy ComparisonResultORM rows (one per cycle, possibly with
disagreeing verdicts). Re-runs are expensive. This script replays the
comparison engine with all cycles' stats files concatenated into one
pool, replacing the old per-cycle rows with a single pooled row per
(target, load_profile, comparison_type).

Safe to run on a finished run; runs still 'executing' get skipped (no
phase results to compare yet, except for any cycles already saved —
those will be pooled but the row will be incomplete until the run
finishes and is re-processed).

Usage:
    python setup/reprocess_pooled_comparison.py 20 21
    python setup/reprocess_pooled_comparison.py 20 --dry-run

Behavior per run id:
    1. Find every (target, load_profile) the run has data for.
    2. Collect every PhaseExecutionResultORM with status='completed'
       — gather their stats_file_path + jmeter_jtl_path lists.
    3. Look up the compare_snapshot's stored baseline data.
    4. Delete existing ComparisonResultORM rows for this (run, target, lp,
       comparison_type) — confirm with --apply.
    5. Call ComparisonEngine.run_baseline_comparison with the pooled
       lists and cycle=0.
    6. Re-aggregate overall_verdict on the test run.
"""
from __future__ import annotations
import argparse
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ORCH_SRC = os.path.join(REPO_ROOT, "orchestrator", "src")
if ORCH_SRC not in sys.path:
    sys.path.insert(0, ORCH_SRC)


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("run_ids", nargs="+", type=int,
                   help="BaselineTestRun ids to reprocess")
    p.add_argument("--dry-run", action="store_true",
                   help="Print what would change without committing")
    args = p.parse_args()

    from pathlib import Path

    from orchestrator.config.settings import load_config
    from orchestrator.models.database import SessionLocal, init_db
    from orchestrator.models.enums import (
        BaselineTestState, BaselineTestType,
    )
    from orchestrator.models.orm import (
        BaselineExecutionResultORM,
        BaselineTestRunORM, BaselineTestRunTargetORM,
        BaselineTestRunLoadProfileORM,
        ComparisonResultORM, LoadProfileORM,
        ServerORM, SnapshotProfileDataORM,
    )
    from orchestrator.services.comparison import ComparisonEngine

    config_path = os.path.join(REPO_ROOT, "orchestrator", "config", "orchestrator.yaml")
    config = load_config(config_path)
    init_db(config.database.url)

    session = SessionLocal()
    try:
        # ComparisonEngine wants the same config object the orchestrator uses.
        # We pass the one we just loaded — it has results_dir on it.
        engine = ComparisonEngine(config)

        for run_id in args.run_ids:
            print(f"\n{'='*70}\n=== Run #{run_id}\n{'='*70}")
            run = session.get(BaselineTestRunORM, run_id)
            if run is None:
                print(f"  SKIP: run not found")
                continue
            if run.test_type == BaselineTestType.new_baseline:
                print(f"  SKIP: test_type=new_baseline (no comparison to run)")
                continue
            print(f"  state={run.state}  cycle_count={run.cycle_count}  "
                  f"parent={run.parent_run_id}")

            targets = (
                session.query(BaselineTestRunTargetORM)
                .filter(BaselineTestRunTargetORM.baseline_test_run_id == run.id)
                .all()
            )
            lp_links = (
                session.query(BaselineTestRunLoadProfileORM)
                .filter(BaselineTestRunLoadProfileORM.baseline_test_run_id == run.id)
                .all()
            )

            for tgt in targets:
                server = session.get(ServerORM, tgt.target_id)
                hostname = server.hostname if server else f"#{tgt.target_id}"
                print(f"\n  --- target {hostname} (server_id={tgt.target_id}) ---")
                if not tgt.compare_snapshot_id:
                    print(f"      SKIP: no compare_snapshot_id on target")
                    continue

                for lpl in lp_links:
                    lp = session.get(LoadProfileORM, lpl.load_profile_id)
                    lp_name = lp.name if lp else f"#{lpl.load_profile_id}"

                    # Baseline-compare runs store stats paths on
                    # BaselineExecutionResultORM (NOT PhaseExecutionResultORM
                    # — that's the legacy live-compare table).
                    rows = (
                        session.query(BaselineExecutionResultORM)
                        .filter(
                            BaselineExecutionResultORM.baseline_test_run_id == run.id,
                            BaselineExecutionResultORM.server_id == tgt.target_id,
                            BaselineExecutionResultORM.load_profile_id == lpl.load_profile_id,
                            BaselineExecutionResultORM.status == "completed",
                        )
                        .order_by(BaselineExecutionResultORM.cycle)
                        .all()
                    )
                    cycle_stats = [r.stats_path for r in rows if r.stats_path]
                    cycle_jtls  = [r.jtl_path  for r in rows if r.jtl_path]
                    if not cycle_stats:
                        print(f"      LP {lp_name}: no completed baseline_execution_results — skip")
                        continue
                    print(f"      LP {lp_name}: pooling {len(cycle_stats)} cycle stats file(s)")

                    # Resolve baseline data
                    compare_data = (
                        session.query(SnapshotProfileDataORM)
                        .filter(
                            SnapshotProfileDataORM.snapshot_id == tgt.compare_snapshot_id,
                            SnapshotProfileDataORM.load_profile_id == lpl.load_profile_id,
                        )
                        .first()
                    )
                    if not compare_data:
                        print(f"        SKIP: no SnapshotProfileData for compare_snapshot_id="
                              f"{tgt.compare_snapshot_id} / lp={lpl.load_profile_id}")
                        continue

                    # Delete existing comparison rows for this (run, target, lp, type)
                    existing = (
                        session.query(ComparisonResultORM)
                        .filter(
                            ComparisonResultORM.baseline_test_run_id == run.id,
                            ComparisonResultORM.target_id == tgt.target_id,
                            ComparisonResultORM.load_profile_id == lpl.load_profile_id,
                            ComparisonResultORM.comparison_type == "vs_baseline",
                        )
                        .all()
                    )
                    if existing:
                        print(f"        will delete {len(existing)} existing "
                              f"vs_baseline row(s): cycles={[r.cycle for r in existing]}")
                        if not args.dry_run:
                            for r in existing:
                                session.delete(r)
                            session.flush()

                    if args.dry_run:
                        print(f"        DRY-RUN: would invoke pooled comparison")
                        continue

                    is_option_b = (
                        run.test_type == BaselineTestType.compare_with_new_calibration
                    )
                    comparison_mode = "option_b" if is_option_b else "option_a"
                    results_dir = str(
                        Path(config.results_dir) / str(run.id)
                        / f"server_{tgt.target_id}" / "comparison"
                    )
                    Path(results_dir).mkdir(parents=True, exist_ok=True)

                    verdict = engine.run_baseline_comparison(
                        session=session,
                        baseline_test=run,
                        server_id=tgt.target_id,
                        load_profile_id=lpl.load_profile_id,
                        test_stats_path=cycle_stats,
                        test_jtl_path=cycle_jtls,
                        baseline_stats_path=compare_data.stats_data,
                        baseline_jtl_path=compare_data.jtl_data,
                        comparison_mode=comparison_mode,
                        results_dir=results_dir,
                        cycle=0,
                        comparison_type="vs_baseline",
                    )
                    print(f"        pooled verdict: {verdict}")

            # Re-aggregate overall verdict from new comparison rows
            if not args.dry_run:
                comps = (
                    session.query(ComparisonResultORM)
                    .filter(ComparisonResultORM.baseline_test_run_id == run.id)
                    .all()
                )
                from orchestrator.models.enums import Verdict
                overall = Verdict.passed
                for c in comps:
                    if c.verdict == Verdict.failed:
                        overall = Verdict.failed
                    elif c.verdict == Verdict.warning and overall != Verdict.failed:
                        overall = Verdict.warning
                run.verdict = overall
                session.commit()
                print(f"  → overall verdict: {overall}")
            else:
                session.rollback()
                print(f"  DRY-RUN: rolled back, no changes committed")

    finally:
        session.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
