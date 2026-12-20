"""Optional Idempotency-Key header (BL-1, docs/idempotency.md).

parse_idempotency_key is stage 1a of architecture §5: it runs after the
Content-Type check and before the body is read. fingerprint is stage 6a: it
runs on a batch that has passed every check that needs no database.
"""

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass

from app.errors import InvalidIdempotencyKey
from app.schemas import Batch

MAX_KEY_LENGTH = 255


@dataclass(frozen=True)
class IdempotencyKey:
    """A request's key and the fingerprint of its batch, as process_batch takes them."""

    key: str
    request_hash: bytes  # fingerprint(batch), 32 bytes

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


# Part of the hashed text: changing the rules below means a new version, and then
# old and new fingerprints simply never match.
FINGERPRINT_VERSION = 1


def fingerprint(batch: Batch) -> bytes:
    """SHA-256 (32 bytes) of the canonical form of a validated batch (§2, Q-IDEM-4).

    Compared: the payer, then every payment in request order as
    (payee, cents, description). UUIDs are already lower case and amounts are
    cents, so "300" and "300.00" give the same fingerprint; the order and the
    number of payments matter; descriptions are taken as they are, without
    Unicode normalisation. JSON formatting of the request plays no part.
    The canonical text is JSON, so no description can pass for a field boundary.
    """
    canonical = {
        "v": FINGERPRINT_VERSION,
        "payer": batch.payer_firm_uuid,
        "payments": [[p.payee_firm_uuid, p.amount_cents, p.description] for p in batch.payments],
    }
    # Lone surrogates never get here: validation rejects them (string_unicode).
    text = json.dumps(canonical, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).digest()
