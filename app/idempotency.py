"""Optional Idempotency-Key header (BL-1, docs/idempotency.md).

parse_idempotency_key is stage 1a of architecture §5: it runs after the
Content-Type check and before the body is read.
"""

import re
from collections.abc import Sequence

from app.errors import InvalidIdempotencyKey

MAX_KEY_LENGTH = 255

# ASCII only, listed explicitly: no spaces, no comma (repeated headers may be
# folded into "a, b"), no quotes or backslash. fullmatch, so "abc\n" fails too.
_KEY_RE = re.compile(r"[A-Za-z0-9._:~+/=-]{1,%d}" % MAX_KEY_LENGTH)


def parse_idempotency_key(values: Sequence[str]) -> str | None:
    """All values of the Idempotency-Key header -> the key, or None without the header.

    Q-IDEM-3: exactly one header; 1-255 characters from [A-Za-z0-9._:~+/=-];
    case is significant. The Structured Field form from the IETF draft ("abc")
    is accepted and means the same key as abc. Anything else -> 400.
    """
    if not values:
        return None
    if len(values) > 1:
        raise InvalidIdempotencyKey()
    value = values[0]
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1]  # the inner part must still match, so no quotes or escapes
    if not _KEY_RE.fullmatch(value):
        raise InvalidIdempotencyKey()
    return value
