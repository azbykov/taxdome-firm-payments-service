"""T08: structure and type validation of a bulk payment request (test-cases section 4)."""

import copy

import pytest

from app.errors import AmountOutOfRange, ValidationFailed
from app.schemas import Batch, Payment, validate_batch

P = "3f1c9a2e-7b4d-4c1e-9a55-2d8e6f0b7c41"
L = "8b2e4c71-0d3a-4f6e-b1c9-5a7d2e9f4c10"
N = "e5f18b3c-2a9d-4c07-8e6b-1d4a7f9c3b25"


def payment(amount="1", payee=L, description="x"):
    return {"amount": amount, "payee_firm_uuid": payee, "description": description}


def request(**overrides):
    data = {"payer_firm_uuid": P, "payments": [payment()]}
    data.update(overrides)
    return data


def details_of(data) -> list[dict]:
    with pytest.raises(ValidationFailed) as exc:
        validate_batch(data)
    assert exc.value.code == "validation_error"
    return exc.value.details


def rejected(data) -> None:
    details_of(data)


def test_pdf_sample_is_valid():
    data = {
        "payer_firm_uuid": P,
        "payments": [
            payment("6250", N, "Overflow returns, August 2026"),
            payment("5800.5", N, "Amended returns, August 2026"),
            payment("1200.75", L, "Bookkeeping cleanup, 3 clients"),
        ],
    }
    assert validate_batch(data) == Batch(
        payer_firm_uuid=P,
        payments=(
            Payment(N, 625_000, "Overflow returns, August 2026"),
            Payment(N, 580_050, "Amended returns, August 2026"),
            Payment(L, 120_075, "Bookkeeping cleanup, 3 clients"),
        ),
    )


# --- root and payments list ----------------------------------------------------


@pytest.mark.parametrize("data", [[], "s", 1, None, True])
def test_root_not_object(data):
    """TC-062."""
    rejected(data)


def test_missing_payer():
    """TC-064."""
    data = request()
    del data["payer_firm_uuid"]
    assert details_of(data) == [{"field": "payer_firm_uuid", "code": "missing"}]


@pytest.mark.parametrize("value", [1, None, ["x"]])
def test_payer_not_string(value):
    """TC-065."""
    rejected(request(payer_firm_uuid=value))


BAD_UUIDS = [
    "abc",
    "123",
    "",
    P.replace("-", ""),  # 32 hex without hyphens
    "{" + P + "}",
    "urn:uuid:" + P,
    P + " ",
    " " + P,
    P + "\n",
    P[:-1] + "g",  # not hex
    P[:-1],  # too short
    P + "0",  # too long
    "3f1c9a2e7-b4d-4c1e-9a55-2d8e6f0b7c41",  # hyphens in wrong places
    P.replace("a", "ａ"),  # full-width letter
]


@pytest.mark.parametrize("value", BAD_UUIDS)
def test_payer_not_canonical_uuid(value):
    """TC-066."""
    assert details_of(request(payer_firm_uuid=value))[0]["field"] == "payer_firm_uuid"


def test_missing_payments():
    """TC-067."""
    data = request()
    del data["payments"]
    rejected(data)


@pytest.mark.parametrize("value", [{}, "x", None, {"0": payment()}])
def test_payments_not_list(value):
    """TC-068."""
    rejected(request(payments=value))


def test_empty_payments():
    """TC-069."""
    assert details_of(request(payments=[]))[0]["field"] == "payments"


@pytest.mark.parametrize("item", [1, None, "x", [payment()]])
def test_payment_not_object(item):
    """TC-070."""
    assert details_of(request(payments=[payment(), item]))[0]["field"] == "payments[1]"


def test_1000_payments_is_valid():
    """TC-080a."""
    assert len(validate_batch(request(payments=[payment("0.01")] * 1000)).payments) == 1000


def test_1001_payments_is_rejected():
    """TC-080."""
    assert details_of(request(payments=[payment("0.01")] * 1001))[0]["field"] == "payments"


# --- payment fields --------------------------------------------------------------


@pytest.mark.parametrize("field", ["amount", "payee_firm_uuid", "description"])
def test_missing_payment_field(field):
    """TC-071, TC-072, TC-074."""
    item = payment()
    del item[field]
    assert details_of(request(payments=[item])) == [{"field": f"payments[0].{field}", "code": "missing"}]


@pytest.mark.parametrize("value", BAD_UUIDS)
def test_payee_not_canonical_uuid(value):
    """TC-073."""
    assert details_of(request(payments=[payment(payee=value)]))[0]["field"] == "payments[0].payee_firm_uuid"


