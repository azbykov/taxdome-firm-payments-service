"""T14: retries on deadlock (40P01) only, at most 4 attempts, 50-100 ms pause outside
the transaction (TC-151, TC-152, TC-153)."""

import psycopg.errors
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import OperationalError

from app import service
from app.errors import DeadlockRetriesExhausted, InsufficientFunds, LockTimeout
from app.schemas import validate_batch
from app.service import prepare_batch, process_batch
from tests.invariants import assert_batch_applied, assert_unchanged, take_snapshot

P = "3f1c9a2e-7b4d-4c1e-9a55-2d8e6f0b7c41"
L = "8b2e4c71-0d3a-4f6e-b1c9-5a7d2e9f4c10"
N = "e5f18b3c-2a9d-4c07-8e6b-1d4a7f9c3b25"
BODY = {"payer_firm_uuid": P, "payments": [{"amount": "100", "payee_firm_uuid": L, "description": "x"}]}


def deadlock() -> OperationalError:
    """What SQLAlchemy raises when PostgreSQL reports 40P01."""
    return OperationalError("UPDATE firms ...", {}, psycopg.errors.DeadlockDetected("deadlock detected"))


def lock_timeout() -> OperationalError:
    return OperationalError("SELECT ... FOR UPDATE", {}, psycopg.errors.LockNotAvailable("lock timeout"))


def snapshot(engine: Engine):
    with engine.connect() as conn:
        return take_snapshot(conn)


def prepared(payer: str, payee: str, amount: str):
    return prepare_batch(
        validate_batch(
            {"payer_firm_uuid": payer, "payments": [{"amount": amount, "payee_firm_uuid": payee, "description": "x"}]}
        )
    )


class Pauses:
    """Replaces service.sleep: records each pause and the pool state during it."""

    def __init__(self, engine: Engine, during=None):
        self.engine = engine
        self.delays: list[float] = []
        self.checked_out: list[int] = []
        self.during = during

    def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)
        self.checked_out.append(self.engine.pool.checkedout())
        if self.during:
            self.during(len(self.delays))


@pytest.fixture
def pauses(clean_db: Engine, monkeypatch: pytest.MonkeyPatch) -> Pauses:
    p = Pauses(clean_db)
    monkeypatch.setattr(service, "sleep", p)
    return p


def deadlock_on_attempts(monkeypatch, failing: int | None, calls: list):
    """Hook raising a deadlock on the first `failing` attempts (None: on every attempt)."""

    def hook(step: str, conn: Connection) -> None:
        if step == "insert_payments":
            calls.append(step)
            if failing is None or len(calls) <= failing:
                raise deadlock()

    monkeypatch.setattr(service, "fault_hook", hook)


def test_deadlock_on_first_three_attempts_then_success(
    client: TestClient, clean_db: Engine, monkeypatch: pytest.MonkeyPatch, pauses: Pauses
):
    """TC-151 over HTTP: 201 on the 4th attempt, the batch applied exactly once."""
    calls: list = []
    deadlock_on_attempts(monkeypatch, 3, calls)
    before = snapshot(clean_db)

    resp = client.post("/bulk_payments", json=BODY)

    assert resp.status_code == 201
    assert len(calls) == 4
    assert_batch_applied(before, snapshot(clean_db), payer_firm_id=1, n_payments=1)  # INV-4: once


def test_attempts_are_returned(clean_db: Engine, monkeypatch: pytest.MonkeyPatch, pauses: Pauses):
    """TC-151: the attempt count is observable."""
    deadlock_on_attempts(monkeypatch, 3, [])
    assert process_batch(clean_db, prepared(P, L, "1")) == 4


def test_no_deadlock_is_one_attempt(clean_db: Engine, pauses: Pauses):
    assert process_batch(clean_db, prepared(P, L, "1")) == 1
    assert pauses.delays == []


