"""Settings from environment variables."""

import os
import re
from dataclasses import dataclass

DEFAULT_DATABASE_URL = "postgresql+psycopg://app:app@db:5432/payments"

# 1 attempt + up to 3 retries on deadlock (Q-DB-3, A-9). More would hold a request
# longer than the agreed contract; 0 would never run the transaction.
MIN_DB_MAX_ATTEMPTS = 1
MAX_DB_MAX_ATTEMPTS = 4

# How long a request waits for a free pooled connection before 503. Short, like
# lock_timeout: under overload it is better to refuse fast than to queue for 30 s
# (SQLAlchemy's default) and hold a worker thread meanwhile.
DEFAULT_DB_POOL_TIMEOUT_MS = 2000

# The whole GET /health/ready check: connect and SELECT 1. Below the 3 s timeout
# of the compose healthcheck, so a hung check fails as 503, not as a killed probe.
DEFAULT_HEALTH_TIMEOUT_MS = 2000


@dataclass(frozen=True)
class Settings:
    database_url: str = DEFAULT_DATABASE_URL
    db_pool_size: int = 10
    db_max_overflow: int = 5
    db_lock_timeout_ms: int = 2000
    db_statement_timeout_ms: int = 5000
    db_max_attempts: int = 4
    db_pool_timeout_ms: int = DEFAULT_DB_POOL_TIMEOUT_MS
    health_timeout_ms: int = DEFAULT_HEALTH_TIMEOUT_MS

    def __post_init__(self) -> None:
        health = self.health_timeout_ms
        if type(health) is not int or health < 1:
            raise ValueError(_positive_ms_message("HEALTH_TIMEOUT_MS", health))
        timeout = self.db_pool_timeout_ms
        if type(timeout) is not int or timeout < 1:
            raise ValueError(_pool_timeout_message(timeout))
        attempts = self.db_max_attempts
        if type(attempts) is not int or not MIN_DB_MAX_ATTEMPTS <= attempts <= MAX_DB_MAX_ATTEMPTS:
            raise ValueError(_attempts_message(attempts))


def _attempts_message(value: object) -> str:
    return (
        f"DB_MAX_ATTEMPTS must be an integer from {MIN_DB_MAX_ATTEMPTS} "
        f"to {MAX_DB_MAX_ATTEMPTS}, got {value!r}"
    )


def _positive_ms_message(name: str, value: object) -> str:
    return f"{name} must be a positive integer (milliseconds), got {value!r}"


def _pool_timeout_message(value: object) -> str:
    return _positive_ms_message("DB_POOL_TIMEOUT_MS", value)


def _positive_ms_from_env(name: str, default: int) -> int:
    raw = os.environ.get(name, str(default))
    if not re.fullmatch(r"[0-9]+", raw):
        raise ValueError(_positive_ms_message(name, raw))
    return int(raw)  # > 0 is checked by Settings


def _pool_timeout_from_env() -> int:
    return _positive_ms_from_env("DB_POOL_TIMEOUT_MS", DEFAULT_DB_POOL_TIMEOUT_MS)


def _max_attempts_from_env() -> int:
    raw = os.environ.get("DB_MAX_ATTEMPTS", str(MAX_DB_MAX_ATTEMPTS))
    # ASCII digits only: int() would also take " 3", "+3", "3_0" or "３".
    if not re.fullmatch(r"[0-9]+", raw):
        raise ValueError(_attempts_message(raw))
    return int(raw)  # the range is checked by Settings


def load_settings() -> Settings:
    """Read the environment; raises ValueError on an invalid value, so startup fails."""
    return Settings(
        database_url=os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL),
        db_pool_size=int(os.environ.get("DB_POOL_SIZE", "10")),
        db_max_overflow=int(os.environ.get("DB_MAX_OVERFLOW", "5")),
        db_lock_timeout_ms=int(os.environ.get("DB_LOCK_TIMEOUT_MS", "2000")),
        db_statement_timeout_ms=int(os.environ.get("DB_STATEMENT_TIMEOUT_MS", "5000")),
        db_max_attempts=_max_attempts_from_env(),
        db_pool_timeout_ms=_pool_timeout_from_env(),
        health_timeout_ms=_positive_ms_from_env("HEALTH_TIMEOUT_MS", DEFAULT_HEALTH_TIMEOUT_MS),
    )
