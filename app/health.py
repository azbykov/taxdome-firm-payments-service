"""GET /health/live and GET /health/ready (T23).

live: the process answers HTTP. It does not touch the database, so a database
outage does not look like a dead process.

ready: the database is reachable. Each check opens its own short-lived
connection, outside the request pool, and runs SELECT 1, all within
HEALTH_TIMEOUT_MS. What it confirms: a new connection to PostgreSQL can be made
and a query answered. What it does not confirm: that the request pool has a
free connection (under load the pool may be exhausted and POST answer 503
PoolExhausted while ready says 200), or that the schema is migrated.

Both are `async def`: they run on the event loop, not in the thread pool that
the blocking POST handler uses, so a busy thread pool does not delay them.
"""

import asyncio
import json
import logging
import math

import psycopg
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.request_log import record_error

router = APIRouter()
logger = logging.getLogger("app.health")

PROBE_SQL = "SELECT 1"
APPLICATION_NAME = "payments-health"
NO_STORE = {"Cache-Control": "no-store"}


@router.get("/health/live")
async def live() -> JSONResponse:
    return JSONResponse({"status": "ok"}, headers=NO_STORE)


@router.get("/health/ready")
async def ready(request: Request) -> JSONResponse:
    timeout_ms = request.app.state.settings.health_timeout_ms
    reason = await _check_database(_conninfo(request), timeout_ms)
    if reason is None:
        return JSONResponse({"status": "ok", "checks": {"database": "ok"}}, headers=NO_STORE)
    record_error(request, "database_unavailable")
    # Only the kind of failure: psycopg messages name the host, port, user and database.
    logger.warning(json.dumps({"event": "health_check_failed", "check": "database", "reason": reason}))
    return JSONResponse(
        {"status": "unavailable", "checks": {"database": "unavailable"}}, status_code=503, headers=NO_STORE
    )


def _conninfo(request: Request) -> str:
    """The request engine's database, as a libpq URI (same host, user, database)."""
    url = request.app.state.engine.url.set(drivername="postgresql")
    return url.render_as_string(hide_password=False)


async def _check_database(conninfo: str, timeout_ms: int) -> str | None:
    """None if SELECT 1 answered in time; otherwise "timeout" or the error class name.

    Three limits:
    * The client-side deadline over connect + query (asyncio). It is the only one
      that ends a wait when the server or the network goes silent: a connection
      accepted but never answered, or a query whose answer never comes.
    * connect_timeout: libpq's own limit for opening the connection.
    * statement_timeout: the server cancels a slow query, so a check that gave up
      does not leave work running in PostgreSQL.

    When the deadline passes during the query, the connection is closed first and
    the query task cancelled after that. Cancelling first would make psycopg send
    a cancel request and wait for it (up to 5 s + 5 s), which hangs exactly when
    the network is silent.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_ms / 1000
    try:
        async with asyncio.timeout_at(deadline):
            conn = await psycopg.AsyncConnection.connect(
                conninfo,
                autocommit=True,
                connect_timeout=max(1, math.ceil(timeout_ms / 1000)),
                application_name=APPLICATION_NAME,
                options=f"-c statement_timeout={timeout_ms}",
            )
    except TimeoutError:
        return "timeout"
    except Exception as exc:  # any failure means "not ready"; CancelledError is not caught
        return type(exc).__name__

    query = asyncio.ensure_future(conn.execute(PROBE_SQL))
    try:
        done, _ = await asyncio.wait({query}, timeout=max(0.0, deadline - loop.time()))
        if not done:
            await conn.close()  # drops the socket: no cancel request, no wait
            query.cancel()
            await asyncio.gather(query, return_exceptions=True)
            return "timeout"
        exc = query.exception()
        return None if exc is None else type(exc).__name__
    finally:
        await conn.close()  # first, for the same reason as above
        if not query.done():  # the handler itself was cancelled (client went away)
            query.cancel()
