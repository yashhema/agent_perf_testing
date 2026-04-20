"""Test-batch submission precheck (GROUPED_TEST_DESIGN.md section 9).

Four rules, all run before the TestBatchORM row is inserted:

  1. Every selected server has exactly one OS-baseline snapshot (root,
     i.e. parent_id IS NULL) with name = os_baseline_snapshot_name.
  2. Every (agent_id, server_os) pair needed by the batch has a matching
     agent_installers row (os_match_regex matches server's os string).
  3. No selected server is currently owned by a non-terminal batch.
  4. No selected server has non-OS (non-root) snapshots, unless the
     submitter passed confirm_cleanup_non_os_snapshots=True.

Returns a list of TestBatchPrecheckError. Empty list = ok. Actual
hypervisor-side cleanup of non-OS snapshots (when rule 4 is confirmed)
is deferred to Phase 3b (worker); this module only detects.
"""

import logging
import re
from typing import List

from sqlalchemy.orm import Session

from orchestrator.api.schemas import TestBatchPrecheckError, TestBatchSubmitRequest
from orchestrator.models.orm import (
    AgentInstallerORM,
    ServerORM,
    SnapshotORM,
    SubgroupDefinitionORM,
    TestBatchORM,
)

logger = logging.getLogger(__name__)

# Non-terminal batch states per GROUPED_TEST_DESIGN.md section 2.2 status diagram.
_NON_TERMINAL_BATCH_STATUSES = {
    "pending",
    "generating_snapshots",
    "creating_tests",
    "ready",
    "running",
}


def _server_os_string(server: ServerORM) -> str:
    """Canonical OS id string matched against os_match_regex.

    Format: '{vendor_family}/{major_ver}'. Example: 'rhel/9', 'windows/2022'.
    """
    vendor = (server.os_vendor_family or "").strip()
    major = (server.os_major_ver or "").strip()
    return f"{vendor}/{major}"


def run_precheck(
    session: Session, req: TestBatchSubmitRequest,
) -> List[TestBatchPrecheckError]:
    errors: List[TestBatchPrecheckError] = []

    servers = (
        session.query(ServerORM).filter(ServerORM.id.in_(req.server_ids)).all()
    )
    found_server_ids = {s.id for s in servers}
    missing_server_ids = [sid for sid in req.server_ids if sid not in found_server_ids]
    if missing_server_ids:
        errors.append(TestBatchPrecheckError(
            code="missing_server",
            message=f"Server ids not found: {missing_server_ids}",
            details={"server_ids": missing_server_ids},
        ))
        return errors

    agent_sets = (
        session.query(SubgroupDefinitionORM)
        .filter(SubgroupDefinitionORM.id.in_(req.agent_set_ids))
        .all()
    )
    found_set_ids = {s.id for s in agent_sets}
    missing_set_ids = [sid for sid in req.agent_set_ids if sid not in found_set_ids]
    if missing_set_ids:
        errors.append(TestBatchPrecheckError(
            code="missing_agent_set",
            message=f"Agent-set ids not found: {missing_set_ids}",
            details={"agent_set_ids": missing_set_ids},
        ))
        return errors

    # Rule 1: exactly one OS-baseline snapshot per server.
    for server in servers:
        candidates = (
            session.query(SnapshotORM)
            .filter(
                SnapshotORM.server_id == server.id,
                SnapshotORM.name == req.os_baseline_snapshot_name,
                SnapshotORM.parent_id.is_(None),
            )
            .all()
        )
        if len(candidates) != 1:
            errors.append(TestBatchPrecheckError(
                code="missing_os_baseline",
                message=(
                    f"Server {server.hostname} (id={server.id}) has "
                    f"{len(candidates)} root snapshots named "
                    f"'{req.os_baseline_snapshot_name}' (expected 1)"
                ),
                details={
                    "server_id": server.id,
                    "hostname": server.hostname,
                    "match_count": len(candidates),
                },
            ))

    # Rule 2: installer row per (agent_id, server OS).
    needed_agent_ids: set = set()
    for aset in agent_sets:
        for sa in aset.agents:
            needed_agent_ids.add(sa.agent_id)

    missing_installers: List[dict] = []
    for server in servers:
        os_str = _server_os_string(server)
        for agent_id in needed_agent_ids:
            installers = (
                session.query(AgentInstallerORM)
                .filter(AgentInstallerORM.agent_id == agent_id)
                .all()
            )
            matched = False
            for inst in installers:
                try:
                    if re.search(inst.os_match_regex, os_str):
                        matched = True
                        break
                except re.error:
                    continue
            if not matched:
                missing_installers.append({
                    "server_id": server.id,
                    "hostname": server.hostname,
                    "agent_id": agent_id,
                    "server_os": os_str,
                })
    if missing_installers:
        errors.append(TestBatchPrecheckError(
            code="missing_installer",
            message=(
                f"{len(missing_installers)} (server, agent) pairs have no "
                f"matching agent_installers row"
            ),
            details={"missing": missing_installers},
        ))

    # Rule 3: no selected server in a non-terminal batch.
    active_batches = (
        session.query(TestBatchORM)
        .filter(TestBatchORM.status.in_(_NON_TERMINAL_BATCH_STATUSES))
        .all()
    )
    conflicts: List[dict] = []
    req_server_set = set(req.server_ids)
    for b in active_batches:
        overlap = req_server_set.intersection(b.server_ids or [])
        if overlap:
            conflicts.append({
                "batch_id": b.id,
                "batch_status": b.status,
                "overlapping_server_ids": sorted(overlap),
            })
    if conflicts:
        errors.append(TestBatchPrecheckError(
            code="server_in_active_batch",
            message=(
                f"{len(conflicts)} active batch(es) already own one or more "
                f"of the selected servers"
            ),
            details={"conflicts": conflicts},
        ))

    # Rule 4: non-OS snapshots require explicit confirm.
    if not req.confirm_cleanup_non_os_snapshots:
        dirty: List[dict] = []
        for server in servers:
            non_root = (
                session.query(SnapshotORM)
                .filter(
                    SnapshotORM.server_id == server.id,
                    SnapshotORM.parent_id.isnot(None),
                )
                .all()
            )
            if non_root:
                dirty.append({
                    "server_id": server.id,
                    "hostname": server.hostname,
                    "non_os_snapshot_ids": [s.id for s in non_root],
                    "non_os_snapshot_names": [s.name for s in non_root],
                })
        if dirty:
            errors.append(TestBatchPrecheckError(
                code="non_os_snapshots_require_confirm",
                message=(
                    f"{len(dirty)} server(s) have non-OS snapshots that must "
                    f"be cleaned up before the batch can run. Resubmit with "
                    f"confirm_cleanup_non_os_snapshots=true."
                ),
                details={"servers": dirty},
            ))

    return errors
