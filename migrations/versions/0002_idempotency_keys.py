"""Idempotency keys (BL-1): an exception to Q-DB-1 approved as Q-IDEM-8.

A row exists only for a committed batch: it is inserted as the first statement
of the batch transaction and committed together with the payments
(docs/idempotency.md §3). Rows are kept indefinitely (Q-IDEM-7).

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-20
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "idempotency_keys",
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("request_hash", postgresql.BYTEA(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.PrimaryKeyConstraint("key", name="idempotency_keys_pkey"),
        sa.CheckConstraint(
            "char_length(key) BETWEEN 1 AND 255", name=op.f("idempotency_keys_key_check")
        ),
        sa.CheckConstraint(
            "octet_length(request_hash) = 32", name=op.f("idempotency_keys_request_hash_check")
        ),
    )


def downgrade() -> None:
    op.drop_table("idempotency_keys")
