"""I-04: Idempotency-Key in the service layer (docs/idempotency.md §3, §4; AT-3...AT-9).

process_batch with and without a key, against the real database. HTTP (status,
Idempotent-Replayed header) is covered in I-05; the transaction ending without
COMMIT (TX-1...TX-8) in I-06; races between two instances in I-08.
"""

import pytest
from sqlalchemy import Connection, Engine, event, text

from app import service
from app.errors import IdempotencyKeyReused, InsufficientFunds
from app.idempotency import IdempotencyKey, fingerprint
from app.schemas import validate_batch
from app.service import BatchStats, prepare_batch, process_batch
from tests.invariants import assert_unchanged, take_snapshot

P = "3f1c9a2e-7b4d-4c1e-9a55-2d8e6f0b7c41"
L = "8b2e4c71-0d3a-4f6e-b1c9-5a7d2e9f4c10"
N = "e5f18b3c-2a9d-4c07-8e6b-1d4a7f9c3b25"

# The sample request from the task (page 4).
SAMPLE = {
    "payer_firm_uuid": P,
    "payments": [
        {"amount": "6250", "payee_firm_uuid": N, "description": "Overflow returns, August 2026"},
        {"amount": "5800.5", "payee_firm_uuid": N, "description": "Amended returns, August 2026"},
        {"amount": "1200.75", "payee_firm_uuid": L, "description": "Bookkeeping cleanup, 3 clients"},
    ],
}
SAMPLE_BALANCES = {1: 3_674_875, 2: 170_075, 3: 1_405_050}
SEED_BALANCES = {1: 5_000_000, 2: 50_000, 3: 200_000}


def one(payer: str, payee: str, amount: str, description: str = "x") -> dict:
    return {"payer_firm_uuid": payer, "payments": [{"amount": amount, "payee_firm_uuid": payee, "description": description}]}


def run(engine: Engine, data: dict, key: str | None = None) -> BatchStats:
    """The service path of POST /bulk_payments; returns the stats it filled in."""
    batch = validate_batch(data)
    idem = IdempotencyKey(key, fingerprint(batch)) if key is not None else None
    stats = BatchStats()
    process_batch(engine, prepare_batch(batch), idempotency=idem, stats=stats)
    return stats


def state(engine: Engine) -> tuple[dict[int, int], int, list[tuple[str, bytes]]]:
    with engine.connect() as conn:
        snap = take_snapshot(conn)
        keys = conn.execute(text("SELECT key, request_hash FROM idempotency_keys ORDER BY key")).all()
    return snap.balances, len(snap.payments), [(k, bytes(h)) for k, h in keys]


@pytest.fixture
def statements(clean_db: Engine):
    """Every SQL statement the service sends."""
    sent: list[str] = []

    def listener(conn, cursor, statement, *args):
        sent.append(statement)

    event.listen(clean_db, "before_cursor_execute", listener)
    yield sent
    event.remove(clean_db, "before_cursor_execute", listener)


