"""amount string -> integer cents (FR-7, Q-VAL-2; docs/architecture.md §5.1).

Order of checks:
  1. the whole string matches the grammar, ASCII digits only -> else ValidationFailed;
  2. integer part longer than 8 digits -> AmountOutOfRange, before any conversion;
  3. exact cents above INT_MAX -> AmountOutOfRange;
  4. zero -> ValidationFailed ("Always positive").
Only integer arithmetic is used.
"""

import re

from app.errors import AmountOutOfRange, ValidationFailed

INT_MAX = 2_147_483_647  # PostgreSQL INTEGER
MAX_INTEGER_DIGITS = 8  # 21474836.47 has 8 digits before the point

# [0-9], not the Unicode-aware digit class, which also matches "１２" and "١٢".
# fullmatch, not match + "$": "$" also matches before a trailing newline.
AMOUNT_RE = re.compile(r"(0|[1-9][0-9]*)(?:\.([0-9]{1,2}))?")


def parse_amount(value: str) -> int:
    if not isinstance(value, str):
        raise ValidationFailed("amount must be a string.")
    match = AMOUNT_RE.fullmatch(value)
    if match is None:
        raise ValidationFailed("amount must be a positive decimal with at most 2 decimal places.")
    whole, frac = match.group(1), match.group(2) or ""
    if len(whole) > MAX_INTEGER_DIGITS:
        raise AmountOutOfRange()
    cents = int(whole) * 100 + int(frac.ljust(2, "0"))
    if cents > INT_MAX:
        raise AmountOutOfRange()
    if cents == 0:
        raise ValidationFailed("amount must be positive.")
    return cents
