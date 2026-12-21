"""I-08: two instances, one Idempotency-Key (docs/idempotency.md §3.3, §4.1, §5.1; AT-12...AT-15).

Each test proves the race it is about, instead of hoping for it: instance 1
claims the key and is held right after the key INSERT (HoldAfterKey); instance 2
starts with the same key; the test waits until PostgreSQL shows instance 2
blocked inside its key INSERT by instance 1's transaction; only then is
instance 1 released. So every run checks the case "the second request waited
for an uncommitted key", with no sleeps deciding the order.
"""

from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager

import pytest
from sqlalchemy import Engine, text

from app import service
from tests.concurrency.helpers import (
    L,
    N,
    P,
    HoldAfterKey,
    InjectedFailure,
    Outcome,
    submit,
    wait_for_key_waiter,
)
from tests.invariants import take_snapshot

SAMPLE = {
    "payer_firm_uuid": P,
    "payments": [
        {"amount": "6250", "payee_firm_uuid": N, "description": "Overflow returns, August 2026"},
        {"amount": "5800.5", "payee_firm_uuid": N, "description": "Amended returns, August 2026"},
        {"amount": "1200.75", "payee_firm_uuid": L, "description": "Bookkeeping cleanup, 3 clients"},
    ],
}
AFTER_SAMPLE = {1: 3_674_875, 2: 170_075, 3: 1_405_050}
SEED = {1: 5_000_000, 2: 50_000, 3: 200_000}


def one(payer: str, payee: str, amount: str) -> dict:
    return {"payer_firm_uuid": payer, "payments": [{"amount": amount, "payee_firm_uuid": payee, "description": "x"}]}


def state(engine: Engine) -> tuple[dict[int, int], int, int]:
    """(balances, rows in payments, rows in idempotency_keys)."""
    with engine.connect() as conn:
        snap = take_snapshot(conn)
        keys = conn.execute(text("SELECT count(*) FROM idempotency_keys")).scalar_one()
    return snap.balances, len(snap.payments), keys


@contextmanager
def key_race(
    engine: Engine, hold: HoldAfterKey, first: Callable[[], Outcome], second: Callable[[], Outcome]
) -> Iterator[tuple[Future, Future]]:
    """Start `first`, wait until it holds its key, start `second`, wait until it blocks on that key.

    The caller releases the holder (or not) and collects the results. The holder is
    always released on the way out, so a failing assertion never leaves a thread hanging.
    """
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            f1 = pool.submit(first)
            assert hold.claimed.wait(5), "instance 1 never claimed its key"
            f2 = pool.submit(second)
            wait_for_key_waiter(engine, hold.backend_pid)
            yield f1, f2
        finally:
            hold.release.set()


@pytest.fixture
def make_hold(monkeypatch: pytest.MonkeyPatch) -> Callable[..., HoldAfterKey]:
    """Install a HoldAfterKey as the service's fault hook."""

    def make(fail_at: str | None = None) -> HoldAfterKey:
        h = HoldAfterKey(fail_at=fail_at)
        monkeypatch.setattr(service, "fault_hook", h)
        return h

    return make


@pytest.fixture
def hold(make_hold) -> HoldAfterKey:
    return make_hold()


def test_at12_second_instance_waits_and_replays_after_commit(clean_db: Engine, second_engine: Engine, hold):
    """AT-12: instance 1 commits; instance 2, blocked on the key meanwhile, answers a replay."""
    with key_race(
        clean_db, hold, lambda: submit(clean_db, SAMPLE, "K"), lambda: submit(second_engine, SAMPLE, "K")
    ) as (f1, f2):
        assert not f2.done()  # really waiting, not finished
        hold.release.set()
        o1, o2 = f1.result(10), f2.result(10)

    assert o1 == Outcome("201", 1, replayed=False)
    assert o2 == Outcome("201", 1, replayed=True)  # waiting on the key is not a deadlock: one attempt
    assert state(clean_db) == (AFTER_SAMPLE, 3, 1)


def test_at12a_second_instance_applies_after_rollback(clean_db: Engine, second_engine: Engine, make_hold):
    """AT-12a: instance 1 fails after the release and rolls back; instance 2 claims the key and applies."""
    hold = make_hold(fail_at="insert_payments")
    with key_race(
        clean_db, hold, lambda: submit(clean_db, SAMPLE, "K"), lambda: submit(second_engine, SAMPLE, "K")
    ) as (f1, f2):
        hold.release.set()
        f1_error = f1.exception(10)
        o2 = f2.result(10)

    assert isinstance(f1_error, InjectedFailure)  # instance 1: 500 internal_error over HTTP
    assert o2 == Outcome("201", 1, replayed=False)  # branch B: applied by instance 2, not a replay
    assert state(clean_db) == (AFTER_SAMPLE, 3, 1)


