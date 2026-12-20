"""Domain exceptions mapped to HTTP statuses and error codes (docs/architecture.md §6).

Every error response has the body {"error": {"code": ..., "message": ...}}, plus
"details" for field errors. Messages are fixed per class and never include
balances or amounts. No response carries Retry-After.
"""

import logging
from collections.abc import Sequence
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from app.request_log import record_error

logger = logging.getLogger(__name__)

Detail = dict[str, str]  # {"field": "payments[1].amount", "code": "..."}


class DomainError(Exception):
    http_status = 500
    code = "internal_error"
    message = "Internal error."

    def __init__(self, message: str | None = None, details: Sequence[Detail] | None = None):
        if message is not None:
            self.message = message
        self.details = list(details) if details else None
        super().__init__(self.message)


class UnsupportedMediaType(DomainError):
    http_status = 415
    code = "unsupported_media_type"
    message = "Content-Type must be application/json (charset, if given, utf-8)."


class PayloadTooLarge(DomainError):
    http_status = 413
    code = "payload_too_large"
    message = "Request body is larger than 1 MiB."


class InvalidJson(DomainError):
    http_status = 400
    code = "invalid_json"
    message = "Request body is not valid JSON."


class InvalidIdempotencyKey(DomainError):
    http_status = 400
    code = "invalid_idempotency_key"
    message = (
        "Idempotency-Key must be sent once and have 1-255 characters "
        "from A-Z a-z 0-9 - _ . : ~ + / =."
    )


class ValidationFailed(DomainError):
    http_status = 422
    code = "validation_error"
    message = "Request body failed validation."


class SelfPayment(DomainError):
    http_status = 422
    code = "self_payment"
    message = "A firm cannot pay itself."


class AmountOutOfRange(DomainError):
    http_status = 422
    code = "amount_out_of_range"
    message = "An amount, the batch total or a resulting balance exceeds the supported range."


class UnknownFirm(DomainError):
    http_status = 422
    code = "unknown_firm"
    message = "The payer or a payee firm does not exist."


class InsufficientFunds(DomainError):
    http_status = 422
    code = "insufficient_funds"
    message = "The payer's balance does not cover the batch."


class IdempotencyKeyReused(DomainError):
    http_status = 409
    code = "idempotency_key_reused"
    message = "This Idempotency-Key was already used for a different batch; nothing was changed."


class ServiceUnavailable(DomainError):
    http_status = 503
    code = "service_unavailable"
    message = "The service is temporarily unable to process the batch; nothing was changed."


class LockTimeout(ServiceUnavailable):
    """lock_timeout (55P03); not retried."""


class DeadlockRetriesExhausted(ServiceUnavailable):
    """Deadlock (40P01) on all attempts."""


class StatementTimeout(ServiceUnavailable):
    """statement_timeout (57014); not retried."""


class PoolExhausted(ServiceUnavailable):
    """No free pooled connection within pool_timeout; nothing was sent to the database."""


class DatabaseUnavailable(ServiceUnavailable):
    """Database unreachable and the batch is known not to be committed."""


class CommitOutcomeUnknown(DomainError):
    http_status = 500
    code = "commit_outcome_unknown"
    message = (
        "The outcome of the commit is unknown: the batch was applied in full or not at all. "
        "Resend it with the same Idempotency-Key, or check the state before retrying."
    )


def error_body(code: str, message: str, details: Sequence[Detail] | None = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if details:
        error["details"] = list(details)
    return {"error": error}


def field_path(loc: Sequence[str | int]) -> str:
    """("payments", 1, "amount") -> "payments[1].amount"."""
    path = ""
    for part in loc:
        if isinstance(part, int):
            path += f"[{part}]"
        else:
            path += f".{part}" if path else str(part)
    return path


def validation_details(errors: Sequence[dict[str, Any]]) -> list[Detail]:
    details = []
    for err in errors:
        loc = list(err.get("loc", ()))
        if loc and loc[0] == "body":  # FastAPI prefixes request-body errors with "body"
            loc = loc[1:]
        details.append({"field": field_path(loc), "code": err["type"]})
    return details


def _domain_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, DomainError)
    record_error(request, exc.code)
    if exc.http_status >= 500:
        logger.error("request failed: %s", exc.code, exc_info=exc)
    return JSONResponse(error_body(exc.code, exc.message, exc.details), status_code=exc.http_status)


def _validation_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, (RequestValidationError, ValidationError))
    record_error(request, ValidationFailed.code)
    details = validation_details(exc.errors())
    return JSONResponse(
        error_body(ValidationFailed.code, ValidationFailed.message, details), status_code=422
    )


def _unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    # The traceback goes to the log only, never to the response.
    logger.error("unhandled error", exc_info=exc)
    return JSONResponse(error_body(DomainError.code, DomainError.message), status_code=500)


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(DomainError, _domain_error_handler)
    app.add_exception_handler(RequestValidationError, _validation_error_handler)
    app.add_exception_handler(ValidationError, _validation_error_handler)
    app.add_exception_handler(Exception, _unhandled_error_handler)
