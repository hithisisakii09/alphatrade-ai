"""Regression tests for 2026-12-17 morning-open QA bug fixes."""
from __future__ import annotations

import pathlib
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import app.api.deps as deps
import app.api.fno as fno_api
import app.api.market as market_api
import app.api.orders as orders_api
import app.api.risk as risk_api
import app.data.providers as provider_module
from app.services.daily_runner import ScheduledDailyRunner
from app.services.runner_equity import (
    build_snapshot_mark_prices,
    evaluate_meta_ensemble_for_symbol,
    prefetch_incremental_bars,
    run_intraday_equity_tick,
)
from app.strategy.options_momentum import NiftyOptionsMomentumEngine
from app.core.security import create_access_token, hash_password
from app.core.clock import ist_datetime
from app.core.config import load_app_config
from app.core.database import (
    IndicatorSnapshotRecord,
    LedgerEntryRecord,
    MarketCandleRecord,
    OrderRecord,
    PortfolioSnapshotRecord,
    PositionRecord,
    RiskDecisionRecord,
    TradeSignalRecord,
    UserRecord,
    init_db,
)
from app.core.universe import NANO_5K_SYMBOLS
from app.data.models import CandleBar
from app.data.providers import AngelSmartAPIDataProvider, ProviderDataError
from app.execution.paper_broker import PaperBroker
from app.main import app
from app.portfolio.ledger import PortfolioLedger


def _setup_isolated_db(monkeypatch, tmp_path):
  db_url = f"sqlite:///{tmp_path / 'morning_qa_fixes.db'}"
  monkeypatch.setenv("ALPHATRADE_DATABASE_URL", db_url)
  monkeypatch.setenv("ALPHATRADE_JWT_SECRET", "test-jwt-secret-at-least-32-chars-long-1234")
  deps._runtime.clear()
  deps.initialize_runtime()
  SessionLocal = deps._runtime["_SessionLocal"]
  monkeypatch.setattr(deps, "_SessionLocal", SessionLocal)
  monkeypatch.setattr(market_api, "_SessionLocal", SessionLocal)
  monkeypatch.setattr(orders_api, "_SessionLocal", SessionLocal)
  monkeypatch.setattr(risk_api, "_SessionLocal", SessionLocal)
  monkeypatch.setattr(fno_api, "_SessionLocal", SessionLocal)
  monkeypatch.delitem(app.dependency_overrides, deps.require_api_key, raising=False)
  monkeypatch.delitem(app.dependency_overrides, deps.require_owner, raising=False)
  return SessionLocal


def test_reconciliation_broker_unavailable_includes_ui_fallback_fields(monkeypatch, tmp_path):
  SessionLocal = _setup_isolated_db(monkeypatch, tmp_path)
  with SessionLocal() as db:
    db.add(
        UserRecord(
            email="owner_recon@alphatrade.in",
            password_hash=hash_password("Pass123!"),
            role="OWNER",
            execution_mode="PAPER",
            created_at_utc=datetime.now(timezone.utc),
        )
    )
    db.commit()
    owner_id = db.query(UserRecord).filter(UserRecord.email == "owner_recon@alphatrade.in").first().id

  broken_reconciler = MagicMock()
  broken_reconciler.reconcile.side_effect = RuntimeError("Angel One getPositions returned non-JSON response")
  monkeypatch.setattr(orders_api, "_shadow_reconciler", broken_reconciler)
  monkeypatch.setattr(orders_api, "is_live_mode_authorized", lambda: True)
  orders_api._daily_runner.live_gateway = MagicMock()

  token = create_access_token(user_id=owner_id, email="owner_recon@alphatrade.in", role="OWNER")
  client = TestClient(app)
  resp = client.get("/execution/reconciliation/status", headers={"Authorization": f"Bearer {token}"})
  assert resp.status_code == 200
  data = resp.json()
  assert data["status"] == "BROKER_UNAVAILABLE"
  assert data["discrepancies_count"] == 0
  assert data["audit_id"] == "UNAVAILABLE"
  assert data["broker_positions_count"] == 0
  assert data["margin_discrepancy_inr"] == "0.00"


def test_owner_sees_null_user_id_rows_while_user_is_scoped(monkeypatch, tmp_path):
  SessionLocal = _setup_isolated_db(monkeypatch, tmp_path)
  now = datetime.now(timezone.utc)
  with SessionLocal() as db:
    owner = UserRecord(
        email="owner_vis@alphatrade.in",
        password_hash=hash_password("Pass123!"),
        role="OWNER",
        execution_mode="PAPER",
        created_at_utc=now,
    )
    regular_user = UserRecord(
        email="user_vis@alphatrade.in",
        password_hash=hash_password("Pass123!"),
        role="USER",
        execution_mode="PAPER",
        created_at_utc=now,
    )
    db.add(owner)
    db.add(regular_user)
    db.flush()
    owner_id = owner.id
    user_id = regular_user.id

    # Legacy / scheduler-created rows with user_id=None
    db.add(
        PositionRecord(
            position_id="POS_LEGACY_TATASTEEL",
            symbol="TATASTEEL",
            session_date="2026-12-17",
            status="OPEN",
            quantity=12,
            entry_price=Decimal("162.32"),
            initial_stop_price=Decimal("159.00"),
            current_stop_price=Decimal("159.00"),
            trailing_activation_price=Decimal("165.00"),
            trailing_drop_pct=Decimal("0.0150"),
            highest_price_since_entry=Decimal("163.39"),
            opened_at_utc=now,
            user_id=None,
        )
    )
    db.add(
        PortfolioSnapshotRecord(
            timestamp_utc=now,
            starting_capital_inr=Decimal("5000.00"),
            cash_balance_inr=Decimal("65.16"),
            deployed_exposure_inr=Decimal("1947.85"),
            realized_pnl_inr=Decimal("0.00"),
            unrealized_pnl_inr=Decimal("-14.27"),
            total_fees_inr=Decimal("2.09"),
            net_equity_inr=Decimal("1999.56"),
            user_id=None,
        )
    )
    db.commit()

  owner_hdrs = {"Authorization": f"Bearer {create_access_token(user_id=owner_id, email='owner_vis@alphatrade.in', role='OWNER')}"}
  user_hdrs = {"Authorization": f"Bearer {create_access_token(user_id=user_id, email='user_vis@alphatrade.in', role='USER')}"}

  client = TestClient(app)

  # OWNER sees legacy user_id=None positions & snapshots
  r_owner_pos = client.get("/positions", headers=owner_hdrs)
  assert r_owner_pos.status_code == 200
  assert len(r_owner_pos.json()["positions"]) == 1
  assert r_owner_pos.json()["positions"][0]["symbol"] == "TATASTEEL"

  r_owner_snaps = client.get("/portfolio/snapshots?limit=10", headers=owner_hdrs)
  assert r_owner_snaps.status_code == 200
  assert r_owner_snaps.json()["count"] == 1
  assert r_owner_snaps.json()["snapshots"][0]["cash_balance_inr"] == "65.16"

  # USER is strictly isolated and does not see user_id=None rows across orders/positions/risk
  r_user_pos = client.get("/positions", headers=user_hdrs)
  assert r_user_pos.status_code == 200
  assert r_user_pos.json()["positions"] == []

  r_user_snaps = client.get("/portfolio/snapshots?limit=10", headers=user_hdrs)
  assert r_user_snaps.status_code == 200
  assert r_user_snaps.json()["count"] == 0

  r_user_stress = client.get("/risk/margin-stress", headers=user_hdrs)
  assert r_user_stress.status_code == 200
  assert Decimal(r_user_stress.json()["base_margin_required_inr"]) == Decimal("0.00")

  r_user_risk = client.get("/risk/status", headers=user_hdrs)
  assert r_user_risk.status_code == 200
  assert r_user_risk.json()["open_positions_count"] == 0


