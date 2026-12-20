"""TC-202, TC-203: `make sample` on the running system (after the reset in the db fixture)."""

import subprocess

from tests.compose.conftest import ROOT
from tests.compose.helpers import balances


def run_sample() -> subprocess.CompletedProcess:
    return subprocess.run(["make", "-s", "sample"], cwd=ROOT, capture_output=True, text=True)


def test_sample_gives_the_pdf_table(db):
    result = run_sample()
    assert result.returncode == 0, result.stderr
    assert "HTTP 201\n(empty body)" in result.stdout
    for line in ("$36,748.75", "$1,700.75", "$14,050.50"):
        assert line in result.stdout
    assert balances(db) == {1: 3_674_875, 2: 170_075, 3: 1_405_050}


def test_sample_again_is_applied_again(db):
    """TC-203: without an Idempotency-Key the second run moves the money again."""
    assert run_sample().returncode == 0
    result = run_sample()
    assert result.returncode == 0, result.stderr
    assert "HTTP 201" in result.stdout
    assert balances(db) == {1: 2_349_750, 2: 290_150, 3: 2_610_100}


def test_sample_fails_when_the_request_is_rejected(db):
    db.execute("UPDATE firms SET balance_cents = 0 WHERE id = 1")
    result = run_sample()
    assert result.returncode != 0
    assert "HTTP 422" in result.stdout
    assert "insufficient_funds" in result.stdout
