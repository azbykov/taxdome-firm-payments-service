"""T07: Content-Type, body size limit and JSON parsing (415 -> 413 -> 400). No database."""

import asyncio
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from starlette.requests import Request

from app.body import MAX_BODY_BYTES, read_body
from app.errors import PayloadTooLarge

client: TestClient


@pytest.fixture(autouse=True)
def _bind_client(client):  # noqa: F811 - the conftest fixture bound to the test database
    """The helpers below use a module-level client; bind it to the seeded test database."""
    globals()["client"] = client

PAYLOAD = {
    "payer_firm_uuid": "3f1c9a2e-7b4d-4c1e-9a55-2d8e6f0b7c41",
    "payments": [
        {"amount": "1", "payee_firm_uuid": "8b2e4c71-0d3a-4f6e-b1c9-5a7d2e9f4c10", "description": "x"}
    ],
}
VALID_BODY = json.dumps(PAYLOAD).encode()
JSON = {"content-type": "application/json"}


def post(content, headers=None):
    return client.post("/bulk_payments", content=content, headers=headers or {})


def assert_error(resp, status: int, code: str) -> None:
    assert resp.status_code == status, resp.text
    assert resp.json()["error"]["code"] == code
    assert "retry-after" not in resp.headers


def assert_accepted(resp) -> None:
    assert resp.status_code == 201, resp.text
    assert resp.content == b""


def json_of_size(size: int) -> bytes:
    """A valid JSON object of exactly `size` bytes."""
    head, tail = b'{"pad":"', b'"}'
    return head + b"a" * (size - len(head) - len(tail)) + tail


# --- 415 ---------------------------------------------------------------------


def test_missing_content_type_is_415():
    """TC-087."""
    assert_error(post(VALID_BODY), 415, "unsupported_media_type")


@pytest.mark.parametrize(
    "content_type",
    [
        "text/plain",  # TC-082
        "application/x-www-form-urlencoded",
        "application/json; charset=iso-8859-1",  # TC-091
        "application/json; charset=utf-16",
        "application/json; charset=utf8",
        "application/json; foo=bar",
        "application/json; charset=utf-8; foo=bar",
        "application/jsonx",
        "application/problem+json",
        "",
    ],
)
def test_unsupported_content_type_is_415(content_type):
    assert_error(post(VALID_BODY, {"content-type": content_type}), 415, "unsupported_media_type")


def test_wrong_content_type_and_broken_json_is_415():
    """TC-089: Content-Type is checked before the body is parsed."""
    assert_error(post(b"{broken", {"content-type": "text/plain"}), 415, "unsupported_media_type")


def test_wrong_content_type_and_oversized_body_is_415():
    assert_error(post(b"a" * (MAX_BODY_BYTES + 1), {"content-type": "text/plain"}), 415, "unsupported_media_type")


@pytest.mark.parametrize(
    "content_type",
    [
        'application/json; charset="utf-8',
        'application/json; charset=utf-8"',
        'application/json; charset="',
        'application/json; charset=u"tf-8',
    ],
)
def test_unbalanced_quotes_in_charset_is_415(content_type):
    assert_error(post(VALID_BODY, {"content-type": content_type}), 415, "unsupported_media_type")


@pytest.mark.parametrize(
    "content_type",
    [
        "application/json; charset=utf-8; charset=utf-8",
        'application/json; charset="utf-8"; Charset=UTF-8',
    ],
)
def test_repeated_charset_is_415(content_type):
    assert_error(post(VALID_BODY, {"content-type": content_type}), 415, "unsupported_media_type")


@pytest.mark.parametrize(
    "content_type",
    [
        "application/json",
        "application/json; charset=utf-8",  # TC-088
        "Application/JSON; Charset=UTF-8",  # TC-092
        "application/json;charset=UTF-8",
        'application/json; charset="utf-8"',
        "  application/json  ",
    ],
)
def test_supported_content_type_is_accepted(content_type):
    assert_accepted(post(VALID_BODY, {"content-type": content_type}))


# --- 413 ---------------------------------------------------------------------