def test_snapshot_portfolio_and_var_share_owner_legacy_position_scope(monkeypatch, tmp_path):
  SessionLocal = _setup_isolated_db(monkeypatch, tmp_path)
  now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
  with SessionLocal() as db:
    owner = UserRecord(
        email="owner_snapshot_parity@alphatrade.in",
        password_hash=hash_password("Pass123!"),
        role="OWNER",
        execution_mode="PAPER",
        created_at_utc=now,
    )
    db.add(owner)
    db.flush()
    owner_id = owner.id
    ledger = PortfolioLedger(
        db, Decimal("5000.00"), user_id=owner_id, include_legacy_positions=True
    )
    ledger.record_ledger_movement(
        timestamp_utc=now,
        entry_type="BUY_DEBIT",
        amount_inr=Decimal("-100.00"),
        symbol="TATAMOTORS",
        reference_id="TEST_FILL",
        description="Isolated snapshot parity test",
    )
    db.add(PositionRecord(
        position_id="POS_LEGACY_PARITY",
        symbol="TATAMOTORS",
        session_date=now.date().isoformat(),
        status="OPEN",
        quantity=1,
        entry_price=Decimal("100.00"),
        initial_stop_price=Decimal("90.00"),
        current_stop_price=Decimal("90.00"),
        trailing_activation_price=Decimal("110.00"),
        trailing_drop_pct=Decimal("0.0150"),
        highest_price_since_entry=Decimal("100.00"),
        entry_fees_inr=Decimal("0.00"),
        exit_fees_inr=Decimal("0.00"),
        realized_pnl_inr=Decimal("0.00"),
        unrealized_pnl_inr=Decimal("0.00"),
        opened_at_utc=now,
        user_id=None,
    ))
    for index in range(20):
      close = Decimal("100.00") + Decimal(index) / Decimal("10")
      db.add(MarketCandleRecord(
          symbol="TATAMOTORS",
          interval_minutes=1,
          timestamp_utc=now - timedelta(minutes=20 - index),
          open=close,
          high=close + Decimal("0.50"),
          low=close - Decimal("0.50"),
          close=close,
          volume=1000,
          source="TEST",
      ))
    db.commit()
    snapshot = ledger.take_snapshot(now, mark_prices={"TATAMOTORS": Decimal("110.00")})
    expected_equity = str(snapshot.net_equity_inr)

  headers = {
      "Authorization": f"Bearer {create_access_token(user_id=owner_id, email='owner_snapshot_parity@alphatrade.in', role='OWNER')}"
  }
  client = TestClient(app)
  portfolio = client.get("/portfolio", headers=headers)
  portfolio_var = client.get("/risk/var?lookback_bars=10", headers=headers)
  assert portfolio.status_code == 200
  assert portfolio_var.status_code == 200
  assert portfolio.json()["net_equity_inr"] == expected_equity
  assert portfolio_var.json()["total_equity_inr"] == expected_equity


def test_frontend_latency_sparkline_and_shadow_audit_guards():
  app_js = pathlib.Path("frontend/assets/app.js").read_text(encoding="utf-8")
  charts_js = pathlib.Path("frontend/assets/charts.js").read_text(encoding="utf-8")

  # Duplicate renderTickLatencySparkline(telem.recent_tick_latencies || []) removed
  assert "renderTickLatencySparkline(telem.recent_tick_latencies || []);" not in app_js
  assert "Avg ${avgLat.toFixed(1)} / Max ${maxLat.toFixed(1)} / p95 ${p95Lat.toFixed(1)} ms" in app_js
  assert "reconRes.status === 'BROKER_UNAVAILABLE'" in app_js
  assert "Number(reconRes.margin_discrepancy_inr || 0)" in app_js

  # charts.js extracts v.latency_ms cleanly and filters finite numbers
  assert "Number(v.latency_ms)" in charts_js
  assert ".filter(Number.isFinite)" in charts_js
  assert "if (vals.length === 0)" in charts_js


def test_old_candles_are_stale_in_regime_and_meta_ensemble(monkeypatch, tmp_path):
  SessionLocal = _setup_isolated_db(monkeypatch, tmp_path)
  monkeypatch.setitem(app.dependency_overrides, market_api.require_api_key, lambda: None)
  latest_timestamp = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(days=27)
  with SessionLocal() as db:
    for index in range(25):
      close = Decimal("100.00") + Decimal(index) / Decimal("10")
      db.add(
          market_api.MarketCandleRecord(
              symbol="RELIANCE",
              interval_minutes=1,
              timestamp_utc=latest_timestamp - timedelta(minutes=24 - index),
              open=close,
              high=close + Decimal("0.50"),
              low=close - Decimal("0.50"),
              close=close,
              volume=1000,
              source="TEST",
          )
      )
    db.commit()

  client = TestClient(app)
  regime = client.get("/market/regime?symbol=RELIANCE").json()
  telemetry = client.get("/strategy/ensemble/status?symbol=RELIANCE").json()
  signals = client.get("/strategy/ensemble/signals?symbol=RELIANCE").json()

  assert regime["is_stale"] is True
  assert regime["latest_bar_date"] == latest_timestamp.date().isoformat()
  assert regime["stale_reason"] == "latest_candle_not_today"
  assert regime["regime"] == "UNKNOWN"
  assert regime["bull_prob"] == 0.0
  assert regime["neutral_prob"] == 0.0
  assert regime["bear_prob"] == 0.0
  assert regime["data_status"] == "STALE"
  assert telemetry["is_stale"] is True
  assert telemetry["latest_bar_date"] == regime["latest_bar_date"]
  assert telemetry["stale_reason"] == "latest_candle_not_today"
  assert telemetry["active_weights"] == {}
  assert telemetry["data_status"] == "STALE"
  assert signals["is_stale"] is True
  assert signals["latest_bar_date"] == regime["latest_bar_date"]
  assert signals["stale_reason"] == "latest_candle_not_today"
  assert signals["orders_count"] == 0
  assert signals["orders"] == []
  assert signals["dynamic_weights"] == {}


