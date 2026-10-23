"""FastAPI application entry point."""

import logging
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from orchestrator.config.credentials import CredentialsStore
from orchestrator.config.settings import AppConfig, load_config
from orchestrator.models.database import init_db

# Configure root logger so all orchestrator.* module logs go to stderr (captured by uvicorn)
logging.basicConfig(
    level=getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO),
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    stream=sys.stderr,
)

# Suppress noisy library logs
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("paramiko").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)
logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
# Suppress uvicorn access logs (GET /api/... every few seconds from UI polling)
logging.getLogger("uvicorn.access").setLevel(logging.WARNING)

logger = logging.getLogger(__name__)

# Global app state — populated during lifespan
app_config: AppConfig = AppConfig()
credentials: CredentialsStore = CredentialsStore.__new__(CredentialsStore)


def _cleanup_orphaned_runs():
    """Mark any test runs left in active states as failed.

    When the orchestrator is restarted (crash, Ctrl+C, deploy), test runs
    that were mid-execution are left in active DB states with no process
    driving them. This detects and fails them on startup so the UI shows
    the correct state and the user can retry.
    """
    from orchestrator.models.database import SessionLocal
    from orchestrator.models.orm import BaselineTestRunORM, CalibrationResultORM
    from orchestrator.models.enums import BaselineTestState

    active_states = {
        BaselineTestState.validating,
        BaselineTestState.deploying_loadgen,
        BaselineTestState.deploying_calibration,
        BaselineTestState.calibrating,
        BaselineTestState.generating,
        BaselineTestState.deploying_testing,
        BaselineTestState.executing,
        BaselineTestState.storing,
        BaselineTestState.comparing,
    }

    session = SessionLocal()
    try:
        orphans = session.query(BaselineTestRunORM).filter(
            BaselineTestRunORM.state.in_(active_states),
        ).all()

        for run in orphans:
            logger.warning(
                "Orphaned test run #%d '%s' found in state '%s' — marking as failed",
                run.id, run.name, run.state.value,
            )
            run.failed_at_state = run.state.value
            run.state = BaselineTestState.failed
            run.error_message = (
                f"Orchestrator restarted while test was in '{run.failed_at_state}' state. "
                f"The test was interrupted and must be retried."
            )

            # Clean up in-progress calibration records
            stale_cals = session.query(CalibrationResultORM).filter(
                CalibrationResultORM.baseline_test_run_id == run.id,
                CalibrationResultORM.status == "in_progress",
            ).all()
            for cal in stale_cals:
                cal.status = "failed"
                cal.error_message = "Orchestrator restarted — calibration interrupted"

        if orphans:
            session.commit()
            logger.info("Cleaned up %d orphaned test run(s)", len(orphans))
        else:
            logger.info("No orphaned test runs found")
    except Exception as e:
        logger.error("Failed to clean up orphaned runs: %s", e)
        session.rollback()
    finally:
        session.close()


def _cleanup_orphaned_batches():
    """Mark any test batches left in active states as failed (Grouped Test
    crash recovery per GROUPED_TEST_DESIGN.md section 8).

    Any batch in generating_snapshots / creating_tests / running has a
    worker thread that died with the orchestrator process. Mark the batch
    failed and fail any non-terminal per-(server, agent_set) status rows
    and stale 'running' per-step status rows.
    """
    from datetime import datetime

    from orchestrator.models.database import SessionLocal
    from orchestrator.models.orm import (
        TestBatchAgentStepStatusORM,
        TestBatchORM,
        TestBatchServerSnapshotStatusORM,
    )

    active_batch_statuses = {"generating_snapshots", "creating_tests", "running"}
    active_row_statuses = {"reverting", "installing", "snapshotting"}
    reason = "orchestrator restart while batch in-flight"

    session = SessionLocal()
    try:
        orphans = (
            session.query(TestBatchORM)
            .filter(TestBatchORM.status.in_(active_batch_statuses))
            .all()
        )
        for batch in orphans:
            logger.warning(
                "Orphaned test batch #%d found in status '%s' -- marking as failed",
                batch.id, batch.status,
            )
            batch.status = "failed"
            batch.failure_reason = reason
            batch.completed_at = datetime.utcnow()

            stale_rows = (
                session.query(TestBatchServerSnapshotStatusORM)
                .filter(
                    TestBatchServerSnapshotStatusORM.batch_id == batch.id,
                    TestBatchServerSnapshotStatusORM.status.in_(active_row_statuses),
                )
                .all()
            )
            for r in stale_rows:
                r.status = "failed"
                r.failure_reason = reason
                r.completed_at = datetime.utcnow()

            stale_steps = (
                session.query(TestBatchAgentStepStatusORM)
                .filter(
                    TestBatchAgentStepStatusORM.batch_id == batch.id,
                    TestBatchAgentStepStatusORM.status == "running",
                )
                .all()
            )
            for s in stale_steps:
                s.status = "failed"
                s.error_message = reason
                s.completed_at = datetime.utcnow()

        if orphans:
            session.commit()
            logger.info("Cleaned up %d orphaned test batch(es)", len(orphans))
        else:
            logger.info("No orphaned test batches found")
    except Exception as e:
        logger.error("Failed to clean up orphaned batches: %s", e)
        session.rollback()
    finally:
        session.close()