def test_body_one_byte_over_limit_is_413():
    """TC-081: valid JSON of 1 MiB + 1 byte."""
    assert_error(post(json_of_size(MAX_BODY_BYTES + 1), JSON), 413, "payload_too_large")


def test_oversized_broken_json_is_413_not_400():
    """TC-081a: the limit is checked before parsing."""
    assert_error(post(b"{" * (MAX_BODY_BYTES + 1), JSON), 413, "payload_too_large")


def test_chunked_body_without_content_length_is_413():
    """TC-081b: no Content-Length; reading stops at the limit."""

    def chunks():
        for _ in range(40):  # 40 x 64 KiB = 2.5 MiB
            yield b"a" * 65_536

    resp = post(chunks(), JSON)
    assert_error(resp, 413, "payload_too_large")
    assert "content-length" not in resp.request.headers
    assert resp.request.headers.get("transfer-encoding") == "chunked"


def test_body_of_exactly_limit_is_not_413():
    """TC-081c: a valid batch of exactly 1 MiB is accepted (the limit is inclusive)."""
    item = dict(PAYLOAD["payments"][0], description="d" * 900)
    body = json.dumps(dict(PAYLOAD, payments=[item] * 1000)).encode()
    assert len(body) < MAX_BODY_BYTES
    body += b" " * (MAX_BODY_BYTES - len(body))  # trailing whitespace is valid JSON
    assert len(body) == MAX_BODY_BYTES
    assert_accepted(post(body, JSON))


def test_oversized_body_is_not_read_whole():
    """read_body stops pulling chunks once the limit is exceeded."""
    chunk = b"a" * 65_536
    total_chunks = 160  # 10 MiB offered
    delivered = 0

    async def receive():
        nonlocal delivered
        delivered += 1
        return {"type": "http.request", "body": chunk, "more_body": delivered < total_chunks}

    request = Request({"type": "http", "method": "POST", "headers": []}, receive)
    with pytest.raises(PayloadTooLarge):
        asyncio.run(read_body(request))
    # 1 MiB = 16 chunks; the 17th crosses the limit and nothing more is read.
    assert delivered * len(chunk) <= MAX_BODY_BYTES + len(chunk)
    assert delivered < total_chunks


# --- 400 ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        b"",  # TC-063
        b"abc",  # TC-060
        b'{"payer_firm_uuid": "3f1c',  # truncated
        b'{"payments": [] // comment\n}',  # TC-061: comments, like the PDF sample
        b'{"a": 1,}',
        b"{'a': 1}",
        b'{"a": NaN}',  # Python's json accepts these; JSON does not
        b'{"a": Infinity}',
        b'{"a": -Infinity}',
        b"\xff\xfe{}",  # not UTF-8
        '{"a": "é"}'.encode("utf-16"),
        b"\xef\xbb\xbf{}",  # UTF-8 BOM
        # Nested deeper than the parser's recursion limit, well under 1 MiB:
        # json.loads raises RecursionError, not ValueError.
        b"[" * 200_000 + b"]" * 200_000,
        b'{"a":' * 100_000 + b"1" + b"}" * 100_000,
    ],
)
def test_invalid_json_is_400(body):
    """TC-060, TC-061, TC-063, TC-063a, TC-090."""
    assert_error(post(body, JSON), 400, "invalid_json")


def test_utf8_non_ascii_is_accepted(clean_db):
    payload = dict(PAYLOAD, payments=[dict(PAYLOAD["payments"][0], description="Налоги «2026» 日本")])
    resp = post(json.dumps(payload, ensure_ascii=False).encode("utf-8"), JSON)
    assert_accepted(resp)
    assert stored_payments(clean_db)[0][3] == "Налоги «2026» 日本"


@pytest.mark.parametrize("body", [b"[]", b'"s"', b"1", b"null"])
def test_valid_non_object_json_passes_body_stage(body):
    # Valid JSON passes this stage; TC-062 is then rejected by the schema (422), not 400.
    assert_error(post(body, JSON), 422, "validation_error")


def stored_payments(engine) -> list[tuple]:
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT payer_firm_id, payee_firm_id, amount_cents, description FROM payments ORDER BY id")
        )
        return [tuple(r) for r in rows]
