import json
import subprocess
from datetime import UTC, datetime

from tests.compose.conftest import ROOT

P = "3f1c9a2e-7b4d-4c1e-9a55-2d8e6f0b7c41"
L = "8b2e4c71-0d3a-4f6e-b1c9-5a7d2e9f4c10"
N = "e5f18b3c-2a9d-4c07-8e6b-1d4a7f9c3b25"
UUID_BY_ID = {1: P, 2: L, 3: N}


def body(payer: str, *payments: tuple[str, str], description: str = "compose") -> dict:
    return {
        "payer_firm_uuid": payer,
        "payments": [{"payee_firm_uuid": u, "amount": a, "description": description} for u, a in payments],
    }


def now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def requests_per_instance(since: str) -> dict[str, int]:
    """Request log lines of each instance since the given time."""
    counts = {}
    for service in ("app1", "app2"):
        out = subprocess.run(
            ["docker", "compose", "logs", "--no-log-prefix", "--since", since, service],
            cwd=ROOT, check=True, capture_output=True, text=True,
        ).stdout
        lines = [json.loads(s) for s in out.splitlines() if s.startswith("{")]
        counts[service] = sum(1 for line in lines if line.get("path") == "/bulk_payments")
    return counts


def request_lines(since: str) -> dict[str, list[dict]]:
    """POST /bulk_payments log lines of each instance since the given time."""
    lines = {}
    for service in ("app1", "app2"):
        out = subprocess.run(
            ["docker", "compose", "logs", "--no-log-prefix", "--since", since, service],
            cwd=ROOT, check=True, capture_output=True, text=True,
        ).stdout
        parsed = [json.loads(s) for s in out.splitlines() if s.startswith("{")]
        lines[service] = [line for line in parsed if line.get("path") == "/bulk_payments"]
    return lines


def assert_both_instances_served(since: str, total: int) -> dict[str, int]:
    """Every request reached an instance, and each instance got some of them.

    Not an exact split: nginx's round robin is shared by its workers, but an
    instance briefly marked failed, keepalive reuse or a slow worker can shift a
    request or two, so 5/5 or 1/1 is not a property of the service.
    """
    counts = requests_per_instance(since)
    assert sum(counts.values()) == total, counts
    assert min(counts.values()) > 0, counts
    return counts


def balances(db) -> dict[int, int]:
    return dict(db.execute("SELECT id, balance_cents FROM firms ORDER BY id").fetchall())
