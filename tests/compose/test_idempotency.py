"""I-10: Idempotency-Key through nginx and two instances (docs/idempotency.md §5: AT-1, AT-20).

Needs the running system: make up && make test-compose.
"""

import json
import os
import random
import subprocess
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import httpx

from tests.compose.conftest import ROOT, compose
from tests.compose.helpers import (
    L,
    P,
    UUID_BY_ID,
    assert_both_instances_served,
    balances,
    body,
    now,
    request_lines,
)

SAMPLE = json.loads((ROOT / "examples/sample_request.json").read_text())
AFTER_SAMPLE = {1: 3_674_875, 2: 170_075, 3: 1_405_050}
REPLAYED = "idempotent-replayed"


def count(db, table: str) -> int:
    return db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def post(http: httpx.Client, data: dict, key: str) -> httpx.Response:
    return http.post("/bulk_payments", json=data, headers={"Idempotency-Key": key})


RESENDS = 9


def test_replay_is_served_by_either_instance(http, db):
    """The first request applies the batch; every resend, on whichever instance, replays it.

    Both instances get traffic, so at least one replay comes from the instance
    that did not apply the batch: it finds the key in the shared database. Each
    replay gives the first answer again (201, empty body) and changes nothing.
    """
    since = now()
    first = post(http, SAMPLE, "compose-1")
    assert (first.status_code, first.content, first.headers.get(REPLAYED)) == (201, b"", None)
    applied = (balances(db), count(db, "payments"), count(db, "idempotency_keys"))
    assert applied == (AFTER_SAMPLE, 3, 1)

    for _ in range(RESENDS):
        replay = post(http, SAMPLE, "compose-1")
        assert (replay.status_code, replay.content) == (first.status_code, first.content)
        assert replay.headers.get(REPLAYED) == "true"
        assert (balances(db), count(db, "payments"), count(db, "idempotency_keys")) == applied

    assert_both_instances_served(since, total=1 + RESENDS)
    outcomes = [line["idempotency"] for lines in request_lines(since).values() for line in lines]
    assert sorted(outcomes) == ["new"] + ["replayed"] * RESENDS


def test_conflict_and_invalid_key_through_nginx(http, db):
    assert post(http, SAMPLE, "compose-2").status_code == 201
    conflict = post(http, body(P, (L, "1")), "compose-2")
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "idempotency_key_reused"

    # nginx forwards a repeated header as two headers; the application rejects it.
    repeated = http.post(
        "/bulk_payments",
        content=json.dumps(SAMPLE).encode(),
        headers=[("Content-Type", "application/json"), ("Idempotency-Key", "a"), ("Idempotency-Key", "b")],
    )
    assert repeated.status_code == 400
    assert repeated.json()["error"]["code"] == "invalid_idempotency_key"
    assert balances(db) == AFTER_SAMPLE
    assert (count(db, "payments"), count(db, "idempotency_keys")) == (3, 1)


def test_twenty_parallel_requests_with_one_key(http, db):
    """AT-20: the batch is applied once; every other answer is a replay (or 503 if it waited > 2 s)."""
    since = now()

    def send(_: int) -> tuple[int, str | None]:
        resp = post(http, SAMPLE, "compose-parallel")
        return resp.status_code, resp.headers.get(REPLAYED)

    with ThreadPoolExecutor(max_workers=20) as pool:
        outcomes = Counter(pool.map(send, range(20)))

    assert outcomes[(201, None)] == 1, outcomes  # exactly one request applied the batch
    assert set(outcomes) <= {(201, None), (201, "true"), (503, None)}, outcomes
    assert balances(db) == AFTER_SAMPLE
    assert (count(db, "payments"), count(db, "idempotency_keys")) == (3, 1)
    assert_both_instances_served(since, total=20)


def run_sample(key: str | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.pop("IDEMPOTENCY_KEY", None)
    if key is not None:
        env["IDEMPOTENCY_KEY"] = key
    return subprocess.run(["make", "-s", "sample"], cwd=ROOT, capture_output=True, text=True, env=env)


def test_sample_with_a_key_twice_is_applied_once(db):
    first = run_sample("sample-1")
    second = run_sample("sample-1")
    assert first.returncode == 0 and second.returncode == 0, second.stderr
    assert "Idempotent-Replayed" not in first.stdout
    assert "HTTP 201\nIdempotent-Replayed: true" in second.stdout
    assert balances(db) == AFTER_SAMPLE


def test_resend_with_the_key_after_an_instance_dies(http, db, restore_app1):
    """The answer is lost when app1 is killed (502/504 or a broken connection); the client
    resends every such batch with its key. Each batch ends up applied exactly once."""
    rng = random.Random(1010)
    batches = []
    for i in range(200):
        payer = rng.choice([1, 2, 3])
        payee = rng.choice([f for f in (1, 2, 3) if f != payer])
        batches.append(body(UUID_BY_ID[payer], (UUID_BY_ID[payee], f"{rng.randint(1, 50)}.{rng.randint(0, 99):02d}"),
                            description=f"i10-{i}"))
    done, lock, kill_now = 0, threading.Lock(), threading.Event()

    def send(i: int) -> int | str:
        nonlocal done
        try:
            status = post(http, batches[i], f"i10-{i}").status_code
        except httpx.TransportError as exc:
            status = type(exc).__name__
        with lock:
            done += 1
            if done == 40:
                kill_now.set()
        return status

    def killer():
        kill_now.wait()
        compose("kill", "-s", "SIGKILL", "app1")

    k = threading.Thread(target=killer)
    k.start()
    with ThreadPoolExecutor(max_workers=20) as pool:
        first = list(pool.map(send, range(len(batches))))
    k.join()
    lost = [i for i, s in enumerate(first) if s not in (201, 422)]
    assert set(first) <= {201, 422, 502, 504, "RemoteProtocolError", "ReadError"}, Counter(first)

    # The client resends the batches whose answer it did not get; app1 is down, so app2 serves them.
    # A 503 means the dead instance's transaction still held the key (lock_timeout): resend later.
    def resend(i: int) -> httpx.Response:
        for _ in range(5):
            resp = post(http, batches[i], f"i10-{i}")
            if resp.status_code != 503:
                return resp
        return resp

    resent = {i: resend(i) for i in lost}
    for i, resp in resent.items():
        assert resp.status_code in (201, 422), (i, resp.status_code)

    rows = Counter(r[0] for r in db.execute("SELECT description FROM payments").fetchall())
    assert all(n == 1 for n in rows.values()), [d for d, n in rows.items() if n > 1]  # never twice
    keys = {r[0] for r in db.execute("SELECT key FROM idempotency_keys").fetchall()}
    for i, status in enumerate(first):
        final = resent[i].status_code if i in resent else status
        applied = f"i10-{i}" in rows
        assert applied == (final == 201), (i, status, final)
        assert (f"i10-{i}" in keys) == applied
    # Some of the lost answers were in fact committed: those resends are replays.
    replays = [i for i, r in resent.items() if r.headers.get(REPLAYED) == "true"]
    assert all(f"i10-{i}" in rows for i in replays)
    assert sum(balances(db).values()) == 5_250_000  # INV-1
