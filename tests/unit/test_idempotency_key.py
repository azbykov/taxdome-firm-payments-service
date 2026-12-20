"""I-01: parsing the optional Idempotency-Key header (docs/idempotency.md §1.2, Q-IDEM-3)."""

import pytest

from app.errors import InvalidIdempotencyKey
from app.idempotency import MAX_KEY_LENGTH, parse_idempotency_key


def test_no_header_means_no_key():
    assert parse_idempotency_key([]) is None


VALID = [
    "a",  # shortest
    "8e03978e-40d5-43e8-bc93-6894a57f9324",  # UUID v4
    "01JFX6Q3ZK8V2M4N5P6R7S8T9V",  # ULID
    "dGVzdC1rZXk=",  # base64
    "abc+/=",  # base64 alphabet
    "order:2026-12-20.batch_7~retry",  # every punctuation character allowed
    "x" * MAX_KEY_LENGTH,  # longest
]


@pytest.mark.parametrize("key", VALID)
def test_valid_key_is_returned_unchanged(key):
    assert parse_idempotency_key([key]) == key


def test_case_is_significant():
    assert parse_idempotency_key(["Abc"]) == "Abc"
    assert parse_idempotency_key(["Abc"]) != parse_idempotency_key(["abc"])


@pytest.mark.parametrize("key", ["abc", "8e03978e-40d5-43e8-bc93-6894a57f9324", "x" * MAX_KEY_LENGTH])
def test_structured_field_string_is_unwrapped(key):
    """draft-ietf-httpapi-idempotency-key-header: the value is an sf-string, "abc" == abc."""
    assert parse_idempotency_key([f'"{key}"']) == key


INVALID = [
    pytest.param("", id="empty"),
    pytest.param("x" * (MAX_KEY_LENGTH + 1), id="256 characters"),
    pytest.param("a b", id="space inside"),
    pytest.param("a\tb", id="tab inside"),
    pytest.param(" abc", id="leading space"),
    pytest.param("abc ", id="trailing space"),
    pytest.param("a,b", id="comma (folded repeated headers)"),
    pytest.param("a;b", id="semicolon"),
    pytest.param("ключ", id="cyrillic"),
    pytest.param("caf\u00e9", id="latin-1 letter"),
    pytest.param("\uff11\uff12", id="fullwidth digits"),
    pytest.param("a\x00b", id="NUL"),
    pytest.param("abc\n", id="trailing newline"),
    pytest.param("a*b", id="asterisk"),
    pytest.param("a@b", id="at sign"),
    pytest.param("a\\b", id="backslash"),
    pytest.param("a'b", id="single quote"),
    pytest.param('""', id="empty quoted"),
    pytest.param('"', id="lone quote"),
    pytest.param('"abc', id="opening quote only"),
    pytest.param('abc"', id="closing quote only"),
    pytest.param('"a"b"', id="quote inside quotes"),
    pytest.param('"a\\"b"', id="escaped quote inside quotes"),
    pytest.param('"a b"', id="space inside quotes"),
    pytest.param('""abc""', id="double quoting"),
    pytest.param('"' + "x" * (MAX_KEY_LENGTH + 1) + '"', id="quoted 256 characters"),
]


@pytest.mark.parametrize("value", INVALID)
def test_invalid_key_is_rejected(value):
    with pytest.raises(InvalidIdempotencyKey):
        parse_idempotency_key([value])


def test_repeated_header_is_rejected():
    with pytest.raises(InvalidIdempotencyKey):
        parse_idempotency_key(["abc", "abc"])


def test_repeated_header_with_different_values_is_rejected():
    with pytest.raises(InvalidIdempotencyKey):
        parse_idempotency_key(["abc", "def"])


def test_error_is_400_invalid_idempotency_key():
    error = InvalidIdempotencyKey()
    assert error.http_status == 400
    assert error.code == "invalid_idempotency_key"
    assert "Idempotency-Key" in error.message
