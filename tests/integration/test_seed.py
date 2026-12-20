"""TC-201: migration + seed create the three firms from the PDF (page 4).

`make seed` only adds missing demo data and keeps what is there;
`make reset` wipes the tables first and then seeds.
"""

from pathlib import Path

from sqlalchemy import Engine, text

from tests.conftest import SEED_FILE

RESET_FILE = Path(SEED_FILE).with_name("reset.sql")

PDF_FIRMS = [
    (1, "Pinecrest CPA Group", 5_000_000, "3f1c9a2e-7b4d-4c1e-9a55-2d8e6f0b7c41"),
    (2, "Lopez Bookkeeping", 50_000, "8b2e4c71-0d3a-4f6e-b1c9-5a7d2e9f4c10"),
    (3, "Nair Tax Services", 200_000, "e5f18b3c-2a9d-4c07-8e6b-1d4a7f9c3b25"),
]


def firms(engine: Engine) -> list[tuple]:
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT id, name, balance_cents, uuid FROM firms ORDER BY id"))
        return [tuple(r) for r in rows]


def payments(engine: Engine) -> list[tuple]:
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT payer_firm_id, payee_firm_id, amount_cents, description FROM payments ORDER BY id")
        )
        return [tuple(r) for r in rows]


def run_sql(engine: Engine, *files: Path) -> None:
    with engine.begin() as conn:
        for f in files:
            conn.exec_driver_sql(f.read_text())


def uid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def insert_firm(engine: Engine, uuid: str) -> int:
    with engine.begin() as conn:
        return conn.execute(
            text("INSERT INTO firms (name, balance_cents, uuid) VALUES ('New', 0, :u) RETURNING id"),
            {"u": uuid},
        ).scalar_one()


def test_seed_creates_pdf_firms(clean_db: Engine):
    assert firms(clean_db) == PDF_FIRMS
    assert payments(clean_db) == []


def test_next_firm_gets_id_4(clean_db: Engine):
    assert insert_firm(clean_db, uid(1)) == 4


def test_reseed_keeps_changed_balances_payments_and_added_firms(clean_db: Engine):
    with clean_db.begin() as conn:
        conn.execute(text("UPDATE firms SET balance_cents = 4999900 WHERE id = 1"))
        conn.execute(text("UPDATE firms SET balance_cents = 50100 WHERE id = 2"))
        conn.execute(
            text(
                "INSERT INTO payments (payer_firm_id, payee_firm_id, amount_cents, description) "
                "VALUES (1, 2, 100, 'kept')"
            )
        )
    added_id = insert_firm(clean_db, uid(1))
    before = firms(clean_db)

    run_sql(clean_db, SEED_FILE)

    assert firms(clean_db) == before
    assert firms(clean_db)[:2] == [
        (1, "Pinecrest CPA Group", 4_999_900, "3f1c9a2e-7b4d-4c1e-9a55-2d8e6f0b7c41"),
        (2, "Lopez Bookkeeping", 50_100, "8b2e4c71-0d3a-4f6e-b1c9-5a7d2e9f4c10"),
    ]
    assert (added_id, "New", 0, uid(1)) in firms(clean_db)
    assert payments(clean_db) == [(1, 2, 100, "kept")]


def test_reseed_does_not_move_sequence_back(clean_db: Engine):
    assert insert_firm(clean_db, uid(1)) == 4
    assert insert_firm(clean_db, uid(2)) == 5
    with clean_db.begin() as conn:
        conn.execute(text("DELETE FROM firms WHERE id IN (4, 5)"))

    run_sql(clean_db, SEED_FILE)

    # max(id) is 3 again, but ids 4 and 5 were already handed out.
    assert insert_firm(clean_db, uid(3)) == 6


def test_reseed_adds_missing_demo_firm(clean_db: Engine):
    with clean_db.begin() as conn:
        conn.execute(text("UPDATE firms SET balance_cents = 1 WHERE id = 1"))
        conn.execute(text("DELETE FROM firms WHERE id = 3"))

    run_sql(clean_db, SEED_FILE)

    assert firms(clean_db) == [
        (1, "Pinecrest CPA Group", 1, "3f1c9a2e-7b4d-4c1e-9a55-2d8e6f0b7c41"),
        *PDF_FIRMS[1:],
    ]


def test_reset_restores_pdf_state(clean_db: Engine):
    with clean_db.begin() as conn:
        conn.execute(text("UPDATE firms SET balance_cents = 1 WHERE id = 1"))
        conn.execute(
            text(
                "INSERT INTO payments (payer_firm_id, payee_firm_id, amount_cents, description) "
                "VALUES (1, 2, 100, 'x')"
            )
        )
    insert_firm(clean_db, uid(1))

    run_sql(clean_db, RESET_FILE, SEED_FILE)

    assert firms(clean_db) == PDF_FIRMS
    assert payments(clean_db) == []
    assert insert_firm(clean_db, uid(1)) == 4


def test_reset_forgets_idempotency_keys(clean_db: Engine):
    """After make reset a request with an old key must run again, not be answered as a replay."""
    with clean_db.begin() as conn:
        conn.execute(
            text("INSERT INTO idempotency_keys (payer_firm_id, key, request_hash) VALUES (1, 'k', decode(repeat('00', 32), 'hex'))")
        )

    run_sql(clean_db, RESET_FILE, SEED_FILE)

    with clean_db.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM idempotency_keys")).scalar_one() == 0
