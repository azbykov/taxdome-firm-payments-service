"""Run a SQL file in one transaction against DATABASE_URL (used by the migrate service).

    python scripts/apply_sql.py scripts/seed.sql
"""

import sys
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import load_settings  # noqa: E402


def main(path: str) -> None:
    url = load_settings().database_url.replace("postgresql+psycopg://", "postgresql://", 1)
    sql = Path(path).read_text(encoding="utf-8")
    # No parameters: psycopg sends the whole file as one simple query, so it may
    # hold several statements. The connection block commits, or rolls back on error.
    with psycopg.connect(url) as conn:
        conn.execute(sql)
    print(f"applied {path}")


if __name__ == "__main__":
    main(sys.argv[1])
