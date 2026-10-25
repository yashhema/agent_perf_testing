"""Background runner for GCS exports started from the web UI.

An upload of a grouped test can take many minutes, so the HTTP request no
longer waits for it: start_export() writes the event row as 'running' (with
the planned object count), commits, hands the work to a daemon thread and
returns the event id. The thread uses its own DB session and a ProgressSink
that commits progress per uploaded object; the UI polls
GET /api/export/events/{id}.

No thread survives a restart -- app startup flips leftover 'running' rows to
'interrupted' (gcs_export.mark_interrupted), so nothing looks running forever.
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from orchestrator.services import gcs_export

logger = logging.getLogger(__name__)


def start_export(session, *, kind: str, target_id: int, force: bool,
                 cfg: Dict[str, Any], results_dir: Path, gcp_config_path: Path,
                 triggered_by: Optional[str]) -> int:
    """Write the 'running' event, start the worker thread, return the event id.

    kind: 'baseline' | 'individual' | 'batch'.
    """
    if kind == "batch":
        run_ids = gcs_export.batch_run_ids(session, target_id)
        event = gcs_export.record_event(
            session, target_kind="batch", status=gcs_export.RUNNING,
            batch_id=target_id, baseline_test_run_id=run_ids[0] if run_ids else None,
            bucket=cfg["bucket"], prefix=cfg["prefix"], forced=force,
            covered_run_ids=run_ids, triggered_by=triggered_by,
            started_at=datetime.utcnow())
    else:
        run_ids = [target_id]
        event = gcs_export.record_event(
            session, target_kind=kind, status=gcs_export.RUNNING,
            baseline_test_run_id=target_id, bucket=cfg["bucket"], prefix=cfg["prefix"],
            forced=force, triggered_by=triggered_by, started_at=datetime.utcnow())
    event.progress_total = gcs_export.planned_object_count(
        session, run_ids, results_dir, cfg["prefix"])
    event.progress_done = 0
    event.progress_detail = "queued"
    event.heartbeat_at = datetime.utcnow()
    session.commit()

    thread = threading.Thread(
        target=_worker, name=f"gcs-export-{event.id}", daemon=True,
        args=(event.id, kind, target_id, force, cfg, results_dir,
              gcp_config_path, triggered_by))
    thread.start()
    return event.id


def _worker(event_id: int, kind: str, target_id: int, force: bool,
            cfg: Dict[str, Any], results_dir: Path, gcp_config_path: Path,
            triggered_by: Optional[str]) -> None:
    from orchestrator.models.database import SessionLocal
    from orchestrator.models.orm import GcsExportEventORM

    session = SessionLocal()
    try:
        event = session.get(GcsExportEventORM, event_id)
        sink = gcs_export.ProgressSink(session, event, event.progress_total or 0)
        common = dict(gcp=cfg["gcp"], bucket=cfg["bucket"], prefix=cfg["prefix"],
                      results_dir=results_dir, gcp_config_path=gcp_config_path,
                      execute=True, force=force, triggered_by=triggered_by,
                      event=event, progress=sink)
        if kind == "batch":
            result = gcs_export.export_batch(session, target_id, **common)
        else:
            result = gcs_export.export_run(session, target_id, kind=kind, **common)
        session.commit()
        logger.info("GCS export event %s (%s %s) finished: %s, %s objects",
                    event_id, kind, target_id, result.get("status"),
                    result.get("files_uploaded"))
    except Exception as exc:                                         # noqa: BLE001
        logger.exception("GCS export event %s (%s %s) crashed", event_id, kind, target_id)
        session.rollback()
        try:
            msg = f"{type(exc).__name__}: {exc}"
            for ev in (session.query(GcsExportEventORM)
                       .filter(GcsExportEventORM.status == gcs_export.RUNNING)
                       .filter((GcsExportEventORM.id == event_id)
                               | (GcsExportEventORM.batch_id == target_id
                                  if kind == "batch" else GcsExportEventORM.id == event_id))
                       .all()):
                gcs_export.finalize_event(
                    ev, status="failed", files_uploaded=ev.files_uploaded or 0,
                    error_message=msg,
                    error_detail=[{"run_id": ev.baseline_test_run_id, "host": None,
                                   "stage": "crash", "message": msg}])
            session.commit()
        except Exception:                                            # noqa: BLE001
            logger.exception("could not record failure for GCS export event %s", event_id)
            session.rollback()
    finally:
        session.close()
        from orchestrator.services import gcs_catalog
        gcs_catalog.invalidate()            # GCP Data page shows the new data at once
