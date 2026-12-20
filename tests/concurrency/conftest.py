from collections.abc import Iterator

import pytest
from sqlalchemy import URL, Engine

from app.config import Settings
from app.db import make_engine


@pytest.fixture
def second_engine(db_url: URL, clean_db: Engine) -> Iterator[Engine]:
    """A second, independent engine on the same database: application instance #2."""
    eng = make_engine(Settings(database_url=db_url.render_as_string(hide_password=False)))
    yield eng
    eng.dispose()
