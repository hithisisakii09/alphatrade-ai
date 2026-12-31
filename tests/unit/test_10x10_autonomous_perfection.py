"""Unit tests for the final 10/10 autonomous-trading perfection fixes."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

from app.core.clock import ist_datetime, to_ist
from app.core.config import load_app_config
from app.core.database import MarketCandleRecord, UserRecord
from app.data.models import CandleBar
from app.execution.costs import NSECostEngine
from app.execution.gateway import BrokerOrderResponse
from app.services.daily_runner import ScheduledDailyRunner
from app.strategy.options_momentum import NiftyOptionsMomentumEngine, OptionPositionTracker


def test_etf_live_rebalance_uses_is_connected_method(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "LIVE")
  monkeypatch.setenv("ALPHATRADE_LIVE_CONFIRMATION", "I_ACCEPT_FINANCIAL_RISK")

  db_url = f"sqlite:///{tmp_path / 'etf_live.db'}"
  cfg = load_app_config(execution_mode="LIVE", risk_profile_name="STANDARD_RESEARCH_100K", database_url=db_url)

  live_orders = []

  class FakeLiveGateway:
    name = "FAKE_LIVE"

    def is_connected(self):
      return True

    def place_order(self, req):
      live_orders.append(req)
      return BrokerOrderResponse(
          broker_order_id="LIVE_ETF_1",
          client_order_id=req.idempotency_key,
          symbol=req.symbol,
          side=req.side,
          quantity=req.quantity,
          filled_quantity=req.quantity,
          average_price=req.price,
          status="FILLED",
          rejection_reason=None,
          timestamp_utc=datetime.now(timezone.utc),
      )

  runner = ScheduledDailyRunner(config=cfg, auto_start=False)
  runner.live_gateway = FakeLiveGateway()
  runner.pending_etf_action = {
      "action": "BUY",
      "symbol": "NIFTYBEES",
      "target_weight": "1.00",
      "reason": "MONTHLY_REBALANCE_BUY_NIFTYBEES",
      "session_date": "2026-11-10",
  }

  res = runner.execute_pending_etf_action(
      now_utc=ist_datetime(2026, 11, 10, 9, 16),
      open_prices={"NIFTYBEES": Decimal("250.00")},
  )
  assert res["status"] == "EXECUTED"
  assert len(live_orders) == 1
  assert live_orders[0].symbol == "NIFTYBEES"
  assert live_orders[0].side == "BUY"


def test_builder_tier_blocks_live_options_without_options_momentum(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "LIVE")
  monkeypatch.setenv("ALPHATRADE_LIVE_CONFIRMATION", "I_ACCEPT_FINANCIAL_RISK")
  monkeypatch.setenv("ALPHATRADE_FNO_PAPER_ONLY", "false")

  db_url = f"sqlite:///{tmp_path / 'builder_opt.db'}"
  cfg = load_app_config(execution_mode="LIVE", risk_profile_name="STANDARD_RESEARCH_100K", database_url=db_url)

  fake_gw = SimpleNamespace(
      fno_paper_mode_only=False,
      get_margins=lambda: SimpleNamespace(available_cash=Decimal("12000.00")),
  )
  runner = ScheduledDailyRunner(
      config=cfg,
      auto_start=False,
      options_engine=NiftyOptionsMomentumEngine(),
      options_resolver=SimpleNamespace(get_nearest_expiry=lambda u: "01DEC2026"),
      enable_options_runner=True,
  )
  runner.live_gateway = fake_gw

  res = runner._job_options_tick_locked(now_utc=ist_datetime(2026, 11, 10, 9, 40))
  assert res["status"] == "FNO_BLOCKED_BY_CAPITAL_TIER"
  assert res["tier"] == "BUILDER_5K_20K"


def test_option_exit_dispatches_market_order(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")

  db_url = f"sqlite:///{tmp_path / 'opt_exit_mkt.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="GROWTH_20K", database_url=db_url)

  sent_reqs = []

  class FakeGw:
    def place_order(self, req):
      sent_reqs.append(req)
      return BrokerOrderResponse(
          broker_order_id="OPT_EXIT_1",
          client_order_id=req.idempotency_key,
          symbol=req.symbol,
          side=req.side,
          quantity=req.quantity,
          filled_quantity=req.quantity,
          average_price=req.price,
          status="FILLED",
          rejection_reason=None,
          timestamp_utc=datetime.now(timezone.utc),
      )

  runner = ScheduledDailyRunner(
      config=cfg,
      auto_start=False,
      options_engine=NiftyOptionsMomentumEngine(),
      options_resolver=SimpleNamespace(get_nearest_expiry=lambda u: "01DEC2026"),
      enable_options_runner=True,
  )
  runner.live_gateway = FakeGw()

  with runner.SessionLocal() as db:
    db.add(UserRecord(
        email="owner@example.test",
        password_hash="test",
        role="OWNER",
        execution_mode="PAPER",
        created_at_utc=datetime.now(timezone.utc),
    ))
    db.commit()

  ts = ist_datetime(2026, 11, 10, 10, 0)
  tracker = OptionPositionTracker(
      position_id="POS_OPT_1",
      symbol="NIFTY01DEC2624000CE",
      token="99001",
      option_type="CE",
      strike=Decimal("24000"),
      expiry="01DEC2026",
      quantity=65,
      entry_price=Decimal("100.00"),
      entry_time=ts - timedelta(minutes=10),
      initial_stop_price=Decimal("80.00"),
      current_stop_price=Decimal("80.00"),
      trailing_activation_price=Decimal("115.00"),
      trailing_activated=False,
      highest_price_since_entry=Decimal("102.00"),
  )
  runner.options_engine.active_position = tracker

  res = runner._manage_open_option_position(
      tracker,
      ts=ts,
      dt_ist=ts,
      session_date="2026-11-10",
      option_ltp_override=Decimal("78.00"),
  )
  assert res["status"] == "CLOSED"
  assert len(sent_reqs) == 1
  assert sent_reqs[0].order_type == "MARKET"
  assert sent_reqs[0].side == "SELL"


def test_fno_option_roundtrip_cost_includes_flat_brokerage_and_sell_stt():
  cfg = load_app_config(execution_mode="PAPER")
  engine = NSECostEngine(cfg.costs[cfg.active_cost_profile])
  # 65 qty * Rs. 10 = Rs. 650 notional; flat Rs. 20/leg brokerage alone = Rs. 40 (> 6% of notional)
  cost = engine.estimate_fno_option_roundtrip_cost(65, Decimal("10.00"))
  assert cost > Decimal("45.00")


def test_intraday_tick_computes_nifty_bearish_and_historical_rvol(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")

  db_url = f"sqlite:///{tmp_path / 'nifty_rvol.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="STANDARD_RESEARCH_100K", database_url=db_url)
  runner = ScheduledDailyRunner(config=cfg, auto_start=False, symbols_universe=["RELIANCE"])

  # Seed prior-session historical candles in DB for RELIANCE
  prev_start = ist_datetime(2026, 11, 9, 9, 15)
  with runner.SessionLocal() as db:
    for i in range(20):
      db.add(
          MarketCandleRecord(
              symbol="RELIANCE",
              interval_minutes=1,
              timestamp_utc=prev_start + timedelta(minutes=i),
              open=Decimal("1250.00"),
              high=Decimal("1255.00"),
              low=Decimal("1248.00"),
              close=Decimal("1252.00"),
              volume=5000,
              source="TEST",
          )
      )
    db.commit()

    baselines = runner._get_historical_rvol_baselines(
        db,
        symbol="RELIANCE",
        session_date="2026-11-10",
        ist_time=to_ist(ist_datetime(2026, 11, 10, 9, 34)).time(),
    )
    assert baselines == [100000]  # 20 bars * 5000
    assert runner._get_historical_rvol_baselines(
        db,
        symbol="TATASTEEL",
        session_date="2026-11-10",
        ist_time=to_ist(ist_datetime(2026, 11, 10, 9, 34)).time(),
    ) == []

  # Build strongly bearish NIFTY bars (09:15-09:29 ORB low 24000, final close 23900 < VWAP and < ORB low)
  today_start = ist_datetime(2026, 11, 10, 9, 15)
  nifty_bars = []
  for i in range(20):
    ts = today_start + timedelta(minutes=i)
    if i < 15:
      o, h, l, c = Decimal("24020"), Decimal("24050"), Decimal("24000"), Decimal("24010")
    else:
      o, h, l, c = Decimal("23950"), Decimal("23960"), Decimal("23890"), Decimal("23900")
    nifty_bars.append(
        CandleBar(
            symbol="NIFTY",
            interval_minutes=1,
            timestamp_utc=ts,
            open=o,
            high=h,
            low=l,
            close=c,
            volume=1000,
            source="TEST",
        )
    )
  assert runner._is_nifty_bearish_for_tick({"NIFTY": nifty_bars}) is True
