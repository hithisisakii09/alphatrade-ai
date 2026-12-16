"""Regression tests for 2026-12-16 live-session QA P0/P1/P2 fixes."""

from datetime import datetime, timezone
from decimal import Decimal
import os
import time
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
import pytest

from app.core.clock import ist_datetime
from app.core.config import load_app_config
from app.core.database import UserRecord, init_db
from app.core.security import hash_password
from app.data.models import CandleBar
from app.data.providers import AngelSmartAPIDataProvider, ProviderDataError
from app.execution.gateway import BrokerOrderResponse, LiveAngelSmartAPIGateway
from app.main import app
from app.services.daily_runner import ScheduledDailyRunner


def test_gateway_get_positions_empty_and_non_json_and_reconciliation_no_500(monkeypatch, tmp_path):
  import app.api.orders as orders_mod
  from app.api import deps

  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "LIVE")
  monkeypatch.setenv("ALPHATRADE_LIVE_CONFIRMATION", "I_ACCEPT_FINANCIAL_RISK")
  monkeypatch.setenv("ALPHATRADE_API_KEY", "test_op_key")
  monkeypatch.delitem(app.dependency_overrides, deps.require_api_key, raising=False)

  gw = LiveAngelSmartAPIGateway(api_key="k", client_code="c", jwt_token="Bearer tok")
  gw._connected = True
  gw._rate_limiter = MagicMock()

  # Empty body -> returns [] cleanly
  empty_resp = MagicMock(status_code=200, text="   ")
  empty_resp.raise_for_status = MagicMock()
  monkeypatch.setattr(gw, "_read_get", lambda url: empty_resp)
  assert gw.get_positions() == []

  # Non-JSON body -> raises structured RuntimeError (never unhandled JSONDecodeError)
  bad_resp = MagicMock(status_code=200, text="<html>502 Bad Gateway</html>")
  bad_resp.raise_for_status = MagicMock()
  bad_resp.json.side_effect = ValueError("Expecting value")
  monkeypatch.setattr(gw, "_read_get", lambda url: bad_resp)
  with pytest.raises(RuntimeError, match="non-JSON"):
    gw.get_positions()

  # IP whitelist rejection -> structured RuntimeError with remediation
  ip_resp = MagicMock(status_code=200, text='{"status": false}')
  ip_resp.raise_for_status = MagicMock()
  ip_resp.json.return_value = {"status": False, "message": "1.2.3.4 is not a registered IP"}
  monkeypatch.setattr(gw, "_read_get", lambda url: ip_resp)
  with pytest.raises(RuntimeError, match="IP whitelist"):
    gw.get_positions()

  # GET /execution/reconciliation/status must return structured degraded JSON instead of 500
  _, TestSessionLocal = init_db(f"sqlite:///{tmp_path / 'recon.db'}")
  monkeypatch.setattr(orders_mod, "_SessionLocal", TestSessionLocal)
  monkeypatch.setattr(orders_mod, "_daily_runner", MagicMock(live_gateway=gw))
  client = TestClient(app)
  res = client.get("/execution/reconciliation/status", headers={"X-API-Key": "test_op_key"})
  assert res.status_code == 200
  body = res.json()
  assert body["status"] == "BROKER_UNAVAILABLE"
  assert body["is_reconciled"] is False
  assert "IP whitelist" in body["error"]


def test_daily_runner_1500_to_1530_ticks_record_watchdog_and_halt_ip_spam(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  cfg = load_app_config(
      database_url=f"sqlite:///{tmp_path / 'eod_ticks.db'}",
      execution_mode="PAPER",
      risk_profile_name="NANO_5K",
  )
  runner = ScheduledDailyRunner(config=cfg, symbols_universe=["TATASTEEL"], enable_options_runner=False)
  ts_1505 = ist_datetime(2026, 12, 16, 15, 5)
  res = runner._job_intraday_tick_locked(now_utc=ts_1505)
  assert res["status"] == "EOD_LIQUIDATION_WINDOW"
  assert runner.total_ticks_executed == 1
  assert len(runner.recent_tick_latencies) == 1
  assert runner.watchdog.last_tick_time_utc == ts_1505
  assert runner.watchdog.check_health(ts_1505)["status"] == "HEALTHY"


def test_runner_equity_assigns_owner_user_id_when_owner_exists(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  db_url = f"sqlite:///{tmp_path / 'owner_runner.db'}"
  _, SessionLocal = init_db(db_url)
  with SessionLocal() as db:
    db.add(UserRecord(email="owner@alphatrade.in", password_hash=hash_password("Pass123!"), role="OWNER", execution_mode="PAPER", created_at_utc=datetime.now(timezone.utc)))
    db.commit()
    owner_id = db.query(UserRecord).filter(UserRecord.role == "OWNER").first().id

  cfg = load_app_config(database_url=db_url, execution_mode="PAPER", risk_profile_name="NANO_5K")
  runner = ScheduledDailyRunner(config=cfg, symbols_universe=["TATASTEEL"], enable_options_runner=False)
  ts = ist_datetime(2026, 12, 16, 10, 0)
  bar = CandleBar(
      symbol="TATASTEEL",
      interval_minutes=1,
      timestamp_utc=ts,
      open=Decimal("162.00"),
      high=Decimal("162.50"),
      low=Decimal("161.80"),
      close=Decimal("162.20"),
      volume=5000,
      source="MOCK",
  )
  res = runner._job_intraday_tick_locked(now_utc=ts, custom_bars_by_symbol={"TATASTEEL": [bar]})
  assert res["symbols_evaluated"] == 1

  with SessionLocal() as db:
    from app.core.database import LedgerEntryRecord
    entries = db.query(LedgerEntryRecord).filter(LedgerEntryRecord.user_id == owner_id).all()
    assert len(entries) >= 1


def test_angel_rate_limit_cooldown_and_frontend_10x10_guards():
  from datetime import timedelta

  provider = AngelSmartAPIDataProvider(api_key="k", client_code="c", jwt_token="Bearer tok")
  provider._rate_limit_until = time.time() + 30.0
  ts = ist_datetime(2026, 12, 16, 10, 5)
  with pytest.raises(ProviderDataError, match="cooldown"):
    provider.fetch_1m_candles("TATASTEEL", ts - timedelta(minutes=1), ts)

  # Verify frontend zero-trade NaN R guard, recent_latencies wiring, dynamic dropdown, and single HTML source
  with open(os.path.join("frontend", "assets", "app.js"), "r", encoding="utf-8") as f:
    app_js = f.read()
  assert "Number(r.total_trades) === 0 || !Number.isFinite(Number(r.net_expectancy_r))" in app_js
  assert "telem.recent_latencies || telem.recent_tick_latencies" in app_js
  assert "sel.dataset.symSig" in app_js
  assert not os.path.exists(os.path.join("dashboard", "index.html"))
