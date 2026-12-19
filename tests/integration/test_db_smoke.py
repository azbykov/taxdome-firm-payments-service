from sqlalchemy import Engine, text


def test_select_one(clean_db: Engine):
    with clean_db.connect() as conn:
        assert conn.execute(text("SELECT 1")).scalar_one() == 1


def test_runs_in_disposable_database(clean_db: Engine):
    # The suite never touches the maintenance database itself.
    assert clean_db.url.database.startswith("payments_test_")
