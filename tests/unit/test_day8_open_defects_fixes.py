"""Regression tests for Day 8 open defects: fee scoping parity, RVOL baseline cache, and 09:15 WS warmup guard."""

from datetime import datetime, time, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

from app.core.clock import ist_datetime
from app.core.database import FillRecord, MarketCandleRecord, PositionRecord, init_db
from app.portfolio.ledger import PortfolioLedger
from app.services import runner_options


def test_snapshot_total_fees_parity_with_legacy_null_user_fill(tmp_path):
  db_path = tmp_path / "fees_parity.db"
  _, SessionLocal = init_db(f"sqlite:///{db_path.as_posix()}")
  ts_entry = datetime(2026, 12, 18, 5, 59, tzinfo=timezone.utc)
  ts_exit = datetime(2026, 12, 18, 9, 30, tzinfo=timezone.utc)

  with SessionLocal() as db:
    # Simulate legacy Day 1 TATAMOTORS trade: Position has entry_fees=0, Fill entry has user_id=None (0.73), exit has user_id=1 (1.13).
    db.add(PositionRecord(
        user_id=None,
        position_id="POS_LEGACY_1",
        symbol="TATAMOTORS",
        session_date="2026-12-18",
        strategy="ORB_V2",
        quantity=7,
        entry_price=Decimal("253.33"),
        initial_stop_price=Decimal("240.00"),
        current_stop_price=Decimal("240.00"),
        trailing_activation_price=Decimal("260.00"),
        highest_price_since_entry=Decimal("254.67"),
        trailing_drop_pct=Decimal("0.015"),
        exit_price=Decimal("254.67"),
        entry_fees_inr=Decimal("0.00"),
        exit_fees_inr=Decimal("1.13"),
        realized_pnl_inr=Decimal("7.56"),
        status="CLOSED",
        opened_at_utc=ts_entry,
        closed_at_utc=ts_exit,
    ))
    db.add(FillRecord(
        user_id=None,
        fill_id="FIL_LEGACY_BUY",
        order_id="ORD_LEGACY_BUY",
        symbol="TATAMOTORS",
        side="BUY",
        quantity=7,
        raw_bar_price=Decimal("253.20"),
        fill_price=Decimal("253.33"),
        spread_cost_inr=Decimal("0.00"),
        slippage_cost_inr=Decimal("0.00"),
        brokerage_inr=Decimal("0.00"),
        statutory_taxes_inr=Decimal("0.73"),
        total_fees_inr=Decimal("0.73"),
        timestamp_utc=ts_entry,
    ))
    db.add(FillRecord(
        user_id=1,
        fill_id="FIL_OWNER_SELL",
        order_id="ORD_OWNER_SELL",
        symbol="TATAMOTORS",
        side="SELL",
        quantity=7,
        raw_bar_price=Decimal("254.80"),
        fill_price=Decimal("254.67"),
        spread_cost_inr=Decimal("0.00"),
        slippage_cost_inr=Decimal("0.00"),
        brokerage_inr=Decimal("0.00"),
        statutory_taxes_inr=Decimal("1.13"),
        total_fees_inr=Decimal("1.13"),
        timestamp_utc=ts_exit,
    ))
    db.commit()

    # Path A: runner_equity (user_id=1, include_legacy_positions=True)
    ledger_owner = PortfolioLedger(
        db, Decimal("5000.00"), user_id=1, include_legacy_positions=True
    )
    snap_owner = ledger_owner.take_snapshot(datetime(2026, 12, 30, 9, 29, tzinfo=timezone.utc))

    # Path B: job_reconcile_and_report (user_id=None)
    ledger_global = PortfolioLedger(db, Decimal("5000.00"), user_id=None)
    snap_global = ledger_global.take_snapshot(datetime(2026, 12, 30, 10, 5, tzinfo=timezone.utc))

    assert snap_owner.total_fees_inr == Decimal("1.86")
    assert snap_global.total_fees_inr == Decimal("1.86")
    assert snap_owner.total_fees_inr == snap_global.total_fees_inr


def test_historical_rvol_baselines_cached_per_symbol_and_session(tmp_path):
  db_path = tmp_path / "rvol_cache.db"
  _, SessionLocal = init_db(f"sqlite:///{db_path.as_posix()}")

  with SessionLocal() as db:
    db.add(MarketCandleRecord(
        symbol="TATASTEEL",
        interval_minutes=1,
        timestamp_utc=ist_datetime(2026, 12, 29, 9, 20),
        open=Decimal("150"),
        high=Decimal("151"),
        low=Decimal("149"),
        close=Decimal("150.5"),
        volume=1000,
        source="ANGEL_WS",
    ))
    db.add(MarketCandleRecord(
        symbol="TATASTEEL",
        interval_minutes=1,
        timestamp_utc=ist_datetime(2026, 12, 29, 9, 30),
        open=Decimal("150.5"),
        high=Decimal("151.5"),
        low=Decimal("150"),
        close=Decimal("151"),
        volume=2000,
        source="ANGEL_WS",
    ))
    db.commit()

    runner = SimpleNamespace()
    b1 = runner_options.get_historical_rvol_baselines(
        runner, db, "TATASTEEL", "2026-12-30", time(9, 25)
    )
    assert b1 == [1000]

    # Second call at a later minute on the same session must hit cache without querying DB.
    mock_db = MagicMock()
    b2 = runner_options.get_historical_rvol_baselines(
        runner, mock_db, "TATASTEEL", "2026-12-30", time(9, 35)
    )
    assert b2 == [3000]
    mock_db.query.assert_not_called()

    # Session rollover evicts previous session key cleanly.
    b3 = runner_options.get_historical_rvol_baselines(
        runner, db, "TATASTEEL", "2026-12-31", time(9, 35)
    )
    assert b3 == [3000]
    assert ("TATASTEEL", "2026-12-30") not in runner._rvol_prior_cache


def test_prefetch_nifty_skips_startup_rest_burst_when_ws_connected(tmp_path):
  db_path = tmp_path / "nifty_ws_warmup.db"
  _, SessionLocal = init_db(f"sqlite:///{db_path.as_posix()}")

  provider = MagicMock()
  provider.fetch_1m_candles.return_value = []
  bar_agg = MagicMock()
  bar_agg.flush_stale_buckets.return_value = []
  bar_agg.is_symbol_fresh.return_value = False
  cache = MagicMock()
  cache.get_bars.return_value = []

  runner = SimpleNamespace(
      SessionLocal=SessionLocal,
      candle_cache=cache,
      options_engine=SimpleNamespace(orb_formed=False),
      streaming_handler=SimpleNamespace(ws_connected=True, bar_aggregator=bar_agg),
      live_gateway=None,
      provider=provider,
      validator=MagicMock(),
      _nifty_fetch_cooldown_until=None,
  )

  # At 09:15:00 IST with WS connected, first bar hasn't completed yet -> skip REST burst.
  runner_options.prefetch_nifty_candles(runner, ist_datetime(2026, 12, 30, 9, 15, 0))
  provider.fetch_1m_candles.assert_not_called()

  # After 09:16:30 IST with still no NIFTY bars -> fail-closed fallback to REST still runs.
  runner_options.prefetch_nifty_candles(runner, ist_datetime(2026, 12, 30, 9, 17, 0))
  provider.fetch_1m_candles.assert_called_once()
