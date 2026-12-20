"""Constraints and column types of the schema created by the Alembic migration."""

import pytest
from sqlalchemy import Connection, Engine, inspect, text
from sqlalchemy.exc import DataError, IntegrityError

from tests.invariants import Payment, take_snapshot


def uid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def insert_firm(conn: Connection, name="X", balance=0, uuid=uid(1), firm_id=None) -> int:
    if firm_id is None:
        sql = "INSERT INTO firms (name, balance_cents, uuid) VALUES (:n, :b, :u) RETURNING id"
        params = {"n": name, "b": balance, "u": uuid}
    else:
        sql = "INSERT INTO firms (id, name, balance_cents, uuid) VALUES (:i, :n, :b, :u) RETURNING id"
        params = {"i": firm_id, "n": name, "b": balance, "u": uuid}
    return conn.execute(text(sql), params).scalar_one()


def insert_payment(conn: Connection, payer: int, payee: int, amount=100, description="d") -> None:
    conn.execute(
        text(
            "INSERT INTO payments (payer_firm_id, payee_firm_id, amount_cents, description) "
            "VALUES (:p, :q, :a, :d)"
        ),
        {"p": payer, "q": payee, "a": amount, "d": description},
    )


@pytest.fixture
def two_firms(clean_db: Engine) -> tuple[int, int]:
    with clean_db.begin() as conn:
        return insert_firm(conn, uuid=uid(1)), insert_firm(conn, uuid=uid(2))


def assert_rejected(engine: Engine, action, constraint: str) -> None:
    with pytest.raises(IntegrityError) as exc, engine.begin() as conn:
        action(conn)
    assert exc.value.orig.diag.constraint_name == constraint


def test_negative_balance_rejected(clean_db: Engine):
    assert_rejected(clean_db, lambda c: insert_firm(c, balance=-1), "firms_balance_cents_check")


def test_zero_balance_allowed(clean_db: Engine):
    with clean_db.begin() as conn:
        insert_firm(conn, balance=0)


def test_duplicate_uuid_rejected(clean_db: Engine):
    with clean_db.begin() as conn:
        insert_firm(conn, uuid=uid(1))
    assert_rejected(clean_db, lambda c: insert_firm(c, uuid=uid(1)), "firms_uuid_key")


@pytest.mark.parametrize(
    "uuid",
    [
        "00000000-0000-4000-8000-00000000000A",  # upper case
        "00000000000040008000000000000001",  # no hyphens
        "{00000000-0000-4000-8000-000000000001}",
    ],
)
def test_non_canonical_uuid_rejected(clean_db: Engine, uuid: str):
    assert_rejected(clean_db, lambda c: insert_firm(c, uuid=uuid), "firms_uuid_check")


@pytest.mark.parametrize("uuid", ["", "u-1", " 00000000-0000-4000-8000-000000000001"])
def test_malformed_uuid_rejected(clean_db: Engine, uuid: str):
    with pytest.raises(DataError, match="invalid input syntax for type uuid"), clean_db.begin() as conn:
        insert_firm(conn, uuid=uuid)


@pytest.mark.parametrize("column", ["name", "balance_cents", "uuid"])
def test_firm_columns_not_null(clean_db: Engine, column: str):
    values = {"name": "'X'", "balance_cents": "0", "uuid": f"'{uid(1)}'"} | {column: "NULL"}
    sql = f"INSERT INTO firms (name, balance_cents, uuid) VALUES ({', '.join(values.values())})"
    with pytest.raises(IntegrityError, match="not-null"), clean_db.begin() as conn:
        conn.execute(text(sql))


@pytest.mark.parametrize("amount", [0, -1])
def test_non_positive_amount_rejected(clean_db: Engine, two_firms, amount: int):
    payer, payee = two_firms
    assert_rejected(
        clean_db, lambda c: insert_payment(c, payer, payee, amount=amount), "payments_amount_cents_check"
    )


