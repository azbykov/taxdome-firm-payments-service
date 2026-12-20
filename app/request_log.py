"""One structured JSON log line per request (architecture §12).

Fields: HTTP status, error code, payer uuid, number of payments, total in cents,
time spent in database transactions, number of transaction attempts, the
whole request duration and the Idempotency-Key outcome. The request body,
descriptions and the key itself are never logged.
"""

import json
import logging
import sys
import time
from dataclasses import asdict, dataclass

from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger("app.requests")

# Health checks run every few seconds per instance; a successful one is not logged.
# A failed one is (status 503, code database_unavailable).
HEALTH_PATHS = frozenset({"/health/live", "/health/ready"})


@dataclass
class RequestLog:
    method: str = ""
    path: str = ""
    status: int | None = None
    code: str | None = None  # error code; None on success
    payer_firm_uuid: str | None = None
    payments: int | None = None
    total_cents: int | None = None
    attempts: int | None = None
    transaction_ms: float | None = None
    duration_ms: float | None = None
    # None: rejected before the body was parsed (415, 400, 413). "none": no Idempotency-Key.
    # With a key: "new" (not committed before, processed as a new batch; `code` tells
    # how it ended), "replayed" (201 + Idempotent-Replayed), "conflict" (409).
    idempotency: str | None = None


def current(request: Request) -> RequestLog | None:
    """The log record of this request, if the middleware is installed."""
    return getattr(request.state, "request_log", None)


def record_error(request: Request, code: str) -> None:
    log = current(request)
    if log is not None:
        log.code = code


class RequestLogMiddleware:
    """Pure ASGI middleware: writes the line after the response, also when the app raises."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        log = RequestLog(method=scope["method"], path=scope["path"])
        scope.setdefault("state", {})["request_log"] = log  # read back as request.state.request_log
        started = time.perf_counter()

        async def send_with_status(message: Message) -> None:
            if message["type"] == "http.response.start":
                log.status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_with_status)
        except Exception:
            # Unhandled: the server error handler outside this middleware answers 500.
            log.status, log.code = 500, log.code or "internal_error"
            raise
        finally:
            log.duration_ms = round((time.perf_counter() - started) * 1000, 1)
            if not (log.path in HEALTH_PATHS and log.status is not None and log.status < 400):
                logger.info(json.dumps(asdict(log), ensure_ascii=False))


def configure_logging() -> None:
    """Print request and health lines as they are (one JSON object per line) to stdout, once."""
    for name in ("app.requests", "app.health"):
        target = logging.getLogger(name)
        if not target.handlers:
            handler = logging.StreamHandler(sys.stdout)
            handler.setFormatter(logging.Formatter("%(message)s"))
            target.addHandler(handler)
        target.setLevel(logging.INFO)
