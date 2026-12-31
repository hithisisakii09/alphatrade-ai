"""Market domain router: Health, market status, data quality, streaming, depth, and strategy status."""

from datetime import datetime, time, timedelta, timezone
from app.core.clock import to_ist
import os
import subprocess
from fastapi import APIRouter, Depends, Query
from app.market.microstructure import analyze_order_book
from app.market.regime import VolatilityRegimeClassifier

from app.core.database import MarketCandleRecord
from app.api.deps import (
    require_api_key,
    _calendar,
    _cfg,
    _daily_runner,
    _meta_ensemble,
    _runtime,
    _SessionLocal,
    _streaming_handler,
    get_regime_state,
    CandleBar,
    DataQualityEventRecord,
    to_decimal,
)

router = APIRouter(tags=["Market"])

try:
  _GIT_SHA = (
      subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], stderr=subprocess.DEVNULL, timeout=2)
      .decode("utf-8")
      .strip()
      or "unknown"
  )
except Exception:
  _GIT_SHA = os.environ.get("RENDER_GIT_COMMIT", "unknown")[:7]


def _get_symbol_freshness_summary(runner) -> dict[str, dict]:
  summary: dict[str, dict] = {}
  if runner is None or getattr(runner, "candle_cache", None) is None:
    return summary
  now_utc = datetime.now(timezone.utc)
  universe = list(getattr(runner, "symbols_universe", []) or [])
  for sym in universe:
    last_ts = runner.candle_cache.get_last_timestamp(sym)
    if last_ts is not None:
      lag = round(max(0.0, (now_utc - last_ts).total_seconds()), 1)
      summary[sym] = {"last_bar_utc": last_ts.isoformat(), "lag_seconds": lag, "stale": lag > 300.0}
    else:
      summary[sym] = {"last_bar_utc": None, "lag_seconds": None, "stale": True}
  return summary


def resolve_active_default_symbol(session=None) -> str:
  runner = _runtime.get("_daily_runner")
  universe = getattr(runner, "symbols_universe", None) if runner is not None else None
  if universe:
    return str(universe[0]).upper()
  profile = str(getattr(_cfg, "active_risk_profile", "")).upper()
  if profile == "NANO_5K":
    return "TATASTEEL"
  return "RELIANCE"


def _active_subscribed_universe() -> set[str]:
  """Return the symbols in the currently connected streaming subscription."""
  try:
    telemetry = _streaming_handler.get_telemetry()
  except Exception:
    return set()
  if not (telemetry.get("ws_connected") or telemetry.get("is_connected")):
    return set()
  return {
      str(symbol).strip().upper()
      for symbol in telemetry.get("subscribed_symbols", [])
      if str(symbol).strip()
  }


def _current_active_session_date(now_utc: datetime | None = None) -> str:
  now_utc = now_utc or datetime.now(timezone.utc)
  session_day = to_ist(now_utc).date()
  while not _calendar.is_trading_day(session_day):
    session_day -= timedelta(days=1)
  return session_day.isoformat()


def _as_utc_datetime(value: object) -> datetime | None:
  if isinstance(value, datetime):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
  if value is None:
    return None
  try:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
  except (TypeError, ValueError):
    return None
  return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


@router.get("/health")
def get_health():
  runner = _runtime.get("_daily_runner")
  cfg = _runtime.get("_cfg")
  if runner is not None and getattr(runner, "watchdog", None) is not None:
    watchdog_health = runner.watchdog.get_health_snapshot()
  else:
    watchdog_health = {"status": "INITIALIZING", "is_healthy": True, "active_window": False}
  mode = os.environ.get(
      "ALPHATRADE_EXECUTION_MODE",
      cfg.execution_mode if cfg is not None else "PAPER",
  )
  fno_paper_only = os.environ.get("ALPHATRADE_FNO_PAPER_ONLY", "true").lower() in ("true", "1", "yes")
  profile = (
      cfg.active_risk_profile
      if cfg is not None
      else os.environ.get("ALPHATRADE_CAPITAL_PROFILE", "STANDARD_RESEARCH_100K")
  )
  db_url = os.environ.get(
      "ALPHATRADE_DATABASE_URL",
      cfg.database_url if cfg is not None else "sqlite:///./alphatrade_v2.db",
  )
  db_dialect = "postgresql" if "postgres" in db_url.lower() else "sqlite"
  from app.services.notifications import WebhookNotificationService
  alerts_configured = WebhookNotificationService().is_configured
  data_provider = getattr(cfg, "data_provider", None) or os.environ.get("ALPHATRADE_DATA_PROVIDER")
  if not data_provider or str(data_provider).strip().upper() == "UNKNOWN":
    data_provider = "ANGEL_SMARTAPI"
  return {
      "status": "OK" if watchdog_health.get("is_healthy", True) else "DEGRADED",
      "version": "2.0.0",
      "git_sha": _GIT_SHA,
      "build_stamp": f"2.0.0+{_GIT_SHA}",
      "execution_mode": mode,
      "fno_paper_only": fno_paper_only,
      "data_provider": data_provider,
      "data_provider_name": data_provider,
      "active_risk_profile": profile,
      "db_dialect": db_dialect,
      "alerts_configured": alerts_configured,
      "watchdog": watchdog_health,
      "symbol_freshness": _get_symbol_freshness_summary(runner),
  }


