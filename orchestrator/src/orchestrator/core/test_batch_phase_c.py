"""Phase C worker for Test Batches (GROUPED_TEST_DESIGN.md section 7).

Public API:
    run_phase_c(batch_id, start_from_order=1) -> None

Executes child baseline test runs serially via the existing
BaselineOrchestrator. Stop-on-first-failure: a failed child parks the
batch at 'failed'; the admin retries that child through the existing
/baseline-test-runs/{id}/retry endpoint and then calls
/test-batches/{id}/resume to pick up the remaining children.

Never raises. Terminal errors translate to batch.status='failed' with
a descriptive failure_reason. Cancellation check runs between children
(baseline orchestrator is synchronous and not interruptible mid-child).
"""

import logging
from datetime import datetime

from orchestrator.models.database import SessionLocal
from orchestrator.models.enums import BaselineTestState
from orchestrator.models.orm import (
    BaselineTestRunORM,
    TestBatchChildRunORM,
    TestBatchORM,
)

logger = logging.getLogger(__name__)


def run_phase_c(batch_id: int, start_from_order: int = 1) -> None:
    """Daemon-thread entry point. Opens own session. Never raises."""
    session = SessionLocal()
    try:
        _run(session, batch_id, start_from_order)
    except Exception as e:
        logger.exception("phase_c worker crashed for batch %s", batch_id)
        try:
            _mark_batch_failed(session, batch_id, f"phase C crashed: {e}")
        except Exception:
            logger.exception("failed to mark batch %s failed after crash", batch_id)
    finally:
        session.close()


def _run(session, batch_id: int, start_from_order: int) -> None:
    from orchestrator import app as _app

    batch = session.get(TestBatchORM, batch_id)
    if batch is None:
        logger.error("batch %s not found", batch_id)
        return
    if batch.status != "running":
        logger.warning(
            "batch %s not running (status=%s) - skipping", batch_id, batch.status,
        )
        return

    children = (
        session.query(TestBatchChildRunORM)
        .filter(
            TestBatchChildRunORM.batch_id == batch_id,
            TestBatchChildRunORM.execution_order >= start_from_order,
        )
        .order_by(TestBatchChildRunORM.execution_order)
        .all()
    )

    for child in children:
        if _is_cancelled(session, batch_id):
            logger.info("batch %s cancelled before child %s - stopping",
                        batch_id, child.baseline_test_run_id)
            return

        run_id = child.baseline_test_run_id
        child_run = session.get(BaselineTestRunORM, run_id)

        # Idempotent: skip children that already completed (resume path).
        if child_run.state == BaselineTestState.completed:
            logger.info("batch %s child %s already completed - skipping",
                        batch_id, run_id)
            continue

        if child_run.state != BaselineTestState.created:
            _mark_batch_failed(
                session, batch_id,
                f"child {run_id} ({child.agent_set_name}) in non-startable "
                f"state '{child_run.state.value}' - retry it first then resume",
            )
            return

        logger.info("batch %s starting child %s (%s, order=%s)",
                    batch_id, run_id, child.agent_set_name, child.execution_order)

        from orchestrator.core.baseline_orchestrator import BaselineOrchestrator
        try:
            BaselineOrchestrator(_app.app_config, _app.credentials).run(
                session, run_id,
            )
        except Exception as e:
            logger.exception("child %s crashed", run_id)
            _mark_batch_failed(
                session, batch_id,
                f"child {run_id} ({child.agent_set_name}) crashed: {e}",
            )
            return

        # Re-read child state after orchestrator returns.
        session.expire_all()
        child_run = session.get(BaselineTestRunORM, run_id)
        if child_run.state != BaselineTestState.completed:
            _mark_batch_failed(
                session, batch_id,
                f"child {run_id} ({child.agent_set_name}) "
                f"{child_run.state.value}: {child_run.error_message or ''}",
            )
            return

    batch = session.get(TestBatchORM, batch_id)
    if batch.status == "running":
        batch.status = "completed"
        batch.completed_at = datetime.utcnow()
        session.commit()
        logger.info("batch %s phase C complete", batch_id)


def _is_cancelled(session, batch_id: int) -> bool:
    session.expire_all()
    b = session.get(TestBatchORM, batch_id)
    return b is not None and b.status == "cancelled"


def _mark_batch_failed(session, batch_id: int, reason: str) -> None:
    b = session.get(TestBatchORM, batch_id)
    if b is None or b.status in {"completed", "failed", "cancelled"}:
        return
    b.status = "failed"
    b.failure_reason = reason
    b.completed_at = datetime.utcnow()
    session.commit()
