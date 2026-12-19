"""Batch processing: transaction, row locks, retries.

prepare_batch is stage 6 of architecture §5: checks that need no database.
It is an early rejection only; balances are checked again under the row locks.
"""

from dataclasses import dataclass

from app.errors import AmountOutOfRange, SelfPayment
from app.money import INT_MAX
from app.schemas import Batch


@dataclass(frozen=True)
class PreparedBatch:
    batch: Batch
    total_cents: int  # debited from the payer
    credits: dict[str, int]  # payee uuid -> sum of its payments, in cents
    firm_uuids: frozenset[str]  # payer and all payees; the rows to lock


def prepare_batch(batch: Batch) -> PreparedBatch:
    """Batch total within INTEGER, then no payment to the payer itself (Q-DB-2, Q-BIZ-1).

    Uuids are already lower case (app.schemas), so a plain comparison is enough.
    """
    total = sum(p.amount_cents for p in batch.payments)
    if total > INT_MAX:
        raise AmountOutOfRange()
    if any(p.payee_firm_uuid == batch.payer_firm_uuid for p in batch.payments):
        raise SelfPayment()

    credits: dict[str, int] = {}
    for p in batch.payments:  # repeated payees are allowed (FR-9) and summed
        credits[p.payee_firm_uuid] = credits.get(p.payee_firm_uuid, 0) + p.amount_cents

    return PreparedBatch(
        batch=batch,
        total_cents=total,
        credits=credits,
        firm_uuids=frozenset({batch.payer_firm_uuid, *credits}),
    )
