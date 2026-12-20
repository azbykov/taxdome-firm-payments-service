"""I-06: a replay or a conflict ends its transaction without COMMIT (docs/idempotency.md §3.6, TX-1...TX-8).

The service used engine.begin(), which commits on every normal exit. Branch A
(the key is committed already) writes nothing and must end with an explicit
ROLLBACK, so that a broken connection there can never be reported as
commit_outcome_unknown.
"""

import psycopg
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event, text

from tests.invariants import take_snapshot

P = "3f1c9a2e-7b4d-4c1e-9a55-2d8e6f0b7c41"
L = "8b2e4c71-0d3a-4f6e-b1c9-5a7d2e9f4c10"
BODY = {"payer_firm_uuid": P, "payments": [{"amount": "100", "payee_firm_uuid": L, "description": "x"}]}
OTHER = {"payer_firm_uuid": P, "payments": [{"amount": "200", "payee_firm_uuid": L, "description": "x"}]}
KEY = {"Idempotency-Key": "K"}


class Recorder:
    """Transaction ends (ConnectionEvents commit / rollback) and SQL statements of the engine."""

    def __init__(self) -> None:
        self.ends: list[str] = []
        self.statements: list[str] = []

    def clear(self) -> None:
        self.ends.clear()
        self.statements.clear()


@pytest.fixture
def recorder(clean_db: Engine):
    rec = Recorder()

    def on_commit(conn):
        rec.ends.append("commit")

    def on_rollback(conn):
        rec.ends.append("rollback")

    def on_statement(conn, cursor, statement, *args):
        rec.statements.append(statement)

    listeners = [("commit", on_commit), ("rollback", on_rollback), ("before_cursor_execute", on_statement)]
    for name, fn in listeners:
        event.listen(clean_db, name, fn)
    yield rec
    for name, fn in listeners:
        event.remove(clean_db, name, fn)


def state(engine: Engine):
    with engine.connect() as conn:
        snap = take_snapshot(conn)
        keys = conn.execute(text("SELECT count(*) FROM idempotency_keys")).scalar_one()
    return snap, keys


def first_request(client: TestClient, recorder: Recorder) -> None:
    assert client.post("/bulk_payments", json=BODY, headers=KEY).status_code == 201
    recorder.clear()


def test_tx1_replay_rolls_back_and_never_commits(client: TestClient, recorder: Recorder):
    first_request(client, recorder)
    resp = client.post("/bulk_payments", json=BODY, headers=KEY)
    assert resp.status_code == 201 and resp.headers["idempotent-replayed"] == "true"
    assert recorder.ends == ["rollback"]


def test_tx2_conflict_rolls_back_and_never_commits(client: TestClient, recorder: Recorder):
    first_request(client, recorder)
    resp = client.post("/bulk_payments", json=OTHER, headers=KEY)
    assert resp.status_code == 409
    assert recorder.ends == ["rollback"]


def broken_commit(dbapi_connection):
    raise psycopg.OperationalError("server closed the connection unexpectedly")


def test_tx3_replay_does_not_depend_on_commit(
    client: TestClient, clean_db: Engine, recorder: Recorder, monkeypatch: pytest.MonkeyPatch
):
    """Every COMMIT would fail; the replay still answers 201, so it sent none."""
    first_request(client, recorder)
    before = state(clean_db)
    monkeypatch.setattr(clean_db.dialect, "do_commit", broken_commit)
    resp = client.post("/bulk_payments", json=BODY, headers=KEY)
    monkeypatch.undo()
    assert resp.status_code == 201, resp.text
    assert resp.headers["idempotent-replayed"] == "true"
    assert state(clean_db) == before


def test_tx4_conflict_does_not_depend_on_commit(
    client: TestClient, clean_db: Engine, recorder: Recorder, monkeypatch: pytest.MonkeyPatch
):
    first_request(client, recorder)
    monkeypatch.setattr(clean_db.dialect, "do_commit", broken_commit)
    resp = client.post("/bulk_payments", json=OTHER, headers=KEY)
    monkeypatch.undo()
    assert resp.status_code == 409, resp.text
    assert resp.json()["error"]["code"] == "idempotency_key_reused"


def test_tx5_replay_sends_only_the_key_statements(client: TestClient, recorder: Recorder):
    first_request(client, recorder)
    assert client.post("/bulk_payments", json=BODY, headers=KEY).status_code == 201
    work = [s for s in recorder.statements if not s.startswith("SET LOCAL")]
    assert len(work) == 2
    assert work[0].startswith("INSERT INTO idempotency_keys")
    assert work[1].startswith("SELECT idempotency_keys.request_hash")
    assert len([s for s in recorder.statements if s.startswith("SET LOCAL")]) == 2


def test_tx6_first_request_with_key_commits_once(client: TestClient, recorder: Recorder):
    assert client.post("/bulk_payments", json=BODY, headers=KEY).status_code == 201
    assert recorder.ends == ["commit"]


def test_tx7_request_without_key_commits_once_and_skips_the_table(client: TestClient, recorder: Recorder):
    assert client.post("/bulk_payments", json=BODY).status_code == 201
    assert recorder.ends == ["commit"]
    assert not [s for s in recorder.statements if "idempotency_keys" in s]


def test_tx8_failed_rollback_in_a_replay_is_503(
    client: TestClient, clean_db: Engine, recorder: Recorder, monkeypatch: pytest.MonkeyPatch
):
    """The connection breaks on the replay's ROLLBACK: nothing was written, so 503, not 500."""
    first_request(client, recorder)
    before = state(clean_db)

    def broken_rollback(dbapi_connection):
        raise psycopg.OperationalError("server closed the connection unexpectedly")

    monkeypatch.setattr(clean_db.dialect, "do_rollback", broken_rollback)
    resp = client.post("/bulk_payments", json=BODY, headers=KEY)
    monkeypatch.undo()
    assert resp.status_code == 503, resp.text
    assert resp.json()["error"]["code"] == "service_unavailable"
    assert state(clean_db) == before
    # ... and the pool recovers: the next replay works.
    assert client.post("/bulk_payments", json=BODY, headers=KEY).headers["idempotent-replayed"] == "true"
