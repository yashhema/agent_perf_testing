#!/usr/bin/env python3
"""Recompute a compare/grouped run's pass-fail verdicts against the CORRECT base.

WRITE script. The stored ComparisonResult rows for a run may have been computed
against the wrong base (the base-selection bug: snapshot_profile_data keyed by
snapshot only, so a re-run of the base OS test on the same snapshot overwrote
the intended base — see setup/diagnose_base_data.py). This re-runs ONLY the
comparison step (no test re-run, no snapshot revert) using the fixed base
resolution (services/base_stats.resolve_base_for_comparison: the parent OS run's
own execution results, pooled across cycles), then updates run.verdict.

It deletes the run's existing ComparisonResult rows (vs_baseline + vs_previous)
and recomputes them. The vs_previous comparison (dual comparison) is left to a
full re-run — this tool only recomputes the vs_baseline verdict, which is the
one affected by the base-selection bug.

Usage (from repo root; stats paths resolve relative to results_dir):
    python setup/recompute_comparisons.py 36 --dry-run
    python setup/recompute_comparisons.py 36
    python setup/recompute_comparisons.py 36 --db-url sqlite:///local_test.db
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))


def recompute(session, config, run_id: int, dry_run: bool) -> int:
    from orchestrator.models.orm import (
        BaselineTestRunORM, BaselineTestRunTargetORM,
        BaselineExecutionResultORM, ComparisonResultORM, ServerORM,
        LoadProfileORM,
    )
    from orchestrator.models.enums import BaselineTestType, Verdict
    from orchestrator.services.comparison import ComparisonEngine
    from orchestrator.services.base_stats import resolve_base_for_comparison

    run = session.get(BaselineTestRunORM, run_id)
    if run is None:
        print(f"run #{run_id} not found")
        return 1
    if run.test_type not in (BaselineTestType.compare,
                             BaselineTestType.compare_with_new_calibration):
        print(f"run #{run_id} is test_type={run.test_type.value} — not a compare "
              "run; nothing to recompute.")
        return 1

    targets = (session.query(BaselineTestRunTargetORM)
               .filter(BaselineTestRunTargetORM.baseline_test_run_id == run_id).all())
    exec_rows = (session.query(BaselineExecutionResultORM)
                 .filter(BaselineExecutionResultORM.baseline_test_run_id == run_id).all())
    lp_ids = sorted({e.load_profile_id for e in exec_rows})
    lps = {lp.id: lp for lp in session.query(LoadProfileORM)
           .filter(LoadProfileORM.id.in_(lp_ids)).all()}
    srv = {s.id: s for s in session.query(ServerORM).all()}

    existing = (session.query(ComparisonResultORM)
                .filter(ComparisonResultORM.baseline_test_run_id == run_id,
                        ComparisonResultORM.comparison_type == "vs_baseline").all())
    print(f"# run #{run_id} '{run.name}'  parent_run_id={run.parent_run_id}  "
          f"targets={len(targets)}  load_profiles={len(lp_ids)}")
    print(f"# existing vs_baseline ComparisonResult rows: {len(existing)}")

    if dry_run:
        print("# DRY RUN — showing the base that WOULD be used, no writes:")
        for t in targets:
            for lp_id in lp_ids:
                base_stats, _ = resolve_base_for_comparison(session, run, t, lp_id)
                n = len(base_stats)
                print(f"    {srv[t.target_id].hostname} / {lps[lp_id].name}: "
                      f"base = {n} parent-cycle stats file(s) "
                      f"{'(from parent_run_id)' if run.parent_run_id else '(snapshot fallback)'}")
        return 0

    # Delete old vs_baseline rows, then recompute.
    for row in existing:
        session.delete(row)
    session.commit()

    engine = ComparisonEngine(config)
    is_option_b = run.test_type == BaselineTestType.compare_with_new_calibration
    mode = "option_b" if is_option_b else "option_a"
    overall = Verdict.passed
    computed = 0

    for t in targets:
        server = srv[t.target_id]
        for lp_id in lp_ids:
            lp = lps[lp_id]
            base_stats, base_jtl = resolve_base_for_comparison(session, run, t, lp_id)
            if not base_stats:
                print(f"    [skip] {server.hostname}/{lp.name}: no base data")
                continue
            cycle_stats, cycle_jtls = [], []
            for e in exec_rows:
                if e.server_id == t.target_id and e.load_profile_id == lp_id:
                    if e.stats_path:
                        cycle_stats.append(e.stats_path)
                    if e.jtl_path:
                        cycle_jtls.append(e.jtl_path)
            if not cycle_stats:
                print(f"    [skip] {server.hostname}/{lp.name}: no test stats")
                continue
            results_dir = str(Path(config.results_dir) / str(run_id)
                              / f"server_{server.id}" / "comparison")
            Path(results_dir).mkdir(parents=True, exist_ok=True)
            verdict = engine.run_baseline_comparison(
                session=session, baseline_test=run, server_id=server.id,
                load_profile_id=lp_id, test_stats_path=cycle_stats,
                test_jtl_path=cycle_jtls, baseline_stats_path=base_stats,
                baseline_jtl_path=base_jtl, comparison_mode=mode,
                results_dir=results_dir, cycle=0, comparison_type="vs_baseline")
            computed += 1
            if verdict == Verdict.failed:
                overall = Verdict.failed
            elif verdict == Verdict.warning and overall != Verdict.failed:
                overall = Verdict.warning
            print(f"    {server.hostname}/{lp.name}: {verdict.value} "
                  f"(base {len(base_stats)} cycle(s) vs test {len(cycle_stats)} cycle(s))")

    run.verdict = overall
    session.commit()
    print(f"# recomputed {computed} vs_baseline comparison(s); run.verdict = {overall.value}")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("run_id", type=int)
    p.add_argument("--config",
                   default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    p.add_argument("--db-url", default=None)
    p.add_argument("--dry-run", action="store_true",
                   help="show the base that would be used; no writes")
    args = p.parse_args()

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from orchestrator.config.settings import load_config

    config = load_config(args.config)
    url = args.db_url or config.database.url
    print(f"# DB     = {url.split('@')[-1] if '@' in url else url}")
    print(f"# run_id = {args.run_id}  dry_run={args.dry_run}\n")

    engine = create_engine(url)
    with Session(engine) as session:
        return recompute(session, config, args.run_id, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
