"""Regression tests for Day 3 autonomous trading deadlocks."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

from app.core.clock import ist_datetime
from app.core.config import load_app_config
from app.core.database import MarketCandleRecord, TradeSignalRecord
from app.core.universe import NANO_5K_SYMBOLS
from app.data.instruments import InstrumentRegistry
from app.data.models import CandleBar
from app.data.providers import ANGEL_SYMBOL_TOKENS
from app.services.daily_runner import ScheduledDailyRunner
from app.services.runner_equity import hydrate_session_equity_bars


def test_cold_candle_cache_hydrates_current_session_equity_bars_from_sqlite(tmp_path):
  db_url = f"sqlite:///{tmp_path / 'hydrate.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="NANO_5K", database_url=db_url)
  runner = ScheduledDailyRunner(config=cfg, database_url=db_url, enable_intraday_poll=False)

  open_utc = ist_datetime(2026, 12, 22, 9, 15)
  with runner.SessionLocal() as db:
    for i in range(15):
      ts = open_utc + timedelta(minutes=i)
      db.add(
          MarketCandleRecord(
              symbol="TATASTEEL",
              timestamp_utc=ts,
              open=Decimal("160.00"),
              high=Decimal("161.50") if i == 5 else Decimal("160.80"),
              low=Decimal("159.50") if i == 7 else Decimal("159.90"),
              close=Decimal("160.40"),
              volume=1000,
              interval_minutes=1,
              source="ANGEL_WS",
          )
      )
    db.commit()

  assert runner.candle_cache.get_bars("TATASTEEL") == []
  dt_ist = ist_datetime(2026, 12, 22, 10, 30)
  with runner.SessionLocal() as db:
    hydrate_session_equity_bars(runner, db, ["TATASTEEL"], dt_ist)

  bars = runner.candle_cache.get_bars("TATASTEEL")
  assert len(bars) == 15
  orb = runner.candle_cache.get_orb_state("TATASTEEL")
  assert orb is not None and orb.is_complete
  assert orb.orb_high == Decimal("161.50")
  assert orb.orb_low == Decimal("159.50")


def test_vwap_reversion_evaluates_when_orb_is_incomplete(tmp_path):
  db_url = f"sqlite:///{tmp_path / 'vwap_incomplete_orb.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="NANO_5K", database_url=db_url)
  runner = ScheduledDailyRunner(config=cfg, database_url=db_url, enable_intraday_poll=False)
  runner.symbols_universe = ["TATASTEEL"]

  # Lock BUILDER_5K_20K tier (includes VWAP_REVERSION)
  ts_eval = ist_datetime(2026, 12, 22, 10, 15).astimezone(timezone.utc)
  runner.capital_router.evaluate_and_lock(Decimal("5007.56"), now_utc=ts_eval)

  mock_ens = MagicMock()
  mock_ens.evaluate_ensemble.return_value = [
      SimpleNamespace(
          ensemble_order_id="ENS_VWAP_TEST_1",
          symbol="TATASTEEL",
          side="BUY",
          target_quantity=5,
          reference_price=Decimal("160.00"),
          stop_loss_price=Decimal("158.00"),
          target_price=Decimal("163.00"),
          effective_conviction=Decimal("0.80"),
          participating_strategies=["VWAP_REVERSION_V1"],
          reason="VWAP mean reversion test",
      )
  ]
  runner.meta_ensemble = mock_ens

  # Provide only 20 bars starting at 09:56 IST (0 ORB bars -> orb_state is None / incomplete)
  start_utc = ist_datetime(2026, 12, 22, 9, 56).astimezone(timezone.utc)
  bars = [
      CandleBar(
          symbol="TATASTEEL",
          timestamp_utc=start_utc + timedelta(minutes=i),
          open=Decimal("160.00"),
          high=Decimal("160.30"),
          low=Decimal("159.70"),
          close=Decimal("160.00"),
          volume=1000,
          interval_minutes=1,
          source="ANGEL_WS",
      )
      for i in range(20)
  ]

  summary = runner._job_intraday_tick_locked(
      now_utc=start_utc + timedelta(minutes=19),
      custom_bars_by_symbol={"TATASTEEL": bars},
  )
  assert mock_ens.evaluate_ensemble.called
  assert len(summary["signals_generated"]) == 1
  with runner.SessionLocal() as db:
    sigs = db.query(TradeSignalRecord).filter(TradeSignalRecord.symbol == "TATASTEEL").all()
    assert len(sigs) == 1
    assert sigs[0].signal_id == "ENS_VWAP_TEST_1"


def test_all_nano_5k_symbols_registered_in_instrument_master_including_bel():
  reg = InstrumentRegistry()
  for sym in NANO_5K_SYMBOLS:
    eligible, reason = reg.is_eligible(sym)
    assert eligible, f"{sym} failed eligibility: {reason}"
  assert ANGEL_SYMBOL_TOKENS["BEL"] == "383"
