"""T13: database error classification by SQLSTATE."""

import pytest
from sqlalchemy.exc import DBAPIError

from app.db import classify
from app.errors import AmountOutOfRange, LockTimeout, StatementTimeout


class FakeDriverError(Exception):
    def __init__(self, sqlstate):
        self.sqlstate = sqlstate


def db_error(sqlstate) -> DBAPIError:
    return DBAPIError("statement", {}, FakeDriverError(sqlstate))


@pytest.mark.parametrize(
    ("state", "expected", "status"),
    [("55P03", LockTimeout, 503), ("57014", StatementTimeout, 503), ("22003", AmountOutOfRange, 422)],
)
def test_known_states(state, expected, status):
    error = classify(db_error(state))
    assert isinstance(error, expected)
    assert error.http_status == status


@pytest.mark.parametrize("state", ["23514", "23505", "40P01", None])
def test_other_states_are_not_classified(state):
    # 40P01 (deadlock) is handled by the retry loop (T14); the rest end as 500.
    assert classify(db_error(state)) is None


# --- connection errors (T15) -------------------------------------------------------

from sqlalchemy.exc import IntegrityError, InterfaceError, OperationalError  # noqa: E402

from app.db import is_connection_error  # noqa: E402
from app.errors import DatabaseUnavailable  # noqa: E402


@pytest.mark.parametrize(
    "error",
    [
        OperationalError("x", {}, FakeDriverError(None)),  # refused / lost socket, no SQLSTATE
        InterfaceError("x", {}, FakeDriverError(None)),
        OperationalError("x", {}, FakeDriverError("57P01")),  # admin_shutdown
        OperationalError("x", {}, FakeDriverError("08006")),  # connection_failure
        DBAPIError("x", {}, FakeDriverError("XX000"), connection_invalidated=True),
    ],
)
def test_connection_errors(error):
    assert is_connection_error(error)
    assert isinstance(classify(error), DatabaseUnavailable)


@pytest.mark.parametrize(
    "error",
    [
        OperationalError("x", {}, FakeDriverError("40P01")),  # deadlock
        IntegrityError("x", {}, FakeDriverError(None)),  # not a connection problem
        DBAPIError("x", {}, FakeDriverError("23514")),
    ],
)
def test_not_connection_errors(error):
    assert not is_connection_error(error)
