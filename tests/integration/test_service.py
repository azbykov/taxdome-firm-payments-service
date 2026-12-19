"""T10: process_batch on a real PostgreSQL (test-cases sections 1, 2, 5; TC-124...126, TC-150).

Every test starts from the PDF seed (P = 5 000 000, L = 50 000, N = 200 000 cents)
and checks INV-1...4 after the call.
"""

import pytest
from sqlalchemy import Engine, event, text

from app.errors import AmountOutOfRange, InsufficientFunds, UnknownFirm
from app.money import INT_MAX
from app.schemas import Batch, Payment, validate_batch
from app.service import prepare_batch, process_batch
from tests.invariants import (
    Snapshot,
    assert_batch_applied,
    assert_no_negative_balances,
    assert_total_preserved,
    assert_unchanged,
    take_snapshot,
)

P = "3f1c9a2e-7b4d-4c1e-9a55-2d8e6f0b7c41"
L = "8b2e4c71-0d3a-4f6e-b1c9-5a7d2e9f4c10"
N = "e5f18b3c-2a9d-4c07-8e6b-1d4a7f9c3b25"
UNKNOWN = "00000000-0000-4000-8000-000000000000"
ID = {P: 1, L: 2, N: 3}


def snapshot(engine: Engine) -> Snapshot:
    with engine.connect() as conn:
        return take_snapshot(conn)


def batch(payer: str, *payments: tuple[str, str] | tuple[str, str, str]) -> Batch:
    """batch(P, (N, "6250"), (L, "1200.75", "desc")) via the real request validation."""
    return validate_batch(
        {
            "payer_firm_uuid": payer,
            "payments": [
                {"payee_firm_uuid": p[0], "amount": p[1], "description": p[2] if len(p) > 2 else "d"}
                for p in payments
            ],
        }
    )


def apply_ok(engine: Engine, b: Batch) -> Snapshot:
    before = snapshot(engine)
    process_batch(engine, prepare_batch(b))
    after = snapshot(engine)
    assert_batch_applied(before, after, payer_firm_id=ID[b.payer_firm_uuid], n_payments=len(b.payments))
    return after


def apply_rejected(engine: Engine, b: Batch, error: type[Exception]) -> None:
    before = snapshot(engine)
    with pytest.raises(error):
        process_batch(engine, prepare_batch(b))
    after = snapshot(engine)
    assert_unchanged(before, after)  # INV-3
    assert_total_preserved(before, after)
    assert_no_negative_balances(after)


def set_balance(engine: Engine, firm_id: int, cents: int) -> None:
    with engine.begin() as conn:
        conn.execute(text("UPDATE firms SET balance_cents = :b WHERE id = :i"), {"b": cents, "i": firm_id})


def payment_rows(engine: Engine) -> list[tuple]:
    with engine.connect() as conn:
        return [
            tuple(r)
            for r in conn.execute(
                text("SELECT payer_firm_id, payee_firm_id, amount_cents, description FROM payments ORDER BY id")
            )
        ]


# --- 1. Success ----------------------------------------------------------------


def test_pdf_sample(clean_db: Engine):
    """TC-001."""
    after = apply_ok(
        clean_db,
        batch(
            P,
            (N, "6250", "Overflow returns, August 2026"),
            (N, "5800.5", "Amended returns, August 2026"),
            (L, "1200.75", "Bookkeeping cleanup, 3 clients"),
        ),
    )
    assert after.balances == {1: 3_674_875, 2: 170_075, 3: 1_405_050}
    assert payment_rows(clean_db) == [
        (1, 3, 625_000, "Overflow returns, August 2026"),
        (1, 3, 580_050, "Amended returns, August 2026"),
        (1, 2, 120_075, "Bookkeeping cleanup, 3 clients"),
    ]


def test_format_sample(clean_db: Engine):
    """TC-002."""
    after = apply_ok(clean_db, batch(P, (L, "1200.75"), (N, "300")))
    assert after.balances == {1: 4_849_925, 2: 170_075, 3: 230_000}


def test_single_payment(clean_db: Engine):
    """TC-003."""
    after = apply_ok(clean_db, batch(P, (L, "1")))
    assert after.balances == {1: 4_999_900, 2: 50_100, 3: 200_000}


