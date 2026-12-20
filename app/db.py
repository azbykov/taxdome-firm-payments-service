"""Engine, pool, timeouts, psycopg error classification."""

from sqlalchemy import Engine, create_engine
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError

from app.config import Settings
from app.errors import (
    AmountOutOfRange,
    DatabaseUnavailable,
    DomainError,
    LockTimeout,
    StatementTimeout,
)

# SQLSTATE codes (PostgreSQL appendix A).
LOCK_NOT_AVAILABLE = "55P03"  # lock_timeout expired
QUERY_CANCELED = "57014"  # statement_timeout expired
NUMERIC_VALUE_OUT_OF_RANGE = "22003"  # "integer out of range"
DEADLOCK_DETECTED = "40P01"  # retried by app.service.process_batch

_DOMAIN_ERRORS: dict[str, type[DomainError]] = {
    LOCK_NOT_AVAILABLE: LockTimeout,  # 503, not retried
    QUERY_CANCELED: StatementTimeout,  # 503, not retried
    NUMERIC_VALUE_OUT_OF_RANGE: AmountOutOfRange,  # 422, safety net behind the checks in code
}


def make_engine(settings: Settings) -> Engine:
    return create_engine(
        settings.database_url,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        # Waiting longer raises sqlalchemy.exc.TimeoutError -> PoolExhausted (503).
        pool_timeout=settings.db_pool_timeout_ms / 1000,
        pool_pre_ping=True,
        # Database errors are logged with their traceback; keep bound values
        # (descriptions, uuids, amounts) out of their messages.
        hide_parameters=True,
    )


def sqlstate(exc: BaseException) -> str | None:
    orig = exc.orig if isinstance(exc, DBAPIError) else exc
    return getattr(orig, "sqlstate", None)


# The server went away: admin_shutdown, crash_shutdown, cannot_connect_now.
_SERVER_GONE = {"57P01", "57P02", "57P03"}


def is_connection_error(exc: DBAPIError) -> bool:
    """The database could not be reached or the connection broke (no server-side error)."""
    state = sqlstate(exc)
    if exc.connection_invalidated or state in _SERVER_GONE or (state or "").startswith("08"):
        return True
    # A driver-level failure without a SQLSTATE: refused connection, lost socket, ...
    return state is None and isinstance(exc, (OperationalError, InterfaceError))


def classify(exc: DBAPIError) -> DomainError | None:
    """The domain error for a database error raised before COMMIT, or None.

    Must not be used for an error raised by COMMIT itself: there a broken
    connection means the outcome is unknown (app.service handles that).
    """
    error_class = _DOMAIN_ERRORS.get(sqlstate(exc) or "")
    if error_class is not None:
        return error_class()
    if is_connection_error(exc):
        return DatabaseUnavailable()  # 503: the batch is known not to be committed
    return None
