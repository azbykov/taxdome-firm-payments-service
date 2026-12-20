"""Initial schema: firms and payments.

Revision ID: 0001
Revises:
Create Date: 2026-12-19
"""

import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "firms",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("balance_cents", sa.Integer(), nullable=False),
        sa.Column("uuid", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="firms_pkey"),
        sa.UniqueConstraint("uuid", name="firms_uuid_key"),
        sa.CheckConstraint("balance_cents >= 0", name=op.f("firms_balance_cents_check")),
        sa.CheckConstraint("uuid = uuid::uuid::text", name=op.f("firms_uuid_check")),
    )
    op.create_table(
        "payments",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("payer_firm_id", sa.Integer(), nullable=False),
        sa.Column("payee_firm_id", sa.Integer(), nullable=False),
        sa.Column("amount_cents", sa.Integer(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="payments_pkey"),
        sa.ForeignKeyConstraint(["payer_firm_id"], ["firms.id"], name="payments_payer_firm_id_fkey"),
        sa.ForeignKeyConstraint(["payee_firm_id"], ["firms.id"], name="payments_payee_firm_id_fkey"),
        sa.CheckConstraint("amount_cents > 0", name=op.f("payments_amount_cents_check")),
    )
    op.create_index("payments_payer_firm_id_idx", "payments", ["payer_firm_id"])
    op.create_index("payments_payee_firm_id_idx", "payments", ["payee_firm_id"])


def downgrade() -> None:
    op.drop_index("payments_payee_firm_id_idx", table_name="payments")
    op.drop_index("payments_payer_firm_id_idx", table_name="payments")
    op.drop_table("payments")
    op.drop_table("firms")