def test_exact_balance(clean_db: Engine):
    """TC-004."""
    after = apply_ok(clean_db, batch(L, (N, "500")))
    assert after.balances[2] == 0
    assert after.balances[3] == 250_000


def test_exact_balance_several_payments(clean_db: Engine):
    """TC-005."""
    after = apply_ok(clean_db, batch(L, (N, "300"), (P, "200")))
    assert after.balances == {1: 5_020_000, 2: 0, 3: 230_000}


def test_minimum_amount(clean_db: Engine):
    """TC-006."""
    after = apply_ok(clean_db, batch(P, (L, "0.01")))
    assert after.balances == {1: 4_999_999, 2: 50_001, 3: 200_000}


def test_repeated_payee_is_summed(clean_db: Engine):
    """TC-007."""
    after = apply_ok(clean_db, batch(P, (L, "10"), (L, "20.5"), (L, "0.05")))
    assert after.balances[2] == 50_000 + 3_055
    assert [r[2] for r in payment_rows(clean_db)] == [1_000, 2_050, 5]


def test_received_money_can_be_paid_on(clean_db: Engine):
    """TC-008."""
    apply_ok(clean_db, batch(L, (N, "500")))
    after = apply_ok(clean_db, batch(N, (L, "100")))
    assert after.balances[2] == 10_000
    assert after.balances[3] == 240_000


def test_descriptions_and_order_are_kept(clean_db: Engine):
    """TC-009."""
    descriptions = ['Кавычки "двойные" и \'одинарные\'', "日本語 😀", ""]
    apply_ok(clean_db, batch(P, *[(L, "1", d) for d in descriptions]))
    assert [r[3] for r in payment_rows(clean_db)] == descriptions


@pytest.mark.parametrize(("amount", "cents"), [("300", 30_000), ("5800.5", 580_050), ("1200.75", 120_075), ("0.5", 50), ("1.50", 150)])
def test_amount_cents_are_exact(clean_db: Engine, amount: str, cents: int):
    """TC-011."""
    apply_ok(clean_db, batch(P, (L, amount)))
    assert payment_rows(clean_db)[0][2] == cents


def test_no_float_drift(clean_db: Engine):
    """TC-012: 0.1 + 0.2 + 0.3 against a balance of exactly 60 cents."""
    set_balance(clean_db, 2, 60)
    after = apply_ok(clean_db, batch(L, (N, "0.1"), (N, "0.2"), (N, "0.3")))
    assert after.balances[2] == 0


# --- 2. Insufficient funds -------------------------------------------------------


def test_single_payment_over_balance(clean_db: Engine):
    """TC-020."""
    apply_rejected(clean_db, batch(L, (N, "500.01")), InsufficientFunds)


def test_each_payment_fits_but_not_the_sum(clean_db: Engine):
    """TC-021."""
    apply_rejected(clean_db, batch(L, (N, "300"), (P, "200.01")), InsufficientFunds)


def test_one_cent_short_on_a_large_batch(clean_db: Engine):
    """TC-022: 50 payments, total = balance + 1 cent."""
    payments = [(N, "10")] * 49 + [(N, "10.01")]  # 49 * 1000 + 1001 = 50 001 cents
    apply_rejected(clean_db, batch(L, *payments), InsufficientFunds)


def test_zero_balance(clean_db: Engine):
    """TC-023."""
    apply_ok(clean_db, batch(L, (N, "500")))
    apply_rejected(clean_db, batch(L, (N, "0.01")), InsufficientFunds)


def test_rejection_is_repeatable(clean_db: Engine):
    """TC-025."""
    apply_rejected(clean_db, batch(L, (N, "500.01")), InsufficientFunds)
    apply_rejected(clean_db, batch(L, (N, "500.01")), InsufficientFunds)


# --- 5. Firms ------------------------------------------------------------------


def test_unknown_payer(clean_db: Engine):
    """TC-100."""
    apply_rejected(clean_db, batch(UNKNOWN, (L, "1")), UnknownFirm)


