"""T12: a failure at any write step rolls the whole batch back (FR-3; TC-120, TC-121, TC-127)."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection, Engine, event, text

from app import service
from app.money import INT_MAX
from tests.invariants import Snapshot, assert_unchanged, take_snapshot

P = "3f1c9a2e-7b4d-4c1e-9a55-2d8e6f0b7c41"
L = "8b2e4c71-0d3a-4f6e-b1c9-5a7d2e9f4c10"
N = "e5f18b3c-2a9d-4c07-8e6b-1d4a7f9c3b25"

# P pays L (id 2) 100 dollars and N (id 3) 200 dollars.
BODY = {
    "payer_firm_uuid": P,
    "payments": [
        {"amount": "100", "payee_firm_uuid": L, "description": "a"},
        {"amount": "200", "payee_firm_uuid": N, "description": "b"},
    ],
}


class InjectedFailure(Exception):
    pass


def snapshot(engine: Engine) -> Snapshot:
    with engine.connect() as conn:
        return take_snapshot(conn)


def balances(conn: Connection) -> dict[int, int]:
    return dict(conn.execute(text("SELECT id, balance_cents FROM firms")).all())


@pytest.fixture
def locking_selects(clean_db: Engine):
    """Counts SELECT ... FOR UPDATE statements: one per transaction attempt."""
    count = []

    def listener(conn, cursor, statement, *args):
        if "FOR UPDATE" in statement:
            count.append(statement)

    event.listen(clean_db, "before_cursor_execute", listener)
    yield count
    event.remove(clean_db, "before_cursor_execute", listener)


def post_and_expect(client, engine, status: int, code: str) -> None:
    before = snapshot(engine)
    resp = client.post("/bulk_payments", json=BODY)
    assert resp.status_code == status, resp.text
    assert resp.json()["error"]["code"] == code
    assert "Traceback" not in resp.text
    assert_unchanged(before, snapshot(engine))  # INV-3: balances and payments as before


def test_failure_crediting_second_payee_rolls_back_everything(
    client: TestClient, clean_db: Engine, monkeypatch: pytest.MonkeyPatch, locking_selects
):
    """TC-127: after the INSERT, the debit and the first credit, the second credit fails."""
    seen = {}

    def fail_on_second_credit(step: str, conn: Connection) -> None:
        if step == "credit_payee_2":
            seen["inside"] = balances(conn)
            with clean_db.connect() as other:  # another transaction sees only committed data
                seen["outside"] = balances(other)
            raise InjectedFailure()

    monkeypatch.setattr(service, "fault_hook", fail_on_second_credit)
    post_and_expect(client, clean_db, 500, "internal_error")

    # The failure really came after the debit and the first credit ...
    assert seen["inside"] == {1: 5_000_000 - 30_000, 2: 50_000 + 10_000, 3: 200_000}
    # ... and nobody else ever saw that intermediate state.
    assert seen["outside"] == {1: 5_000_000, 2: 50_000, 3: 200_000}
    assert len(locking_selects) == 1  # one attempt: not a deadlock, no retry


def test_failure_after_insert_rolls_back_payments(
    client: TestClient, clean_db: Engine, monkeypatch: pytest.MonkeyPatch, locking_selects
):
    """TC-120: payment rows were inserted, then the transaction fails."""
    seen = {}

    def fail_before_debit(step: str, conn: Connection) -> None:
        if step == "debit_payer":
            seen["rows"] = conn.execute(text("SELECT count(*) FROM payments")).scalar_one()
            raise InjectedFailure()

    monkeypatch.setattr(service, "fault_hook", fail_before_debit)
    post_and_expect(client, clean_db, 500, "internal_error")
    assert seen["rows"] == 2
    assert len(locking_selects) == 1


@pytest.mark.parametrize("step", ["insert_payments", "debit_payer", "credit_payee_1", "credit_payee_2"])
def test_failure_at_any_write_step_rolls_back(
    client: TestClient, clean_db: Engine, monkeypatch: pytest.MonkeyPatch, step: str
):
    def fail(s: str, conn: Connection) -> None:
        if s == step:
            raise InjectedFailure()

    monkeypatch.setattr(service, "fault_hook", fail)
    post_and_expect(client, clean_db, 500, "internal_error")


def test_database_integer_out_of_range_is_amount_out_of_range(
    client: TestClient, clean_db: Engine, monkeypatch: pytest.MonkeyPatch
):
    """TC-121: the database rejects the credit (integer out of range) behind the code check."""

    def push_payee_to_int_max(step: str, conn: Connection) -> None:
        if step == "credit_payee_1":  # inside the transaction, after the check in code
            conn.execute(text("UPDATE firms SET balance_cents = :m WHERE id = 2"), {"m": INT_MAX})

    monkeypatch.setattr(service, "fault_hook", push_payee_to_int_max)
    post_and_expect(client, clean_db, 422, "amount_out_of_range")


def test_other_database_constraint_is_500(client: TestClient, clean_db: Engine, monkeypatch: pytest.MonkeyPatch):
    """TC-121: any other constraint (CHECK balance_cents >= 0) -> 500, everything rolled back."""

    def empty_payer(step: str, conn: Connection) -> None:
        if step == "debit_payer":
            conn.execute(text("UPDATE firms SET balance_cents = 0 WHERE id = 1"))

    monkeypatch.setattr(service, "fault_hook", empty_payer)
    post_and_expect(client, clean_db, 500, "internal_error")


def test_successful_batch_after_a_failed_one(client: TestClient, clean_db: Engine, monkeypatch: pytest.MonkeyPatch):
    """The failed transaction leaves no lock or broken connection behind."""

    def fail(step: str, conn: Connection) -> None:
        raise InjectedFailure()

    monkeypatch.setattr(service, "fault_hook", fail)
    assert client.post("/bulk_payments", json=BODY).status_code == 500
    monkeypatch.undo()
    assert client.post("/bulk_payments", json=BODY).status_code == 201
    assert snapshot(clean_db).balances == {1: 4_970_000, 2: 60_000, 3: 220_000}


# --- With an Idempotency-Key (I-06, AT-9) ------------------------------------------------


def key_count(engine: Engine) -> int:
    with engine.connect() as conn:
        return conn.execute(text("SELECT count(*) FROM idempotency_keys")).scalar_one()


@pytest.mark.parametrize("step", ["key_claimed", "insert_payments", "debit_payer", "credit_payee_1", "credit_payee_2"])
def test_failure_with_a_key_rolls_the_key_back_and_a_resend_applies(
    client: TestClient, clean_db: Engine, monkeypatch: pytest.MonkeyPatch, step: str
):
    """AT-9: the key row goes with everything else; resending with the same key applies the batch once."""

    def fail(s: str, conn: Connection) -> None:
        if s == step:
            raise InjectedFailure()

    monkeypatch.setattr(service, "fault_hook", fail)
    before = snapshot(clean_db)
    resp = client.post("/bulk_payments", json=BODY, headers={"Idempotency-Key": "K"})
    assert resp.status_code == 500 and resp.json()["error"]["code"] == "internal_error"
    assert_unchanged(before, snapshot(clean_db))
    assert key_count(clean_db) == 0

    monkeypatch.undo()
    resp = client.post("/bulk_payments", json=BODY, headers={"Idempotency-Key": "K"})
    assert resp.status_code == 201
    assert "idempotent-replayed" not in resp.headers  # applied now, not a replay
    after = snapshot(clean_db)
    assert after.balances == {1: 4_970_000, 2: 60_000, 3: 220_000}
    assert len(after.payments) == 2
    assert key_count(clean_db) == 1
