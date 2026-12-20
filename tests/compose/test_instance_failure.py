"""TC-149: one instance is killed in the middle of a load; no batch is half applied,
and a client retry is served by the other instance."""

import random
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from tests.compose.conftest import compose
from tests.compose.helpers import P, L, UUID_BY_ID, balances, body, now, requests_per_instance


def random_batch(rng: random.Random, i: int) -> dict:
    payer = rng.choice([1, 2, 3])
    payees = [f for f in (1, 2, 3) if f != payer]
    return body(
        UUID_BY_ID[payer],
        *[(UUID_BY_ID[rng.choice(payees)], f"{rng.randint(1, 300)}.{rng.randint(0, 99):02d}") for _ in range(rng.randint(1, 5))],
        description=f"tc149-{i}",  # tells the rows of one batch apart
    )


@pytest.fixture
def restore_app1(http):
    yield
    compose("up", "-d", "--wait", "app1")
    # nginx keeps a failed server out of rotation for a while (fail_timeout);
    # wait until it sends requests to app1 again, so later tests see both.
    since = now()
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        http.get("/__probe")
        if '"path": "/__probe"' in compose("logs", "--no-log-prefix", "--since", since, "app1"):
            return
        time.sleep(0.2)
    pytest.fail("nginx did not route to app1 again")


def test_killing_an_instance_under_load(http, db, restore_app1):
    rng = random.Random(149)
    batches = [random_batch(rng, i) for i in range(400)]
    before = balances(db)
    done = 0
    lock = threading.Lock()
    kill_now = threading.Event()

    def send(data: dict) -> int | str:
        nonlocal done
        try:
            status = http.post("/bulk_payments", json=data).status_code
        except httpx.TransportError as exc:
            status = type(exc).__name__
        with lock:
            done += 1
            if done == 60:
                kill_now.set()
        return status

    def killer():
        kill_now.wait()
        compose("kill", "-s", "SIGKILL", "app1")

    k = threading.Thread(target=killer)
    k.start()
    with ThreadPoolExecutor(max_workers=40) as pool:
        outcomes = list(pool.map(send, batches))
    k.join()

    counts = Counter(outcomes)
    # 502: app1 died after nginx sent the request. 504: the same, but the dying
    # container dropped the connection without a reset, so nginx waited 30 s.
    assert set(counts) <= {201, 422, 502, 504}, counts
    assert counts[201] > 0

    # No partial batch: every batch is in the table with all of its rows, or not at all.
    rows = db.execute("SELECT payer_firm_id, payee_firm_id, amount_cents, description FROM payments").fetchall()
    rows_by_batch = Counter(r[3] for r in rows)
    sizes = {f"tc149-{i}": len(b["payments"]) for i, b in enumerate(batches)}
    for name, n in rows_by_batch.items():
        assert n == sizes[name], name
    # Every 201 is in the table; a 502/504 may or may not be (the instance died mid-way).
    for i, status in enumerate(outcomes):
        if status == 201:
            assert f"tc149-{i}" in rows_by_batch
        elif status == 422:
            assert f"tc149-{i}" not in rows_by_batch

    # Balances moved by exactly what the payments table says (INV-1, INV-2).
    after = balances(db)
    paid, received = defaultdict(int), defaultdict(int)
    for payer, payee, amount, _ in rows:
        paid[payer] += amount
        received[payee] += amount
    for firm_id in before:
        assert after[firm_id] == before[firm_id] - paid[firm_id] + received[firm_id]
        assert after[firm_id] >= 0
    assert sum(after.values()) == sum(before.values())

    # app1 stays down (docker does not restart a killed container), so app2 is alone.
    assert compose("ps", "-a", "--format", "{{.State}}", "app1").strip() == "exited"

    # The client retries: nginx cannot reach app1 and sends it to app2.
    since = now()
    for _ in range(4):
        assert http.post("/bulk_payments", json=body(P, (L, "1"))).status_code == 201
    assert requests_per_instance(since) == {"app1": 0, "app2": 4}
