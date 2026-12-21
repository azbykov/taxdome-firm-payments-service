"""Running requests truly in parallel against the test database."""

import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from dataclasses import dataclass, field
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
    # The exception class behind an error code, e.g. LockTimeout or PoolExhausted for a
    # 503. Not part of equality: tests compare codes; this only explains a failure.
    error: str | None = field(default=None, compare=False)


# For tests of correctness under contention (no lost update, no deadlock, lock
# order): dozens of transactions queue on the same rows, and on a loaded machine the
# queue can take longer than the production lock_timeout of 2 s, which then answers
# 503 LockTimeout (seen under CPU load). These tests are not about the timeout, so
# they wait longer; statement_timeout must stay above lock_timeout, since it also
# counts the wait. The 2 s lock_timeout itself is tested by TC-148.
CONTENTION_TIMEOUTS = {"lock_timeout_ms": 10_000, "statement_timeout_ms": 15_000}


def summary(outcomes: list[Outcome]) -> Counter:
    """Outcomes counted by code and, for errors, the exception class: the message of a failed assertion."""
    return Counter(o.code if o.error is None else f"{o.code} ({o.error})" for o in outcomes)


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
        return Outcome(exc.code, error=type(exc).__name__)
    return Outcome("201", attempts, stats.replayed)


def run_together(tasks: list[Callable[[], Any]]) -> list[Any]:
    """Run all tasks at once: each waits on a barrier, then they start together."""
    barrier = threading.Barrier(len(tasks))

    def start(task: Callable[[], Any]) -> Any:
        barrier.wait()
        return task()

    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        return list(pool.map(start, tasks))


def pool_capacity(engine: Engine) -> int:
    """Connections the engine's QueuePool can hand out at once: pool_size + max_overflow."""
    return engine.pool.size() + engine.pool._max_overflow  # no public getter for max_overflow


def run_within_pools(tasks: list[tuple[Engine, Callable[[], Any]]]) -> list[Any]:
    """Run tasks in parallel, but never more at once per engine than its pool can serve.

    A request beyond the pool's capacity waits up to DB_POOL_TIMEOUT_MS and then
    gets 503 PoolExhausted; on a slow or loaded machine that wait can run out, and a
    load test would fail for a reason it does not test. Pool exhaustion has its own
    test. Results come back in the order of `tasks`.
    """
    limits = {id(e): threading.BoundedSemaphore(pool_capacity(e)) for e, _ in tasks}
    workers = sum(pool_capacity(e) for e in {id(e): e for e, _ in tasks}.values())

    def start(item: tuple[Engine, Callable[[], Any]]) -> Any:
        engine, task = item
        with limits[id(engine)]:
            return task()

    with ThreadPoolExecutor(max_workers=min(workers, len(tasks))) as pool:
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


class HoldAtStep:
    """fault_hook that stops the first transaction reaching `step` until the test releases it.

    For "insert_payments" the holder has run its SELECT ... FOR UPDATE and checked
    the balance, and has written nothing yet: its row locks are held. `held` is set,
    and the holder waits for `release`, raising instead of hanging if it never comes.
    Later transactions pass the step without stopping.
    """

    def __init__(self, step: str, timeout: float = 10.0):
        self.step = step
        self.held = threading.Event()
        self.release = threading.Event()
        self.timeout = timeout
        self.backend_pid: int | None = None
        self._holder: int | None = None
        self._lock = threading.Lock()

    def __call__(self, step: str, conn: Connection) -> None:
        if step != self.step:
            return
        with self._lock:
            if self._holder is not None:
                return
            self._holder = threading.get_ident()
        self.backend_pid = conn.connection.dbapi_connection.info.backend_pid
        self.held.set()
        if not self.release.wait(self.timeout):
            raise TimeoutError("the test never released the lock holder")


_LOCK_WAITER = text(
    """
    SELECT pid FROM pg_stat_activity
    WHERE datname = current_database()
      AND :holder = ANY(pg_blocking_pids(pid))
      AND query LIKE :query
    """
)


def wait_for_blocked(engine: Engine, holder_pid: int, query_like: str, timeout: float = 5.0) -> int:
    """Pid of a backend that PostgreSQL reports as blocked by `holder_pid` (pg_blocking_pids).

    `query_like` narrows it to the statement that waits. AssertionError after
    `timeout`: nothing waited for the holder's locks.
    """
    deadline = time.monotonic() + timeout
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        while time.monotonic() < deadline:
            pid = conn.execute(_LOCK_WAITER, {"holder": holder_pid, "query": query_like}).scalar()
            if pid is not None:
                return pid
            time.sleep(0.01)  # polling interval, not a race window
    raise AssertionError(f"no transaction was blocked by backend {holder_pid} within {timeout} s")


def release_and_collect(engine: Engine, hold: HoldAtStep, futures: list, timeout: float = 10.0) -> None:
    """Always called in `finally`: let the holder go and make sure no lock outlives the test.

    If a thread is still running after `timeout`, its backend (and anything it
    blocks) is terminated, so the next test never starts behind a leftover lock.
    """
    hold.release.set()
    deadline = time.monotonic() + timeout
    for f in futures:
        try:
            f.result(max(0.0, deadline - time.monotonic()))
        except Exception:
            pass  # the test body reports results; here only cleanup matters
    if hold.backend_pid is not None and not all(f.done() for f in futures):
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE pid = :holder OR :holder = ANY(pg_blocking_pids(pid))"
                ),
                {"holder": hold.backend_pid},
            )
