"""I-05: Idempotency-Key over HTTP (docs/idempotency.md §1, §5; AT-1...AT-8, AT-17...AT-19, R10, R11)."""

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from app.body import MAX_BODY_BYTES
from tests.invariants import take_snapshot

P = "3f1c9a2e-7b4d-4c1e-9a55-2d8e6f0b7c41"
L = "8b2e4c71-0d3a-4f6e-b1c9-5a7d2e9f4c10"
N = "e5f18b3c-2a9d-4c07-8e6b-1d4a7f9c3b25"

SAMPLE = {
    "payer_firm_uuid": P,
    "payments": [
        {"amount": "6250", "payee_firm_uuid": N, "description": "Overflow returns, August 2026"},
        {"amount": "5800.5", "payee_firm_uuid": N, "description": "Amended returns, August 2026"},
        {"amount": "1200.75", "payee_firm_uuid": L, "description": "Bookkeeping cleanup, 3 clients"},
    ],
}
SEED = {1: 5_000_000, 2: 50_000, 3: 200_000}
AFTER_SAMPLE = {1: 3_674_875, 2: 170_075, 3: 1_405_050}
REPLAYED = "idempotent-replayed"


def one(payer: str, payee: str, amount: str) -> dict:
    return {"payer_firm_uuid": payer, "payments": [{"amount": amount, "payee_firm_uuid": payee, "description": "x"}]}


def post(client: TestClient, body, key: str | None = None, **headers: str):
    if key is not None:
        headers["Idempotency-Key"] = key
    if isinstance(body, (dict, list)):
        return client.post("/bulk_payments", json=body, headers=headers)
    headers.setdefault("Content-Type", "application/json")
    return client.post("/bulk_payments", content=body, headers=headers)


def state(engine: Engine) -> tuple[dict[int, int], int, int]:
    """(balances, rows in payments, rows in idempotency_keys)."""
    with engine.connect() as conn:
        snap = take_snapshot(conn)
        keys = conn.execute(text("SELECT count(*) FROM idempotency_keys")).scalar_one()
    return snap.balances, len(snap.payments), keys


def assert_created(resp, replayed: bool) -> None:
    assert resp.status_code == 201, resp.text
    assert resp.content == b""
    if replayed:
        assert resp.headers[REPLAYED] == "true"
    else:
        assert REPLAYED not in resp.headers


def assert_error(resp, status: int, code: str) -> None:
    assert resp.status_code == status, resp.text
    assert resp.json()["error"]["code"] == code
    assert REPLAYED not in resp.headers
    assert "retry-after" not in resp.headers


# --- Without the header: unchanged ------------------------------------------------------


def test_at1_sample_without_key(client: TestClient, clean_db: Engine):
    assert_created(post(client, SAMPLE), replayed=False)
    assert state(clean_db) == (AFTER_SAMPLE, 3, 0)


def test_at2_sample_twice_without_key_is_applied_twice(client: TestClient, clean_db: Engine):
    """TC-163 stays."""
    assert_created(post(client, SAMPLE), replayed=False)
    assert_created(post(client, SAMPLE), replayed=False)
    assert state(clean_db) == ({1: 2_349_750, 2: 290_150, 3: 2_610_100}, 6, 0)


# --- With a key --------------------------------------------------------------------------


def test_at3_sample_with_key(client: TestClient, clean_db: Engine):
    assert_created(post(client, SAMPLE, key="K"), replayed=False)
    assert state(clean_db) == (AFTER_SAMPLE, 3, 1)


def test_at4_sample_with_key_twice(client: TestClient, clean_db: Engine):
    assert_created(post(client, SAMPLE, key="K"), replayed=False)
    assert_created(post(client, SAMPLE, key="K"), replayed=True)
    assert state(clean_db) == (AFTER_SAMPLE, 3, 1)


def test_at5_same_batch_other_notation(client: TestClient, clean_db: Engine):
    """Trailing zeros, upper-case UUIDs, other JSON whitespace and key order."""
    assert_created(post(client, SAMPLE, key="K"), replayed=False)
    raw = (
        '{ "payments": [\n'
        f'  {{"description": "Overflow returns, August 2026", "payee_firm_uuid": "{N.upper()}", "amount": "6250.00"}},\n'
        f'  {{"description": "Amended returns, August 2026", "payee_firm_uuid": "{N}", "amount": "5800.50"}},\n'
        f'  {{"description": "Bookkeeping cleanup, 3 clients", "payee_firm_uuid": "{L.upper()}", "amount": "1200.75"}}\n'
        f'], "payer_firm_uuid": "{P.upper()}" }}'
    ).encode()
    assert_created(post(client, raw, key="K"), replayed=True)
    assert state(clean_db) == (AFTER_SAMPLE, 3, 1)


def changed_amount() -> dict:
    data = json.loads(json.dumps(SAMPLE))
    data["payments"][0]["amount"] = "6250.01"
    return data


@pytest.mark.parametrize(
    "other",
    [
        pytest.param(changed_amount(), id="AT-6 changed amount"),
        pytest.param({**SAMPLE, "payments": SAMPLE["payments"][::-1]}, id="AT-6a reordered"),
    ],
)
def test_at6_same_key_other_batch_is_409(client: TestClient, clean_db: Engine, other: dict):
    assert_created(post(client, SAMPLE, key="K"), replayed=False)
    assert_error(post(client, other, key="K"), 409, "idempotency_key_reused")
    assert state(clean_db) == (AFTER_SAMPLE, 3, 1)


def test_at7_replay_when_the_payer_could_not_pay_again(client: TestClient, clean_db: Engine):
    assert_created(post(client, one(L, N, "300"), key="K"), replayed=False)
    assert_created(post(client, one(L, N, "300"), key="K"), replayed=True)
    assert state(clean_db) == ({1: 5_000_000, 2: 20_000, 3: 230_000}, 1, 1)


