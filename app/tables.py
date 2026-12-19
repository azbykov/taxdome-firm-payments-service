"""SQLAlchemy Core MetaData and tables.

Columns and types follow the task PDF; only constraints, indexes and identity
are added (docs/architecture.md §8). Constraint names match PostgreSQL defaults.
"""

from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKey,
    Identity,
    Index,
    Integer,
    MetaData,
    Table,
    Text,
)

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
