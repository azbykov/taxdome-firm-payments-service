"""Settings from environment variables."""

import os
from dataclasses import dataclass

DEFAULT_DATABASE_URL = "postgresql+psycopg://app:app@db:5432/payments"


@dataclass(frozen=True)
class Settings:
    database_url: str = DEFAULT_DATABASE_URL
    db_pool_size: int = 10
    db_max_overflow: int = 5
    db_lock_timeout_ms: int = 2000
    db_statement_timeout_ms: int = 5000
    db_max_attempts: int = 4


def load_settings() -> Settings:
    return Settings(
        database_url=os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL),
        db_pool_size=int(os.environ.get("DB_POOL_SIZE", "10")),
        db_max_overflow=int(os.environ.get("DB_MAX_OVERFLOW", "5")),
        db_lock_timeout_ms=int(os.environ.get("DB_LOCK_TIMEOUT_MS", "2000")),
        db_statement_timeout_ms=int(os.environ.get("DB_STATEMENT_TIMEOUT_MS", "5000")),
        db_max_attempts=int(os.environ.get("DB_MAX_ATTEMPTS", "4")),
    )
