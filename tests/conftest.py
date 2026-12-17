"""Pytest global configuration and fixtures.
Ensures every test runs in clean PAPER mode by default so safety guards and regression tests pass cleanly.
"""
import os
from pathlib import Path
import tempfile
import threading

# Increase default thread stack size on Windows to prevent stack overflow in deep Starlette/anyio worker chains
try:
    threading.stack_size(4 * 1024 * 1024)
except Exception:
    pass

os.environ["ALPHATRADE_TESTING"] = "1"
os.environ["ALPHATRADE_ORDER_JOURNAL_PATH"] = ":memory:"
os.environ["DEMO_MODE"] = "true"
_TEST_DATABASE_DIR = tempfile.TemporaryDirectory(prefix="alphatrade-pytest-")
_TEST_DATABASE_URL = f"sqlite:///{Path(_TEST_DATABASE_DIR.name, 'alphatrade-tests.db').as_posix()}"
os.environ["ALPHATRADE_EXECUTION_MODE"] = "PAPER"
os.environ["ALPHATRADE_DATABASE_URL"] = _TEST_DATABASE_URL
os.environ["DATABASE_URL"] = _TEST_DATABASE_URL
import pytest

@pytest.fixture(autouse=True, scope="function")
def default_paper_test_environment(monkeypatch):
    monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "")
    monkeypatch.setenv("ALPHATRADE_LIVE_CONFIRMATION", "")
    monkeypatch.setenv("ALPHATRADE_CAPITAL_PROFILE", "STANDARD_RESEARCH_100K")
    monkeypatch.setenv("ALPHATRADE_ENABLE_INTRADAY_POLLER", "false")
    monkeypatch.setenv("ANGEL_CLIENT_PUBLIC_IP", "192.0.2.1")
    monkeypatch.setenv("ANGEL_MAC_ADDRESS", "02:00:00:00:00:01")
    from app.api.auth import reset_auth_rate_limiter
    reset_auth_rate_limiter()

@pytest.fixture(autouse=True)
def authorized_legacy_api_tests():
    from fastapi import Request
    from app.main import app
    from app.api.deps import require_api_key

    def _legacy_test_principal(request: Request) -> None:
        request.state.auth_principal = {
            "auth_type": "api_key",
            "role": "OPERATOR",
            "user_id": None,
            "email": None,
        }

    app.dependency_overrides[require_api_key] = _legacy_test_principal
    yield
    app.dependency_overrides.pop(require_api_key, None)


def pytest_sessionfinish(session, exitstatus):
    from app.api.deps import shutdown_lifespan

    shutdown_lifespan()
