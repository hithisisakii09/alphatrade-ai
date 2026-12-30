"""Intraday equity tick orchestration, protective SL-M management, and meta-ensemble evaluation."""

from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
import inspect
import logging
import os
import time as timemod
from typing import Any

from app.backtest.engine import EventDrivenBacktester
from app.core.clock import IST, NSECalendar, ist_datetime, to_ist
from app.core.config import load_app_config
from app.core.database import (
    IndicatorSnapshotRecord,
    MarketCandleRecord,
    OrderRecord,
    PositionRecord,
    RiskDecisionRecord,
    TradeSignalRecord,
    UserRecord,
    init_db,
)
from app.reporting.reports import generate_daily_report
from app.core.execution_guard import is_live_mode_authorized
from app.core.money import round_paise, to_decimal
from app.data.models import CandleBar
from app.data.providers import ANGEL_SYMBOL_TOKENS, ProviderAuthenticationError
from app.data.streaming import AngelSmartWebSocketClient
from app.data.validator import aggregate_1m_to_nm
from app.execution.gateway import BrokerOrderRequest
from app.execution.paper_broker import PaperBroker
from app.services import runner_options
from app.market.indicators import (
    compute_atr_series,
    compute_ema_series,
    compute_higher_timeframe_ema,
    compute_opening_range,
    compute_session_vwap,
    compute_session_vwap_std,
    compute_time_of_day_rvol,
)
from app.market.regime import VolatilityRegimeClassifier
from app.portfolio.ledger import PortfolioLedger
from app.strategy.etf_dual_momentum import ETFS

logger = logging.getLogger(__name__)
MAX_SYMBOLS_PER_TICK = 4


def has_provider_credentials(runner) -> bool:
  """Return True if the active broker data provider has credentials (or doesn't need any)."""
  pname = str(getattr(runner.provider, "provider_name", "")).upper()
  if pname == "ANGEL_SMARTAPI":
    return bool(
        getattr(runner.provider, "jwt_token", None)
        or (
            getattr(runner.provider, "api_key", None)
            and getattr(runner.provider, "client_code", None)
            and getattr(runner.provider, "password", None)
            and getattr(runner.provider, "totp_secret", None)
        )
    )
  if pname == "FYERS_V3":
    return bool(
        getattr(runner.provider, "app_id", None)
        and getattr(runner.provider, "access_token", None)
    )
  if pname == "UPSTOX_V3":
    return bool(getattr(runner.provider, "access_token", None))
  return True


def skip_no_credentials(runner, session_date: str, dt_ist: datetime) -> dict[str, Any]:
  pname = getattr(runner.provider, "provider_name", "UNKNOWN")
  if runner._no_creds_logged_date != session_date:
    logger.info(
        "Intraday tick skipped for %s: no %s credentials configured in PAPER mode "
        "(set ALPHATRADE_DATA_PROVIDER=YFINANCE for free cloud candles).",
        session_date,
        pname,
    )
    runner._no_creds_logged_date = session_date
  return {
      "status": "SKIPPED_NO_CREDENTIALS",
      "provider": pname,
      "session_date": session_date,
      "timestamp_ist": dt_ist.isoformat(),
  }


def persist_completed_ws_bar(runner, bar: CandleBar, db=None) -> bool:
  """Validates a completed WebSocket 1m bar, updates cache + watchdog, and persists to market_candles."""
  bar_ist = to_ist(bar.timestamp_utc)
  if (bar_ist.hour, bar_ist.minute) < (9, 15) or (bar_ist.hour, bar_ist.minute) >= (15, 30):
    return False

  ws_validator = getattr(runner, "_ws_validator", None)
  if ws_validator is None:
    from app.data.validator import CandleIngestionValidator
    ws_validator = CandleIngestionValidator(
        max_overnight_jump_pct=runner.validator.max_overnight_jump_pct,
        max_staleness_seconds=runner.validator.max_staleness_seconds,
    )
    runner._ws_validator = ws_validator

  is_valid, evs = ws_validator.validate_bar(bar)
  if not is_valid:
    details = "; ".join(f"{e.event_type}: {e.details}" for e in evs)
    logger.warning(
        "[%s] Rejected ANGEL_WS bar for %s @ %s (%s)",
        bar.timestamp_utc.isoformat(),
        bar.symbol,
        bar.timestamp_utc.isoformat(),
        details or "validation failed",
    )
    return False
  if bar.symbol in runner.validator.quarantined_symbols or bar.symbol in ws_validator.quarantined_symbols:
    logger.warning(
        "[%s] Skipped ANGEL_WS bar for quarantined symbol %s",
        bar.timestamp_utc.isoformat(),
        bar.symbol,
    )
    return False
  runner.candle_cache.update_bars(bar.symbol, [bar])
  if getattr(runner, "watchdog", None) is not None:
    runner.watchdog.record_symbol_bar(bar.symbol, bar.timestamp_utc)

  def _write_bar(session) -> None:
    exists = session.query(MarketCandleRecord).filter(
        MarketCandleRecord.symbol == bar.symbol,
        MarketCandleRecord.interval_minutes == 1,
        MarketCandleRecord.timestamp_utc == bar.timestamp_utc,
    ).first()
    if exists is None:
      session.add(MarketCandleRecord(
          symbol=bar.symbol,
          timestamp_utc=bar.timestamp_utc,
          open=bar.open,
          high=bar.high,
          low=bar.low,
          close=bar.close,
          volume=bar.volume,
          interval_minutes=1,
          source=bar.source,
      ))
      session.commit()

  if db is not None:
    _write_bar(db)
  else:
    with runner.SessionLocal() as own_db:
      _write_bar(own_db)
  return True