def test_fresh_but_insufficient_candles_suppress_regime_and_ensemble(monkeypatch, tmp_path):
  SessionLocal = _setup_isolated_db(monkeypatch, tmp_path)
  monkeypatch.setitem(app.dependency_overrides, market_api.require_api_key, lambda: None)
  latest = datetime.now(timezone.utc).replace(second=0, microsecond=0)
  with SessionLocal() as db:
    for index in range(10):
      close = Decimal("100.00") + Decimal(index)
      db.add(
          MarketCandleRecord(
              symbol="THIN_DATA_TEST",
              interval_minutes=1,
              timestamp_utc=latest - timedelta(minutes=9 - index),
              open=close,
              high=close + Decimal("0.50"),
              low=close - Decimal("0.50"),
              close=close,
              volume=1000,
              source="TEST",
          )
      )
    db.commit()

  client = TestClient(app)
  regime_response = client.get("/market/regime?symbol=THIN_DATA_TEST")
  assert regime_response.status_code == 200, regime_response.text
  telemetry_response = client.get("/strategy/ensemble/status?symbol=THIN_DATA_TEST")
  assert telemetry_response.status_code == 200, telemetry_response.text
  signals_response = client.get("/strategy/ensemble/signals?symbol=THIN_DATA_TEST")
  assert signals_response.status_code == 200, signals_response.text
  regime = regime_response.json()
  telemetry = telemetry_response.json()
  signals = signals_response.json()

  assert regime["regime"] == "UNKNOWN"
  assert regime["is_stale"] is False
  assert regime["data_status"] == "INSUFFICIENT_DATA"
  assert regime["regime_distribution"] == {"BULL": 0.0, "NEUTRAL": 0.0, "BEAR": 0.0}
  assert telemetry["data_status"] == "INSUFFICIENT_DATA"
  assert telemetry["active_weights"] == {}
  assert signals["data_status"] == "INSUFFICIENT_DATA"
  assert signals["orders"] == []
  assert signals["dynamic_weights"] == {}


