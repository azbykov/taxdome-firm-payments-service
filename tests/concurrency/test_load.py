"""TC-147: hundreds of random parallel batches between the three firms."""

import random
from collections import Counter, defaultdict

from sqlalchemy import Engine

from tests.concurrency.helpers import UUID_BY_ID, run_together, submit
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

    outcomes = run_together([lambda e=e, d=d: submit(e, d) for e, d in zip(engines, datas)])

    codes = Counter(o.code for o in outcomes)
    assert set(codes) <= {"201", "insufficient_funds"}, codes  # no 503, no 500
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