def ensure_websocket_streaming(runner, db=None, connect_client: bool = True) -> list[str]:
  """Registers NANO_5K + NIFTY + open-position symbols on streaming_handler and starts Angel WS."""
  sh = getattr(runner, "streaming_handler", None)
  if sh is None:
    return []

  open_syms: list[str] = []
  if db is not None:
    open_syms = [p.symbol for p in db.query(PositionRecord).filter(PositionRecord.status == "OPEN").all()]
  else:
    try:
      with runner.SessionLocal() as own_db:
        open_syms = [p.symbol for p in own_db.query(PositionRecord).filter(PositionRecord.status == "OPEN").all()]
    except Exception:
      open_syms = []

  target_syms = list(dict.fromkeys([*(getattr(runner, "symbols_universe", []) or []), "NIFTY", *open_syms]))
  registered: list[str] = []
  for sym in target_syms:
    sym_u = str(sym).strip().upper()
    token = ANGEL_SYMBOL_TOKENS.get(sym_u)
    if not token and hasattr(runner.provider, "resolve_symbol_token"):
      try:
        token = runner.provider.resolve_symbol_token(sym_u)
      except Exception:
        token = None
    if token:
      sh.register_instrument(sym_u, str(token))
      registered.append(sym_u)

  if sh.on_bar_completed is None:
    sh.on_bar_completed = lambda bar: persist_completed_ws_bar(runner, bar)

  if connect_client and os.environ.get("ALPHATRADE_TESTING") != "1" and has_provider_credentials(runner):
    prov = runner.provider
    if getattr(prov, "provider_name", "") == "ANGEL_SMARTAPI":
      ws_client = getattr(runner, "ws_client", None)
      if ws_client is None or not ws_client.is_running:
        try:
          if not getattr(prov, "jwt_token", None) or not getattr(prov, "feed_token", None):
            if getattr(prov, "password", None):
              prov.login()
          if getattr(prov, "jwt_token", None) and getattr(prov, "feed_token", None):
            ws_client = AngelSmartWebSocketClient(
                handler=sh,
                api_key=prov.api_key,
                client_code=prov.client_code,
                jwt_token=prov.jwt_token,
                feed_token=prov.feed_token,
            )
            runner.ws_client = ws_client
            ws_client.start()
            logger.info("AngelSmartWebSocketClient started for %d instruments.", len(registered))
        except Exception as exc:
          logger.warning("AngelSmartWebSocketClient startup deferred: %s", exc)

  return registered


def hydrate_session_equity_bars(runner, db, symbols: list[str], dt_ist: datetime) -> None:
  """Hydrates today's persisted 1m MarketCandleRecord rows into candle_cache after restarts."""
  session_date = dt_ist.strftime("%Y-%m-%d")
  session_open_utc = ist_datetime(dt_ist.year, dt_ist.month, dt_ist.day, 9, 15)
  hydrated = getattr(runner, "_hydrated_session_symbols", None)
  if hydrated is None:
    hydrated = {}
    runner._hydrated_session_symbols = hydrated

  for sym in symbols:
    if hydrated.get(sym) == session_date:
      continue
    cached = runner.candle_cache.get_bars(sym)
    if cached and cached[0].timestamp_utc <= session_open_utc:
      hydrated[sym] = session_date
      continue
    recs = (
        db.query(MarketCandleRecord)
        .filter(
            MarketCandleRecord.symbol == sym,
            MarketCandleRecord.interval_minutes == 1,
        )
        .all()
    )
    recs = sorted(
        (r for r in recs if r.timestamp_utc >= session_open_utc),
        key=lambda r: r.timestamp_utc,
    )
    if recs:
      db_bars = [
          CandleBar(
              symbol=r.symbol,
              timestamp_utc=r.timestamp_utc,
              open=to_decimal(r.open),
              high=to_decimal(r.high),
              low=to_decimal(r.low),
              close=to_decimal(r.close),
              volume=int(r.volume),
              interval_minutes=1,
              source=r.source,
          )
          for r in recs
      ]
      runner.candle_cache.update_bars(sym, db_bars)
    hydrated[sym] = session_date


