"""Resolve the 'base' (clean-OS) stats for a compare / grouped-test run.

Historically the base series was read from ``snapshot_profile_data``, keyed
ONLY by (snapshot_id, load_profile_id, cycle) with a last-write-wins UPSERT
(baseline_orchestrator._do_storing). When the same snapshot's base OS test is
run more than once with different parameters (e.g. a 15-minute run then a
2-hour run), the later run silently OVERWRITES the earlier one, so a compare
would read the wrong base (a 2-hour base against a 15-minute test).

A grouped / compare run, however, records its intended base via
``parent_run_id`` (the OS baseline test it was created under). That run's OWN
per-run execution results (``baseline_execution_results``) are collision-free.
So prefer the parent run's execution results; fall back to the shared snapshot
store only when there is no parent run (plain Option-A compares that legitimately
reuse a stored snapshot base).

See setup/diagnose_base_data.py for the diagnostic that surfaced this.
"""
from typing import Dict, Optional

from sqlalchemy.orm import Session

from orchestrator.models.orm import (
    BaselineExecutionResultORM,
    BaselineTestRunORM,
    BaselineTestRunTargetORM,
    SnapshotProfileDataORM,
)


def resolve_base_stats_by_cycle(
    session: Session,
    run: Optional[BaselineTestRunORM],
    target: Optional[BaselineTestRunTargetORM],
    load_profile_id: int,
) -> Dict[int, str]:
    """Return {cycle: stats_path} for the base of one (target, load profile).

    Prefers the parent OS test's own execution results (per-run, no clobber);
    falls back to snapshot_profile_data when the run has no parent_run_id.
    """
    # Preferred: the parent OS baseline run's OWN execution results.
    if run is not None and run.parent_run_id and target is not None:
        rows = (session.query(BaselineExecutionResultORM)
                .filter(BaselineExecutionResultORM.baseline_test_run_id == run.parent_run_id,
                        BaselineExecutionResultORM.server_id == target.target_id,
                        BaselineExecutionResultORM.load_profile_id == load_profile_id)
                .all())
        by_cycle = {r.cycle: r.stats_path for r in rows if r.stats_path}
        if by_cycle:
            return by_cycle

    # Fallback: shared snapshot base data (last-write-wins; used by plain
    # Option-A compares that have no parent OS run).
    if target is None or not target.compare_snapshot_id:
        return {}
    rows = (session.query(SnapshotProfileDataORM)
            .filter(SnapshotProfileDataORM.snapshot_id == target.compare_snapshot_id,
                    SnapshotProfileDataORM.load_profile_id == load_profile_id)
            .all())
    return {r.cycle: r.stats_data for r in rows if r.stats_data}


def resolve_base_jtls_by_cycle(
    session: Session,
    run: Optional[BaselineTestRunORM],
    target: Optional[BaselineTestRunTargetORM],
    load_profile_id: int,
) -> Dict[int, str]:
    """Return {cycle: jtl_path} for the base of one (target, load profile).

    Same resolution policy as resolve_base_stats_by_cycle — the JMeter side of
    the same base — so the transaction table and the system-stats charts can
    never end up describing two different base runs.
    """
    if run is not None and run.parent_run_id and target is not None:
        rows = (session.query(BaselineExecutionResultORM)
                .filter(BaselineExecutionResultORM.baseline_test_run_id == run.parent_run_id,
                        BaselineExecutionResultORM.server_id == target.target_id,
                        BaselineExecutionResultORM.load_profile_id == load_profile_id)
                .all())
        by_cycle = {r.cycle: r.jtl_path for r in rows if r.jtl_path}
        if by_cycle:
            return by_cycle

    if target is None or not target.compare_snapshot_id:
        return {}
    rows = (session.query(SnapshotProfileDataORM)
            .filter(SnapshotProfileDataORM.snapshot_id == target.compare_snapshot_id,
                    SnapshotProfileDataORM.load_profile_id == load_profile_id)
            .all())
    return {r.cycle: r.jtl_data for r in rows if r.jtl_data}


def resolve_base_for_comparison(
    session: Session,
    run: Optional[BaselineTestRunORM],
    target: Optional[BaselineTestRunTargetORM],
    load_profile_id: int,
):
    """Base inputs for the pass/fail verdict: (pooled stats paths, single jtl).

    Same policy as the charts — prefer the parent OS run's OWN execution results
    (all cycles, pooled to match how the test side is pooled); fall back to the
    shared snapshot base only when there is no parent_run_id. Returns
    (list_of_stats_paths, jtl_path_or_None).
    """
    if run is not None and run.parent_run_id and target is not None:
        rows = (session.query(BaselineExecutionResultORM)
                .filter(BaselineExecutionResultORM.baseline_test_run_id == run.parent_run_id,
                        BaselineExecutionResultORM.server_id == target.target_id,
                        BaselineExecutionResultORM.load_profile_id == load_profile_id)
                .order_by(BaselineExecutionResultORM.cycle).all())
        stats = [r.stats_path for r in rows if r.stats_path]
        jtls = [r.jtl_path for r in rows if r.jtl_path]
        if stats:
            return stats, (jtls[0] if jtls else None)

    if target is None or not target.compare_snapshot_id:
        return [], None
    cd = (session.query(SnapshotProfileDataORM)
          .filter(SnapshotProfileDataORM.snapshot_id == target.compare_snapshot_id,
                  SnapshotProfileDataORM.load_profile_id == load_profile_id)
          .first())
    if cd and cd.stats_data:
        return [cd.stats_data], cd.jtl_data
    return [], None


def resolve_base_stats_path(
    session: Session,
    run: Optional[BaselineTestRunORM],
    target: Optional[BaselineTestRunTargetORM],
    load_profile_id: int,
    cycle: int,
) -> Optional[str]:
    """Single base stats_path for (target, load profile, cycle).

    Exact cycle match if present, else the lowest available cycle (base data is
    often captured once and reused across cycles).
    """
    by_cycle = resolve_base_stats_by_cycle(session, run, target, load_profile_id)
    if not by_cycle:
        return None
    if cycle in by_cycle:
        return by_cycle[cycle]
    return by_cycle[min(by_cycle)]
