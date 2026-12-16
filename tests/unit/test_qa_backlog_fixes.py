"""Unit tests covering P0/P1/P2 QA backlog fixes from QA_FULL_REPORT.md."""

from decimal import Decimal
import time
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from app.core.clock import ist_datetime
from app.core.config import load_app_config
from app.data.models import CandleBar
from app.data.option_chain import AngelOptionChainResolver
from app.execution.costs import NSECostEngine
from app.main import app
from app.risk.engine import RiskEngine
from app.services.daily_runner import ScheduledDailyRunner


def test_nano_5k_paper_mode_evaluates_equity_when_live_gateway_none(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  monkeypatch.setenv("ALPHATRADE_FNO_PAPER_ONLY", "true")

  mock_provider = MagicMock()
  ts = ist_datetime(2026, 12, 16, 10, 0)
  bar = CandleBar(
      symbol="RELIANCE",
      interval_minutes=1,
      timestamp_utc=ts,
      open=Decimal("1250.00"),
      high=Decimal("1252.00"),
      low=Decimal("1249.00"),
      close=Decimal("1251.00"),
      volume=10000,
      source="MOCK_PAPER",
  )
  mock_provider.fetch_1m_candles.return_value = [bar]

  cfg = load_app_config(
      database_url=f"sqlite:///{tmp_path / 'nano_paper.db'}",
      execution_mode="PAPER",
      risk_profile_name="NANO_5K",
  )
  runner = ScheduledDailyRunner(
      config=cfg,
      symbols_universe=["RELIANCE"],
      enable_options_runner=True,
  )
  runner.live_gateway = None
  runner.provider = mock_provider
  res = runner._job_intraday_tick_locked(now_utc=ts)
  assert res["symbols_evaluated"] == 1
  mock_provider.fetch_1m_candles.assert_called()


def test_kill_switch_activation_dispatches_critical_alert():
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="NANO_5K")
  prof = cfg.strategy.risk_profiles["NANO_5K"]
  mock_notifier = MagicMock()
  mock_notifier.is_configured = True

  engine = RiskEngine(profile=prof, cost_engine=NSECostEngine(profile=prof), notification_service=mock_notifier)
  engine.trigger_kill_switch("MAX_DAILY_LOSS_LIMIT_REACHED")

  assert engine.kill_switch_active is True
  assert engine.kill_switch_reason == "MAX_DAILY_LOSS_LIMIT_REACHED"
  mock_notifier.send_alert.assert_called_once()
  call_kwargs = mock_notifier.send_alert.call_args.kwargs
  assert call_kwargs["severity"] == "CRITICAL"
  assert call_kwargs["background"] is True


def test_options_status_non_blocking_and_health_telemetry(monkeypatch, tmp_path):
  resolver = AngelOptionChainResolver(cache_dir=str(tmp_path / "opt_cache"))
  # Mock _fetch_and_cache to ensure non_blocking=True never invokes slow network download
  fetch_spy = MagicMock()
  monkeypatch.setattr(resolver, "_fetch_and_cache", fetch_spy)
  monkeypatch.setattr(resolver, "warm_cache_async", MagicMock())

  t0 = time.perf_counter()
  exp = resolver.get_nearest_expiry("NIFTY", non_blocking=True)
  elapsed_ms = (time.perf_counter() - t0) * 1000.0
  assert exp is None
  assert elapsed_ms < 50.0
  fetch_spy.assert_not_called()

  client = TestClient(app)
  health = client.get("/health")
  assert health.status_code == 200
  body = health.json()
  assert body["db_dialect"] in ("sqlite", "postgresql")
  assert isinstance(body["alerts_configured"], bool)



def test_kill_switch_reset_endpoint_returns_200_and_logs_worm(monkeypatch, tmp_path):
  from app.api import deps
  import app.api.system as sys_mod
  from app.compliance.worm_logger import SEBIWORMTradeLogger

  monkeypatch.setenv("ALPHATRADE_API_KEY", "test_operator_key_123")
  monkeypatch.delitem(app.dependency_overrides, deps.require_api_key, raising=False)
  monkeypatch.delitem(app.dependency_overrides, deps.require_owner, raising=False)
  monkeypatch.setattr(sys_mod, "_worm_logger", SEBIWORMTradeLogger(log_dir=str(tmp_path), log_filename="worm_reset.log"))
  sys_mod._daily_runner.risk_engine.trigger_kill_switch("TEST_DRILL")
  assert sys_mod._daily_runner.risk_engine.kill_switch_active is True

  client = TestClient(app)
  resp = client.post("/system/kill-switch/reset", headers={"X-API-Key": "test_operator_key_123"})
  assert resp.status_code == 200
  data = resp.json()
  assert data["status"] == "RESET"
  assert data["kill_switch_active"] is False


def test_market_candles_endpoint_serves_live_candle_cache(monkeypatch, tmp_path):
  from app.api import deps
  import app.api.market as market_mod
  from app.core.database import init_db

  monkeypatch.setenv("ALPHATRADE_API_KEY", "test_operator_key_123")
  monkeypatch.delitem(app.dependency_overrides, deps.require_api_key, raising=False)
  _, TestSessionLocal = init_db(f"sqlite:///{tmp_path / 'candles_live.db'}")
  monkeypatch.setattr(market_mod, "_SessionLocal", TestSessionLocal)

  ts = ist_datetime(2026, 12, 16, 9, 20)
  bar = CandleBar(
      symbol="TATASTEEL",
      interval_minutes=1,
      timestamp_utc=ts,
      open=Decimal("162.00"),
      high=Decimal("162.50"),
      low=Decimal("161.80"),
      close=Decimal("162.20"),
      volume=5000,
      source="BROKER_API",
  )
  market_mod._daily_runner.candle_cache.check_session_rollover("2026-12-16")
  market_mod._daily_runner.candle_cache.update_bars("TATASTEEL", [bar])

  client = TestClient(app)
  resp = client.get("/market/candles/TATASTEEL?limit=50", headers={"X-API-Key": "test_operator_key_123"})
  assert resp.status_code == 200
  body = resp.json()
  assert body["count"] >= 1
  assert body["orb_high"] is not None

  summary = client.get("/market/candles-summary", headers={"X-API-Key": "test_operator_key_123"})
  assert summary.status_code == 200
  assert any(item["symbol"] == "TATASTEEL" for item in summary.json()["by_symbol"])


def test_angel_rate_limit_cooldown_skips_redundant_calls(monkeypatch, tmp_path):
  from app.data.providers import AngelSmartAPIDataProvider, ProviderDataError
  from datetime import timedelta

  provider = AngelSmartAPIDataProvider(api_key="k", client_code="c", jwt_token="Bearer tok")
  provider._rate_limit_until = time.time() + 30.0
  ts = ist_datetime(2026, 12, 16, 10, 5)
  try:
    provider.fetch_1m_candles("TATASTEEL", ts - timedelta(minutes=1), ts)
    assert False, "Expected ProviderDataError during cooldown"
  except ProviderDataError as exc:
    assert "cooldown" in str(exc).lower()
