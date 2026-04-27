#!/usr/bin/env python3
"""Dump base-vs-initial stats summary for one baseline_test_run.

Goal: see exactly what numbers the comparison engine had in its hands —
per-cycle CPU mean, the merged base-vs-initial CPU distributions, the
SD, the resulting Cohen's d, and the agent_stats per-process roll-up.

For test_type='compare' grouped-test children: base = parent OS phase,
initial = agent-installed phase. Cycles are pooled the same way the
comparison engine does (anomalous cycle exclusion not replicated here
— this is a raw look at all available data).

Usage:
    python setup/dump_test_stats.py 20

Outputs to stdout:
  - run header
  - per (target, load_profile) section
  - per-cycle base/initial CPU mean
  - merged base/initial CPU mean, SD, n samples
  - Cohen's d on cpu_percent
  - top processes by mean CPU%, base vs initial side-by-side
  - already-stored ComparisonResultORM verdict (if any)
"""
from __future__ import annotations
import json
import os
import statistics
import sys
from pathlib import Path

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ORCH_SRC = os.path.join(REPO_ROOT, "orchestrator", "src")
if ORCH_SRC not in sys.path:
    sys.path.insert(0, ORCH_SRC)


def _quantile(xs, q):
    if not xs:
        return None
    return statistics.quantiles(sorted(xs), n=100)[max(0, min(98, int(q * 100) - 1))]


def _summary(xs):
    if not xs:
        return {"n": 0}
    return {
        "n": len(xs),
        "mean": round(statistics.mean(xs), 3),
        "median": round(statistics.median(xs), 3),
        "p50": round(_quantile(xs, 0.50), 3),
        "p75": round(_quantile(xs, 0.75), 3),
        "p95": round(_quantile(xs, 0.95), 3),
        "max": round(max(xs), 3),
        "stdev": round(statistics.stdev(xs) if len(xs) > 1 else 0.0, 3),
    }


def _cohens_d(a, b):
    """Pooled-SD Cohen's d. Returns None if either sample is empty
    or pooled SD is zero."""
    if not a or not b:
        return None
    if len(a) < 2 or len(b) < 2:
        return None
    sa = statistics.stdev(a)
    sb = statistics.stdev(b)
    n_a, n_b = len(a), len(b)
    pooled = (((n_a - 1) * sa**2 + (n_b - 1) * sb**2) / (n_a + n_b - 2)) ** 0.5
    if pooled == 0:
        return None
    return (statistics.mean(b) - statistics.mean(a)) / pooled


_RESULTS_BASE = None  # set from --results-base
_TRIED = []           # diagnostic accumulator


def _resolve_stats_path(p):
    """Mirror of reprocess_pooled_comparison._resolve_stats_path —
    handle relative paths stored from the orchestrator's CWD."""
    global _TRIED
    if not p:
        return None
    pp = Path(p)
    if pp.is_absolute():
        return pp if pp.exists() else None
    if pp.exists():
        return pp.resolve()
    candidates = []
    if _RESULTS_BASE is not None:
        # If user passed --results-base, the stored stats_path begins
        # with 'results/<id>/...'; strip the leading 'results/' so we
        # join cleanly. Also try as-is.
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
    _TRIED = [str(c) for c in candidates[:8]]
    return None


def _load_samples(path):
    rp = _resolve_stats_path(path)
    if rp is None:
        if _TRIED:
            print(f"    [warn] could not resolve {path!r}; tried:")
            for t in _TRIED:
                print(f"             {t}")
            print(f"    [hint] pass --results-base /absolute/path/to/dir/containing/results")
        return []
    try:
        data = json.loads(rp.read_text(encoding="utf-8"))
        return data.get("samples", []) or []
    except Exception as e:
        print(f"    [warn] could not parse {rp}: {e}")
        return []


def _process_summary(samples):
    """Aggregate mean cpu% per process across all samples."""
    by_proc = {}  # name -> list of cpu%
    for s in samples:
        for ps in s.get("process_stats", []) or []:
            name = ps.get("name") or "?"
            by_proc.setdefault(name, []).append(ps.get("cpu_percent", 0.0) or 0.0)
    return {name: round(statistics.mean(vs), 3) for name, vs in by_proc.items()}


