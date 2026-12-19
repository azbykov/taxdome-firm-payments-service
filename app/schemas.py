"""Pydantic request schema and batch validation (architecture §5, stages 4-5).

Stage 4 (structure and types) runs first and reports every error with its field
path (422 validation_error). Only a structurally valid batch reaches stage 5,
where each amount goes through parse_amount.
"""

import re
from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError

from app.errors import AmountOutOfRange, ValidationFailed, validation_details
from app.money import parse_amount

MAX_PAYMENTS = 1000
MAX_DESCRIPTION_LENGTH = 1000

# Canonical 8-4-4-4-12 form only, ASCII hex, any case: no braces, no urn:, no bare 32 hex.
_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def _canonical_uuid(value: str) -> str:
    if not _UUID_RE.fullmatch(value):
        raise ValueError("must be a UUID in the form xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx")
    return value.lower()


def _no_nul(value: str) -> str:
    if "\x00" in value:
        raise ValueError("must not contain NUL characters")
    return value


FirmUuid = Annotated[str, AfterValidator(_canonical_uuid)]
Description = Annotated[str, Field(max_length=MAX_DESCRIPTION_LENGTH), AfterValidator(_no_nul)]


class PaymentIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    amount: str  # a string only: JSON numbers are rejected (Q-VAL-3)
    payee_firm_uuid: FirmUuid
    description: Description  # required, may be empty


class BulkPaymentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    payer_firm_uuid: FirmUuid
    payments: list[PaymentIn] = Field(min_length=1, max_length=MAX_PAYMENTS)


@dataclass(frozen=True)
class Payment:
    payee_firm_uuid: str  # lower case
    amount_cents: int
    description: str


@dataclass(frozen=True)
class Batch:
    payer_firm_uuid: str  # lower case
    payments: tuple[Payment, ...]


def validate_batch(data: Any) -> Batch:
    """Parsed JSON -> Batch, or ValidationFailed / AmountOutOfRange with field paths."""
    try:
        request = BulkPaymentRequest.model_validate(data)
    except ValidationError as exc:
        raise ValidationFailed(details=validation_details(exc.errors())) from exc

    # Stage 5. Format errors win over range errors so that a malformed amount is
    # always reported as validation_error, wherever it is in the batch.
    cents: list[int | None] = []
    format_errors, range_errors = [], []
    for i, item in enumerate(request.payments):
        field = f"payments[{i}].amount"
        try:
            cents.append(parse_amount(item.amount))
        except AmountOutOfRange:
            cents.append(None)
            range_errors.append({"field": field, "code": "amount_out_of_range"})
        except ValidationFailed:
            cents.append(None)
            format_errors.append({"field": field, "code": "invalid_amount"})
    if format_errors:
        raise ValidationFailed(details=format_errors)
    if range_errors:
        raise AmountOutOfRange(details=range_errors)

    return Batch(
        payer_firm_uuid=request.payer_firm_uuid,
        payments=tuple(
            Payment(item.payee_firm_uuid, amount, item.description)
            for item, amount in zip(request.payments, cents, strict=True)
        ),
    )
