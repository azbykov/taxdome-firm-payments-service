"""Idempotency keys scoped to the payer; no payment to self in the database.

* idempotency_keys gets payer_firm_id, and the primary key becomes
  (payer_firm_id, key): two payers may use the same key independently.
  The old rows cannot be given a payer (only a hash of the batch is stored),
  so they are deleted. The database holds test data only; firms and payments
  are kept.
* payer_firm_id has no foreign key to firms on purpose. A foreign key check
  takes FOR KEY SHARE on the payer's row when the key is inserted, before the
  batch's SELECT ... FOR UPDATE; two keyed batches of one payer would then each
  hold FOR KEY SHARE and wait for the other's on FOR UPDATE: a deadlock. The
  service only inserts the id of a firm it has just read, and firms are never
  deleted (docs/architecture.md §7.3).
* payments gets CHECK (payer_firm_id <> payee_firm_id), behind the service's
  self_payment check.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-21
"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DELETE FROM idempotency_keys")
    op.add_column("idempotency_keys", sa.Column("payer_firm_id", sa.Integer(), nullable=False))
    op.drop_constraint("idempotency_keys_pkey", "idempotency_keys", type_="primary")
    op.create_primary_key("idempotency_keys_pkey", "idempotency_keys", ["payer_firm_id", "key"])
    op.create_check_constraint(
        op.f("payments_payer_payee_check"), "payments", "payer_firm_id <> payee_firm_id"
    )


def downgrade() -> None:
    op.drop_constraint(op.f("payments_payer_payee_check"), "payments", type_="check")
    # Keys of different payers may share a value; a global key cannot hold them.
    op.execute("DELETE FROM idempotency_keys")
    op.drop_constraint("idempotency_keys_pkey", "idempotency_keys", type_="primary")
    op.drop_column("idempotency_keys", "payer_firm_id")
    op.create_primary_key("idempotency_keys_pkey", "idempotency_keys", ["key"])