@router.get("/market/status", dependencies=[Depends(require_api_key)])
def get_market_status():
  now_utc = datetime.now(timezone.utc)
  return {
      "timestamp_utc": now_utc.isoformat(),
      "exchange": "NSE",
      "session_state": _calendar.get_session_state(now_utc),
      "calendar_version": _calendar.version,
  }


@router.get("/market/data-quality", dependencies=[Depends(require_api_key)])
def get_market_data_quality():
  with _SessionLocal() as db:
    events = db.query(DataQualityEventRecord).order_by(DataQualityEventRecord.id.desc()).limit(50).all()
    persisted_events = [
            {
                "symbol": e.symbol,
                "timestamp_utc": e.timestamp_utc.isoformat(),
                "event_type": e.event_type,
                "severity": e.severity,
                "details": e.details,
            }
            for e in events
        ]
  summary = get_market_candles_summary()
  now_utc = datetime.now(timezone.utc)
  derived_events = []
  for item in summary["by_symbol"]:
    if item["is_live_universe"] and not item["is_stale"]:
      continue
    out_of_universe = not item["is_live_universe"]
    derived_events.append({
        "symbol": item["symbol"],
        "timestamp_utc": now_utc.isoformat(),
        "event_type": "OUT_OF_LIVE_UNIVERSE" if out_of_universe else "STALE_SESSION_DATA",
        "severity": "WARNING",
        "details": (
            "Symbol has persisted candles but is not in the active subscribed universe."
            if out_of_universe
            else f"Latest candle session {item['latest_session_date'] or 'missing'} is older than active session {summary['active_session_date']}."
        ),
    })
  return {
      "provider": _cfg.data_provider,
      "quality_events_count": len(persisted_events) + len(derived_events),
      "persisted_quality_events_count": len(persisted_events),
      "derived_quality_events_count": len(derived_events),
      "events": derived_events + persisted_events,
  }


@router.get("/strategy/status", dependencies=[Depends(require_api_key)])
def get_strategy_status():
  return {
      "strategy_id": _cfg.strategy.strategy_id,
      "version": _cfg.strategy.version,
      "direction": _cfg.strategy.direction,
      "opening_range_minutes": _cfg.strategy.opening_range_minutes,
      "signal_interval_minutes": _cfg.strategy.signal_interval_minutes,
      "min_rvol_threshold": str(_cfg.strategy.min_rvol_threshold),
      "entry_cutoff_ist": _cfg.strategy.entry_cutoff_ist,
  }


@router.get("/strategy/ensemble/status", dependencies=[Depends(require_api_key)])
def get_strategy_ensemble_status(symbol: str | None = None):
  symbol = (symbol or resolve_active_default_symbol()).upper()
  with _SessionLocal() as session:
    recs = (
        session.query(MarketCandleRecord)
        .filter(
            MarketCandleRecord.symbol == symbol.upper(),
            MarketCandleRecord.interval_minutes == 1,
        )
        .order_by(MarketCandleRecord.timestamp_utc.desc())
        .limit(60)
        .all()
    )
  freshness = _get_candle_freshness(recs)
  has_live_data = not freshness["is_stale"] and len(recs) >= 20
  regime_state = get_regime_state(symbol) if has_live_data else None
  telemetry = _meta_ensemble.get_telemetry(regime_state=regime_state)
  if not has_live_data:
    telemetry["active_weights"] = {}
    telemetry["strategies"] = []
    telemetry["data_status"] = _market_data_status(freshness, len(recs))
  else:
    telemetry["data_status"] = "LIVE"
  telemetry.update(freshness)
  return telemetry


