"""Running requests truly in parallel against the test database."""

import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Connection, Engine, text

from app.errors import DomainError
from app.idempotency import IdempotencyKey, fingerprint
from app.schemas import validate_batch
from app.service import BatchStats, prepare_batch, process_batch

P = "3f1c9a2e-7b4d-4c1e-9a55-2d8e6f0b7c41"
L = "8b2e4c71-0d3a-4f6e-b1c9-5a7d2e9f4c10"
N = "e5f18b3c-2a9d-4c07-8e6b-1d4a7f9c3b25"
UUID_BY_ID = {1: P, 2: L, 3: N}


def body(payer: str, *payments: tuple[str, str]) -> dict:
    return {
        "payer_firm_uuid": payer,
        "payments": [{"payee_firm_uuid": u, "amount": a, "description": "c"} for u, a in payments],
    }


@dataclass(frozen=True)
class Outcome:
    code: str  # "201" or the error code
    attempts: int | None = None  # transaction attempts, when the batch reached process_batch
    replayed: bool = False  # 201 for a key that was already committed (Idempotent-Replayed)


def submit(engine: Engine, data: dict, key: str | None = None, **settings: int) -> Outcome:
    """The service path of POST /bulk_payments, without HTTP.

    `key` is an Idempotency-Key; `settings` go to process_batch (lock_timeout_ms, ...).
    """
    batch = validate_batch(data)
    idempotency = IdempotencyKey(key, fingerprint(batch)) if key is not None else None
    stats = BatchStats()
    try:
        attempts = process_batch(engine, prepare_batch(batch), stats=stats, idempotency=idempotency, **settings)
    except DomainError as exc:
        return Outcome(exc.code)
    return Outcome("201", attempts, stats.replayed)


def run_together(tasks: list[Callable[[], Any]]) -> list[Any]:
    """Run all tasks at once: each waits on a barrier, then they start together."""
    barrier = threading.Barrier(len(tasks))

    def start(task: Callable[[], Any]) -> Any:
        barrier.wait()
        return task()

    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        return list(pool.map(start, tasks))


class InjectedFailure(Exception):
    pass


class HoldAfterKey:
    """fault_hook for races on one Idempotency-Key (docs/idempotency.md §5.1).

    The first transaction that claims a key stops right after its key INSERT
    (step "key_claimed"): the key row is there, uncommitted. `claimed` is set,
    and the transaction waits until the test sets `release`. No sleeps: the test
    decides when the holder goes on. If `release` never comes, the holder raises
    instead of hanging. With `fail_at`, the holder (and only the holder) fails
    at that step after the release, so its transaction rolls back.
    """

    def __init__(self, fail_at: str | None = None, timeout: float = 5.0):
        self.claimed = threading.Event()
        self.release = threading.Event()
        self.fail_at = fail_at
        self.timeout = timeout
        self.backend_pid: int | None = None
        self._holder: int | None = None
        self._lock = threading.Lock()

    def __call__(self, step: str, conn: Connection) -> None:
        if step == "key_claimed":
            with self._lock:
                first = self._holder is None
                if first:
                    self._holder = threading.get_ident()
            if first:
                self.backend_pid = conn.connection.dbapi_connection.info.backend_pid
                self.claimed.set()
                if not self.release.wait(self.timeout):
                    raise TimeoutError("the test never released the key holder")
        if self.fail_at == step and threading.get_ident() == self._holder:
            raise InjectedFailure(step)


# A backend that waits for the holder's transaction inside the key INSERT. The
# query condition matters: waiting for a locked firm row looks the same in
# wait_event (transactionid), only the statement tells them apart.
_KEY_WAITER = text(
    """
    SELECT pid FROM pg_stat_activity
    WHERE datname = current_database()
      AND wait_event_type = 'Lock' AND wait_event = 'transactionid'
      AND :holder = ANY(pg_blocking_pids(pid))
      AND query LIKE 'INSERT INTO idempotency_keys%'
    """
)


def wait_for_key_waiter(engine: Engine, holder_pid: int, timeout: float = 5.0) -> int:
    """Pid of the backend blocked on the holder's uncommitted key; AssertionError after `timeout`.

    Polls in autocommit mode: pg_stat_activity is a snapshot per transaction.
    """
    deadline = time.monotonic() + timeout
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        while time.monotonic() < deadline:
            pid = conn.execute(_KEY_WAITER, {"holder": holder_pid}).scalar()
            if pid is not None:
                return pid
            time.sleep(0.01)  # polling interval, not a race window
    raise AssertionError("no transaction waited for the uncommitted idempotency key")
