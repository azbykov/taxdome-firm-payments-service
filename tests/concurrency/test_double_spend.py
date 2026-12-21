"""TC-140: two parallel L->N "300" requests on two instances; L has 50 000 cents.

No sleeps: the first transaction is stopped after its SELECT ... FOR UPDATE and
balance check, and released only once PostgreSQL reports (pg_blocking_pids) that
the second transaction waits for its row lock. Without FOR UPDATE the second one
never waits, so the test fails instead of passing by luck.
"""

from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import Engine

from app import service
from tests.concurrency.helpers import L, N, HoldAtStep, body, release_and_collect, submit, wait_for_blocked
from tests.invariants import take_snapshot

DATA = body(L, (N, "300"))


@pytest.fixture
def hold(monkeypatch: pytest.MonkeyPatch) -> HoldAtStep:
    h = HoldAtStep("insert_payments")
    monkeypatch.setattr(service, "fault_hook", h)
    return h


@pytest.mark.parametrize("first_on_second_instance", [False, True], ids=["first-on-1", "first-on-2"])
def test_two_debits_only_one_fits(clean_db: Engine, second_engine: Engine, hold: HoldAtStep, first_on_second_instance):
    first_engine, other_engine = (second_engine, clean_db) if first_on_second_instance else (clean_db, second_engine)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = []
        try:
            futures.append(pool.submit(submit, first_engine, DATA))
            assert hold.held.wait(5), "the first transaction never reached its writes"
            futures.append(pool.submit(submit, other_engine, DATA))
            # The second transaction must wait for the first one's row lock on L.
            wait_for_blocked(clean_db, hold.backend_pid, "%FOR UPDATE%", timeout=5)
            assert not futures[1].done()
            hold.release.set()
            first, second = futures[0].result(10), futures[1].result(10)
        finally:
            release_and_collect(clean_db, hold, futures)

    assert (first.code, first.attempts) == ("201", 1)
    assert second.code == "insufficient_funds"  # checked after the lock: 20 000 < 30 000
    with clean_db.connect() as conn:
        snap = take_snapshot(conn)
    assert snap.balances[2] == 20_000
    assert snap.balances[3] == 230_000
    assert len(snap.payments) == 1

