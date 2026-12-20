import pytest
from sqlalchemy import Connection, Engine, text

from app import service
from tests.concurrency.helpers import L, N, body, run_together, submit
from tests.invariants import take_snapshot


@pytest.fixture
def widen_race_window(monkeypatch: pytest.MonkeyPatch):
    """Pause 50 ms between the balance check and the writes.

    With FOR UPDATE the second transaction is still waiting for the row lock, so
    nothing changes. Without it, both would pass the check on the same balance.
    """
    import time

    def pause(step: str, conn: Connection) -> None:
        if step == "insert_payments":
            time.sleep(0.05)

    monkeypatch.setattr(service, "fault_hook", pause)


@pytest.mark.parametrize("round_", range(10))
def test_two_debits_only_one_fits(clean_db: Engine, second_engine: Engine, widen_race_window, round_):
    """TC-140: two parallel L->N "300" requests on two instances; L has 50 000 cents."""
    data = body(L, (N, "300"))
    outcomes = run_together([lambda: submit(clean_db, data), lambda: submit(second_engine, data)])

    assert sorted(o.code for o in outcomes) == ["201", "insufficient_funds"]
    assert [o.attempts for o in outcomes if o.code == "201"] == [1]
    with clean_db.connect() as conn:
        snap = take_snapshot(conn)
        assert snap.balances[2] == 20_000
        assert snap.balances[3] == 230_000
        assert len(snap.payments) == 1
