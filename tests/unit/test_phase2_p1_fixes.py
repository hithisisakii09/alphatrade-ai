"""Unit tests verifying Phase 2 (P1) live execution, accounting, reconciler, and ops fixes."""

from datetime import datetime, timezone
from decimal import Decimal
import json
import logging
import os
from unittest.mock import MagicMock, patch

from app.core.clock import ist_datetime
from app.core.config import load_app_config
from app.core.database import PositionRecord, init_db
from app.core.execution_guard import assert_safe_execution_mode
from app.core.money import round_to_tick
from app.execution.costs import NSECostEngine
from app.execution.gateway import (
    BrokerMarginInfo,
    BrokerOrderRequest,
    BrokerPosition,
    LiveAngelSmartAPIGateway,
    PaperBrokerGateway,
    SmartOrderRouter,
)
from app.execution.paper_broker import PaperBroker
from app.execution.shadow_reconciler import RealTimeShadowReconciler
from app.portfolio.ledger import PortfolioLedger
from app.risk.engine import RiskEngine
from app.services.notifications import WebhookNotificationService
from app.services.watchdog import FeedWatchdog
from app.strategy.options_momentum import OptionPositionTracker


def _make_memory_session():
  _conn, SessionLocal = init_db("sqlite:///:memory:")
  return SessionLocal()


def _make_risk_and_cost():
  cfg = load_app_config()
  prof = cfg.strategy.risk_profiles[cfg.active_risk_profile]
  cost_prof = next(iter(cfg.costs.values()))
  cost = NSECostEngine(cost_prof)
  return cost, RiskEngine(prof, cost)


def test_assert_safe_execution_mode_paper_ignores_live_env_vars(monkeypatch):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "LIVE")
  monkeypatch.setenv("ALPHATRADE_LIVE_CONFIRMATION", "I_ACCEPT_FINANCIAL_RISK")
  assert assert_safe_execution_mode("PAPER") == "PAPER"


def test_live_gateway_market_slm_payloads_and_find_budget_fail_closed(monkeypatch):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "LIVE")
  monkeypatch.setenv("ALPHATRADE_LIVE_CONFIRMATION", "I_ACCEPT_FINANCIAL_RISK")

  captured_payloads = []

  def fake_post(url, json=None, headers=None):
    captured_payloads.append(json)
    resp = MagicMock()
    resp.status_code = 200
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {"status": True, "data": {"orderid": "ORD123"}}
    return resp

  mock_client = MagicMock()
  mock_client.post.side_effect = fake_post

  gw = LiveAngelSmartAPIGateway(
      api_key="k",
      client_code="c",
      password="1234",
      totp_secret="JBSWY3DPEHPK3PXP",
      http_client=mock_client,
  )
  gw._connected = True
  gw.jwt_token = "jwt-tok"
  gw._get_client = MagicMock(return_value=mock_client)
  gw.get_order_status = MagicMock(return_value=None)

  mkt_req = BrokerOrderRequest(
      symbol="SBIN",
      side="BUY",
      quantity=1,
      order_type="MARKET",
      price=Decimal("800.00"),
      exchange="NSE",
  )
  gw._place_order_once(mkt_req)
  assert captured_payloads[0]["ordertype"] == "MARKET"
  assert captured_payloads[0]["price"] == "0"
  assert captured_payloads[0]["variety"] == "NORMAL"

  slm_req = BrokerOrderRequest(
      symbol="SBIN",
      side="SELL",
      quantity=1,
      order_type="SL-M",
      trigger_price=Decimal("780.00"),
      exchange="NSE",
  )
  gw._place_order_once(slm_req)
  assert captured_payloads[1]["ordertype"] == "STOPLOSS_MARKET"
  assert captured_payloads[1]["variety"] == "STOPLOSS"
  assert captured_payloads[1]["triggerprice"] == "780.00"
  assert captured_payloads[1]["price"] == "0"

  # find_budget_option must fail closed (never return fake token 64413)
  mock_resolver = MagicMock()
  mock_resolver._contracts = []
  mock_resolver.get_nearest_expiry.return_value = "26NOV2026"
  contract, ltp = gw.find_budget_option(
      resolver=mock_resolver,
      available_cash=Decimal("1000.00"),
      spot=Decimal("24500.00"),
      option_type="CE",
  )
  assert contract is None
  assert ltp == Decimal("0.00")