@pytest.fixture
def steps(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The fault-hook steps the service passes, in order."""
    seen: list[str] = []
    monkeypatch.setattr(service, "fault_hook", lambda step, conn: seen.append(step))
    return seen


# --- Without a key: as before ------------------------------------------------------


def test_without_key_nothing_touches_idempotency_keys(clean_db: Engine, statements):
    """AT-1 (service level): the old path, not one statement on the new table."""
    stats = run(clean_db, SAMPLE)
    assert stats.attempts == 1 and stats.replayed is False
    assert not [s for s in statements if "idempotency_keys" in s]
    assert state(clean_db) == (SAMPLE_BALANCES, 3, [])


def test_without_key_a_repeat_is_applied_again(clean_db: Engine):
    """AT-2 / TC-163 stays: no key, no deduplication."""
    run(clean_db, SAMPLE)
    run(clean_db, SAMPLE)
    assert state(clean_db) == ({1: 2_349_750, 2: 290_150, 3: 2_610_100}, 6, [])


def test_without_key_no_key_claimed_step(clean_db: Engine, steps):
    run(clean_db, SAMPLE)
    assert "key_claimed" not in steps


# --- With a key ----------------------------------------------------------------------


def test_first_request_with_key_applies_and_stores_the_key(clean_db: Engine):
    """AT-3."""
    stats = run(clean_db, SAMPLE, key="K")
    assert stats.replayed is False
    assert state(clean_db) == (SAMPLE_BALANCES, 3, [("K", fingerprint(validate_batch(SAMPLE)))])


def test_key_is_claimed_before_the_firms_are_locked(clean_db: Engine, statements, steps):
    """§3.2: the key INSERT is the first statement after SET LOCAL, before FOR UPDATE."""
    run(clean_db, SAMPLE, key="K")
    work = [s for s in statements if not s.startswith("SET LOCAL")]
    assert work[0].startswith("INSERT INTO idempotency_keys")
    assert "ON CONFLICT" in work[0]
    assert "FOR UPDATE" in work[1]
    assert steps[0] == "key_claimed"
    assert steps[1:] == ["insert_payments", "debit_payer", "credit_payee_1", "credit_payee_2"]


def test_repeat_with_same_key_is_a_replay(clean_db: Engine, statements, steps):
    """AT-4: the second request writes nothing, locks no firm and reads no balance.

    The only access to firms is the plain lookup of the payer's id inside the two
    key statements (keys are scoped to the payer).
    """
    run(clean_db, SAMPLE, key="K")
    after_first = state(clean_db)
    statements.clear()
    steps.clear()

    stats = run(clean_db, SAMPLE, key="K")
    work = [s for s in statements if not s.startswith("SET LOCAL")]  # before state() adds its own

    assert stats.replayed is True and stats.attempts == 1
    assert len(work) == 2
    assert work[0].startswith("INSERT INTO idempotency_keys")
    assert work[1].startswith("SELECT idempotency_keys.request_hash")
    assert not [s for s in work if "FOR UPDATE" in s or "balance_cents" in s or "payments" in s]
    assert all("SELECT firms.id \nFROM firms \nWHERE firms.uuid" in s for s in work)
    assert steps == []
    assert state(clean_db) == after_first


def test_same_batch_in_other_notation_is_a_replay(clean_db: Engine):
    """AT-5: amounts with trailing zeros, upper-case UUIDs."""
    run(clean_db, SAMPLE, key="K")
    other = {
        "payer_firm_uuid": P.upper(),
        "payments": [
            {"amount": "6250.00", "payee_firm_uuid": N.upper(), "description": "Overflow returns, August 2026"},
            {"amount": "5800.50", "payee_firm_uuid": N, "description": "Amended returns, August 2026"},
            {"amount": "1200.75", "payee_firm_uuid": L.upper(), "description": "Bookkeeping cleanup, 3 clients"},
        ],
    }
    assert run(clean_db, other, key="K").replayed is True
    assert state(clean_db)[:2] == (SAMPLE_BALANCES, 3)


def changed_amount() -> dict:
    data = {**SAMPLE, "payments": [dict(p) for p in SAMPLE["payments"]]}
    data["payments"][0]["amount"] = "6250.01"
    return data


def reordered() -> dict:
    return {**SAMPLE, "payments": list(reversed(SAMPLE["payments"]))}


@pytest.mark.parametrize(
    "other",
    [
        pytest.param(changed_amount(), id="AT-6 changed amount"),
        pytest.param(reordered(), id="AT-6a reordered payments"),
    ],
)
def test_same_key_other_batch_is_a_conflict(clean_db: Engine, other: dict):
    run(clean_db, SAMPLE, key="K")
    before = state(clean_db)
    with pytest.raises(IdempotencyKeyReused):
        run(clean_db, other, key="K")
    assert state(clean_db) == before


def test_conflict_is_409():
    error = IdempotencyKeyReused()
    assert (error.http_status, error.code) == (409, "idempotency_key_reused")


def test_replay_when_the_payer_could_not_pay_again(clean_db: Engine):
    """AT-7: L has 500 dollars; L->N 300 with a key, twice. The replay does not check funds."""
    run(clean_db, one(L, N, "300"), key="K")
    assert run(clean_db, one(L, N, "300"), key="K").replayed is True
    balances, n_payments, keys = state(clean_db)
    assert (balances, n_payments, len(keys)) == ({1: 5_000_000, 2: 20_000, 3: 230_000}, 1, 1)


def test_same_without_key_is_rejected(clean_db: Engine):
    """AT-7a, the control case."""
    run(clean_db, one(L, N, "300"))
    with pytest.raises(InsufficientFunds):
        run(clean_db, one(L, N, "300"))
    assert state(clean_db) == ({1: 5_000_000, 2: 20_000, 3: 230_000}, 1, [])


def test_rejected_request_is_not_remembered(clean_db: Engine):
    """AT-8: 422 rolls the key back; after a top-up the same key goes through."""
    with pytest.raises(InsufficientFunds):
        run(clean_db, one(L, N, "600"), key="K")
    assert state(clean_db) == (SEED_BALANCES, 0, [])

    run(clean_db, one(P, L, "100"))  # top up L, no key
    stats = run(clean_db, one(L, N, "600"), key="K")

    assert stats.replayed is False
    balances, n_payments, keys = state(clean_db)
    assert (balances, n_payments, [k for k, _ in keys]) == ({1: 4_990_000, 2: 0, 3: 260_000}, 2, ["K"])


def test_after_a_rejection_the_key_takes_another_batch(clean_db: Engine):
    """§4.3: the key is bound to a batch only by a successful COMMIT."""
    with pytest.raises(InsufficientFunds):
        run(clean_db, one(L, N, "600"), key="K")
    assert run(clean_db, one(L, N, "100"), key="K").replayed is False
    assert state(clean_db)[1] == 1


class InjectedFailure(Exception):
    pass


def test_failed_write_rolls_the_key_back_and_a_retry_applies(clean_db: Engine, monkeypatch: pytest.MonkeyPatch):
    """AT-9 (service level): a failure after the key was claimed leaves no key and no payments."""
    with clean_db.connect() as conn:
        before = take_snapshot(conn)

    def fail(step: str, conn: Connection) -> None:
        if step == "credit_payee_1":
            raise InjectedFailure()

    monkeypatch.setattr(service, "fault_hook", fail)
    with pytest.raises(InjectedFailure):
        run(clean_db, SAMPLE, key="K")
    with clean_db.connect() as conn:
        assert_unchanged(before, take_snapshot(conn))
    assert state(clean_db)[2] == []

    monkeypatch.undo()
    assert run(clean_db, SAMPLE, key="K").replayed is False
    assert state(clean_db)[:2] == (SAMPLE_BALANCES, 3)


def test_different_keys_are_independent(clean_db: Engine):
    run(clean_db, one(P, L, "1"), key="A")
    run(clean_db, one(P, L, "1"), key="B")
    balances, n_payments, keys = state(clean_db)
    assert n_payments == 2 and [k for k, _ in keys] == ["A", "B"]


def test_keys_are_case_sensitive(clean_db: Engine):
    run(clean_db, one(P, L, "1"), key="k")
    assert run(clean_db, one(P, L, "1"), key="K").replayed is False
    assert state(clean_db)[1] == 2


# --- Keys are scoped to the payer: (payer_firm_id, key) -----------------------------


def test_same_key_for_another_payer_is_a_new_batch(clean_db: Engine):
    """AT-6b: two payers may use the same key; each gets its own batch, neither is a replay."""
    first = run(clean_db, SAMPLE, key="K")
    second = run(clean_db, one(L, N, "1"), key="K")
    assert (first.replayed, second.replayed) == (False, False)
    balances, payments, keys = state(clean_db)
    assert balances == {1: 3_674_875, 2: 170_075 - 100, 3: 1_405_050 + 100}
    assert payments == 4
    assert [k for k, _ in keys] == ["K", "K"]


def test_same_key_other_batch_of_the_same_payer_is_still_a_conflict(clean_db: Engine):
    run(clean_db, SAMPLE, key="K")
    run(clean_db, one(L, N, "1"), key="K")
    before = state(clean_db)
    with pytest.raises(IdempotencyKeyReused):
        run(clean_db, one(P, L, "1"), key="K")  # P's K is bound to SAMPLE
    with pytest.raises(IdempotencyKeyReused):
        run(clean_db, one(L, N, "2"), key="K")  # L's K is bound to its own batch
    assert run(clean_db, one(L, N, "1"), key="K").replayed is True
    assert run(clean_db, SAMPLE, key="K").replayed is True
    assert state(clean_db) == before


def test_key_rows_record_the_payer(clean_db: Engine):
    run(clean_db, SAMPLE, key="K")
    run(clean_db, one(L, N, "1"), key="K")
    with clean_db.connect() as conn:
        rows = conn.execute(text("SELECT payer_firm_id, key FROM idempotency_keys ORDER BY payer_firm_id")).all()
    assert [tuple(r) for r in rows] == [(1, "K"), (2, "K")]


def test_unknown_payer_with_a_key_is_unknown_firm(clean_db: Engine):
    from app.errors import UnknownFirm

    with pytest.raises(UnknownFirm):
        run(clean_db, one("00000000-0000-4000-8000-000000000099", N, "1"), key="K")
    assert state(clean_db)[1:] == (0, [])
