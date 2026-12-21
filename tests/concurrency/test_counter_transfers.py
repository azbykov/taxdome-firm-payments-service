"""TC-143...145: opposite and cyclic batches never deadlock, because every transaction
locks its rows in ascending id order with one SELECT. No attempt is ever retried.

Parallelism is bounded by the pools (run_within_pools): a request never waits for
a pooled connection, so a slow machine cannot turn a lock-order test into a 503."""

from collections import Counter

from sqlalchemy import Engine, text

from tests.concurrency.helpers import CONTENTION_TIMEOUTS, L, N, P, body, run_within_pools, submit, summary
from tests.invariants import assert_no_negative_balances, assert_total_preserved, take_snapshot


def snapshot(engine: Engine):
    with engine.connect() as conn:
        return take_snapshot(conn)


def engines(a: Engine, b: Engine, n: int) -> list[Engine]:
    """Alternate between the two instances."""
    return [a if i % 2 == 0 else b for i in range(n)]


def test_opposite_transfers_have_no_deadlock_and_no_retry(clean_db: Engine, second_engine: Engine):
    """TC-143: 50 pairs P->L and L->P "100" at the same time."""
    # Lopez can cover all 50 of its payments ($5 000) without waiting for incoming
    # money, so every request succeeds whatever order the transactions run in.
    with clean_db.begin() as conn:
        conn.execute(text("UPDATE firms SET balance_cents = 500000 WHERE id = 2"))
    before = snapshot(clean_db)
    datas = [body(P, (L, "100")), body(L, (P, "100"))] * 50
    tasks = [(e, lambda e=e, d=d: submit(e, d, **CONTENTION_TIMEOUTS)) for e, d in zip(engines(clean_db, second_engine, 100), datas)]

    outcomes = run_within_pools(tasks)

    assert Counter(o.code for o in outcomes) == {"201": 100}, summary(outcomes)
    assert {o.attempts for o in outcomes} == {1}  # not a single retry
    after = snapshot(clean_db)
    assert after.balances == before.balances  # 50 x 100 dollars each way
    assert len(after.payments) == 100
    assert_total_preserved(before, after)


def test_cyclic_transfers(clean_db: Engine, second_engine: Engine):
    """TC-144: P->L, L->N, N->P at the same time, many times."""
    before = snapshot(clean_db)
    datas = [body(P, (L, "10")), body(L, (N, "10")), body(N, (P, "10"))] * 30
    tasks = [(e, lambda e=e, d=d: submit(e, d, **CONTENTION_TIMEOUTS)) for e, d in zip(engines(clean_db, second_engine, 90), datas)]

    outcomes = run_within_pools(tasks)

    assert Counter(o.code for o in outcomes) == {"201": 90}, summary(outcomes)
    assert {o.attempts for o in outcomes} == {1}
    after = snapshot(clean_db)
    assert after.balances == before.balances
    assert_total_preserved(before, after)


def test_payees_in_different_order(clean_db: Engine, second_engine: Engine):
    """TC-145: [N, L] from P and [L, N]... from another payer, in parallel."""
    before = snapshot(clean_db)
    datas = [body(P, (N, "1"), (L, "1")), body(N, (L, "1"), (P, "1")), body(L, (P, "1"), (N, "1"))] * 30
    tasks = [(e, lambda e=e, d=d: submit(e, d, **CONTENTION_TIMEOUTS)) for e, d in zip(engines(clean_db, second_engine, 90), datas)]

    outcomes = run_within_pools(tasks)

    assert Counter(o.code for o in outcomes) == {"201": 90}, summary(outcomes)
    assert {o.attempts for o in outcomes} == {1}
    after = snapshot(clean_db)
    assert_total_preserved(before, after)
    assert_no_negative_balances(after)
