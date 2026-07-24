"""Core logic for exporting test-run results to the common GCS storage area.

Shared by the web API (`api/export.py`, the Data Export page) and the CLI
(`setup/export_to_gcs.py`) so there is one code path. Bucket layout, identity
rules and overwrite semantics follow `orchestrator/docs/COMMON_STORAGE_DECISIONS.md`
and the standalone collector; see also GROUPED_TEST_ORM_MAP.md §6.3 for version
resolution.

Tracking: every EXECUTE attempt (success or failure) is recorded as a
`GcsExportEventORM` row -- the append-only audit + error log the Data Export
page reads. Dry runs return a preview and write nothing.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SAFE_CHARS = re.compile(r"[^A-Za-z0-9._-]")
SCHEMA_VERSION = "1.0"


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def sanitize(value: Any) -> str:
    """Path-safe token; the raw value is preserved in the manifest."""
    out = SAFE_CHARS.sub("_", str(value).strip())
    return out or "unknown"


def iso(dt: Any) -> Optional[str]:
    return dt.isoformat() if dt is not None else None


def load_gcp_config(path: Path) -> Dict[str, Any]:
    """Read orchestrator/config/gcs_export.json (bucket/prefix/project/key_file)."""
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


# ---------------------------------------------------------------------------
# identity resolution (GROUPED_TEST_ORM_MAP §6.3)
# ---------------------------------------------------------------------------
def resolve_version_for_server(session, run, server_id: int,
                               target) -> Tuple[Optional[str], str]:
    """Installed main-agent version for one (run, server).

    Truth is stamped at Phase-A install time:
        test_batch_child_runs.agent_set_id (+batch_id)
          -> test_batch_server_snapshot_status(batch, server, agent_set)
          -> installed_package_versions[str(main_agent_id)]["version"]
    Fallback for non-grouped runs: the discovered `agent_versions` probe on the
    target row (a cross-check, not truth; the source is recorded).
    """
    from orchestrator.models.orm import (
        TestBatchChildRunORM, TestBatchServerSnapshotStatusORM,
    )

    agent_id = run.main_agent_id
    tbcr = (session.query(TestBatchChildRunORM)
            .filter(TestBatchChildRunORM.baseline_test_run_id == run.id)
            .first())
    if tbcr is not None:
        tbss = (session.query(TestBatchServerSnapshotStatusORM)
                .filter(TestBatchServerSnapshotStatusORM.batch_id == tbcr.batch_id,
                        TestBatchServerSnapshotStatusORM.server_id == server_id,
                        TestBatchServerSnapshotStatusORM.agent_set_id == tbcr.agent_set_id)
                .first())
        if tbss is not None and tbss.installed_package_versions:
            info = tbss.installed_package_versions.get(str(agent_id))
            if isinstance(info, dict) and info.get("version"):
                return str(info["version"]), "installed_package_versions"

    probe = target.agent_versions if target is not None else None
    if isinstance(probe, dict):
        agent_name = run.main_agent.name if run.main_agent else None
        for key in (str(agent_id), agent_name):
            if key is None:
                continue
            val = probe.get(key)
            if isinstance(val, dict):
                val = val.get("version")
            if val:
                return str(val), "discovered_probe"
    return None, "unresolved"


def build_manifest(run, server, version: Optional[str], version_source: str,
                   files: List[Tuple[Path, str]]) -> Dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "lab": "server",
        "exporter": "services/gcs_export.py",
        "template": run.scenario.template_type.value if run.scenario else None,
        "run": {
            "id": run.id, "name": run.name, "test_type": run.test_type.value,
            "parent_run_id": run.parent_run_id,
            "state": run.state.value if run.state else None,
            "verdict": run.verdict.value if run.verdict else None,
            "cycle_count": run.cycle_count,
            "created_at": iso(run.created_at),
            "completed_at": iso(run.completed_at),
        },
        "server": {"id": server.id, "hostname": server.hostname,
                   "ip_address": server.ip_address},
        "main_agent": {
            "id": run.main_agent_id,
            "name": run.main_agent.name if run.main_agent else None,
            "version": version, "version_source": version_source,
        },
        "files": [remote.rsplit("/", 1)[-1] for _, remote in files],
    }


# ---------------------------------------------------------------------------
# per-run plan
# ---------------------------------------------------------------------------
class RunPlan:
    def __init__(self, run_id: int):
        self.run_id = run_id
        self.errors: List[str] = []
        self.warnings: List[str] = []
        self.hosts: Dict[str, Dict[str, Any]] = {}
        self.is_baseline = False
        self.run_dir: Optional[Path] = None

    @property
    def byte_count(self) -> int:
        return sum(local.stat().st_size
                   for h in self.hosts.values() for local, _ in h["files"])


def plan_run(session, run_id: int, results_dir: Path, prefix: str) -> RunPlan:
    from orchestrator.models.orm import BaselineTestRunORM
    from orchestrator.models.enums import BaselineTestType

    plan = RunPlan(run_id)
    run = session.get(BaselineTestRunORM, run_id)
    if run is None:
        plan.errors.append(f"run {run_id} not found in baseline_test_runs")
        return plan

    plan.run_dir = results_dir / str(run_id)
    if not plan.run_dir.is_dir():
        plan.errors.append(f"no results directory: {plan.run_dir}")
        return plan

    template = sanitize(run.scenario.template_type.value if run.scenario else None)
    root = f"{prefix.strip('/')}/server/{template}"
    plan.is_baseline = run.test_type == BaselineTestType.new_baseline

    if plan.is_baseline:
        run_root_base = f"{root}/baseline/{run.id}"
    else:
        if not run.parent_run_id:
            plan.errors.append(
                f"run {run_id} is an agent run ({run.test_type.value}) with no "
                f"parent_run_id -- refusing (would be filed under a baseline "
                f"that does not exist)")
            return plan
        if not run.main_agent_id:
            plan.errors.append(
                f"run {run_id} has no main_agent_id -- cannot build the "
                f"<agent>/<version> path")
            return plan
        run_root_base = None

    if (plan.run_dir / "stats").is_dir() and not any(plan.run_dir.glob("server_*")):
        plan.warnings.append(
            f"run {run_id} uses the OLD live-compare layout -- not supported, skipping")
        return plan

    for target in sorted(run.targets, key=lambda t: t.target_id):
        server = target.target
        host = sanitize(server.hostname)
        sdir = plan.run_dir / f"server_{server.id}"
        if not sdir.is_dir():
            plan.warnings.append(f"server_{server.id} ({server.hostname}): no directory -- skipped")
            continue

        # Calibration JTLs excluded BY PATH: they sit inside logs/ dirs.
        stats_files = sorted(p for p in (sdir / "stats").glob("*.json") if "logs" not in p.parts)
        jtl_files = sorted(p for p in (sdir / "jtl").glob("*.jtl") if "logs" not in p.parts)
        if not stats_files and not jtl_files:
            plan.warnings.append(f"server_{server.id} ({server.hostname}): no stats/jtl -- skipped")
            continue

        if plan.is_baseline:
            version, version_source = None, "n/a (baseline)"
            run_root = f"{run_root_base}/{host}"
        else:
            version, version_source = resolve_version_for_server(session, run, server.id, target)
            if not version:
                plan.errors.append(
                    f"server_{server.id} ({server.hostname}): main-agent version "
                    f"unresolved -- refusing this host (version is the dataset "
                    f"identity; 'unknown' would collide)")
                continue
            run_root = f"{root}/{sanitize(run.main_agent.name)}/{sanitize(version)}/{host}"

        files = ([(p, f"{run_root}/stats/{p.name}") for p in stats_files]
                 + [(p, f"{run_root}/transactions/{p.name}") for p in jtl_files])
        plan.hosts[host] = {
            "run_root": run_root, "files": files,
            "manifest": build_manifest(run, server, version, version_source, files),
        }
    if not plan.hosts and not plan.errors:
        plan.errors.append(f"run {run_id}: nothing to export")
    return plan


# ---------------------------------------------------------------------------
# GCS client + upload
# ---------------------------------------------------------------------------
def gcs_client(gcp: Dict[str, Any], gcp_config_path: Path):
    from google.cloud import storage
    from google.oauth2 import service_account

    key_file = gcp.get("key_file")
    if key_file:
        key_path = Path(key_file)
        if not key_path.is_absolute():
            key_path = gcp_config_path.parent / key_path
        if not key_path.exists():
            raise FileNotFoundError(f"key_file not found: {key_path}")
        creds = service_account.Credentials.from_service_account_file(str(key_path))
        return storage.Client(project=gcp.get("project_id"), credentials=creds)
    return storage.Client(project=gcp.get("project_id"))


def _now_iso() -> str:
    return datetime.utcnow().isoformat() + "Z"


def execute_plan(client, bucket_name: str, plan: RunPlan, force: bool
                 ) -> Dict[str, Any]:
    """Upload a planned run. Never raises for expected upload errors -- they
    are collected into host_errors so the caller can record them. A baseline
    that is already in the bucket (and not forced) is a SKIP, not an error:
    the data is complete, so it must not drag the status to partial."""
    bucket = client.bucket(bucket_name)
    uploaded = 0
    object_roots: List[str] = []
    host_errors: List[Dict[str, Any]] = []
    skips: List[Dict[str, Any]] = []

    for host, hplan in plan.hosts.items():
        run_root = hplan["run_root"]
        try:
            if plan.is_baseline:
                existing = list(client.list_blobs(bucket_name, prefix=run_root + "/",
                                                  max_results=1))
                if existing and not force:
                    skips.append({
                        "run_id": plan.run_id, "host": host, "stage": "skip",
                        "message": "baseline already in bucket -- skipped "
                                   "(use force to replace)"})
                    continue
            for local, remote in hplan["files"]:
                bucket.blob(remote).upload_from_filename(str(local))
                uploaded += 1
            bucket.blob(f"{run_root}/_run_manifest.json").upload_from_string(
                json.dumps(hplan["manifest"], indent=2), content_type="application/json")
            bucket.blob(f"{run_root}/_EXPORT_COMPLETE").upload_from_string(
                _now_iso(), content_type="text/plain")
            uploaded += 2
            object_roots.append(run_root)
        except Exception as exc:                                    # noqa: BLE001
            host_errors.append({"run_id": plan.run_id, "host": host,
                                "stage": "upload", "message": f"{type(exc).__name__}: {exc}"})
    return {"uploaded": uploaded, "object_roots": object_roots,
            "host_errors": host_errors, "skips": skips, "bytes": plan.byte_count}


# ---------------------------------------------------------------------------
# event recording
# ---------------------------------------------------------------------------
def _status_from(execute: bool, planned: bool, host_errors: List[Dict[str, Any]],
                 any_uploaded: bool) -> str:
    if not execute:
        return "dry_run"
    if not planned:
        return "failed"
    if host_errors and any_uploaded:
        return "partial"
    if host_errors:
        return "failed"
    return "success"


def record_event(session, *, target_kind: str, status: str,
                 baseline_test_run_id: Optional[int] = None,
                 batch_id: Optional[int] = None, bucket: Optional[str] = None,
                 prefix: Optional[str] = None, object_roots=None,
                 files_uploaded: int = 0, byte_count: int = 0,
                 dry_run: bool = False, forced: bool = False,
                 error_message: Optional[str] = None, error_detail=None,
                 covered_run_ids=None, triggered_by: Optional[str] = None,
                 started_at: Optional[datetime] = None):
    from orchestrator.models.orm import GcsExportEventORM
    ev = GcsExportEventORM(
        target_kind=target_kind, status=status,
        baseline_test_run_id=baseline_test_run_id, batch_id=batch_id,
        bucket=bucket, prefix=prefix, object_roots=object_roots or [],
        files_uploaded=files_uploaded, bytes=byte_count,
        dry_run=dry_run, forced=forced, error_message=error_message,
        error_detail=error_detail or [], covered_run_ids=covered_run_ids or [],
        triggered_by=triggered_by, started_at=started_at,
        completed_at=datetime.utcnow(),
    )
    session.add(ev)
    session.flush()
    return ev


# ---------------------------------------------------------------------------
# high-level export (used by API + CLI)
# ---------------------------------------------------------------------------
def export_run(session, run_id: int, *, kind: str, gcp: Dict[str, Any],
               bucket: str, prefix: str, results_dir: Path, gcp_config_path: Path,
               execute: bool, force: bool, triggered_by: Optional[str] = None,
               record: bool = True) -> Dict[str, Any]:
    """Plan and (if execute) upload one baseline or individual run.

    kind: 'baseline' or 'individual' -- only affects the recorded event label.
    Records a GcsExportEventORM when execute and record are both true.
    Returns a summary dict (also used for the dry-run preview).
    """
    started = datetime.utcnow()
    plan = plan_run(session, run_id, results_dir, prefix)
    planned = bool(plan.hosts) and not plan.errors

    result: Dict[str, Any] = {
        "run_id": run_id, "kind": kind, "planned": planned,
        "warnings": plan.warnings, "errors": plan.errors,
        "hosts": {h: {"run_root": hp["run_root"],
                      "files": [r for _, r in hp["files"]]}
                  for h, hp in plan.hosts.items()},
        "files_uploaded": 0, "bytes": plan.byte_count if planned else 0,
        "object_roots": [], "host_errors": [],
    }

    if not execute or not planned:
        status = _status_from(execute, planned, [], False)
        error_detail = [{"run_id": run_id, "host": None, "stage": "plan", "message": e}
                        for e in plan.errors]
        result["status"] = status
        if execute and record:      # a real attempt that failed to even plan
            record_event(session, target_kind=kind, status=status,
                         baseline_test_run_id=run_id, prefix=prefix, bucket=bucket,
                         dry_run=False, forced=force,
                         error_message="; ".join(plan.errors) or None,
                         error_detail=error_detail, triggered_by=triggered_by,
                         started_at=started)
        return result

    client = gcs_client(gcp, gcp_config_path)
    up = execute_plan(client, bucket, plan, force)
    status = _status_from(True, True, up["host_errors"],
                          up["uploaded"] > 0 or bool(up["skips"]))
    result.update({"status": status, "files_uploaded": up["uploaded"],
                   "bytes": up["bytes"], "object_roots": up["object_roots"],
                   "host_errors": up["host_errors"], "skips": up["skips"]})
    if record:
        record_event(session, target_kind=kind, status=status,
                     baseline_test_run_id=run_id, bucket=bucket, prefix=prefix,
                     object_roots=up["object_roots"], files_uploaded=up["uploaded"],
                     byte_count=up["bytes"], dry_run=False, forced=force,
                     error_message=_summarize(up["host_errors"]),
                     error_detail=up["host_errors"] + up["skips"],
                     triggered_by=triggered_by, started_at=started)
    return result


def export_batch(session, batch_id: int, *, gcp: Dict[str, Any], bucket: str,
                 prefix: str, results_dir: Path, gcp_config_path: Path,
                 execute: bool, force: bool, triggered_by: Optional[str] = None
                 ) -> Dict[str, Any]:
    """Export a grouped test: the shared parent baseline + every child run.

    Writes a per-run event for the baseline and each child, plus one summarising
    'batch' event. Returns a summary dict.
    """
    from orchestrator.models.orm import TestBatchORM, TestBatchChildRunORM
    started = datetime.utcnow()
    batch = session.get(TestBatchORM, batch_id)
    if batch is None:
        return {"batch_id": batch_id, "status": "failed",
                "errors": [f"batch {batch_id} not found"], "sub": []}

    sub: List[Dict[str, Any]] = []
    # shared parent baseline first
    sub.append(export_run(session, batch.os_parent_test_id, kind="baseline",
                          gcp=gcp, bucket=bucket, prefix=prefix, results_dir=results_dir,
                          gcp_config_path=gcp_config_path, execute=execute, force=force,
                          triggered_by=triggered_by))
    children = (session.query(TestBatchChildRunORM)
                .filter(TestBatchChildRunORM.batch_id == batch_id)
                .order_by(TestBatchChildRunORM.execution_order).all())
    for c in children:
        sub.append(export_run(session, c.baseline_test_run_id, kind="individual",
                              gcp=gcp, bucket=bucket, prefix=prefix, results_dir=results_dir,
                              gcp_config_path=gcp_config_path, execute=execute, force=force,
                              triggered_by=triggered_by))

    n_fail = sum(1 for s in sub if s.get("status") in ("failed", "partial"))
    n_ok = sum(1 for s in sub if s.get("status") == "success")
    if not execute:
        status = "dry_run"
    elif n_fail == 0:
        status = "success"
    elif n_ok == 0:
        status = "failed"
    else:
        status = "partial"

    error_detail = [e for s in sub for e in s.get("host_errors", [])]
    error_detail += [e for s in sub for e in s.get("skips", [])]
    error_detail += [{"run_id": s["run_id"], "host": None, "stage": "plan", "message": m}
                     for s in sub for m in s.get("errors", [])]
    covered = [s["run_id"] for s in sub]
    files = sum(s.get("files_uploaded", 0) for s in sub)
    byte_count = sum(s.get("bytes", 0) for s in sub)
    roots = [r for s in sub for r in s.get("object_roots", [])]

    if execute:
        record_event(session, target_kind="batch", status=status, batch_id=batch_id,
                     baseline_test_run_id=batch.os_parent_test_id, bucket=bucket,
                     prefix=prefix, object_roots=roots, files_uploaded=files,
                     byte_count=byte_count, dry_run=False, forced=force,
                     error_message=(f"{n_fail} of {len(sub)} datasets failed"
                                    if n_fail else None),
                     error_detail=error_detail, covered_run_ids=covered,
                     triggered_by=triggered_by, started_at=started)
    return {"batch_id": batch_id, "status": status, "sub": sub,
            "files_uploaded": files, "bytes": byte_count, "covered_run_ids": covered}


def _summarize(host_errors: List[Dict[str, Any]]) -> Optional[str]:
    if not host_errors:
        return None
    return f"{len(host_errors)} host(s) failed: " + "; ".join(
        f"{e.get('host') or '?'}: {e['message']}" for e in host_errors[:3])


# ---------------------------------------------------------------------------
# validation + gating (Tests page + CLI)
# ---------------------------------------------------------------------------
def baseline_exported(session, run_id: int) -> bool:
    """True once the run has a successful real (non-dry) export recorded."""
    from orchestrator.models.orm import GcsExportEventORM
    return (session.query(GcsExportEventORM)
            .filter(GcsExportEventORM.baseline_test_run_id == run_id,
                    GcsExportEventORM.status == "success",
                    GcsExportEventORM.dry_run.is_(False))
            .first()) is not None


def validate_run(session, client, run_id: int, bucket_name: str,
                 results_dir: Path, prefix: str) -> Dict[str, Any]:
    """Ground truth: recompute the plan and diff it against the bucket.
    Read-only. ok=True means every expected file plus the manifest and
    _EXPORT_COMPLETE marker are present for every plannable host."""
    plan = plan_run(session, run_id, results_dir, prefix)
    out: Dict[str, Any] = {"run_id": run_id, "ok": False,
                           "plan_warnings": list(plan.warnings),
                           "plan_errors": list(plan.errors), "hosts": []}
    if not plan.hosts:
        out["plan_errors"].append("no exportable hosts found on this box")
        return out
    ok = not plan.errors
    for host, hplan in plan.hosts.items():
        root = hplan["run_root"]
        present = {b.name: b.size or 0
                   for b in client.list_blobs(bucket_name, prefix=root + "/")}
        expected = [remote for _, remote in hplan["files"]]
        missing = sorted(set(expected) - set(present))
        manifest_ok = f"{root}/_run_manifest.json" in present
        marker_ok = f"{root}/_EXPORT_COMPLETE" in present
        host_ok = not missing and manifest_ok and marker_ok
        ok = ok and host_ok
        out["hosts"].append({
            "host": host, "run_root": root,
            "expected": len(expected), "present": len(present),
            "bytes_in_bucket": sum(present.values()),
            "missing": missing[:20], "missing_count": len(missing),
            "manifest_ok": manifest_ok, "complete_marker_ok": marker_ok,
            "ok": host_ok})
    out["ok"] = ok
    return out


def event_rows(session, run_id: Optional[int] = None,
               batch_id: Optional[int] = None, limit: int = 15) -> List[Dict[str, Any]]:
    """Recent export events, serialized for the UI history modal."""
    from orchestrator.models.orm import GcsExportEventORM
    q = session.query(GcsExportEventORM)
    if run_id is not None:
        q = q.filter(GcsExportEventORM.baseline_test_run_id == run_id)
    if batch_id is not None:
        q = q.filter(GcsExportEventORM.batch_id == batch_id)
    rows = q.order_by(GcsExportEventORM.completed_at.desc()).limit(limit).all()
    return [{
        "id": ev.id, "target_kind": ev.target_kind, "status": ev.status,
        "run_id": ev.baseline_test_run_id, "batch_id": ev.batch_id,
        "files_uploaded": ev.files_uploaded, "bytes": ev.bytes,
        "dry_run": ev.dry_run, "forced": ev.forced,
        "error_message": ev.error_message, "error_detail": ev.error_detail or [],
        "object_roots": ev.object_roots or [],
        "covered_run_ids": ev.covered_run_ids or [],
        "triggered_by": ev.triggered_by, "completed_at": iso(ev.completed_at),
    } for ev in rows]


# ---------------------------------------------------------------------------
# overview (Tests page status chips)
# ---------------------------------------------------------------------------
def _event_summary(ev) -> Dict[str, Any]:
    return {"status": ev.status, "exported_at": iso(ev.completed_at),
            "files": ev.files_uploaded, "bytes": ev.bytes,
            "dry_run": ev.dry_run, "error_message": ev.error_message}


def latest_events(session) -> Tuple[Dict[int, Any], Dict[int, Any]]:
    """(run_id -> latest run-level event summary, batch_id -> latest batch event)."""
    from orchestrator.models.orm import GcsExportEventORM
    run_latest: Dict[int, Any] = {}
    batch_latest: Dict[int, Any] = {}
    events = (session.query(GcsExportEventORM)
              .order_by(GcsExportEventORM.completed_at.desc()).all())
    for ev in events:
        if ev.target_kind == "batch":
            if ev.batch_id is not None and ev.batch_id not in batch_latest:
                batch_latest[ev.batch_id] = _event_summary(ev)
        else:
            rid = ev.baseline_test_run_id
            if rid is not None and rid not in run_latest:
                run_latest[rid] = _event_summary(ev)
    return run_latest, batch_latest


def build_overview_tree(session) -> List[Dict[str, Any]]:
    """Baseline -> Batch -> Individual tree with each node's latest export status."""
    from orchestrator.models.orm import (
        BaselineTestRunORM, TestBatchORM, TestBatchChildRunORM,
    )
    from orchestrator.models.enums import BaselineTestType

    run_latest, batch_latest = latest_events(session)
    baselines = (session.query(BaselineTestRunORM)
                 .filter(BaselineTestRunORM.test_type == BaselineTestType.new_baseline)
                 .order_by(BaselineTestRunORM.id.desc()).all())
    tree: List[Dict[str, Any]] = []
    for b in baselines:
        batches = (session.query(TestBatchORM)
                   .filter(TestBatchORM.os_parent_test_id == b.id)
                   .order_by(TestBatchORM.id.desc()).all())
        batch_nodes = []
        for batch in batches:
            children = (session.query(TestBatchChildRunORM)
                        .filter(TestBatchChildRunORM.batch_id == batch.id)
                        .order_by(TestBatchChildRunORM.execution_order).all())
            child_nodes = []
            for c in children:
                crun = session.get(BaselineTestRunORM, c.baseline_test_run_id)
                child_nodes.append({
                    "run_id": c.baseline_test_run_id,
                    "agent_set_name": c.agent_set_name,
                    "name": (crun.name if crun else None),
                    "state": (crun.state.value if crun and crun.state else None),
                    "export": run_latest.get(c.baseline_test_run_id),
                })
            batch_nodes.append({
                "batch_id": batch.id, "name": batch.name,
                "status": batch.status if hasattr(batch, "status") else None,
                "child_count": len(child_nodes), "children": child_nodes,
                "export": batch_latest.get(batch.id),
            })
        tree.append({
            "run_id": b.id, "name": b.name,
            "template": b.scenario.template_type.value if b.scenario else None,
            "state": b.state.value if b.state else None,
            "created_at": iso(b.created_at),
            "batch_count": len(batch_nodes), "batches": batch_nodes,
            "export": run_latest.get(b.id),
        })
    return tree
