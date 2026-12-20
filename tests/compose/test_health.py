"""T23: /health/live and /health/ready on the running system, and the compose
healthcheck of app1/app2, which uses /health/ready."""

import json
import subprocess
import time
from collections.abc import Iterator

import httpx
import pytest

from tests.compose.conftest import BASE_URL, compose
from tests.compose.helpers import L, P, body

APPS = ("app1", "app2")


def container(service: str) -> str:
    return compose("ps", "-q", service).strip()


def inspect(service: str) -> dict:
    raw = subprocess.run(
        ["docker", "inspect", container(service)], check=True, capture_output=True, text=True
    ).stdout
    return json.loads(raw)[0]


def health_status(service: str) -> str:
    return inspect(service)["State"]["Health"]["Status"]


def wait_for_health(status: str, timeout: float = 45) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = {s: health_status(s) for s in APPS}
        if set(current.values()) == {status}:
            return
        time.sleep(0.5)
    pytest.fail(f"app1/app2 did not become {status}: {current}")


@pytest.fixture
def client() -> Iterator[httpx.Client]:
    with httpx.Client(base_url=BASE_URL, timeout=30) as c:
        yield c


@pytest.fixture
def restore_db() -> Iterator[None]:
    """For the test that stops PostgreSQL: start it again and wait until both apps are healthy."""
    yield
    compose("start", "db")
    wait_for_health("healthy")


def test_health_endpoints_through_nginx(client: httpx.Client):
    live = client.get("/health/live")
    ready = client.get("/health/ready")
    assert (live.status_code, live.json()) == (200, {"status": "ok"})
    assert (ready.status_code, ready.json()) == (200, {"status": "ok", "checks": {"database": "ok"}})


def test_compose_healthcheck_uses_ready(client: httpx.Client):
    for service in APPS:
        test = " ".join(inspect(service)["Config"]["Healthcheck"]["Test"])
        assert "/health/ready" in test, service
        assert health_status(service) == "healthy", service


def test_successful_checks_are_not_in_the_log():
    """The healthcheck runs every 2 s; none of its successful requests reach the request log."""
    time.sleep(5)  # at least two healthchecks per instance
    for service in APPS:
        out = compose("logs", "--no-log-prefix", "--since", "5s", service)
        assert "/health/" not in out, service


def test_database_outage_turns_both_instances_unhealthy(db, client: httpx.Client, restore_db):
    """db resets the demo data first; its connection breaks with the stop and is not used again."""
    compose("stop", "db")

    wait_for_health("unhealthy")
    ready = client.get("/health/ready")
    assert ready.status_code == 503
    assert ready.json() == {"status": "unavailable", "checks": {"database": "unavailable"}}
    assert client.get("/health/live").status_code == 200  # the processes are alive
    payment = client.post("/bulk_payments", json=body(P, (L, "1")))
    assert payment.status_code == 503  # the application answers, not nginx (502)
    assert payment.json()["error"]["code"] == "service_unavailable"
    # The failed checks are logged, without connection parameters.
    logs = compose("logs", "--no-log-prefix", "--since", "60s", "app1")
    assert '"health_check_failed"' in logs
    assert "app:app@" not in logs and "5432" not in logs

    compose("start", "db")
    wait_for_health("healthy")
    assert client.get("/health/ready").status_code == 200
    assert client.post("/bulk_payments", json=body(P, (L, "1"))).status_code == 201
