"""Data Export API -- push test-run results to the common GCS storage area.

Backs the export controls on the Tests page (baseline rows + grouped-test
rows: Export / Validate / History). All heavy lifting lives in
`services/gcs_export.py`, shared with the `setup/export_to_gcs.py` CLI.
Every execute attempt is recorded as a GcsExportEventORM row (success or
failure), so the status chips and error history come straight from the DB.
Batch/child exports are gated: the parent baseline must have a successful
export first (its data is the comparison base; children reference it).
A real (execute) export runs in a background thread (services/gcs_export_jobs)
and returns an event id at once; the UI polls GET /events/{id} for progress.
Dry runs stay synchronous -- they only plan.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from orchestrator.models.database import get_session
from orchestrator.services.auth import get_current_user
from orchestrator.services import gcs_export

router = APIRouter(
    prefix="/api/export",
    tags=["export"],
    dependencies=[Depends(get_current_user)],
)

# orchestrator/src/orchestrator/api/export.py -> parents[3] == orchestrator/
_GCP_CONFIG_PATH = Path(__file__).resolve().parents[3] / "config" / "gcs_export.json"


class ExportRequest(BaseModel):
    execute: bool = False       # False = dry-run preview (writes no event)
    force: bool = False         # replace an existing baseline


def _results_dir() -> Path:
    from orchestrator.app import app_config
    return Path(app_config.results_dir)


def _gcp_and_bucket() -> Dict[str, Any]:
    gcp = gcs_export.load_gcp_config(_GCP_CONFIG_PATH)
    bucket = gcp.get("bucket")
    prefix = gcp.get("prefix") or "agentperformancemanagement"
    return {"gcp": gcp, "bucket": bucket, "prefix": prefix}


def _require_bucket(cfg: Dict[str, Any], execute: bool) -> None:
    # A dry run needs no bucket (it never talks to GCS); a real export does.
    if execute and not cfg["bucket"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"No GCS bucket configured. Set 'bucket' in {_GCP_CONFIG_PATH.name} "
                   f"(copy from gcs_export.example.json).")


class ValidateRequest(BaseModel):
    run_id: Optional[int] = None
    batch_id: Optional[int] = None


def _require_parent_exported(session, parent_run_id: Optional[int]) -> None:
    if parent_run_id and not gcs_export.baseline_exported(session, parent_run_id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Baseline run {parent_run_id} has not been exported yet. "
                   f"Export the baseline first -- it is the base the other "
                   f"datasets are compared against.")


@router.get("/events")
def export_events(run_id: Optional[int] = None, batch_id: Optional[int] = None,
                  limit: int = 15, session: Session = Depends(get_session)):
    """Recent export events (history modal), newest first, error_detail included."""
    if run_id is None and batch_id is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="pass run_id or batch_id")
    return gcs_export.event_rows(session, run_id=run_id, batch_id=batch_id,
                                 limit=max(1, min(limit, 50)))


@router.post("/validate")
def validate_transfer(body: ValidateRequest,
                      session: Session = Depends(get_session)):
    """Ground-truth check: diff the bucket against a freshly recomputed plan.
    For a batch this validates the parent baseline plus every child run."""
    cfg = _gcp_and_bucket()
    if not cfg["bucket"]:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="No GCS bucket configured.")
    run_ids = []
    if body.batch_id is not None:
        from orchestrator.models.orm import TestBatchORM
        batch = session.get(TestBatchORM, body.batch_id)
        if batch is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                                detail=f"batch {body.batch_id} not found")
        # failed / not-completed children are never exported, so not expected
        run_ids = gcs_export.batch_run_ids(session, body.batch_id)
    elif body.run_id is not None:
        run_ids = [body.run_id]
    else:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="pass run_id or batch_id")
    try:
        client = gcs_export.gcs_client(cfg["gcp"], _GCP_CONFIG_PATH)
    except Exception as exc:                                         # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"cannot create GCS client: "
                                   f"{type(exc).__name__}: {exc}")
    try:
        results = [gcs_export.validate_run(session, client, rid, cfg["bucket"],
                                           _results_dir(), cfg["prefix"])
                   for rid in run_ids]
    except Exception as exc:                                         # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                            detail=f"{type(exc).__name__}: {exc}")
    return {"ok": all(r["ok"] for r in results), "runs": results}


@router.get("/status-map")
def export_status_map(session: Session = Depends(get_session)):
    """Compact {runs:{run_id:...}, batches:{batch_id:...}} of latest export
    status per run and per batch. Read-only; drives the status chips on the
    Tests page so it stays a quick visual without the export actions."""
    run_latest, batch_latest = gcs_export.latest_events(session)
    return {"runs": run_latest, "batches": batch_latest}


@router.get("/events/{event_id}")
def export_event(event_id: int, session: Session = Depends(get_session)):
    """One export event -- polled by the progress view while it is 'running'."""
    from orchestrator.models.orm import GcsExportEventORM
    ev = session.get(GcsExportEventORM, event_id)
    if ev is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail=f"export event {event_id} not found")
    return gcs_export.event_row(ev)


def _start_background(session, kind, target_id, body, user):
    """Execute path: refuse a duplicate, write the 'running' event, start the
    worker thread, return at once. Progress: GET /api/export/events/{id}."""
    from orchestrator.services import gcs_export_jobs
    cfg = _gcp_and_bucket()
    _require_bucket(cfg, True)
    live = (gcs_export.active_export(session, batch_id=target_id) if kind == "batch"
            else gcs_export.active_export(session, run_id=target_id))
    if live is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"An export of this {kind} is already running "
                   f"(event {live.id}, {live.progress_done or 0}/"
                   f"{live.progress_total or '?'} objects).")
    try:
        event_id = gcs_export_jobs.start_export(
            session, kind=kind, target_id=target_id, force=body.force, cfg=cfg,
            results_dir=_results_dir(), gcp_config_path=_GCP_CONFIG_PATH,
            triggered_by=getattr(user, "username", None))
    except Exception as exc:                                         # noqa: BLE001
        session.rollback()
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                            detail=f"{type(exc).__name__}: {exc}")
    return {"status": gcs_export.RUNNING, "event_id": event_id, "kind": kind,
            "id": target_id}


def _preview_client(cfg):
    """GCS client for the dry-run overwrite check, or None when no bucket is
    configured or credentials fail (the preview then just lacks that check)."""
    if not cfg["bucket"]:
        return None
    try:
        return gcs_export.gcs_client(cfg["gcp"], _GCP_CONFIG_PATH)
    except Exception:                                                # noqa: BLE001
        return None


def _require_exportable(session, run_id):
    """Only completed runs whose verdict is not failed go to GCP."""
    from orchestrator.models.orm import BaselineTestRunORM
    why = gcs_export.not_exportable_reason(session.get(BaselineTestRunORM, run_id))
    if why:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"run {run_id} is not exported to GCP: {why}")


def _run_export(session, run_id, kind, body, user):
    _require_exportable(session, run_id)
    if body.execute:
        return _start_background(session, kind, run_id, body, user)
    cfg = _gcp_and_bucket()
    _require_bucket(cfg, body.execute)
    try:
        result = gcs_export.export_run(
            session, run_id, kind=kind, gcp=cfg["gcp"], bucket=cfg["bucket"],
            prefix=cfg["prefix"], results_dir=_results_dir(),
            gcp_config_path=_GCP_CONFIG_PATH, execute=body.execute,
            force=body.force, triggered_by=getattr(user, "username", None),
            preview_client=_preview_client(cfg))
    except Exception as exc:                                         # noqa: BLE001
        session.rollback()
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                            detail=f"{type(exc).__name__}: {exc}")
    session.commit()
    return result


@router.post("/baseline/{run_id}")
def export_baseline(run_id: int, body: ExportRequest = ExportRequest(),
                    session: Session = Depends(get_session),
                    user=Depends(get_current_user)):
    return _run_export(session, run_id, "baseline", body, user)


@router.post("/individual/{run_id}")
def export_individual(run_id: int, body: ExportRequest = ExportRequest(),
                      session: Session = Depends(get_session),
                      user=Depends(get_current_user)):
    if body.execute:
        from orchestrator.models.orm import BaselineTestRunORM
        run = session.get(BaselineTestRunORM, run_id)
        if run is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                                detail=f"run {run_id} not found")
        _require_parent_exported(session, run.parent_run_id)
    return _run_export(session, run_id, "individual", body, user)


@router.post("/batch/{batch_id}")
def export_batch(batch_id: int, body: ExportRequest = ExportRequest(),
                 session: Session = Depends(get_session),
                 user=Depends(get_current_user)):
    if body.execute:
        from orchestrator.models.orm import TestBatchORM
        batch = session.get(TestBatchORM, batch_id)
        if batch is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                                detail=f"batch {batch_id} not found")
        _require_parent_exported(session, batch.os_parent_test_id)
    if len(gcs_export.batch_run_ids(session, batch_id)) <= 1:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"grouped test {batch_id} has no test to export "
                                   f"(failed or not completed tests are not exported)")
    if body.execute:
        return _start_background(session, "batch", batch_id, body, user)
    cfg = _gcp_and_bucket()
    _require_bucket(cfg, body.execute)
    try:
        result = gcs_export.export_batch(
            session, batch_id, gcp=cfg["gcp"], bucket=cfg["bucket"],
            prefix=cfg["prefix"], results_dir=_results_dir(),
            gcp_config_path=_GCP_CONFIG_PATH, execute=body.execute,
            force=body.force, triggered_by=getattr(user, "username", None),
            preview_client=_preview_client(cfg))
    except Exception as exc:                                         # noqa: BLE001
        session.rollback()
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                            detail=f"{type(exc).__name__}: {exc}")
    session.commit()
    return result
