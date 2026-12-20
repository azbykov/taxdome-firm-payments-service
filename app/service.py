"""Batch processing: transaction, row locks, retries.

prepare_batch is stage 6 of architecture §5: checks that need no database.
It is an early rejection only; balances are checked again under the row locks.

process_batch is stage 7 (architecture §7): one attempt is one transaction.
It is retried on deadlock only; a failed COMMIT is never retried.

With an Idempotency-Key (architecture §7.3, docs/idempotency.md §3) the key row
is inserted first, before the firms are locked, and committed together with
the payments. A key that is already committed ends the transaction with a
ROLLBACK: a replay of the same batch, or 409 for a different one.
"""

import enum
import random
import time
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import Connection, Engine, LargeBinary, insert, literal, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from app.db import DEADLOCK_DETECTED, classify, sqlstate
from app.errors import (
    AmountOutOfRange,
    CommitOutcomeUnknown,
    DeadlockRetriesExhausted,
    IdempotencyKeyReused,
    InsufficientFunds,
    PoolExhausted,
    SelfPayment,
    UnknownFirm,
)
from app.idempotency import IdempotencyKey
from app.money import INT_MAX
from app.schemas import Batch
from app.tables import firms, idempotency_keys, payments


# Fault injection point for tests (T12): called before each write step with the step
# name and the transaction's connection. Steps: "key_claimed" (with a key, right after
# its row was inserted, before the firms are locked), "insert_payments", "debit_payer",
# "credit_payee_1", "credit_payee_2", ... (payees in ascending id order). No-op in production.
FaultHook = Callable[[str, Connection], None]


def _no_fault(step: str, conn: Connection) -> None:
    pass


fault_hook: FaultHook = _no_fault

MAX_ATTEMPTS = 4  # 1 + 3 retries, on deadlock only
RETRY_DELAY_MIN_S = 0.050
RETRY_DELAY_MAX_S = 0.100
sleep = time.sleep  # replaced in tests


@dataclass
class BatchStats:
    """Filled in by process_batch, also when it raises (for the request log)."""

    attempts: int = 0
    transaction_ms: float = 0.0  # time inside transactions, pauses excluded
    replayed: bool = False  # the key was already committed for this batch: nothing was written


class _Result(enum.Enum):
    APPLIED = "applied"  # the batch was written and committed
    REPLAYED = "replayed"  # the key is committed with the same fingerprint; ROLLBACK
    CONFLICT = "conflict"  # the key is committed with another fingerprint; ROLLBACK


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
    max_attempts: int = MAX_ATTEMPTS,
    stats: BatchStats | None = None,
    idempotency: IdempotencyKey | None = None,
) -> int:
    """Apply the whole batch in one transaction, or nothing. Returns the number of attempts.

    One attempt is one transaction. Only a deadlock (40P01) is retried: the failed
    transaction is rolled back and its connection returned to the pool, then after
    a 50-100 ms pause the whole batch runs again in a new transaction, which reads
    the balances afresh. At most `max_attempts` attempts (1 + 3 retries), then
    DeadlockRetriesExhausted (503). Everything else is raised at once:
    UnknownFirm / InsufficientFunds / AmountOutOfRange (422), LockTimeout /
    StatementTimeout / DatabaseUnavailable / PoolExhausted (503), CommitOutcomeUnknown (500),
    or the original error (500).

    With `idempotency`: a replay of a committed batch sets stats.replayed and
    returns normally; the same key with another batch raises IdempotencyKeyReused
    (409) after the transaction has ended.
    """
    stats = stats if stats is not None else BatchStats()
    for attempt in range(1, max_attempts + 1):
        stats.attempts = attempt
        started = time.perf_counter()
        try:
            result = _attempt(engine, prepared, idempotency, lock_timeout_ms, statement_timeout_ms)
        except PoolTimeout as exc:
            # No connection within pool_timeout: no transaction was started.
            raise PoolExhausted() from exc
        except DBAPIError as exc:
            error = exc
        else:
            if result is _Result.CONFLICT:
                raise IdempotencyKeyReused()
            stats.replayed = result is _Result.REPLAYED
            return attempt
        finally:
            stats.transaction_ms += _ms_since(started)  # pauses are not counted

        # The engine.begin() block has exited: ROLLBACK is done and the
        # connection is back in the pool, so the pause below holds no connection.
        if sqlstate(error) != DEADLOCK_DETECTED:
            domain_error = classify(error)
            if domain_error is not None:
                raise domain_error from error
            raise error
        if attempt == max_attempts:
            raise DeadlockRetriesExhausted() from error
        sleep(retry_delay())
    raise AssertionError("unreachable")  # max_attempts >= 1


