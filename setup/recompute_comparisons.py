#!/usr/bin/env python3
"""Recompute a compare/grouped run's pass-fail verdicts against the CORRECT base.

WRITE script. The stored ComparisonResult rows for a run may have been computed
against the wrong base (the base-selection bug: snapshot_profile_data keyed by
snapshot only, so a re-run of the base OS test on the same snapshot overwrote
the intended base — see setup/diagnose_base_data.py). This re-runs ONLY the
comparison step (no test re-run, no snapshot revert) using the fixed base
resolution (services/base_stats.resolve_base_for_comparison: the parent OS run's
own execution results, pooled across cycles), then updates run.verdict.

SAFETY: stats files are read by path. This script RESOLVES every stats/jtl path
to an absolute path first (against results_dir, so it works from any CWD), and
if NO comparison has resolvable stats on disk it ABORTS WITHOUT deleting the
existing rows — so a path/CWD problem can't wipe your verdicts. It only recomputes
the vs_baseline verdict (the one the base bug affected); vs_previous is left to a
full re-run.

Usage (results paths resolve automatically; pass --results-dir if they don't):
    python setup/recompute_comparisons.py 36 --dry-run
    python setup/recompute_comparisons.py 36 --results-dir /data/project/orchestrator/results
    python setup/recompute_comparisons.py 36
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "orchestrator" / "src"
sys.path.insert(0, str(SRC))


def make_resolver(results_dir: str):
    """Resolve a stored (relative) stats/jtl path to an absolute Path, trying
    the likely bases so it works regardless of CWD (results may be symlinked)."""
    bases = [
        Path("."),
        Path(results_dir),
        REPO / "orchestrator",
        REPO / "orchestrator" / results_dir,
        REPO,
    ]

    def resolve(path):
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


def recompute(session, config, run_id: int, dry_run: bool, results_dir: str) -> int:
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

    resolve = make_resolver(results_dir)
    targets = (session.query(BaselineTestRunTargetORM)
               .filter(BaselineTestRunTargetORM.baseline_test_run_id == run_id).all())
    exec_rows = (session.query(BaselineExecutionResultORM)
                 .filter(BaselineExecutionResultORM.baseline_test_run_id == run_id).all())
    lp_ids = sorted({e.load_profile_id for e in exec_rows})
    lps = {lp.id: lp for lp in session.query(LoadProfileORM)
           .filter(LoadProfileORM.id.in_(lp_ids)).all()}
    srv = {s.id: s for s in session.query(ServerORM).all()}

    print(f"# run #{run_id} '{run.name}'  parent_run_id={run.parent_run_id}  "
          f"targets={len(targets)}  load_profiles={len(lp_ids)}  results_dir={results_dir}")

    # Build the work list with RESOLVED absolute paths. Skip anything whose
    # stats files aren't on disk (and report it) — never silently.
    work = []  # (target, lp_id, base_stats_abs[list], base_jtl_abs, test_stats_abs[list], test_jtls[list])
    for t in targets:
        for lp_id in lp_ids:
            base_stats, base_jtl = resolve_base_for_comparison(session, run, t, lp_id)
            base_abs = [str(resolve(p)) for p in base_stats if resolve(p)]
            bjtl = resolve(base_jtl) if base_jtl else None
            test_abs, test_jtls = [], []
            for e in exec_rows:
                if e.server_id == t.target_id and e.load_profile_id == lp_id:
                    rp = resolve(e.stats_path)
                    if rp:
                        test_abs.append(str(rp))
                    rj = resolve(e.jtl_path) if e.jtl_path else None
                    if rj:
                        test_jtls.append(str(rj))
            label = f"{srv[t.target_id].hostname}/{lps[lp_id].name}"
            if base_abs and test_abs:
                work.append((t, lp_id, base_abs, str(bjtl) if bjtl else None,
                             test_abs, test_jtls))
                print(f"    resolved {label}: base {len(base_abs)} cyc, test {len(test_abs)} cyc"
                      + ("" if run.parent_run_id else " (snapshot fallback)"))
            else:
                print(f"    [skip] {label}: base_resolved={len(base_abs)} "
                      f"test_resolved={len(test_abs)} — stats files not found on disk")

    if not work:
        print("\nERROR: no comparisons have resolvable stats files on disk. "
              "Check --results-dir (the .json stats paths). NOT deleting anything.")
        return 1

    if dry_run:
        print(f"\n# DRY RUN — {len(work)} comparison(s) would be recomputed; no writes.")
        return 0

    existing = (session.query(ComparisonResultORM)
                .filter(ComparisonResultORM.baseline_test_run_id == run_id,
                        ComparisonResultORM.comparison_type == "vs_baseline").all())
    print(f"\n# deleting {len(existing)} old vs_baseline row(s), recomputing {len(work)}...")
    for r in existing:
        session.delete(r)
    session.commit()

    engine = ComparisonEngine(config)
    is_option_b = run.test_type == BaselineTestType.compare_with_new_calibration
    mode = "option_b" if is_option_b else "option_a"
    overall = Verdict.passed
    computed = 0
    for (t, lp_id, base_abs, bjtl, test_abs, test_jtls) in work:
        server = srv[t.target_id]
        lp = lps[lp_id]
        results_dir_out = str(Path(config.results_dir) / str(run_id)
                              / f"server_{server.id}" / "comparison")
        Path(results_dir_out).mkdir(parents=True, exist_ok=True)
        verdict = engine.run_baseline_comparison(
            session=session, baseline_test=run, server_id=server.id,
            load_profile_id=lp_id, test_stats_path=test_abs, test_jtl_path=test_jtls,
            baseline_stats_path=base_abs, baseline_jtl_path=bjtl,
            comparison_mode=mode, results_dir=results_dir_out, cycle=0,
            comparison_type="vs_baseline")
        computed += 1
        if verdict == Verdict.failed:
            overall = Verdict.failed
        elif verdict == Verdict.warning and overall != Verdict.failed:
            overall = Verdict.warning
        vv = verdict.value if hasattr(verdict, "value") else str(verdict)
        flag = "  <-- PENDING (stats empty?!)" if vv == "pending" else ""
        print(f"    {server.hostname}/{lp.name}: {vv}{flag}")

    run.verdict = overall
    session.commit()
    print(f"# recomputed {computed}; run.verdict = {overall.value}")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("run_id", type=int)
    p.add_argument("--config",
                   default=str(REPO / "orchestrator" / "config" / "orchestrator.yaml"))
    p.add_argument("--db-url", default=None)
    p.add_argument("--results-dir", default=None,
                   help="override results_dir for stats-file resolution")
    p.add_argument("--dry-run", action="store_true",
                   help="resolve + report the base/test files; no writes, no delete")
    args = p.parse_args()

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from orchestrator.config.settings import load_config

    config = load_config(args.config)
    url = args.db_url or config.database.url
    results_dir = args.results_dir or config.results_dir
    print(f"# DB     = {url.split('@')[-1] if '@' in url else url}")
    print(f"# run_id = {args.run_id}  dry_run={args.dry_run}\n")

    engine = create_engine(url)
    with Session(engine) as session:
        return recompute(session, config, args.run_id, args.dry_run, results_dir)


if __name__ == "__main__":
    sys.exit(main())
