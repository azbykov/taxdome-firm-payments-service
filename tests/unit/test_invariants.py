import pytest

from tests.invariants import (
    Payment,
    Snapshot,
    assert_batch_applied,
    assert_no_negative_balances,
    assert_total_preserved,
    assert_unchanged,
)

BEFORE = Snapshot(balances={1: 5_000_000, 2: 50_000, 3: 200_000}, payments=())
APPLIED = Snapshot(
    balances={1: 4_970_000, 2: 60_000, 3: 220_000},
    payments=(Payment(1, 1, 2, 10_000), Payment(2, 1, 3, 20_000)),
)


def test_applied_batch_passes():
    assert_batch_applied(BEFORE, APPLIED, payer_firm_id=1, n_payments=2)


def test_wrong_payment_count_fails():
    with pytest.raises(AssertionError):
        assert_batch_applied(BEFORE, APPLIED, payer_firm_id=1, n_payments=3)


def test_debit_not_matching_payments_fails():
    lost_credit = Snapshot(balances={1: 4_970_000, 2: 60_000, 3: 200_000}, payments=APPLIED.payments)
    with pytest.raises(AssertionError):
        assert_batch_applied(BEFORE, lost_credit, payer_firm_id=1, n_payments=2)


def test_total_changed_fails():
    with pytest.raises(AssertionError):
        assert_total_preserved(BEFORE, Snapshot(balances={1: 5_000_000, 2: 50_000, 3: 200_001}, payments=()))


def test_negative_balance_fails():
    with pytest.raises(AssertionError):
        assert_no_negative_balances(Snapshot(balances={1: -1}, payments=()))


def test_unchanged():
    assert_unchanged(BEFORE, BEFORE)
    with pytest.raises(AssertionError):
        assert_unchanged(BEFORE, APPLIED)
