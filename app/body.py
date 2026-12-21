"""Content-Type check, body reading with a 1 MiB limit, JSON parsing (architecture §5, stages 1-3).

Stages run in a fixed order and the first failing one decides the response:
415 unsupported_media_type -> 400 invalid_idempotency_key (stage 1a, only with
the header) -> 413 payload_too_large -> 400 invalid_json.
"""

import json
from typing import Any

from fastapi import Request

from app.errors import InvalidJson, PayloadTooLarge, UnsupportedMediaType
from app.idempotency import parse_idempotency_key

MAX_BODY_BYTES = 1_048_576  # 1 MiB, inclusive


def check_content_type(header: str | None) -> None:
    """application/json with no parameters or a single charset=utf-8.

    Case-insensitive (RFC 9110); the value may be a quoted string ("utf-8").
    Unbalanced quotes, a repeated charset or any other parameter -> 415.
    """
    if header is None:
        raise UnsupportedMediaType()
    media_type, *params = header.split(";")
    if media_type.strip().lower() != "application/json":
        raise UnsupportedMediaType()
    params = [p for p in params if p.strip()]  # skip empty segments, e.g. a trailing ";"
    if not params:
        return
    if len(params) > 1:
        raise UnsupportedMediaType()
    name, sep, value = params[0].partition("=")
    if not sep or name.strip().lower() != "charset" or _unquote(value.strip()).lower() != "utf-8":
        raise UnsupportedMediaType()


def _unquote(value: str) -> str:
    """Strip one pair of surrounding double quotes; any other quote makes the value invalid."""
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1]
    return "" if '"' in value else value


async def read_body(request: Request, limit: int = MAX_BODY_BYTES) -> bytes:
    """Read the body chunk by chunk, counting the bytes actually received.

    Content-Length is not trusted: reading stops as soon as more than `limit`
    bytes have arrived, so an oversized body is never held in memory whole.
    """
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise PayloadTooLarge()
        chunks.append(chunk)
    return b"".join(chunks)


def _reject_constant(name: str) -> Any:
    # json.loads accepts NaN, Infinity and -Infinity, which are not JSON.
    raise ValueError(f"invalid JSON constant {name}")


def parse_json(raw: bytes) -> Any:
    try:
        # Decode explicitly: json.loads(bytes) would also guess UTF-16/32.
        return json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
    except (ValueError, RecursionError) as exc:
        # JSONDecodeError and UnicodeDecodeError are ValueErrors. RecursionError:
        # nesting deeper than the parser's limit, which fits in far less than 1 MiB.
        raise InvalidJson() from exc


async def read_json(request: Request) -> Any:
    """FastAPI dependency: stages 1-3 for the request body.

    Stage 1a sits here too, so that an invalid Idempotency-Key is reported
    before the body is read. The key (or None) is left in request.state.
    """
    check_content_type(request.headers.get("content-type"))
    request.state.idempotency_key = parse_idempotency_key(request.headers.getlist("idempotency-key"))
    return parse_json(await read_body(request))
