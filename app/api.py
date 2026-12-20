"""POST /bulk_payments endpoint."""

from typing import Any

from fastapi import APIRouter, Depends, Request, Response

from app.body import read_json
from app.errors import IdempotencyKeyReused
from app.idempotency import IdempotencyKey, fingerprint
from app.request_log import current
from app.schemas import validate_batch
from app.service import BatchStats, prepare_batch, process_batch

router = APIRouter()


# Marks a 201 that repeats an earlier, committed request with the same key (Q-IDEM-5).
REPLAYED_HEADER = "Idempotent-Replayed"


@router.post("/bulk_payments", status_code=201)
def bulk_payments(request: Request, data: Any = Depends(read_json)) -> Response:
    """Stages 1-3 (and 1a) run in the read_json dependency; 4-7 here. 201 only after COMMIT.

    With an Idempotency-Key, the fingerprint of the validated batch (stage 6a)
    goes to process_batch. A replay is 201 with an empty body and
    Idempotent-Replayed: true; the same key with another batch is 409.

    A plain `def`: FastAPI runs it in its thread pool, so the blocking database
    work does not stall the event loop.
    """
    settings = request.app.state.settings
    log = current(request)
    key = request.state.idempotency_key
    if log is not None:
        log.idempotency = "none" if key is None else "new"  # the key itself is not logged
    batch = validate_batch(data)
    if log is not None:
        log.payer_firm_uuid, log.payments = batch.payer_firm_uuid, len(batch.payments)
    prepared = prepare_batch(batch)
    idempotency = IdempotencyKey(key, fingerprint(batch)) if key is not None else None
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
            idempotency=idempotency,
        )
    except IdempotencyKeyReused:
        if log is not None:
            log.idempotency = "conflict"
        raise
    finally:
        if log is not None:
            log.attempts, log.transaction_ms = stats.attempts, stats.transaction_ms
    if stats.replayed:
        if log is not None:
            log.idempotency = "replayed"
        return Response(status_code=201, headers={REPLAYED_HEADER: "true"})
    return Response(status_code=201)
