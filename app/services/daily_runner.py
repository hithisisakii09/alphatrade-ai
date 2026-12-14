"""Daily session runner, APScheduler intraday cron manager, and deterministic ORB simulation benchmark."""

from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
import inspect
import logging
import os
import threading
import time as timemod
from typing import Any
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app.backtest.engine import EventDrivenBacktester
from app.core.clock import IST, NSECalendar, ist_datetime, to_ist
from app.core.config import AppConfig, load_app_config
from app.core.database import (
    MarketCandleRecord,
    OrderRecord,
    PositionRecord,
    RiskDecisionRecord,
    TradeSignalRecord,
    init_db,
)
from app.core.execution_guard import (
    assert_safe_execution_mode,
    is_live_mode_authorized,
)
from app.core.money import round_paise, to_decimal
from app.data.cache import LiveCandleCache
from app.data.instruments import InstrumentRegistry
from app.data.models import CandleBar
from app.data.providers import (
    MarketDataProvider,
    ProviderAuthenticationError,
    get_data_provider,
)
from app.data.validator import CandleIngestionValidator, aggregate_1m_to_nm
from app.execution.costs import NSECostEngine
from app.execution.gateway import BrokerOrderRequest, LiveAngelSmartAPIGateway, PaperBrokerGateway
from app.execution.paper_broker import PaperBroker
from app.market.indicators import (
    compute_atr_series,
    compute_higher_timeframe_ema,
    compute_opening_range,
    compute_session_vwap,
    compute_session_vwap_std,
    compute_time_of_day_rvol,
)
from app.portfolio.ledger import PortfolioLedger
from app.market.regime import VolatilityRegimeClassifier
from app.services.capital_router import CapitalTierRouter
from app.reporting.reports import generate_daily_report
from app.risk.engine import RiskEngine
from app.risk.var import PortfolioVaREngine
from app.services.notifications import WebhookNotificationService
from app.services.watchdog import FeedWatchdog
from app.strategy.etf_dual_momentum import ETFDualMomentumStrategy, ETFS
from app.strategy.orb.engine import ORBStrategyEngine

logger = logging.getLogger(__name__)


def checkpoint_database_wal(db_url: str) -> tuple[int, int, int]:
  """Performs an SQLite WAL TRUNCATE checkpoint if connected to SQLite."""
  if "sqlite" in db_url.lower():
    clean_path = db_url.replace("sqlite:///", "").replace("sqlite://", "")
    if clean_path and os.path.exists(clean_path):
      try:
        import sqlite3
        conn = sqlite3.connect(clean_path, timeout=30.0)
        row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE);").fetchone()
        conn.close()
        logger.info("Executed SQLite WAL checkpoint on %s: busy=%s, log=%s, checkpointed=%s", clean_path, row[0], row[1], row[2])
        return int(row[0]), int(row[1]), int(row[2])
      except Exception as e:
        logger.warning("WAL checkpoint failed: %s", e)
  return 0, 0, 0


def generate_realistic_session_bars(
    symbol: str,
    year: int,
    month: int,
    day: int,
    open_price: Decimal,
    breakout_multiplier: Decimal = Decimal("1.008"),
    peak_multiplier: Decimal = Decimal("1.036"),
    pullback_multiplier: Decimal = Decimal("1.022"),
) -> list[CandleBar]:
  """Generates a realistic 60-minute sequence of 1m NSE candles (09:15 to 10:14 IST) plus 15:00 IST bar."""
  bars: list[CandleBar] = []
  base = open_price
  for m in range(60):
    ts = ist_datetime(year, month, day, 9 + (15 + m) // 60, (15 + m) % 60)
    if m < 15:
      # Opening range formation (09:15 - 09:29 IST): tight range [base * 0.996, base * 1.004]
      o = (base * Decimal("0.999")).quantize(Decimal("0.05"))
      h = (base * Decimal("1.004")).quantize(Decimal("0.05"))
      l = (base * Decimal("0.996")).quantize(Decimal("0.05"))
      c = (base * Decimal("1.001")).quantize(Decimal("0.05"))
      vol = 25000
    elif 15 <= m < 20:
      # First 5m bar post-ORB (09:30 - 09:34 IST): breakout above ORH with high volume
      o = (base * Decimal("1.002")).quantize(Decimal("0.05"))
      c = (base * breakout_multiplier).quantize(Decimal("0.05"))
      h = max(o, c) + Decimal("0.50")
      l = min(o, c) - Decimal("0.25")
      vol = 85000
    elif 20 <= m < 35:
      # Smooth rally from breakout_multiplier to peak_multiplier (+3.6% > +2.5% trailing activation)
      prev_mult = breakout_multiplier + (peak_multiplier - breakout_multiplier) * Decimal(m - 20) / Decimal(15)
      curr_mult = breakout_multiplier + (peak_multiplier - breakout_multiplier) * Decimal(m - 19) / Decimal(15)
      o = (base * prev_mult).quantize(Decimal("0.05"))
      c = (base * curr_mult).quantize(Decimal("0.05"))
      h = c
      l = o
      vol = 45000
    else:
      # Pullback triggering trailing exit (-0.75% from peak)
      o = (base * peak_multiplier).quantize(Decimal("0.05"))
      c = (base * pullback_multiplier).quantize(Decimal("0.05"))
      h = o
      l = c
      vol = 30000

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
            source="SIMULATED_BENCHMARK",
        )
    )

  # Append 15:15 IST EOD liquidation bar
  last_c = bars[-1].close
  bars.append(
      CandleBar(
          symbol=symbol,
          interval_minutes=1,
          timestamp_utc=ist_datetime(year, month, day, 15, 15),
          open=last_c,
          high=last_c,
          low=last_c,
          close=last_c,
          volume=5000,
          source="SIMULATED_BENCHMARK",
      )
  )
  return bars


def run_benchmark_simulation(db_url: str = "sqlite:///./alphatrade_v2.db") -> dict:
  cfg = load_app_config(database_url=db_url, risk_profile_name="STANDARD_RESEARCH_100K")
  _, SessionLocal = init_db(db_url)
  with SessionLocal() as db:
    bt = EventDrivenBacktester(db, cfg)
    bars_reliance = generate_realistic_session_bars("RELIANCE", 2026, 11, 10, Decimal("1250.00"))
    bars_tcs = generate_realistic_session_bars("TCS", 2026, 11, 10, Decimal("4100.00"))
    summary = bt.run_backtest(
        bars_1m_by_symbol={"RELIANCE": bars_reliance, "TCS": bars_tcs},
        prev_closes_by_symbol={"RELIANCE": Decimal("1245.00"), "TCS": Decimal("4080.00")},
        historical_minute_volumes={"RELIANCE": [50000], "TCS": [50000]},
        dataset_id="NSE_BENCHMARK_2026_11_10",
    )
    daily_rep = generate_daily_report(db, bt.ledger, "2026-11-10")
    return {"summary": summary, "daily_report": daily_rep}


