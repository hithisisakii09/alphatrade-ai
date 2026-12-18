"""Integration tests for ScheduledDailyRunner APScheduler jobs and runner API endpoint."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from fastapi.testclient import TestClient

from app.core.clock import ist_datetime
from app.core.database import (
    FillRecord,
    MarketCandleRecord,
    OrderRecord,
    PositionRecord,
    UserRecord,
)
from app.main import app
from app.services.daily_runner import ScheduledDailyRunner, generate_realistic_session_bars
from app.data.models import CandleBar


def test_scheduled_daily_runner_jobs_and_lifecycle():
  runner = ScheduledDailyRunner(enable_intraday_poll=False)
  jobs = runner.get_jobs_summary()
  assert len(jobs) == 11
  job_ids = {j["id"] for j in jobs}
  assert "nse_pre_market_0900" in job_ids
  assert "nse_market_open_0915" in job_ids
  assert "nse_orb_formed_0930" in job_ids
  assert "nse_entry_cutoff_1430" in job_ids
  assert "nse_eod_liquidation_1500" in job_ids
  assert "nse_session_close_1535" in job_ids
  assert "feed_watchdog_30s" in job_ids
  assert "nse_wal_checkpoint_1540" in job_ids
  assert "nse_etf_trailing_stop_1525" in job_ids
  assert "nse_etf_monthly_rebalance_0910" in job_ids
  assert "nse_weekly_sweep_fri_1520" in job_ids

  # Test pre-market check execution
  res = runner.job_pre_market_check()
  assert "is_trading_day" in res
  assert "session_state" in res

  # Test dynamic enabling/disabling of 1-minute intraday tick job
  runner.enable_intraday_tick_job()
  assert len(runner.get_jobs_summary()) == 12
  assert "nse_intraday_tick" in {j["id"] for j in runner.get_jobs_summary()}
  runner.disable_intraday_tick_job()
  assert len(runner.get_jobs_summary()) == 11

  # Test lifecycle start/stop
  runner.start()
  assert runner.is_running is True
  runner.stop()
  assert runner.is_running is False


def test_runner_status_fastapi_endpoint(monkeypatch=None):
  from unittest.mock import patch
  client = TestClient(app)
  resp = client.get("/runner/status")
  assert resp.status_code == 200
  data = resp.json()
  assert "is_running" in data
  assert data["jobs_count"] in (11, 12)
  assert len(data["jobs"]) in (11, 12)
  assert "watchdog" in data

  # Test trigger tick endpoint (mock tick to avoid live network delay during test run)
  with patch("app.api.routes._daily_runner.job_intraday_tick", return_value={"status": "SUCCESS", "mock": True}):
    tick_resp = client.post("/runner/tick")
    assert tick_resp.status_code == 200
    assert tick_resp.json()["status"] == "SUCCESS"

  # Test poller enable and disable endpoints
  resp_en = client.post("/runner/poller/enable")
  assert resp_en.status_code == 200
  assert resp_en.json()["status"] == "POLLER_ENABLED"
  assert resp_en.json()["jobs_count"] == 12

  status_en = client.get("/runner/status").json()
  assert status_en["poller_enabled"] is True

  resp_dis = client.post("/runner/poller/disable")
  assert resp_dis.status_code == 200
  assert resp_dis.json()["status"] == "POLLER_DISABLED"
  assert resp_dis.json()["jobs_count"] == 11

  status_dis = client.get("/runner/status").json()
  assert status_dis["poller_enabled"] is False

  from app.api.routes import _daily_runner
  if _daily_runner and _daily_runner.is_running:
    _daily_runner.stop()


def test_intraday_tick_breakout_execution_and_eod_liquidation(tmp_path=None):
  import tempfile
  from pathlib import Path
  folder = tmp_path or Path(tempfile.mkdtemp())
  test_db = f"sqlite:///{folder}/test_live_runner.db"
  runner = ScheduledDailyRunner(database_url=test_db)
  # Ensure no live gateway in paper-mode integration test to prevent Angel One calls
  runner.live_gateway = None
  with runner.SessionLocal() as db:
    owner = UserRecord(
        email="owner_runner_test@alphatrade.local",
        password_hash="test-hash",
        role="OWNER",
        execution_mode="PAPER",
        created_at_utc=datetime.now(timezone.utc),
    )
    db.add(owner)
    db.commit()
    owner_id = owner.id

  # Live RVOL requires an actual prior-session same-time baseline.
  with runner.SessionLocal() as db:
    prior_start = ist_datetime(2026, 11, 9, 9, 15)
    for minute in range(35):
      price = Decimal("1250.00")
      db.add(
          MarketCandleRecord(
              symbol="RELIANCE",
              interval_minutes=1,
              timestamp_utc=prior_start + timedelta(minutes=minute),
              open=price,
              high=price + Decimal("0.50"),
              low=price - Decimal("0.50"),
              close=price,
              volume=5000,
              source="TEST",
          )
      )
    db.commit()

  # Generate 35 minutes of 1m bars for RELIANCE (09:15 to 09:49 IST)
  # Bars 0-14 form ORB; bars 15-19 breakout above ORH with volume
  bars = generate_realistic_session_bars("RELIANCE", 2026, 11, 10, Decimal("1250.00"))[:35]
  eval_time = ist_datetime(2026, 11, 10, 9, 49)

  summary = runner.job_intraday_tick(now_utc=eval_time, custom_bars_by_symbol={"RELIANCE": bars})
  assert summary["status"] == "SUCCESS"
  assert summary["symbols_evaluated"] == 1
  assert len(summary["signals_generated"]) == 1
  assert summary["signals_generated"][0]["symbol"] == "RELIANCE"
  assert len(summary["orders_placed"]) == 1
  assert len(summary["orders_filled"]) == 1
  assert summary["open_positions_count"] == 1
  with runner.SessionLocal() as db:
    assert db.query(OrderRecord).filter(OrderRecord.side == "BUY").first().user_id == owner_id
    assert db.query(FillRecord).filter(FillRecord.side == "BUY").first().user_id == owner_id
    assert db.query(PositionRecord).filter(PositionRecord.status == "OPEN").first().user_id == owner_id

  # Test forced EOD liquidation window at 15:00 IST
  liq_time = ist_datetime(2026, 11, 10, 15, 0)
  liq_summary = runner.job_intraday_tick(now_utc=liq_time, custom_bars_by_symbol={"RELIANCE": bars})
  assert liq_summary["status"] == "EOD_LIQUIDATION_WINDOW"
  assert len(liq_summary["liquidation_result"]["positions_closed"]) == 1
  assert liq_summary["liquidation_result"]["positions_closed"][0]["symbol"] == "RELIANCE"


def test_open_position_outside_universe_is_refreshed_and_eod_liquidated(tmp_path):
  test_db = f"sqlite:///{tmp_path / 'open_position_refresh.db'}"
  runner = ScheduledDailyRunner(database_url=test_db, enable_intraday_poll=False)
  runner.live_gateway = None
  runner.symbols_universe = ["TATASTEEL"]
  now_utc = ist_datetime(2026, 11, 10, 14, 59)
  with runner.SessionLocal() as db:
    owner = UserRecord(
        email="owner_refresh_test@alphatrade.local",
        password_hash="test-hash",
        role="OWNER",
        execution_mode="PAPER",
        created_at_utc=now_utc,
    )
    db.add(owner)
    db.flush()
    db.add(PositionRecord(
        position_id="POS_LEGACY_OUTSIDE_UNIVERSE",
        user_id=None,
        symbol="TATAMOTORS",
        session_date="2026-11-10",
        status="OPEN",
        quantity=1,
        entry_price=Decimal("100.00"),
        initial_stop_price=Decimal("90.00"),
        current_stop_price=Decimal("90.00"),
        trailing_activation_price=Decimal("110.00"),
        trailing_activated=False,
        highest_price_since_entry=Decimal("100.00"),
        trailing_drop_pct=Decimal("0.0150"),
        entry_fees_inr=Decimal("0.00"),
        exit_fees_inr=Decimal("0.00"),
        realized_pnl_inr=Decimal("0.00"),
        unrealized_pnl_inr=Decimal("0.00"),
        opened_at_utc=now_utc - timedelta(hours=1),
    ))
    db.commit()

  class MarkProvider:
      provider_name = "TEST"

      def __init__(self):
        self.fetched_symbols = []

      def fetch_1m_candles(self, symbol, start_utc, end_utc, max_retries=0):
        self.fetched_symbols.append(symbol)
        stamp = end_utc.replace(second=0, microsecond=0)
        close = Decimal("105.00") if stamp.hour == 9 and stamp.minute == 30 else Decimal("100.00")
        return [CandleBar(
            symbol=symbol,
            interval_minutes=1,
            timestamp_utc=stamp,
            open=close,
            high=close + Decimal("0.50"),
            low=close - Decimal("0.50"),
            close=close,
            volume=1000,
            source="TEST",
        )]

  provider = MarkProvider()
  runner.provider = provider
  tick = runner.job_intraday_tick(now_utc=now_utc)
  assert tick["status"] == "SUCCESS"
  assert "TATAMOTORS" in provider.fetched_symbols
  assert runner.candle_cache.get_latest_price("TATAMOTORS") == Decimal("100.00")

  eod_time = ist_datetime(2026, 11, 10, 15, 0)
  eod = runner.job_intraday_tick(now_utc=eod_time)
  assert eod["status"] == "EOD_LIQUIDATION_WINDOW"
  assert provider.fetched_symbols.count("TATAMOTORS") == 2
  assert runner.candle_cache.get_latest_price("TATAMOTORS") == Decimal("105.00")
  assert eod["liquidation_result"]["positions_closed"][0]["symbol"] == "TATAMOTORS"
  with runner.SessionLocal() as db:
    position = db.query(PositionRecord).filter_by(position_id="POS_LEGACY_OUTSIDE_UNIVERSE").first()
    assert position.status == "CLOSED"


def test_tick_latency_profiling_and_telemetry_summary(tmp_path=None):
  import tempfile
  from pathlib import Path
  folder = tmp_path or Path(tempfile.mkdtemp())
  test_db = f"sqlite:///{folder}/test_telemetry.db"
  runner = ScheduledDailyRunner(database_url=test_db)

  bars = generate_realistic_session_bars("RELIANCE", 2026, 11, 10, Decimal("1250.00"))[:35]
  eval_time = ist_datetime(2026, 11, 10, 9, 49)

  # Run tick and verify latency profiling metrics
  summary = runner.job_intraday_tick(now_utc=eval_time, custom_bars_by_symbol={"RELIANCE": bars})
  assert summary["status"] == "SUCCESS"
  assert "latency_ms" in summary
  assert summary["latency_ms"] > 0.0
  assert summary["latency_budget_exceeded"] is False

  # Verify rolling telemetry summary
  telemetry = runner.get_telemetry_summary()
  assert telemetry["total_ticks_executed"] == 1
  assert telemetry["recent_ticks_tracked"] == 1
  assert telemetry["avg_latency_ms"] > 0.0
  assert telemetry["max_latency_ms"] > 0.0
  assert telemetry["latency_budget_ms"] == 500.0
  assert telemetry["budget_compliant"] is True
  assert len(telemetry["recent_latencies"]) == 1