def prefetch_incremental_bars(runner, db, symbols: list[str], ts: datetime, dt_ist: datetime) -> dict[str, list[CandleBar]]:
  """Flushes completed WS bars and uses REST getCandleData only for startup backfill or WS fallback."""
  hydrate_session_equity_bars(runner, db, symbols, dt_ist)
  sh = getattr(runner, "streaming_handler", None)
  if sh is not None and hasattr(sh, "bar_aggregator"):
    for flushed_bar in sh.bar_aggregator.flush_stale_buckets(ts):
      persist_completed_ws_bar(runner, flushed_bar, db=db)

  ws_active = bool(sh is not None and getattr(sh, "ws_connected", False))
  candidates: list[str] = []
  cooldowns = getattr(runner, "_symbol_fetch_cooldown_until", None)
  if cooldowns is None:
    cooldowns = {}
    runner._symbol_fetch_cooldown_until = cooldowns

  for sym in symbols:
    if sym in cooldowns and ts < cooldowns[sym]:
      logger.info("Skipping %s fetch during 90-second provider cooldown.", sym)
      continue
    cached_last_ts = runner.candle_cache.get_last_timestamp(sym)
    if cached_last_ts is not None and (ts - cached_last_ts) < timedelta(seconds=55):
      continue
    last_ws_tick = getattr(sh, "last_tick_by_symbol", {}).get(sym) if sh is not None else None
    ws_tick_fresh = bool(
        last_ws_tick is not None and (ts - last_ws_tick).total_seconds() <= 120.0
    )
    if (
        ws_active
        and sh is not None
        and (
            sh.bar_aggregator.is_symbol_fresh(sym, ts, max_lag_seconds=120.0)
            or ws_tick_fresh
        )
    ):
      continue
    candidates.append(sym)

  def staleness_key(sym: str) -> tuple[bool, float]:
    cached_last_ts = runner.candle_cache.get_last_timestamp(sym)
    return cached_last_ts is not None, cached_last_ts.timestamp() if cached_last_ts else 0.0

  candidates.sort(key=staleness_key)
  candidates = candidates[:MAX_SYMBOLS_PER_TICK]

  def fetch_one(sym: str) -> tuple[list[CandleBar] | None, Exception | None]:
    try:
      cached_last_ts = runner.candle_cache.get_last_timestamp(sym)
      fetch_start_utc = (
          cached_last_ts + timedelta(minutes=1)
          if cached_last_ts is not None
          else ist_datetime(dt_ist.year, dt_ist.month, dt_ist.day, 9, 15)
      )
      if fetch_start_utc > ts:
        return [], None
      fetch_params = inspect.signature(runner.provider.fetch_1m_candles).parameters
      if "symbol_token" in fetch_params:
        raw_bars = runner.provider.fetch_1m_candles(sym, fetch_start_utc, ts, max_retries=1)
      elif "max_retries" in fetch_params:
        raw_bars = runner.provider.fetch_1m_candles(sym, fetch_start_utc, ts, max_retries=1)
      else:
        raw_bars = runner.provider.fetch_1m_candles(sym, fetch_start_utc, ts)
      return raw_bars, None
    except Exception as exc:
      return None, exc

  fetched: dict[str, list[CandleBar]] = {}
  if not candidates:
    runner._last_broker_fetch_ms = 0.0
    return fetched

  def describe_fetch_error(exc: Exception) -> str:
    text = str(exc)
    code = ""
    lower = text.lower()
    if "ab1004" in lower and "429" in text:
      code = "HTTP 429 / AB1004 TooManyRequests"
    elif "ab1004" in lower:
      code = "AB1004 TooManyRequests"
    elif "429" in text:
      code = "HTTP 429 TooManyRequests"
    elif "403" in text:
      code = "HTTP 403"
    elif "401" in text:
      code = "HTTP 401"
    elif "timeout" in lower:
      code = "HTTP/TCP timeout"
    return code or type(exc).__name__

  def is_rate_limit_cooldown_error(exc: Exception) -> bool:
    return "rate-limit cooldown active" in f"{describe_fetch_error(exc)} {exc}".lower()

  fetch_started = timemod.perf_counter()
  raw_results: dict[str, tuple[list[CandleBar] | None, Exception | None]] = {}
  for sym in candidates:
    raw_results[sym] = fetch_one(sym)
    error = raw_results[sym][1]
    if error is not None and is_rate_limit_cooldown_error(error):
      break
  runner._last_broker_fetch_ms = (timemod.perf_counter() - fetch_started) * 1000.0

  for sym, (raw_bars, error) in raw_results.items():
    if error is not None:
      if is_rate_limit_cooldown_error(error):
        logger.info(
            "Deferring %s and remaining candle fetches until provider cooldown clears.",
            sym,
        )
        continue
      error_description = describe_fetch_error(error)
      cooldown_seconds = 30 if "429" in error_description or "too many requests" in error_description.lower() else 90
      cooldowns[sym] = ts + timedelta(seconds=cooldown_seconds)
      logger.warning(
          "[%s] Candle fetch backed off for %s: %s; cooldown=%ss",
          ts.isoformat(),
          sym,
          error_description,
          cooldown_seconds,
      )
      continue
    valid_bars = [
        bar
        for bar in raw_bars or []
        if runner.validator.validate_bar(bar)[0]
        and sym not in runner.validator.quarantined_symbols
    ]
    if valid_bars:
      runner.candle_cache.update_bars(sym, valid_bars)
      if getattr(runner, "watchdog", None) is not None:
        runner.watchdog.record_symbol_bar(sym, valid_bars[-1].timestamp_utc)
      existing_ts = {
          r.timestamp_utc
          for r in db.query(MarketCandleRecord)
          .filter(
              MarketCandleRecord.symbol == sym,
              MarketCandleRecord.interval_minutes == 1,
          )
          .all()
      }
      for bar in valid_bars:
        if bar.timestamp_utc not in existing_ts:
          db.add(MarketCandleRecord(
              symbol=sym,
              interval_minutes=1,
              timestamp_utc=bar.timestamp_utc,
              open=bar.open,
              high=bar.high,
              low=bar.low,
              close=bar.close,
              volume=bar.volume,
              source="BROKER_API",
          ))
          existing_ts.add(bar.timestamp_utc)
      fetched[sym] = valid_bars
  db.commit()
  return fetched


def build_snapshot_mark_prices(runner, db: Any, positions: list[PositionRecord]) -> dict[str, Decimal]:
  mark_prices: dict[str, Decimal] = {}
  for position in positions:
    price = runner.candle_cache.get_latest_price(position.symbol)
    if price is None:
      latest_candle = (
          db.query(MarketCandleRecord)
          .filter(
              MarketCandleRecord.symbol == position.symbol,
              MarketCandleRecord.interval_minutes == 1,
          )
          .order_by(MarketCandleRecord.timestamp_utc.desc())
          .first()
      )
      price = latest_candle.close if latest_candle is not None else position.entry_price
    mark_prices[position.symbol] = to_decimal(price)
  return mark_prices


def _is_option_position_symbol(symbol: str) -> bool:
  return len(symbol) > 3 and symbol[-2:] in ("CE", "PE") and symbol[-3].isdigit()