def test_smart_order_router_refuses_paper_to_live_failover(monkeypatch):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "LIVE")
  monkeypatch.setenv("ALPHATRADE_LIVE_CONFIRMATION", "I_ACCEPT_FINANCIAL_RISK")

  sor = SmartOrderRouter(default_gateway="PAPER_INTERNAL")
  paper_gw = PaperBrokerGateway()
  paper_gw._connected = False  # disconnected paper gateway
  live_gw = LiveAngelSmartAPIGateway(
      api_key="k",
      client_code="c",
      password="1234",
      totp_secret="JBSWY3DPEHPK3PXP",
  )
  live_gw._connected = True
  sor.register_gateway(paper_gw)
  sor.register_gateway(live_gw)

  req = BrokerOrderRequest(symbol="SBIN", side="BUY", quantity=1, price=Decimal("800.00"))
  try:
    sor.route_order(req, preferred_gateway="PAPER_INTERNAL")
    raise AssertionError("Expected RuntimeError when no PAPER gateway is connected")
  except RuntimeError as exc:
    assert "No connected broker gateways" in str(exc)


def test_paper_gateway_and_shadow_reconciler_handle_list_and_short_positions():
  db = _make_memory_session()
  ledger = PortfolioLedger(db, starting_capital_inr=Decimal("10000.00"))
  now = datetime.now(timezone.utc)
  ledger.get_cash_balance()
  pos = PositionRecord(
      position_id="POS_1",
      symbol="SBIN",
      session_date="2026-11-11",
      status="OPEN",
      quantity=2,
      entry_price=Decimal("800.00"),
      initial_stop_price=Decimal("760.00"),
      current_stop_price=Decimal("760.00"),
      trailing_activation_price=Decimal("840.00"),
      trailing_activated=False,
      highest_price_since_entry=Decimal("800.00"),
      trailing_drop_pct=Decimal("0.05"),
      opened_at_utc=now,
  )
  db.add(pos)
  db.flush()
  ledger.register_open_position(pos)

  paper_gw = PaperBrokerGateway(ledger=ledger)
  gw_positions = paper_gw.get_positions()
  assert len(gw_positions) == 1
  assert gw_positions[0].symbol == "SBIN"
  assert gw_positions[0].quantity == 2

  mock_broker = MagicMock()
  mock_broker.get_positions.return_value = [
      BrokerPosition(
          symbol="SBIN",
          quantity=2,
          average_price=Decimal("800.00"),
          current_price=Decimal("805.00"),
          unrealized_pnl=Decimal("10.00"),
      ),
      BrokerPosition(
          symbol="RELIANCE",
          quantity=-5,
          average_price=Decimal("1300.00"),
          current_price=Decimal("1305.00"),
          unrealized_pnl=Decimal("-25.00"),
      ),
  ]
  mock_broker.get_margins.return_value = BrokerMarginInfo(
      available_cash=Decimal("9000.00"),
      used_margin=Decimal("320.00"),
      total_equity=Decimal("9320.00"),
  )
  _, risk_engine = _make_risk_and_cost()
  reconciler = RealTimeShadowReconciler(gateway=mock_broker, ledger=ledger, risk_engine=risk_engine)
  report = reconciler.reconcile()
  assert any(
      d.discrepancy_type == "ORPHAN_BROKER_POSITION" and d.symbol == "RELIANCE"
      for d in report.discrepancies
  )
  assert report.kill_switch_triggered is True