@pytest.mark.parametrize(
    ("column", "constraint"),
    [("payer_firm_id", "payments_payer_firm_id_fkey"), ("payee_firm_id", "payments_payee_firm_id_fkey")],
)
def test_unknown_firm_reference_rejected(clean_db: Engine, two_firms, column: str, constraint: str):
    payer, payee = two_firms
    ids = {"payer_firm_id": payer, "payee_firm_id": payee} | {column: 999}
    assert_rejected(
        clean_db, lambda c: insert_payment(c, ids["payer_firm_id"], ids["payee_firm_id"]), constraint
    )


@pytest.mark.parametrize("column", ["payer_firm_id", "payee_firm_id", "amount_cents", "description"])
def test_payment_columns_not_null(clean_db: Engine, two_firms, column: str):
    payer, payee = two_firms
    values = {"payer_firm_id": str(payer), "payee_firm_id": str(payee), "amount_cents": "1", "description": "'d'"}
    values[column] = "NULL"
    sql = f"INSERT INTO payments ({', '.join(values)}) VALUES ({', '.join(values.values())})"
    with pytest.raises(IntegrityError, match="not-null"), clean_db.begin() as conn:
        conn.execute(text(sql))


def test_empty_description_allowed(clean_db: Engine, two_firms):
    payer, payee = two_firms
    with clean_db.begin() as conn:
        insert_payment(conn, payer, payee, description="")


def test_amount_above_int_max_rejected_by_column_type(clean_db: Engine, two_firms):
    payer, payee = two_firms
    with pytest.raises(Exception, match="out of range"), clean_db.begin() as conn:
        insert_payment(conn, payer, payee, amount=2_147_483_648)


def test_explicit_ids_allowed_by_identity(clean_db: Engine):
    # GENERATED BY DEFAULT lets the seed insert the PDF ids 1-3.
    with clean_db.begin() as conn:
        assert insert_firm(conn, uuid=uid(1), firm_id=7) == 7


def test_column_types_match_pdf(clean_db: Engine):
    expected = {
        "firms": {"id": "INTEGER", "name": "TEXT", "balance_cents": "INTEGER", "uuid": "TEXT"},
        "payments": {
            "id": "INTEGER",
            "payer_firm_id": "INTEGER",
            "payee_firm_id": "INTEGER",
            "amount_cents": "INTEGER",
            "description": "TEXT",
        },
    }
    insp = inspect(clean_db)
    for table, columns in expected.items():
        actual = {c["name"]: str(c["type"]) for c in insp.get_columns(table)}
        assert actual == columns, table
        assert all(not c["nullable"] for c in insp.get_columns(table)), table


def test_check_constraint_names(clean_db: Engine):
    insp = inspect(clean_db)
    names = {
        table: sorted(c["name"] for c in insp.get_check_constraints(table))
        for table in ("firms", "payments", "idempotency_keys")
    }
    assert names == {
        "firms": ["firms_balance_cents_check", "firms_uuid_check"],
        "payments": ["payments_amount_cents_check", "payments_payer_payee_check"],
        "idempotency_keys": ["idempotency_keys_key_check", "idempotency_keys_request_hash_check"],
    }


def test_payment_indexes_exist(clean_db: Engine):
    indexes = {i["name"]: i["column_names"] for i in inspect(clean_db).get_indexes("payments")}
    assert indexes == {
        "payments_payer_firm_id_idx": ["payer_firm_id"],
        "payments_payee_firm_id_idx": ["payee_firm_id"],
    }


def test_snapshot_reads_schema(clean_db: Engine, two_firms):
    payer, payee = two_firms
    with clean_db.begin() as conn:
        insert_payment(conn, payer, payee, amount=5)
    with clean_db.connect() as conn:
        snap = take_snapshot(conn)
    # The seed's firms are there too; check only the firms this test created.
    assert {payer: snap.balances[payer], payee: snap.balances[payee]} == {payer: 0, payee: 0}
    assert snap.payments == (Payment(1, payer, payee, 5),)


