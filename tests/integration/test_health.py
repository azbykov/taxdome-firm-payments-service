"""T23: GET /health/live and GET /health/ready.

ready opens its own connection (not from the request pool) and runs SELECT 1
within HEALTH_TIMEOUT_MS. It confirms the database is reachable; it says
nothing about free connections in the request pool.
"""

import json
import logging
import socket
import threading
import time
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import URL, Engine, text

from app import health
from app.config import Settings
from app.db import make_engine
from app.main import create_app

TIMEOUT_MS = 500
# Generous margin for a loaded CI machine; the point is "bounded", not "exact".
BOUND_S = TIMEOUT_MS / 1000 + 1.0


def app_for(engine: Engine, timeout_ms: int = TIMEOUT_MS) -> TestClient:
    settings = Settings(health_timeout_ms=timeout_ms)
    return TestClient(create_app(settings=settings, engine=engine), raise_server_exceptions=False)


def engine_at(db_url: URL, host: str, port: int) -> Engine:
    """An engine for the test database, reached through another host and port."""
    url = db_url.set(host=host, port=port)
    return make_engine(Settings(database_url=url.render_as_string(hide_password=False)))


def timed_get(client: TestClient, path: str):
    started = time.monotonic()
    resp = client.get(path)
    return resp, time.monotonic() - started


