"""Core logic for exporting test-run results to the common GCS storage area.

Shared by the web API (`api/export.py`, the Data Export page) and the CLI
(`setup/export_to_gcs.py`) so there is one code path. Bucket layout, identity
rules and overwrite semantics follow `orchestrator/docs/COMMON_STORAGE_DECISIONS.md`
and the standalone collector; see also GROUPED_TEST_ORM_MAP.md §6.3 for version
resolution.

Tracking: every EXECUTE attempt (success or failure) is recorded as a
`GcsExportEventORM` row -- the append-only audit + error log the Data Export
page reads. Dry runs return a preview and write nothing.

Background exports (the web UI, see services/gcs_export_jobs.py) write their
event row FIRST with status 'running' and pass a ProgressSink, which updates
progress_done/total/detail + heartbeat_at per uploaded object and commits, so
a polling UI can show live progress and spot a hang. The CLI passes no sink
and keeps the old record-at-the-end behaviour.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SAFE_CHARS = re.compile(r"[^A-Za-z0-9._-]")
SCHEMA_VERSION = "1.1"          # 1.1: agent-set path level + manifest "agent_set"
# Path level used when an agent run has no agent set (old standalone runs), so
# every agent path has the same depth.
NO_AGENT_SET = "_no_set"

RUNNING = "running"
INTERRUPTED = "interrupted"
# A running export with no progress write for this long is shown as stalled.
# Generous because one large JTL is a single upload with no intermediate tick.
STALL_AFTER_SEC = 600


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


def agent_set_for_run(session, run_id: int) -> Optional[Dict[str, Any]]:
    """{"id", "name"} of the agent set a run tested (grouped-test child), or None."""
    from orchestrator.models.orm import TestBatchChildRunORM
    link = (session.query(TestBatchChildRunORM)
            .filter(TestBatchChildRunORM.baseline_test_run_id == run_id).first())
    if link is None:
        return None
    return {"id": link.agent_set_id, "name": link.agent_set_name}


def build_manifest(run, server, version: Optional[str], version_source: str,
                   files: List[Tuple[Path, str]],
                   agent_set: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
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
        "agent_set": agent_set,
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

    @property
    def object_count(self) -> int:
        """Objects an upload writes: every file + manifest + _EXPORT_COMPLETE per host."""
        return sum(len(h["files"]) + 2 for h in self.hosts.values())


# ---------------------------------------------------------------------------
# live progress (background exports)
# ---------------------------------------------------------------------------
class ProgressSink:
    """Writes live progress onto the export's event row(s) and commits, so
    another session (the polling UI) sees it while the upload is still going.

    `event` is the top-level row (the run, or the batch); for a batch,
    begin_run() attaches the current child's row so it shows its own counter.
    """

    def __init__(self, session, event, total: int):
        self.session = session
        self.event = event
        self.total = total
        self.done = 0
        self.run_event = None
        self.run_total = 0
        self.run_done = 0

    def begin_run(self, run_event, run_total: int) -> None:
        self.run_event, self.run_total, self.run_done = run_event, run_total, 0
        self._write(None)

    def end_run(self) -> None:
        self.run_event = None

    def note(self, detail: str) -> None:
        """Record what is being uploaded right now (before a possibly slow upload)."""
        self._write(detail)

    def step(self, detail: Optional[str] = None, n: int = 1) -> None:
        self.done += n
        self.run_done += n
        self._write(detail)

    def _write(self, detail: Optional[str]) -> None:
        now = datetime.utcnow()
        rows = [(self.event, self.done, self.total)]
        if self.run_event is not None:
            rows.append((self.run_event, self.run_done, self.run_total))
        for ev, done, total in rows:
            ev.progress_done = done
            ev.progress_total = total
            if detail is not None:
                ev.progress_detail = detail[:500]
            ev.heartbeat_at = now
        self.session.commit()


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
    # Agent runs are filed per agent set too: two sets sharing a main agent +
    # version (e.g. Falcon Only vs Falcon + Tanium) on the same host would
    # otherwise write the same objects and silently overwrite each other.
    agent_set = None if plan.is_baseline else agent_set_for_run(session, run.id)
    set_dir = sanitize(agent_set["name"]) if agent_set else NO_AGENT_SET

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
            run_root = (f"{root}/{sanitize(run.main_agent.name)}/{sanitize(version)}/"
                        f"{set_dir}/{host}")

        files = ([(p, f"{run_root}/stats/{p.name}") for p in stats_files]
                 + [(p, f"{run_root}/transactions/{p.name}") for p in jtl_files])
        plan.hosts[host] = {
            "run_root": run_root, "files": files,
            "manifest": build_manifest(run, server, version, version_source, files,
                                       agent_set=agent_set),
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


def execute_plan(client, bucket_name: str, plan: RunPlan, force: bool,
                 progress: Optional[ProgressSink] = None) -> Dict[str, Any]:
    """Upload a planned run. Never raises for expected upload errors -- they
    are collected into host_errors so the caller can record them. A baseline
    that is already in the bucket (and not forced) is a SKIP, not an error:
    the data is complete, so it must not drag the status to partial.
    With a ProgressSink, every object counts one step (skipped/failed hosts
    advance by their remaining objects so the bar still reaches 100%)."""
    bucket = client.bucket(bucket_name)
    uploaded = 0
    object_roots: List[str] = []
    host_errors: List[Dict[str, Any]] = []
    skips: List[Dict[str, Any]] = []

    for host, hplan in plan.hosts.items():
        run_root = hplan["run_root"]
        host_objects = len(hplan["files"]) + 2
        host_done = 0
        try:
            if plan.is_baseline:
                if progress:
                    progress.note(f"run {plan.run_id} {host}: checking bucket for existing baseline")
                existing = list(client.list_blobs(bucket_name, prefix=run_root + "/",
                                                  max_results=1))
                if existing and not force:
                    skips.append({
                        "run_id": plan.run_id, "host": host, "stage": "skip",
                        "message": "baseline already in bucket -- skipped "
                                   "(use force to replace)"})
                    if progress:
                        progress.step(f"run {plan.run_id} {host}: already in bucket, skipped",
                                      n=host_objects)
                    continue
            for local, remote in hplan["files"]:
                if progress:
                    size_mb = local.stat().st_size / (1024 * 1024)
                    progress.note(f"run {plan.run_id} {host}: uploading {local.name} "
                                  f"({size_mb:.1f} MB)")
                bucket.blob(remote).upload_from_filename(str(local))
                uploaded += 1
                host_done += 1
                if progress:
                    progress.step()
            bucket.blob(f"{run_root}/_run_manifest.json").upload_from_string(
                json.dumps(hplan["manifest"], indent=2), content_type="application/json")
            bucket.blob(f"{run_root}/_EXPORT_COMPLETE").upload_from_string(
                _now_iso(), content_type="text/plain")
            uploaded += 2
            host_done += 2
            if progress:
                progress.step(f"run {plan.run_id} {host}: complete", n=2)
            object_roots.append(run_root)
        except Exception as exc:                                    # noqa: BLE001
            host_errors.append({"run_id": plan.run_id, "host": host,
                                "stage": "upload", "message": f"{type(exc).__name__}: {exc}"})
            if progress:
                progress.step(f"run {plan.run_id} {host}: FAILED -- {type(exc).__name__}",
                              n=host_objects - host_done)
    return {"uploaded": uploaded, "object_roots": object_roots,
            "host_errors": host_errors, "skips": skips, "bytes": plan.byte_count}


def overwrite_check(client, bucket_name: str, plan: RunPlan) -> List[Dict[str, Any]]:
    """Preview-time check: for every planned host folder that already holds a
    dataset, say whose it is. level 'replace' = a DIFFERENT run is there and
    this upload replaces it; 'same' = this run was uploaded before. Read-only:
    one listing + one small manifest read per host."""
    out: List[Dict[str, Any]] = []
    for host, hp in plan.hosts.items():
        name = f"{hp['run_root']}/_run_manifest.json"
        found = list(client.list_blobs(bucket_name, prefix=name, max_results=1))
        if not found or found[0].name != name:
            continue
        when = iso(getattr(found[0], "updated", None))
        try:
            m = json.loads(client.bucket(bucket_name).blob(name).download_as_bytes())
        except Exception as exc:                                     # noqa: BLE001
            out.append({"host": host, "level": "replace", "existing_run_id": None,
                        "message": f"folder already holds data (manifest unreadable: "
                                   f"{type(exc).__name__}) -- this upload replaces it"})
            continue
        prev = (m.get("run") or {})
        prev_id = prev.get("id")
        if prev_id == plan.run_id:
            msg = (f"already uploaded{' ' + when if when else ''} -- "
                   + ("skipped unless Force is ticked" if plan.is_baseline
                      else "uploading again replaces it"))
            out.append({"host": host, "level": "same", "existing_run_id": prev_id,
                        "message": msg})
        else:
            aset = (m.get("agent_set") or {}).get("name")
            out.append({"host": host, "level": "replace", "existing_run_id": prev_id,
                        "message": f"will REPLACE run #{prev_id} ({prev.get('name') or '?'}"
                                   f"{', ' + aset if aset else ''}) uploaded "
                                   f"{when or '?'}"})
    return out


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


def finalize_event(ev, *, status: str, object_roots=None, files_uploaded: int = 0,
                   byte_count: int = 0, error_message: Optional[str] = None,
                   error_detail=None, covered_run_ids=None) -> None:
    """Close out an event that was written up-front as 'running'."""
    ev.status = status
    ev.object_roots = object_roots or []
    ev.files_uploaded = files_uploaded
    ev.bytes = byte_count
    ev.error_message = error_message
    ev.error_detail = error_detail or []
    if covered_run_ids is not None:
        ev.covered_run_ids = covered_run_ids
    ev.completed_at = datetime.utcnow()
    ev.heartbeat_at = ev.completed_at


def _record_or_finalize(session, event, **fields):
    """Finalize a pre-written running `event`, or insert a new row (CLI path)."""
    if event is None:
        return record_event(session, **fields)
    finalize_event(event, status=fields["status"],
                   object_roots=fields.get("object_roots"),
                   files_uploaded=fields.get("files_uploaded", 0),
                   byte_count=fields.get("byte_count", 0),
                   error_message=fields.get("error_message"),
                   error_detail=fields.get("error_detail"),
                   covered_run_ids=fields.get("covered_run_ids"))
    session.flush()
    return event


def planned_object_count(session, run_ids: List[int], results_dir: Path,
                         prefix: str) -> int:
    """Total objects an execute of these runs would write (progress denominator)."""
    return sum(plan_run(session, rid, results_dir, prefix).object_count
               for rid in run_ids if rid)


# ---------------------------------------------------------------------------
# high-level export (used by API + CLI)
# ---------------------------------------------------------------------------
def export_run(session, run_id: int, *, kind: str, gcp: Dict[str, Any],
               bucket: str, prefix: str, results_dir: Path, gcp_config_path: Path,
               execute: bool, force: bool, triggered_by: Optional[str] = None,
               record: bool = True, event=None,
               progress: Optional[ProgressSink] = None,
               preview_client=None) -> Dict[str, Any]:
    """Plan and (if execute) upload one baseline or individual run.

    kind: 'baseline' or 'individual' -- only affects the recorded event label.
    Records a GcsExportEventORM when execute and record are both true -- by
    finalizing `event` when the caller already wrote it as 'running'
    (background path), else by inserting a new row at the end (CLI path).
    Returns a summary dict (also used for the dry-run preview). A dry run
    given `preview_client` also reports what each upload would replace
    (result["overwrites"], see overwrite_check).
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
        if execute and progress is not None and plan.object_count:
            # Planned hosts are not uploaded when any host failed to plan
            # (all-or-nothing); advance past them so the bar can finish.
            progress.step(f"run {run_id}: not exported -- plan errors",
                          n=plan.object_count)
        status = _status_from(execute, planned, [], False)
        error_detail = [{"run_id": run_id, "host": None, "stage": "plan", "message": e}
                        for e in plan.errors]
        result["status"] = status
        if not execute and preview_client is not None and plan.hosts:
            try:
                result["overwrites"] = overwrite_check(preview_client, bucket, plan)
            except Exception as exc:                                 # noqa: BLE001
                result["warnings"] = list(result["warnings"]) + [
                    f"could not check the bucket for existing data: "
                    f"{type(exc).__name__}: {exc}"]
        if execute and record:      # a real attempt that failed to even plan
            _record_or_finalize(session, event, target_kind=kind, status=status,
                                baseline_test_run_id=run_id, prefix=prefix, bucket=bucket,
                                dry_run=False, forced=force,
                                error_message="; ".join(plan.errors) or None,
                                error_detail=error_detail, triggered_by=triggered_by,
                                started_at=started)
        return result

    client = gcs_client(gcp, gcp_config_path)
    up = execute_plan(client, bucket, plan, force, progress=progress)
    status = _status_from(True, True, up["host_errors"],
                          up["uploaded"] > 0 or bool(up["skips"]))
    result.update({"status": status, "files_uploaded": up["uploaded"],
                   "bytes": up["bytes"], "object_roots": up["object_roots"],
                   "host_errors": up["host_errors"], "skips": up["skips"]})
    if record:
        _record_or_finalize(session, event, target_kind=kind, status=status,
                            baseline_test_run_id=run_id, bucket=bucket, prefix=prefix,
                            object_roots=up["object_roots"], files_uploaded=up["uploaded"],
                            byte_count=up["bytes"], dry_run=False, forced=force,
                            error_message=_summarize(up["host_errors"]),
                            error_detail=up["host_errors"] + up["skips"],
                            triggered_by=triggered_by, started_at=started)
    return result