@router.get("/strategy/ensemble/signals", dependencies=[Depends(require_api_key)])
def get_strategy_ensemble_signals(symbol: str | None = None, lookback_bars: int = Query(default=60, ge=10, le=5000)):
  symbol = (symbol or resolve_active_default_symbol()).upper()
  with _SessionLocal() as session:
    recs = (
        session.query(MarketCandleRecord)
        .filter(
            MarketCandleRecord.symbol == symbol.upper(),
            MarketCandleRecord.interval_minutes == 1,
        )
        .order_by(MarketCandleRecord.timestamp_utc.desc())
        .limit(lookback_bars)
        .all()
    )

  freshness = _get_candle_freshness(recs)
  has_live_data = not freshness["is_stale"] and len(recs) >= 20
  regime_state = get_regime_state(symbol, lookback_bars) if has_live_data else None
  bars: list[CandleBar] = []
  if recs:
    for r in reversed(recs):
      ts = datetime.fromisoformat(r.timestamp_utc) if isinstance(r.timestamp_utc, str) else r.timestamp_utc
      bars.append(CandleBar(
          symbol=symbol.upper(),
          timestamp_utc=ts,
          open=to_decimal(str(r.open)),
          high=to_decimal(str(r.high)),
          low=to_decimal(str(r.low)),
          close=to_decimal(str(r.close)),
          volume=int(r.volume),
      ))

  synthesized_orders = [] if not has_live_data else _meta_ensemble.evaluate_ensemble(
      symbol=symbol.upper(),
      session_bars=bars,
      regime_state=regime_state,
  )
  weights = _meta_ensemble.compute_dynamic_weights(regime_state) if has_live_data else {}

  result = {
      "symbol": symbol.upper(),
      "regime": regime_state.regime.value if regime_state else "UNKNOWN",
      "dynamic_weights": {k: str(v) for k, v in weights.items()},
      "bars_evaluated": len(bars),
      "orders_count": len(synthesized_orders),
      "orders": [o.to_dict() for o in synthesized_orders],
      "data_status": "LIVE" if has_live_data else _market_data_status(freshness, len(recs)),
      "timestamp_utc": datetime.now(timezone.utc).isoformat(),
  }
  result.update(freshness)
  return result


@router.get("/market/streaming/status", dependencies=[Depends(require_api_key)])
def get_market_streaming_status():
  return _streaming_handler.get_telemetry()


@router.get("/market/depth/{symbol}", dependencies=[Depends(require_api_key)])
def get_order_book_depth_endpoint(symbol: str):
  sym = symbol.strip().upper()
  if sym in {"NIFTY", "NIFTY 50", "BANKNIFTY"}:
    return {
        "status": "NOT_APPLICABLE_SPOT_INDEX",
        "symbol": sym,
        "token": None,
        "reason": "Spot index has no NSE Level 1/2 order book",
        "book": None,
        "microstructure": None,
    }
  token = _streaming_handler.symbol_to_token.get(sym)
  book = _streaming_handler.books.get(token)
  if book is None:
    return {"status": "NOT_SUBSCRIBED", "symbol": sym, "token": None,  # nosec B105
            "book": None, "microstructure": None}
  try:
    microstructure = analyze_order_book(book.get_snapshot()).to_dict()
  except ValueError as exc:
    return {
        "status": "UNAVAILABLE",
        "symbol": sym,
        "token": token,
        "reason": str(exc),
        "book": book.to_dict(),
        "microstructure": None,
    }
  return {"status": "ACTIVE", "symbol": sym, "token": token,
          "book": book.to_dict(),
          "microstructure": microstructure}



@router.get("/market/regime", dependencies=[Depends(require_api_key)])
def get_market_regime(symbol: str | None = None, lookback_bars: int = Query(default=60, ge=10, le=5000)):
  """M19 — HMM Volatility Regime: classify current market regime from recent 1-min candle bars."""
  symbol = (symbol or resolve_active_default_symbol()).upper()
  with _SessionLocal() as session:
    recs = (
        session.query(MarketCandleRecord)
        .filter(MarketCandleRecord.symbol == symbol, MarketCandleRecord.interval_minutes == 1)
        .order_by(MarketCandleRecord.timestamp_utc.desc())
        .limit(lookback_bars)
        .all()
    )

  freshness = _get_candle_freshness(recs)
  recs = list(reversed(recs))
  if freshness["is_stale"]:
    status = _market_data_status(freshness, len(recs))
    return _unknown_regime_response(
        symbol,
        lookback_bars,
        freshness,
        status,
        "No live market data is available." if status == "NO_DATA" else "Candle data is stale; regime probabilities are suppressed.",
    )
  if len(recs) < 20:
    return _unknown_regime_response(
        symbol,
        lookback_bars,
        freshness,
        "INSUFFICIENT_DATA",
        "Insufficient current-session candles to fit the HMM regime model.",
        n_bars_used=max(0, len(recs) - 1),
    )

  closes = [float(r.close) for r in recs]
  highs = [float(r.high) for r in recs]
  lows = [float(r.low) for r in recs]

  clf = VolatilityRegimeClassifier(min_bars=20)
  clf.fit(closes, highs, lows)
  if not clf.is_trained:
    return _unknown_regime_response(
        symbol,
        lookback_bars,
        freshness,
        "INSUFFICIENT_DATA",
        "Insufficient valid candle history to fit the HMM regime model.",
        n_bars_used=max(0, len(recs) - 1),
    )
  state = clf.predict_current()
  dist = clf.regime_distribution()

  result = {
      "symbol": symbol,
      "lookback_bars": len(recs),
      "regime": state.regime.value,
      "confidence": round(state.confidence, 4),
      "bull_prob": round(state.bull_prob, 4),
      "neutral_prob": round(state.neutral_prob, 4),
      "bear_prob": round(state.bear_prob, 4),
      "n_bars_used": state.n_bars_used,
      "log_likelihood": round(state.log_likelihood, 4) if state.log_likelihood != float("-inf") else None,
      "regime_distribution": {k: round(v, 4) for k, v in dist.items()},
      "hmm_trained": clf.is_trained,
      "data_status": "LIVE",
  }
  result.update(freshness)
  return result


