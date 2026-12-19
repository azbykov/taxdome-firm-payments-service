"""T05: amount string -> integer cents (FR-7, Q-VAL-2; test-cases sections 1 and 3, TC-180)."""

from pathlib import Path

import pytest

from app.errors import AmountOutOfRange, ValidationFailed
from app.money import INT_MAX, parse_amount


def test_parse_amount_examples():
    assert parse_amount("1200.75") == 120075
    assert parse_amount("5800.5") == 580050
    assert parse_amount("6250") == 625000


VALID = [
    # TC-011
    ("300", 30_000),
    ("5800.5", 580_050),
    ("1200.75", 120_075),
    # TC-044a
    ("0.5", 50),
    ("1.50", 150),
    # TC-006, TC-007, TC-012
    ("0.01", 1),
    ("10", 1_000),
    ("20.5", 2_050),
    ("0.05", 5),
    ("0.1", 10),
    ("0.2", 20),
    ("0.3", 30),
    ("1", 100),
    ("500", 50_000),
    ("100.00", 10_000),
    # TC-049 boundary: exactly INT_MAX cents
    ("21474836.47", 2_147_483_647),
    ("21474836", 2_147_483_600),
]


@pytest.mark.parametrize(("value", "cents"), VALID)
def test_valid_amounts(value, cents):
    assert parse_amount(value) == cents


def test_point_one_plus_point_two_is_exact():
    """TC-012: no float drift."""
    assert parse_amount("0.1") + parse_amount("0.2") + parse_amount("0.3") == 60


INVALID_FORMAT = [
    "0",  # TC-030 not positive
    "0.00",  # TC-031
    "0.0",
    "-5",  # TC-032
    "1.234",  # TC-033 more than 2 decimals
    "1.999",  # TC-034 (no rounding)
    "",  # TC-037
    "abc",  # TC-038
    "1e3",  # TC-039
    "+5",  # TC-040
    " 10",  # TC-041
    "10 ",
    "1,000.00",  # TC-042
    "10,50",
    ".5",  # TC-043
    "5.",
    "007",  # TC-044
    "00",
    "NaN",  # TC-045
    "Infinity",
    "１２",  # TC-047 full-width digits
    "١٢",  # Arabic-Indic digits
    "1٢",  # mixed
    "1.٥",
    "100\n",  # TC-051 (caught only by fullmatch, not re.match + $)
    "100\r\n",
    "\n100",
    "100abc",  # TC-052
    "10.5x",
    "0123456789",  # TC-048b: syntax is checked before length
    "1_000",  # int() would accept underscores
    "1.2.3",
]


@pytest.mark.parametrize("value", INVALID_FORMAT)
def test_invalid_format_is_validation_error(value):
    with pytest.raises(ValidationFailed):
        parse_amount(value)


@pytest.mark.parametrize("value", [1200.75, 100, None])  # TC-035, TC-036, TC-046
def test_non_string_is_validation_error(value):
    with pytest.raises(ValidationFailed):
        parse_amount(value)


OUT_OF_RANGE = [
    "123456789",  # TC-048a: 9 digits, rejected before conversion
    "100000000.00",
    "99999999.99",  # 8 digits, rejected by the exact cents comparison
    "21474836.48",  # TC-049: INT_MAX + 1 cent
    "21474837",
    "1" * 1000,  # TC-048
    "9" * 5000,  # longer than Python's int() digit limit; must not reach int()
]


@pytest.mark.parametrize("value", OUT_OF_RANGE, ids=lambda v: v if len(v) < 20 else f"{len(v)}-digits")
def test_out_of_range(value):
    with pytest.raises(AmountOutOfRange):
        parse_amount(value)


def test_long_integer_part_is_not_converted(monkeypatch):
    """TC-048: a too long integer part is rejected before any int() call."""
    import app.money

    def no_int(*args, **kwargs):
        raise AssertionError("int() must not be called")

    monkeypatch.setattr(app.money, "int", no_int, raising=False)
    with pytest.raises(AmountOutOfRange):
        parse_amount("1" * 1000)


def test_int_max():
    assert INT_MAX == 2**31 - 1


def test_module_has_no_float_and_no_backslash_d():
    source = Path(__file__).resolve().parents[2].joinpath("app", "money.py").read_text()
    assert "float" not in source
    assert "\\d" not in source