def test_at7a_same_without_key(client: TestClient, clean_db: Engine):
    assert_created(post(client, one(L, N, "300")), replayed=False)
    assert_error(post(client, one(L, N, "300")), 422, "insufficient_funds")
    assert state(clean_db) == ({1: 5_000_000, 2: 20_000, 3: 230_000}, 1, 0)


def test_at8_rejection_is_not_remembered(client: TestClient, clean_db: Engine):
    assert_error(post(client, one(L, N, "600"), key="K"), 422, "insufficient_funds")
    assert state(clean_db) == (SEED, 0, 0)
    assert_created(post(client, one(P, L, "100")), replayed=False)
    assert_created(post(client, one(L, N, "600"), key="K"), replayed=False)
    assert state(clean_db) == ({1: 4_990_000, 2: 0, 3: 260_000}, 2, 1)


def test_quoted_key_is_the_same_key(client: TestClient, clean_db: Engine):
    """AT-19."""
    assert_created(post(client, SAMPLE, key='"K"'), replayed=False)
    assert_created(post(client, SAMPLE, key="K"), replayed=True)
    assert state(clean_db) == (AFTER_SAMPLE, 3, 1)


def test_header_name_is_case_insensitive(client: TestClient, clean_db: Engine):
    assert_created(client.post("/bulk_payments", json=SAMPLE, headers={"idempotency-key": "K"}), replayed=False)
    assert_created(client.post("/bulk_payments", json=SAMPLE, headers={"IDEMPOTENCY-KEY": "K"}), replayed=True)


# --- Invalid keys (AT-17) and the order of checks --------------------------------------


@pytest.mark.parametrize(
    "key",
    [
        pytest.param("", id="empty"),
        pytest.param("x" * 256, id="256 characters"),
        pytest.param("a b", id="space inside"),
        pytest.param("a,b", id="comma"),
        pytest.param('"a', id="unbalanced quote"),
    ],
)
def test_at17_invalid_key_is_400(client: TestClient, clean_db: Engine, key: str):
    assert_error(post(client, SAMPLE, key=key), 400, "invalid_idempotency_key")
    assert state(clean_db) == (SEED, 0, 0)


def test_at17_non_ascii_key_is_400(client: TestClient, clean_db: Engine):
    resp = client.post(
        "/bulk_payments",
        content=json.dumps(SAMPLE).encode(),
        headers=[("Content-Type", "application/json"), ("Idempotency-Key", "ключ".encode())],
    )
    assert_error(resp, 400, "invalid_idempotency_key")


def test_at17_repeated_header_is_400(client: TestClient, clean_db: Engine):
    resp = client.post(
        "/bulk_payments",
        content=json.dumps(SAMPLE).encode(),
        headers=[("Content-Type", "application/json"), ("Idempotency-Key", "K"), ("Idempotency-Key", "K")],
    )
    assert_error(resp, 400, "invalid_idempotency_key")
    assert state(clean_db) == (SEED, 0, 0)


def test_at17a_content_type_is_checked_before_the_key(client: TestClient):
    resp = client.post("/bulk_payments", content=b"{}", headers={"Content-Type": "text/plain", "Idempotency-Key": ""})
    assert_error(resp, 415, "unsupported_media_type")


def test_key_is_checked_before_the_body_is_read(client: TestClient):
    """Stage 1a: an invalid key wins over a body that is too large or not JSON."""
    assert_error(post(client, b"x" * (MAX_BODY_BYTES + 1), key=""), 400, "invalid_idempotency_key")
    assert_error(post(client, b"{", key=""), 400, "invalid_idempotency_key")


def test_valid_key_does_not_change_later_checks(client: TestClient):
    assert_error(post(client, b"x" * (MAX_BODY_BYTES + 1), key="K"), 413, "payload_too_large")
    assert_error(post(client, b"{", key="K"), 400, "invalid_json")


# --- R10, R11 ------------------------------------------------------------------------


def test_r10_charset_parameter_is_not_part_of_the_comparison(client: TestClient, clean_db: Engine):
    raw = json.dumps(SAMPLE).encode()
    assert_created(post(client, raw, key="K", **{"Content-Type": "application/json"}), replayed=False)
    assert_created(post(client, raw, key="K", **{"Content-Type": "Application/JSON; charset=UTF-8"}), replayed=True)
    assert state(clean_db) == (AFTER_SAMPLE, 3, 1)


def test_r11_invalid_body_with_a_known_key_is_422_not_409(client: TestClient, clean_db: Engine):
    """AT-18: validation runs before the key is looked up."""
    assert_created(post(client, SAMPLE, key="K"), replayed=False)
    assert_error(post(client, one(P, N, "-5"), key="K"), 422, "validation_error")
    assert_error(post(client, one(P, P, "1"), key="K"), 422, "self_payment")
    assert state(clean_db) == (AFTER_SAMPLE, 3, 1)


def test_commit_outcome_unknown_message_mentions_the_key():
    from app.errors import CommitOutcomeUnknown

    assert "Idempotency-Key" in CommitOutcomeUnknown().message


def test_at6b_same_key_for_another_payer_is_201(client: TestClient, clean_db: Engine):
    """Keys are scoped to the payer: L may use the key P already used."""
    assert_created(post(client, SAMPLE, key="K"), replayed=False)
    assert_created(post(client, one(L, N, "1"), key="K"), replayed=False)
    assert_created(post(client, one(L, N, "1"), key="K"), replayed=True)
    assert_error(post(client, one(L, N, "2"), key="K"), 409, "idempotency_key_reused")