def not_exportable_reason(run) -> Optional[str]:
    """Why a run must not go to GCP, or None when it may: only COMPLETED runs
    whose verdict is not 'failed' are exported (failed tests stay out)."""
    from orchestrator.models.enums import BaselineTestState
    if run is None:
        return "run not found"
    if run.state != BaselineTestState.completed:
        return f"state is {run.state.value}, not completed"
    if run.verdict is not None and run.verdict.value == "failed":
        return "verdict is failed"
    return None


def _batch_children(session, batch_id: int):
    from orchestrator.models.orm import BaselineTestRunORM, TestBatchChildRunORM
    children = (session.query(TestBatchChildRunORM)
                .filter(TestBatchChildRunORM.batch_id == batch_id)
                .order_by(TestBatchChildRunORM.execution_order).all())
    return [(c.baseline_test_run_id,
             not_exportable_reason(session.get(BaselineTestRunORM, c.baseline_test_run_id)))
            for c in children]


def batch_run_ids(session, batch_id: int) -> List[int]:
    """[parent baseline, exportable child runs in execution order] of a grouped
    test. Failed / not-completed children are left out (batch_skipped_runs)."""
    from orchestrator.models.orm import TestBatchORM
    batch = session.get(TestBatchORM, batch_id)
    if batch is None:
        return []
    return [batch.os_parent_test_id] + [rid for rid, why in _batch_children(session, batch_id)
                                        if why is None]


