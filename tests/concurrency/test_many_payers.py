"""TC-141, TC-142, TC-146: many requests on the same rows, on two instances.

The many-request tests run within the pools' capacity (run_within_pools), so no
request waits for a pooled connection; the expectations stay exact."""

import logging
import threading
from collections import Counter

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from app.config import Settings
from app.main import create_app
from tests.concurrency.helpers import CONTENTION_TIMEOUTS, L, N, P, body, run_together, run_within_pools, submit, summary
from tests.invariants import assert_no_negative_balances, assert_total_preserved, take_snapshot


def snapshot(engine: Engine):
    with engine.connect() as conn:
        return take_snapshot(conn)


def test_hundred_requests_over_http_on_two_instances(clean_db: Engine, second_engine: Engine, caplog):
    """TC-141: 100 x L->N "10" while L has 50 000 cents: exactly 50 succeed."""
    caplog.set_level(logging.ERROR, logger="app.errors")
    settings = Settings(
        db_lock_timeout_ms=CONTENTION_TIMEOUTS["lock_timeout_ms"],
        db_statement_timeout_ms=CONTENTION_TIMEOUTS["statement_timeout_ms"],
    )
    apps = [create_app(settings=settings, engine=clean_db), create_app(settings=settings, engine=second_engine)]
    local = threading.local()

    def post(i: int):
        # One client per thread and instance; requests alternate between the instances.
        clients = getattr(local, "clients", None)
        if clients is None:
            clients = local.clients = [TestClient(a, raise_server_exceptions=False) for a in apps]
        return clients[i % 2].post("/bulk_payments", json=body(L, (N, "10"))).status_code

    before = snapshot(clean_db)
    instance = [clean_db, second_engine]
    statuses = run_within_pools([(instance[i % 2], lambda i=i: post(i)) for i in range(100)])

    # On failure, name the exception behind each 5xx (the error handler logs it).
    errors = Counter(type(r.exc_info[1]).__name__ for r in caplog.records if r.name == "app.errors" and r.exc_info)
    assert Counter(statuses) == {201: 50, 422: 50}, (Counter(statuses), errors)
    after = snapshot(clean_db)
    assert after.balances[2] == 0
    assert after.balances[3] == 200_000 + 50_000
    assert len(after.payments) == 50
    assert_total_preserved(before, after)


def test_no_lost_updates_on_a_shared_payee(clean_db: Engine, second_engine: Engine):
    """TC-142: P->N and L->N, 40 each, in parallel: N receives every credit."""
    datas = [body(P, (N, "1")), body(L, (N, "1"))] * 40
    engines = [clean_db, second_engine] * 40
    outcomes = run_within_pools([(e, lambda e=e, d=d: submit(e, d, **CONTENTION_TIMEOUTS)) for e, d in zip(engines, datas)])

    assert Counter(o.code for o in outcomes) == {"201": 80}, summary(outcomes)
    after = snapshot(clean_db)
    assert after.balances == {1: 5_000_000 - 4_000, 2: 50_000 - 4_000, 3: 200_000 + 8_000}


@pytest.mark.parametrize("round_", range(10))
def test_payer_receiving_and_paying_at_once(clean_db: Engine, second_engine: Engine, round_):
    """TC-146: N->L "2500" (N has 2000 dollars) races P->N "1000"."""
    outcomes = run_together(
        [lambda: submit(clean_db, body(N, (L, "2500"))), lambda: submit(second_engine, body(P, (N, "1000")))]
    )
    n_to_l, p_to_n = outcomes
    assert p_to_n.code == "201"
    assert n_to_l.code in {"201", "insufficient_funds"}

    after = snapshot(clean_db)
    assert_no_negative_balances(after)
    if n_to_l.code == "201":  # only possible if P's credit was committed first
        assert after.balances == {1: 4_900_000, 2: 300_000, 3: 50_000}
    else:
        assert after.balances == {1: 4_900_000, 2: 50_000, 3: 300_000}