class ScheduledDailyRunner:
  """Automates intraday NSE trading sessions via APScheduler cron schedules (09:00 - 15:30 IST)."""

  def __init__(
      self,
      config: AppConfig | None = None,
      database_url: str | None = None,
      auto_start: bool = False,
      enable_intraday_poll: bool | None = None,
      symbols_universe: list[str] | None = None,
      options_engine: Any = None,
      options_resolver: Any = None,
      enable_options_runner: bool | None = None,
      worm_logger: Any = None,
      meta_ensemble: Any = None,
  ):
    assert_safe_execution_mode()
    self.config = config or load_app_config(database_url=database_url)
    self.db_url = self.config.database_url
    self._engine, self.SessionLocal = init_db(self.db_url)
    self.calendar = NSECalendar()
    self.provider: MarketDataProvider = get_data_provider(self.config.data_provider)
    self.live_gateway: LiveAngelSmartAPIGateway | None = None
    if is_live_mode_authorized():
      try:
        self.live_gateway = LiveAngelSmartAPIGateway()
        logger.info("ScheduledDailyRunner live execution bridge active with LiveAngelSmartAPIGateway")
      except Exception as e:
        logger.warning(f"Live broker gateway initialization deferred: {e}")
    self.notification_service = WebhookNotificationService()
    self.registry = InstrumentRegistry()
    self.risk_profile = self.config.strategy.risk_profiles[self.config.active_risk_profile]
    self.cost_profile = self.config.costs[self.config.active_cost_profile]
    self.cost_engine = NSECostEngine(self.cost_profile)
    self.var_engine = PortfolioVaREngine(self.db_url.removeprefix("sqlite:///"))
    self.risk_engine = RiskEngine(
        self.risk_profile,
        self.cost_engine,
        entry_cutoff_ist=self.config.strategy.entry_cutoff_ist,
        liquidation_start_ist=self.config.strategy.liquidation_start_ist,
        liquidation_deadline_ist=self.config.strategy.liquidation_deadline_ist,
        registry=self.registry,
        var_engine=self.var_engine,
    )
    self.strategy_engine = ORBStrategyEngine(
        self.config.strategy,
        self.registry,
        exclude_midday_chop=bool(getattr(self.risk_profile, "exclude_midday_chop", False)),
    )
    self.worm_logger = worm_logger
    self.meta_ensemble = meta_ensemble
    self.capital_router = CapitalTierRouter(worm_logger=self.worm_logger)
    self._protective_slm_orders: dict[str, str] = {}
    self.validator = CandleIngestionValidator()
    # NANO_5K profile targets low-price NSE stocks affordable with ₹5,000 capital.
    # Stocks selected are typically priced below ₹300/share allowing 10–25 shares
    # within the ₹4,000 max-deployed budget (80% of ₹5,000).
    _NANO_5K_LOW_PRICE_SYMBOLS: list[str] = [
        "TATASTEEL",   # ~₹140-180/share  → 22-28 shares at ₹4,000 budget
        "NTPC",        # ~₹320-380/share  → 10-12 shares
        "POWERGRID",   # ~₹290-320/share  → 12-13 shares
        "BEL",         # ~₹280-310/share  → 12-14 shares (Nifty 50, highly liquid)
        "WIPRO",       # ~₹260-300/share  → 13-15 shares
        "ITC",         # ~₹440-470/share  → 8-9 shares
    ]
    if symbols_universe is not None:
      self.symbols_universe = symbols_universe
    elif self.config.active_risk_profile == "NANO_5K":
      self.symbols_universe = _NANO_5K_LOW_PRICE_SYMBOLS
      logger.info(
          "NANO_5K profile active: restricting universe to %d low-price symbols: %s",
          len(_NANO_5K_LOW_PRICE_SYMBOLS),
          ", ".join(_NANO_5K_LOW_PRICE_SYMBOLS),
      )
    else:
      self.symbols_universe = [
          "RELIANCE",
          "TCS",
          "INFY",
          "HDFCBANK",
          "ICICIBANK",
          "SBIN",
          "BHARTIARTL",
          "ITC",
          "LT",
          "AXISBANK",
      ]
    self.prev_daily_closes: dict[str, Decimal] = {}
    self.candle_cache = LiveCandleCache(orb_minutes=self.config.strategy.opening_range_minutes)
    self._execution_lock = threading.RLock()
    self.scheduler = BackgroundScheduler(
        timezone=IST,
        daemon=True,
        job_defaults={"max_instances": 1, "coalesce": True},
    )
    self._is_active = False
    self._no_creds_logged_date: str | None = None
    self.recent_tick_latencies: list[dict[str, Any]] = []
    self.total_ticks_executed: int = 0

    if enable_intraday_poll is not None:
      self.enable_intraday_poll = enable_intraday_poll
    else:
      self.enable_intraday_poll = os.environ.get("ALPHATRADE_ENABLE_INTRADAY_POLLER", "").lower() in ("true", "1")
    self.options_engine = options_engine
    self.options_resolver = options_resolver
    self.last_weekly_sweep: dict[str, Any] | None = None
    if enable_options_runner is not None:
      self.enable_options_runner = enable_options_runner
    else:
      self.enable_options_runner = os.environ.get("ALPHATRADE_ENABLE_OPTIONS_RUNNER", "").lower() in ("true", "1")

    def _on_feed_recovered() -> None:
      if self.risk_engine.kill_switch_active and self.risk_engine.kill_switch_reason == "STALE_OR_INVALID_MARKET_DATA":
        logger.info("Watchdog feed recovered: resetting STALE_OR_INVALID_MARKET_DATA kill switch.")
        self.risk_engine.reset_kill_switch()

    self.watchdog = FeedWatchdog(
        staleness_threshold_seconds=180,
        notification_service=self.notification_service,
        on_stall_callback=lambda reason: self.risk_engine.trigger_kill_switch("STALE_OR_INVALID_MARKET_DATA"),
        on_recovery_callback=_on_feed_recovered,
        calendar=self.calendar,
    )

    # Phase 4.1/4.2 ETF Dual Momentum Strategy Runner Hook (Strictly PAPER Mode)
    self.etf_strategy = ETFDualMomentumStrategy(
        target_vol=Decimal("0.10"),
        trailing_stop_pct=Decimal("0.08"),
    )
    self.pending_etf_action: dict[str, Any] | None = None
    self.last_etf_evaluation_date: str | None = None
    self.etf_paper_gateway = PaperBrokerGateway(name="PAPER_ETF")

    self._register_jobs()
    if auto_start:
      self.start()

  def _register_jobs(self) -> None:
    # 1. 09:00 IST: Pre-market calendar and session check
    self.scheduler.add_job(
        self.job_pre_market_check,
        CronTrigger(day_of_week="mon-fri", hour=9, minute=0, timezone=IST),
        id="nse_pre_market_0900",
        name="Pre-Market Calendar Verification",
        replace_existing=True,
    )
    # 2. 09:15 IST: Market open & live candle ingestion initiation
    self.scheduler.add_job(
        self.job_market_open,
        CronTrigger(day_of_week="mon-fri", hour=9, minute=15, timezone=IST),
        id="nse_market_open_0915",
        name="Market Open & Live Ingestion Initiation",
        replace_existing=True,
    )
    # 3. 09:30 IST: Opening Range formation completion
    self.scheduler.add_job(
        self.job_opening_range_formed,
        CronTrigger(day_of_week="mon-fri", hour=9, minute=30, timezone=IST),
        id="nse_orb_formed_0930",
        name="Opening Range High/Low Formation",
        replace_existing=True,
    )
    # 4. 14:30 IST: Entry cutoff gate
    self.scheduler.add_job(
        self.job_entry_cutoff,
        CronTrigger(day_of_week="mon-fri", hour=14, minute=30, timezone=IST),
        id="nse_entry_cutoff_1430",
        name="Entry Cutoff Gate Enforcement",
        replace_existing=True,
    )
    # 5. 15:00 IST: EOD forced liquidation
    self.scheduler.add_job(
        self.job_eod_liquidation,
        CronTrigger(day_of_week="mon-fri", hour=15, minute=0, timezone=IST),
        id="nse_eod_liquidation_1500",
        name="Forced EOD Position Liquidation",
        replace_existing=True,
    )
    # 6. 15:35 IST: Daily ledger reconciliation and reporting
    self.scheduler.add_job(
        self.job_reconcile_and_report,
        CronTrigger(day_of_week="mon-fri", hour=15, minute=35, timezone=IST),
        id="nse_session_close_1535",
        name="Session Close, Reconciliation & Daily Metric Snapshot",
        replace_existing=True,
    )
    # 7. Feed Watchdog 30s Health Interval
    self.scheduler.add_job(
        self.job_watchdog_check,
        "interval",
        seconds=30,
        id="feed_watchdog_30s",
        name="Feed Staleness Watchdog",
        replace_existing=True,
    )
    # 8. 15:40 IST: SQLite WAL Checkpoint
    self.scheduler.add_job(
        self.job_wal_checkpoint,
        CronTrigger(day_of_week="mon-fri", hour=15, minute=40, timezone=IST),
        id="nse_wal_checkpoint_1540",
        name="Post-Market SQLite WAL Checkpoint",
        replace_existing=True,
    )
    # 9. 15:25 IST: ETF Dual Momentum Daily Post-Close Trailing Stop Check
    self.scheduler.add_job(
        self.job_etf_trailing_stop_check,
        CronTrigger(day_of_week="mon-fri", hour=15, minute=25, timezone=IST),
        id="nse_etf_trailing_stop_1525",
        name="ETF Dual Momentum 15:25 Post-Close Trailing Stop Check",
        replace_existing=True,
    )
    # 10. 09:10 IST: ETF Dual Momentum Monthly Rebalance Check
    self.scheduler.add_job(
        self.job_etf_monthly_rebalance,
        CronTrigger(day_of_week="mon-fri", hour=9, minute=10, timezone=IST),
        id="nse_etf_monthly_rebalance_0910",
        name="ETF Dual Momentum Monthly Rebalance Evaluation",
        replace_existing=True,
    )
    # 11. Friday 15:20 IST: Weekly Surplus Sweep Above Rs. 20,000 Cap
    self.scheduler.add_job(
        self.job_weekly_sweep,
        CronTrigger(day_of_week="fri", hour=15, minute=20, timezone=IST),
        id="nse_weekly_sweep_fri_1520",
        name="Weekly Surplus Sweep Above 20k Compounding Cap",
        replace_existing=True,
    )

    if self.enable_intraday_poll:
      self.enable_intraday_tick_job()

  def enable_intraday_tick_job(self) -> None:
    # Pending jobs are not replaced by APScheduler until scheduler startup.
    if self.scheduler.get_job("nse_intraday_tick"):
      return
    self.scheduler.add_job(
        self.job_intraday_tick,
        CronTrigger(day_of_week="mon-fri", hour="9-15", minute="*", timezone=IST),
        id="nse_intraday_tick",
        name="Live Market 1-Minute Candle Ingestion & ORB Breakout Evaluation",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

  def disable_intraday_tick_job(self) -> None:
    if self.scheduler.get_job("nse_intraday_tick"):
      self.scheduler.remove_job("nse_intraday_tick")

  def start(self) -> None:
    if not self.scheduler.running:
      self.scheduler.start()
      self._is_active = True
      logger.info("ScheduledDailyRunner started with %d intraday cron jobs.", len(self.scheduler.get_jobs()))

  def stop(self, wait: bool = False) -> None:
    if self.scheduler.running:
      self.scheduler.shutdown(wait=wait)
      self._is_active = False
      logger.info("ScheduledDailyRunner stopped.")

  @property
  def is_running(self) -> bool:
    return self.scheduler.running

  def get_jobs_summary(self) -> list[dict[str, Any]]:
    return [
        {
            "id": j.id,
            "name": j.name,
            "next_run_time": str(getattr(j, "next_run_time", None)),
            "trigger": str(j.trigger),
        }
        for j in self.scheduler.get_jobs()
    ]

  def get_telemetry_summary(self) -> dict[str, Any]:
    """Returns rolling latency distribution and execution telemetry."""
    latencies = [x["latency_ms"] for x in self.recent_tick_latencies]
    avg_lat = round(sum(latencies) / len(latencies), 2) if latencies else 0.0
    max_lat = max(latencies) if latencies else 0.0
    p95_idx = int(len(latencies) * 0.95)
    p95_lat = round(sorted(latencies)[p95_idx], 2) if latencies else 0.0
    return {
        "total_ticks_executed": self.total_ticks_executed,
        "recent_ticks_tracked": len(latencies),
        "avg_latency_ms": avg_lat,
        "max_latency_ms": max_lat,
        "p95_latency_ms": p95_lat,
        "latency_budget_ms": 500.0,
        "budget_compliant": max_lat <= 500.0 if latencies else True,
        "recent_latencies": self.recent_tick_latencies[-10:],
    }

  def job_watchdog_check(self, now_utc: datetime | None = None) -> dict[str, Any]:
    return self.watchdog.check_health(now_utc)

  def job_wal_checkpoint(self) -> dict[str, Any]:
    busy, log_f, chk_f = checkpoint_database_wal(self.db_url)
    return {
        "status": "CHECKPOINT_SUCCESS",
        "busy": busy,
        "log_frames": log_f,
        "checkpointed_frames": chk_f,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
    }

  def job_pre_market_check(self, now_utc: datetime | None = None) -> dict[str, Any]:
    ts = now_utc or datetime.now(timezone.utc)
    is_trading_day = self.calendar.is_trading_day(ts)
    session_state = self.calendar.get_session_state(ts)
    return {
        "timestamp_utc": ts.isoformat(),
        "is_trading_day": is_trading_day,
        "session_state": session_state,
    }

  def job_market_open(self, now_utc: datetime | None = None) -> str:
    ts = now_utc or datetime.now(timezone.utc)
    if not self.calendar.is_trading_day(ts):
      return f"Skipped non-trading day at {ts.isoformat()}"
    with self._execution_lock:
      return self._job_market_open_locked(ts)

  def _job_market_open_locked(self, ts: datetime) -> str:
    self.risk_engine.reset_kill_switch()
    with self.SessionLocal() as db:
      ledger = PortfolioLedger(db, self.risk_profile.reference_capital)
      broker = PaperBroker(db, ledger, self.cost_engine, self.risk_engine)
      broker.recover_state_after_restart()

      # If authorized for LIVE execution, synchronize available cash with Angel One RMS
      if is_live_mode_authorized() and self.live_gateway:
        try:
          margins = self.live_gateway.get_margins()
          if margins.available_cash > Decimal("0.00"):
            curr_cash = ledger.get_cash_balance()
            if curr_cash != margins.available_cash:
              diff = margins.available_cash - curr_cash
              ledger.record_ledger_movement(
                  timestamp_utc=ts,
                  entry_type="RMS_CASH_SYNC",
                  amount_inr=diff,
                  symbol=None,
                  reference_id=f"RMS_{int(timemod.time())}",
                  description=f"Synchronized available cash with Angel One RMS: Rs. {margins.available_cash}",
              )
              db.commit()
              logger.info(f"Synchronized PortfolioLedger cash with Angel One RMS: Rs. {margins.available_cash:,.2f}")
          if self.options_engine is not None and margins.available_cash > Decimal("0.00"):
            trading_budget, surplus = self.options_engine.compute_compounding_budget(margins.available_cash)
            self.options_engine.morning_budget_inr = trading_budget
            self.options_engine.session_trades_count = 0
            self.options_engine.session_realized_pnl = Decimal("0.00")
            self.options_engine.last_trade_won = None
            self.options_engine.orb_formed = False
            self.options_engine.orb_high = None
            self.options_engine.orb_low = None
            logger.info(
                "Options compounding budget initialized: Rs. %s (cap Rs. %s, surplus Rs. %s)",
                trading_budget, self.options_engine.COMPOUNDING_CAP_INR, surplus,
            )
        except Exception as e:
          logger.warning(f"Could not sync RMS margin at market open: {e}")

      # Lock daily capital tier once at market open (09:10 IST)
      tier_cash = ledger.get_cash_balance()
      if is_live_mode_authorized() and self.live_gateway:
        try:
          margins_for_tier = self.live_gateway.get_margins()
          if margins_for_tier.available_cash > Decimal("0.00"):
            tier_cash = margins_for_tier.available_cash
        except Exception as e:
          logger.debug("Using ledger cash for capital tier lock (RMS unavailable): %s", e)
      self.capital_router.evaluate_and_lock(tier_cash, now_utc=ts)

      # Execute pending zero-lookahead next-open ETF actions (trailing stop exits / rebalances)
      if self.pending_etf_action:
        try:
          self.execute_pending_etf_action(now_utc=ts)
        except Exception as e:
          logger.error("Failed to execute pending ETF action at market open: %s", e)

    return f"Market open & live candle ingestion initiated at {ts.isoformat()}"

  def job_opening_range_formed(self, now_utc: datetime | None = None) -> str:
    ts = now_utc or datetime.now(timezone.utc)
    return f"ORB formed at {ts.isoformat()}"

  def job_entry_cutoff(self, now_utc: datetime | None = None) -> str:
    ts = now_utc or datetime.now(timezone.utc)
    return f"Entry cutoff enforced at {ts.isoformat()}"

  def job_eod_liquidation(self, now_utc: datetime | None = None) -> dict[str, Any]:
    ts = now_utc or datetime.now(timezone.utc)
    dt_ist = to_ist(ts)
    session_date = dt_ist.strftime("%Y-%m-%d")
    if not self.calendar.is_trading_day(ts):
      return {"status": "SKIPPED_NON_TRADING_DAY", "session_date": session_date}
    with self._execution_lock:
      return self._job_eod_liquidation_locked(ts, dt_ist, session_date)

  def _job_eod_liquidation_locked(self, ts: datetime, dt_ist: datetime, session_date: str) -> dict[str, Any]:
    closed: list[dict[str, str]] = []
    with self.SessionLocal() as db:
      ledger = PortfolioLedger(db, self.risk_profile.reference_capital)
      broker = PaperBroker(
          db, ledger, self.cost_engine, self.risk_engine, notification_service=self.notification_service
      )
      broker.recover_state_after_restart()
      open_positions = ledger.get_open_positions()

      for pos in open_positions:
        if len(pos.symbol) > 3 and pos.symbol[-2:] in ("CE", "PE") and pos.symbol[-3].isdigit():
          if self.options_engine is not None and self.live_gateway is not None:
            from app.strategy.options_momentum import OptionPositionTracker
            con = (
                self.options_resolver.get_contract_by_symbol(pos.symbol)
                if self.options_resolver and hasattr(self.options_resolver, "get_contract_by_symbol")
                else None
            )
            tracker = OptionPositionTracker(
                position_id=pos.position_id,
                symbol=pos.symbol,
                token=con.token if con else "",
                option_type="CE" if pos.symbol.endswith("CE") else "PE",
                strike=con.strike if con else Decimal("0"),
                expiry=con.expiry if con else "",
                quantity=pos.quantity,
                entry_price=to_decimal(pos.entry_price),
                entry_time=pos.opened_at_utc,
                initial_stop_price=to_decimal(pos.initial_stop_price),
                current_stop_price=to_decimal(pos.current_stop_price),
                trailing_activation_price=to_decimal(pos.trailing_activation_price),
                trailing_activated=bool(pos.trailing_activated),
                highest_price_since_entry=to_decimal(pos.highest_price_since_entry),
            )
            opt_res = self._manage_open_option_position(tracker, ts, dt_ist, session_date)
            if opt_res.get("status") == "CLOSED":
              closed.append({
                  "symbol": pos.symbol,
                  "exit_price": str(opt_res.get("exit_price", pos.entry_price)),
                  "reason": str(opt_res.get("exit_reason", "EOD_FORCED_LIQUIDATION_1510")),
              })
          continue
        latest_market_price = self.candle_cache.get_latest_price(pos.symbol) if hasattr(self.candle_cache, "get_latest_price") else None
        if latest_market_price is None:
          bars = self.candle_cache.get_bars(pos.symbol) if hasattr(self.candle_cache, "get_bars") else []
          if bars:
            latest_market_price = bars[-1].close
        ref_price = to_decimal(latest_market_price or pos.current_stop_price or pos.entry_price)
        idem_key = f"EOD_LIQ_{pos.position_id}_{dt_ist.strftime('%H%M%S')}"
        if is_live_mode_authorized() and self.live_gateway:
          try:
            live_liq_req = BrokerOrderRequest(
                symbol=pos.symbol,
                side="SELL",
                quantity=pos.quantity,
                price=ref_price,
                order_type="MARKET",
                product_type="MIS",
                idempotency_key=idem_key,
            )
            live_resp = self.live_gateway.place_order(live_liq_req)
            if live_resp.status not in ("ACCEPTED", "FILLED"):
              logger.error(
                  f"Angel One EOD liquidation REJECTED for {pos.symbol}: {live_resp.rejection_reason} "
                  f"— leaving local position OPEN to retry on next tick."
              )
              continue
            logger.info(
                f"Angel One EOD liquidation CONFIRMED for {pos.symbol}: "
                f"broker_order_id={live_resp.broker_order_id} qty={pos.quantity}"
            )
          except Exception as e:
            logger.error(
                f"Angel One EOD liquidation exception for {pos.symbol}: {e} "
                f"— leaving local position OPEN to retry on next tick."
            )
            continue
        order, _ = broker.submit_order(
            idempotency_key=idem_key,
            symbol=pos.symbol,
            session_date=session_date,
            side="SELL",
            quantity=pos.quantity,
            reference_price=ref_price,
            timestamp_utc=ts,
        )
        order.reason = "EOD_FORCED_LIQUIDATION"
        fill = broker.execute_fill_on_bar(
            order,
            bar_open_price=ref_price,
            timestamp_utc=ts,
        )
        if fill:
          closed.append({
              "symbol": pos.symbol,
              "exit_price": str(fill.fill_price),
              "reason": "EOD_FORCED_LIQUIDATION",
          })
          if self.notification_service.is_configured:
            try:
              msg = self.notification_service.format_position_exit_message(
                  symbol=pos.symbol,
                  entry_price=to_decimal(pos.entry_price),
                  exit_price=to_decimal(pos.exit_price),
                  quantity=pos.quantity,
                  net_pnl_inr=to_decimal(pos.realized_pnl_inr),
                  exit_reason="EOD_FORCED_LIQUIDATION",
              )
              self.notification_service.send_message_sync(msg)
            except Exception as ne:
              logger.warning(f"Failed to dispatch liquidation alert: {ne}")

    return {
        "status": "LIQUIDATION_COMPLETE",
        "positions_closed": closed,
        "timestamp_ist": dt_ist.isoformat(),
    }

  def job_intraday_tick(
      self,
      now_utc: datetime | None = None,
      custom_bars_by_symbol: dict[str, list[CandleBar]] | None = None,
      symbols: list[str] | None = None,
  ) -> dict[str, Any]:
    """Live 1m candle ingestion, validation, ORB calculation, breakout execution, and trailing stop management."""
    with self._execution_lock:
      return self._job_intraday_tick_locked(
          now_utc=now_utc,
          custom_bars_by_symbol=custom_bars_by_symbol,
          symbols=symbols,
      )

  def _has_provider_credentials(self) -> bool:
    """Return True if the active broker data provider has credentials (or doesn't need any)."""
    pname = str(getattr(self.provider, "provider_name", "")).upper()
    if pname == "ANGEL_SMARTAPI":
      return bool(
          getattr(self.provider, "jwt_token", None)
          or (
              getattr(self.provider, "api_key", None)
              and getattr(self.provider, "client_code", None)
              and getattr(self.provider, "password", None)
              and getattr(self.provider, "totp_secret", None)
          )
      )
    if pname == "FYERS_V3":
      return bool(
          getattr(self.provider, "app_id", None)
          and getattr(self.provider, "access_token", None)
      )
    if pname == "UPSTOX_V3":
      return bool(getattr(self.provider, "access_token", None))
    return True

  def _skip_no_credentials(self, session_date: str, dt_ist: datetime) -> dict[str, Any]:
    pname = getattr(self.provider, "provider_name", "UNKNOWN")
    if self._no_creds_logged_date != session_date:
      logger.info(
          "Intraday tick skipped for %s: no %s credentials configured in PAPER mode "
          "(set ALPHATRADE_DATA_PROVIDER=YFINANCE for free cloud candles).",
          session_date,
          pname,
      )
      self._no_creds_logged_date = session_date
    return {
        "status": "SKIPPED_NO_CREDENTIALS",
        "provider": pname,
        "session_date": session_date,
        "timestamp_ist": dt_ist.isoformat(),
    }

  def _job_intraday_tick_locked(
      self,
      now_utc: datetime | None = None,
      custom_bars_by_symbol: dict[str, list[CandleBar]] | None = None,
      symbols: list[str] | None = None,
  ) -> dict[str, Any]:
    start_perf = timemod.perf_counter()
    ts = now_utc or datetime.now(timezone.utc)
    dt_ist = to_ist(ts)
    session_date = dt_ist.strftime("%Y-%m-%d")

    # Calendar check (skip if holiday unless custom bars provided for testing)
    if custom_bars_by_symbol is None and not self.calendar.is_trading_day(ts):
      return {
          "status": "SKIPPED_NON_TRADING_DAY",
          "session_date": session_date,
          "timestamp_ist": dt_ist.isoformat(),
      }

    # Market hours check (09:15 - 15:30 IST)
    ist_time = dt_ist.time()
    if custom_bars_by_symbol is None and (ist_time < time(9, 15) or ist_time >= time(15, 30)):
      return {
          "status": "MARKET_CLOSED",
          "session_date": session_date,
          "timestamp_ist": dt_ist.isoformat(),
      }

    # 15:00 IST Forced EOD Liquidation Check
    eod_time = datetime.strptime(self.config.strategy.liquidation_start_ist, "%H:%M").time()
    if ist_time >= eod_time:
      liq_res = self.job_eod_liquidation(ts)
      return {
          "status": "EOD_LIQUIDATION_WINDOW",
          "session_date": session_date,
          "timestamp_ist": dt_ist.isoformat(),
          "liquidation_result": liq_res,
      }

    if custom_bars_by_symbol is None and not is_live_mode_authorized() and not self._has_provider_credentials():
      return self._skip_no_credentials(session_date, dt_ist)

    summary: dict[str, Any] = {
        "status": "SUCCESS",
        "session_date": session_date,
        "timestamp_ist": dt_ist.isoformat(),
        "symbols_evaluated": 0,
        "signals_generated": [],
        "orders_placed": [],
        "orders_filled": [],
        "positions_closed": [],
        "open_positions_count": 0,
        "errors": [],
    }

    entry_cutoff = datetime.strptime(self.config.strategy.entry_cutoff_ist, "%H:%M").time()
    target_symbols = symbols or (list(custom_bars_by_symbol.keys()) if custom_bars_by_symbol else self.symbols_universe)
    if self.enable_options_runner and self.config.active_risk_profile == "NANO_5K" and custom_bars_by_symbol is None and symbols is None:
      # Focus 100% of micro-capital margin on NIFTY F&O; only monitor any already-open equity positions.
      with self.SessionLocal() as db:
        open_eq = db.query(PositionRecord).filter(PositionRecord.status == "OPEN").all()
        target_symbols = [p.symbol for p in open_eq if not (len(p.symbol) > 3 and p.symbol[-2:] in ("CE", "PE") and p.symbol[-3].isdigit())]

    # Check session rollover for live candle cache
    self.candle_cache.check_session_rollover(session_date)

    with self.SessionLocal() as db:
      ledger = PortfolioLedger(db, self.risk_profile.reference_capital)
      broker = PaperBroker(
          db, ledger, self.cost_engine, self.risk_engine, notification_service=self.notification_service
      )
      broker.recover_state_after_restart()

      active_tier = self.capital_router.get_active_tier(session_date)
      if active_tier is None:
        tier_cash = ledger.get_cash_balance()
        if is_live_mode_authorized() and self.live_gateway is not None:
          try:
            rms_cash = self.live_gateway.get_margins().available_cash
            if rms_cash > Decimal("0"):
              tier_cash = rms_cash
          except Exception:
            pass
        active_tier = self.capital_router.evaluate_and_lock(tier_cash, now_utc=ts)

      nifty_strongly_bearish = self._is_nifty_bearish_for_tick(custom_bars_by_symbol)

      for sym in target_symbols:
        try:
          # 1. Ingest 1m candles with Live Incremental Caching
          if custom_bars_by_symbol and sym in custom_bars_by_symbol:
            bars = custom_bars_by_symbol[sym]
            valid_bars = [b for b in bars if self.validator.validate_bar(b)[0]]
            self.candle_cache.update_bars(sym, valid_bars)
          else:
            cached_last_ts = self.candle_cache.get_last_timestamp(sym)
            if cached_last_ts is not None:
              fetch_start_utc = cached_last_ts + timedelta(minutes=1)
              if fetch_start_utc <= ts:
                new_raw = self.provider.fetch_1m_candles(sym, fetch_start_utc, ts)
                new_valid = [
                    b
                    for b in new_raw
                    if self.validator.validate_bar(b)[0]
                    and sym not in self.validator.quarantined_symbols
                ]
                self.candle_cache.update_bars(sym, new_valid)
            else:
              start_utc = ist_datetime(dt_ist.year, dt_ist.month, dt_ist.day, 9, 15)
              raw_bars = self.provider.fetch_1m_candles(sym, start_utc, ts)
              valid_bars = [
                  b
                  for b in raw_bars
                  if self.validator.validate_bar(b)[0]
                  and sym not in self.validator.quarantined_symbols
              ]
              self.candle_cache.update_bars(sym, valid_bars)

          valid_bars = self.candle_cache.get_bars(sym)
          if not valid_bars:
            continue

          summary["symbols_evaluated"] += 1
          latest_bar = valid_bars[-1]
          prev_close = self.prev_daily_closes.get(sym, valid_bars[0].open)
          lower_circuit, upper_circuit = self.registry.compute_price_bands(sym, prev_close)

          # 3. Position Management on Latest 1m Bar (trailing stops / stop-loss)
          open_pos = ledger.get_open_position_by_symbol(sym)
          if open_pos is not None:
            eval_res = self.risk_engine.evaluate_position_bar_1m(
                bar_open=latest_bar.open,
                bar_high=latest_bar.high,
                bar_low=latest_bar.low,
                bar_close=latest_bar.close,
                bar_timestamp_utc=latest_bar.timestamp_utc,
                initial_stop_price=to_decimal(open_pos.initial_stop_price),
                trailing_activation_price=to_decimal(open_pos.trailing_activation_price),
                trailing_drop_pct=to_decimal(open_pos.trailing_drop_pct),
                trailing_activated=bool(open_pos.trailing_activated),
                highest_price_since_entry=to_decimal(open_pos.highest_price_since_entry),
            )
            # Update trailing stop state
            if (
                open_pos.trailing_activated != eval_res.trailing_activated
                or open_pos.highest_price_since_entry != eval_res.highest_price_since_entry
                or open_pos.current_stop_price != eval_res.current_stop_price
            ):
              stop_changed = open_pos.current_stop_price != eval_res.current_stop_price
              open_pos.trailing_activated = eval_res.trailing_activated
              open_pos.highest_price_since_entry = eval_res.highest_price_since_entry
              open_pos.current_stop_price = eval_res.current_stop_price
              db.flush()
              if stop_changed and is_live_mode_authorized() and self.live_gateway:
                self._replace_protective_slm(sym, open_pos.quantity, eval_res.current_stop_price, latest_bar.timestamp_utc)

            # Execute exit if stop triggered (broker-first in LIVE mode)
            if eval_res.should_exit and eval_res.trigger_price is not None:
              exit_idem_key = f"LIVE_EXIT_{open_pos.position_id}_{latest_bar.timestamp_utc.strftime('%H%M%S')}"
              exit_exec_price = eval_res.trigger_price
              if is_live_mode_authorized() and self.live_gateway:
                slm_filled_resp = self._cancel_protective_slm(sym)
                if slm_filled_resp is not None and getattr(slm_filled_resp, "status", None) == "FILLED":
                  avg_p = getattr(slm_filled_resp, "average_price", None)
                  if avg_p is not None and avg_p > Decimal("0"):
                    exit_exec_price = avg_p
                  logger.info(
                      f"Protective SL-M already FILLED for {sym}: broker_order_id={slm_filled_resp.broker_order_id} "
                      f"price={exit_exec_price} — skipping duplicate MARKET SELL."
                  )
                else:
                  try:
                    live_exit_req = BrokerOrderRequest(
                        symbol=sym,
                        side="SELL",
                        quantity=open_pos.quantity,
                        price=eval_res.trigger_price,
                        order_type="MARKET",
                        product_type="MIS",
                        idempotency_key=exit_idem_key,
                    )
                    live_resp = self.live_gateway.place_order(live_exit_req)
                    if live_resp.status not in ("ACCEPTED", "FILLED"):
                      logger.error(
                          f"Angel One EXIT REJECTED for {sym}: {live_resp.rejection_reason} "
                          f"— keeping local position OPEN to retry on next tick."
                      )
                      continue
                    logger.info(
                        f"Angel One EXIT confirmed for {sym}: broker_order_id={live_resp.broker_order_id} "
                        f"reason={eval_res.exit_reason} price={eval_res.trigger_price}"
                    )
                  except Exception as e:
                    logger.error(
                        f"Angel One EXIT exception for {sym}: {e} "
                        f"— keeping local position OPEN to retry on next tick."
                    )
                    continue

              exit_order, _ = broker.submit_order(
                  idempotency_key=exit_idem_key,
                  symbol=sym,
                  session_date=session_date,
                  side="SELL",
                  quantity=open_pos.quantity,
                  reference_price=exit_exec_price,
                  timestamp_utc=latest_bar.timestamp_utc,
              )
              exit_order.reason = eval_res.exit_reason
              sell_fill = broker.execute_fill_on_bar(
                  exit_order,
                  bar_open_price=exit_exec_price,
                  timestamp_utc=latest_bar.timestamp_utc,
                  upper_circuit=upper_circuit,
                  lower_circuit=lower_circuit,
              )
              if sell_fill:
                summary["positions_closed"].append({
                    "symbol": sym,
                    "reason": eval_res.exit_reason,
                    "exit_price": str(sell_fill.fill_price),
                })
              continue

          # 4. Opening Range Formation (09:15 - 09:30 IST)
          orb_state = compute_opening_range(valid_bars, self.config.strategy.opening_range_minutes)
          if not orb_state.is_complete:
            continue

          # 5. Breakout Signal & Entry Evaluation (09:30 to 14:30 IST)
          if ist_time < entry_cutoff and open_pos is None:
            bars_5m = aggregate_1m_to_nm(valid_bars, 5)
            if not bars_5m:
              continue
            latest_5m = bars_5m[-1]
            vwap = compute_session_vwap(valid_bars)
            vwap_std = (
                compute_session_vwap_std(valid_bars, vwap)
                if self.config.strategy.require_vwap_volatility_cap
                else None
            )
            cum_vol = sum(b.volume for b in valid_bars)
            rvol_baselines = self._get_historical_rvol_baselines(db, sym, session_date, ist_time, cum_vol)
            rvol = compute_time_of_day_rvol(cum_vol, rvol_baselines)

            htf_ema = (
                compute_higher_timeframe_ema(
                    valid_bars,
                    htf_minutes=self.config.strategy.macro_timeframe_minutes,
                    period=self.config.strategy.macro_ema_period,
                )
                if self.config.strategy.require_macro_trend_alignment
                else None
            )

            regime_state = None
            if (
                getattr(self.config.strategy, "require_regime_filter", False)
                and len(valid_bars) >= getattr(self.config.strategy, "regime_min_bars", 20)
            ):
              clf = VolatilityRegimeClassifier(
                  min_bars=getattr(self.config.strategy, "regime_min_bars", 20),
                  max_iter=30,
              )
              clf.fit(
                  closes=[float(b.close) for b in valid_bars],
                  highs=[float(b.high) for b in valid_bars],
                  lows=[float(b.low) for b in valid_bars],
              )
              regime_state = clf.predict_current()

            sig_eval = self.strategy_engine.evaluate_5m_bar(
                bar_5m=latest_5m,
                orb_state=orb_state,
                vwap=vwap,
                rvol=rvol,
                estimated_spread_pct=Decimal("0.0005"),
                prev_daily_close=prev_close,
                nifty_strongly_bearish=nifty_strongly_bearish,
                htf_ema=htf_ema,
                vwap_std=vwap_std,
                regime_state=regime_state,
                exclude_midday_chop=active_tier.exclude_midday_chop if active_tier is not None else None,
            )

            if sig_eval.triggered and sig_eval.signal_id:
              # Check idempotency in DB
              existing_sig = db.query(TradeSignalRecord).filter_by(signal_id=sig_eval.signal_id).first()
              if existing_sig is None:
                trade_sig = TradeSignalRecord(
                    signal_id=sig_eval.signal_id,
                    symbol=sym,
                    session_date=session_date,
                    timestamp_utc=latest_bar.timestamp_utc,
                    direction="LONG",
                    signal_price=sig_eval.signal_price,
                    orb_high=sig_eval.orb_high,
                    orb_low=sig_eval.orb_low,
                    vwap=sig_eval.vwap,
                    rvol=sig_eval.rvol,
                    status="PROPOSED",
                    explanation=sig_eval.explanation,
                )
                db.add(trade_sig)
                db.flush()

                summary["signals_generated"].append({
                    "signal_id": sig_eval.signal_id,
                    "symbol": sym,
                    "price": str(sig_eval.signal_price),
                    "orb_high": str(sig_eval.orb_high),
                })

                # Risk Engine Evaluation
                atr_series = compute_atr_series(valid_bars, 14)
                latest_atr = atr_series[-1] if atr_series and atr_series[-1] is not None else None
                open_syms = {p.symbol for p in ledger.get_open_positions()}
                risk_dec = self.risk_engine.evaluate_entry_signal(
                    symbol=sym,
                    session_date=session_date,
                    signal_timestamp_utc=latest_bar.timestamp_utc,
                    candidate_entry_price=sig_eval.signal_price,
                    orb_low=orb_state.orb_low,
                    current_capital_inr=self.risk_profile.reference_capital,
                    available_cash_inr=ledger.get_cash_balance(),
                    deployed_exposure_inr=ledger.get_deployed_exposure(),
                    open_positions_Symbols=open_syms,
                    daily_realized_pnl_inr=ledger.get_daily_realized_pnl(session_date),
                    daily_unrealized_pnl_inr=ledger.get_daily_unrealized_pnl(),
                    atr_value=latest_atr,
                    bar_volume=latest_bar.volume,
                    max_fee_to_notional_pct=active_tier.max_fee_to_notional_pct if active_tier is not None else None,
                )

                risk_rec = RiskDecisionRecord(
                    signal_id=sig_eval.signal_id,
                    symbol=sym,
                    timestamp_utc=latest_bar.timestamp_utc,
                    approved=risk_dec.approved,
                    reason_code=risk_dec.reason_code,
                    approved_quantity=risk_dec.approved_quantity,
                    risk_budget_inr=risk_dec.risk_budget_inr,
                    cost_to_risk_ratio=risk_dec.cost_to_risk_ratio,
                    explanation=risk_dec.explanation,
                )
                db.add(risk_rec)
                db.flush()

                if risk_dec.approved and risk_dec.approved_quantity >= 1:
                  trade_sig.status = "APPROVED"
                  order, _ = broker.submit_order(
                      idempotency_key=f"LIVE_ENTRY_{sig_eval.signal_id}",
                      symbol=sym,
                      session_date=session_date,
                      side="BUY",
                      quantity=risk_dec.approved_quantity,
                      reference_price=latest_bar.close,
                      timestamp_utc=latest_bar.timestamp_utc,
                      signal_id=sig_eval.signal_id,
                  )
                  summary["orders_placed"].append({
                      "order_id": order.order_id,
                      "symbol": sym,
                      "qty": order.requested_qty,
                  })

                  # FIX: Gate the internal fill on Angel One ACCEPTANCE first (LIVE mode).
                  # Only record the internal position if the real broker confirms the order.
                  if is_live_mode_authorized() and self.live_gateway:
                    live_req = BrokerOrderRequest(
                        symbol=sym,
                        side="BUY",
                        quantity=risk_dec.approved_quantity,
                        price=latest_bar.close,
                        order_type="MARKET",
                        product_type="MIS",
                        idempotency_key=f"LIVE_ENTRY_{sig_eval.signal_id}",
                    )
                    try:
                      live_resp = self.live_gateway.place_order(live_req)
                    except Exception as e:
                      logger.error(f"Live entry order exception for {sym}: {e} — skipping internal fill to avoid phantom position")
                      trade_sig.status = "LIVE_GATEWAY_ERROR"
                      db.commit()
                      continue
                    if live_resp.status not in ("ACCEPTED", "FILLED"):
                      logger.error(
                          f"Angel One REJECTED entry for {sym}: {live_resp.rejection_reason} "
                          f"— skipping internal fill to avoid phantom position"
                      )
                      trade_sig.status = f"ANGEL_REJECTED_{live_resp.rejection_reason}"
                      db.commit()
                      continue
                    logger.info(
                        f"Angel One entry CONFIRMED for {sym}: broker_order_id={live_resp.broker_order_id} "
                        f"qty={risk_dec.approved_quantity} price={latest_bar.close}"
                    )

                  # Angel One confirmed (or paper mode) — now record internal fill
                  fill = broker.execute_fill_on_bar(
                      order,
                      bar_open_price=latest_bar.close,
                      timestamp_utc=latest_bar.timestamp_utc,
                      orb_low=orb_state.orb_low,
                      upper_circuit=upper_circuit,
                      lower_circuit=lower_circuit,
                  )
                  if fill:
                    trade_sig.status = "EXECUTED"
                    summary["orders_filled"].append({
                        "order_id": order.order_id,
                        "fill_id": fill.fill_id,
                        "symbol": sym,
                        "fill_price": str(fill.fill_price),
                    })
                    if is_live_mode_authorized() and self.live_gateway:
                      logger.info(
                          f"Internal ledger updated for LIVE position: {sym} "
                          f"qty={fill.quantity} @ {fill.fill_price}"
                      )
                      self._place_protective_slm(sym, fill.quantity, risk_dec.initial_stop_price, latest_bar.timestamp_utc)
                else:
                  trade_sig.status = f"REJECTED_{risk_dec.reason_code}"
                db.commit()

            elif (
                self.meta_ensemble is not None
                and active_tier is not None
                and ist_time < entry_cutoff
                and (
                    "VWAP_REVERSION" in active_tier.enabled_strategies
                    or "STAT_ARB" in active_tier.enabled_strategies
                )
            ):
              self._evaluate_meta_ensemble_for_symbol(
                  db=db,
                  ledger=ledger,
                  broker=broker,
                  sym=sym,
                  session_date=session_date,
                  valid_bars=valid_bars,
                  latest_bar=latest_bar,
                  orb_state=orb_state,
                  regime_state=regime_state,
                  active_tier=active_tier,
                  latest_atr=None,
                  upper_circuit=upper_circuit,
                  lower_circuit=lower_circuit,
                  summary=summary,
              )

        except ProviderAuthenticationError:
          if summary["symbols_evaluated"] == 0 and not is_live_mode_authorized():
            return self._skip_no_credentials(session_date, dt_ist)
          logger.warning(f"Auth error evaluating live tick for {sym}")
          summary["errors"].append({"symbol": sym, "error": "ProviderAuthenticationError"})
        except Exception as sym_err:
          logger.warning(f"Error evaluating live tick for {sym}: {sym_err}")
          summary["errors"].append({"symbol": sym, "error": str(sym_err)})

      summary["open_positions_count"] = len(ledger.get_open_positions())

      # Live Mark-to-Market valuation, cash balance & equity snapshot
      mark_prices = {
          sym: self.candle_cache.get_latest_price(sym)
          for sym in target_symbols
          if self.candle_cache.get_latest_price(sym) is not None
      }
      snap = ledger.take_snapshot(ts, mark_prices=mark_prices)
      summary["live_cash_inr"] = str(snap.cash_balance_inr)
      summary["deployed_exposure_inr"] = str(snap.deployed_exposure_inr)
      summary["unrealized_pnl_inr"] = str(snap.unrealized_pnl_inr)
      summary["net_equity_inr"] = str(snap.net_equity_inr)
      summary["candle_cache_stats"] = self.candle_cache.get_cache_stats()

      # Latency Telemetry Tracking
      elapsed_ms = (timemod.perf_counter() - start_perf) * 1000.0
      summary["latency_ms"] = round(elapsed_ms, 2)
      summary["latency_budget_exceeded"] = elapsed_ms > 500.0

      self.total_ticks_executed += 1
      self.recent_tick_latencies.append({
          "timestamp_ist": dt_ist.isoformat(),
          "latency_ms": round(elapsed_ms, 2),
          "symbols_evaluated": summary["symbols_evaluated"],
          "signals": len(summary["signals_generated"]),
          "orders": len(summary["orders_placed"]),
      })
      if len(self.recent_tick_latencies) > 100:
        self.recent_tick_latencies.pop(0)

      if elapsed_ms > 500.0:
        logger.warning(
            "Intraday tick evaluation exceeded 500ms budget: %.2f ms (symbols: %d)",
            elapsed_ms,
            summary["symbols_evaluated"],
        )

      if self.enable_options_runner and custom_bars_by_symbol is None:
        try:
          summary["options_tick"] = self.job_options_tick(now_utc=ts)
        except Exception as opt_err:
          logger.warning("Options runner tick failed: %s", opt_err)
          summary["options_tick"] = {"status": "ERROR", "error": str(opt_err)}

      if summary["symbols_evaluated"] > 0 or (
          isinstance(summary.get("options_tick"), dict)
          and summary["options_tick"].get("status") not in (None, "NO_NIFTY_DATA", "ERROR")
      ):
        self.watchdog.record_tick(ts)

      return summary

  def _manage_open_option_position(
      self,
      active_pos: Any,
      ts: datetime,
      dt_ist: datetime,
      session_date: str,
      option_ltp_override: Decimal | None = None,
  ) -> dict[str, Any]:
    """Polls LTP, updates trailing stops, and dispatches SELL exit when triggered."""
    ltp = option_ltp_override if option_ltp_override is not None else self.live_gateway.get_option_ltp(active_pos.token)
    if ltp is None or ltp <= Decimal("0"):
      return {"status": "OPTION_QUOTE_UNAVAILABLE", "symbol": active_pos.symbol}

    active_pos.update_mark_price(ltp)
    exit_reason = active_pos.check_exit_trigger(ltp, dt_ist.time())

    with self.SessionLocal() as db:
      db_pos = (
          db.query(PositionRecord)
          .filter(PositionRecord.position_id == active_pos.position_id, PositionRecord.status == "OPEN")
          .first()
      )
      if db_pos is not None:
        db_pos.current_stop_price = active_pos.current_stop_price
        db_pos.trailing_activated = active_pos.trailing_activated
        db_pos.highest_price_since_entry = active_pos.highest_price_since_entry
        db_pos.unrealized_pnl_inr = round_paise((ltp - active_pos.entry_price) * Decimal(active_pos.quantity))
        db.commit()

    if exit_reason is None:
      return {
          "status": "HOLDING",
          "symbol": active_pos.symbol,
          "ltp": str(ltp),
          "stop_price": str(active_pos.current_stop_price),
          "peak_price": str(active_pos.highest_price_since_entry),
          "trailing_activated": active_pos.trailing_activated,
      }

    exit_req = BrokerOrderRequest(
        symbol=active_pos.symbol,
        side="SELL",
        quantity=active_pos.quantity,
        order_type="MARKET",
        price=ltp,
        exchange="NFO",
        symbol_token=active_pos.token,
        product_type="INTRADAY",
        idempotency_key=f"FNO_EXIT_{active_pos.position_id}_{dt_ist.strftime('%H%M%S')}",
        tag=f"NIFTY_OPT_EXIT_{active_pos.option_type}",
    )
    resp = self.live_gateway.place_order(exit_req)
    if resp.status == "ACCEPTED" and resp.broker_order_id and hasattr(self.live_gateway, "get_order_status"):
      timemod.sleep(1.0)
      checked = self.live_gateway.get_order_status(resp.broker_order_id)
      if checked is not None:
        resp = checked
    if resp.status != "FILLED":
      return {"status": "EXIT_SUBMITTED", "broker_status": resp.status, "symbol": active_pos.symbol, "reason": exit_reason}

    exit_p = resp.average_price if resp.average_price and resp.average_price > Decimal("0") else ltp
    if self.options_engine.active_position is active_pos:
      closed = self.options_engine.on_position_closed(exit_p, exit_reason, ts)
      realized_pnl = closed.realized_pnl if closed else round_paise((exit_p - active_pos.entry_price) * Decimal(active_pos.quantity))
    else:
      realized_pnl = round_paise((exit_p - active_pos.entry_price) * Decimal(active_pos.quantity))

    with self.SessionLocal() as db:
      db.add(OrderRecord(
          order_id=resp.broker_order_id or f"ORD_EXIT_{active_pos.position_id}",
          session_date=session_date,
          idempotency_key=exit_req.idempotency_key,
          symbol=active_pos.symbol,
          side="SELL",
          requested_qty=active_pos.quantity,
          filled_qty=active_pos.quantity,
          reference_price=exit_p,
          status=resp.status,
          reason=exit_reason,
          created_at_utc=ts,
          updated_at_utc=ts,
      ))
      db_pos = (
          db.query(PositionRecord)
          .filter(PositionRecord.position_id == active_pos.position_id)
          .first()
      )
      if db_pos is not None:
        db_pos.status = "CLOSED"
        db_pos.exit_price = exit_p
        db_pos.exit_reason = exit_reason
        db_pos.realized_pnl_inr = realized_pnl
        db_pos.unrealized_pnl_inr = Decimal("0.00")
        db_pos.closed_at_utc = ts
      db.commit()
    return {
        "status": "CLOSED",
        "symbol": active_pos.symbol,
        "exit_price": str(exit_p),
        "exit_reason": exit_reason,
        "realized_pnl_inr": str(realized_pnl),
    }

  def job_options_tick(
      self,
      now_utc: datetime | None = None,
      custom_nifty_bars: list[CandleBar] | None = None,
      option_ltp_override: Decimal | None = None,
      expiry: str | None = None,
  ) -> dict[str, Any]:
    """Evaluates NIFTY options trend/ORB entry and manages active trailing-stop exits."""
    with self._execution_lock:
      return self._job_options_tick_locked(
          now_utc=now_utc,
          custom_nifty_bars=custom_nifty_bars,
          option_ltp_override=option_ltp_override,
          expiry=expiry,
      )

  def _evaluate_meta_ensemble_for_symbol(
      self,
      db: Any,
      ledger: PortfolioLedger,
      broker: PaperBroker,
      sym: str,
      session_date: str,
      valid_bars: list[CandleBar],
      latest_bar: CandleBar,
      orb_state: Any,
      regime_state: Any,
      active_tier: Any,
      latest_atr: Decimal | None,
      upper_circuit: Decimal | None,
      lower_circuit: Decimal | None,
      summary: dict[str, Any],
  ) -> None:
    try:
      ens_orders = self.meta_ensemble.evaluate_ensemble(sym, valid_bars, regime_state=regime_state)
    except Exception as exc:
      logger.warning("MetaStrategyEnsemble evaluation failed for %s: %s", sym, exc)
      return

    if latest_atr is None and len(valid_bars) >= 15:
      atr_series = compute_atr_series(valid_bars, 14)
      latest_atr = atr_series[-1] if atr_series else None

    allow_vwap = "VWAP_REVERSION" in active_tier.enabled_strategies
    allow_statarb = "STAT_ARB" in active_tier.enabled_strategies
    for ens_ord in ens_orders or []:
      if getattr(ens_ord, "side", "").upper() != "BUY":
        continue
      parts = [str(s).upper() for s in (getattr(ens_ord, "participating_strategies", None) or [])]
      if parts:
        is_allowed = any(
            (allow_vwap and "VWAP" in p) or (allow_statarb and "STAT" in p)
            for p in parts
        )
        if not is_allowed:
          continue
      open_syms = {p.symbol for p in ledger.get_open_positions()}
      ref_price = to_decimal(ens_ord.reference_price)
      stop_anchor = to_decimal(ens_ord.stop_loss_price) if getattr(ens_ord, "stop_loss_price", None) else orb_state.orb_low
      risk_dec = self.risk_engine.evaluate_entry_signal(
          symbol=sym,
          session_date=session_date,
          signal_timestamp_utc=latest_bar.timestamp_utc,
          candidate_entry_price=ref_price,
          orb_low=stop_anchor,
          current_capital_inr=self.risk_profile.reference_capital,
          available_cash_inr=ledger.get_cash_balance(),
          deployed_exposure_inr=ledger.get_deployed_exposure(),
          open_positions_Symbols=open_syms,
          daily_realized_pnl_inr=ledger.get_daily_realized_pnl(session_date),
          daily_unrealized_pnl_inr=ledger.get_daily_unrealized_pnl(),
          atr_value=latest_atr,
          bar_volume=latest_bar.volume,
          max_fee_to_notional_pct=active_tier.max_fee_to_notional_pct,
      )
      if not risk_dec.approved or risk_dec.approved_quantity <= 0:
        continue

      idem_key = f"ENSEMBLE_{ens_ord.ensemble_order_id}"
      order, _ = broker.submit_order(
          idempotency_key=idem_key,
          symbol=sym,
          session_date=session_date,
          side="BUY",
          quantity=risk_dec.approved_quantity,
          reference_price=ref_price,
          timestamp_utc=latest_bar.timestamp_utc,
          signal_id=ens_ord.ensemble_order_id,
      )
      summary["orders_placed"].append({"order_id": order.order_id, "symbol": sym, "qty": order.requested_qty})
      if is_live_mode_authorized() and self.live_gateway:
        try:
          live_resp = self.live_gateway.place_order(BrokerOrderRequest(
              symbol=sym,
              side="BUY",
              quantity=risk_dec.approved_quantity,
              price=ref_price,
              order_type="MARKET",
              product_type="MIS",
              idempotency_key=idem_key,
          ))
          if live_resp.status not in ("ACCEPTED", "FILLED"):
            continue
        except Exception as exc:
          logger.warning("Live MetaEnsemble order failed for %s: %s", sym, exc)
          continue
      fill = broker.execute_fill_on_bar(
          order,
          bar_open_price=ref_price,
          timestamp_utc=latest_bar.timestamp_utc,
          orb_low=stop_anchor,
          upper_circuit=upper_circuit,
          lower_circuit=lower_circuit,
      )
      if fill:
        summary["orders_filled"].append({
            "order_id": order.order_id,
            "fill_id": fill.fill_id,
            "symbol": sym,
            "fill_price": str(fill.fill_price),
        })
        if is_live_mode_authorized() and self.live_gateway:
          self._place_protective_slm(sym, fill.quantity, risk_dec.initial_stop_price, latest_bar.timestamp_utc)
      db.commit()
      break

  def _place_protective_slm(self, symbol: str, quantity: int, stop_price: Decimal, ts: datetime) -> None:
    if not self.live_gateway or quantity <= 0:
      return
    try:
      slm_req = BrokerOrderRequest(
          symbol=symbol,
          side="SELL",
          quantity=quantity,
          order_type="SL-M",
          trigger_price=stop_price,
          product_type="MIS",
          idempotency_key=f"LIVE_SLM_{symbol}_{ts.strftime('%H%M%S')}",
      )
      resp = self.live_gateway.place_order(slm_req)
      if resp.status in ("ACCEPTED", "FILLED") and resp.broker_order_id:
        self._protective_slm_orders[symbol] = resp.broker_order_id
        logger.info("Placed protective SL-M for %s qty=%d trigger=%s id=%s", symbol, quantity, stop_price, resp.broker_order_id)
    except Exception as exc:
      logger.warning("Failed to place protective SL-M for %s: %s", symbol, exc)

  def _cancel_protective_slm(self, symbol: str) -> Any | None:
    slm_id = self._protective_slm_orders.pop(symbol, None)
    if not slm_id or not self.live_gateway:
      return None
    if hasattr(self.live_gateway, "get_order_status"):
      try:
        status_resp = self.live_gateway.get_order_status(slm_id)
        if status_resp is not None and getattr(status_resp, "status", None) == "FILLED":
          logger.info(
              "Protective SL-M %s for %s is already FILLED at avg=%s",
              slm_id,
              symbol,
              getattr(status_resp, "average_price", None),
          )
          return status_resp
      except Exception as exc:
        logger.warning("Failed to check status of protective SL-M %s for %s: %s", slm_id, symbol, exc)
    if hasattr(self.live_gateway, "cancel_order"):
      try:
        self.live_gateway.cancel_order(slm_id)
      except Exception as exc:
        logger.warning("Failed to cancel protective SL-M %s for %s: %s", slm_id, symbol, exc)
    return None

  def _replace_protective_slm(self, symbol: str, quantity: int, stop_price: Decimal, ts: datetime) -> None:
    self._cancel_protective_slm(symbol)
    self._place_protective_slm(symbol, quantity, stop_price, ts)

  def _is_live_gateway_connected(self) -> bool:
    if not self.live_gateway:
      return False
    if hasattr(self.live_gateway, "is_connected"):
      return bool(self.live_gateway.is_connected())
    return bool(getattr(self.live_gateway, "connected", False))

  def _is_nifty_bearish_for_tick(
      self,
      custom_bars_by_symbol: dict[str, list[CandleBar]] | None,
  ) -> bool:
    nifty_bars: list[CandleBar] = []
    if custom_bars_by_symbol and "NIFTY" in custom_bars_by_symbol:
      nifty_bars = custom_bars_by_symbol["NIFTY"]
    else:
      nifty_bars = self.candle_cache.get_bars("NIFTY")
    if len(nifty_bars) < 15:
      return False
    nifty_orb = compute_opening_range(nifty_bars, self.config.strategy.opening_range_minutes)
    if not nifty_orb.is_complete or nifty_orb.orb_low is None:
      return False
    nifty_vwap = compute_session_vwap(nifty_bars)
    return self.strategy_engine.is_nifty_strongly_bearish(
        nifty_close=nifty_bars[-1].close,
        nifty_vwap=nifty_vwap,
        nifty_orb_low=nifty_orb.orb_low,
    )

  def _get_historical_rvol_baselines(self, db: Any, symbol: str, session_date: str, ist_time: time, fallback_cum_vol: int) -> list[int]:
    try:
      prior_rows = (
          db.query(MarketCandleRecord)
          .filter(MarketCandleRecord.symbol == symbol)
          .order_by(MarketCandleRecord.timestamp_utc.desc())
          .limit(2000)
          .all()
      )
      by_date: dict[str, int] = {}
      for row in prior_rows:
        ts_utc = row.timestamp_utc
        vol = row.volume
        dt_i = to_ist(ts_utc)
        d_str = dt_i.date().isoformat()
        if d_str >= session_date:
          continue
        if dt_i.time() <= ist_time:
          by_date[d_str] = by_date.get(d_str, 0) + int(vol or 0)
      baselines = [v for v in by_date.values() if v > 0]
      if baselines:
        return baselines
    except Exception:
      pass
    return [max(1, fallback_cum_vol // 2)]

  @staticmethod
  def _compute_nifty_rvol(nifty_bars: list[CandleBar]) -> float:
    if len(nifty_bars) < 2:
      return 1.0
    prior = nifty_bars[:-1]
    latest = nifty_bars[-1]
    vols = [b.volume for b in prior if b.volume > 0]
    if vols and latest.volume > 0:
      avg_vol = sum(vols) / len(vols)
      if avg_vol > 0:
        return round(latest.volume / avg_vol, 4)
    ranges = [float(b.high - b.low) for b in prior if b.high > b.low]
    latest_range = float(latest.high - latest.low)
    if ranges and latest_range > 0:
      avg_range = sum(ranges) / len(ranges)
      if avg_range > 0:
        return max(1.20, round(latest_range / avg_range, 4))
    return 1.20

  def _job_options_tick_locked(
      self,
      now_utc: datetime | None = None,
      custom_nifty_bars: list[CandleBar] | None = None,
      option_ltp_override: Decimal | None = None,
      expiry: str | None = None,
  ) -> dict[str, Any]:
    ts = now_utc or datetime.now(timezone.utc)
    dt_ist = to_ist(ts)
    session_date = dt_ist.strftime("%Y-%m-%d")

    if self.options_engine is None or self.options_resolver is None or self.live_gateway is None:
      return {"status": "OPTIONS_NOT_CONFIGURED"}
    if self.risk_engine.kill_switch_active:
      return {"status": "KILL_SWITCH_ACTIVE", "reason": self.risk_engine.kill_switch_reason}

    active_tier = self.capital_router.get_active_tier(session_date)
    if active_tier is None:
      tier_cash = self.risk_profile.reference_capital
      try:
        rms_cash = self.live_gateway.get_margins().available_cash
        if rms_cash > Decimal("0"):
          tier_cash = rms_cash
      except Exception:
        pass
      active_tier = self.capital_router.evaluate_and_lock(tier_cash, now_utc=ts)
    if (
        active_tier is not None
        and (active_tier.fno_paper_only or "OPTIONS_MOMENTUM" not in active_tier.enabled_strategies)
        and not getattr(self.live_gateway, "fno_paper_mode_only", False)
    ):
      return {"status": "FNO_BLOCKED_BY_CAPITAL_TIER", "tier": active_tier.tier_name}

    fno_paper_only = os.environ.get("ALPHATRADE_FNO_PAPER_ONLY", "true").lower() in ("true", "1", "yes")
    if fno_paper_only and not getattr(self.live_gateway, "fno_paper_mode_only", False):
      return {"status": "FNO_LIVE_BLOCKED"}

    if self.options_engine.active_position is None:
      with self.SessionLocal() as db:
        open_opt = (
            db.query(PositionRecord)
            .filter(PositionRecord.status == "OPEN")
            .all()
        )
        opt_recs = [p for p in open_opt if len(p.symbol) > 3 and p.symbol[-2:] in ("CE", "PE") and p.symbol[-3].isdigit()]
        if len(opt_recs) > 1:
          results = []
          for p_rec in opt_recs:
            con = (
                self.options_resolver.get_contract_by_symbol(p_rec.symbol)
                if hasattr(self.options_resolver, "get_contract_by_symbol")
                else None
            )
            from app.strategy.options_momentum import OptionPositionTracker
            tracker = OptionPositionTracker(
                position_id=p_rec.position_id,
                symbol=p_rec.symbol,
                token=con.token if con else "",
                option_type="CE" if p_rec.symbol.endswith("CE") else "PE",
                strike=con.strike if con else Decimal("0"),
                expiry=con.expiry if con else "",
                quantity=p_rec.quantity,
                entry_price=to_decimal(p_rec.entry_price),
                entry_time=p_rec.opened_at_utc,
                initial_stop_price=to_decimal(p_rec.initial_stop_price),
                current_stop_price=to_decimal(p_rec.current_stop_price),
                trailing_activation_price=to_decimal(p_rec.trailing_activation_price),
                trailing_activated=bool(p_rec.trailing_activated),
                highest_price_since_entry=to_decimal(p_rec.highest_price_since_entry),
            )
            results.append(self._manage_open_option_position(tracker, ts, dt_ist, session_date, option_ltp_override))
          return {"status": "MANAGING_MULTIPLE", "positions": results}
        for p_rec in opt_recs:
          con = (
              self.options_resolver.get_contract_by_symbol(p_rec.symbol)
              if hasattr(self.options_resolver, "get_contract_by_symbol")
              else None
          )
          from app.strategy.options_momentum import OptionPositionTracker
          self.options_engine.active_position = OptionPositionTracker(
              position_id=p_rec.position_id,
              symbol=p_rec.symbol,
              token=con.token if con else "",
              option_type="CE" if p_rec.symbol.endswith("CE") else "PE",
              strike=con.strike if con else Decimal("0"),
              expiry=con.expiry if con else "",
              quantity=p_rec.quantity,
              entry_price=to_decimal(p_rec.entry_price),
              entry_time=p_rec.opened_at_utc,
              initial_stop_price=to_decimal(p_rec.initial_stop_price),
              current_stop_price=to_decimal(p_rec.current_stop_price),
              trailing_activation_price=to_decimal(p_rec.trailing_activation_price),
              trailing_activated=bool(p_rec.trailing_activated),
              highest_price_since_entry=to_decimal(p_rec.highest_price_since_entry),
          )
          if self.options_engine.session_trades_count == 0:
            self.options_engine.session_trades_count = 1
          break

    active_pos = self.options_engine.active_position
    if active_pos is not None:
      return self._manage_open_option_position(active_pos, ts, dt_ist, session_date, option_ltp_override)

    # Reconcile any pending ACCEPTED live F&O entry order before placing a new one
    with self.SessionLocal() as db:
      pending_fno = (
          db.query(OrderRecord)
          .filter(OrderRecord.session_date == session_date, OrderRecord.side == "BUY", OrderRecord.status == "ACCEPTED")
          .all()
      )
      for p_ord in pending_fno:
        if len(p_ord.symbol) > 3 and p_ord.symbol[-2:] in ("CE", "PE") and p_ord.symbol[-3].isdigit():
          if hasattr(self.live_gateway, "get_order_status"):
            checked = self.live_gateway.get_order_status(p_ord.order_id)
            if checked and checked.status == "FILLED":
              con = (
                  self.options_resolver.get_contract_by_symbol(p_ord.symbol)
                  if hasattr(self.options_resolver, "get_contract_by_symbol")
                  else None
              )
              if con is not None:
                fill_p = checked.average_price if checked.average_price > Decimal("0") else to_decimal(p_ord.reference_price)
                fill_qty = checked.filled_quantity if checked.filled_quantity > 0 else p_ord.requested_qty
                pos = self.options_engine.on_order_filled(contract=con, fill_price=fill_p, fill_quantity=fill_qty, fill_time_utc=ts)
                p_ord.status = "FILLED"
                p_ord.filled_qty = fill_qty
                p_ord.updated_at_utc = ts
                db.add(PositionRecord(
                    position_id=pos.position_id,
                    symbol=pos.symbol,
                    session_date=session_date,
                    status="OPEN",
                    quantity=pos.quantity,
                    entry_price=pos.entry_price,
                    initial_stop_price=pos.initial_stop_price,
                    current_stop_price=pos.current_stop_price,
                    trailing_activation_price=pos.trailing_activation_price,
                    trailing_activated=pos.trailing_activated,
                    highest_price_since_entry=pos.highest_price_since_entry,
                    trailing_drop_pct=Decimal("0.10"),
                    opened_at_utc=ts,
                ))
                db.commit()
                return {"status": "ENTERED", "symbol": pos.symbol, "entry_price": str(pos.entry_price), "broker_order_id": p_ord.order_id}
            elif checked and checked.status in ("REJECTED", "CANCELLED"):
              p_ord.status = checked.status
              p_ord.updated_at_utc = ts
              db.commit()
              continue
          return {"status": "ENTRY_PENDING", "symbol": p_ord.symbol, "broker_order_id": p_ord.order_id}

    ist_time = dt_ist.time()
    allowed, block_reason = self.options_engine.can_open_new_trade(ist_time)
    if not allowed:
      return {"status": block_reason or "ENTRY_BLOCKED"}

    if custom_nifty_bars is not None:
      nifty_bars = custom_nifty_bars
    else:
      start_utc = ist_datetime(dt_ist.year, dt_ist.month, dt_ist.day, 9, 15)
      fetch_params = inspect.signature(self.provider.fetch_1m_candles).parameters
      if "symbol_token" in fetch_params:
        nifty_bars = self.provider.fetch_1m_candles("NIFTY", start_utc, ts, symbol_token="99926000")
      else:
        nifty_bars = self.provider.fetch_1m_candles("NIFTY", start_utc, ts)

    if not nifty_bars:
      return {"status": "NO_NIFTY_DATA"}

    if not self.options_engine.orb_formed:
      self.options_engine.update_opening_range([
          {"timestamp_utc": b.timestamp_utc, "high": b.high, "low": b.low}
          for b in nifty_bars
      ])
    if not self.options_engine.orb_formed:
      return {"status": "ORB_FORMING"}

    latest = nifty_bars[-1]
    nifty_rvol = self._compute_nifty_rvol(nifty_bars)
    reg = None
    regime_label: str | None = None
    if len(nifty_bars) >= 20:
      clf_pre = VolatilityRegimeClassifier(min_bars=20, max_iter=30)
      clf_pre.fit(
          closes=[float(b.close) for b in nifty_bars],
          highs=[float(b.high) for b in nifty_bars],
          lows=[float(b.low) for b in nifty_bars],
      )
      if clf_pre.is_trained:
        reg = clf_pre.predict_current()
        regime_label = reg.regime.value

    nearest_exp = expiry or (
        self.options_resolver.get_nearest_expiry("NIFTY")
        if hasattr(self.options_resolver, "get_nearest_expiry")
        else None
    )
    is_expiry_day = bool(nearest_exp and nearest_exp.upper() == dt_ist.strftime("%d%b%Y").upper())

    order_req = self.options_engine.evaluate_breakout(
        current_spot_price=latest.close,
        current_candle_close=latest.close,
        current_rvol=nifty_rvol,
        current_time_utc=ts,
        regime_label=regime_label,
        is_expiry_day=is_expiry_day,
    )
    if order_req is None:
      return {
          "status": "NO_BREAKOUT",
          "spot": str(latest.close),
          "orb_high": str(self.options_engine.orb_high),
          "orb_low": str(self.options_engine.orb_low),
      }

    opt_type = "CE" if order_req.symbol.endswith("CE") else "PE"
    if reg is not None:
      if (opt_type == "CE" and reg.bear_prob > 0.75) or (opt_type == "PE" and reg.bull_prob > 0.75):
        return {"status": "REGIME_FILTERED", "option_type": opt_type, "regime": reg.regime.value}

    rms = self.live_gateway.get_margins()
    avail_cash = rms.available_cash
    trading_budget, surplus_above_cap = self.options_engine.compute_compounding_budget(avail_cash)
    if self.options_engine.morning_budget_inr is None:
      self.options_engine.morning_budget_inr = trading_budget
    find_kwargs: dict[str, Any] = {
        "available_cash": trading_budget,
        "spot": latest.close,
        "option_type": opt_type,
        "min_premium": self.options_engine.MIN_OPTION_PREMIUM_INR,
    }
    if expiry is not None:
      find_kwargs["expiry"] = expiry
    find_params = inspect.signature(self.live_gateway.find_budget_option).parameters
    if "prefer_high_delta" in find_params:
      find_kwargs["prefer_high_delta"] = trading_budget >= Decimal("20000.00")
    contract, ltp = self.live_gateway.find_budget_option(self.options_resolver, **find_kwargs)
    if not contract:
      return {
          "status": "NO_AFFORDABLE_STRIKE",
          "available_cash_inr": str(avail_cash),
          "trading_budget_inr": str(trading_budget),
          "surplus_above_cap_inr": str(surplus_above_cap),
          "option_type": opt_type,
      }

    if hasattr(self.live_gateway, "get_option_spread_pct"):
      spread_pct = self.live_gateway.get_option_spread_pct(contract.token)
      if spread_pct is not None and spread_pct > Decimal("0.015"):
        return {
            "status": "SPREAD_TOO_WIDE",
            "spread_pct": str(spread_pct),
            "symbol": contract.symbol,
        }

    target_lots = self.options_engine.compute_target_lots(trading_budget, ltp, contract.lotsize)
    if target_lots < 1:
      return {
          "status": "NO_AFFORDABLE_STRIKE",
          "available_cash_inr": str(avail_cash),
          "trading_budget_inr": str(trading_budget),
          "option_type": opt_type,
      }
    order_qty = target_lots * contract.lotsize

    notional_inr = ltp * Decimal(order_qty)
    if notional_inr > Decimal("0"):
      is_paper_fno = getattr(self.live_gateway, "fno_paper_mode_only", False)
      est_rt_fee = (
          self.cost_engine.estimate_roundtrip_cost(order_qty, ltp)
          if is_paper_fno
          else self.cost_engine.estimate_fno_option_roundtrip_cost(order_qty, ltp)
      )
      fee_pct = est_rt_fee / notional_inr
      fee_cap = active_tier.max_fee_to_notional_pct if active_tier is not None else Decimal("0.0150")
      if fee_pct > fee_cap:
        return {
            "status": "FEE_TO_NOTIONAL_EXCEEDED",
            "fee_pct": str(fee_pct),
            "max_fee_pct": str(fee_cap),
            "estimated_roundtrip_fee_inr": str(est_rt_fee),
        }

    expiry_date = datetime.strptime(contract.expiry, "%d%b%Y").date()
    fno_risk = self.risk_engine.validate_fno_order(
        symbol=contract.symbol,
        quantity=order_qty,
        lotsize=contract.lotsize,
        premium=ltp,
        available_margin_inr=trading_budget,
        dte=(expiry_date - dt_ist.date()).days,
        max_premium_at_risk_inr=max(Decimal("850.00"), trading_budget * Decimal("0.90")),
    )
    if not fno_risk.approved:
      return {"status": "RISK_REJECTED", "reason": fno_risk.reason_code, "explanation": fno_risk.explanation}

    entry_req = BrokerOrderRequest(
        symbol=contract.symbol,
        side="BUY",
        quantity=order_qty,
        order_type="LIMIT",
        price=ltp,
        exchange="NFO",
        symbol_token=contract.token,
        product_type="INTRADAY",
        idempotency_key=f"FNO_ENTRY_{session_date}_{contract.symbol}_{dt_ist.strftime('%H%M%S')}",
        tag=f"NIFTY_OPT_ORB_{opt_type}",
    )
    resp = self.live_gateway.place_order(entry_req)
    if resp.status == "ACCEPTED" and resp.broker_order_id and hasattr(self.live_gateway, "get_order_status"):
      timemod.sleep(1.0)
      checked = self.live_gateway.get_order_status(resp.broker_order_id)
      if checked is not None:
        resp = checked
    if resp.status == "ACCEPTED" and resp.broker_order_id:
      with self.SessionLocal() as db:
        db.add(OrderRecord(
            order_id=resp.broker_order_id,
            session_date=session_date,
            idempotency_key=entry_req.idempotency_key,
            symbol=contract.symbol,
            side="BUY",
            requested_qty=order_qty,
            filled_qty=0,
            reference_price=ltp,
            status="ACCEPTED",
            reason=f"NIFTY_ORB_BREAKOUT_{opt_type}",
            created_at_utc=ts,
            updated_at_utc=ts,
        ))
        db.commit()
      return {"status": "ENTRY_PENDING", "symbol": contract.symbol, "broker_order_id": resp.broker_order_id}
    if resp.status != "FILLED":
      return {"status": "ENTRY_FAILED", "broker_status": resp.status, "symbol": contract.symbol}

    fill_p = resp.average_price if resp.average_price and resp.average_price > Decimal("0") else ltp
    fill_qty = resp.filled_quantity if resp.filled_quantity and resp.filled_quantity > 0 else contract.lotsize
    pos = self.options_engine.on_order_filled(contract=contract, fill_price=fill_p, fill_quantity=fill_qty, fill_time_utc=ts)
    with self.SessionLocal() as db:
      db.add(OrderRecord(
          order_id=resp.broker_order_id or f"ORD_{pos.position_id}",
          session_date=session_date,
          idempotency_key=entry_req.idempotency_key,
          symbol=pos.symbol,
          side="BUY",
          requested_qty=pos.quantity,
          filled_qty=pos.quantity,
          reference_price=pos.entry_price,
          status=resp.status,
          reason=f"NIFTY_ORB_BREAKOUT_{opt_type}",
          created_at_utc=ts,
          updated_at_utc=ts,
      ))
      db.add(PositionRecord(
          position_id=pos.position_id,
          symbol=pos.symbol,
          session_date=session_date,
          status="OPEN",
          quantity=pos.quantity,
          entry_price=pos.entry_price,
          initial_stop_price=pos.initial_stop_price,
          current_stop_price=pos.current_stop_price,
          trailing_activation_price=pos.trailing_activation_price,
          trailing_activated=pos.trailing_activated,
          highest_price_since_entry=pos.highest_price_since_entry,
          trailing_drop_pct=Decimal("0.10"),
          opened_at_utc=ts,
      ))
      db.commit()

    return {
        "status": "ENTERED",
        "symbol": pos.symbol,
        "entry_price": str(pos.entry_price),
        "quantity": pos.quantity,
        "stop_price": str(pos.current_stop_price),
        "target_price": str(pos.target_price_1),
        "broker_order_id": resp.broker_order_id,
    }

  def job_reconcile_and_report(self, now_utc: datetime | None = None) -> dict[str, Any]:
    ts = now_utc or datetime.now(timezone.utc)
    if not self.calendar.is_trading_day(ts):
      return {"status": "SKIPPED_NON_TRADING_DAY", "session_date": to_ist(ts).strftime("%Y-%m-%d")}
    session_date = to_ist(ts).strftime("%Y-%m-%d")
    with self.SessionLocal() as db:
      prof = self.config.strategy.risk_profiles[self.config.active_risk_profile]
      ledger = PortfolioLedger(db, prof.reference_capital)
      reconciled, msg = ledger.reconcile()
      daily_rep = generate_daily_report(db, ledger, session_date)

      if self.notification_service.is_configured:
        try:
          positions_today = db.query(PositionRecord).filter(PositionRecord.session_date == session_date).all()
          snap = ledger.take_snapshot(ts)
          msg_text = self.notification_service.format_eod_summary_message(
              session_date=session_date,
              starting_capital=prof.reference_capital,
              ending_cash=to_decimal(snap.cash_balance_inr),
              total_realized_pnl=to_decimal(snap.realized_pnl_inr),
              total_fees_paid=to_decimal(snap.total_fees_inr),
              trades_count=len(positions_today),
          )
          if hasattr(self.notification_service, "send_message_background"):
            self.notification_service.send_message_background(msg_text)
          else:
            self.notification_service.send_message_sync(msg_text)
        except Exception as e:
          logger.warning(f"Failed to dispatch EOD notification: {e}")

      checkpoint_database_wal(self.db_url)

      return {
          "session_date": session_date,
          "reconciled": reconciled,
          "message": msg,
          "daily_report": daily_rep,
      }

  def job_weekly_sweep(self, now_utc: datetime | None = None) -> dict[str, Any]:
    """Computes weekly surplus above the Rs. 20,000 compounding cap for withdrawal or SIP."""
    ts = now_utc or datetime.now(timezone.utc)
    session_date = to_ist(ts).strftime("%Y-%m-%d")
    if not self.calendar.is_trading_day(ts):
      return {"status": "SKIPPED_NON_TRADING_DAY", "session_date": session_date}
    if self.live_gateway is None or self.options_engine is None:
      return {"status": "SKIPPED_NO_LIVE_GATEWAY", "session_date": session_date}
    try:
      margins = self.live_gateway.get_margins()
      trading_budget, surplus = self.options_engine.compute_compounding_budget(margins.available_cash)
      sweep_info = {
          "status": "SWEEP_COMPUTED",
          "session_date": session_date,
          "available_cash_inr": str(margins.available_cash),
          "locked_trading_budget_inr": str(trading_budget),
          "compounding_cap_inr": str(self.options_engine.COMPOUNDING_CAP_INR),
          "weekly_withdrawable_surplus_inr": str(surplus),
      }
      self.last_weekly_sweep = sweep_info
      logger.info(
          "Weekly Sweep (%s): Available=Rs.%s | Locked Budget=Rs.%s | Withdrawable/SIP Surplus=Rs.%s",
          session_date, margins.available_cash, trading_budget, surplus,
      )
      return sweep_info
    except Exception as exc:
      logger.warning("Weekly sweep calculation failed: %s", exc)
      return {"status": "ERROR", "session_date": session_date, "error": str(exc)}

  # -------------------------------------------------------------------------
  # Phase 4.1/4.2 ETF Dual Momentum Paper Execution Engine
  # -------------------------------------------------------------------------
  def is_first_trading_day_of_month(self, ts: datetime) -> bool:
    """Returns True if ts is the first trading session of the calendar month."""
    dt = to_ist(ts)
    if not self.calendar.is_trading_day(ts):
      return False
    for day in range(1, dt.day):
      prior_ts = dt.replace(day=day, hour=10, minute=0, second=0, microsecond=0)
      if self.calendar.is_trading_day(prior_ts):
        return False
    return True

  def load_etf_daily_closes(self, up_to_date: str | None = None) -> dict[str, list[Decimal]]:
    """Loads historical daily closes for ETFS universe up to up_to_date."""
    import csv
    from pathlib import Path
    history: dict[str, list[Decimal]] = {s: [] for s in ETFS}
    data_dir = Path("data/historical_daily_etf")
    if data_dir.exists():
      for s in ETFS:
        csv_p = data_dir / f"{s}_1d.csv"
        if csv_p.exists():
          with csv_p.open(encoding="utf-8") as f:
            for r in csv.DictReader(f):
              if up_to_date is None or r["date"] <= up_to_date:
                history[s].append(to_decimal(r["close"]))
    return history

  def job_etf_trailing_stop_check(
      self,
      now_utc: datetime | None = None,
      session_date: str | None = None,
      etf_closes: dict[str, Decimal] | None = None,
  ) -> dict[str, Any]:
    """Daily 15:25 IST risk check: check open ETF position against 8% trailing stop."""
    assert_safe_execution_mode()
    ts = now_utc or datetime.now(timezone.utc)
    dt_ist = to_ist(ts)
    s_date = session_date or dt_ist.strftime("%Y-%m-%d")
    self.last_etf_evaluation_date = s_date

    if not self.calendar.is_trading_day(ts):
      return {"status": "NON_TRADING_DAY", "session_date": s_date}

    with self.SessionLocal() as db:
      ledger = PortfolioLedger(db, self.risk_profile.reference_capital)
      open_positions = {p.symbol: p for p in ledger.get_open_positions() if p.symbol in ETFS}

    symbol = self.etf_strategy.current_symbol
    if not symbol and open_positions:
      symbol = next(iter(open_positions.keys()))
      self.etf_strategy.current_symbol = symbol

    if not symbol:
      return {
          "status": "NO_OPEN_ETF_POSITION",
          "session_date": s_date,
          "trailing_stop_breached": False,
      }

    # Obtain current close price
    current_close = None
    if etf_closes and symbol in etf_closes:
      current_close = to_decimal(etf_closes[symbol])
    else:
      cached = self.candle_cache.get_bars(symbol)
      if cached:
        current_close = cached[-1].close
      else:
        history = self.load_etf_daily_closes(up_to_date=s_date)
        if history.get(symbol):
          current_close = history[symbol][-1]

    if current_close is None:
      logger.warning("No close price available for ETF %s on %s", symbol, s_date)
      return {
          "status": "MISSING_PRICE",
          "symbol": symbol,
          "session_date": s_date,
      }

    if self.etf_strategy.peak_price <= Decimal("0.00"):
      pos = open_positions.get(symbol)
      init_price = to_decimal(pos.entry_price) if pos else current_close
      self.etf_strategy.peak_price = init_price
      self.etf_strategy.active_stop_level = init_price * (Decimal("1.00") - self.etf_strategy.trailing_stop_pct)

    stop_breached = self.etf_strategy.check_trailing_stop(current_close)
    if stop_breached:
      self.pending_etf_action = {
          "action": "EXIT",
          "symbol": symbol,
          "reason": "TRAILING_STOP_8PCT_BREACH",
          "stop_price": str(round(self.etf_strategy.active_stop_level, 2)),
          "breach_close": str(round(current_close, 2)),
          "queued_at": ts.isoformat(),
          "session_date": s_date,
      }
      self.notification_service.send_alert(
          title="ETF Dual Momentum Trailing Stop Breached",
          message=(
              f"8% trailing stop breached for {symbol} at close ₹{current_close:.2f} "
              f"(stop was ₹{self.etf_strategy.active_stop_level:.2f}). Queued NEXT-OPEN exit."
          ),
          severity="WARNING",
          details=self.pending_etf_action,
      )
      return {
          "status": "TRAILING_STOP_BREACHED",
          "symbol": symbol,
          "stop_price": str(self.etf_strategy.active_stop_level),
          "breach_close": str(current_close),
          "pending_action": self.pending_etf_action,
      }

    return {
        "status": "STOP_ACTIVE_IN_TACT",
        "symbol": symbol,
        "peak_price": str(self.etf_strategy.peak_price),
        "stop_price": str(self.etf_strategy.active_stop_level),
        "current_close": str(current_close),
        "trailing_stop_breached": False,
    }

  def job_etf_monthly_rebalance(
      self,
      now_utc: datetime | None = None,
      force: bool = False,
      custom_history: dict[str, list[Decimal]] | None = None,
      open_prices: dict[str, Decimal] | None = None,
      execute_now: bool = False,
  ) -> dict[str, Any]:
    """Monthly rebalance check (first session of month) evaluated on t-1 close, executed next open."""
    assert_safe_execution_mode()
    ts = now_utc or datetime.now(timezone.utc)
    dt_ist = to_ist(ts)
    s_date = dt_ist.strftime("%Y-%m-%d")

    if not force and not self.is_first_trading_day_of_month(ts):
      return {"status": "NOT_FIRST_TRADING_DAY_OF_MONTH", "session_date": s_date}

    self.last_etf_evaluation_date = s_date

    with self.SessionLocal() as db:
      ledger = PortfolioLedger(db, self.risk_profile.reference_capital)
      open_etfs = {p.symbol: p for p in ledger.get_open_positions() if p.symbol in ETFS}

    curr_sym = next(iter(open_etfs.keys())) if open_etfs else None

    history = custom_history or self.load_etf_daily_closes(up_to_date=s_date)
    signal = self.etf_strategy.evaluate_rebalance_signal(history, signal_date=s_date)
    new_sym = signal.selected_symbol

    if curr_sym != new_sym:
      if curr_sym and new_sym:
        self.pending_etf_action = {
            "action": "REBALANCE_SWITCH",
            "exit_symbol": curr_sym,
            "buy_symbol": new_sym,
            "target_weight": str(signal.target_weight),
            "reason": f"MONTHLY_REBALANCE_{new_sym}",
            "session_date": s_date,
        }
      elif curr_sym and not new_sym:
        self.pending_etf_action = {
            "action": "EXIT",
            "symbol": curr_sym,
            "reason": "MONTHLY_REBALANCE_TO_CASH",
            "session_date": s_date,
        }
      elif not curr_sym and new_sym:
        self.pending_etf_action = {
            "action": "BUY",
            "symbol": new_sym,
            "target_weight": str(signal.target_weight),
            "reason": f"MONTHLY_REBALANCE_BUY_{new_sym}",
            "session_date": s_date,
        }
    elif new_sym:
      self.pending_etf_action = {
          "action": "REBALANCE_WEIGHT",
          "symbol": new_sym,
          "target_weight": str(signal.target_weight),
          "reason": "MONTHLY_REBALANCE_WEIGHT_UPDATE",
          "session_date": s_date,
      }
    else:
      self.pending_etf_action = None

    self.notification_service.send_alert(
        title="ETF Dual Momentum Monthly Rebalance Evaluated",
        message=f"Rebalance signal for {s_date}: Selected {new_sym or 'CASH'} with target weight {signal.target_weight * 100:.1f}%.",
        severity="INFO",
        details={"signal": signal.__dict__, "pending_action": self.pending_etf_action},
    )

    if execute_now or dt_ist.time() >= time(9, 15):
      exec_res = self.execute_pending_etf_action(now_utc=ts, open_prices=open_prices)
      return {
          "status": "REBALANCED_AND_EXECUTED",
          "signal": signal,
          "execution": exec_res,
          "session_date": s_date,
      }

    return {
        "status": "REBALANCE_SIGNAL_QUEUED",
        "signal": signal,
        "pending_action": self.pending_etf_action,
        "session_date": s_date,
    }

  def execute_pending_etf_action(
      self,
      now_utc: datetime | None = None,
      open_prices: dict[str, Decimal] | None = None,
  ) -> dict[str, Any]:
    """Executes queued ETF action at market open with zero lookahead."""
    assert_safe_execution_mode()
    with self._execution_lock:
      return self._execute_pending_etf_action_locked(now_utc=now_utc, open_prices=open_prices)

  def _execute_pending_etf_action_locked(
      self,
      now_utc: datetime | None = None,
      open_prices: dict[str, Decimal] | None = None,
  ) -> dict[str, Any]:

    if not self.pending_etf_action:
      return {"status": "NO_PENDING_ACTION"}

    if self.risk_engine.kill_switch_active:
      logger.warning("ETF execution blocked by kill switch: %s", self.risk_engine.kill_switch_reason)
      return {
          "status": "BLOCKED_BY_KILL_SWITCH",
          "reason": self.risk_engine.kill_switch_reason,
      }

    ts = now_utc or datetime.now(timezone.utc)
    dt_ist = to_ist(ts)
    s_date = self.pending_etf_action.get("session_date") or dt_ist.strftime("%Y-%m-%d")
    action_type = self.pending_etf_action.get("action")
    executed_fills = []

    with self.SessionLocal() as db:
      ledger = PortfolioLedger(db, self.risk_profile.reference_capital)
      broker = PaperBroker(
          db, ledger, self.cost_engine, self.risk_engine, notification_service=self.notification_service
      )
      broker.recover_state_after_restart()

      # Helper for exit execution
      def _execute_exit(sym: str, reason_str: str) -> dict[str, Any] | None:
        pos = ledger.get_open_position_by_symbol(sym)
        if not pos or pos.quantity <= 0:
          return None
        exit_p = (open_prices.get(sym) if open_prices and sym in open_prices else None) or to_decimal(pos.current_stop_price or pos.entry_price)
        exit_idem_key = f"ETF_EXIT_{pos.position_id}_{dt_ist.strftime('%H%M%S')}"
        gw_req = BrokerOrderRequest(
            symbol=sym,
            side="SELL",
            quantity=pos.quantity,
            price=exit_p,
            order_type="MARKET",
            product_type="CNC",
            idempotency_key=exit_idem_key,
        )
        etf_gw = (
            self.live_gateway
            if (is_live_mode_authorized() and self._is_live_gateway_connected())
            else self.etf_paper_gateway
        )
        gw_resp = etf_gw.place_order(gw_req)
        if etf_gw is self.live_gateway and gw_resp.status not in ("ACCEPTED", "FILLED"):
          logger.error(f"Live ETF exit rejected for {sym}: {gw_resp.status} ({gw_resp.rejection_reason})")
          return None
        order, _ = broker.submit_order(
            idempotency_key=exit_idem_key,
            symbol=sym,
            session_date=s_date,
            side="SELL",
            quantity=pos.quantity,
            reference_price=exit_p,
            timestamp_utc=ts,
        )
        order.reason = reason_str
        fill = broker.execute_fill_on_bar(order, bar_open_price=exit_p, timestamp_utc=ts)
        fill_res = {
            "order_id": order.order_id,
            "broker_order_id": gw_resp.broker_order_id,
            "symbol": sym,
            "side": "SELL",
            "quantity": pos.quantity,
            "fill_price": str(fill.fill_price) if fill else str(exit_p),
            "reason": reason_str,
        }
        self.notification_service.send_alert(
            title="ETF Dual Momentum Position Closed",
            message=f"Filled NEXT-OPEN exit for {sym}: {pos.quantity} shares @ ₹{fill_res['fill_price']}",
            severity="INFO",
            details=fill_res,
        )
        return fill_res

      # Helper for buy execution
      def _execute_buy(sym: str, weight: Decimal, reason_str: str) -> dict[str, Any] | None:
        buy_p = (open_prices.get(sym) if open_prices and sym in open_prices else None)
        if buy_p is None:
          h = self.load_etf_daily_closes(up_to_date=s_date)
          if h.get(sym):
            buy_p = h[sym][-1]
          else:
            buy_p = Decimal("200.00")
        cash_avail = ledger.get_cash_balance()
        target_allocation = (cash_avail * weight * Decimal("0.99")).quantize(Decimal("0.01"))
        qty = int(target_allocation // buy_p)
        if qty <= 0:
          return None
        buy_idem_key = f"ETF_BUY_{sym}_{dt_ist.strftime('%H%M%S')}"
        gw_req = BrokerOrderRequest(
            symbol=sym,
            side="BUY",
            quantity=qty,
            price=buy_p,
            order_type="MARKET",
            product_type="CNC",
            idempotency_key=buy_idem_key,
        )
        etf_gw = (
            self.live_gateway
            if (is_live_mode_authorized() and self._is_live_gateway_connected())
            else self.etf_paper_gateway
        )
        gw_resp = etf_gw.place_order(gw_req)
        if etf_gw is self.live_gateway and gw_resp.status not in ("ACCEPTED", "FILLED"):
          logger.error(f"Live ETF buy rejected for {sym}: {gw_resp.status} ({gw_resp.rejection_reason})")
          return None
        order, _ = broker.submit_order(
            idempotency_key=buy_idem_key,
            symbol=sym,
            session_date=s_date,
            side="BUY",
            quantity=qty,
            reference_price=buy_p,
            timestamp_utc=ts,
        )
        order.reason = reason_str
        fill = broker.execute_fill_on_bar(order, bar_open_price=buy_p, timestamp_utc=ts)
        fill_p = fill.fill_price if fill else buy_p
        self.etf_strategy.current_symbol = sym
        self.etf_strategy.peak_price = fill_p
        self.etf_strategy.active_stop_level = fill_p * (Decimal("1.00") - self.etf_strategy.trailing_stop_pct)
        self.etf_strategy.current_weight = weight
        self.etf_strategy.cash_weight = Decimal("1.00") - weight
        fill_res = {
            "order_id": order.order_id,
            "broker_order_id": gw_resp.broker_order_id,
            "symbol": sym,
            "side": "BUY",
            "quantity": qty,
            "fill_price": str(fill_p),
            "reason": reason_str,
        }
        self.notification_service.send_alert(
            title="ETF Dual Momentum Position Opened",
            message=f"Filled NEXT-OPEN buy for {sym}: {qty} shares @ ₹{fill_res['fill_price']} (weight: {weight * 100:.1f}%)",
            severity="INFO",
            details=fill_res,
        )
        return fill_res

      if action_type == "EXIT":
        res = _execute_exit(self.pending_etf_action["symbol"], self.pending_etf_action.get("reason", "ETF_EXIT"))
        if res:
          executed_fills.append(res)
        self.etf_strategy.current_symbol = None
        self.etf_strategy.current_weight = Decimal("0.00")
        self.etf_strategy.cash_weight = Decimal("1.00")
        self.etf_strategy.active_stop_level = Decimal("0.00")

      elif action_type == "BUY":
        tgt_weight = to_decimal(self.pending_etf_action["target_weight"])
        res = _execute_buy(self.pending_etf_action["symbol"], tgt_weight, self.pending_etf_action.get("reason", "ETF_BUY"))
        if res:
          executed_fills.append(res)

      elif action_type == "REBALANCE_SWITCH":
        exit_res = _execute_exit(self.pending_etf_action["exit_symbol"], self.pending_etf_action.get("reason", "ETF_SWITCH_EXIT"))
        if exit_res:
          executed_fills.append(exit_res)
        tgt_weight = to_decimal(self.pending_etf_action["target_weight"])
        buy_res = _execute_buy(self.pending_etf_action["buy_symbol"], tgt_weight, self.pending_etf_action.get("reason", "ETF_SWITCH_BUY"))
        if buy_res:
          executed_fills.append(buy_res)

      elif action_type == "REBALANCE_WEIGHT":
        tgt_weight = to_decimal(self.pending_etf_action["target_weight"])
        rebal_sym = self.pending_etf_action.get("symbol") or self.etf_strategy.current_symbol
        if rebal_sym:
          open_etf = next((p for p in ledger.get_open_positions() if p.symbol == rebal_sym), None)
          cur_qty = open_etf.quantity if open_etf else 0
          px = open_prices.get(rebal_sym) if open_prices else None
          if px is None:
            px = self.candle_cache.get_latest_price(rebal_sym) or (
                to_decimal(open_etf.entry_price) if open_etf else Decimal("200.00")
            )
          total_eq = ledger.get_cash_balance() + (Decimal(cur_qty) * px)
          target_qty = int((total_eq * tgt_weight * Decimal("0.99")) // px) if px > Decimal("0") else cur_qty
          delta_qty = target_qty - cur_qty
          etf_gw = (
              self.live_gateway
              if (is_live_mode_authorized() and self._is_live_gateway_connected())
              else self.etf_paper_gateway
          )
          if delta_qty > 0:
            buy_idem = f"ETF_REBAL_BUY_{rebal_sym}_{dt_ist.strftime('%H%M%S')}"
            gw_resp = etf_gw.place_order(BrokerOrderRequest(
                symbol=rebal_sym, side="BUY", quantity=delta_qty, price=px,
                order_type="MARKET", product_type="CNC", idempotency_key=buy_idem,
            ))
            if etf_gw is not self.live_gateway or gw_resp.status in ("ACCEPTED", "FILLED"):
              ord_rec, _ = broker.submit_order(
                  idempotency_key=buy_idem, symbol=rebal_sym, session_date=s_date,
                  side="BUY", quantity=delta_qty, reference_price=px, timestamp_utc=ts,
              )
              ord_rec.reason = "MONTHLY_REBALANCE_WEIGHT_INCREASE"
              fill = broker.execute_fill_on_bar(ord_rec, bar_open_price=px, timestamp_utc=ts)
              if fill:
                executed_fills.append({
                    "order_id": ord_rec.order_id, "broker_order_id": gw_resp.broker_order_id,
                    "symbol": rebal_sym, "side": "BUY", "quantity": delta_qty,
                    "fill_price": str(fill.fill_price), "reason": ord_rec.reason,
                })
          elif delta_qty < 0 and open_etf is not None:
            sell_qty = min(abs(delta_qty), cur_qty)
            if sell_qty > 0:
              sell_idem = f"ETF_REBAL_SELL_{rebal_sym}_{dt_ist.strftime('%H%M%S')}"
              gw_resp = etf_gw.place_order(BrokerOrderRequest(
                  symbol=rebal_sym, side="SELL", quantity=sell_qty, price=px,
                  order_type="MARKET", product_type="CNC", idempotency_key=sell_idem,
              ))
              if etf_gw is not self.live_gateway or gw_resp.status in ("ACCEPTED", "FILLED"):
                ord_rec, _ = broker.submit_order(
                    idempotency_key=sell_idem, symbol=rebal_sym, session_date=s_date,
                    side="SELL", quantity=sell_qty, reference_price=px, timestamp_utc=ts,
                )
                ord_rec.reason = "MONTHLY_REBALANCE_WEIGHT_DECREASE"
                fill = broker.execute_fill_on_bar(ord_rec, bar_open_price=px, timestamp_utc=ts)
                if fill:
                  executed_fills.append({
                      "order_id": ord_rec.order_id, "broker_order_id": gw_resp.broker_order_id,
                      "symbol": rebal_sym, "side": "SELL", "quantity": sell_qty,
                      "fill_price": str(fill.fill_price), "reason": ord_rec.reason,
                  })
        self.etf_strategy.current_weight = tgt_weight
        self.etf_strategy.cash_weight = Decimal("1.00") - tgt_weight

      self.pending_etf_action = None

    return {
        "status": "EXECUTED",
        "action": action_type,
        "fills": executed_fills,
        "session_date": s_date,
    }


if __name__ == "__main__":
  res = run_benchmark_simulation()
  print("Benchmark completed:", res["summary"])