def batch_skipped_runs(session, batch_id: int) -> List[Dict[str, Any]]:
    """Children of a grouped test that are NOT exported, with the reason."""
    return [{"run_id": rid, "reason": why}
            for rid, why in _batch_children(session, batch_id) if why is not None]


def export_batch(session, batch_id: int, *, gcp: Dict[str, Any], bucket: str,
                 prefix: str, results_dir: Path, gcp_config_path: Path,
                 execute: bool, force: bool, triggered_by: Optional[str] = None,
                 event=None, progress: Optional[ProgressSink] = None,
                 preview_client=None) -> Dict[str, Any]:
    """Export a grouped test: the shared parent baseline + every child run.

    Writes a per-run event for the baseline and each child, plus one summarising
    'batch' event. With a ProgressSink (background path) each per-run event is
    written as 'running' when that run starts and `event` is the pre-written
    batch row. Returns a summary dict.
    """
    from orchestrator.models.orm import TestBatchORM
    started = datetime.utcnow()
    batch = session.get(TestBatchORM, batch_id)
    if batch is None:
        if execute and event is not None:
            finalize_event(event, status="failed",
                           error_message=f"batch {batch_id} not found")
        return {"batch_id": batch_id, "status": "failed",
                "errors": [f"batch {batch_id} not found"], "sub": []}

    sub: List[Dict[str, Any]] = []
    run_ids = batch_run_ids(session, batch_id)
    skipped = batch_skipped_runs(session, batch_id)
    for i, rid in enumerate(run_ids):
        kind = "baseline" if i == 0 else "individual"   # shared parent baseline first
        run_event = None
        if execute and progress is not None:
            run_event = record_event(session, target_kind=kind, status=RUNNING,
                                     baseline_test_run_id=rid, batch_id=batch_id,
                                     bucket=bucket, prefix=prefix, forced=force,
                                     triggered_by=triggered_by,
                                     started_at=datetime.utcnow())
            progress.begin_run(run_event, planned_object_count(
                session, [rid], results_dir, prefix))
        sub.append(export_run(session, rid, kind=kind,
                              gcp=gcp, bucket=bucket, prefix=prefix, results_dir=results_dir,
                              gcp_config_path=gcp_config_path, execute=execute, force=force,
                              triggered_by=triggered_by, event=run_event, progress=progress,
                              preview_client=preview_client))
        if progress is not None:
            progress.end_run()
            session.commit()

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
    error_detail += [{"run_id": s["run_id"], "host": None, "stage": "skip",
                      "message": f"not exported: {s['reason']}"} for s in skipped]
    error_detail += [{"run_id": s["run_id"], "host": None, "stage": "plan", "message": m}
                     for s in sub for m in s.get("errors", [])]
    covered = [s["run_id"] for s in sub]
    files = sum(s.get("files_uploaded", 0) for s in sub)
    byte_count = sum(s.get("bytes", 0) for s in sub)
    roots = [r for s in sub for r in s.get("object_roots", [])]

    if execute:
        _record_or_finalize(session, event, target_kind="batch", status=status,
                            batch_id=batch_id,
                            baseline_test_run_id=batch.os_parent_test_id, bucket=bucket,
                            prefix=prefix, object_roots=roots, files_uploaded=files,
                            byte_count=byte_count, dry_run=False, forced=force,
                            error_message=(f"{n_fail} of {len(sub)} datasets failed"
                                           if n_fail else None),
                            error_detail=error_detail, covered_run_ids=covered,
                            triggered_by=triggered_by, started_at=started)
    return {"batch_id": batch_id, "status": status, "sub": sub, "skipped": skipped,
            "files_uploaded": files, "bytes": byte_count, "covered_run_ids": covered}