def main() -> int:
    global _RESULTS_BASE
    import argparse
    p = argparse.ArgumentParser(description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("run_id", type=int)
    p.add_argument("--results-base", type=str, default=None,
                   help="Absolute path under which 'results/<run_id>/server_*' lives. "
                        "Use this when running from setup/ — the orchestrator stores "
                        "stats paths relative to its own CWD.")
    args = p.parse_args()
    run_id = args.run_id
    _RESULTS_BASE = args.results_base
    if _RESULTS_BASE:
        print(f"# results-base = {_RESULTS_BASE}")

    from orchestrator.config.settings import load_config
    from orchestrator.models.database import SessionLocal, init_db
    from orchestrator.models.orm import (
        BaselineExecutionResultORM,
        BaselineTestRunORM, BaselineTestRunTargetORM,
        ComparisonResultORM, LoadProfileORM, PhaseExecutionResultORM,
        ServerORM, SnapshotORM, SnapshotProfileDataORM,
    )
    from orchestrator.models.enums import TestPhaseType, BaselineTestType

    config_path = os.path.join(REPO_ROOT, "orchestrator", "config", "orchestrator.yaml")
    init_db(load_config(config_path).database.url)
    session = SessionLocal()
    try:
        run = session.get(BaselineTestRunORM, run_id)
        if run is None:
            print(f"run {run_id} not found")
            return 1
        print(f"=== Baseline Test Run #{run.id}: {run.name!r}")
        print(f"    test_type={run.test_type}  state={run.state}  cycles={run.cycle_count}  parent={run.parent_run_id}")

        targets = session.query(BaselineTestRunTargetORM).filter(
            BaselineTestRunTargetORM.baseline_test_run_id == run.id,
        ).all()

        # Baseline-compare runs put per-cycle stats on
        # BaselineExecutionResultORM (the file path), and the BASELINE
        # comparison file on SnapshotProfileDataORM (one per snapshot+lp).
        # Live-compare runs use PhaseExecutionResultORM with snapshot_num.
        is_baseline_compare = (run.test_type != BaselineTestType.new_baseline) and (
            run.parent_run_id is not None
        )

        for tgt in targets:
            server = session.get(ServerORM, tgt.target_id)
            print(f"\n--- Target server={server.hostname if server else tgt.target_id} ---")

            # Initial (test) samples per (lp, cycle) — from
            # BaselineExecutionResultORM file paths
            initial_by_lp = {}  # lp_id -> [(cycle, samples, path)]
            be_rows = session.query(BaselineExecutionResultORM).filter(
                BaselineExecutionResultORM.baseline_test_run_id == run.id,
                BaselineExecutionResultORM.server_id == tgt.target_id,
            ).order_by(
                BaselineExecutionResultORM.load_profile_id,
                BaselineExecutionResultORM.cycle,
            ).all()
            for r in be_rows:
                if not r.stats_path:
                    continue
                samples = _load_samples(r.stats_path)
                initial_by_lp.setdefault(r.load_profile_id, []).append(
                    (r.cycle, samples, r.stats_path),
                )

            # Base (compare) samples per lp — from SnapshotProfileDataORM
            base_by_lp = {}  # lp_id -> (samples, path)
            if tgt.compare_snapshot_id and is_baseline_compare:
                spd_rows = session.query(SnapshotProfileDataORM).filter(
                    SnapshotProfileDataORM.snapshot_id == tgt.compare_snapshot_id,
                ).all()
                for spd in spd_rows:
                    if not spd.stats_data:
                        continue
                    base_by_lp[spd.load_profile_id] = (
                        _load_samples(spd.stats_data), spd.stats_data,
                    )

            # Print per-LP, per-cycle for initial; baseline summary
            for lp_id in sorted(set(initial_by_lp) | set(base_by_lp)):
                lp = session.get(LoadProfileORM, lp_id)
                print(f"\n  Load profile #{lp_id} ({lp.name if lp else '?'})")
                base_samples, base_path = base_by_lp.get(lp_id, ([], None))
                if base_samples:
                    bcpu = [s.get("cpu_percent", 0.0) or 0.0 for s in base_samples]
                    bs = _summary(bcpu)
                    print(f"    base   : n={bs['n']}  cpu_mean={bs.get('mean')}  "
                          f"sd={bs.get('stdev')}  p95={bs.get('p95')}  max={bs.get('max')}")
                    print(f"      base_stats={base_path}")
                else:
                    print(f"    base   : (no SnapshotProfileData stats for compare_snapshot)")
                for cyc, samples, path in initial_by_lp.get(lp_id, []):
                    cpu = [s.get("cpu_percent", 0.0) or 0.0 for s in samples]
                    summ = _summary(cpu)
                    print(f"    cyc {cyc}: n={summ['n']}  cpu_mean={summ.get('mean')}  "
                          f"sd={summ.get('stdev')}  p95={summ.get('p95')}  max={summ.get('max')}")
                    print(f"      stats_file={path}")

            # Pool across cycles for the run-level base-vs-initial summary
            base_all, init_all = [], []
            base_proc_samples, init_proc_samples = [], []
            for lp_id, (samples, _) in base_by_lp.items():
                base_all.extend([s.get("cpu_percent", 0.0) or 0.0 for s in samples])
                base_proc_samples.extend(samples)
            for lp_id, entries in initial_by_lp.items():
                for (_cyc, samples, _path) in entries:
                    init_all.extend([s.get("cpu_percent", 0.0) or 0.0 for s in samples])
                    init_proc_samples.extend(samples)

            print(f"\n  *** Pooled across cycles (system cpu_percent) ***")
            print(f"    base    : {_summary(base_all)}")
            print(f"    initial : {_summary(init_all)}")
            d = _cohens_d(base_all, init_all)
            if d is not None:
                delta_pp = (statistics.mean(init_all) - statistics.mean(base_all)) if base_all and init_all else None
                delta_pct = (delta_pp / statistics.mean(base_all) * 100.0) if base_all and statistics.mean(base_all) > 0 else None
                effect = ("trivial" if abs(d) < 0.2 else "small" if abs(d) < 0.5
                          else "medium" if abs(d) < 0.8 else "large" if abs(d) < 1.2
                          else "very large" if abs(d) < 2.0 else "huge")
                print(f"    Cohen's d (initial vs base) = {round(d, 3)}  ({effect} effect)")
                if delta_pp is not None:
                    print(f"    raw delta: {round(delta_pp, 3)} pp  "
                          f"({round(delta_pct, 1)}% relative)" if delta_pct is not None else "")

            # Top processes by initial mean CPU
            print(f"\n  *** Per-process mean CPU% (initial - base, top 15 by initial) ***")
            base_p = _process_summary(base_proc_samples)
            init_p = _process_summary(init_proc_samples)
            all_names = sorted(set(base_p) | set(init_p),
                               key=lambda n: -init_p.get(n, 0.0))[:15]
            print(f"    {'process':<30s}  {'base':>8s}  {'initial':>8s}  {'delta':>8s}")
            for name in all_names:
                b = base_p.get(name, 0.0)
                i = init_p.get(name, 0.0)
                print(f"    {name[:30]:<30s}  {b:>8.2f}  {i:>8.2f}  {(i-b):>+8.2f}")

            # Stored ComparisonResultORM
            comps = session.query(ComparisonResultORM).filter(
                ComparisonResultORM.baseline_test_run_id == run.id,
                ComparisonResultORM.target_id == tgt.target_id,
            ).all()
            if comps:
                print(f"\n  *** Stored ComparisonResultORM rows ({len(comps)}) ***")
                for c in comps:
                    print(f"    cycle={c.cycle}  type={c.comparison_type}  verdict={c.verdict}  "
                          f"violations={c.violation_count}")
                    if c.result_data:
                        keys = list(c.result_data.keys())
                        print(f"      result_data keys: {keys[:8]}{' ...' if len(keys)>8 else ''}")

    finally:
        session.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