def _candle_timestamp_utc(value: datetime | str) -> datetime:
  timestamp = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
  if timestamp.tzinfo is None:
    timestamp = timestamp.replace(tzinfo=timezone.utc)
  return timestamp.astimezone(timezone.utc)


def _market_data_status(freshness: dict, bar_count: int) -> str:
  if freshness["is_stale"]:
    return "NO_DATA" if freshness["latest_bar_date"] is None else "STALE"
  return "LIVE" if bar_count >= 20 else "INSUFFICIENT_DATA"


def _unknown_regime_response(
    symbol: str,
    lookback_bars: int,
    freshness: dict,
    data_status: str,
    message: str,
    n_bars_used: int = 0,
) -> dict:
  return {
      "symbol": symbol,
      "lookback_bars": min(lookback_bars, 5000),
      "regime": "UNKNOWN",
      "confidence": 0.0,
      "bull_prob": 0.0,
      "neutral_prob": 0.0,
      "bear_prob": 0.0,
      "n_bars_used": n_bars_used,
      "log_likelihood": None,
      "regime_distribution": {"BULL": 0.0, "NEUTRAL": 0.0, "BEAR": 0.0},
      "hmm_trained": False,
      "data_status": data_status,
      "message": message,
      **freshness,
  }


def _get_candle_freshness(records, now_utc: datetime | None = None) -> dict:
  now_utc = now_utc or datetime.now(timezone.utc)
  latest = max(records, key=lambda record: _candle_timestamp_utc(record.timestamp_utc), default=None)
  if latest is None:
    return {
        "is_stale": True,
        "latest_bar_date": None,
        "stale_reason": "no_candles_available",
    }

  latest_utc = _candle_timestamp_utc(latest.timestamp_utc)
  latest_ist = to_ist(latest_utc)
  now_ist = to_ist(now_utc)
  age_seconds = (now_utc - latest_utc).total_seconds()
  session_state = _calendar.get_session_state(now_utc)
  market_is_open = session_state in {
      "OPENING_RANGE_FORMATION",
      "ACTIVE_TRADING_WINDOW",
      "NO_NEW_ENTRIES_MANAGE_ONLY",
      "EOD_LIQUIDATION_WINDOW",
      "CLOSING_AUCTION_WINDOW",
      "SPECIAL_SESSION",
  }

  reason = None
  if latest_ist.date() != now_ist.date():
    reason = "latest_candle_not_today"
  elif age_seconds < 0:
    reason = "latest_candle_timestamp_in_future"
  elif market_is_open and age_seconds > 15 * 60:
    reason = "latest_candle_older_than_15_minutes"

  return {
      "is_stale": reason is not None,
      "latest_bar_date": latest_ist.date().isoformat(),
      "stale_reason": reason,
  }


