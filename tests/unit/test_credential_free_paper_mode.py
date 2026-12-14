"""Tests for credential-free PAPER cloud mode, YahooFinanceDataProvider, and mobile tables."""

from datetime import datetime, timezone
from decimal import Decimal
import pathlib
import re
from unittest.mock import MagicMock, patch

import pytest

from app.core.clock import ist_datetime
from app.core.config import load_app_config
from app.core.execution_guard import LiveTradingProhibitedError
from app.data.providers import (
    ProviderAuthenticationError,
    ProviderDataError,
    YahooFinanceDataProvider,
    get_data_provider,
)
from app.services.daily_runner import ScheduledDailyRunner
from app.services.preflight import GateStatus, PreFlightReadinessEngine


def test_config_defaults_data_provider_to_angel_smartapi(monkeypatch):
  monkeypatch.delenv("ALPHATRADE_DATA_PROVIDER", raising=False)
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  cfg = load_app_config(database_url="sqlite:///:memory:")
  assert cfg.data_provider == "ANGEL_SMARTAPI"


def test_daily_runner_skips_cleanly_when_no_broker_credentials(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  monkeypatch.setenv("ALPHATRADE_DATA_PROVIDER", "ANGEL_SMARTAPI")
  for var in (
      "ANGEL_API_KEY",
      "ANGEL_CLIENT_CODE",
      "ANGEL_PASSWORD",
      "ANGEL_TOTP_SECRET",
      "ANGEL_JWT_TOKEN",
  ):
    monkeypatch.delenv(var, raising=False)

  db_path = tmp_path / "runner_no_creds.db"
  runner = ScheduledDailyRunner(
      database_url=f"sqlite:///{db_path}",
      auto_start=False,
      enable_intraday_poll=False,
  )
  # Ensure provider has no credentials even if .env was loaded earlier
  runner.provider.api_key = None
  runner.provider.client_code = None
  runner.provider.password = None
  runner.provider.totp_secret = None
  runner.provider.jwt_token = None

  # 10:00 IST on a trading weekday (Wednesday 2026-11-11)
  tick_utc = ist_datetime(2026, 11, 11, 10, 0)
  res = runner.job_intraday_tick(now_utc=tick_utc)

  assert res["status"] == "SKIPPED_NO_CREDENTIALS"
  assert res["provider"] == "ANGEL_SMARTAPI"
  assert res.get("errors") is None
  assert runner.total_ticks_executed == 0


def test_yahoo_finance_provider_parses_sorted_utc_bars_and_blocks_live(monkeypatch):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  provider = get_data_provider("YFINANCE")
  assert isinstance(provider, YahooFinanceDataProvider)
  assert YahooFinanceDataProvider.to_yahoo_symbol("NIFTY") == "^NSEI"
  assert YahooFinanceDataProvider.to_yahoo_symbol("RELIANCE") == "RELIANCE.NS"

  t1 = int(datetime(2026, 11, 11, 4, 0, tzinfo=timezone.utc).timestamp())
  t2 = int(datetime(2026, 11, 11, 4, 1, tzinfo=timezone.utc).timestamp())
  t3 = int(datetime(2026, 11, 11, 4, 2, tzinfo=timezone.utc).timestamp())
  # Out-of-order timestamps + null OHLC bar (t2)
  mock_payload = {
      "chart": {
          "result": [
              {
                  "timestamp": [t3, t2, t1],
                  "indicators": {
                      "quote": [
                          {
                              "open": [101.0, None, 100.0],
                              "high": [102.0, 101.5, 100.5],
                              "low": [100.5, 100.0, 99.5],
                              "close": [101.5, 101.0, 100.2],
                              "volume": [1200, 500, 900],
                          }
                      ]
                  },
              }
          ],
          "error": None,
      }
  }

  mock_resp = MagicMock()
  mock_resp.status_code = 200
  mock_resp.json.return_value = mock_payload

  mock_client = MagicMock()
  mock_client.__enter__ = MagicMock(return_value=mock_client)
  mock_client.__exit__ = MagicMock(return_value=False)
  mock_client.get.return_value = mock_resp

  start_utc = datetime(2026, 11, 11, 3, 55, tzinfo=timezone.utc)
  end_utc = datetime(2026, 11, 11, 4, 5, tzinfo=timezone.utc)

  with patch("app.data.providers.httpx.Client", return_value=mock_client):
    bars = provider.fetch_1m_candles("RELIANCE", start_utc, end_utc)

  assert len(bars) == 2
  assert bars[0].timestamp_utc < bars[1].timestamp_utc
  assert bars[0].timestamp_utc.tzinfo == timezone.utc
  assert bars[0].open == Decimal("100.0")
  assert bars[1].close == Decimal("101.5")
  assert bars[0].source == "YFINANCE"

  # 429 rate-limit raises ProviderDataError
  mock_resp_429 = MagicMock()
  mock_resp_429.status_code = 429
  mock_client.get.return_value = mock_resp_429
  with patch("app.data.providers.httpx.Client", return_value=mock_client):
    with pytest.raises(ProviderDataError):
      provider.fetch_1m_candles("RELIANCE", start_utc, end_utc)

  # LIVE_CASH mode must be blocked
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "LIVE_CASH")
  with pytest.raises((LiveTradingProhibitedError, ProviderAuthenticationError)):
    YahooFinanceDataProvider()
  with pytest.raises((LiveTradingProhibitedError, ProviderAuthenticationError)):
    provider.fetch_1m_candles("RELIANCE", start_utc, end_utc)


def test_preflight_allows_yfinance_in_paper_and_blocks_in_live(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  monkeypatch.setenv("ALPHATRADE_DATA_PROVIDER", "YFINANCE")
  engine = PreFlightReadinessEngine(db_path=str(tmp_path / "pf.db"))
  item = engine._audit_broker_credentials_and_totp()
  assert item.status == GateStatus.PASSED
  assert "YFINANCE" in item.message

  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "LIVE")
  monkeypatch.setenv("ALPHATRADE_LIVE_CONFIRMATION", "I_ACCEPT_FINANCIAL_RISK")
  item_live = engine._audit_broker_credentials_and_totp()
  assert item_live.status == GateStatus.FAILED


def test_frontend_all_tables_wrapped_and_dashboard_in_sync():
  root = pathlib.Path(__file__).resolve().parents[2]
  fe_bytes = (root / "frontend" / "index.html").read_bytes()
  db_bytes = (root / "dashboard" / "index.html").read_bytes()
  assert fe_bytes == db_bytes

  html_text = fe_bytes.decode("utf-8").split("<script>", 1)[0]
  table_matches = list(re.finditer(r"<table>", html_text))
  assert len(table_matches) == 11
  for m in table_matches:
    preceding = html_text[max(0, m.start() - 80) : m.start()]
    assert '<div class="table-container">' in preceding
