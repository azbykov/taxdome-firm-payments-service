"""Tests against the running system from `make up` (nginx -> app1, app2 -> PostgreSQL).

Skipped unless COMPOSE_TESTS=1 (make test-compose). Each test resets the demo data
of the `payments` database to the PDF state.
"""

import os
import subprocess
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import httpx
import psycopg
import pytest

ROOT = Path(__file__).resolve().parents[2]
BASE_URL = f"http://localhost:{os.environ.get('APP_PORT', '8080')}"
DB_URL = f"postgresql://app:app@localhost:{os.environ.get('DB_HOST_PORT', '55432')}/payments"


def pytest_collection_modifyitems(config, items):
    if os.environ.get("COMPOSE_TESTS") == "1":
        return
    skip = pytest.mark.skip(reason="needs the running system: make up && make test-compose")
    for item in items:
        if Path(str(item.fspath)).is_relative_to(Path(__file__).parent):
            item.add_marker(skip)


def compose(*args: str) -> str:
    return subprocess.run(
        ["docker", "compose", *args], cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def db() -> Iterator[psycopg.Connection]:
    with psycopg.connect(DB_URL, autocommit=True) as conn:
        sql = (ROOT / "scripts/reset.sql").read_text() + (ROOT / "scripts/seed.sql").read_text()
        with conn.transaction():
            conn.execute(sql)
        yield conn


@pytest.fixture
def http(db) -> Iterator[httpx.Client]:
    limits = httpx.Limits(max_connections=200, max_keepalive_connections=0)
    # Longer than nginx's proxy_read_timeout (30 s), so nginx answers first.
    with httpx.Client(base_url=BASE_URL, timeout=60, limits=limits) as client:
        yield client


@pytest.fixture
def restore_app1(http):
    """For tests that kill app1: start it again and wait until nginx routes to it."""
    yield
    compose("up", "-d", "--wait", "app1")
    # nginx keeps a failed server out of rotation for a while (fail_timeout);
    # wait until it sends requests to app1 again, so later tests see both.
    since = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        http.get("/__probe")
        if '"path": "/__probe"' in compose("logs", "--no-log-prefix", "--since", since, "app1"):
            return
        time.sleep(0.2)
    pytest.fail("nginx did not route to app1 again")
