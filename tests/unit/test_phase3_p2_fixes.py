"""Unit tests verifying Phase 3 (P2) backtester, research, execution, data, compliance, and drift fixes."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import struct
from unittest.mock import patch

import pytest

from app.backtest.engine import EventDrivenBacktester
from app.compliance.worm_logger import AuditEventType, SEBIWORMTradeLogger
from app.core.clock import ist_datetime
from app.core.config import load_app_config
from app.core.database import FillRecord, OrderRecord, init_db
from app.data.models import CandleBar
from app.data.providers import _parse_iso_or_ist_timestamp
from app.data.streaming import (
    SUBSCRIPTION_MODE_LTP,
    BinaryPacketParser,
    OrderBookDepth,
    OrderBookLevel,
)
from app.execution.costs import NSECostEngine
from app.execution.impact import ExecutionAnalyticsEngine
from app.execution.tca import ExecutionSliceFill, compute_implementation_shortfall
from app.market.microstructure import MicrostructureLiquidityGate, analyze_order_book
from app.research.optimizer import HyperparamPoint, _evaluate_point, run_hyperparameter_optimization
from app.risk.engine import RiskEngine
from app.surveillance.drift import BaselineDistribution, StatisticalDriftEngine


def _make_session_bars(symbol: str, year: int, month: int, day: int, base_price: Decimal, n_bars: int = 35, breakout: bool = True):
  bars = []
  start = ist_datetime(year, month, day, 9, 15)
  for i in range(n_bars):
    ts = start + timedelta(minutes=i)
    if i < 15:
      o = base_price
      h = base_price + Decimal("2.00")
      l = base_price - Decimal("2.00")
      c = base_price + Decimal("0.50")
      vol = 1000
    elif breakout:
      o = base_price + Decimal("3.00")
      h = base_price + Decimal("6.00")
      l = base_price + Decimal("2.50")
      c = base_price + Decimal("5.00")
      vol = 2000
    else:
      o = base_price
      h = base_price + Decimal("1.00")
      l = base_price - Decimal("1.00")
      c = base_price
      vol = 1000
    bars.append(
        CandleBar(
            symbol=symbol,
            interval_minutes=1,
            timestamp_utc=ts,
            open=o,
            high=h,
            low=l,
            close=c,
            volume=vol,
        )
    )
  return bars


def test_backtester_chronological_multi_symbol_and_prev_day_high_and_no_synthetic_rvol():
  cfg = load_app_config()
  prof = cfg.strategy.risk_profiles[cfg.active_risk_profile].model_copy(update={"max_open_positions": 1})
  cfg = cfg.model_copy(
      update={
          "strategy": cfg.strategy.model_copy(
              update={
                  "risk_profiles": {**cfg.strategy.risk_profiles, cfg.active_risk_profile: prof},
                  "require_two_day_high_breakout": True,
                  "min_rvol_threshold": Decimal("1.50"),  # would trigger if RVOL=2.0 fabricated, fails at 1.0 fallback
              }
          )
      }
  )

  # Day 1: high is 1050; Day 2: breakout close is 1020 (< prev_day_high=1050) -> blocked by prev_day_high AND RVOL=1.0
  _conn, SessionLocal = init_db("sqlite:///:memory:")
  with SessionLocal() as db:
    bt = EventDrivenBacktester(db, cfg)
    bars_rel = _make_session_bars("RELIANCE", 2026, 11, 10, Decimal("1044.00"), breakout=True) + _make_session_bars("RELIANCE", 2026, 11, 11, Decimal("1015.00"), breakout=True)
    bars_tcs = _make_session_bars("TCS", 2026, 11, 10, Decimal("1044.00"), breakout=True) + _make_session_bars("TCS", 2026, 11, 11, Decimal("1015.00"), breakout=True)
    summary = bt.run_backtest(
        bars_1m_by_symbol={"RELIANCE": bars_rel, "TCS": bars_tcs},
        prev_closes_by_symbol={"RELIANCE": Decimal("1044.00"), "TCS": Decimal("1044.00")},
    )
    assert summary.total_trades == 0

  # Verify chronological concurrent max_open_positions=1 cap across RELIANCE and TCS
  cfg2 = load_app_config()
  prof2 = cfg2.strategy.risk_profiles[cfg2.active_risk_profile].model_copy(
      update={"max_open_positions": 1, "reference_capital": Decimal("100000.00")}
  )
  cfg2 = cfg2.model_copy(
      update={
          "strategy": cfg2.strategy.model_copy(
              update={
                  "risk_profiles": {**cfg2.strategy.risk_profiles, cfg2.active_risk_profile: prof2},
                  "require_two_day_high_breakout": False,
                  "require_macro_trend_alignment": False,
                  "require_vwap_volatility_cap": False,
                  "min_rvol_threshold": Decimal("0.50"),
              }
          )
      }
  )
  _conn2, SessionLocal2 = init_db("sqlite:///:memory:")
  with SessionLocal2() as db2:
    bt2 = EventDrivenBacktester(db2, cfg2)
    bars_a = _make_session_bars("RELIANCE", 2026, 11, 10, Decimal("1000.00"), breakout=True)
    bars_b = _make_session_bars("TCS", 2026, 11, 10, Decimal("1000.00"), breakout=True)
    bt2.run_backtest(
        bars_1m_by_symbol={"RELIANCE": bars_a, "TCS": bars_b},
        prev_closes_by_symbol={"RELIANCE": Decimal("1000.00"), "TCS": Decimal("1000.00")},
    )
    open_syms = {p.symbol for p in bt2.ledger.get_open_positions()}
    assert len(open_syms) <= 1


def test_optimizer_uses_is_split_without_leaking_oos(tmp_path):
  db_path = tmp_path / "opt_test.db"
  db_url = f"sqlite:///{db_path}"
  conn, SessionLocal = init_db(db_url)
  from app.core.database import MarketCandleRecord
  bars = _make_session_bars("RELIANCE", 2026, 11, 10, Decimal("1000.00"), n_bars=40, breakout=True)
  with SessionLocal() as db:
    for b in bars:
      db.add(MarketCandleRecord(
          symbol=b.symbol,
          interval_minutes=1,
          timestamp_utc=b.timestamp_utc,
          open=b.open,
          high=b.high,
          low=b.low,
          close=b.close,
          volume=b.volume,
          source="TEST",
      ))
    db.commit()
  conn.close()

  seen_modes = []
  orig_eval = _evaluate_point

  def spy_eval(*args, **kwargs):
    seen_modes.append(kwargs.get("split_mode", "IS"))
    return orig_eval(*args, **kwargs)

  with patch("app.research.optimizer._evaluate_point", side_effect=spy_eval):
    res = run_hyperparameter_optimization(
        db_url=db_url,
        symbols=["RELIANCE"],
        max_coarse_evals=2,
        bayesian_iterations=1,
        top_k_seeds=1,
        is_fraction=0.70,
    )
  assert res.total_evaluations == 3
  # First 3 evaluations (2 coarse + 1 bayes) must be strictly IS; only final OOS check uses OOS
  assert seen_modes[:-1] == ["IS", "IS", "IS"]
  assert seen_modes[-1] == "OOS"


def test_costs_impact_and_tca_perold_reconciliation(tmp_path):
  cfg = load_app_config()
  cost_eng = NSECostEngine(next(iter(cfg.costs.values())))
  rt_cost = cost_eng.estimate_roundtrip_cost(10, Decimal("1000.00"))
  buy_leg = cost_eng.compute_leg_costs("BUY", 10, Decimal("1000.00"))
  sell_leg = cost_eng.compute_leg_costs("SELL", 10, Decimal("1000.00"))
  assert rt_cost == (
      buy_leg.total_fees_inr + buy_leg.spread_cost_inr + buy_leg.slippage_cost_inr
      + sell_leg.total_fees_inr + sell_leg.spread_cost_inr + sell_leg.slippage_cost_inr
  )
  assert rt_cost > (buy_leg.total_fees_inr + sell_leg.total_fees_inr)

  # Impact engine uses f.quantity (not o.filled_qty) and counts distinct orders
  db_path = tmp_path / "impact_test.db"
  conn, SessionLocal = init_db(f"sqlite:///{db_path}")
  now = datetime.now(timezone.utc)
  with SessionLocal() as db:
    db.add(OrderRecord(
        order_id="ORD_1",
        idempotency_key="KEY_1",
        symbol="SBIN",
        session_date="2026-11-10",
        side="BUY",
        order_type="MARKET",
        requested_qty=10,
        filled_qty=10,
        reference_price=Decimal("800.00"),
        status="FILLED",
        created_at_utc=now,
        updated_at_utc=now,
    ))
    db.add(FillRecord(
        fill_id="FIL_1", order_id="ORD_1", symbol="SBIN", side="BUY",
        quantity=4, raw_bar_price=Decimal("800.00"), fill_price=Decimal("801.00"),
        spread_cost_inr=Decimal("1.00"), slippage_cost_inr=Decimal("1.00"),
        brokerage_inr=Decimal("2.00"), statutory_taxes_inr=Decimal("1.00"),
        total_fees_inr=Decimal("5.00"), timestamp_utc=now,
    ))
    db.add(FillRecord(
        fill_id="FIL_2", order_id="ORD_1", symbol="SBIN", side="BUY",
        quantity=6, raw_bar_price=Decimal("800.00"), fill_price=Decimal("802.00"),
        spread_cost_inr=Decimal("1.00"), slippage_cost_inr=Decimal("1.00"),
        brokerage_inr=Decimal("2.00"), statutory_taxes_inr=Decimal("1.00"),
        total_fees_inr=Decimal("5.00"), timestamp_utc=now,
    ))
    db.commit()
  conn.close()

  analytics = ExecutionAnalyticsEngine(db_path=str(db_path))
  summary = analytics.analyze_historical_executions()
  assert summary.total_orders_analyzed == 1
  assert summary.by_symbol["SBIN"]["total_shares"] == 10  # 4 + 6, not 10 + 10 = 20!

  # TCA Perold identity
  tca = compute_implementation_shortfall(
      symbol="SBIN",
      side="BUY",
      total_ordered_quantity=100,
      decision_price=Decimal("800.00"),
      arrival_price=Decimal("801.00"),
      final_market_price=Decimal("805.00"),
      fills=[
          ExecutionSliceFill("S1", 40, Decimal("802.00"), now, Decimal("10.00")),
          ExecutionSliceFill("S2", 40, Decimal("804.00"), now, Decimal("10.00")),
      ],
  )
  assert (tca.delay_cost_inr + tca.market_impact_inr + tca.opportunity_cost_inr + tca.total_fees_inr) == tca.total_shortfall_inr


def test_worm_logger_catches_on_disk_tampering(tmp_path):
  worm = SEBIWORMTradeLogger(log_dir=str(tmp_path))
  worm.append_entry(
      event_type=AuditEventType.ORDER_PLACED,
      cl_ord_id="ORD1",
      symbol="RELIANCE",
      side="BUY",
      quantity=10,
      price=Decimal("1300.00"),
  )
  assert worm.verify_chain().is_valid is True

  # Tamper on disk after logger was already loaded in memory
  lines = open(worm.log_path, "r", encoding="utf-8").read().splitlines()
  rec = json.loads(lines[0])
  rec["quantity"] = 999
  with open(worm.log_path, "w", encoding="utf-8") as f:
    f.write(json.dumps(rec) + "\n")

  res = worm.verify_chain()
  assert res.is_valid is False


def test_drift_does_not_trip_critical_when_outperforming_baseline():
  baseline = BaselineDistribution(
      name="TEST_BASE",
      sample_r_multiples=[Decimal("0.10"), Decimal("-0.20"), Decimal("0.30"), Decimal("0.00")] * 5,
      mean_r=Decimal("0.05"),
      win_rate_pct=Decimal("50.00"),
      avg_holding_minutes=Decimal("30.00"),
      avg_cost_to_risk_pct=Decimal("5.00"),
  )
  eng = StatisticalDriftEngine(baseline=baseline)
  cfg = load_app_config()
  prof = cfg.strategy.risk_profiles[cfg.active_risk_profile]
  risk_eng = RiskEngine(prof, NSECostEngine(next(iter(cfg.costs.values()))))

  # Strongly outperforming forward trades (+2.0 R every trade)
  outperforming = [Decimal("2.00")] * 20
  report = eng.evaluate_and_guard(outperforming, risk_eng)
  assert report.alert_status != "CRITICAL_DRIFT"
  assert risk_eng.kill_switch_active is False


def test_providers_naive_iso_ist_and_streaming_mode1_and_microstructure():
  # Naive ISO timestamp must be treated as IST (+05:30), so 09:15 IST -> 03:45 UTC
  ts = _parse_iso_or_ist_timestamp("2026-11-10T09:15:00")
  assert ts == datetime(2026, 11, 10, 3, 45, tzinfo=timezone.utc)

  # 51-byte Mode-1 LTP binary packet
  tok_bytes = b"2885".ljust(25, b"\x00")
  ts_ms = int(datetime(2026, 11, 10, 4, 0, tzinfo=timezone.utc).timestamp() * 1000)
  ltp_buf = struct.pack(BinaryPacketParser.LTP_FORMAT, SUBSCRIPTION_MODE_LTP, 1, tok_bytes, 42, ts_ms, 134550)
  assert len(ltp_buf) == 51
  pkt = BinaryPacketParser.parse_packet(ltp_buf)
  assert pkt.subscription_mode == SUBSCRIPTION_MODE_LTP
  assert pkt.token == "2885"
  assert pkt.last_traded_price == Decimal("1345.5000")

  # Microstructure rejects crossed book
  crossed = OrderBookDepth(
      symbol="SBIN",
      timestamp_utc=datetime.now(timezone.utc),
      bids=[OrderBookLevel(price=Decimal("805.00"), quantity=100)],
      asks=[OrderBookLevel(price=Decimal("800.00"), quantity=100)],
  )
  with pytest.raises(ValueError, match="crossed"):
    analyze_order_book(crossed)

  # Microstructure rejects when depth < slice_quantity even if depth >= min_top_depth_shares
  thin_book = OrderBookDepth(
      symbol="SBIN",
      timestamp_utc=datetime.now(timezone.utc),
      bids=[OrderBookLevel(price=Decimal("800.00"), quantity=50)],
      asks=[OrderBookLevel(price=Decimal("800.20"), quantity=50)],
  )
  snap = analyze_order_book(thin_book)
  gate = MicrostructureLiquidityGate(min_top_depth_shares=25)
  approved, reason, _ = gate.evaluate_slice(snap, slice_quantity=100, side="BUY")
  assert approved is False
  assert reason == "DEPTH_DEPLETION_DEFERRAL"
