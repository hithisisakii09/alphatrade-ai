"""Unit tests for Phase 3 production hardening: HttpOnly cookie auth, alerts, and runner decomposition."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from app.api.auth import SESSION_COOKIE_NAME, reset_auth_rate_limiter
from app.api.deps import require_api_key
from app.core.clock import ist_datetime
from app.core.config import load_app_config
from app.core.database import init_db
from app.main import app
from app.services import runner_equity, runner_etf, runner_options
from app.services.daily_runner import ScheduledDailyRunner
from app.services.notifications import WebhookNotificationService
from app.services.watchdog import FeedWatchdog


def test_httponly_cookie_auth_and_logout(monkeypatch, tmp_path):
  reset_auth_rate_limiter()
  db_url = f"sqlite:///{tmp_path / 'cookie_auth.db'}"
  _, SessionLocal = init_db(db_url)
  monkeypatch.setattr("app.api.auth._SessionLocal", SessionLocal)
  monkeypatch.setattr("app.api.deps._SessionLocal", SessionLocal)
  monkeypatch.setenv("ALPHATRADE_JWT_SECRET", "phase3-cookie-auth-secret-32-chars-min")
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  app.dependency_overrides.pop(require_api_key, None)

  client = TestClient(app)
  reg = client.post("/auth/register", json={"email": "cookie_user@example.com", "password": "Password123!"})
  assert reg.status_code == 201

  login = client.post("/auth/login", json={"email": "cookie_user@example.com", "password": "Password123!"})
  assert login.status_code == 200
  set_cookie = login.headers.get("set-cookie", "")
  assert SESSION_COOKIE_NAME in set_cookie
  assert "httponly" in set_cookie.lower()
  assert "samesite=lax" in set_cookie.lower()

  # Cookie alone authenticates /auth/me without Authorization or X-API-Key headers
  me = client.get("/auth/me")
  assert me.status_code == 200
  me_data = me.json()
  assert me_data.get("email") == "cookie_user@example.com", f"Unexpected /auth/me payload: {me_data}"

  # Logout clears the cookie and subsequent /auth/me fails with 401
  out = client.post("/auth/logout")
  assert out.status_code == 200
  assert out.json()["status"] == "SIGNED_OUT"
  assert "samesite=lax" in out.headers.get("set-cookie", "").lower()
  client.cookies.clear()
  me_after = client.get("/auth/me")
  assert me_after.status_code == 401

  # Non-local / cross-site HTTPS production host gets SameSite=none; Secure
  prod_client = TestClient(app, base_url="https://alphatrade-ai-0zyl.onrender.com")
  prod_login = prod_client.post("/auth/login", json={"email": "cookie_user@example.com", "password": "Password123!"})
  assert prod_login.status_code == 200
  prod_cookie = prod_login.headers.get("set-cookie", "").lower()
  assert "httponly" in prod_cookie
  assert "samesite=none" in prod_cookie
  assert "secure" in prod_cookie
  prod_out = prod_client.post("/auth/logout")
  assert prod_out.status_code == 200
  prod_out_cookie = prod_out.headers.get("set-cookie", "").lower()
  assert "samesite=none" in prod_out_cookie
  assert "secure" in prod_out_cookie


def test_watchdog_staleness_and_noop_notifications(monkeypatch):
  monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
  monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
  monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
  monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
  monkeypatch.delenv("ALPHATRADE_ALERT_WEBHOOK_URL", raising=False)

  noop_svc = WebhookNotificationService()
  assert noop_svc.is_configured is False
  assert noop_svc.send_alert("Test", "Safe no-op", severity="INFO") == {
      "discord": False,
      "telegram": False,
      "slack": False,
      "webhook": False,
  }

  mock_notifier = MagicMock()
  on_stall = MagicMock()
  wd = FeedWatchdog(staleness_threshold_seconds=180, notification_service=mock_notifier, on_stall_callback=on_stall)

  t_open = ist_datetime(2026, 12, 15, 10, 0).astimezone(timezone.utc)
  wd.record_tick(t_open)
  t_stalled = t_open + timedelta(seconds=240)
  status = wd.check_health(now_utc=t_stalled)

  assert status["status"] == "FEED_STALLED"
  assert status["is_healthy"] is False
  mock_notifier.send_alert.assert_called_once()
  on_stall.assert_called_once()


def test_daily_runner_decomposition_line_count_and_delegation(tmp_path):
  daily_path = Path(__file__).resolve().parents[2] / "app" / "services" / "daily_runner.py"
  assert len(daily_path.read_text(encoding="utf-8").splitlines()) < 800

  assert callable(runner_equity.run_intraday_equity_tick)
  assert callable(runner_options.run_options_tick)
  assert callable(runner_etf.run_etf_monthly_rebalance)

  cfg = load_app_config(database_url=f"sqlite:///{tmp_path / 'runner_decomp.db'}", execution_mode="PAPER")
  runner = ScheduledDailyRunner(config=cfg)
  ts = datetime(2026, 12, 15, 5, 0, tzinfo=timezone.utc)
  assert runner.is_first_trading_day_of_month(ts) is False
  opt_res = runner.job_options_tick(now_utc=ts)
  assert opt_res["status"] in ("OPTIONS_NOT_CONFIGURED", "SKIPPED_NON_TRADING_DAY", "NO_NIFTY_DATA")
  assert isinstance(runner.load_etf_daily_closes(up_to_date="2026-12-15"), dict)


def test_csrf_header_required_for_cookie_mutations(monkeypatch, tmp_path):
  reset_auth_rate_limiter()
  db_url = f"sqlite:///{tmp_path / 'csrf_guard.db'}"
  _, SessionLocal = init_db(db_url)
  monkeypatch.setattr("app.api.auth._SessionLocal", SessionLocal)
  monkeypatch.setattr("app.api.deps._SessionLocal", SessionLocal)
  monkeypatch.setenv("ALPHATRADE_JWT_SECRET", "phase3-csrf-guard-secret-32-chars-min")
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  monkeypatch.setenv("ALPHATRADE_OWNER_EMAIL", "owner_csrf@example.com")
  monkeypatch.setenv("ALPHATRADE_API_KEY", "csrf-bootstrap-secret-key-32-chars")
  app.dependency_overrides.pop(require_api_key, None)

  client = TestClient(app)
  reg = client.post(
      "/auth/register",
      json={"email": "owner_csrf@example.com", "password": "Password123!"},
      headers={"X-Bootstrap-Secret": "csrf-bootstrap-secret-key-32-chars"},
  )
  assert reg.status_code == 201
  assert reg.json()["role"] == "OWNER"

  login = client.post("/auth/login", json={"email": "owner_csrf@example.com", "password": "Password123!"})
  assert login.status_code == 200

  # Cookie-authenticated POST without X-Requested-With must fail with 403
  no_hdr = client.post("/positions/exit-all")
  assert no_hdr.status_code == 403
  assert "CSRF header required" in no_hdr.json()["detail"]

  # Cookie-authenticated POST with X-Requested-With: AlphaTrade succeeds
  with_hdr = client.post("/positions/exit-all", headers={"X-Requested-With": "AlphaTrade"})
  assert with_hdr.status_code == 200