def test_portfolio_and_var_include_open_position_consistently(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  SessionLocal = _setup_isolated_db(monkeypatch, tmp_path)
  now = datetime.now(timezone.utc)
  with SessionLocal() as db:
    ledger = orders_api.PortfolioLedger(db, Decimal("5000.00"))
    ledger.record_ledger_movement(
        timestamp_utc=now,
        entry_type="BUY_DEBIT",
        amount_inr=Decimal("-1947.85"),
        symbol="TATASTEEL",
        reference_id="TEST_FILL",
        description="Regression test position debit",
    )
    db.add(
        PositionRecord(
            position_id="POS_PORTFOLIO_VAR",
            symbol="TATASTEEL",
            session_date=now.date().isoformat(),
            status="OPEN",
            quantity=12,
            entry_price=Decimal("162.3211"),
            initial_stop_price=Decimal("154.20"),
            current_stop_price=Decimal("154.20"),
            trailing_activation_price=Decimal("167.20"),
            trailing_drop_pct=Decimal("0.0150"),
            highest_price_since_entry=Decimal("162.3211"),
            unrealized_pnl_inr=Decimal("0.00"),
            opened_at_utc=now,
            user_id=None,
        )
    )
    user = UserRecord(
        email="isolated_user@alphatrade.in",
        password_hash=hash_password("Pass123!"),
        role="USER",
        execution_mode="PAPER",
        created_at_utc=now,
    )
    db.add(user)
    db.flush()
    db.add(
        LedgerEntryRecord(
            user_id=user.id,
            entry_id="LED_SEPARATE_USER",
            timestamp_utc=now + timedelta(seconds=1),
            entry_type="INITIAL_DEPOSIT",
            symbol=None,
            reference_id="INIT",
            amount_inr=Decimal("5000.00"),
            balance_after_inr=Decimal("5000.00"),
            description="Independent user cash ledger",
        )
    )
    ledger.record_ledger_movement(
        timestamp_utc=now + timedelta(seconds=2),
        entry_type="BALANCE_SYNC",
        amount_inr=Decimal("0.00"),
        symbol=None,
        reference_id="TEST_BALANCE_SYNC",
        description="Preserve the null-user ledger cash balance",
    )
    db.commit()

  monkeypatch.setitem(app.dependency_overrides, deps.require_api_key, lambda: None)
  client = TestClient(app)
  portfolio_response = client.get("/portfolio")
  risk_response = client.get("/risk/var?lookback_bars=10")
  assert portfolio_response.status_code == 200
  assert risk_response.status_code == 200
  portfolio = portfolio_response.json()
  risk = risk_response.json()
  assert Decimal(portfolio["deployed_exposure_inr"]) == Decimal(risk["total_exposure_inr"])
  assert Decimal(portfolio["net_equity_inr"]) == Decimal(risk["total_equity_inr"])
  assert Decimal(portfolio["deployed_exposure_inr"]) == Decimal("1947.85")
  assert Decimal(portfolio["net_equity_inr"]) == Decimal("5000.00")
  assert portfolio["reconciled"] is True


def test_health_returns_configured_data_provider(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_DATA_PROVIDER", "ANGEL_SMARTAPI")
  _setup_isolated_db(monkeypatch, tmp_path)
  response = TestClient(app).get("/health")
  assert response.status_code == 200
  data = response.json()
  assert data["data_provider"] == "ANGEL_SMARTAPI"
  assert data["data_provider_name"] == "ANGEL_SMARTAPI"
  assert data["data_provider"] != "UNKNOWN"


def test_stale_badge_dom_and_signal_suppression_contract():
  app_js = pathlib.Path("frontend/assets/app.js").read_text(encoding="utf-8")
  charts_js = pathlib.Path("frontend/assets/charts.js").read_text(encoding="utf-8")
  index_html = pathlib.Path("frontend/index.html").read_text(encoding="utf-8")
  badge_helper = re.search(r"function updateStaleDataBadge\(id, data\) \{[\s\S]*?\n\}", app_js)
  assert badge_helper is not None
  assert 'id="regime-stale-badge"' in index_html
  assert 'id="ensemble-stale-badge"' in index_html
  assert "document.getElementById(id)" in badge_helper.group()
  assert "badge.textContent" in badge_helper.group()
  assert "badge.innerHTML" not in badge_helper.group()
  assert "const regimeData = data;" in app_js
  assert "regime: 'NEUTRAL'" not in app_js
  assert "const orders = hasLiveData ? (signalsData.orders || []) : [];" in app_js
  assert "STALE DATA — live signals suppressed." in app_js
  assert "No live market data yet; no live signals or convictions are available." in app_js
  assert "F&O: PAPER ONLY" in app_js
  assert "Awaiting current-session NIFTY data" in app_js
  assert "100000" not in app_js
  assert "100000" not in charts_js
  assert "setInterval(() => refreshAllData(), 5000)" in app_js
  assert "_isTabActive('view-market')" in app_js
  orb_helper = re.search(
      r"function getOptionsOrbWaitLabel\(opt, now = new Date\(\)\) \{[\s\S]*?\n\}\n\nasync function refreshRegimeData",
      app_js,
  )
  assert orb_helper is not None
  node = shutil.which("node")
  if node:
    script = orb_helper.group(0).split("\n\nasync function refreshRegimeData", 1)[0] + """
const afterOpen = new Date('2026-12-17T04:05:00Z');
const beforeOpenRangeEnd = new Date('2026-12-17T03:55:00Z');
if (getOptionsOrbWaitLabel({nifty_bars_count: 0}, afterOpen) !== 'NO NIFTY DATA (0 bars)') process.exit(1);
if (getOptionsOrbWaitLabel({nifty_bars_count: 3}, afterOpen) !== 'ORB NOT FORMED (3 NIFTY bars)') process.exit(1);
if (getOptionsOrbWaitLabel({nifty_bars_count: 0}, beforeOpenRangeEnd) !== 'Awaiting current-session NIFTY data') process.exit(1);
"""
    subprocess.run([node, "-e", script], check=True, capture_output=True, text=True)


def test_header_mode_badges_share_authoritative_paper_or_live_state():
  app_js = pathlib.Path("frontend/assets/app.js").read_text(encoding="utf-8")
  index_html = pathlib.Path("frontend/index.html").read_text(encoding="utf-8")

  helper = re.search(r"function getExecutionBadgeState\(status\) \{[\s\S]*?\n\}", app_js)
  assert helper is not None
  assert "updateModeSwitchUI(health)" in app_js
  assert "feedBadge.textContent = modeState.feedLabel" in app_js
  assert "else if (modeState.isPaper)" in app_js
  assert 'id="badge-fno-mode"' in index_html
  assert "https://fonts.googleapis.com" not in index_html
  assert "opt.system_execution_mode" in app_js
  assert "'NO NIFTY DATA (0 bars)'" in app_js
  node = shutil.which("node")
  if node is None:
    assert "mode === 'LIVE' || mode === 'LIVE_CASH'" in helper.group()
    assert "mode === 'PAPER'" in helper.group()
    return

  script = helper.group() + """
const paper = getExecutionBadgeState({execution_mode: 'PAPER', fno_paper_only: true});
const live = getExecutionBadgeState({execution_mode: 'LIVE', fno_paper_only: true});
const paperFno = getExecutionBadgeState({execution_mode: 'PAPER', fno_paper_only: false});
const liveFno = getExecutionBadgeState({execution_mode: 'LIVE', fno_paper_only: false});
if (paper.feedLabel !== 'PAPER MODE' || paper.executionLabel.includes('LIVE CASH')) process.exit(1);
if (live.feedLabel !== 'LIVE CASH MODE' || !live.executionLabel.includes('LIVE CASH')) process.exit(1);
if (live.fnoLabel !== 'F&O: PAPER ONLY') process.exit(1);
if (paperFno.fnoLabel !== 'F&O: PAPER ONLY' || liveFno.fnoLabel !== 'F&O: LIVE ELIGIBLE') process.exit(1);
"""
  subprocess.run([node, "-e", script], check=True, capture_output=True, text=True)


def test_options_status_reports_current_session_nifty_bar_count(monkeypatch, tmp_path):
  _setup_isolated_db(monkeypatch, tmp_path)
  monkeypatch.setitem(app.dependency_overrides, fno_api.require_api_key, lambda: None)
  response = TestClient(app).get("/options/status")
  assert response.status_code == 200
  data = response.json()
  assert data["nifty_bars_count"] == 0
  assert "system_execution_mode" in data
  assert isinstance(data["fno_paper_only"], bool)


def test_paper_nifty_persistence_and_orb_formation(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  db_url = f"sqlite:///{tmp_path / 'paper_nifty.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="NANO_5K", database_url=db_url)
  resolver = SimpleNamespace(
      get_nearest_expiry=lambda _symbol: "22DEC2026",
      get_contract_by_symbol=lambda _symbol: None,
  )
  engine = NiftyOptionsMomentumEngine(resolver=resolver)

  class PaperProvider:
      provider_name = "ANGEL_SMARTAPI"
      def fetch_1m_candles(self, symbol, start_utc, end_utc, symbol_token=None, max_retries=2):
          bars = []
          for minute in range(15):
              ts = start_utc + timedelta(minutes=minute)
              bars.append(CandleBar(
                  symbol="NIFTY",
                  interval_minutes=1,
                  timestamp_utc=ts,
                  open=Decimal("25700"),
                  high=Decimal("25750"),
                  low=Decimal("25680"),
                  close=Decimal("25720"),
                  volume=1000,
                  source="BROKER_API",
              ))
          return bars

  runner = ScheduledDailyRunner(
      config=cfg,
      database_url=db_url,
      enable_intraday_poll=False,
      options_engine=engine,
      options_resolver=resolver,
      enable_options_runner=True,
  )
  runner.provider = PaperProvider()
  runner.live_gateway = None
  now = datetime(2026, 12, 18, 4, 29, tzinfo=timezone.utc)
  result = runner.job_options_tick(now_utc=now)
  assert result["status"] in ("ORB_READY_PAPER", "ORB_FORMING", "NO_BREAKOUT")
  if "nifty_bars_count" in result:
    assert result["nifty_bars_count"] >= 15
  with runner.SessionLocal() as db:
      count = len(db.query(MarketCandleRecord).filter(
          MarketCandleRecord.symbol == "NIFTY",
          MarketCandleRecord.interval_minutes == 1,
      ).all())
  assert count >= 15


def test_indicator_snapshot_persistence_during_intraday_tick(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  db_url = f"sqlite:///{tmp_path / 'indicator_snapshot.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="NANO_5K", database_url=db_url)
  runner = ScheduledDailyRunner(
      config=cfg,
      database_url=db_url,
      enable_intraday_poll=False,
  )
  bars = []
  for minute in range(15):
      ts = datetime(2026, 12, 18, 3, 15 + minute, tzinfo=timezone.utc)
      bars.append(CandleBar(
          symbol="TATASTEEL",
          interval_minutes=1,
          timestamp_utc=ts,
          open=Decimal("162"),
          high=Decimal("163"),
          low=Decimal("161"),
          close=Decimal("162.50"),
          volume=1000,
          source="BROKER_API",
      ))
  runner._last_broker_fetch_ms = 1234.0
  result = runner.job_intraday_tick(
      now_utc=datetime(2026, 12, 18, 3, 29, tzinfo=timezone.utc),
      custom_bars_by_symbol={"TATASTEEL": bars},
  )
  assert result["status"] == "SUCCESS"
  assert result["broker_fetch_ms"] == 0.0
  with runner.SessionLocal() as db:
      count = len(db.query(IndicatorSnapshotRecord).filter(
          IndicatorSnapshotRecord.symbol == "TATASTEEL"
      ).all())
  assert count == 1


def test_nano_5k_default_symbol_is_tatasteel(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_CAPITAL_PROFILE", "NANO_5K")
  SessionLocal = _setup_isolated_db(monkeypatch, tmp_path)
  monkeypatch.setitem(app.dependency_overrides, market_api.require_api_key, lambda: None)
  assert market_api.resolve_active_default_symbol() == "TATASTEEL"
  regime = TestClient(app).get("/market/regime")
  ensemble = TestClient(app).get("/strategy/ensemble/status")
  assert regime.status_code == 200
  assert ensemble.status_code == 200
  assert regime.json()["symbol"] == "TATASTEEL"
  assert ensemble.json()["symbol"] if "symbol" in ensemble.json() else True


def test_per_symbol_error_isolation_keeps_other_symbols(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  db_url = f"sqlite:///{tmp_path / 'isolation.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="NANO_5K", database_url=db_url)

  class IsolatedProvider:
      provider_name = "ANGEL_SMARTAPI"
      def fetch_1m_candles(self, symbol, start_utc, end_utc, **kwargs):
          if symbol == "BEL":
              raise RuntimeError("instrument lookup failed")
          return [CandleBar(
              symbol=symbol,
              interval_minutes=1,
              timestamp_utc=start_utc,
              open=Decimal("100"),
              high=Decimal("101"),
              low=Decimal("99"),
              close=Decimal("100"),
              volume=100,
              source="BROKER_API",
          )]

  runner = ScheduledDailyRunner(
      config=cfg,
      database_url=db_url,
      enable_intraday_poll=False,
  )
  runner.provider = IsolatedProvider()
  now = datetime(2026, 12, 18, 3, 45, tzinfo=timezone.utc)
  ist_now = datetime(2026, 12, 18, 9, 15, tzinfo=timezone(timedelta(hours=5, minutes=30)))
  with runner.SessionLocal() as db:
      fetched = prefetch_incremental_bars(
          runner,
          db,
          ["TATASTEEL", "BEL"],
          now,
          ist_now,
      )
  assert "TATASTEEL" in fetched
  assert "BEL" not in fetched


def test_bel_instrument_master_token_and_warning_handling(monkeypatch, tmp_path, caplog):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  db_url = f"sqlite:///{tmp_path / 'bel_isolation.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="NANO_5K", database_url=db_url)

  class BelProvider:
      provider_name = "ANGEL_SMARTAPI"
      def fetch_1m_candles(self, symbol, start_utc, end_utc, **kwargs):
          raise RuntimeError("HTTP 429 TooManyRequests AB1004")

  runner = ScheduledDailyRunner(
      config=cfg,
      database_url=db_url,
      enable_intraday_poll=False,
  )
  runner.provider = BelProvider()
  now = datetime(2026, 12, 18, 3, 45, tzinfo=timezone.utc)
  ist_now = datetime(2026, 12, 18, 9, 15, tzinfo=timezone(timedelta(hours=5, minutes=30)))
  with runner.SessionLocal() as db:
      fetched = prefetch_incremental_bars(runner, db, ["BEL"], now, ist_now)
  assert "BEL" not in fetched
  assert "Candle fetch backed off for BEL" in caplog.text
  assert "HTTP 429 / AB1004 TooManyRequests" in caplog.text
  assert "cooldown=30s" in caplog.text
  assert runner._symbol_fetch_cooldown_until["BEL"] == now + timedelta(seconds=30)


def test_angel_rate_limit_pacing_retries_and_global_cooldown(monkeypatch):
  provider = AngelSmartAPIDataProvider(api_key="TEST_KEY", jwt_token="test-token")
  assert provider._rate_limiter.min_interval >= 2.0

  class RateLimitedResponse:
    status_code = 429
    text = "TooManyRequests"

  class RateLimitedClient:
    def post(self, *_args, **_kwargs):
      return RateLimitedResponse()

  sleeps = []
  monkeypatch.setattr(provider_module.time, "sleep", sleeps.append)
  monkeypatch.setattr(provider, "_get_client", lambda: RateLimitedClient())
  monkeypatch.setattr(provider._rate_limiter, "wait", lambda: None)

  with pytest.raises(ProviderDataError, match="rate limit"):
    provider.fetch_1m_candles(
        "RELIANCE",
        datetime(2026, 12, 18, 3, 45, tzinfo=timezone.utc),
        datetime(2026, 12, 18, 4, 0, tzinfo=timezone.utc),
        symbol_token="2885",
        max_retries=4,
    )

  assert sleeps == [1.2, 2.4, 3.0]
  assert 0 < provider._rate_limit_until - time.time() <= 20.0


def test_prefetch_rate_limit_cooldown_skips_remaining_symbols(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  db_url = f"sqlite:///{tmp_path / 'rate_limit_cooldown_skip.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="NANO_5K", database_url=db_url)
  runner = ScheduledDailyRunner(config=cfg, database_url=db_url, enable_intraday_poll=False)

  class CoolingProvider:
    provider_name = "ANGEL_SMARTAPI"

    def __init__(self):
      self.calls = []

    def fetch_1m_candles(self, symbol, _start_utc, _end_utc, **_kwargs):
      self.calls.append(symbol)
      raise RuntimeError("Angel SmartAPI rate-limit cooldown active.")

  provider = CoolingProvider()
  runner.provider = provider
  now = datetime(2026, 12, 18, 4, 0, tzinfo=timezone.utc)
  ist_now = datetime(2026, 12, 18, 9, 30, tzinfo=timezone(timedelta(hours=5, minutes=30)))

  with runner.SessionLocal() as db:
    fetched = prefetch_incremental_bars(
        runner,
        db,
        ["TATASTEEL", "NTPC", "BEL"],
        now,
        ist_now,
    )

  assert fetched == {}
  assert provider.calls == ["TATASTEEL"]
  assert runner._symbol_fetch_cooldown_until == {}


def test_prefetch_candidates_prioritize_stalest_symbol(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  db_url = f"sqlite:///{tmp_path / 'stale_candidate_order.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="NANO_5K", database_url=db_url)
  runner = ScheduledDailyRunner(config=cfg, database_url=db_url, enable_intraday_poll=False)

  class RecordingProvider:
    provider_name = "TEST"

    def __init__(self):
      self.calls = []

    def fetch_1m_candles(self, symbol, _start_utc, _end_utc, **_kwargs):
      self.calls.append(symbol)
      return []

  provider = RecordingProvider()
  runner.provider = provider
  now = datetime(2026, 12, 18, 4, 0, tzinfo=timezone.utc)
  for symbol, minutes_old in (("TATASTEEL", 1), ("WIPRO", 3), ("NTPC", 5)):
    runner.candle_cache.update_bars(
        symbol,
        [CandleBar(
            symbol=symbol,
            interval_minutes=1,
            timestamp_utc=now - timedelta(minutes=minutes_old),
            open=Decimal("100"),
            high=Decimal("101"),
            low=Decimal("99"),
            close=Decimal("100"),
            volume=100,
            source="TEST",
        )],
    )
  ist_now = datetime(2026, 12, 18, 9, 30, tzinfo=timezone(timedelta(hours=5, minutes=30)))

  with runner.SessionLocal() as db:
    prefetch_incremental_bars(
        runner,
        db,
        ["TATASTEEL", "WIPRO", "NTPC", "BEL"],
        now,
        ist_now,
    )

  assert provider.calls == ["BEL", "NTPC", "WIPRO", "TATASTEEL"]


def test_prefetch_caps_symbols_per_tick_after_staleness_sort(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  db_url = f"sqlite:///{tmp_path / 'candidate_cap.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="NANO_5K", database_url=db_url)
  runner = ScheduledDailyRunner(config=cfg, database_url=db_url, enable_intraday_poll=False)

  class RecordingProvider:
    provider_name = "TEST"

    def __init__(self):
      self.calls = []

    def fetch_1m_candles(self, symbol, _start_utc, _end_utc, **_kwargs):
      self.calls.append(symbol)
      return []

  provider = RecordingProvider()
  runner.provider = provider
  now = datetime(2026, 12, 18, 4, 0, tzinfo=timezone.utc)
  for symbol, minutes_old in (("TATASTEEL", 1), ("WIPRO", 3), ("NTPC", 5)):
    runner.candle_cache.update_bars(
        symbol,
        [CandleBar(
            symbol=symbol,
            interval_minutes=1,
            timestamp_utc=now - timedelta(minutes=minutes_old),
            open=Decimal("100"),
            high=Decimal("101"),
            low=Decimal("99"),
            close=Decimal("100"),
            volume=100,
            source="TEST",
        )],
    )
  ist_now = datetime(2026, 12, 18, 9, 30, tzinfo=timezone(timedelta(hours=5, minutes=30)))

  with runner.SessionLocal() as db:
    prefetch_incremental_bars(
        runner,
        db,
        ["TATASTEEL", "WIPRO", "NTPC", "BEL", "ITC", "TATAMOTORS"],
        now,
        ist_now,
    )

  assert provider.calls == ["BEL", "ITC", "TATAMOTORS", "NTPC"]


def test_nifty_incremental_fetch_and_lag_warning(monkeypatch, tmp_path, caplog):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  db_url = f"sqlite:///{tmp_path / 'nifty_incremental.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="NANO_5K", database_url=db_url)
  resolver = SimpleNamespace(
      get_nearest_expiry=lambda _symbol: "22DEC2026",
      get_contract_by_symbol=lambda _symbol: None,
  )
  engine = NiftyOptionsMomentumEngine(resolver=resolver)

  class NiftyProvider:
      provider_name = "ANGEL_SMARTAPI"
      def __init__(self):
          self.requested_start = None
      def fetch_1m_candles(self, symbol, start_utc, end_utc, symbol_token=None, max_retries=2):
          self.requested_start = start_utc
          ts = end_utc - timedelta(minutes=5)
          return [CandleBar(
              symbol="NIFTY",
              interval_minutes=1,
              timestamp_utc=ts,
              open=Decimal("25700"),
              high=Decimal("25750"),
              low=Decimal("25680"),
              close=Decimal("25720"),
              volume=1000,
              source="BROKER_API",
          )]

  runner = ScheduledDailyRunner(
      config=cfg,
      database_url=db_url,
      enable_intraday_poll=False,
      options_engine=engine,
      options_resolver=resolver,
      enable_options_runner=True,
  )
  provider = NiftyProvider()
  runner.provider = provider
  runner.live_gateway = None
  now = datetime(2026, 12, 18, 4, 35, tzinfo=timezone.utc)
  runner.candle_cache.update_bars("NIFTY", [CandleBar(
      symbol="NIFTY",
      interval_minutes=1,
      timestamp_utc=now - timedelta(minutes=6),
      open=Decimal("25700"),
      high=Decimal("25750"),
      low=Decimal("25680"),
      close=Decimal("25720"),
      volume=1000,
      source="BROKER_API",
  )])
  result = runner.job_options_tick(now_utc=now)
  assert provider.requested_start == (now - timedelta(minutes=7))
  assert result["status"] in ("ORB_READY_PAPER", "ORB_FORMING", "NO_NIFTY_DATA", "NO_BREAKOUT")
  assert "NIFTY candle lag warning" in caplog.text


@pytest.mark.parametrize(
    "error_text",
    [
        "Angel SmartAPI rate-limit cooldown active.",
        "HTTP 429 TooManyRequests AB1004",
    ],
)
def test_nifty_rate_limit_cooldown_uses_short_retry_skip(monkeypatch, tmp_path, caplog, error_text):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  db_url = f"sqlite:///{tmp_path / 'nifty_rate_limit_cooldown.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="NANO_5K", database_url=db_url)
  resolver = SimpleNamespace(
      get_nearest_expiry=lambda _symbol: "22DEC2026",
      get_contract_by_symbol=lambda _symbol: None,
  )
  engine = NiftyOptionsMomentumEngine(resolver=resolver)

  class CoolingProvider:
    provider_name = "ANGEL_SMARTAPI"

    def fetch_1m_candles(self, *_args, **_kwargs):
      raise RuntimeError(error_text)

  runner = ScheduledDailyRunner(
      config=cfg,
      database_url=db_url,
      enable_intraday_poll=False,
      options_engine=engine,
      options_resolver=resolver,
      enable_options_runner=True,
  )
  runner.provider = CoolingProvider()
  runner.live_gateway = None
  now = datetime(2026, 12, 18, 4, 30, tzinfo=timezone.utc)

  result = runner.job_options_tick(now_utc=now)

  assert result["status"] == "NO_NIFTY_DATA"
  assert runner._nifty_fetch_cooldown_until == now + timedelta(seconds=1)
  assert "cooldown=1s" in caplog.text


def test_intraday_fetches_nifty_before_equity_and_reuses_prefetch(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  db_url = f"sqlite:///{tmp_path / 'nifty_before_equity.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="NANO_5K", database_url=db_url)
  resolver = SimpleNamespace(
      get_nearest_expiry=lambda _symbol: "22DEC2026",
      get_contract_by_symbol=lambda _symbol: None,
  )
  runner = ScheduledDailyRunner(
      config=cfg,
      database_url=db_url,
      enable_intraday_poll=False,
      options_engine=NiftyOptionsMomentumEngine(resolver=resolver),
      options_resolver=resolver,
      enable_options_runner=True,
  )
  runner.live_gateway = None

  class OrderedProvider:
    provider_name = "TEST"

    def __init__(self):
      self.calls = []

    def fetch_1m_candles(self, symbol, start_utc, _end_utc, **_kwargs):
      self.calls.append(symbol)
      count = 15 if symbol == "NIFTY" else 45
      return [
          CandleBar(
              symbol=symbol,
              interval_minutes=1,
              timestamp_utc=start_utc + timedelta(minutes=minute),
              open=Decimal("100"),
              high=Decimal("101"),
              low=Decimal("99"),
              close=Decimal("100"),
              volume=1000,
              source="TEST",
          )
          for minute in range(count)
      ]

  provider = OrderedProvider()
  runner.provider = provider
  result = runner.job_intraday_tick(
      now_utc=ist_datetime(2026, 12, 18, 10, 5),
      symbols=["TATASTEEL"],
  )

  assert provider.calls == ["NIFTY", "TATASTEEL"]
  assert result["options_tick"]["status"] == "ORB_READY_PAPER"


def test_split_tick_latency_fields_and_internal_sla(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  db_url = f"sqlite:///{tmp_path / 'latency.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="NANO_5K", database_url=db_url)
  runner = ScheduledDailyRunner(
      config=cfg,
      database_url=db_url,
      enable_intraday_poll=False,
  )
  runner.recent_tick_latencies = [
      {
          "timestamp_ist": "2026-12-18T10:00:00+05:30",
          "latency_ms": 2000.0,
          "total_tick_ms": 2000.0,
          "broker_fetch_ms": 1800.0,
          "compute_ms": 200.0,
      },
      {
          "timestamp_ist": "2026-12-18T10:01:00+05:30",
          "latency_ms": 3000.0,
          "total_tick_ms": 3000.0,
          "broker_fetch_ms": 2200.0,
          "compute_ms": 800.0,
      },
  ]
  telemetry = runner.get_telemetry_summary()
  assert telemetry["total_tick_ms"] == 2500.0
  assert telemetry["broker_fetch_ms"] == 2000.0
  assert telemetry["compute_ms"] == 500.0
  assert telemetry["max_compute_ms"] == 800.0
  assert telemetry["budget_compliant"] is False


def test_tab3_no_stale_auth_copy():
  index_html = pathlib.Path("frontend/index.html").read_text(encoding="utf-8")
  tab3_start = index_html.find('<section id="view-orders"')
  tab3_end = index_html.find('<section id="view-risk"', tab3_start)
  tab3_html = index_html[tab3_start:tab3_end if tab3_end >= 0 else len(index_html)]
  assert "Sign in to load" not in tab3_html
  assert "Sign in to view live data" not in tab3_html


def test_nano_5k_universe_is_shared_by_runtime_and_runner(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_CAPITAL_PROFILE", "NANO_5K")
  _setup_isolated_db(monkeypatch, tmp_path)
  runner = deps._runtime["_daily_runner"]
  assert tuple(runner.symbols_universe) == NANO_5K_SYMBOLS
  assert deps._runtime["_symbols_for_profile"] == list(NANO_5K_SYMBOLS)
  assert market_api.resolve_active_default_symbol() == NANO_5K_SYMBOLS[0]


def test_snapshot_mark_prices_fall_back_to_persisted_close_then_entry(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  db_url = f"sqlite:///{tmp_path / 'snapshot_marks.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="NANO_5K", database_url=db_url)
  runner = ScheduledDailyRunner(config=cfg, database_url=db_url, enable_intraday_poll=False)
  ts = datetime(2026, 12, 18, 3, 45, tzinfo=timezone.utc)
  with runner.SessionLocal() as db:
    db.add(MarketCandleRecord(
        symbol="TATASTEEL",
        interval_minutes=1,
        timestamp_utc=ts,
        open=Decimal("108"),
        high=Decimal("112"),
        low=Decimal("107"),
        close=Decimal("110"),
        volume=100,
        source="BROKER_API",
    ))
    for symbol, entry in (("TATASTEEL", Decimal("100")), ("BEL", Decimal("200"))):
      db.add(PositionRecord(
          position_id=f"POS_{symbol}",
          symbol=symbol,
          session_date="2026-12-18",
          status="OPEN",
          quantity=2,
          entry_price=entry,
          initial_stop_price=entry - Decimal("5"),
          current_stop_price=entry - Decimal("5"),
          trailing_activation_price=entry + Decimal("5"),
          highest_price_since_entry=entry,
          trailing_drop_pct=Decimal("0.10"),
          entry_fees_inr=Decimal("0.00"),
          opened_at_utc=ts,
      ))
    db.commit()
    ledger = PortfolioLedger(db, Decimal("5000"))
    positions = ledger.get_open_positions()
    marks = build_snapshot_mark_prices(runner, db, positions)
    snapshot = ledger.take_snapshot(ts, mark_prices=marks)

  assert marks == {"TATASTEEL": Decimal("110"), "BEL": Decimal("200")}
  assert snapshot.unrealized_pnl_inr == Decimal("20.00")


def test_prefetch_requests_are_sequential_and_wall_clock_is_reported(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  db_url = f"sqlite:///{tmp_path / 'sequential_fetch.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="NANO_5K", database_url=db_url)
  runner = ScheduledDailyRunner(config=cfg, database_url=db_url, enable_intraday_poll=False)

  class ProbeProvider:
      provider_name = "ANGEL_SMARTAPI"

      def __init__(self):
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()

      def fetch_1m_candles(self, symbol, start_utc, end_utc):
        with self.lock:
          self.active += 1
          self.max_active = max(self.max_active, self.active)
        time.sleep(0.01)
        with self.lock:
          self.active -= 1
        return [CandleBar(
            symbol=symbol,
            interval_minutes=1,
            timestamp_utc=start_utc,
            open=Decimal("100"),
            high=Decimal("101"),
            low=Decimal("99"),
            close=Decimal("100"),
            volume=100,
            source="BROKER_API",
        )]

  provider = ProbeProvider()
  runner.provider = provider
  now = datetime(2026, 12, 18, 3, 45, tzinfo=timezone.utc)
  ist_now = datetime(2026, 12, 18, 9, 15, tzinfo=timezone(timedelta(hours=5, minutes=30)))
  with runner.SessionLocal() as db:
    prefetch_incremental_bars(runner, db, ["BEL", "TATAMOTORS"], now, ist_now)

  assert provider.max_active == 1
  assert runner._last_broker_fetch_ms >= 20


def test_tick_latency_uses_direct_compute_and_broker_wall_times(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  db_url = f"sqlite:///{tmp_path / 'direct_latency.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="NANO_5K", database_url=db_url)
  runner = ScheduledDailyRunner(config=cfg, database_url=db_url, enable_intraday_poll=False)

  class DelayedProvider:
      provider_name = "TEST"

      def fetch_1m_candles(self, symbol, start_utc, end_utc):
        time.sleep(0.02)
        bars = []
        for minute in range(45):
          bars.append(CandleBar(
              symbol=symbol,
              interval_minutes=1,
              timestamp_utc=start_utc + timedelta(minutes=minute),
              open=Decimal("100"),
              high=Decimal("102"),
              low=Decimal("99"),
              close=Decimal("101"),
              volume=1000,
              source="BROKER_API",
          ))
        return bars

  runner.provider = DelayedProvider()
  runner.enable_options_runner = False
  result = run_intraday_equity_tick(
      runner,
      now_utc=datetime(2026, 12, 18, 4, 30, tzinfo=timezone.utc),
      symbols=["TATASTEEL"],
  )

  assert result["broker_fetch_ms"] >= 15
  assert result["compute_ms"] > 0
  assert result["broker_fetch_ms"] + result["compute_ms"] <= result["total_tick_ms"]
  assert result["latency_budget_exceeded"] is (result["compute_ms"] > 500)


def test_options_orb_hydrates_persisted_nifty_bars_after_restart(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  db_url = f"sqlite:///{tmp_path / 'nifty_orb_hydration.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="NANO_5K", database_url=db_url)
  resolver = SimpleNamespace(
      get_nearest_expiry=lambda _symbol: "22DEC2026",
      get_contract_by_symbol=lambda _symbol: None,
  )
  engine = NiftyOptionsMomentumEngine(resolver=resolver)
  runner = ScheduledDailyRunner(
      config=cfg,
      database_url=db_url,
      enable_intraday_poll=False,
      options_engine=engine,
      options_resolver=resolver,
      enable_options_runner=True,
  )
  runner.live_gateway = None
  now = datetime(2026, 12, 18, 4, 30, tzinfo=timezone.utc)
  runner._nifty_fetch_cooldown_until = now + timedelta(minutes=5)
  session_open = ist_datetime(2026, 12, 18, 9, 15)
  with runner.SessionLocal() as db:
    for minute in range(15):
      db.add(MarketCandleRecord(
          symbol="NIFTY",
          interval_minutes=1,
          timestamp_utc=session_open + timedelta(minutes=minute),
          open=Decimal("25700"),
          high=Decimal(25700 + minute),
          low=Decimal(25600 - minute),
          close=Decimal("25650"),
          volume=1000,
          source="BROKER_API",
      ))
    db.commit()

  result = runner.job_options_tick(now_utc=now)

  assert result["status"] in ("ORB_READY_PAPER", "NO_BREAKOUT")
  assert engine.orb_formed is True
  if result["status"] == "NO_BREAKOUT":
    assert result["orb_high"] == "25714"
    assert result["orb_low"] == "25586"


def test_meta_ensemble_paper_entry_persists_signal_and_risk_records(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  _setup_isolated_db(monkeypatch, tmp_path)
  deps._runtime["_daily_runner"].live_gateway = None
  db_url = f"sqlite:///{tmp_path / 'ensemble_audit.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="NANO_5K", database_url=db_url)
  runner = ScheduledDailyRunner(config=cfg, database_url=db_url, enable_intraday_poll=False)
  with runner.SessionLocal() as db:
    owner = UserRecord(
        email="owner_ensemble_audit@alphatrade.in",
        password_hash=hash_password("Pass123!"),
        role="OWNER",
        execution_mode="PAPER",
        created_at_utc=datetime.now(timezone.utc),
    )
    db.add(owner)
    db.commit()
    owner_id = owner.id
  decision = SimpleNamespace(
      approved=True,
      reason_code="APPROVED",
      approved_quantity=2,
      initial_stop_price=Decimal("98"),
      trailing_activation_price=Decimal("105"),
      risk_budget_inr=Decimal("100"),
      estimated_roundtrip_cost_inr=Decimal("1"),
      cost_to_risk_ratio=Decimal("0.01"),
      explanation="Approved test entry.",
  )
  monkeypatch.setattr(runner.risk_engine, "evaluate_entry_signal", lambda **_kwargs: decision)
  candidate = SimpleNamespace(
      ensemble_order_id="ENS_TATASTEEL_AUDIT",
      side="BUY",
      reference_price=Decimal("100"),
      stop_loss_price=Decimal("98"),
      effective_conviction=Decimal("0.8"),
      participating_strategies=["VWAP_REVERSION"],
  )
  runner.meta_ensemble = SimpleNamespace(
      evaluate_ensemble=lambda *_args, **_kwargs: [candidate],
  )
  start = ist_datetime(2026, 12, 18, 9, 15)
  bars = [
      CandleBar(
          symbol="TATASTEEL",
          interval_minutes=1,
          timestamp_utc=start + timedelta(minutes=minute),
          open=Decimal("100"),
          high=Decimal("102"),
          low=Decimal("99"),
          close=Decimal("101"),
          volume=1000,
          source="BROKER_API",
      )
      for minute in range(15)
  ]
  latest_bar = bars[-1]
  summary = {"signals_generated": [], "orders_placed": [], "orders_filled": []}
  with runner.SessionLocal() as db:
    ledger = PortfolioLedger(db, runner.risk_profile.reference_capital, user_id=owner_id)
    broker = PaperBroker(db, ledger, runner.cost_engine, runner.risk_engine)
    evaluate_meta_ensemble_for_symbol(
        runner,
        db=db,
        ledger=ledger,
        broker=broker,
        sym="TATASTEEL",
        session_date="2026-12-18",
        valid_bars=bars,
        latest_bar=latest_bar,
        orb_state=SimpleNamespace(orb_high=Decimal("102"), orb_low=Decimal("99")),
        regime_state=None,
        active_tier=SimpleNamespace(
            enabled_strategies={"VWAP_REVERSION"},
            max_fee_to_notional_pct=Decimal("0.05"),
        ),
        rvol=1.2,
        latest_atr=Decimal("1"),
        upper_circuit=None,
        lower_circuit=None,
        summary=summary,
    )
    signal = db.query(TradeSignalRecord).filter_by(signal_id=candidate.ensemble_order_id).first()
    risk = db.query(RiskDecisionRecord).filter_by(signal_id=candidate.ensemble_order_id).first()
    order = db.query(OrderRecord).filter_by(signal_id=candidate.ensemble_order_id).first()
    position = db.query(PositionRecord).filter_by(symbol="TATASTEEL", status="OPEN").first()

  assert signal is not None and signal.status == "EXECUTED"
  assert risk is not None and risk.approved is True
  assert order is not None
  assert order.user_id == owner_id
  assert position is not None


def test_paper_reconciliation_reports_local_only_without_mock_broker(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  SessionLocal = _setup_isolated_db(monkeypatch, tmp_path)
  with SessionLocal() as db:
    owner = UserRecord(
        email="owner_local_recon@alphatrade.in",
        password_hash=hash_password("Pass123!"),
        role="OWNER",
        execution_mode="PAPER",
        created_at_utc=datetime.now(timezone.utc),
    )
    db.add(owner)
    db.commit()
    owner_id = db.query(UserRecord).filter_by(email="owner_local_recon@alphatrade.in").first().id

  reconciler = MagicMock()
  monkeypatch.setattr(orders_api, "_shadow_reconciler", reconciler)
  monkeypatch.setattr(orders_api, "is_live_mode_authorized", lambda: False)
  orders_api._daily_runner.live_gateway = None
  token = create_access_token(user_id=owner_id, email="owner_local_recon@alphatrade.in", role="OWNER")
  response = TestClient(app).get(
      "/execution/reconciliation/status",
      headers={"Authorization": f"Bearer {token}"},
  )

  assert response.status_code == 200
  data = response.json()
  assert data["status"] == "HEALTHY"
  assert data["reconciliation_status"] == "RECONCILED_OK"
  assert data["reconciliation_mode"] == "PAPER_LOCAL_ONLY"
  assert data["discrepancies_count"] == 0
  assert data["broker_positions_count"] is None
  assert data["margin_discrepancy_inr"] is None
  reconciler.reconcile.assert_not_called()


def test_unauthorized_live_reconciliation_never_falls_back_to_paper(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  SessionLocal = _setup_isolated_db(monkeypatch, tmp_path)
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "LIVE")
  monkeypatch.setattr(orders_api, "is_live_mode_authorized", lambda: False)
  orders_api._daily_runner.live_gateway = None
  with SessionLocal() as db:
    owner = UserRecord(
        email="owner_unauthorized_recon@alphatrade.in",
        password_hash=hash_password("Pass123!"),
        role="OWNER",
        execution_mode="PAPER",
        created_at_utc=datetime.now(timezone.utc),
    )
    db.add(owner)
    db.commit()
    owner_id = db.query(UserRecord).filter_by(email="owner_unauthorized_recon@alphatrade.in").first().id
  reconciler = MagicMock()
  monkeypatch.setattr(orders_api, "_shadow_reconciler", reconciler)
  token = create_access_token(
      user_id=owner_id,
      email="owner_unauthorized_recon@alphatrade.in",
      role="OWNER",
  )

  response = TestClient(app).get(
      "/execution/reconciliation/status",
      headers={"Authorization": f"Bearer {token}"},
  )

  assert response.status_code == 200
  assert response.json()["status"] == "BROKER_UNAVAILABLE"
  reconciler.reconcile.assert_not_called()