def _cleanup_orphaned_exports():
    """Flip GCS export events left 'running' by a previous instance to
    'interrupted'. Exports run in an in-process thread, so none can still be
    going after a restart; without this they would look running forever."""
    from orchestrator.models.database import SessionLocal
    from orchestrator.services import gcs_export

    session = SessionLocal()
    try:
        n = gcs_export.mark_interrupted(
            session, "orchestrator restarted while the export was running -- "
                     "re-run the export")
        if n:
            session.commit()
            logger.warning("Marked %d running GCS export(s) as interrupted", n)
    except Exception as e:
        logger.error("Failed to clean up running GCS exports: %s", e)
        session.rollback()
    finally:
        session.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application startup and shutdown lifecycle."""
    global app_config, credentials

    config_path = os.environ.get("ORCH_CONFIG", "config/orchestrator.yaml")
    logger.info("Loading configuration from %s", config_path)
    app_config = load_config(config_path)

    logger.info("Initializing database: %s", app_config.database.url)
    init_db(app_config.database.url, echo=app_config.database.echo)

    logger.info("Loading credentials from %s", app_config.credentials_path)
    credentials = CredentialsStore(app_config.credentials_path)

    # Detect orphaned test runs from previous orchestrator instance
    _cleanup_orphaned_runs()
    _cleanup_orphaned_batches()
    _cleanup_orphaned_exports()

    logger.info("Orchestrator startup complete")
    yield
    logger.info("Orchestrator shutting down")


def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    application = FastAPI(
        title="Orchestrator",
        description="Agent Performance Testing Orchestrator",
        version="0.1.0",
        lifespan=lifespan,
    )

    # Mount static files
    static_dir = Path(__file__).resolve().parent / "static"
    application.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    # Serve package artifacts so remote targets can download via HTTP
    artifacts_dir = Path(__file__).resolve().parents[2] / "artifacts" / "packages"
    if artifacts_dir.exists():
        application.mount("/packages", StaticFiles(directory=str(artifacts_dir)), name="packages")
        logger.info("Serving packages from %s", artifacts_dir)

    # Serve prerequisite scripts so remote targets can download via HTTP
    prereq_dir = Path(__file__).resolve().parents[2] / "prerequisites"
    if prereq_dir.exists():
        application.mount("/prerequisites", StaticFiles(directory=str(prereq_dir)), name="prerequisites")
        logger.info("Serving prerequisites from %s", prereq_dir)

    # Register API routers
    from orchestrator.api.auth import router as auth_router
    from orchestrator.api.admin import router as admin_router
    from orchestrator.api.test_runs import router as test_runs_router
    from orchestrator.api.trending import router as trending_router
    from orchestrator.api.baseline_test_runs import router as baseline_router
    from orchestrator.api.baseline_test_runs import snapshot_router
    from orchestrator.api.timeseries import router as timeseries_router
    from orchestrator.api.default_charts import router as default_charts_router
    from orchestrator.api.file_bundle import router as file_bundle_router
    from orchestrator.api.export import router as export_router
    from orchestrator.api.gcs_data import router as gcs_data_router
    application.include_router(auth_router)
    application.include_router(admin_router)
    application.include_router(test_runs_router)
    application.include_router(trending_router)
    application.include_router(baseline_router)
    application.include_router(snapshot_router)
    application.include_router(timeseries_router)
    application.include_router(default_charts_router)
    application.include_router(file_bundle_router)
    application.include_router(export_router)
    application.include_router(gcs_data_router)

    # Register web UI routes
    from orchestrator.web.views import router as web_router
    application.include_router(web_router)

    # EUC Lab (manual upload + parse for EUC devices) — self-contained module
    from orchestrator.euc.routes import router as euc_router
    application.include_router(euc_router)

    @application.get("/health")
    async def health():
        return {"status": "ok"}

    return application


app = create_app()