def _summarize(host_errors: List[Dict[str, Any]]) -> Optional[str]:
    if not host_errors:
        return None
    return f"{len(host_errors)} host(s) failed: " + "; ".join(
        f"{e.get('host') or '?'}: {e['message']}" for e in host_errors[:3])


# ---------------------------------------------------------------------------
# validation + gating (Tests page + CLI)
# ---------------------------------------------------------------------------
def _read_events(session):
    """Query for READ-ONLY lookups of gcs_export_events (status chips, history,
    coverage). On SQL Server a plain locking read of this table deadlocks with
    a background export committing its progress rows (seen: error 1205 on the
    status-map scan), so reads skip shared locks there -- a status display may
    see a progress value one tick early, which is harmless. PostgreSQL readers
    never block writers; the hint is ignored on other dialects."""
    from orchestrator.models.orm import GcsExportEventORM
    return (session.query(GcsExportEventORM)
            .with_hint(GcsExportEventORM, "WITH (NOLOCK)", "mssql"))


def baseline_exported(session, run_id: int) -> bool:
    """True once the run has a successful real (non-dry) export recorded."""
    from orchestrator.models.orm import GcsExportEventORM
    # `== False`, not `.is_(False)`: IS 0 is a T-SQL syntax error on SQL Server.
    return (_read_events(session)
            .filter(GcsExportEventORM.baseline_test_run_id == run_id,
                    GcsExportEventORM.status == "success",
                    GcsExportEventORM.dry_run == False)             # noqa: E712
            .first()) is not None


