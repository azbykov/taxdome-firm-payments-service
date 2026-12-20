"""POST /bulk_payments endpoint."""

from typing import Any

from fastapi import APIRouter, Depends, Request, Response

from app.body import read_json
from app.request_log import current
from app.schemas import validate_batch
from app.service import BatchStats, prepare_batch, process_batch

router = APIRouter()


@router.post("/bulk_payments", status_code=201)
def bulk_payments(request: Request, data: Any = Depends(read_json)) -> Response:
    """Stages 1-3 run in the read_json dependency; 4-7 here. 201 only after COMMIT.

    A plain `def`: FastAPI runs it in its thread pool, so the blocking database
    work does not stall the event loop.
    """
    settings = request.app.state.settings
    log = current(request)
    batch = validate_batch(data)
    if log is not None:
        log.payer_firm_uuid, log.payments = batch.payer_firm_uuid, len(batch.payments)
    prepared = prepare_batch(batch)
    stats = BatchStats()
    if log is not None:
        log.total_cents = prepared.total_cents
    try:
        process_batch(
            request.app.state.engine,
            prepared,
            lock_timeout_ms=settings.db_lock_timeout_ms,
            statement_timeout_ms=settings.db_statement_timeout_ms,
            max_attempts=settings.db_max_attempts,
            stats=stats,
        )
    finally:
        if log is not None:
            log.attempts, log.transaction_ms = stats.attempts, stats.transaction_ms
    return Response(status_code=201)
