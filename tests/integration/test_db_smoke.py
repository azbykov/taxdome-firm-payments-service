from sqlalchemy import Engine, inspect, text


def test_select_one(clean_db: Engine):
    with clean_db.connect() as conn:
        assert conn.execute(text("SELECT 1")).scalar_one() == 1


def test_clean_db_drops_leftovers(clean_db: Engine):
    # A leftover from an earlier test or run must not survive the next clean_db.
    with clean_db.begin() as conn:
        conn.execute(text("CREATE TABLE leftover (id int)"))
    assert "leftover" in inspect(clean_db).get_table_names()


def test_no_leftovers_after_clean(clean_db: Engine):
    assert "leftover" not in inspect(clean_db).get_table_names()