@pytest.mark.parametrize("value", [1200.75, 100, None, True, ["1"]])
def test_amount_not_string(value):
    """TC-035, TC-036, TC-046: amount only as a string."""
    assert details_of(request(payments=[payment(amount=value)])) == [
        {"field": "payments[0].amount", "code": "string_type"}
    ]


@pytest.mark.parametrize("value", [1, None, True, ["x"]])
def test_description_not_string(value):
    """TC-075."""
    assert details_of(request(payments=[payment(description=value)]))[0]["field"] == "payments[0].description"


def test_empty_description_is_valid():
    """TC-076."""
    assert validate_batch(request(payments=[payment(description="")])).payments[0].description == ""


@pytest.mark.parametrize("text", ["a" * 1000, "я" * 1000, "日" * 1000, "😀" * 1000])
def test_description_of_1000_characters_is_valid(text):
    """TC-077a: 1000 characters, including non-ASCII; kept unchanged."""
    assert validate_batch(request(payments=[payment(description=text)])).payments[0].description == text


@pytest.mark.parametrize("text", ["a" * 1001, "я" * 1001])
def test_description_of_1001_characters_is_rejected(text):
    """TC-077."""
    assert details_of(request(payments=[payment(description=text)])) == [
        {"field": "payments[0].description", "code": "string_too_long"}
    ]


@pytest.mark.parametrize("text", ["a\u0000b", "\u0000"])
def test_description_with_nul_is_rejected(text):
    """TC-077b."""
    assert details_of(request(payments=[payment(description=text)]))[0]["field"] == "payments[0].description"


def test_description_is_kept_byte_for_byte():
    text = ' Quotes " and \\ , tabs\t, newlines\n, emoji 😀, Кириллица '
    assert validate_batch(request(payments=[payment(description=text)])).payments[0].description == text


# --- extra fields, normalisation -------------------------------------------------


def test_extra_root_field():
    """TC-078."""
    assert details_of(request(extra=1)) == [{"field": "extra", "code": "extra_forbidden"}]


def test_extra_payment_field():
    """TC-078."""
    item = dict(payment(), currency="USD")
    assert details_of(request(payments=[item])) == [{"field": "payments[0].currency", "code": "extra_forbidden"}]


def test_uuids_are_normalised_to_lower_case():
    """TC-086."""
    batch = validate_batch(request(payer_firm_uuid=P.upper(), payments=[payment(payee=L.upper())]))
    assert batch.payer_firm_uuid == P
    assert batch.payments[0].payee_firm_uuid == L


def test_input_is_not_modified():
    data = request(payer_firm_uuid=P.upper())
    before = copy.deepcopy(data)
    validate_batch(data)
    assert data == before


# --- amount (stage 5) --------------------------------------------------------------


def test_bad_amount_reports_its_path():
    """TC-085."""
    data = request(payments=[payment("1"), payment("1.234")])
    assert details_of(data) == [{"field": "payments[1].amount", "code": "invalid_amount"}]


def test_amount_out_of_range_reports_its_path():
    with pytest.raises(AmountOutOfRange) as exc:
        validate_batch(request(payments=[payment("1"), payment("21474836.48")]))
    assert exc.value.details == [{"field": "payments[1].amount", "code": "amount_out_of_range"}]


def test_bad_amount_after_valid_one_is_rejected():
    """Section 3 variant: the bad amount second, after a valid one."""
    rejected(request(payments=[payment("10"), payment("0")]))


def test_format_error_wins_over_range_error():
    data = request(payments=[payment("123456789"), payment("abc")])
    assert details_of(data) == [{"field": "payments[1].amount", "code": "invalid_amount"}]


def test_structure_errors_come_before_amount_errors():
    """Stage 4 runs first: a bad amount is not reported while the structure is invalid."""
    data = request(payments=[payment("abc"), {"amount": "1", "payee_firm_uuid": L}])
    assert details_of(data) == [{"field": "payments[1].description", "code": "missing"}]


def test_all_structure_errors_are_reported():
    """TC-184: every error, each with its field path."""
    data = {
        "payer_firm_uuid": "abc",
        "payments": [payment(amount=1), {"payee_firm_uuid": L, "description": "x", "x": 1}],
        "extra": True,
    }
    fields = {d["field"] for d in details_of(data)}
    assert fields == {
        "payer_firm_uuid",
        "payments[0].amount",
        "payments[1].amount",
        "payments[1].x",
        "extra",
    }
