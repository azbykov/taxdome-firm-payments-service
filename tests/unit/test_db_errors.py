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
