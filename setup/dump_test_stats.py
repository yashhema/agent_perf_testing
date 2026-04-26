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


def _load_samples(path):
    if not path or not Path(path).exists():
        return []
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data.get("samples", []) or []
    except Exception as e:
        print(f"    [warn] could not parse {path}: {e}")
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
    if len(sys.argv) < 2:
        print("usage: python setup/dump_test_stats.py <baseline_test_run_id>", file=sys.stderr)
        return 2
    run_id = int(sys.argv[1])

    from orchestrator.config.settings import load_config
    from orchestrator.models.database import SessionLocal, init_db
    from orchestrator.models.orm import (
        BaselineTestRunORM, BaselineTestRunTargetORM,
        ComparisonResultORM, LoadProfileORM, PhaseExecutionResultORM,
        ServerORM,
    )
    from orchestrator.models.enums import TestPhaseType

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

        for tgt in targets:
            server = session.get(ServerORM, tgt.target_id)
            print(f"\n--- Target server={server.hostname if server else tgt.target_id} ---")

            # PhaseExecutionResults are keyed by test_run_id which is a
            # different ORM (TestRunORM, not BaselineTestRunORM). For
            # baseline-compare runs, look up via the same baseline_test_run_id.
            phases = session.query(PhaseExecutionResultORM).filter(
                PhaseExecutionResultORM.target_id == tgt.target_id,
            ).order_by(PhaseExecutionResultORM.load_profile_id,
                       PhaseExecutionResultORM.snapshot_num,
                       PhaseExecutionResultORM.cycle_number).all()

            # Filter to this run's data: not perfect but the join through
            # baseline_test_run isn't direct. Best-effort: pull all phases
            # for this target then group by (load_profile, snapshot_num).
            # User can manually correlate by cycle_number / timestamps.
            by_lp_snap = {}  # (lp, snap) -> list of (cycle, samples)
            for p in phases:
                if not p.stats_file_path:
                    continue
                samples = _load_samples(p.stats_file_path)
                by_lp_snap.setdefault((p.load_profile_id, p.snapshot_num), []).append(
                    (p.cycle_number, samples, p.stats_file_path),
                )

            for (lp_id, snap_num), entries in sorted(by_lp_snap.items()):
                lp = session.get(LoadProfileORM, lp_id)
                print(f"\n  Load profile #{lp_id} ({lp.name if lp else '?'})  snapshot_num={snap_num}")
                for cyc, samples, path in entries:
                    cpu_vals = [s.get("cpu_percent", 0.0) or 0.0 for s in samples]
                    summ = _summary(cpu_vals)
                    print(f"    cycle {cyc}: n={summ['n']}  cpu_mean={summ.get('mean')}  "
                          f"sd={summ.get('stdev')}  p95={summ.get('p95')}  max={summ.get('max')}")
                    print(f"      stats_file={path}")

            # Now pool snapshot_num=0 (base) vs snapshot_num=1 (initial)
            # across all cycles and compute Cohen's d (raw — doesn't
            # exclude anomalous cycles like comparison.py does).
            base_all, init_all = [], []
            base_proc_samples, init_proc_samples = [], []
            for (lp_id, snap_num), entries in by_lp_snap.items():
                merged = []
                for (_, samples, _) in entries:
                    merged.extend(samples)
                cpu = [s.get("cpu_percent", 0.0) or 0.0 for s in merged]
                if snap_num == 0:
                    base_all.extend(cpu); base_proc_samples.extend(merged)
                elif snap_num == 1:
                    init_all.extend(cpu); init_proc_samples.extend(merged)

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
