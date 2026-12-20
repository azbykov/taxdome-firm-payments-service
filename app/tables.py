"""SQLAlchemy Core MetaData and tables.

Columns and types of firms and payments follow the task PDF; only constraints,
indexes and identity are added (docs/architecture.md §8). idempotency_keys is
the one extra table (BL-1, Q-IDEM-8). Constraint names match PostgreSQL defaults.
"""

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    MetaData,
    Table,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import BYTEA

metadata = MetaData(
    naming_convention={
        "pk": "%(table_name)s_pkey",
        "uq": "%(table_name)s_%(column_0_name)s_key",
        "fk": "%(table_name)s_%(column_0_name)s_fkey",
        "ix": "%(table_name)s_%(column_0_name)s_idx",
        "ck": "%(table_name)s_%(constraint_name)s_check",
    }
)

firms = Table(
    "firms",
    metadata,
    Column("id", Integer, Identity(always=False), primary_key=True),
    Column("name", Text, nullable=False),
    Column("balance_cents", Integer, nullable=False),
    Column("uuid", Text, nullable=False, unique=True),
    CheckConstraint("balance_cents >= 0", name="balance_cents"),
    # Canonical lower case form: the service compares uuids with a plain "=".
    CheckConstraint("uuid = uuid::uuid::text", name="uuid"),
)

payments = Table(
    "payments",
    metadata,
    Column("id", Integer, Identity(always=False), primary_key=True),
    Column("payer_firm_id", Integer, ForeignKey("firms.id"), nullable=False),
    Column("payee_firm_id", Integer, ForeignKey("firms.id"), nullable=False),
    Column("amount_cents", Integer, nullable=False),
    Column("description", Text, nullable=False),  # empty string is allowed
    CheckConstraint("amount_cents > 0", name="amount_cents"),
)

Index(None, payments.c.payer_firm_id)
Index(None, payments.c.payee_firm_id)

# BL-1 (docs/idempotency.md §3.1). A row means "this key's batch was committed";
# its answer is always 201 with an empty body, so no status or body is stored.
idempotency_keys = Table(
    "idempotency_keys",
    metadata,
    Column("key", Text, primary_key=True),
    Column("request_hash", BYTEA, nullable=False),  # SHA-256 of app.idempotency.fingerprint
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    CheckConstraint("char_length(key) BETWEEN 1 AND 255", name="key"),
    CheckConstraint("octet_length(request_hash) = 32", name="request_hash"),
)
