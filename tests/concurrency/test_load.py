"""TC-147: hundreds of random parallel batches between the three firms.

Parallelism is bounded by the pools (pool_size + max_overflow per instance), so
every request gets a connection without waiting for the pool: the expectations
stay strict (only 201 and insufficient_funds, one attempt each). Running out of
pooled connections is tested separately below: 503, nothing written.
"""

import random
from collections import Counter, defaultdict
from collections.abc import Iterator

import pytest
from sqlalchemy import URL, Engine, event

from app.config import Settings
from app.db import make_engine
from tests.concurrency.helpers import CONTENTION_TIMEOUTS, UUID_BY_ID, Outcome, pool_capacity, run_together, run_within_pools, submit, summary
from tests.invariants import assert_no_negative_balances, assert_total_preserved, take_snapshot


def random_batch(rng: random.Random) -> dict:
    payer = rng.choice([1, 2, 3])
    payees = [i for i in (1, 2, 3) if i != payer]
    return {
        "payer_firm_uuid": UUID_BY_ID[payer],
        "payments": [
            {
                "payee_firm_uuid": UUID_BY_ID[rng.choice(payees)],
                "amount": f"{rng.randint(1, 30000)}.{rng.randint(0, 99):02d}",
                "description": "load",
            }
            for _ in range(rng.randint(1, 5))
        ],
    }


def test_random_parallel_load(clean_db: Engine, second_engine: Engine):
    rng = random.Random(20261219)  # fixed seed: reproducible batches
    datas = [random_batch(rng) for _ in range(300)]
    engines = [clean_db, second_engine] * 150
    with clean_db.connect() as conn:
        before = take_snapshot(conn)

    assert pool_capacity(clean_db) == pool_capacity(second_engine) == 15  # 10 + 5, as in production
    outcomes = run_within_pools([(e, lambda e=e, d=d: submit(e, d, **CONTENTION_TIMEOUTS)) for e, d in zip(engines, datas)])

    codes = Counter(o.code for o in outcomes)
    assert set(codes) <= {"201", "insufficient_funds"}, summary(outcomes)  # no 503, no 500
    assert {o.attempts for o in outcomes if o.code == "201"} == {1}  # no deadlock retries

    with clean_db.connect() as conn:
        after = take_snapshot(conn)
    assert_total_preserved(before, after)  # INV-1
    assert_no_negative_balances(after)  # INV-2
    assert len(after.payments) == sum(len(d["payments"]) for d, o in zip(datas, outcomes) if o.code == "201")

    # Each firm's balance moved by exactly what the payments table says it paid and received.
    paid, received = defaultdict(int), defaultdict(int)
    for p in after.payments:
        paid[p.payer_firm_id] += p.amount_cents
        received[p.payee_firm_id] += p.amount_cents
    for firm_id, balance in after.balances.items():
        assert balance == before.balances[firm_id] - paid[firm_id] + received[firm_id]


# --- Pool exhausted under load: 503 and no change ---------------------------------------


@pytest.fixture
def two_connection_engine(db_url: URL, clean_db: Engine) -> Iterator[Engine]:
    """An instance with 2 pooled connections, no overflow, 200 ms wait for a connection."""
    eng = make_engine(
        Settings(
            database_url=db_url.render_as_string(hide_password=False),
            db_pool_size=2,
            db_max_overflow=0,
            db_pool_timeout_ms=200,
        )
    )
    yield eng
    eng.dispose()


def test_requests_beyond_the_pool_get_503_and_change_nothing(clean_db: Engine, two_connection_engine: Engine):
    """Both pooled connections are busy; 10 parallel batches find none within 200 ms."""
    statements: list[str] = []
    event.listen(two_connection_engine, "before_cursor_execute", lambda c, cur, stmt, *a: statements.append(stmt))
    with clean_db.connect() as conn:
        before = take_snapshot(conn)

    held = [two_connection_engine.connect() for _ in range(pool_capacity(two_connection_engine))]
    try:
        statements.clear()
        datas = [random_batch(random.Random(i)) for i in range(10)]
        outcomes = run_together([lambda d=d: submit(two_connection_engine, d) for d in datas])
    finally:
        for conn in held:
            conn.close()

    assert outcomes == [Outcome("service_unavailable")] * 10  # no attempt was made
    assert statements == []  # nothing reached the database: the pool refused, not PostgreSQL
    with clean_db.connect() as conn:
        after = take_snapshot(conn)
    assert after == before

    # With the connections back, the same instance works again.
    assert submit(two_connection_engine, datas[0]).code in {"201", "insufficient_funds"}