def test_pause_is_50_to_100_ms_and_holds_no_connection(
    clean_db: Engine, monkeypatch: pytest.MonkeyPatch, pauses: Pauses
):
    """TC-151: between attempts the connection is back in the pool (checkedout == 0)."""
    deadlock_on_attempts(monkeypatch, 3, [])
    process_batch(clean_db, prepared(P, L, "1"))
    assert len(pauses.delays) == 3
    assert all(0.050 <= d <= 0.100 for d in pauses.delays)
    assert pauses.checked_out == [0, 0, 0]


def test_real_pause_duration(clean_db: Engine, monkeypatch: pytest.MonkeyPatch):
    """The real time.sleep is used by default: one retry takes 50-100 ms more."""
    import time

    deadlock_on_attempts(monkeypatch, 1, [])
    started = time.monotonic()
    assert process_batch(clean_db, prepared(P, L, "1")) == 2
    assert time.monotonic() - started >= 0.050


def test_deadlock_on_every_attempt_is_503(
    client: TestClient, clean_db: Engine, monkeypatch: pytest.MonkeyPatch, pauses: Pauses
):
    """TC-152: 503 after exactly 4 attempts, nothing changed, 150-300 ms of pauses."""
    calls: list = []
    deadlock_on_attempts(monkeypatch, None, calls)
    before = snapshot(clean_db)

    resp = client.post("/bulk_payments", json=BODY)

    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "service_unavailable"
    assert "retry-after" not in resp.headers
    assert len(calls) == 4
    assert len(pauses.delays) == 3  # no pause after the last attempt
    assert 0.150 <= sum(pauses.delays) <= 0.300
    assert_unchanged(before, snapshot(clean_db))


def test_exhausted_retries_raise(clean_db: Engine, monkeypatch: pytest.MonkeyPatch, pauses: Pauses):
    deadlock_on_attempts(monkeypatch, None, [])
    with pytest.raises(DeadlockRetriesExhausted):
        process_batch(clean_db, prepared(P, L, "1"))


def test_retry_reads_balances_again(client: TestClient, clean_db: Engine, monkeypatch: pytest.MonkeyPatch):
    """TC-153: the payer's balance drops between attempts; the retry sees it -> 422."""
    calls: list = []
    deadlock_on_attempts(monkeypatch, 1, calls)

    def spend_during_pause(n: int) -> None:
        with clean_db.begin() as conn:  # another transaction leaves L with 100 cents
            # If the service still held its row lock here, fail fast instead of hanging.
            conn.execute(text("SET LOCAL lock_timeout = '1s'"))
            conn.execute(text("UPDATE firms SET balance_cents = 100 WHERE id = 2"))

    pauses = Pauses(clean_db, during=spend_during_pause)
    monkeypatch.setattr(service, "sleep", pauses)
    before = snapshot(clean_db)

    resp = client.post("/bulk_payments", json={**BODY, "payer_firm_uuid": L, "payments": [
        {"amount": "300", "payee_firm_uuid": N, "description": "x"}
    ]})

    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "insufficient_funds"
    assert len(pauses.delays) == 1  # one retry; it stopped at the balance check, before INSERT
    assert len(calls) == 1
    after = snapshot(clean_db)
    assert after.payments == before.payments
    assert after.balances == {**before.balances, 2: 100}


@pytest.mark.parametrize(
    ("error", "expected"),
    [(lock_timeout, LockTimeout), (lambda: RuntimeError("boom"), RuntimeError)],
    ids=["55P03", "other"],
)
def test_other_errors_are_not_retried(
    clean_db: Engine, monkeypatch: pytest.MonkeyPatch, pauses: Pauses, error, expected
):
    calls: list = []

    def hook(step: str, conn: Connection) -> None:
        if step == "insert_payments":
            calls.append(step)
            raise error()

    monkeypatch.setattr(service, "fault_hook", hook)
    with pytest.raises(expected):
        process_batch(clean_db, prepared(P, L, "1"))
    assert len(calls) == 1
    assert pauses.delays == []