# --- idempotency_keys (I-03, docs/idempotency.md §3.1) ---------------------------------

HASH = bytes(32)


def insert_key(conn: Connection, key="k", request_hash: bytes | None = HASH, payer: int = 1) -> None:
    conn.execute(
        text("INSERT INTO idempotency_keys (payer_firm_id, key, request_hash) VALUES (:p, :k, :h)"),
        {"p": payer, "k": key, "h": request_hash},
    )


def test_idempotency_keys_column_types(clean_db: Engine):
    columns = {c["name"]: c for c in inspect(clean_db).get_columns("idempotency_keys")}
    assert {name: str(c["type"]) for name, c in columns.items()} == {
        "payer_firm_id": "INTEGER",
        "key": "TEXT",
        "request_hash": "BYTEA",
        "created_at": "TIMESTAMP",
    }
    assert columns["created_at"]["type"].timezone is True
    assert all(not c["nullable"] for c in columns.values())


def test_idempotency_keys_primary_key_and_no_other_indexes(clean_db: Engine):
    insp = inspect(clean_db)
    pk = insp.get_pk_constraint("idempotency_keys")
    assert (pk["name"], pk["constrained_columns"]) == ("idempotency_keys_pkey", ["payer_firm_id", "key"])
    # No foreign key to firms on purpose: its check would lock the payer's row (migration 0003).
    assert insp.get_foreign_keys("idempotency_keys") == []
    assert insp.get_indexes("idempotency_keys") == []  # no created_at index without a cleanup (Q-IDEM-7)


def test_duplicate_key_rejected(clean_db: Engine):
    with clean_db.begin() as conn:
        insert_key(conn, "same")
    assert_rejected(clean_db, lambda c: insert_key(c, "same"), "idempotency_keys_pkey")


def test_same_key_for_two_payers_allowed(clean_db: Engine):
    with clean_db.begin() as conn:
        insert_key(conn, "same", payer=1)
        insert_key(conn, "same", payer=2)


def test_keys_are_case_sensitive(clean_db: Engine):
    with clean_db.begin() as conn:
        insert_key(conn, "Abc")
        insert_key(conn, "abc")


@pytest.mark.parametrize("key", ["a", "x" * 255])
def test_key_length_bounds_allowed(clean_db: Engine, key: str):
    with clean_db.begin() as conn:
        insert_key(conn, key)


@pytest.mark.parametrize("key", ["", "x" * 256])
def test_key_length_out_of_bounds_rejected(clean_db: Engine, key: str):
    assert_rejected(clean_db, lambda c: insert_key(c, key), "idempotency_keys_key_check")


@pytest.mark.parametrize("size", [0, 31, 33])
def test_request_hash_must_be_32_bytes(clean_db: Engine, size: int):
    assert_rejected(
        clean_db, lambda c: insert_key(c, request_hash=bytes(size)), "idempotency_keys_request_hash_check"
    )


@pytest.mark.parametrize("column", ["payer_firm_id", "key", "request_hash"])
def test_idempotency_key_columns_not_null(clean_db: Engine, column: str):
    values = {"payer_firm_id": "1", "key": "'k'", "request_hash": "decode(repeat('00', 32), 'hex')"} | {column: "NULL"}
    sql = f"INSERT INTO idempotency_keys ({', '.join(values)}) VALUES ({', '.join(values.values())})"
    with pytest.raises(IntegrityError, match="not-null"), clean_db.begin() as conn:
        conn.execute(text(sql))


def test_created_at_defaults_to_transaction_time(clean_db: Engine):
    with clean_db.begin() as conn:
        insert_key(conn)
        now, created = conn.execute(
            text("SELECT now(), created_at FROM idempotency_keys WHERE key = 'k'")
        ).one()
    assert created == now


def test_payment_to_self_rejected_by_the_database(clean_db: Engine):
    """The database backs up the self_payment check of the service."""
    assert_rejected(clean_db, lambda c: insert_payment(c, 1, 1, amount=1), "payments_payer_payee_check")
