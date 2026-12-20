"""DB_MAX_ATTEMPTS is limited to 1...4; an invalid value stops the application at startup."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.config import Settings, load_settings
from app.main import create_app

ROOT = Path(__file__).resolve().parents[2]


def test_db_max_attempts_5_is_rejected(monkeypatch: pytest.MonkeyPatch):
    """Regression: 5 used to be accepted and allowed a fifth transaction attempt."""
    monkeypatch.setenv("DB_MAX_ATTEMPTS", "5")
    with pytest.raises(ValueError, match="DB_MAX_ATTEMPTS must be an integer from 1 to 4, got 5"):
        load_settings()


def test_app_with_db_max_attempts_5_does_not_start(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DB_MAX_ATTEMPTS", "5")
    with pytest.raises(ValueError, match="DB_MAX_ATTEMPTS"):
        create_app()


def test_process_with_db_max_attempts_5_fails_at_import():
    """What uvicorn does at startup: import app.main, which builds the app."""
    env = {**os.environ, "DB_MAX_ATTEMPTS": "5"}
    result = subprocess.run(
        [sys.executable, "-c", "import app.main"], cwd=ROOT, env=env, capture_output=True, text=True
    )
    assert result.returncode != 0
    assert "DB_MAX_ATTEMPTS must be an integer from 1 to 4, got 5" in result.stderr


@pytest.mark.parametrize("value", ["0", "-1", "5", "100", "", "abc", "2.5", " 3", "+3", "3_0", "３"])
def test_invalid_values_are_rejected(monkeypatch: pytest.MonkeyPatch, value: str):
    monkeypatch.setenv("DB_MAX_ATTEMPTS", value)
    with pytest.raises(ValueError, match="DB_MAX_ATTEMPTS"):
        load_settings()


@pytest.mark.parametrize("value", ["1", "2", "3", "4"])
def test_valid_values_are_accepted(monkeypatch: pytest.MonkeyPatch, value: str):
    monkeypatch.setenv("DB_MAX_ATTEMPTS", value)
    assert load_settings().db_max_attempts == int(value)


def test_default_is_4(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("DB_MAX_ATTEMPTS", raising=False)
    assert load_settings().db_max_attempts == 4


@pytest.mark.parametrize("value", [0, 5, True, 4.0])
def test_settings_object_rejects_invalid_values(value):
    with pytest.raises(ValueError, match="DB_MAX_ATTEMPTS"):
        Settings(db_max_attempts=value)


# --- DB_POOL_TIMEOUT_MS -------------------------------------------------------------


def test_db_pool_timeout_default(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("DB_POOL_TIMEOUT_MS", raising=False)
    assert load_settings().db_pool_timeout_ms == 2000


def test_db_pool_timeout_from_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DB_POOL_TIMEOUT_MS", "500")
    assert load_settings().db_pool_timeout_ms == 500


@pytest.mark.parametrize("value", ["0", "-1", "", "abc", "1.5", " 5", "５"])
def test_db_pool_timeout_invalid(monkeypatch: pytest.MonkeyPatch, value: str):
    monkeypatch.setenv("DB_POOL_TIMEOUT_MS", value)
    with pytest.raises(ValueError, match="DB_POOL_TIMEOUT_MS"):
        load_settings()


# --- HEALTH_TIMEOUT_MS (T23) ---------------------------------------------------------


def test_health_timeout_default(monkeypatch: pytest.MonkeyPatch):
    """2 s: below the 3 s timeout of the compose healthcheck."""
    monkeypatch.delenv("HEALTH_TIMEOUT_MS", raising=False)
    assert load_settings().health_timeout_ms == 2000


def test_health_timeout_from_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HEALTH_TIMEOUT_MS", "750")
    assert load_settings().health_timeout_ms == 750


@pytest.mark.parametrize("value", ["0", "-1", "", "abc", "1.5", " 5", "５"])
def test_health_timeout_invalid(monkeypatch: pytest.MonkeyPatch, value: str):
    monkeypatch.setenv("HEALTH_TIMEOUT_MS", value)
    with pytest.raises(ValueError, match="HEALTH_TIMEOUT_MS"):
        load_settings()


def test_health_timeout_invalid_in_settings():
    with pytest.raises(ValueError, match="HEALTH_TIMEOUT_MS"):
        Settings(health_timeout_ms=0)
