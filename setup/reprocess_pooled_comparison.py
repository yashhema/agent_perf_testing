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


_RESULTS_BASE = None


def _resolve_stats_path(p):
    """Stats paths are stored relative to the orchestrator's working
    directory (typically the deployment root that contains a 'results/'
    subdir). When this script is run from setup/, those relative paths
    don't resolve. Try: as-is, then --results-base, then walk up CWD,
    then the repo root. Returns an absolute pathlib.Path that exists,
    or None.
    """
    from pathlib import Path
    if not p:
        return None
    pp = Path(p)
    if pp.is_absolute():
        return pp if pp.exists() else None
    if pp.exists():
        return pp.resolve()
    candidates = []
    if _RESULTS_BASE is not None:
        candidates.append(Path(_RESULTS_BASE) / p)
        if p.startswith("results/"):
            candidates.append(Path(_RESULTS_BASE) / p[len("results/"):])
    cur = Path.cwd().resolve()
    for _ in range(6):
        candidates.append(cur / p)
        candidates.append(cur / "orchestrator" / p)  # orchestrator runs from <repo>/orchestrator
        if cur.parent == cur:
            break
        cur = cur.parent
    candidates.append(Path(REPO_ROOT) / p)
    candidates.append(Path(REPO_ROOT) / "orchestrator" / p)
    for cand in candidates:
        if cand.exists():
            return cand
    return None


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("run_ids", nargs="+", type=int,
                   help="BaselineTestRun ids to reprocess")
    p.add_argument("--dry-run", action="store_true",
                   help="Print what would change without committing")
    p.add_argument("--results-base", type=str, default=None,
                   help="Absolute path under which 'results/<run_id>/server_*' lives. "
                        "Use this when running from setup/ — the orchestrator stores "
                        "stats paths relative to its own CWD.")
    args = p.parse_args()
    global _RESULTS_BASE
    _RESULTS_BASE = args.results_base
    if _RESULTS_BASE:
        print(f"# results-base = {_RESULTS_BASE}")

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
                    # Resolve to absolute paths that actually exist on
                    # this filesystem. Skip the LP entirely (without
                    # touching existing rows) if any are missing.
                    raw_stats = [r.stats_path for r in rows if r.stats_path]
                    raw_jtls  = [r.jtl_path  for r in rows if r.jtl_path]
                    cycle_stats = []
                    missing_stats = []
                    for sp in raw_stats:
                        rp = _resolve_stats_path(sp)
                        if rp is None:
                            missing_stats.append(sp)
                        else:
                            cycle_stats.append(str(rp))
                    cycle_jtls = []
                    for jp in raw_jtls:
                        rp = _resolve_stats_path(jp)
                        if rp is not None:
                            cycle_jtls.append(str(rp))
                    if not cycle_stats:
                        print(f"      LP {lp_name}: no completed baseline_execution_results — skip")
                        continue
                    if missing_stats:
                        print(f"      LP {lp_name}: SKIP — {len(missing_stats)} stats file(s) "
                              f"could not be resolved on disk:")
                        for m in missing_stats[:5]:
                            print(f"         missing: {m}")
                        print(f"      (refusing to replace existing comparison rows with empty data)")
                        continue
                    # Sanity: load and count samples up front. If pooled
                    # samples = 0, refuse to proceed (prevents the bug
                    # from before — silent delete + empty pending row).
                    pre_n = 0
                    for sp in cycle_stats:
                        try:
                            import json as _json
                            with open(sp, "r", encoding="utf-8") as fh:
                                d = _json.load(fh)
                            pre_n += len(d.get("samples", []) or [])
                        except Exception as e:
                            print(f"      LP {lp_name}: SKIP — cannot parse {sp}: {e}")
                            pre_n = -1
                            break
                    if pre_n <= 0:
                        print(f"      LP {lp_name}: SKIP — pooled samples=0 across "
                              f"{len(cycle_stats)} file(s); refusing to delete existing rows")
                        continue
                    # Resolve baseline path next, ALSO via the resolver.
                    print(f"      LP {lp_name}: pooling {len(cycle_stats)} cycle stats file(s) "
                          f"({pre_n} test samples total)")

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

                    base_resolved = _resolve_stats_path(compare_data.stats_data)
                    if base_resolved is None:
                        print(f"        SKIP — baseline stats file unresolved: "
                              f"{compare_data.stats_data}")
                        continue
                    try:
                        import json as _json
                        with open(str(base_resolved), "r", encoding="utf-8") as fh:
                            base_n = len(_json.load(fh).get("samples", []) or [])
                    except Exception as e:
                        print(f"        SKIP — cannot parse baseline {base_resolved}: {e}")
                        continue
                    if base_n <= 0:
                        print(f"        SKIP — baseline file has 0 samples")
                        continue
                    print(f"        baseline: {base_n} samples from {base_resolved}")
                    base_jtl_resolved = _resolve_stats_path(compare_data.jtl_data)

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
                        baseline_stats_path=str(base_resolved),
                        baseline_jtl_path=str(base_jtl_resolved) if base_jtl_resolved else None,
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