def is_stalled(ev) -> bool:
    """A running export whose last progress write is older than STALL_AFTER_SEC."""
    if ev.status != RUNNING:
        return False
    last = ev.heartbeat_at or ev.started_at or ev.completed_at
    return last is not None and datetime.utcnow() - last > timedelta(seconds=STALL_AFTER_SEC)


def active_export(session, *, run_id: Optional[int] = None,
                  batch_id: Optional[int] = None):
    """The live (running, not stalled) export of this run or batch, or None.
    Used to refuse a second concurrent upload of the same dataset."""
    from orchestrator.models.orm import GcsExportEventORM
    q = _read_events(session).filter(GcsExportEventORM.status == RUNNING)
    if batch_id is not None:
        q = q.filter(GcsExportEventORM.batch_id == batch_id,
                     GcsExportEventORM.target_kind == "batch")
    else:
        q = q.filter(GcsExportEventORM.baseline_test_run_id == run_id,
                     GcsExportEventORM.target_kind != "batch")
    for ev in q.all():
        if not is_stalled(ev):
            return ev
    return None


def mark_interrupted(session, reason: str) -> int:
    """Startup: no export thread survives a restart, so flip leftover
    'running' rows to 'interrupted'. Returns how many were flipped."""
    from orchestrator.models.orm import GcsExportEventORM
    rows = (session.query(GcsExportEventORM)
            .filter(GcsExportEventORM.status == RUNNING).all())
    for ev in rows:
        ev.status = INTERRUPTED
        ev.error_message = reason
        ev.completed_at = datetime.utcnow()
    return len(rows)