def test_unknown_payee(clean_db: Engine):
    """TC-101."""
    apply_rejected(clean_db, batch(P, (UNKNOWN, "1")), UnknownFirm)


def test_unknown_payee_among_valid_ones(clean_db: Engine):
    """TC-102."""
    apply_rejected(clean_db, batch(P, (L, "1"), (UNKNOWN, "1"), (N, "1")), UnknownFirm)


def test_unknown_firm_wins_over_insufficient_funds(clean_db: Engine):
    """TC-103."""
    apply_rejected(clean_db, batch(L, (N, "400"), (UNKNOWN, "400")), UnknownFirm)


def test_uppercase_uuids_find_the_firms(clean_db: Engine):
    """TC-086."""
    apply_ok(clean_db, batch(P.upper(), (L.upper(), "1")))


# --- Recipient overflow (TC-124...126) ---------------------------------------------


def test_payee_balance_overflow(clean_db: Engine):
    """TC-124."""
    set_balance(clean_db, 3, 2_147_000_000)
    apply_rejected(clean_db, batch(P, (N, "10000")), AmountOutOfRange)


def test_payee_balance_reaches_int_max_exactly(clean_db: Engine):
    """TC-125."""
    set_balance(clean_db, 3, 2_147_383_647)
    after = apply_ok(clean_db, batch(P, (N, "1000")))
    assert after.balances[3] == INT_MAX


def test_overflow_at_one_of_several_payees(clean_db: Engine):
    """TC-126: nobody is credited."""
    set_balance(clean_db, 3, INT_MAX - 50)
    apply_rejected(clean_db, batch(P, (L, "100"), (N, "1")), AmountOutOfRange)


def test_overflow_from_summed_credits(clean_db: Engine):
    """Each payment fits on its own; the summed credit to one payee does not."""
    set_balance(clean_db, 3, INT_MAX - 150)
    apply_rejected(clean_db, batch(P, (N, "1"), (N, "0.51")), AmountOutOfRange)


def test_insufficient_funds_wins_over_payee_overflow(clean_db: Engine):
    """Order 7.4 before 7.5."""
    set_balance(clean_db, 3, INT_MAX)
    apply_rejected(clean_db, batch(L, (N, "500.01")), InsufficientFunds)


# --- Lock order (TC-150) ------------------------------------------------------------


def test_one_locking_select_in_id_order(clean_db: Engine):
    """TC-150: a single SELECT ... ORDER BY id FOR UPDATE covers the payer and all payees."""
    statements: list[tuple[str, object]] = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append((statement, parameters))

    event.listen(clean_db, "before_cursor_execute", capture)
    try:
        process_batch(clean_db, prepare_batch(batch(L, (P, "1"), (N, "1"), (P, "2"))))
    finally:
        event.remove(clean_db, "before_cursor_execute", capture)

    locking = [(s, p) for s, p in statements if "FOR UPDATE" in s]
    assert len(locking) == 1
    sql, params = locking[0]
    assert "ORDER BY firms.id" in sql
    assert set(params.values() if isinstance(params, dict) else params) >= {P, L, N}
    # The lock is taken before any write, and no other statement reads firms.
    first_write = next(i for i, (s, _) in enumerate(statements) if s.startswith(("INSERT", "UPDATE")))
    assert statements.index(locking[0]) < first_write
    assert all("FOR UPDATE" in s for s, _ in statements if s.startswith("SELECT"))


def test_timeouts_are_set_for_the_transaction(clean_db: Engine):
    statements: list[str] = []
    listener = lambda conn, cursor, statement, *a: statements.append(statement)  # noqa: E731
    event.listen(clean_db, "before_cursor_execute", listener)
    try:
        process_batch(clean_db, prepare_batch(batch(P, (L, "1"))))
    finally:
        event.remove(clean_db, "before_cursor_execute", listener)
    assert statements[:2] == ["SET LOCAL lock_timeout = '2000ms'", "SET LOCAL statement_timeout = '5000ms'"]
    # SET LOCAL ends with the transaction: the pooled connection keeps the defaults.
    with clean_db.connect() as conn:
        assert conn.execute(text("SHOW lock_timeout")).scalar_one() == "0"