def _ms_since(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 1)


def retry_delay() -> float:
    """Pause before a retry after a deadlock, in seconds (50-100 ms, A-9)."""
    return random.uniform(RETRY_DELAY_MIN_S, RETRY_DELAY_MAX_S)


def _attempt(
    engine: Engine,
    prepared: PreparedBatch,
    idempotency: IdempotencyKey | None,
    lock_timeout_ms: int,
    statement_timeout_ms: int,
) -> _Result:
    """One transaction: BEGIN ... COMMIT, or ROLLBACK.

    COMMIT happens in one place only: leaving the block normally after _apply.
    A committed key (branch A) ends the transaction with an explicit ROLLBACK
    before returning, so the context manager has nothing left to commit, and a
    broken connection there can never look like an unknown COMMIT outcome.

    A failure before body_done leaves the batch certainly not committed. A failure
    after it happened during COMMIT: the batch may or may not have been applied,
    so it is reported as CommitOutcomeUnknown (500) and never retried, because a
    retry could debit the payer twice. A client with an Idempotency-Key can resend.
    """
    body_done = False
    try:
        # Not engine.begin(): branch A needs the transaction object to roll it back.
        with engine.connect() as conn, conn.begin() as transaction:
            _set_timeouts(conn, lock_timeout_ms, statement_timeout_ms)
            if idempotency is not None:
                stored_hash = _claim_key(conn, idempotency, prepared.batch.payer_firm_uuid)
                if stored_hash is not None:  # branch A: committed by an earlier request
                    transaction.rollback()  # nothing was written; no COMMIT
                    if stored_hash == idempotency.request_hash:
                        return _Result.REPLAYED
                    return _Result.CONFLICT
                fault_hook("key_claimed", conn)  # branch B: the key row is ours, uncommitted
            _apply(conn, prepared)
            body_done = True  # leaving the block now issues COMMIT
        return _Result.APPLIED
    except Exception as exc:
        if body_done:
            raise CommitOutcomeUnknown() from exc
        raise


def _claim_key(conn: Connection, idempotency: IdempotencyKey, payer_uuid: str) -> bytes | None:
    """Step 1 of docs/idempotency.md §3.2. None: the key row is ours (uncommitted).

    Keys are scoped to the payer: the row is (payer_firm_id, key). The payer's id
    comes from a plain subquery on firms, which takes no row lock, so the lock
    order of the batch stays "key first, then all firms in one FOR UPDATE".

    Otherwise the request_hash of the committed row. If another transaction holds
    an uncommitted row with this payer and key, the INSERT waits for it (up to
    lock_timeout, then 55P03 -> 503): after its COMMIT, DO NOTHING returns no row
    and the SELECT, a new statement with a new snapshot under READ COMMITTED, sees
    the committed row; after its ROLLBACK the INSERT goes through.

    An unknown payer inserts nothing and finds nothing: UnknownFirm (422), the
    same answer as without a key.
    """
    payer_id = select(firms.c.id).where(firms.c.uuid == payer_uuid).scalar_subquery()
    for _ in range(2):
        claimed = conn.execute(
            pg_insert(idempotency_keys)
            .from_select(
                ["payer_firm_id", "key", "request_hash"],
                select(payer_id, literal(idempotency.key), literal(idempotency.request_hash, LargeBinary))
                .where(payer_id.is_not(None)),
            )
            .on_conflict_do_nothing(index_elements=[idempotency_keys.c.payer_firm_id, idempotency_keys.c.key])
            .returning(idempotency_keys.c.key)
        ).first()
        if claimed is not None:
            return None
        stored = conn.execute(
            select(idempotency_keys.c.request_hash).where(
                idempotency_keys.c.payer_firm_id == payer_id, idempotency_keys.c.key == idempotency.key
            )
        ).scalar_one_or_none()
        if stored is not None:
            return bytes(stored)
        if conn.execute(select(payer_id)).scalar() is None:
            raise UnknownFirm()
        # The row was deleted between the two statements (only possible with a
        # manual cleanup, §4.7): the key is free again, so try to claim it once more.
    raise RuntimeError("idempotency key neither claimed nor found")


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