def test_domain_rejection_is_not_retried(clean_db: Engine, pauses: Pauses):
    with pytest.raises(InsufficientFunds):
        process_batch(clean_db, prepared(L, N, "500.01"))
    assert pauses.delays == []


# --- With an Idempotency-Key (I-07, docs/idempotency.md §4.6) ---------------------------


def keyed(p, key: str = "K"):
    from app.idempotency import IdempotencyKey, fingerprint

    return IdempotencyKey(key, fingerprint(p.batch))


def key_rows(engine: Engine) -> int:
    with engine.connect() as conn:
        return conn.execute(text("SELECT count(*) FROM idempotency_keys")).scalar_one()


def test_deadlock_with_key_claims_the_key_again_on_the_retry(
    clean_db: Engine, monkeypatch: pytest.MonkeyPatch, pauses: Pauses
):
    """AT-16: the rollback of attempt 1 frees the key; attempt 2 claims it and applies the batch."""
    from app.service import BatchStats

    calls: list = []
    deadlock_on_attempts(monkeypatch, 1, calls)
    before = snapshot(clean_db)
    p = prepared(P, L, "1")
    stats = BatchStats()

    assert process_batch(clean_db, p, stats=stats, idempotency=keyed(p)) == 2

    assert stats.replayed is False
    assert len(calls) == 2 and len(pauses.delays) == 1
    assert pauses.checked_out == [0]  # the pause holds no connection, so no key lock either
    assert_batch_applied(before, snapshot(clean_db), payer_firm_id=1, n_payments=1)
    assert key_rows(clean_db) == 1


def test_key_committed_during_the_pause_makes_the_retry_a_replay(
    clean_db: Engine, db_url, monkeypatch: pytest.MonkeyPatch
):
    """AT-16a: while request 1 waits after a deadlock, request 2 with the same key commits
    on another instance; attempt 2 of request 1 finds the key and replays."""
    from app.config import Settings
    from app.db import make_engine
    from app.service import BatchStats

    calls: list = []
    deadlock_on_attempts(monkeypatch, 1, calls)  # only the very first insert_payments fails
    before = snapshot(clean_db)
    p = prepared(P, L, "1")
    second_engine = make_engine(Settings(database_url=db_url.render_as_string(hide_password=False)))
    second = BatchStats()

    def other_instance_during_pause(n: int) -> None:
        process_batch(second_engine, p, stats=second, idempotency=keyed(p))

    monkeypatch.setattr(service, "sleep", Pauses(clean_db, during=other_instance_during_pause))
    first = BatchStats()
    try:
        assert process_batch(clean_db, p, stats=first, idempotency=keyed(p)) == 2
    finally:
        second_engine.dispose()

    assert (second.attempts, second.replayed) == (1, False)  # applied by instance 2
    assert first.replayed is True  # instance 1, attempt 2: a replay
    assert len(calls) == 2  # attempt 2 of request 1 never reached insert_payments
    assert_batch_applied(before, snapshot(clean_db), payer_firm_id=1, n_payments=1)  # exactly once
    assert key_rows(clean_db) == 1


def test_deadlock_on_every_attempt_with_key_leaves_no_key(
    client: TestClient, clean_db: Engine, monkeypatch: pytest.MonkeyPatch, pauses: Pauses
):
    """503 after 4 attempts; the key is not remembered, so a resend runs the batch."""
    calls: list = []
    deadlock_on_attempts(monkeypatch, None, calls)
    before = snapshot(clean_db)

    resp = client.post("/bulk_payments", json=BODY, headers={"Idempotency-Key": "K"})

    assert resp.status_code == 503 and len(calls) == 4
    assert_unchanged(before, snapshot(clean_db))
    assert key_rows(clean_db) == 0

    monkeypatch.undo()
    resp = client.post("/bulk_payments", json=BODY, headers={"Idempotency-Key": "K"})
    assert resp.status_code == 201 and "idempotent-replayed" not in resp.headers
    assert_batch_applied(before, snapshot(clean_db), payer_firm_id=1, n_payments=1)
