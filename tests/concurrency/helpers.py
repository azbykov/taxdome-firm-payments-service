"""Running requests truly in parallel against the test database."""

import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Engine

from app.errors import DomainError
from app.schemas import validate_batch
from app.service import prepare_batch, process_batch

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


def submit(engine: Engine, data: dict) -> Outcome:
    """The service path of POST /bulk_payments, without HTTP."""
    try:
        attempts = process_batch(engine, prepare_batch(validate_batch(data)))
    except DomainError as exc:
        return Outcome(exc.code)
    return Outcome("201", attempts)


def run_together(tasks: list[Callable[[], Any]]) -> list[Any]:
    """Run all tasks at once: each waits on a barrier, then they start together."""
    barrier = threading.Barrier(len(tasks))

    def start(task: Callable[[], Any]) -> Any:
        barrier.wait()
        return task()

    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        return list(pool.map(start, tasks))