def free_port() -> int:
    """A local port with nothing listening on it (connection refused)."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class SilentServer:
    """Accepts TCP connections and never answers: a connection that hangs in the handshake."""

    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self.accepted: list[socket.socket] = []
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.accepted.append(conn)  # kept open, never read or written

    def close(self) -> None:
        self.sock.close()
        for conn in self.accepted:
            conn.close()


# ReadyForQuery, transaction status idle: the server is ready for the first query.
READY_FOR_QUERY = b"Z\x00\x00\x00\x05I"


class FreezingProxy:
    """TCP proxy to PostgreSQL that goes silent once the connection is ready.

    Login goes through; from the first ReadyForQuery on, nothing more is passed
    in either direction and the sockets stay open. The query is never answered
    and no error comes back: only a client-side deadline ends the wait.
    """

    def __init__(self, target_host: str, target_port: int) -> None:
        self.target = (target_host, target_port)
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self.frozen = threading.Event()
        self._open: list[socket.socket] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self.sock.accept()
            except OSError:
                return
            server = socket.create_connection(self.target)
            self._open += [client, server]
            threading.Thread(target=self._pipe, args=(client, server, False), daemon=True).start()
            threading.Thread(target=self._pipe, args=(server, client, True), daemon=True).start()

    def _pipe(self, src: socket.socket, dst: socket.socket, from_server: bool) -> None:
        try:
            while not self.frozen.is_set():
                data = src.recv(65536)
                if not data or self.frozen.is_set():
                    return
                dst.sendall(data)
                if from_server and READY_FOR_QUERY in data:
                    self.frozen.set()
        except OSError:
            return

    def close(self) -> None:
        self.sock.close()
        for s in self._open:
            s.close()


@pytest.fixture
def silent_server() -> Iterator[SilentServer]:
    server = SilentServer()
    yield server
    server.close()


@pytest.fixture
def lines(caplog):
    caplog.set_level(logging.INFO, logger="app")

    def read() -> list[str]:
        return [r.getMessage() for r in caplog.records if r.name.startswith("app.")]

    return read


# --- live --------------------------------------------------------------------------


def test_live_is_200_without_touching_the_database(db_url: URL):
    eng = engine_at(db_url, "127.0.0.1", free_port())
    try:
        resp = app_for(eng).get("/health/live")
    finally:
        eng.dispose()
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


# --- ready: database reachable ------------------------------------------------------


def test_ready_is_200_when_the_database_answers(clean_db: Engine):
    resp = app_for(clean_db).get("/health/ready")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "checks": {"database": "ok"}}
    assert resp.headers["cache-control"] == "no-store"


def test_ready_uses_its_own_connection_not_the_request_pool(db_url: URL, clean_db: Engine):
    """The only pooled connection is taken: POST would wait for it, ready does not.

    So ready says the database is reachable, not that the pool has room.
    """
    eng = make_engine(
        Settings(
            database_url=db_url.render_as_string(hide_password=False),
            db_pool_size=1,
            db_max_overflow=0,
            db_pool_timeout_ms=5000,
        )
    )
    try:
        with eng.connect() as held:
            held.execute(text("SELECT 1"))
            resp, elapsed = timed_get(app_for(eng), "/health/ready")
        assert eng.pool.checkedout() == 0
    finally:
        eng.dispose()
    assert resp.status_code == 200
    assert elapsed < 2  # did not wait for the pool's 5 s


def test_ready_leaves_no_connection_behind(clean_db: Engine, db_url: URL):
    client = app_for(clean_db)
    count = text("SELECT count(*) FROM pg_stat_activity WHERE datname = :db AND application_name = 'payments-health'")
    for _ in range(5):
        assert client.get("/health/ready").status_code == 200
    with clean_db.connect() as conn:
        deadline = time.monotonic() + 2
        while conn.execute(count, {"db": db_url.database}).scalar_one() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert conn.execute(count, {"db": db_url.database}).scalar_one() == 0


# --- ready: database not reachable, within the time limit ---------------------------


def assert_unavailable(resp) -> None:
    assert resp.status_code == 503
    assert resp.json() == {"status": "unavailable", "checks": {"database": "unavailable"}}
    assert resp.headers["cache-control"] == "no-store"


def test_ready_is_503_when_the_connection_is_refused(db_url: URL):
    eng = engine_at(db_url, "127.0.0.1", free_port())
    try:
        resp, elapsed = timed_get(app_for(eng), "/health/ready")
    finally:
        eng.dispose()
    assert_unavailable(resp)
    assert elapsed < BOUND_S


def test_ready_is_503_in_time_when_the_connection_hangs(db_url: URL, silent_server: SilentServer):
    """The server accepts TCP and never answers the startup message."""
    eng = engine_at(db_url, "127.0.0.1", silent_server.port)
    try:
        resp, elapsed = timed_get(app_for(eng), "/health/ready")
    finally:
        eng.dispose()
    assert silent_server.accepted  # the connection was really opened
    assert_unavailable(resp)
    assert elapsed < BOUND_S


def test_ready_is_503_in_time_when_the_query_hangs_on_the_server(clean_db: Engine, monkeypatch):
    """The query runs on the server longer than the limit (statement_timeout and the deadline)."""
    monkeypatch.setattr(health, "PROBE_SQL", "SELECT pg_sleep(30)")
    resp, elapsed = timed_get(app_for(clean_db), "/health/ready")
    assert_unavailable(resp)
    assert elapsed < BOUND_S


def test_ready_is_503_in_time_when_the_server_stops_answering(db_url: URL):
    """Login succeeds, then the network goes silent: no reply and no error ever come.

    statement_timeout cannot help here (the server's answer is lost); only the
    client-side deadline ends the wait.
    """
    proxy = FreezingProxy(db_url.host, db_url.port)
    eng = engine_at(db_url, "127.0.0.1", proxy.port)
    try:
        resp, elapsed = timed_get(app_for(eng), "/health/ready")
        assert proxy.frozen.is_set()  # the login went through, the query did not
    finally:
        eng.dispose()
        proxy.close()
    assert_unavailable(resp)
    assert elapsed < BOUND_S


def test_timeout_follows_health_timeout_ms(db_url: URL, silent_server: SilentServer):
    eng = engine_at(db_url, "127.0.0.1", silent_server.port)
    try:
        resp, elapsed = timed_get(app_for(eng, timeout_ms=1500), "/health/ready")
    finally:
        eng.dispose()
    assert_unavailable(resp)
    assert 1.4 < elapsed < 1.5 + 1.0


# --- request log ---------------------------------------------------------------------


def test_successful_health_requests_are_not_logged(clean_db: Engine, lines):
    client = app_for(clean_db)
    assert client.get("/health/live").status_code == 200
    assert client.get("/health/ready").status_code == 200
    assert lines() == []
    # other requests are still logged
    client.get("/nope")
    assert [json.loads(m)["path"] for m in lines()] == ["/nope"]


def test_failed_check_is_logged_without_connection_parameters(db_url: URL, silent_server: SilentServer, lines):
    eng = engine_at(db_url, "127.0.0.1", silent_server.port)
    try:
        assert app_for(eng).get("/health/ready").status_code == 503
    finally:
        eng.dispose()

    logged = lines()
    request_line = [json.loads(m) for m in logged if m.startswith('{"method"')]
    assert [(r["path"], r["status"], r["code"]) for r in request_line] == [
        ("/health/ready", 503, "database_unavailable")
    ]
    check = [json.loads(m) for m in logged if '"health_check_failed"' in m]
    assert check == [{"event": "health_check_failed", "check": "database", "reason": "timeout"}]

    text_all = "\n".join(logged)
    for secret in (
        str(silent_server.port),
        db_url.database,
        db_url.username,
        f":{db_url.password}@",
        "127.0.0.1",
        "postgresql",
    ):
        assert secret not in text_all, secret


def test_refused_connection_logs_the_error_class_only(db_url: URL, lines):
    port = free_port()
    eng = engine_at(db_url, "127.0.0.1", port)
    try:
        assert app_for(eng).get("/health/ready").status_code == 503
    finally:
        eng.dispose()
    check = [json.loads(m) for m in lines() if '"health_check_failed"' in m]
    assert check == [{"event": "health_check_failed", "check": "database", "reason": "OperationalError"}]
    assert str(port) not in "\n".join(lines())


# --- through the normal app ----------------------------------------------------------


def test_health_paths_accept_get_only(clean_db: Engine):
    client = app_for(clean_db)
    assert client.post("/health/ready").status_code == 405
    assert client.post("/health/live").status_code == 405