def _refresh_open_equity_positions_before_eod(runner, ts: datetime, dt_ist: datetime) -> None:
  with runner.SessionLocal() as db:
    owner = db.query(UserRecord).filter(UserRecord.role == "OWNER").first()
    owner_uid = int(owner.id) if owner is not None else None
    position_query = db.query(PositionRecord).filter(PositionRecord.status == "OPEN")
    if owner_uid is not None:
      position_query = position_query.filter(PositionRecord.user_id == owner_uid)
    own_positions = position_query.all()
    if owner_uid is not None:
      own_positions.extend(
          db.query(PositionRecord)
          .filter(PositionRecord.status == "OPEN", ("user_id", None))
          .all()
      )
    open_positions = own_positions
    symbols = sorted({p.symbol for p in open_positions if not _is_option_position_symbol(p.symbol)})
    if symbols:
      prefetch_incremental_bars(runner, db, symbols, ts, dt_ist)


def run_intraday_equity_tick(
    runner,
    now_utc: datetime | None = None,
    custom_bars_by_symbol: dict[str, list[CandleBar]] | None = None,
    symbols: list[str] | None = None,
) -> dict[str, Any]:
  start_perf = timemod.perf_counter()
  runner._last_broker_fetch_ms = 0.0
  ts = now_utc or datetime.now(timezone.utc)
  dt_ist = to_ist(ts)
  session_date = dt_ist.strftime("%Y-%m-%d")

  # Calendar check (skip if holiday unless custom bars provided for testing)
  if custom_bars_by_symbol is None and not runner.calendar.is_trading_day(ts):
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

  # 15:00 IST Forced EOD Liquidation Check (keep tick telemetry & watchdog alive through 15:30 IST)
  eod_time = datetime.strptime(runner.config.strategy.liquidation_start_ist, "%H:%M").time()
  if ist_time >= eod_time:
    if custom_bars_by_symbol is None and (is_live_mode_authorized() or has_provider_credentials(runner)):
      _refresh_open_equity_positions_before_eod(runner, ts, dt_ist)
    elif custom_bars_by_symbol is None:
      logger.warning("EOD position mark refresh skipped: provider credentials are unavailable.")
    liq_res = runner.job_eod_liquidation(ts)
    elapsed_ms = round((timemod.perf_counter() - start_perf) * 1000.0, 2)
    broker_fetch_ms = float(getattr(runner, "_last_broker_fetch_ms", 0.0))
    compute_ms = elapsed_ms - broker_fetch_ms
    assert broker_fetch_ms + compute_ms <= elapsed_ms
    runner.total_ticks_executed += 1
    runner.recent_tick_latencies.append({
        "timestamp_ist": dt_ist.isoformat(),
        "latency_ms": elapsed_ms,
        "total_tick_ms": elapsed_ms,
        "broker_fetch_ms": broker_fetch_ms,
        "compute_ms": compute_ms,
        "symbols_evaluated": 0,
        "signals": 0,
        "orders": len(liq_res.get("positions_closed", [])) if isinstance(liq_res, dict) else 0,
    })
    if len(runner.recent_tick_latencies) > 100:
      runner.recent_tick_latencies.pop(0)
    runner.watchdog.record_tick(ts)
    return {
        "status": "EOD_LIQUIDATION_WINDOW",
        "session_date": session_date,
        "timestamp_ist": dt_ist.isoformat(),
        "latency_ms": elapsed_ms,
        "total_tick_ms": elapsed_ms,
        "broker_fetch_ms": broker_fetch_ms,
        "compute_ms": compute_ms,
        "liquidation_result": liq_res,
    }

  if custom_bars_by_symbol is None and not is_live_mode_authorized() and not has_provider_credentials(runner):
    return skip_no_credentials(runner, session_date, dt_ist)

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

  entry_cutoff = datetime.strptime(runner.config.strategy.entry_cutoff_ist, "%H:%M").time()
  target_symbols = list(
      dict.fromkeys(
          symbols or (list(custom_bars_by_symbol.keys()) if custom_bars_by_symbol else runner.symbols_universe)
      )
  )
  fno_paper_only = os.environ.get("ALPHATRADE_FNO_PAPER_ONLY", "true").strip().lower() in ("true", "1", "yes")
  if (
      is_live_mode_authorized()
      and runner.live_gateway is not None
      and not fno_paper_only
      and runner.enable_options_runner
      and runner.config.active_risk_profile == "NANO_5K"
      and custom_bars_by_symbol is None
      and symbols is None
  ):
    # Focus 100% of live micro-capital margin on NIFTY F&O; only monitor any already-open equity positions.
    with runner.SessionLocal() as db:
      open_eq = db.query(PositionRecord).filter(PositionRecord.status == "OPEN").all()
      target_symbols = [p.symbol for p in open_eq if not (len(p.symbol) > 3 and p.symbol[-2:] in ("CE", "PE") and p.symbol[-3].isdigit())]

  # Check session rollover for live candle cache
  runner.candle_cache.check_session_rollover(session_date)

  with runner.SessionLocal() as db:
    owner_rec = db.query(UserRecord).filter(UserRecord.role == "OWNER").first()
    owner_uid = int(owner_rec.id) if owner_rec is not None else None
    ledger = PortfolioLedger(
        db,
        runner.risk_profile.reference_capital,
        user_id=owner_uid,
        include_legacy_positions=owner_uid is not None,
    )
    broker = PaperBroker(
        db, ledger, runner.cost_engine, runner.risk_engine, notification_service=runner.notification_service
    )
    broker.recover_state_after_restart()
    target_symbols = list(
        dict.fromkeys([*target_symbols, *(position.symbol for position in ledger.get_open_positions())])
    )
    if owner_uid is None:
      logger.error("Autonomous entries blocked: no active OWNER account is configured.")
      summary["errors"].append({"error": "OWNER_USER_REQUIRED"})

    active_tier = runner.capital_router.get_active_tier(session_date)
    if active_tier is None:
      tier_cash = ledger.get_cash_balance()
      if is_live_mode_authorized() and runner.live_gateway is not None:
        try:
          rms_cash = runner.live_gateway.get_margins().available_cash
          if rms_cash > Decimal("0"):
            tier_cash = rms_cash
        except Exception:
          pass
      active_tier = runner.capital_router.evaluate_and_lock(tier_cash, now_utc=ts)

    nifty_strongly_bearish = is_nifty_bearish_for_tick(runner, custom_bars_by_symbol)

    prefetched_nifty_bars = None
    nifty_broker_fetch_ms = 0.0
    if (
        runner.enable_options_runner
        and custom_bars_by_symbol is None
        and runner.live_gateway is None
        and not is_live_mode_authorized()
    ):
      try:
        prefetched_nifty_bars = runner_options.prefetch_nifty_candles(runner, ts)
        nifty_broker_fetch_ms = float(getattr(runner, "_last_nifty_fetch_ms", 0.0))
      except Exception as nifty_err:
        logger.warning("NIFTY prefetch before equity ingestion failed: %s", nifty_err)

    if custom_bars_by_symbol is None:
      if getattr(runner, "streaming_handler", None) is not None and not runner.streaming_handler.books:
        ensure_websocket_streaming(runner, db=db)
      prefetch_incremental_bars(runner, db, list(target_symbols), ts, dt_ist)
      runner._last_broker_fetch_ms += nifty_broker_fetch_ms

    compute_started = timemod.perf_counter()
    loop_started = compute_started
    for sym in target_symbols:
      try:
        # 1. Ingest 1m candles with Live Incremental Caching
        if custom_bars_by_symbol and sym in custom_bars_by_symbol:
          bars = custom_bars_by_symbol[sym]
          valid_bars = [b for b in bars if runner.validator.validate_bar(b)[0]]
          runner.candle_cache.update_bars(sym, valid_bars)

        valid_bars = runner.candle_cache.get_bars(sym)
        if not valid_bars:
          logger.warning("[%s] Symbol %s skipped: missing bars for this session.", ts.isoformat(), sym)
          continue

        summary["symbols_evaluated"] += 1
        latest_bar = valid_bars[-1]
        prev_close = runner.prev_daily_closes.get(sym, valid_bars[0].open)
        lower_circuit, upper_circuit = runner.registry.compute_price_bands(sym, prev_close)

        vwap = compute_session_vwap(valid_bars)
        ema_9_series = compute_ema_series([bar.close for bar in valid_bars], 9)
        ema_20_series = compute_ema_series([bar.close for bar in valid_bars], 20)
        atr_series = compute_atr_series(valid_bars, 14)
        orb_state = compute_opening_range(valid_bars, runner.config.strategy.opening_range_minutes)
        existing_snapshot = db.query(IndicatorSnapshotRecord).filter(
            IndicatorSnapshotRecord.symbol == sym,
            IndicatorSnapshotRecord.timestamp_utc == latest_bar.timestamp_utc,
        ).first()
        if existing_snapshot is None:
          db.add(IndicatorSnapshotRecord(
              symbol=sym,
              timestamp_utc=latest_bar.timestamp_utc,
              vwap=vwap,
              ema_9=ema_9_series[-1] if ema_9_series else None,
              ema_20=ema_20_series[-1] if ema_20_series else None,
              atr_14=atr_series[-1] if atr_series else None,
              rvol=None,
              orb_high=orb_state.orb_high if orb_state is not None and orb_state.is_complete else None,
              orb_low=orb_state.orb_low if orb_state is not None and orb_state.is_complete else None,
          ))
          db.flush()
          db.commit()

        if orb_state is None or not orb_state.is_complete:
          remaining = max(0, runner.config.strategy.opening_range_minutes - len(valid_bars))
          logger.info(
              "Symbol %s warmup skipped: %d ORB bars available, %d required.",
              sym,
              len(valid_bars),
              runner.config.strategy.opening_range_minutes,
          )
          if remaining > 0:
            logger.info("Symbol %s still has %d warmup bars remaining.", sym, remaining)

        # 3. Position Management on Latest 1m Bar (trailing stops / stop-loss)
        open_pos = ledger.get_open_position_by_symbol(sym)
        if open_pos is not None:
          eval_res = runner.risk_engine.evaluate_position_bar_1m(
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
            if stop_changed and is_live_mode_authorized() and runner.live_gateway:
              replace_protective_slm(runner, sym, open_pos.quantity, eval_res.current_stop_price, latest_bar.timestamp_utc)

          # Execute exit if stop triggered (broker-first in LIVE mode)
          if eval_res.should_exit and eval_res.trigger_price is not None:
            exit_idem_key = f"LIVE_EXIT_{open_pos.position_id}_{latest_bar.timestamp_utc.strftime('%H%M%S')}"
            exit_exec_price = eval_res.trigger_price
            if is_live_mode_authorized() and runner.live_gateway:
              slm_filled_resp = cancel_protective_slm(runner, sym)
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
                  live_resp = runner.live_gateway.place_order(live_exit_req)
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
        orb_state = compute_opening_range(valid_bars, runner.config.strategy.opening_range_minutes)

        # 5. Breakout Signal & Entry Evaluation (09:30 to 14:30 IST)
        if ist_time < entry_cutoff and open_pos is None and not runner.risk_engine.kill_switch_active:
          bars_5m = aggregate_1m_to_nm(valid_bars, 5)
          vwap = compute_session_vwap(valid_bars)
          vwap_std = (
              compute_session_vwap_std(valid_bars, vwap)
              if runner.config.strategy.require_vwap_volatility_cap
              else None
          )
          cum_vol = sum(b.volume for b in valid_bars)
          rvol_baselines = runner._get_historical_rvol_baselines(db, sym, session_date, ist_time)
          rvol = compute_time_of_day_rvol(cum_vol, rvol_baselines) if rvol_baselines else None

          htf_ema = (
              compute_higher_timeframe_ema(
                  valid_bars,
                  htf_minutes=runner.config.strategy.macro_timeframe_minutes,
                  period=runner.config.strategy.macro_ema_period,
              )
              if runner.config.strategy.require_macro_trend_alignment
              else None
          )

          regime_state = None
          if (
              getattr(runner.config.strategy, "require_regime_filter", False)
              and len(valid_bars) >= getattr(runner.config.strategy, "regime_min_bars", 20)
          ):
            clf = VolatilityRegimeClassifier(
                min_bars=getattr(runner.config.strategy, "regime_min_bars", 20),
                max_iter=30,
            )
            clf.fit(
                closes=[float(b.close) for b in valid_bars],
                highs=[float(b.high) for b in valid_bars],
                lows=[float(b.low) for b in valid_bars],
            )
            regime_state = clf.predict_current()

          sig_eval = None
          if orb_state is not None and orb_state.is_complete and bars_5m and rvol is not None:
            latest_5m = bars_5m[-1]
            sig_eval = runner.strategy_engine.evaluate_5m_bar(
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
          elif orb_state is None or not orb_state.is_complete:
            logger.info("Symbol %s ORB skipped: opening range incomplete.", sym)
          elif not bars_5m:
            logger.info("Symbol %s ORB skipped: no completed 5m bars.", sym)
          else:
            logger.info("Symbol %s signal skipped: relative-volume baseline unavailable.", sym)

          if sig_eval is not None and sig_eval.triggered and sig_eval.signal_id:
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
              risk_dec = runner.risk_engine.evaluate_entry_signal(
                  symbol=sym,
                  session_date=session_date,
                  signal_timestamp_utc=latest_bar.timestamp_utc,
                  candidate_entry_price=sig_eval.signal_price,
                  orb_low=orb_state.orb_low,
                  current_capital_inr=runner.risk_profile.reference_capital,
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
                  approved=risk_dec.approved and owner_uid is not None,
                  reason_code=(
                      "OWNER_USER_REQUIRED"
                      if risk_dec.approved and owner_uid is None
                      else risk_dec.reason_code
                  ),
                  approved_quantity=(
                      0 if risk_dec.approved and owner_uid is None else risk_dec.approved_quantity
                  ),
                  risk_budget_inr=risk_dec.risk_budget_inr,
                  cost_to_risk_ratio=risk_dec.cost_to_risk_ratio,
                  explanation=risk_dec.explanation,
              )
              db.add(risk_rec)
              db.flush()

              if risk_dec.approved and owner_uid is None:
                trade_sig.status = "REJECTED_OWNER_USER_REQUIRED"
                db.commit()
                continue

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
                if is_live_mode_authorized() and runner.live_gateway:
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
                    live_resp = runner.live_gateway.place_order(live_req)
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
                  if is_live_mode_authorized() and runner.live_gateway:
                    logger.info(
                        f"Internal ledger updated for LIVE position: {sym} "
                        f"qty={fill.quantity} @ {fill.fill_price}"
                    )
                    place_protective_slm(runner, sym, fill.quantity, risk_dec.initial_stop_price, latest_bar.timestamp_utc)
              else:
                trade_sig.status = f"REJECTED_{risk_dec.reason_code}"
              db.commit()

          elif sig_eval is not None:
            logger.info(
                "Symbol %s signal threshold not met: %s",
                sym,
                sig_eval.explanation,
            )

          elif (
              runner.meta_ensemble is not None
              and active_tier is not None
              and ist_time < entry_cutoff
              and (
                  "VWAP_REVERSION" in active_tier.enabled_strategies
                  or "STAT_ARB" in active_tier.enabled_strategies
              )
          ):
            evaluate_meta_ensemble_for_symbol(runner, 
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
                rvol=rvol,
                latest_atr=None,
                upper_circuit=upper_circuit,
                lower_circuit=lower_circuit,
                summary=summary,
            )

      except ProviderAuthenticationError:
        if summary["symbols_evaluated"] == 0 and not is_live_mode_authorized():
          return skip_no_credentials(runner, session_date, dt_ist)
        logger.warning(f"Auth error evaluating live tick for {sym}")
        summary["errors"].append({"symbol": sym, "error": "ProviderAuthenticationError"})
      except Exception as sym_err:
        logger.warning(f"Error evaluating live tick for {sym}: {sym_err}")
        summary["errors"].append({"symbol": sym, "error": str(sym_err)})

    loop_ms = (timemod.perf_counter() - loop_started) * 1000.0
    summary["open_positions_count"] = len(ledger.get_open_positions())

    # Live Mark-to-Market valuation, cash balance & equity snapshot
    db_snap_started = timemod.perf_counter()
    mark_prices = build_snapshot_mark_prices(runner, db, ledger.get_open_positions())
    snap = ledger.take_snapshot(ts, mark_prices=mark_prices)
    db_snap_ms = (timemod.perf_counter() - db_snap_started) * 1000.0
    compute_ms = (timemod.perf_counter() - compute_started) * 1000.0
    other_ms = max(0.0, compute_ms - loop_ms - db_snap_ms)
    summary["live_cash_inr"] = str(snap.cash_balance_inr)
    summary["deployed_exposure_inr"] = str(snap.deployed_exposure_inr)
    summary["unrealized_pnl_inr"] = str(snap.unrealized_pnl_inr)
    summary["net_equity_inr"] = str(snap.net_equity_inr)
    summary["candle_cache_stats"] = runner.candle_cache.get_cache_stats()

    # Latency Telemetry Tracking
    total_tick_ms = (timemod.perf_counter() - start_perf) * 1000.0
    broker_fetch_ms = float(getattr(runner, "_last_broker_fetch_ms", 0.0))
    assert broker_fetch_ms + compute_ms <= total_tick_ms
    summary["latency_ms"] = total_tick_ms
    summary["total_tick_ms"] = total_tick_ms
    summary["broker_fetch_ms"] = broker_fetch_ms
    summary["compute_ms"] = compute_ms
    summary["latency_budget_exceeded"] = compute_ms > 500.0

    runner.total_ticks_executed += 1
    runner.recent_tick_latencies.append({
        "timestamp_ist": dt_ist.isoformat(),
        "latency_ms": total_tick_ms,
        "total_tick_ms": total_tick_ms,
        "broker_fetch_ms": broker_fetch_ms,
        "compute_ms": compute_ms,
        "symbols_evaluated": summary["symbols_evaluated"],
        "signals": len(summary["signals_generated"]),
        "orders": len(summary["orders_placed"]),
    })
    if len(runner.recent_tick_latencies) > 100:
      runner.recent_tick_latencies.pop(0)

    if compute_ms > 500.0:
      logger.warning(
          "[%s] Intraday tick compute exceeded 500ms internal SLA: compute=%.2f ms "
          "(loop=%.2f ms db_snap=%.2f ms other=%.2f ms) broker=%.2f ms total=%.2f ms (symbols: %d)",
          dt_ist.isoformat(),
          compute_ms,
          loop_ms,
          db_snap_ms,
          other_ms,
          broker_fetch_ms,
          total_tick_ms,
          summary["symbols_evaluated"],
      )

    if runner.enable_options_runner and custom_bars_by_symbol is None:
      try:
        summary["options_tick"] = runner.job_options_tick(
            now_utc=ts,
            custom_nifty_bars=prefetched_nifty_bars,
        )
      except Exception as opt_err:
        logger.warning("Options runner tick failed: %s", opt_err)
        summary["options_tick"] = {"status": "ERROR", "error": str(opt_err)}

    if summary["symbols_evaluated"] > 0 or (
        isinstance(summary.get("options_tick"), dict)
        and summary["options_tick"].get("status") not in (None, "NO_NIFTY_DATA", "ERROR")
    ):
      runner.watchdog.record_tick(ts)

    return summary


def evaluate_meta_ensemble_for_symbol(
    runner,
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
    rvol: Decimal | float | None,
    latest_atr: Decimal | None,
    upper_circuit: Decimal | None,
    lower_circuit: Decimal | None,
    summary: dict[str, Any],
) -> None:
  try:
    ens_orders = runner.meta_ensemble.evaluate_ensemble(sym, valid_bars, regime_state=regime_state)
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
    stop_anchor = (
        to_decimal(ens_ord.stop_loss_price)
        if getattr(ens_ord, "stop_loss_price", None)
        else (orb_state.orb_low if orb_state is not None else ref_price * Decimal("0.99"))
    )
    risk_dec = runner.risk_engine.evaluate_entry_signal(
        symbol=sym,
        session_date=session_date,
        signal_timestamp_utc=latest_bar.timestamp_utc,
        candidate_entry_price=ref_price,
        orb_low=stop_anchor,
        current_capital_inr=runner.risk_profile.reference_capital,
        available_cash_inr=ledger.get_cash_balance(),
        deployed_exposure_inr=ledger.get_deployed_exposure(),
        open_positions_Symbols=open_syms,
        daily_realized_pnl_inr=ledger.get_daily_realized_pnl(session_date),
        daily_unrealized_pnl_inr=ledger.get_daily_unrealized_pnl(),
        atr_value=latest_atr,
        bar_volume=latest_bar.volume,
        max_fee_to_notional_pct=active_tier.max_fee_to_notional_pct,
    )
    signal_id = ens_ord.ensemble_order_id
    signal_vwap = compute_session_vwap(valid_bars) or ref_price
    signal_rvol = Decimal(str(rvol)) if rvol is not None else Decimal("0.0000")
    signal_rec = db.query(TradeSignalRecord).filter_by(signal_id=signal_id).first()
    if signal_rec is None:
      signal_rec = TradeSignalRecord(
          signal_id=signal_id,
          symbol=sym,
          session_date=session_date,
          timestamp_utc=latest_bar.timestamp_utc,
          direction="LONG",
          signal_price=ref_price,
          orb_high=getattr(orb_state, "orb_high", None) or ref_price,
          orb_low=getattr(orb_state, "orb_low", None) or ref_price,
          vwap=signal_vwap,
          rvol=signal_rvol,
          status="PROPOSED",
          explanation=(
              f"Meta-ensemble BUY; conviction={ens_ord.effective_conviction}; "
              f"strategies={', '.join(parts) or 'unspecified'}; "
              f"RVOL={'unavailable' if rvol is None else signal_rvol}."
          ),
      )
      db.add(signal_rec)
      db.flush()
      summary["signals_generated"].append({
          "signal_id": signal_id,
          "symbol": sym,
          "price": str(ref_price),
          "orb_high": str(getattr(orb_state, "orb_high", None) or ref_price),
      })

    owner_missing = ledger.user_id is None and risk_dec.approved
    risk_rec = db.query(RiskDecisionRecord).filter_by(signal_id=signal_id).first()
    if risk_rec is None:
      db.add(RiskDecisionRecord(
          signal_id=signal_id,
          symbol=sym,
          timestamp_utc=latest_bar.timestamp_utc,
          approved=risk_dec.approved and not owner_missing,
          reason_code="OWNER_USER_REQUIRED" if owner_missing else risk_dec.reason_code,
          approved_quantity=0 if owner_missing else risk_dec.approved_quantity,
          initial_stop_price=risk_dec.initial_stop_price,
          trailing_activation_price=risk_dec.trailing_activation_price,
          risk_budget_inr=risk_dec.risk_budget_inr,
          estimated_roundtrip_cost_inr=risk_dec.estimated_roundtrip_cost_inr,
          cost_to_risk_ratio=risk_dec.cost_to_risk_ratio,
          explanation=risk_dec.explanation,
      ))
    signal_rec.status = (
        "REJECTED_OWNER_USER_REQUIRED"
        if owner_missing
        else (
            "APPROVED"
            if risk_dec.approved and risk_dec.approved_quantity > 0
            else f"REJECTED_{risk_dec.reason_code}"
        )
    )
    db.flush()
    if owner_missing or not risk_dec.approved or risk_dec.approved_quantity <= 0:
      db.commit()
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
    if is_live_mode_authorized() and runner.live_gateway:
      try:
        live_resp = runner.live_gateway.place_order(BrokerOrderRequest(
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
      signal_rec.status = "EXECUTED"
      summary["orders_filled"].append({
          "order_id": order.order_id,
          "fill_id": fill.fill_id,
          "symbol": sym,
          "fill_price": str(fill.fill_price),
      })
      if is_live_mode_authorized() and runner.live_gateway:
        place_protective_slm(runner, sym, fill.quantity, risk_dec.initial_stop_price, latest_bar.timestamp_utc)
    db.commit()
    break


def place_protective_slm(runner, symbol: str, quantity: int, stop_price: Decimal, ts: datetime) -> None:
  if not runner.live_gateway or quantity <= 0:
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
    resp = runner.live_gateway.place_order(slm_req)
    if resp.status in ("ACCEPTED", "FILLED") and resp.broker_order_id:
      runner._protective_slm_orders[symbol] = resp.broker_order_id
      logger.info("Placed protective SL-M for %s qty=%d trigger=%s id=%s", symbol, quantity, stop_price, resp.broker_order_id)
  except Exception as exc:
    logger.warning("Failed to place protective SL-M for %s: %s", symbol, exc)


def cancel_protective_slm(runner, symbol: str) -> Any | None:
  slm_id = runner._protective_slm_orders.pop(symbol, None)
  if not slm_id or not runner.live_gateway:
    return None
  if hasattr(runner.live_gateway, "get_order_status"):
    try:
      status_resp = runner.live_gateway.get_order_status(slm_id)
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
  if hasattr(runner.live_gateway, "cancel_order"):
    try:
      runner.live_gateway.cancel_order(slm_id)
    except Exception as exc:
      logger.warning("Failed to cancel protective SL-M %s for %s: %s", slm_id, symbol, exc)
  return None


def replace_protective_slm(runner, symbol: str, quantity: int, stop_price: Decimal, ts: datetime) -> None:
  cancel_protective_slm(runner, symbol)
  place_protective_slm(runner, symbol, quantity, stop_price, ts)


def is_live_gateway_connected(runner) -> bool:
  if not runner.live_gateway:
    return False
  if hasattr(runner.live_gateway, "is_connected"):
    return bool(runner.live_gateway.is_connected())
  return bool(getattr(runner.live_gateway, "connected", False))


def is_nifty_bearish_for_tick(
    runner,
    custom_bars_by_symbol: dict[str, list[CandleBar]] | None,
) -> bool:
  nifty_bars: list[CandleBar] = []
  if custom_bars_by_symbol and "NIFTY" in custom_bars_by_symbol:
    nifty_bars = custom_bars_by_symbol["NIFTY"]
  else:
    nifty_bars = runner.candle_cache.get_bars("NIFTY")
  if len(nifty_bars) < 15:
    return False
  nifty_orb = compute_opening_range(nifty_bars, runner.config.strategy.opening_range_minutes)
  if not nifty_orb.is_complete or nifty_orb.orb_low is None:
    return False
  nifty_vwap = compute_session_vwap(nifty_bars)
  return runner.strategy_engine.is_nifty_strongly_bearish(
      nifty_close=nifty_bars[-1].close,
      nifty_vwap=nifty_vwap,
      nifty_orb_low=nifty_orb.orb_low,
  )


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
      o = (base * Decimal("0.999")).quantize(Decimal("0.05"))
      h = (base * Decimal("1.004")).quantize(Decimal("0.05"))
      l = (base * Decimal("0.996")).quantize(Decimal("0.05"))
      c = (base * Decimal("1.001")).quantize(Decimal("0.05"))
      vol = 25000
    elif 15 <= m < 20:
      o = (base * Decimal("1.002")).quantize(Decimal("0.05"))
      c = (base * breakout_multiplier).quantize(Decimal("0.05"))
      h = max(o, c) + Decimal("0.50")
      l = min(o, c) - Decimal("0.25")
      vol = 85000
    elif 20 <= m < 35:
      prev_mult = breakout_multiplier + (peak_multiplier - breakout_multiplier) * Decimal(m - 20) / Decimal(15)
      curr_mult = breakout_multiplier + (peak_multiplier - breakout_multiplier) * Decimal(m - 19) / Decimal(15)
      o = (base * prev_mult).quantize(Decimal("0.05"))
      c = (base * curr_mult).quantize(Decimal("0.05"))
      h = c
      l = o
      vol = 45000
    else:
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


def run_benchmark_simulation(db_url: str = "sqlite:///:memory:") -> dict:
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
