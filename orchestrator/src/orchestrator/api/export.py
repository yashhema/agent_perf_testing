"""Data Export API -- push test-run results to the common GCS storage area.

Backs the Data Export page (Baseline -> Batch -> Individual). All heavy lifting
lives in `services/gcs_export.py`, shared with the `setup/export_to_gcs.py` CLI.
Every execute attempt is recorded as a GcsExportEventORM row (success or
failure), so the page's status chips and error history come straight from the DB.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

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


@router.get("/overview")
def export_overview(session: Session = Depends(get_session)):
    """Baseline -> Batch -> Individual tree with each node's latest export status."""
    cfg = _gcp_and_bucket()
    return {
        "bucket": cfg["bucket"],
        "configured": bool(cfg["bucket"]),
        "tree": gcs_export.build_overview_tree(session),
    }


@router.get("/status-map")
def export_status_map(session: Session = Depends(get_session)):
    """Compact {runs:{run_id:...}, batches:{batch_id:...}} of latest export
    status per run and per batch. Read-only; drives the status chips on the
    Tests page so it stays a quick visual without the export actions."""
    run_latest, batch_latest = gcs_export.latest_events(session)
    return {"runs": run_latest, "batches": batch_latest}


def _run_export(session, run_id, kind, body, user):
    cfg = _gcp_and_bucket()
    _require_bucket(cfg, body.execute)
    try:
        result = gcs_export.export_run(
            session, run_id, kind=kind, gcp=cfg["gcp"], bucket=cfg["bucket"],
            prefix=cfg["prefix"], results_dir=_results_dir(),
            gcp_config_path=_GCP_CONFIG_PATH, execute=body.execute,
            force=body.force, triggered_by=getattr(user, "username", None))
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
    return _run_export(session, run_id, "individual", body, user)


@router.post("/batch/{batch_id}")
def export_batch(batch_id: int, body: ExportRequest = ExportRequest(),
                 session: Session = Depends(get_session),
                 user=Depends(get_current_user)):
    cfg = _gcp_and_bucket()
    _require_bucket(cfg, body.execute)
    try:
        result = gcs_export.export_batch(
            session, batch_id, gcp=cfg["gcp"], bucket=cfg["bucket"],
            prefix=cfg["prefix"], results_dir=_results_dir(),
            gcp_config_path=_GCP_CONFIG_PATH, execute=body.execute,
            force=body.force, triggered_by=getattr(user, "username", None))
    except Exception as exc:                                         # noqa: BLE001
        session.rollback()
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                            detail=f"{type(exc).__name__}: {exc}")
    session.commit()
    return result
