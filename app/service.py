"""Batch processing: transaction, row locks, retries.

prepare_batch is stage 6 of architecture §5: checks that need no database.
It is an early rejection only; balances are checked again under the row locks.

process_batch is stage 7 (architecture §7): one attempt is one transaction.
Retries on deadlock (T14) and the COMMIT outcome (T15) come later.
"""

from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import Connection, Engine, insert, select, text, update
from sqlalchemy.exc import DBAPIError

from app.errors import AmountOutOfRange, InsufficientFunds, SelfPayment, UnknownFirm
from app.money import INT_MAX
from app.schemas import Batch
from app.tables import firms, payments


# Fault injection point for tests (T12): called before each write step with the step
# name and the transaction's connection. Steps: "insert_payments", "debit_payer",
# "credit_payee_1", "credit_payee_2", ... (payees in ascending id order). No-op in production.
FaultHook = Callable[[str, Connection], None]


def _no_fault(step: str, conn: Connection) -> None:
    pass


fault_hook: FaultHook = _no_fault

NUMERIC_VALUE_OUT_OF_RANGE = "22003"  # SQLSTATE of "integer out of range"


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


def process_batch(
    engine: Engine,
    prepared: PreparedBatch,
    *,
    lock_timeout_ms: int = 2000,
    statement_timeout_ms: int = 5000,
) -> None:
    """Apply the whole batch in one transaction, or nothing.

    Any exception inside engine.begin() rolls the transaction back; the caller
    sees the exception (UnknownFirm, InsufficientFunds, AmountOutOfRange, or a
    database error). The batch is committed only when the block exits normally.
    """
    try:
        with engine.begin() as conn:  # BEGIN ... COMMIT, or ROLLBACK on exception
            _set_timeouts(conn, lock_timeout_ms, statement_timeout_ms)
            _apply(conn, prepared)
            # The transaction body is done; leaving the block issues COMMIT.
            # T15 uses this point to tell a failed COMMIT from a failure before it.
    except DBAPIError as exc:
        # Already rolled back. "integer out of range" from the database is a safety
        # net behind the checks in code (Q-DB-2): report it as amount_out_of_range.
        if getattr(exc.orig, "sqlstate", None) == NUMERIC_VALUE_OUT_OF_RANGE:
            raise AmountOutOfRange() from exc
        raise


def _set_timeouts(conn: Connection, lock_timeout_ms: int, statement_timeout_ms: int) -> None:
    # SET does not take bind parameters; int() keeps the values literal integers.
    conn.execute(text(f"SET LOCAL lock_timeout = '{int(lock_timeout_ms)}ms'"))
    conn.execute(text(f"SET LOCAL statement_timeout = '{int(statement_timeout_ms)}ms'"))


def _apply(conn: Connection, prepared: PreparedBatch) -> None:
    batch = prepared.batch

    # One statement locks the payer and every payee, in ascending id order.
    # The same global order in every transaction rules out lock cycles.
    rows = conn.execute(
        select(firms.c.id, firms.c.uuid, firms.c.balance_cents)
        .where(firms.c.uuid.in_(sorted(prepared.firm_uuids)))
        .order_by(firms.c.id)
        .with_for_update()
    ).all()
    by_uuid = {row.uuid: row for row in rows}

    # Checks on values read under the locks (7.3-7.5), in this order.
    if by_uuid.keys() != prepared.firm_uuids:
        raise UnknownFirm()
    payer = by_uuid[batch.payer_firm_uuid]
    if payer.balance_cents < prepared.total_cents:
        raise InsufficientFunds()
    for payee_uuid, credit in prepared.credits.items():
        if by_uuid[payee_uuid].balance_cents + credit > INT_MAX:
            raise AmountOutOfRange()

    # Writes (7.6-7.8): payments, then the payer, then payees by ascending id.
    fault_hook("insert_payments", conn)
    conn.execute(
        insert(payments),
        [
            {
                "payer_firm_id": payer.id,
                "payee_firm_id": by_uuid[p.payee_firm_uuid].id,
                "amount_cents": p.amount_cents,
                "description": p.description,
            }
            for p in batch.payments
        ],
    )
    fault_hook("debit_payer", conn)
    conn.execute(
        update(firms)
        .where(firms.c.id == payer.id)
        .values(balance_cents=firms.c.balance_cents - prepared.total_cents)
    )
    credits_by_id = {by_uuid[uuid].id: credit for uuid, credit in prepared.credits.items()}
    for n, payee_id in enumerate(sorted(credits_by_id), start=1):
        fault_hook(f"credit_payee_{n}", conn)
        conn.execute(
            update(firms)
            .where(firms.c.id == payee_id)
            .values(balance_cents=firms.c.balance_cents + credits_by_id[payee_id])
        )
