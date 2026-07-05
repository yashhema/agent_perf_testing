"""Phase B for Test Batches (GROUPED_TEST_DESIGN.md section 6).

Public API:
    run_phase_b(session, batch_id) -> None

Pure-DB step that creates one child BaselineTestRunORM per agent_set,
with target rows pointing at the snapshots produced by Phase A and
load-profile links copied from the parent run. Junction rows in
test_batch_child_runs expose ordering for Phase C.

Raises RuntimeError on any validation/consistency failure. The caller
is responsible for rolling back the session and transitioning the
batch to 'failed' with a descriptive failure_reason.
"""

from typing import Dict, List

from sqlalchemy.orm import Session

from orchestrator.models.enums import BaselineTestType
from orchestrator.models.orm import (
    BaselineTestRunLoadProfileORM,
    BaselineTestRunORM,
    BaselineTestRunTargetORM,
    ServerORM,
    SubgroupDefinitionORM,
    TestBatchChildRunORM,
    TestBatchORM,
    TestBatchServerSnapshotStatusORM,
)


def run_phase_b(session: Session, batch_id: int) -> None:
    """Create child test runs for a batch that finished Phase A.

    Precondition: batch.status == 'creating_tests' and every
    test_batch_server_snapshot_status row is 'completed' with a
    non-null snapshot_id.

    Does not commit; caller owns the transaction.
    """
    batch = session.get(TestBatchORM, batch_id)
    if batch is None:
        raise RuntimeError(f"batch {batch_id} not found")

    parent = session.get(BaselineTestRunORM, batch.os_parent_test_id)
    if parent is None:
        raise RuntimeError(
            f"parent baseline_test_run {batch.os_parent_test_id} not found",
        )

    parent_targets = (
        session.query(BaselineTestRunTargetORM)
        .filter(BaselineTestRunTargetORM.baseline_test_run_id == parent.id)
        .all()
    )
    parent_target_map: Dict[int, BaselineTestRunTargetORM] = {
        t.target_id: t for t in parent_targets
    }
    for sid in batch.server_ids:
        if sid not in parent_target_map:
            raise RuntimeError(
                f"parent run {parent.id} has no target row for server_id={sid}",
            )

    parent_lps = (
        session.query(BaselineTestRunLoadProfileORM)
        .filter(BaselineTestRunLoadProfileORM.baseline_test_run_id == parent.id)
        .all()
    )

    # Optional per-batch load-profile subset. NULL/empty => run all of the
    # parent's load profiles (back-compat). The create API validated that every
    # id belongs to the parent, so a non-empty set here is always a subset.
    allowed_lp_ids = set(batch.load_profile_ids) if batch.load_profile_ids else None

    snap_rows = (
        session.query(TestBatchServerSnapshotStatusORM)
        .filter(TestBatchServerSnapshotStatusORM.batch_id == batch_id)
        .all()
    )
    snap_map: Dict[tuple, TestBatchServerSnapshotStatusORM] = {
        (r.server_id, r.agent_set_id): r for r in snap_rows
    }

    agent_sets: List[SubgroupDefinitionORM] = (
        session.query(SubgroupDefinitionORM)
        .filter(SubgroupDefinitionORM.id.in_(list(batch.agent_set_ids)))
        .all()
    )
    if len(agent_sets) != len(batch.agent_set_ids):
        found = {a.id for a in agent_sets}
        missing = [aid for aid in batch.agent_set_ids if aid not in found]
        raise RuntimeError(f"agent_set ids not found: {missing}")

    # Order by ascending agent count, tie-broken by agent_set_id asc.
    agent_sets.sort(key=lambda a: (len(a.agents), a.id))

    batch_label = batch.name or f"batch{batch.id}"

    for order, agent_set in enumerate(agent_sets, start=1):
        # Children always compare an agent-installed snapshot against the
        # parent OS baseline. test_type is fixed to 'compare' regardless
        # of the parent's type (the parent is always a 'new_baseline'
        # OS test). scenario_id (and thus template_type) inherits.
        # Propagate the grouped test's primary agent so children plug into the
        # cross-test comparison feature. Fall back to any agent in this child's
        # set if the batch predates main_agent_id (legacy, not backfilled yet).
        child_main_agent_id = batch.main_agent_id
        if child_main_agent_id is None and agent_set.agents:
            child_main_agent_id = sorted(a.agent_id for a in agent_set.agents)[0]
        child = BaselineTestRunORM(
            name=f"{batch_label}/{agent_set.name}",
            description=parent.description,
            lab_id=parent.lab_id,
            scenario_id=parent.scenario_id,
            test_type=BaselineTestType.compare,
            parent_run_id=parent.id,
            cycle_count=parent.cycle_count,
            main_agent_id=child_main_agent_id,
        )
        session.add(child)
        session.flush()  # populate child.id for FKs below

        for server_id in batch.server_ids:
            key = (server_id, agent_set.id)
            snap_row = snap_map.get(key)
            if snap_row is None:
                raise RuntimeError(
                    f"missing snapshot_status row for server_id={server_id} "
                    f"agent_set_id={agent_set.id}",
                )
            if snap_row.status != "completed" or snap_row.snapshot_id is None:
                raise RuntimeError(
                    f"snapshot_status not completed for server_id={server_id} "
                    f"agent_set_id={agent_set.id} "
                    f"(status={snap_row.status}, snapshot_id={snap_row.snapshot_id})",
                )

            parent_tgt = parent_target_map[server_id]
            # Derive patterns + directories from THIS child's specific
            # agent_set (not the whole batch). Each child tests one
            # agent_set combination, so the emulator config should match
            # that set's agents — not the union of all sets in the batch.
            # Parent's values pass through as fallback (explicit override).
            from orchestrator.services.agent_set_config import resolve_target_config
            server_orm = session.get(ServerORM, server_id)
            # Coerce empty list/string to None so resolve_target_config
            # treats them as "no override" and falls through to the
            # agent_set derivation. resolve_target_config's check is
            # "if request_patterns is not None" — passing [] from the
            # parent (which is what new_baseline parents store) would
            # mask derivation entirely.
            patterns, output_folders_csv = resolve_target_config(
                session, server_orm,
                agent_set_ids=[agent_set.id],
                request_patterns=parent_tgt.service_monitor_patterns or None,
                request_folders=parent_tgt.output_folders or None,
            )
            session.add(BaselineTestRunTargetORM(
                baseline_test_run_id=child.id,
                target_id=server_id,
                loadgenerator_id=parent_tgt.loadgenerator_id,
                partner_id=parent_tgt.partner_id,
                test_snapshot_id=snap_row.snapshot_id,
                # Compare-mode children compare AGAINST the parent OS
                # baseline snapshot for this server (parent_tgt.test_snapshot_id),
                # not the parent's compare_snapshot_id (which is None for
                # new_baseline parents and would fail validation).
                compare_snapshot_id=parent_tgt.test_snapshot_id,
                prev_run_snapshot_id=parent_tgt.prev_run_snapshot_id,
                tested_agent_id=parent_tgt.tested_agent_id,
                service_monitor_patterns=patterns,
                output_folders=output_folders_csv,
            ))

        for lp in parent_lps:
            if allowed_lp_ids is not None and lp.load_profile_id not in allowed_lp_ids:
                continue
            session.add(BaselineTestRunLoadProfileORM(
                baseline_test_run_id=child.id,
                load_profile_id=lp.load_profile_id,
                duration_sec=lp.duration_sec,
                ramp_up_sec=lp.ramp_up_sec,
            ))

        session.add(TestBatchChildRunORM(
            batch_id=batch.id,
            agent_set_id=agent_set.id,
            agent_set_name=agent_set.name,
            baseline_test_run_id=child.id,
            execution_order=order,
        ))