def progress_fields(ev) -> Dict[str, Any]:
    return {"progress_done": ev.progress_done, "progress_total": ev.progress_total,
            "progress_detail": ev.progress_detail,
            "heartbeat_at": iso(ev.heartbeat_at), "started_at": iso(ev.started_at),
            "stalled": is_stalled(ev)}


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
    q = _read_events(session)
    if run_id is not None:
        q = q.filter(GcsExportEventORM.baseline_test_run_id == run_id)
    if batch_id is not None:
        q = q.filter(GcsExportEventORM.batch_id == batch_id)
    rows = q.order_by(GcsExportEventORM.completed_at.desc()).limit(limit).all()
    return [event_row(ev) for ev in rows]


def event_row(ev) -> Dict[str, Any]:
    """One event serialized for the UI (history modal + progress polling)."""
    return {
        "id": ev.id, "target_kind": ev.target_kind, "status": ev.status,
        "run_id": ev.baseline_test_run_id, "batch_id": ev.batch_id,
        "files_uploaded": ev.files_uploaded, "bytes": ev.bytes,
        "dry_run": ev.dry_run, "forced": ev.forced,
        "error_message": ev.error_message, "error_detail": ev.error_detail or [],
        "object_roots": ev.object_roots or [],
        "covered_run_ids": ev.covered_run_ids or [],
        "triggered_by": ev.triggered_by, "completed_at": iso(ev.completed_at),
        **progress_fields(ev),
    }


# ---------------------------------------------------------------------------
# overview (Tests page status chips)
# ---------------------------------------------------------------------------
def _event_summary(ev) -> Dict[str, Any]:
    return {"status": ev.status, "exported_at": iso(ev.completed_at),
            "files": ev.files_uploaded, "bytes": ev.bytes,
            "dry_run": ev.dry_run, "error_message": ev.error_message,
            "event_id": ev.id, **progress_fields(ev)}


