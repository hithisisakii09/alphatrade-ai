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
    UserRecord,
    init_db,
)
from app.core.execution_guard import (
    assert_safe_execution_mode,
    is_live_mode_authorized,
)
from app.core.money import round_paise, to_decimal
from app.core.universe import NANO_5K_SYMBOLS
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
from app.services import runner_equity, runner_etf, runner_options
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


from app.services.runner_equity import generate_realistic_session_bars, run_benchmark_simulation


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
    if symbols_universe is not None:
      self.symbols_universe = symbols_universe
    elif self.config.active_risk_profile == "NANO_5K":
      self.symbols_universe = list(NANO_5K_SYMBOLS)
      logger.info(
          "NANO_5K profile active: restricting universe to %d low-price symbols: %s",
          len(NANO_5K_SYMBOLS),
          ", ".join(NANO_5K_SYMBOLS),
      )
    else:
      self.symbols_universe = [
          "RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK",
          "SBIN", "BHARTIARTL", "ITC", "LT", "AXISBANK",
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
    self.streaming_handler: Any = None
    self.ws_client: Any = None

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
    self.watchdog.register_active_symbols(self.symbols_universe)
    if getattr(self.risk_engine, "notification_service", None) is None:
      self.risk_engine.notification_service = self.notification_service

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
      if self.enable_intraday_poll and self.streaming_handler is not None:
        from app.services.runner_equity import ensure_websocket_streaming
        ensure_websocket_streaming(self)
      logger.info("ScheduledDailyRunner started with %d intraday cron jobs.", len(self.scheduler.get_jobs()))

  def stop(self, wait: bool = False) -> None:
    if getattr(self, "ws_client", None) is not None:
      self.ws_client.stop()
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
            "next_run_time": to_ist(nrt).isoformat() if (nrt := getattr(j, "next_run_time", None)) is not None else "None",
            "trigger": str(j.trigger),
        }
        for j in self.scheduler.get_jobs()
    ]

  def get_telemetry_summary(self) -> dict[str, Any]:
    """Returns rolling latency distribution and execution telemetry."""
    def summarize(values: list[float]) -> tuple[float | None, float | None, float | None]:
      if not values:
        return None, None, None
      ordered = sorted(values)
      return (
          round(sum(values) / len(values), 2),
          round(max(values), 2),
          round(ordered[min(len(values) - 1, int(len(values) * 0.95))], 2),
      )
    def field_values(field: str, fallback: str) -> list[float]:
      return [float(s[field] if s.get(field) is not None else s.get(fallback, 0.0)) for s in self.recent_tick_latencies]
    ta, tm, tp = summarize(field_values("total_tick_ms", "latency_ms"))
    ba, bm, bp = summarize(field_values("broker_fetch_ms", "broker_fetch_ms"))
    ca, cm, cp = summarize(field_values("compute_ms", "compute_ms"))
    return {
        "total_ticks_executed": self.total_ticks_executed,
        "recent_ticks_tracked": len(self.recent_tick_latencies),
        "total_tick_ms": ta,
        "broker_fetch_ms": ba,
        "compute_ms": ca,
        "avg_total_tick_ms": ta,
        "avg_broker_fetch_ms": ba,
        "avg_compute_ms": ca,
        "p95_total_tick_ms": tp,
        "p95_broker_fetch_ms": bp,
        "p95_compute_ms": cp,
        "max_total_tick_ms": tm,
        "max_broker_fetch_ms": bm,
        "max_compute_ms": cm,
        "avg_latency_ms": ta,
        "max_latency_ms": tm,
        "p95_latency_ms": tp,
        "latency_budget_ms": 500.0,
        "budget_compliant": cm <= 500.0 if cm is not None else None,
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
      owner_rec = db.query(UserRecord).filter(UserRecord.role == "OWNER").first()
      owner_uid = int(owner_rec.id) if owner_rec is not None else None
      ledger = PortfolioLedger(
          db,
          self.risk_profile.reference_capital,
          user_id=owner_uid,
          include_legacy_positions=owner_uid is not None,
      )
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
          if getattr(self, "_eod_ip_rejected_date", None) == session_date:
            continue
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
              rej = str(live_resp.rejection_reason or "")
              if "ip_not_whitelisted" in rej.lower() or "is not a registered ip" in rej.lower():
                self._eod_ip_rejected_date = session_date
                logger.error(
                    "Angel One EOD liquidation halted for %s (%s): %s — register outbound IP in SmartAPI portal.",
                    pos.symbol, session_date, rej,
                )
              else:
                logger.error(
                    f"Angel One EOD liquidation REJECTED for {pos.symbol}: {rej} "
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
    return runner_equity.has_provider_credentials(self)

  def _skip_no_credentials(self, session_date: str, dt_ist: datetime) -> dict[str, Any]:
    return runner_equity.skip_no_credentials(self, session_date, dt_ist)

  def _job_intraday_tick_locked(
      self,
      now_utc: datetime | None = None,
      symbols: list[str] | None = None,
      custom_bars_by_symbol: dict[str, list[CandleBar]] | None = None,
  ) -> dict[str, Any]:
    return runner_equity.run_intraday_equity_tick(
        self, now_utc=now_utc, symbols=symbols, custom_bars_by_symbol=custom_bars_by_symbol
    )

  def _evaluate_meta_ensemble_for_symbol(self, **kwargs: Any) -> None:
    runner_equity.evaluate_meta_ensemble_for_symbol(self, **kwargs)

  def _place_protective_slm(self, sym: str, qty: int, stop_price: Decimal, ts: datetime) -> None:
    runner_equity.place_protective_slm(self, sym, qty, stop_price, ts)

  def _cancel_protective_slm(self, sym: str) -> None:
    runner_equity.cancel_protective_slm(self, sym)

  def _replace_protective_slm(self, sym: str, qty: int, new_stop_price: Decimal, ts: datetime) -> None:
    runner_equity.replace_protective_slm(self, sym, qty, new_stop_price, ts)

  def _is_live_gateway_connected(self) -> bool:
    return runner_equity.is_live_gateway_connected(self)

  def _is_nifty_bearish_for_tick(self, custom_bars_by_symbol: dict[str, list[CandleBar]] | None = None) -> bool:
    return runner_equity.is_nifty_bearish_for_tick(self, custom_bars_by_symbol=custom_bars_by_symbol)

  def _manage_open_option_position(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
    return runner_options.manage_open_option_position(self, *args, **kwargs)

  def job_options_tick(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
    with self._execution_lock:
      return self._job_options_tick_locked(*args, **kwargs)

  def _get_historical_rvol_baselines(self, *args: Any, **kwargs: Any) -> list[int]:
    return runner_options.get_historical_rvol_baselines(self, *args, **kwargs)

  @staticmethod
  def _compute_nifty_rvol(nifty_bars: list[CandleBar]) -> float | None:
    return runner_options.compute_nifty_rvol(nifty_bars)

  def _job_options_tick_locked(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
    return runner_options.run_options_tick(self, *args, **kwargs)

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

  def is_first_trading_day_of_month(self, *args: Any, **kwargs: Any) -> bool:
    return runner_etf.is_first_trading_day_of_month(self, *args, **kwargs)

  def load_etf_daily_closes(self, *args: Any, **kwargs: Any) -> list[Decimal]:
    return runner_etf.load_etf_daily_closes(self, *args, **kwargs)

  def job_etf_trailing_stop_check(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
    return runner_etf.run_etf_trailing_stop_check(self, *args, **kwargs)

  def job_etf_monthly_rebalance(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
    return runner_etf.run_etf_monthly_rebalance(self, *args, **kwargs)

  def execute_pending_etf_action(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
    with self._execution_lock:
      return self._execute_pending_etf_action_locked(*args, **kwargs)

  def _execute_pending_etf_action_locked(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
    return runner_etf.execute_pending_etf_action_locked(self, *args, **kwargs)

if __name__ == "__main__":
  res = run_benchmark_simulation()
  print("Benchmark completed:", res["summary"])
