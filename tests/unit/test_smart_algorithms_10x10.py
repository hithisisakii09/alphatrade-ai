"""Tests for Phase 5 smart algorithms 10/10 upgrades and CapitalTierRouter."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import MagicMock

from app.core.clock import ist_datetime
from app.core.config import load_app_config
from app.data.instruments import InstrumentRegistry
from app.data.models import CandleBar
from app.data.option_chain import OptionContract
from app.execution.costs import NSECostEngine
from app.market.indicators import OpeningRangeState
from app.risk.engine import RiskEngine
from app.services.capital_router import CapitalTierRouter
from app.services.daily_runner import ScheduledDailyRunner
from app.strategy.ensemble.stat_arb import PairsSpreadReversionStrategy
from app.strategy.options_momentum import NiftyOptionsMomentumEngine
from app.strategy.orb.engine import ORBStrategyEngine


def test_capital_tier_router_selects_and_locks_daily_tiers(monkeypatch):
  monkeypatch.setenv("ALPHATRADE_FNO_PAPER_ONLY", "false")
  worm = MagicMock()
  router = CapitalTierRouter(worm_logger=worm)

  t_morning = ist_datetime(2026, 11, 11, 9, 10)
  d_micro = router.evaluate_and_lock(Decimal("3500.00"), now_utc=t_morning)
  assert d_micro.tier_name == "MICRO_UNDER_5K"
  assert d_micro.fno_paper_only is True
  assert "ORB_V2" in d_micro.enabled_strategies
  assert "ETF_DUAL_MOMENTUM" in d_micro.enabled_strategies
  assert d_micro.max_fee_to_notional_pct == Decimal("0.0200")
  worm.append_entry.assert_called_once()

  # Locked for the session date even if cash changes mid-day
  d_same = router.evaluate_and_lock(Decimal("60000.00"), now_utc=ist_datetime(2026, 11, 11, 11, 0))
  assert d_same.tier_name == "MICRO_UNDER_5K"

  # Next sessions unlock higher tiers
  d_builder = router.evaluate_and_lock(Decimal("12000.00"), now_utc=ist_datetime(2026, 11, 12, 9, 10))
  assert d_builder.tier_name == "BUILDER_5K_20K"
  assert "VWAP_REVERSION" in d_builder.enabled_strategies

  d_growth = router.evaluate_and_lock(Decimal("25000.00"), now_utc=ist_datetime(2026, 11, 13, 9, 10))
  assert d_growth.tier_name == "GROWTH_20K"
  assert d_growth.fno_paper_only is False
  assert d_growth.high_delta_options_allowed is True
  assert "META_ENSEMBLE" in d_growth.enabled_strategies

  d_full = router.evaluate_and_lock(Decimal("75000.00"), now_utc=ist_datetime(2026, 11, 14, 9, 10))
  assert d_full.tier_name == "FULL_SUITE_50K"
  assert d_full.stat_arb_allowed is True
  assert "STAT_ARB" in d_full.enabled_strategies


def test_options_momentum_regime_expiry_spread_fee_and_high_delta():
  resolver = MagicMock()
  atm_contract = OptionContract(
      symbol="NIFTY12NOV2624000CE",
      token="10001",
      name="NIFTY",
      expiry="12NOV2026",
      strike=Decimal("24000"),
      option_type="CE",
      lotsize=65,
      tick_size=Decimal("0.05"),
  )
  otm_contract = OptionContract(
      symbol="NIFTY12NOV2624050CE",
      token="10002",
      name="NIFTY",
      expiry="12NOV2026",
      strike=Decimal("24050"),
      option_type="CE",
      lotsize=65,
      tick_size=Decimal("0.05"),
  )

  def _resolve(underlying, option_type, spot_price, offset_strikes=1):
    return atm_contract if offset_strikes == 0 else otm_contract

  resolver.resolve_strike.side_effect = _resolve
  engine = NiftyOptionsMomentumEngine(
      resolver=resolver,
      max_budget_per_trade_inr=Decimal("25000.00"),
      max_risk_per_trade_inr=Decimal("6250.00"),
  )
  engine.orb_formed = True
  engine.orb_high = Decimal("24000.00")
  engine.orb_low = Decimal("23900.00")

  ts_1030 = ist_datetime(2026, 11, 11, 10, 30)
  ts_1345 = ist_datetime(2026, 11, 11, 13, 45)

  # 1. CHOPPY regime blocked
  assert engine.evaluate_breakout(
      Decimal("24020"), Decimal("24020"), 1.5, ts_1030, regime_label="CHOPPY"
  ) is None

  # 2. Expiry-day post 13:30 IST blocked
  assert engine.evaluate_breakout(
      Decimal("24020"), Decimal("24020"), 1.5, ts_1345, is_expiry_day=True
  ) is None

  # 3. Wide spread > 1.5% blocked
  assert engine.evaluate_breakout(
      Decimal("24020"), Decimal("24020"), 1.5, ts_1030, spread_pct=Decimal("0.020")
  ) is None

  # 4. High fee-to-notional > 1.5% blocked
  assert engine.evaluate_breakout(
      Decimal("24020"), Decimal("24020"), 1.5, ts_1030,
      option_ltp=Decimal("45.00"), available_cash=Decimal("25000.00"),
      estimated_roundtrip_fee_inr=Decimal("400.00"),  # 400 / 20475 = 1.95% > 1.5%
  ) is None

  # 5. >= 20k selects ATM (offset_strikes=0) high-delta strike
  req = engine.evaluate_breakout(
      Decimal("24020"), Decimal("24020"), 1.5, ts_1030,
      option_ltp=Decimal("45.00"), available_cash=Decimal("25000.00"),
      spread_pct=Decimal("0.005"), estimated_roundtrip_fee_inr=Decimal("30.00"),
  )
  assert req is not None
  assert req.symbol == "NIFTY12NOV2624000CE"


def test_orb_midday_chop_exclusion_and_risk_fee_ratio_guard():
  cfg = load_app_config(risk_profile_name="MICRO_UNDER_5K", database_url="sqlite:///:memory:")
  assert cfg.strategy.risk_profiles["MICRO_UNDER_5K"].exclude_midday_chop is True
  assert cfg.strategy.risk_profiles["GROWTH_20K"].exclude_midday_chop is True

  registry = InstrumentRegistry()
  orb_engine = ORBStrategyEngine(cfg.strategy, registry, exclude_midday_chop=True)
  orb_state = OpeningRangeState(
      symbol="TATASTEEL",
      session_date="2026-11-11",
      orb_high=Decimal("150.00"),
      orb_low=Decimal("148.00"),
      orb_volume=50000,
      is_complete=True,
  )
  bar_chop = CandleBar(
      symbol="TATASTEEL",
      interval_minutes=5,
      timestamp_utc=ist_datetime(2026, 11, 11, 12, 15),
      open=Decimal("150.10"),
      high=Decimal("151.00"),
      low=Decimal("150.00"),
      close=Decimal("150.80"),
      volume=50000,
      source="TEST",
  )
  sig = orb_engine.evaluate_5m_bar(
      bar_chop, orb_state, vwap=Decimal("149.50"), rvol=Decimal("2.0"),
      estimated_spread_pct=Decimal("0.0005"), prev_daily_close=Decimal("149.00"),
  )
  assert sig.triggered is False
  assert sig.rejection_reason == "MIDDAY_CHOP_EXCLUDED"

  # RiskEngine max_fee_to_notional_pct guard
  profile = cfg.strategy.risk_profiles["MICRO_UNDER_5K"].model_copy(
      update={"max_fee_to_notional_pct": Decimal("0.0001"), "max_cost_to_risk_ratio": Decimal("5.0")}
  )
  risk_engine = RiskEngine(profile, NSECostEngine(cfg.costs[cfg.active_cost_profile]), registry=registry)
  dec = risk_engine.evaluate_entry_signal(
      symbol="TATASTEEL",
      session_date="2026-11-11",
      signal_timestamp_utc=ist_datetime(2026, 11, 11, 10, 0),
      candidate_entry_price=Decimal("150.00"),
      orb_low=Decimal("148.00"),
      current_capital_inr=Decimal("4500.00"),
      available_cash_inr=Decimal("4500.00"),
      deployed_exposure_inr=Decimal("0.00"),
      open_positions_Symbols=set(),
      daily_realized_pnl_inr=Decimal("0.00"),
      daily_unrealized_pnl_inr=Decimal("0.00"),
  )
  assert dec.approved is False
  assert dec.reason_code == "FEE_TO_NOTIONAL_EXCEEDED"


def test_daily_runner_nifty_rvol_etf_rebalance_delta_and_slm_hook(tmp_path):
  db_path = tmp_path / "smart_runner.db"
  runner = ScheduledDailyRunner(
      database_url=f"sqlite:///{db_path}",
      auto_start=False,
      enable_intraday_poll=False,
  )
  empty_latency = runner.get_telemetry_summary()
  assert empty_latency["avg_latency_ms"] is None
  assert empty_latency["max_latency_ms"] is None
  assert empty_latency["p95_latency_ms"] is None
  assert empty_latency["budget_compliant"] is None

  # 1. Real NIFTY RVOL computation (never hardcoded 1.35)
  assert runner._compute_nifty_rvol([]) is None
  bars = [
      CandleBar(
          symbol="NIFTY", interval_minutes=1,
          timestamp_utc=ist_datetime(2026, 11, 11, 9, 15) + timedelta(minutes=i),
          open=Decimal("24000"), high=Decimal("24010"), low=Decimal("23990"),
          close=Decimal("24005"), volume=1000 if i < 5 else 2500, source="TEST",
      )
      for i in range(6)
  ]
  assert runner._compute_nifty_rvol(bars) == 2.5

  # 2. REBALANCE_WEIGHT executes real delta BUY order
  runner.pending_etf_action = {
      "action": "REBALANCE_WEIGHT",
      "symbol": "NIFTYBEES",
      "target_weight": "0.50",
      "reason": "MONTHLY_REBALANCE_WEIGHT_UPDATE",
  }
  runner.etf_strategy.current_symbol = "NIFTYBEES"
  res = runner.execute_pending_etf_action(
      now_utc=ist_datetime(2026, 11, 12, 9, 15),
      open_prices={"NIFTYBEES": Decimal("250.00")},
  )
  assert res["status"] == "EXECUTED"
  assert res["action"] == "REBALANCE_WEIGHT"
  assert len(res["fills"]) == 1
  assert res["fills"][0]["side"] == "BUY"
  assert res["fills"][0]["quantity"] > 0

  # 3. Protective SL-M hook places & cancels resting SL-M
  mock_gw = MagicMock()
  mock_gw.place_order.return_value = MagicMock(status="ACCEPTED", broker_order_id="SLM_123")
  runner.live_gateway = mock_gw
  runner._place_protective_slm("RELIANCE", 10, Decimal("1250.00"), ist_datetime(2026, 11, 11, 10, 0))
  assert runner._protective_slm_orders["RELIANCE"] == "SLM_123"
  placed_req = mock_gw.place_order.call_args[0][0]
  assert placed_req.order_type == "SL-M"
  assert placed_req.trigger_price == Decimal("1250.00")
  runner._cancel_protective_slm("RELIANCE")
  mock_gw.cancel_order.assert_called_once_with("SLM_123")


def test_stat_arb_bidirectional_signals_and_ist_window():
  strat = PairsSpreadReversionStrategy()
  base_ts = ist_datetime(2026, 11, 11, 10, 0)

  bars_a_low = [
      CandleBar(
          symbol="HDFCBANK", interval_minutes=1,
          timestamp_utc=base_ts + timedelta(minutes=i),
          open=Decimal("100"), high=Decimal("100"), low=Decimal("100"),
          close=Decimal("100") if i < 14 else Decimal("80"),
          volume=1000, source="TEST",
      )
      for i in range(15)
  ]
  bars_b = [
      CandleBar(
          symbol="ICICIBANK", interval_minutes=1,
          timestamp_utc=base_ts + timedelta(minutes=i),
          open=Decimal("100"), high=Decimal("100"), low=Decimal("100"),
          close=Decimal("100"), volume=1000, source="TEST",
      )
      for i in range(15)
  ]
  buy_sigs = strat.evaluate("HDFCBANK", bars_a_low, pair_bars=bars_b)
  assert len(buy_sigs) == 1
  assert buy_sigs[0].side == "BUY"
  assert buy_sigs[0].metadata["pair_symbol"] == "ICICIBANK"
  assert "hedge_ratio" in buy_sigs[0].metadata

  bars_a_high = [
      CandleBar(
          symbol="HDFCBANK", interval_minutes=1,
          timestamp_utc=base_ts + timedelta(minutes=i),
          open=Decimal("100"), high=Decimal("100"), low=Decimal("100"),
          close=Decimal("100") if i < 14 else Decimal("125"),
          volume=1000, source="TEST",
      )
      for i in range(15)
  ]
  sell_sigs = strat.evaluate("HDFCBANK", bars_a_high, pair_bars=bars_b)
  assert len(sell_sigs) == 1
  assert sell_sigs[0].side == "SELL"
  assert sell_sigs[0].metadata["pair_symbol"] == "ICICIBANK"

  # Outside IST entry window (14:45 IST) -> blocked
  late_ts = ist_datetime(2026, 11, 11, 14, 31)
  bars_a_late = [
      CandleBar(
          symbol="HDFCBANK", interval_minutes=1,
          timestamp_utc=late_ts + timedelta(minutes=i),
          open=Decimal("100"), high=Decimal("100"), low=Decimal("100"),
          close=Decimal("100") if i < 14 else Decimal("125"),
          volume=1000, source="TEST",
      )
      for i in range(15)
  ]
  bars_b_late = [
      CandleBar(
          symbol="ICICIBANK", interval_minutes=1,
          timestamp_utc=late_ts + timedelta(minutes=i),
          open=Decimal("100"), high=Decimal("100"), low=Decimal("100"),
          close=Decimal("100"), volume=1000, source="TEST",
      )
      for i in range(15)
  ]
  assert strat.evaluate("HDFCBANK", bars_a_late, pair_bars=bars_b_late) == []