def test_at13_same_key_other_batch_waits_then_conflicts(clean_db: Engine, second_engine: Engine, hold):
    """AT-13: instance 2 sends another batch under the held key: 409 once instance 1 commits."""
    with key_race(
        clean_db, hold, lambda: submit(clean_db, SAMPLE, "K"), lambda: submit(second_engine, one(P, L, "1"), "K")
    ) as (f1, f2):
        hold.release.set()
        o1, o2 = f1.result(10), f2.result(10)

    assert o1 == Outcome("201", 1)
    assert o2 == Outcome("idempotency_key_reused")
    assert state(clean_db) == (AFTER_SAMPLE, 3, 1)


def test_at14_both_rejected_when_the_payer_cannot_pay(clean_db: Engine, second_engine: Engine, hold):
    """AT-14: instance 1 is rejected and rolls the key back; instance 2 checks the balance itself."""
    with clean_db.begin() as conn:
        conn.execute(text("UPDATE firms SET balance_cents = 20000 WHERE id = 2"))  # L: 200 dollars
    with key_race(
        clean_db, hold, lambda: submit(clean_db, one(L, N, "300"), "K"), lambda: submit(second_engine, one(L, N, "300"), "K")
    ) as (f1, f2):
        hold.release.set()
        o1, o2 = f1.result(10), f2.result(10)

    assert (o1.code, o2.code) == ("insufficient_funds", "insufficient_funds")
    assert state(clean_db) == ({**SEED, 2: 20_000}, 0, 0)


def test_at15_key_held_longer_than_lock_timeout_is_503(clean_db: Engine, second_engine: Engine, hold):
    """AT-15: instance 2 gives up after lock_timeout (200 ms here) with 503; instance 1 then commits."""
    with key_race(
        clean_db,
        hold,
        lambda: submit(clean_db, SAMPLE, "K"),
        lambda: submit(second_engine, SAMPLE, "K", lock_timeout_ms=200),
    ) as (f1, f2):
        o2 = f2.result(10)  # the holder is still held: instance 2 times out first
        assert not f1.done()
        hold.release.set()
        o1 = f1.result(10)

    assert o2 == Outcome("service_unavailable")
    assert o1 == Outcome("201", 1, replayed=False)
    assert state(clean_db) == (AFTER_SAMPLE, 3, 1)  # only instance 1's batch
    # and a resend from instance 2 now replays
    assert submit(second_engine, SAMPLE, "K") == Outcome("201", 1, replayed=True)


# --- Keys are scoped to the payer ---------------------------------------------------


def test_same_key_of_another_payer_does_not_wait(clean_db: Engine, second_engine: Engine, hold):
    """P holds its uncommitted key K; L's request with K is a different key and goes through at once."""
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1) as pool:
        f1 = pool.submit(submit, clean_db, SAMPLE, "K")
        try:
            assert hold.claimed.wait(5), "instance 1 never claimed its key"
            o2 = submit(second_engine, one(L, N, "1"), "K", lock_timeout_ms=500)  # would 503 if it waited
        finally:
            hold.release.set()
        o1 = f1.result(10)

    assert o2 == Outcome("201", 1, replayed=False)
    assert o1 == Outcome("201", 1, replayed=False)
    assert state(clean_db) == ({1: 3_674_875, 2: 170_075 - 100, 3: 1_405_050 + 100}, 4, 2)


def test_one_payer_many_keys_in_parallel_no_deadlock(clean_db: Engine, second_engine: Engine):
    """Keyed batches of one payer, all at once, on two instances: one attempt each.

    Guards the lock order: the key INSERT must take no lock on the payer's firm
    row (a foreign key check would take FOR KEY SHARE, and two such holders then
    deadlock on their FOR UPDATE).
    """
    from tests.concurrency.helpers import CONTENTION_TIMEOUTS, run_within_pools

    engines = [clean_db, second_engine] * 20
    tasks = [(e, lambda e=e, i=i: submit(e, one(P, L if i % 2 else N, "1"), f"K{i}", **CONTENTION_TIMEOUTS)) for i, e in enumerate(engines)]
    outcomes = run_within_pools(tasks)  # within the pools: a 503 here can only mean a deadlock

    assert {o.code for o in outcomes} == {"201"}
    assert {o.attempts for o in outcomes} == {1}
    assert state(clean_db)[1:] == (40, 40)
