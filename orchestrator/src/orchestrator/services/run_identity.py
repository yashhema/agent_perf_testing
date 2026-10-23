"""Who-was-tested labels for baseline-compare runs: main agent, agent set and
installed version(s) per run.

Shared by the Tests page filters (GET /api/baseline-tests/agent-labels) and the
GCP Data coverage list (gcs_export.coverage_rows), so both show the same
version the bucket path uses. Version truth is the Phase-A install stamp
(test_batch_server_snapshot_status.installed_package_versions), with the
discovered probe on the target row as fallback -- the same order as
gcs_export.resolve_version_for_server. Link tables are bulk-loaded once.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Tuple


def agent_identity_map(session, runs: Iterable[Any]) -> Dict[int, Dict[str, Any]]:
    """{run_id: {"agent", "agent_set", "batch_id", "versions": [...]}} for the
    given BaselineTestRunORM rows. Baselines get agent/versions empty."""
    from orchestrator.models.enums import BaselineTestType
    from orchestrator.models.orm import (
        TestBatchChildRunORM, TestBatchServerSnapshotStatusORM,
    )
    runs = list(runs)
    links = {c.baseline_test_run_id: c for c in session.query(TestBatchChildRunORM).all()}
    tbss: Dict[Tuple[int, int, int], Any] = {
        (r.batch_id, r.server_id, r.agent_set_id): r.installed_package_versions
        for r in session.query(TestBatchServerSnapshotStatusORM).all()}

    out: Dict[int, Dict[str, Any]] = {}
    for run in runs:
        is_baseline = run.test_type == BaselineTestType.new_baseline
        link = links.get(run.id)
        versions: List[str] = []
        if not is_baseline and run.main_agent_id:
            key = str(run.main_agent_id)
            for t in run.targets:
                ver = None
                if link is not None:
                    ipv = tbss.get((link.batch_id, t.target_id, link.agent_set_id)) or {}
                    info = ipv.get(key) if isinstance(ipv, dict) else None
                    if isinstance(info, dict) and info.get("version"):
                        ver = str(info["version"])
                if ver is None and isinstance(t.agent_versions, dict):
                    agent_name = run.main_agent.name if run.main_agent else None
                    for k in (key, agent_name):
                        val = t.agent_versions.get(k) if k else None
                        if isinstance(val, dict):
                            val = val.get("version")
                        if val:
                            ver = str(val)
                            break
                if ver and ver not in versions:
                    versions.append(ver)
        out[run.id] = {
            "agent": None if is_baseline else (run.main_agent.name if run.main_agent else None),
            "agent_set": link.agent_set_name if link else None,
            "batch_id": link.batch_id if link else None,
            "versions": sorted(versions),
        }
    return out
