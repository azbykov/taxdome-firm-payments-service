"""I-02: the request fingerprint for Idempotency-Key (docs/idempotency.md §2.2, Q-IDEM-4).

One test per rule R1-R9. The fingerprint is taken from the validated batch, so
each test goes through the same stages as a request: JSON bytes -> parse_json
-> validate_batch -> fingerprint. R10 (Content-Type) and R11 (an invalid body
with a known key gets 422, not 409) are HTTP-level rules, tested in I-05.
"""

import hashlib
import json

from app.body import parse_json
from app.idempotency import FINGERPRINT_VERSION, fingerprint
from app.schemas import validate_batch

P = "3f1c9a2e-7b4d-4c1e-9a55-2d8e6f0b7c41"
L = "8b2e4c71-0d3a-4f6e-b1c9-5a7d2e9f4c10"
N = "e5f18b3c-2a9d-4c07-8e6b-1d4a7f9c3b25"


def body(payer: str = P, *payments: tuple[str, str, str]) -> dict:
    """payments: (payee, amount, description)."""
    if not payments:
        payments = ((N, "300", "a"),)
    return {
        "payer_firm_uuid": payer,
        "payments": [{"amount": a, "payee_firm_uuid": u, "description": d} for u, a, d in payments],
    }


def fp(data: dict | bytes) -> bytes:
    raw = data if isinstance(data, bytes) else json.dumps(data).encode()
    return fingerprint(validate_batch(parse_json(raw)))


def test_fingerprint_is_sha256_of_the_canonical_form():
    data = body(P, (N, "6250", "Overflow returns"), (L, "1200.75", "Cleanup"))
    canonical = {
        "v": FINGERPRINT_VERSION,
        "payer": P,
        "payments": [[N, 625_000, "Overflow returns"], [L, 120_075, "Cleanup"]],
    }
    expected = hashlib.sha256(
        json.dumps(canonical, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).digest()
    assert fp(data) == expected
    assert len(fp(data)) == 32
    assert FINGERPRINT_VERSION == 1


def test_same_request_same_fingerprint():
    assert fp(body()) == fp(body())


# R1: amounts are compared in cents.
def test_r1_equal_amounts_in_different_notation_are_equal():
    a = fp(body(P, (N, "300", "a")))
    assert fp(body(P, (N, "300.0", "a"))) == a
    assert fp(body(P, (N, "300.00", "a"))) == a
    assert fp(body(P, (N, "5800.5", "a"))) == fp(body(P, (N, "5800.50", "a")))


# R2
def test_r2_different_amounts_differ():
    assert fp(body(P, (N, "300", "a"))) != fp(body(P, (N, "300.01", "a")))


# R3: UUIDs are compared after lower-casing.
def test_r3_uuid_case_does_not_matter():
    lower = fp(body(P, (N, "300", "a")))
    assert fp(body(P.upper(), (N.upper(), "300", "a"))) == lower
    assert fp(body(P.upper(), (N, "300", "a"))) == lower


# R4: the order of payments matters (Q-IDEM-4).
def test_r4_order_of_payments_matters():
    ab = fp(body(P, (N, "100", "a"), (L, "200", "b")))
    ba = fp(body(P, (L, "200", "b"), (N, "100", "a")))
    assert ab != ba


# R5: description is compared exactly.
def test_r5_trailing_space_in_description_matters():
    assert fp(body(P, (N, "300", "x"))) != fp(body(P, (N, "300", "x ")))


def test_r5_description_case_matters():
    assert fp(body(P, (N, "300", "x"))) != fp(body(P, (N, "300", "X")))


def test_r5_unicode_is_not_normalised():
    composed = "caf\u00e9"  # é as one code point
    decomposed = "cafe\u0301"  # e + combining acute accent
    assert fp(body(P, (N, "300", composed))) != fp(body(P, (N, "300", decomposed)))


def test_r5_empty_description_differs_from_a_space():
    assert fp(body(P, (N, "300", ""))) != fp(body(P, (N, "300", " ")))


# R6: the payer is part of the fingerprint.
def test_r6_payer_matters():
    assert fp(body(P, (N, "300", "a"))) != fp(body(L, (N, "300", "a")))


# R7: the number of payments matters.
def test_r7_repeated_payment_differs_from_a_single_one():
    assert fp(body(P, (N, "300", "a"))) != fp(body(P, (N, "300", "a"), (N, "300", "a")))


# R8: repeated payees are not merged, although the balances would be the same.
def test_r8_split_payment_differs_from_the_sum():
    split = fp(body(P, (N, "100", "a"), (N, "200", "a")))
    whole = fp(body(P, (N, "300", "a")))
    assert split != whole


# R9: JSON formatting does not matter.
def test_r9_whitespace_and_key_order_do_not_matter():
    compact = (
        b'{"payer_firm_uuid":"%s","payments":[{"amount":"300","payee_firm_uuid":"%s","description":"a"}]}'
        % (P.encode(), N.encode())
    )
    spread = (
        b'{\n  "payments" : [ { "description" : "a",\n "payee_firm_uuid" : "%s", "amount" : "300" } ],\n'
        b'  "payer_firm_uuid" : "%s"\n}\n' % (N.encode(), P.encode())
    )
    assert fp(compact) == fp(spread)


def test_r9_unicode_escapes_do_not_matter():
    literal = json.dumps(body(P, (N, "300", "café ключ")), ensure_ascii=False).encode("utf-8")
    escaped = json.dumps(body(P, (N, "300", "café ключ")), ensure_ascii=True).encode("ascii")
    assert literal != escaped
    assert fp(literal) == fp(escaped)


def test_separator_characters_in_descriptions_cannot_collide():
    """The canonical form is JSON, so a description cannot imitate a field boundary."""
    one = fp(body(P, (N, "300", 'a","b')))
    two = fp(body(P, (N, "300", "a"), (N, "300", "b")))
    assert one != two