def test_partial_sell_fill_leaves_position_open_then_second_fill_closes():
  db = _make_memory_session()
  ledger = PortfolioLedger(db, starting_capital_inr=Decimal("50000.00"))
  now = datetime.now(timezone.utc)
  ledger.get_cash_balance()
  cost_engine, risk_engine = _make_risk_and_cost()
  broker = PaperBroker(db, ledger, cost_engine, risk_engine)

  buy_ord, _ = broker.submit_order(
      idempotency_key="BUY_PART_1",
      symbol="INFY",
      session_date="2026-11-11",
      side="BUY",
      quantity=10,
      reference_price=Decimal("1500.00"),
      timestamp_utc=now,
  )
  broker.execute_fill_on_bar(buy_ord, bar_open_price=Decimal("1500.00"), timestamp_utc=now)
  assert ledger.get_open_position_by_symbol("INFY").quantity == 10

  sell_ord, _ = broker.submit_order(
      idempotency_key="SELL_PART_1",
      symbol="INFY",
      session_date="2026-11-11",
      side="SELL",
      quantity=10,
      reference_price=Decimal("1520.00"),
      timestamp_utc=now,
  )
  broker.execute_fill_on_bar(sell_ord, bar_open_price=Decimal("1520.00"), timestamp_utc=now, fill_qty=4)
  pos_mid = ledger.get_open_position_by_symbol("INFY")
  assert pos_mid is not None
  assert pos_mid.status == "OPEN"
  assert pos_mid.quantity == 6

  broker.execute_fill_on_bar(sell_ord, bar_open_price=Decimal("1525.00"), timestamp_utc=now, fill_qty=6)
  assert ledger.get_open_position_by_symbol("INFY") is None
  closed = db.query(PositionRecord).filter(PositionRecord.symbol == "INFY").first()
  assert closed.status == "CLOSED"
  assert closed.quantity == 6


def test_options_momentum_uses_round_to_tick():
  tracker = OptionPositionTracker(
      position_id="OPT_1",
      symbol="NIFTY26NOV2624500CE",
      token="12345",
      option_type="CE",
      strike=Decimal("24500"),
      expiry="26NOV2026",
      quantity=65,
      entry_price=Decimal("10.10"),
      entry_time=datetime.now(timezone.utc),
  )
  assert tracker.initial_stop_price == round_to_tick(Decimal("10.10") * Decimal("0.75"), Decimal("0.05"))
  assert tracker.target_price_1 == round_to_tick(Decimal("10.10") * Decimal("1.50"), Decimal("0.05"))
  assert tracker.trailing_activation_price == round_to_tick(Decimal("10.10") * Decimal("1.30"), Decimal("0.05"))


def test_ledger_take_snapshot_does_not_double_deduct_entry_fees():
  db = _make_memory_session()
  start_cap = Decimal("20000.00")
  ledger = PortfolioLedger(db, starting_capital_inr=start_cap)
  now = datetime.now(timezone.utc)
  ledger.get_cash_balance()
  cost_engine, risk_engine = _make_risk_and_cost()
  broker = PaperBroker(db, ledger, cost_engine, risk_engine)

  buy_ord, _ = broker.submit_order(
      idempotency_key="BUY_SNAP_1",
      symbol="SBIN",
      session_date="2026-11-11",
      side="BUY",
      quantity=10,
      reference_price=Decimal("800.00"),
      timestamp_utc=now,
  )
  fill = broker.execute_fill_on_bar(buy_ord, bar_open_price=Decimal("800.00"), timestamp_utc=now)
  snap = ledger.take_snapshot(now, mark_prices={"SBIN": fill.fill_price})
  expected_equity = start_cap - fill.total_fees_inr
  assert snap.net_equity_inr == expected_equity


def test_feed_watchdog_does_not_false_trip_at_091501_ist():
  wd = FeedWatchdog(staleness_threshold_seconds=180)
  # Started pre-open at 08:50 IST on a trading Wednesday (2026-11-11)
  wd.record_tick(ist_datetime(2026, 11, 11, 8, 50, 0))
  health = wd.check_health(ist_datetime(2026, 11, 11, 9, 15, 1))
  assert health["status"] == "HEALTHY"
  assert health["is_healthy"] is True
  assert wd.is_stalled is False


def test_notifications_redacts_telegram_token_in_exception_logs(caplog):
  secret_token = "123456789:ABCdefGHIjklMNOpqrsTUVwxyz"
  svc = WebhookNotificationService(telegram_bot_token=secret_token, telegram_chat_id="999")
  with patch("app.services.notifications.httpx.Client") as mock_client_cls:
    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.post.side_effect = RuntimeError(f"Connection failed for https://api.telegram.org/bot{secret_token}/sendMessage")
    mock_client_cls.return_value = mock_client

    with caplog.at_level(logging.WARNING):
      res = svc.send_message_sync("hello")
      assert res["telegram"] is False

  assert secret_token not in caplog.text
  assert "[REDACTED]" in caplog.text