@router.get("/market/candles-summary", dependencies=[Depends(require_api_key)])
def get_market_candles_summary():
  counts_by_sym: dict[str, int] = {}
  latest_by_sym: dict[str, datetime] = {}
  with _SessionLocal() as db:
    if getattr(db, "dialect", None) == "postgresql":
      db._ensure_conn()
    cur = db.conn.cursor()
    try:
      by_symbol_rows = cur.execute(
          "SELECT symbol, count(*), max(timestamp_utc) FROM market_candles GROUP BY symbol ORDER BY count(*) DESC"
      ).fetchall()
    finally:
      if hasattr(cur, "close"):
        cur.close()
    for sym_name, cnt, latest_timestamp in by_symbol_rows:
      counts_by_sym[str(sym_name)] = int(cnt)
      parsed = _as_utc_datetime(latest_timestamp)
      if parsed is not None:
        latest_by_sym[str(sym_name)] = parsed

  cache = getattr(_daily_runner, "candle_cache", None)
  if cache is not None and hasattr(cache, "get_bars"):
    for sym_name in list(getattr(cache, "_bars_by_symbol", {}).keys()):
      cached_bars = cache.get_bars(sym_name)
      cached_cnt = len(cached_bars)
      if cached_cnt > counts_by_sym.get(sym_name, 0):
        counts_by_sym[sym_name] = cached_cnt
      if cached_bars:
        cached_latest = _as_utc_datetime(cached_bars[-1].timestamp_utc)
        if cached_latest is not None and cached_latest > latest_by_sym.get(sym_name, datetime.min.replace(tzinfo=timezone.utc)):
          latest_by_sym[sym_name] = cached_latest

  live_universe = _active_subscribed_universe()
  all_symbols = set(counts_by_sym) | live_universe
  active_session_date = _current_active_session_date()
  rows = []
  for symbol in all_symbols:
    latest_timestamp = latest_by_sym.get(symbol)
    latest_session_date = to_ist(latest_timestamp).date().isoformat() if latest_timestamp else None
    is_live_universe = symbol in live_universe
    is_stale = (
        not is_live_universe
        or latest_session_date is None
        or latest_session_date < active_session_date
    )
    rows.append({
        "symbol": symbol,
        "bars_count": counts_by_sym.get(symbol, 0),
        "is_live_universe": is_live_universe,
        "latest_session_date": latest_session_date,
        "is_stale": is_stale,
    })
  sorted_items = sorted(rows, key=lambda item: (-item["bars_count"], item["symbol"]))
  return {
      "total_candles": sum(counts_by_sym.values()),
      "symbols_count": len(sorted_items),
      "active_session_date": active_session_date,
      "active_subscribed_symbols": sorted(live_universe),
      "by_symbol": sorted_items,
  }


@router.get("/market/candles/{symbol}", dependencies=[Depends(require_api_key)])
def get_market_candles(symbol: str, limit: int = Query(120, ge=10, le=500)):
  """Returns recent 1-minute OHLCV candles and latest-session ORB levels for charting."""
  sym = symbol.strip().upper()
  with _SessionLocal() as db:
    db_rows = (
        db.query(MarketCandleRecord)
        .filter(MarketCandleRecord.symbol == sym, MarketCandleRecord.interval_minutes == 1)
        .order_by(MarketCandleRecord.timestamp_utc.desc())
        .limit(limit)
        .all()
    )
  merged: dict[str, object] = {}
  for r in db_rows:
    ts_key = r.timestamp_utc.isoformat() if hasattr(r.timestamp_utc, "isoformat") else str(r.timestamp_utc)
    merged[ts_key] = r
  cache = getattr(_daily_runner, "candle_cache", None)
  if cache is not None and hasattr(cache, "get_bars"):
    for b in cache.get_bars(sym):
      ts_key = b.timestamp_utc.isoformat() if hasattr(b.timestamp_utc, "isoformat") else str(b.timestamp_utc)
      merged[ts_key] = b
  rows = sorted(
      merged.values(),
      key=lambda r: r.timestamp_utc.isoformat() if hasattr(r.timestamp_utc, "isoformat") else str(r.timestamp_utc),
  )[-limit:]
  orb_high = None
  orb_low = None
  if rows:
    latest_date = to_ist(rows[-1].timestamp_utc).date()
    orb_bars = [
        r for r in rows
        if to_ist(r.timestamp_utc).date() == latest_date
        and time(9, 15) <= to_ist(r.timestamp_utc).time() < time(9, 30)
    ]
    if orb_bars:
      orb_high = str(max(to_decimal(r.high) for r in orb_bars))
      orb_low = str(min(to_decimal(r.low) for r in orb_bars))
  return {
      "symbol": sym,
      "count": len(rows),
      "orb_high": orb_high,
      "orb_low": orb_low,
      "candles": [
          {
              "timestamp_utc": r.timestamp_utc.isoformat() if hasattr(r.timestamp_utc, "isoformat") else str(r.timestamp_utc),
              "open": float(r.open),
              "high": float(r.high),
              "low": float(r.low),
              "close": float(r.close),
              "volume": int(r.volume or 0),
          }
          for r in rows
      ],
  }
