"""Database snapshots and checks for INV-1...INV-4 (docs/test-cases.md)."""

from dataclasses import dataclass

from sqlalchemy import Connection, text


@dataclass(frozen=True)
class Payment:
    id: int
    payer_firm_id: int
    payee_firm_id: int
    amount_cents: int


@dataclass(frozen=True)
class Snapshot:
    balances: dict[int, int]  # firm id -> balance_cents
    payments: tuple[Payment, ...]  # ordered by id


def take_snapshot(conn: Connection) -> Snapshot:
    balances = dict(conn.execute(text("SELECT id, balance_cents FROM firms")).all())
    rows = conn.execute(
        text(
            "SELECT id, payer_firm_id, payee_firm_id, amount_cents "
            "FROM payments ORDER BY id"
        )
    ).all()
    return Snapshot(balances=balances, payments=tuple(Payment(*r) for r in rows))


def assert_total_preserved(before: Snapshot, after: Snapshot) -> None:
    """INV-1: the sum of all balances did not change."""
    assert sum(after.balances.values()) == sum(before.balances.values())


def assert_no_negative_balances(after: Snapshot) -> None:
    """INV-2: no balance is negative."""
    negative = {fid: b for fid, b in after.balances.items() if b < 0}
    assert not negative, f"negative balances: {negative}"


def assert_unchanged(before: Snapshot, after: Snapshot) -> None:
    """INV-3: on rejection, payments and balances are identical to the state before."""
    assert after.balances == before.balances
    assert after.payments == before.payments


def assert_batch_applied(
    before: Snapshot, after: Snapshot, payer_firm_id: int, n_payments: int
) -> None:
    """INV-4: exactly N new payments; their sum equals the payer's debit."""
    old_ids = {p.id for p in before.payments}
    new = [p for p in after.payments if p.id not in old_ids]
    assert len(after.payments) - len(before.payments) == n_payments
    assert len(new) == n_payments
    assert all(p.payer_firm_id == payer_firm_id for p in new)
    debit = before.balances[payer_firm_id] - after.balances[payer_firm_id]
    assert debit == sum(p.amount_cents for p in new)
    assert_total_preserved(before, after)
    assert_no_negative_balances(after)
