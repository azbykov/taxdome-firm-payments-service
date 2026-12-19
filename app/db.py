"""Engine, pool, timeouts, psycopg error classification."""

from sqlalchemy import Engine, create_engine
from sqlalchemy.exc import DBAPIError

from app.config import Settings
from app.errors import AmountOutOfRange, DomainError, LockTimeout, StatementTimeout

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
        pool_pre_ping=True,
    )


def sqlstate(exc: BaseException) -> str | None:
    orig = exc.orig if isinstance(exc, DBAPIError) else exc
    return getattr(orig, "sqlstate", None)


def classify(exc: DBAPIError) -> DomainError | None:
    """The domain error for a database error, or None if it has no special meaning."""
    error_class = _DOMAIN_ERRORS.get(sqlstate(exc) or "")
    return error_class() if error_class else None
