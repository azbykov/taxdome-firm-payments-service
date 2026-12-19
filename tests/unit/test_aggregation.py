"""T09: checks without the database (stage 6): batch total, credits per payee, self payment."""

import pytest

from app.errors import AmountOutOfRange, SelfPayment
from app.money import INT_MAX
from app.schemas import Batch, Payment, validate_batch
from app.service import prepare_batch

P = "3f1c9a2e-7b4d-4c1e-9a55-2d8e6f0b7c41"
L = "8b2e4c71-0d3a-4f6e-b1c9-5a7d2e9f4c10"
N = "e5f18b3c-2a9d-4c07-8e6b-1d4a7f9c3b25"


def batch(*payments: tuple[str, int], payer: str = P) -> Batch:
    return Batch(payer, tuple(Payment(payee, cents, "d") for payee, cents in payments))


def test_batch_total_over_int_max_is_out_of_range():
    """TC-050: two payments of 15 000 000 dollars, each within INTEGER, the sum not."""
    with pytest.raises(AmountOutOfRange):
        prepare_batch(batch((L, 1_500_000_000), (L, 1_500_000_000)))


def test_total_over_int_max_via_validation():
    """TC-050 from the request JSON: amount_out_of_range, not insufficient_funds."""
    data = {
        "payer_firm_uuid": P,
        "payments": [{"amount": "15000000", "payee_firm_uuid": L, "description": ""}] * 2,
    }
    with pytest.raises(AmountOutOfRange):
        prepare_batch(validate_batch(data))


def test_total_exactly_int_max_is_allowed():
    """TC-181: the boundary is inclusive."""
    prepared = prepare_batch(batch((L, INT_MAX - 1), (N, 1)))
    assert prepared.total_cents == INT_MAX


def test_total_one_cent_over_int_max():
    """TC-181."""
    with pytest.raises(AmountOutOfRange):
        prepare_batch(batch((L, INT_MAX), (N, 1)))


def test_total_of_1000_max_amounts_is_exact():
    """TC-181: Python ints do not wrap at int32/int64; the sum is compared exactly."""
    with pytest.raises(AmountOutOfRange):
        prepare_batch(batch(*[(L, INT_MAX)] * 1000))


def test_credits_are_summed_per_payee():
    """TC-182 (TC-007): three payments to one payee give one credit of 3 055 cents."""
    prepared = prepare_batch(batch((L, 1_000), (L, 2_050), (L, 5)))
    assert prepared.credits == {L: 3_055}
    assert prepared.total_cents == 3_055
    assert len(prepared.batch.payments) == 3  # still three separate payments


def test_pdf_sample():
    """TC-001: Nair twice, Lopez once."""
    prepared = prepare_batch(batch((N, 625_000), (N, 580_050), (L, 120_075)))
    assert prepared.total_cents == 1_325_125
    assert prepared.credits == {N: 1_205_050, L: 120_075}
    assert prepared.firm_uuids == {P, L, N}


def test_self_payment_is_rejected():
    """TC-104."""
    with pytest.raises(SelfPayment):
        prepare_batch(batch((P, 100)))


def test_self_payment_with_different_case_is_rejected():
    """TC-104: uuids are compared after normalisation to lower case."""
    data = {
        "payer_firm_uuid": P.upper(),
        "payments": [{"amount": "1", "payee_firm_uuid": P, "description": ""}],
    }
    with pytest.raises(SelfPayment):
        prepare_batch(validate_batch(data))


def test_self_payment_among_valid_payments_is_rejected():
    """TC-105."""
    with pytest.raises(SelfPayment):
        prepare_batch(batch((L, 100), (N, 200), (P, 300)))


def test_total_is_checked_before_self_payment():
    """Stage 6 order (Spec §3): batch total first, then self payment."""
    with pytest.raises(AmountOutOfRange):
        prepare_batch(batch((P, INT_MAX), (L, 1)))


def test_deterministic():
    b = batch((N, 2), (L, 1), (N, 3))
    first, second = prepare_batch(b), prepare_batch(b)
    assert first == second
    assert list(first.credits) == [N, L]  # first-appearance order