def latest_events(session) -> Tuple[Dict[int, Any], Dict[int, Any]]:
    """(run_id -> latest run-level event summary, batch_id -> latest batch event)."""
    from orchestrator.models.orm import GcsExportEventORM
    run_latest: Dict[int, Any] = {}
    batch_latest: Dict[int, Any] = {}
    events = (_read_events(session)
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


# ---------------------------------------------------------------------------
# coverage: which completed runs are (not) in the bucket (GCP Data page)
# ---------------------------------------------------------------------------
def coverage_rows(session) -> List[Dict[str, Any]]:
    """Every completed baseline-compare run with its latest export status and
    whether it has EVER been exported successfully (`in_gcp`). Agent/version
    come from the same sources the exporter uses for the bucket path, so a
    row here and a dataset in the bucket carry the same identity.
    Agent / set / version labels come from services/run_identity (shared with
    the Tests page filters).
    """
    from orchestrator.models.orm import (
        BaselineTestRunORM, GcsExportEventORM, TestBatchORM,
    )
    from orchestrator.models.enums import BaselineTestState, BaselineTestType
    from orchestrator.services.run_identity import agent_identity_map

    runs = (session.query(BaselineTestRunORM)
            .filter(BaselineTestRunORM.state == BaselineTestState.completed)
            .order_by(BaselineTestRunORM.id.desc()).all())
    run_latest, _ = latest_events(session)
    last_success: Dict[int, Any] = {}
    for ev in (_read_events(session)
               .filter(GcsExportEventORM.status == "success",
                       GcsExportEventORM.target_kind != "batch",
                       GcsExportEventORM.dry_run == False)          # noqa: E712
               .order_by(GcsExportEventORM.completed_at.desc()).all()):
        rid = ev.baseline_test_run_id
        if rid is not None and rid not in last_success:
            last_success[rid] = ev.completed_at

    ident = agent_identity_map(session, runs)
    names = {r.id: r.name for r in runs}
    followed = {r.id: bool(r.gcp_followed) for r in runs}
    batch_ids = {w["batch_id"] for w in ident.values() if w.get("batch_id")}
    batch_names = ({b.id: b.name for b in session.query(TestBatchORM)
                    .filter(TestBatchORM.id.in_(batch_ids)).all()} if batch_ids else {})

    rows: List[Dict[str, Any]] = []
    for run in runs:
        is_baseline = run.test_type == BaselineTestType.new_baseline
        who = ident[run.id]
        targets = [{"server_id": t.target_id,
                    "host": t.target.hostname if t.target else f"#{t.target_id}"}
                   for t in sorted(run.targets, key=lambda t: t.target_id)]
        hosts = [t["host"] for t in targets]
        base_id = run.id if is_baseline else run.parent_run_id
        rows.append({
            "run_id": run.id, "name": run.name,
            "kind": "baseline" if is_baseline else "agent",
            "test_type": run.test_type.value,
            "baseline_run_id": base_id,
            "baseline_name": names.get(base_id) if base_id else None,
            "template": run.scenario.template_type.value if run.scenario else None,
            "agent": who["agent"], "agent_set": who["agent_set"],
            "batch_id": who["batch_id"], "versions": who["versions"],
            "batch_name": batch_names.get(who["batch_id"]),
            "verdict": run.verdict.value if run.verdict else None,
            "hosts": hosts, "targets": targets,
            "baseline_followed": followed.get(base_id),
            "completed_at": iso(run.completed_at),
            "export": run_latest.get(run.id),
            "in_gcp": run.id in last_success,
            "last_exported_at": iso(last_success.get(run.id)),
        })
    if any(r["baseline_name"] is None and r["baseline_run_id"] for r in rows):
        missing = {r["baseline_run_id"] for r in rows
                   if r["baseline_name"] is None and r["baseline_run_id"]}
        for b in (session.query(BaselineTestRunORM)
                  .filter(BaselineTestRunORM.id.in_(missing)).all()):
            for r in rows:
                if r["baseline_run_id"] == b.id:
                    r["baseline_name"] = b.name
                    r["baseline_followed"] = bool(b.gcp_followed)
    return rows
