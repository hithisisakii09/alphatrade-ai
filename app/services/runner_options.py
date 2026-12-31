"""F&O NIFTY weekly options ORB momentum tick and trailing-ratchet execution."""

from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
import inspect
import logging
import os
import time as timemod
from typing import Any

from app.core.clock import IST, NSECalendar, ist_datetime, to_ist
from app.core.database import (
    MarketCandleRecord,
    OrderRecord,
    PositionRecord,
    RiskDecisionRecord,
    TradeSignalRecord,
    require_owner_user_id,
)
from app.core.execution_guard import is_live_mode_authorized
from app.core.money import round_paise, to_decimal
from app.data.models import CandleBar
from app.data.providers import ProviderAuthenticationError
from app.data.validator import aggregate_1m_to_nm
from app.execution.gateway import BrokerOrderRequest
from app.execution.paper_broker import PaperBroker
from app.market.indicators import (
    compute_atr_series,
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


def manage_open_option_position(
    runner,
    active_pos: Any,
    ts: datetime,
    dt_ist: datetime,
    session_date: str,
    option_ltp_override: Decimal | None = None,
) -> dict[str, Any]:
  """Polls LTP, updates trailing stops, and dispatches SELL exit when triggered."""
  eff_gw = get_effective_options_gateway(runner)
  ltp = option_ltp_override if option_ltp_override is not None else eff_gw.get_option_ltp(active_pos.token)
  if ltp is None or ltp <= Decimal("0"):
    return {"status": "OPTION_QUOTE_UNAVAILABLE", "symbol": active_pos.symbol}

  active_pos.update_mark_price(ltp)
  exit_reason = active_pos.check_exit_trigger(ltp, dt_ist.time())

  with runner.SessionLocal() as db:
    db_pos = (
        db.query(PositionRecord)
        .filter(PositionRecord.position_id == active_pos.position_id, PositionRecord.status == "OPEN")
        .first()
    )
    owner_user_id = db_pos.user_id if db_pos is not None and db_pos.user_id is not None else require_owner_user_id(db)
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
  resp = eff_gw.place_order(exit_req)
  if resp.status == "ACCEPTED" and resp.broker_order_id and hasattr(eff_gw, "get_order_status"):
    timemod.sleep(1.0)
    checked = eff_gw.get_order_status(resp.broker_order_id)
    if checked is not None:
      resp = checked
  if resp.status != "FILLED":
    return {"status": "EXIT_SUBMITTED", "broker_status": resp.status, "symbol": active_pos.symbol, "reason": exit_reason}

  exit_p = resp.average_price if resp.average_price and resp.average_price > Decimal("0") else ltp
  if runner.options_engine.active_position is active_pos:
    closed = runner.options_engine.on_position_closed(exit_p, exit_reason, ts)
    realized_pnl = closed.realized_pnl if closed else round_paise((exit_p - active_pos.entry_price) * Decimal(active_pos.quantity))
  else:
    realized_pnl = round_paise((exit_p - active_pos.entry_price) * Decimal(active_pos.quantity))

  with runner.SessionLocal() as db:
    db.add(OrderRecord(
        user_id=owner_user_id,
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


def get_historical_rvol_baselines(runner, db: Any, symbol: str, session_date: str, ist_time: time) -> list[int]:
  cache = getattr(runner, "_rvol_prior_cache", None)
  if cache is None:
    cache = {}
    runner._rvol_prior_cache = cache
  cache_key = (symbol, session_date)
  compact_rows = cache.get(cache_key)
  if compact_rows is None:
    prior_rows = (
        db.query(MarketCandleRecord)
        .filter(MarketCandleRecord.symbol == symbol)
        .order_by(MarketCandleRecord.timestamp_utc.desc())
        .limit(2000)
        .all()
    )
    compact_rows = []
    for row in prior_rows:
      vol = int(row.volume or 0)
      if vol <= 0:
        continue
      dt_i = to_ist(row.timestamp_utc)
      d_str = dt_i.date().isoformat()
      if d_str >= session_date:
        continue
      compact_rows.append((d_str, dt_i.time(), vol))
    # Evict stale session entries so memory stays bounded across multi-day runs.
    stale_keys = [k for k in cache if k[0] == symbol and k[1] != session_date]
    for k in stale_keys:
      del cache[k]
    cache[cache_key] = compact_rows

  by_date: dict[str, int] = {}
  for d_str, t_ist, vol in compact_rows:
    if t_ist <= ist_time:
      by_date[d_str] = by_date.get(d_str, 0) + vol
  return [volume for volume in by_date.values() if volume > 0]


def compute_nifty_rvol(nifty_bars: list[CandleBar]) -> float | None:
  if len(nifty_bars) < 2:
    return None
  prior = nifty_bars[:-1]
  latest = nifty_bars[-1]
  vols = [b.volume for b in prior if b.volume > 0]
  if vols and latest.volume > 0:
    avg_vol = sum(vols) / len(vols)
    if avg_vol > 0:
      return round(latest.volume / avg_vol, 4)
  return None


def _session_nifty_bars(runner, session_date: str, hydrate: bool = False) -> list[CandleBar]:
  cached = [
      bar for bar in runner.candle_cache.get_bars("NIFTY")
      if to_ist(bar.timestamp_utc).date().isoformat() == session_date
  ]
  if hydrate or not cached:
    with runner.SessionLocal() as db:
      rows = (
          db.query(MarketCandleRecord)
          .filter(
              MarketCandleRecord.symbol == "NIFTY",
              MarketCandleRecord.interval_minutes == 1,
          )
          .order_by(MarketCandleRecord.timestamp_utc.asc())
          .all()
      )
    persisted: list[CandleBar] = []
    for row in rows:
      timestamp = row.timestamp_utc
      if isinstance(timestamp, str):
        timestamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
      if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
      if to_ist(timestamp).date().isoformat() != session_date:
        continue
      persisted.append(CandleBar(
          symbol="NIFTY",
          interval_minutes=1,
          timestamp_utc=timestamp,
          open=to_decimal(row.open),
          high=to_decimal(row.high),
          low=to_decimal(row.low),
          close=to_decimal(row.close),
          volume=int(row.volume or 0),
          source=row.source or "BROKER_API",
      ))
    if persisted:
      runner.candle_cache.update_bars("NIFTY", persisted)
    cached = [
        bar for bar in runner.candle_cache.get_bars("NIFTY")
        if to_ist(bar.timestamp_utc).date().isoformat() == session_date
    ]
  return cached


def _persist_nifty_bars(runner, bars: list[CandleBar]) -> None:
  if not bars:
    return
  runner.candle_cache.update_bars("NIFTY", bars)
  with runner.SessionLocal() as db:
    existing_ts = {
        row.timestamp_utc
        for row in db.query(MarketCandleRecord)
        .filter(
            MarketCandleRecord.symbol == "NIFTY",
            MarketCandleRecord.interval_minutes == 1,
        )
        .all()
    }
    for bar in bars:
      if bar.timestamp_utc not in existing_ts:
        db.add(MarketCandleRecord(
            symbol="NIFTY",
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
    db.commit()


def prefetch_nifty_candles(runner, now_utc: datetime) -> list[CandleBar]:
  """Fetch and persist NIFTY bars before equity symbols consume provider capacity."""
  ts = now_utc
  dt_ist = to_ist(ts)
  session_date = dt_ist.strftime("%Y-%m-%d")
  nifty_bars = _session_nifty_bars(
      runner,
      session_date,
      hydrate=not runner.options_engine.orb_formed,
  )
  runner._last_nifty_fetch_ms = 0.0
  sh = getattr(runner, "streaming_handler", None)
  if sh is not None and hasattr(sh, "bar_aggregator"):
    from app.services.runner_equity import persist_completed_ws_bar
    for flushed_bar in sh.bar_aggregator.flush_stale_buckets(ts, symbol="NIFTY"):
      persist_completed_ws_bar(runner, flushed_bar)
    nifty_bars = _session_nifty_bars(runner, session_date, hydrate=not runner.options_engine.orb_formed)
    latest_nifty = max((b.timestamp_utc for b in nifty_bars), default=None)
    if (
        getattr(sh, "ws_connected", False)
        and (
            (latest_nifty is not None and sh.bar_aggregator.is_symbol_fresh("NIFTY", ts, max_lag_seconds=120.0))
            or (
                latest_nifty is None
                and time(9, 15) <= dt_ist.time() < time(9, 16, 30)
            )
        )
    ):
      return nifty_bars

  cooldown_until = getattr(runner, "_nifty_fetch_cooldown_until", None)
  if (
      runner.live_gateway is None
      and not is_live_mode_authorized()
      and runner.provider is not None
      and (cooldown_until is None or ts >= cooldown_until)
  ):
    fetch_started = timemod.perf_counter()
    try:
      cached_last_nifty = nifty_bars[-1].timestamp_utc if nifty_bars else None
      start_utc = (
          cached_last_nifty - timedelta(minutes=1)
          if cached_last_nifty is not None
          else ist_datetime(dt_ist.year, dt_ist.month, dt_ist.day, 9, 15)
      )
      fetch_params = inspect.signature(runner.provider.fetch_1m_candles).parameters
      if "symbol_token" in fetch_params:
        raw_nifty = runner.provider.fetch_1m_candles(
            "NIFTY", start_utc, ts, symbol_token="99926000", max_retries=1
        )
      elif "max_retries" in fetch_params:
        raw_nifty = runner.provider.fetch_1m_candles("NIFTY", start_utc, ts, max_retries=1)
      else:
        raw_nifty = runner.provider.fetch_1m_candles("NIFTY", start_utc, ts)
      valid_nifty = [bar for bar in raw_nifty if runner.validator.validate_bar(bar)[0]]
      if valid_nifty:
        latest_nifty = max(bar.timestamp_utc for bar in valid_nifty)
        lag_seconds = (ts - latest_nifty).total_seconds()
        if lag_seconds > 120:
          logger.warning(
              "[%s] NIFTY candle lag warning: latest=%s, now=%s, lag=%.1fs",
              ts.isoformat(),
              latest_nifty.isoformat(),
              ts.isoformat(),
              lag_seconds,
          )
        _persist_nifty_bars(runner, valid_nifty)
    except Exception as exc:
      text = str(exc)
      lower_text = text.lower()
      rate_limited = any(
          marker in lower_text
          for marker in ("rate-limit cooldown active", "429", "too many requests", "ab1004")
      )
      cooldown_seconds = 1 if rate_limited else 90
      code = "AB1004/TooManyRequests" if "ab1004" in text.lower() else (
          "HTTP 429" if "429" in text else (
              "HTTP 401" if "401" in text else (
                  "HTTP 403" if "403" in text else type(exc).__name__
              )
          )
      )
      logger.warning(
          "[%s] Paper NIFTY candle fetch/persistence failed: symbol=NIFTY error=%s cooldown=%ss detail=%s",
          ts.isoformat(),
          code,
          cooldown_seconds,
          text,
      )
      runner._nifty_fetch_cooldown_until = ts + timedelta(seconds=cooldown_seconds)
    finally:
      runner._last_nifty_fetch_ms = (timemod.perf_counter() - fetch_started) * 1000.0
    nifty_bars = _session_nifty_bars(runner, session_date)
  return nifty_bars


def get_effective_options_gateway(runner):
  """Returns live_gateway when set, or a read-only PaperOptionsQuoteGateway in PAPER mode."""
  if runner.live_gateway is not None:
    return runner.live_gateway
  if (
      os.environ.get("ALPHATRADE_EXECUTION_MODE", "PAPER").strip().upper() == "PAPER"
      and getattr(runner.provider, "provider_name", "") == "ANGEL_SMARTAPI"
  ):
    paper_gw = getattr(runner, "_paper_options_gateway", None)
    if paper_gw is None:
      from app.execution.paper_options_gateway import PaperOptionsQuoteGateway

      def _read_cash():
        with runner.SessionLocal() as db:
          return PortfolioLedger(db, runner.risk_profile.reference_capital).get_cash_balance()

      paper_gw = PaperOptionsQuoteGateway(
          provider=runner.provider,
          reference_capital=runner.risk_profile.reference_capital,
          ledger_cash_fn=_read_cash,
      )
      runner._paper_options_gateway = paper_gw
    return paper_gw
  return None


def _format_options_status(res: dict[str, Any]) -> str:
  status = str(res.get("status", "UNKNOWN"))
  rvol_tag = " [RVOL_BYPASSED_SPOT_INDEX]" if res.get("rvol_mode") == "RVOL_BYPASSED_SPOT_INDEX" else ""
  if status == "FEE_TO_NOTIONAL_EXCEEDED" and res.get("fee_pct") and res.get("max_fee_pct"):
    fee_pct = Decimal(str(res["fee_pct"])) * Decimal("100")
    cap_pct = Decimal(str(res["max_fee_pct"])) * Decimal("100")
    return f"{status} ({fee_pct:.2f}% > {cap_pct:.2f}%){rvol_tag}"
  if status == "SPREAD_TOO_WIDE" and res.get("spread_pct"):
    spread_pct = Decimal(str(res["spread_pct"])) * Decimal("100")
    return f"{status} ({spread_pct:.2f}% > 1.50%){rvol_tag}"
  if res.get("reason"):
    return f"{status} ({res['reason']}){rvol_tag}"
  return f"{status}{rvol_tag}"


def get_fno_2500_paper_engine(runner):
  """Lazy-creates the isolated strictly PAPER-only Rs. 2,500 F&O experiment engine."""
  engine = getattr(runner, "_fno_2500_engine", None)
  if engine is None:
    from app.strategy.fno_2500_paper import Fno2500PaperEngine
    engine = Fno2500PaperEngine(cost_engine=runner.cost_engine)
    runner._fno_2500_engine = engine
  return engine


def run_options_tick(
    runner,
    now_utc: datetime | None = None,
    custom_nifty_bars: list[CandleBar] | None = None,
    option_ltp_override: Decimal | None = None,
    expiry: str | None = None,
) -> dict[str, Any]:
  res = _run_options_tick_inner(
      runner,
      now_utc=now_utc,
      custom_nifty_bars=custom_nifty_bars,
      option_ltp_override=option_ltp_override,
      expiry=expiry,
  )
  runner._last_options_status = _format_options_status(res)
  # Run isolated EXPERIMENT_2500_PAPER tracker strictly in PAPER mode on live ticks.
  if (
      custom_nifty_bars is None
      and os.environ.get("ALPHATRADE_EXECUTION_MODE", "PAPER").strip().upper() == "PAPER"
      and not is_live_mode_authorized()
      and runner.options_resolver is not None
  ):
    try:
      ts = now_utc or datetime.now(timezone.utc)
      session_date = to_ist(ts).strftime("%Y-%m-%d")
      exp_engine = get_fno_2500_paper_engine(runner)
      with runner.SessionLocal() as db:
        from app.portfolio.ledger import PortfolioLedger
        wallet_cash = PortfolioLedger(
            db, runner.risk_profile.reference_capital, user_id=1, include_legacy_positions=True
        ).get_cash_balance()
      nifty_bars = _session_nifty_bars(runner, session_date)
      gw = get_effective_options_gateway(runner)
      exp_res = exp_engine.evaluate_tick(
          now_utc=ts,
          wallet_cash=wallet_cash,
          nifty_bars=nifty_bars,
          resolver=runner.options_resolver,
          gateway=gw,
          expiry=expiry,
      )
      res["experiment_2500_status"] = exp_res.get("status")
    except Exception as exp_exc:
      logger.warning("EXPERIMENT_2500_PAPER evaluation failed (isolated): %s", exp_exc)
  return res


def _run_options_tick_inner(
    runner,
    now_utc: datetime | None = None,
    custom_nifty_bars: list[CandleBar] | None = None,
    option_ltp_override: Decimal | None = None,
    expiry: str | None = None,
) -> dict[str, Any]:
  ts = now_utc or datetime.now(timezone.utc)
  dt_ist = to_ist(ts)
  session_date = dt_ist.strftime("%Y-%m-%d")

  if runner.options_engine is None or runner.options_resolver is None:
    return {"status": "OPTIONS_NOT_CONFIGURED"}
  nifty_bars = (
      prefetch_nifty_candles(runner, ts)
      if custom_nifty_bars is None
      else _session_nifty_bars(runner, session_date)
  )
  eff_gw = get_effective_options_gateway(runner)
  if eff_gw is None:
    if custom_nifty_bars:
      runner.candle_cache.update_bars("NIFTY", custom_nifty_bars)
      nifty_bars = _session_nifty_bars(runner, session_date)

    if not nifty_bars:
      return {"status": "NO_NIFTY_DATA"}

    if not runner.options_engine.orb_formed:
      runner.options_engine.update_opening_range([
          {"timestamp_utc": bar.timestamp_utc, "high": bar.high, "low": bar.low}
          for bar in nifty_bars
      ])
    if not runner.options_engine.orb_formed:
      return {"status": "ORB_FORMING"}
    return {
        "status": "ORB_READY_PAPER",
        "nifty_bars_count": len(nifty_bars),
        "orb_high": str(runner.options_engine.orb_high),
        "orb_low": str(runner.options_engine.orb_low),
    }
  if runner.risk_engine.kill_switch_active:
    return {"status": "KILL_SWITCH_ACTIVE", "reason": runner.risk_engine.kill_switch_reason}

  active_tier = runner.capital_router.get_active_tier(session_date)
  if active_tier is None:
    tier_cash = runner.risk_profile.reference_capital
    try:
      rms_cash = eff_gw.get_margins().available_cash
      if rms_cash > Decimal("0"):
        tier_cash = rms_cash
    except Exception:
      pass
    active_tier = runner.capital_router.evaluate_and_lock(tier_cash, now_utc=ts)
  if (
      active_tier is not None
      and (active_tier.fno_paper_only or "OPTIONS_MOMENTUM" not in active_tier.enabled_strategies)
      and not getattr(eff_gw, "fno_paper_mode_only", False)
  ):
    return {"status": "FNO_BLOCKED_BY_CAPITAL_TIER", "tier": active_tier.tier_name}

  fno_paper_only = os.environ.get("ALPHATRADE_FNO_PAPER_ONLY", "true").lower() in ("true", "1", "yes")
  if fno_paper_only and not getattr(eff_gw, "fno_paper_mode_only", False):
    return {"status": "FNO_LIVE_BLOCKED"}

  if runner.options_engine.active_position is None:
    with runner.SessionLocal() as db:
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
              runner.options_resolver.get_contract_by_symbol(p_rec.symbol)
              if hasattr(runner.options_resolver, "get_contract_by_symbol")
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
          results.append(manage_open_option_position(runner, tracker, ts, dt_ist, session_date, option_ltp_override))
        return {"status": "MANAGING_MULTIPLE", "positions": results}
      for p_rec in opt_recs:
        con = (
            runner.options_resolver.get_contract_by_symbol(p_rec.symbol)
            if hasattr(runner.options_resolver, "get_contract_by_symbol")
            else None
        )
        from app.strategy.options_momentum import OptionPositionTracker
        runner.options_engine.active_position = OptionPositionTracker(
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
        if runner.options_engine.session_trades_count == 0:
          runner.options_engine.session_trades_count = 1
        break

  active_pos = runner.options_engine.active_position
  if active_pos is not None:
    return manage_open_option_position(runner, active_pos, ts, dt_ist, session_date, option_ltp_override)

  # Reconcile any pending ACCEPTED live F&O entry order before placing a new one
  with runner.SessionLocal() as db:
    pending_fno = (
        db.query(OrderRecord)
        .filter(OrderRecord.session_date == session_date, OrderRecord.side == "BUY", OrderRecord.status == "ACCEPTED")
        .all()
    )
    for p_ord in pending_fno:
      if len(p_ord.symbol) > 3 and p_ord.symbol[-2:] in ("CE", "PE") and p_ord.symbol[-3].isdigit():
        if hasattr(eff_gw, "get_order_status"):
          checked = eff_gw.get_order_status(p_ord.order_id)
          if checked and checked.status == "FILLED":
            con = (
                runner.options_resolver.get_contract_by_symbol(p_ord.symbol)
                if hasattr(runner.options_resolver, "get_contract_by_symbol")
                else None
            )
            if con is not None:
              fill_p = checked.average_price if checked.average_price > Decimal("0") else to_decimal(p_ord.reference_price)
              fill_qty = checked.filled_quantity if checked.filled_quantity > 0 else p_ord.requested_qty
              pos = runner.options_engine.on_order_filled(contract=con, fill_price=fill_p, fill_quantity=fill_qty, fill_time_utc=ts)
              p_ord.status = "FILLED"
              p_ord.filled_qty = fill_qty
              p_ord.updated_at_utc = ts
              db.add(PositionRecord(
                  user_id=p_ord.user_id if p_ord.user_id is not None else require_owner_user_id(db),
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

  if custom_nifty_bars is not None:
    runner.candle_cache.update_bars("NIFTY", custom_nifty_bars)
    nifty_bars = _session_nifty_bars(runner, session_date)

  if not runner.options_engine.orb_formed and nifty_bars:
    runner.options_engine.update_opening_range([
        {"timestamp_utc": b.timestamp_utc, "high": b.high, "low": b.low}
        for b in nifty_bars
    ])

  ist_time = dt_ist.time()
  allowed, block_reason = runner.options_engine.can_open_new_trade(ist_time)
  if not allowed:
    return {"status": block_reason or "ENTRY_BLOCKED"}

  if custom_nifty_bars is None:
    cached_last_nifty = nifty_bars[-1].timestamp_utc if nifty_bars else None
    start_utc = (
        cached_last_nifty - timedelta(minutes=1)
        if cached_last_nifty is not None
        else ist_datetime(dt_ist.year, dt_ist.month, dt_ist.day, 9, 15)
    )
    fetch_params = inspect.signature(runner.provider.fetch_1m_candles).parameters
    if "symbol_token" in fetch_params:
      raw_nifty = runner.provider.fetch_1m_candles("NIFTY", start_utc, ts, symbol_token="99926000")
    else:
      raw_nifty = runner.provider.fetch_1m_candles("NIFTY", start_utc, ts)
    valid_nifty = [bar for bar in raw_nifty if runner.validator.validate_bar(bar)[0]]
    if valid_nifty:
      _persist_nifty_bars(runner, valid_nifty)
    nifty_bars = _session_nifty_bars(runner, session_date)

  if not nifty_bars:
    return {"status": "NO_NIFTY_DATA"}

  if not runner.options_engine.orb_formed:
    runner.options_engine.update_opening_range([
        {"timestamp_utc": b.timestamp_utc, "high": b.high, "low": b.low}
        for b in nifty_bars
    ])
  if not runner.options_engine.orb_formed:
    return {"status": "ORB_FORMING"}

  latest = nifty_bars[-1]
  nifty_rvol = compute_nifty_rvol(nifty_bars)
  rvol_mode: str | None = None
  if nifty_rvol is None:
    all_zero_vol = all(int(b.volume or 0) == 0 for b in nifty_bars)
    if getattr(eff_gw, "fno_paper_mode_only", False) and all_zero_vol:
      # NSE spot NIFTY 50 carries volume=0; bypass RVOL in PAPER mode only so real option-quote & fee gates execute
      nifty_rvol = 1.2
      rvol_mode = "RVOL_BYPASSED_SPOT_INDEX"
      logger.info(
          "F&O PAPER mode: RVOL_BYPASSED_SPOT_INDEX (NIFTY spot bars carry volume=0; bars=%d, spot=%s)",
          len(nifty_bars),
          latest.close,
      )
    else:
      return {
          "status": "RVOL_UNAVAILABLE",
          "reason": "INSUFFICIENT_VALID_VOLUME_HISTORY",
          "nifty_bars_count": len(nifty_bars),
      }

  def _tag_rvol(payload: dict[str, Any]) -> dict[str, Any]:
    if rvol_mode is not None:
      payload["rvol_mode"] = rvol_mode
    return payload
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
      runner.options_resolver.get_nearest_expiry("NIFTY")
      if hasattr(runner.options_resolver, "get_nearest_expiry")
      else None
  )
  is_expiry_day = bool(nearest_exp and nearest_exp.upper() == dt_ist.strftime("%d%b%Y").upper())

  order_req = runner.options_engine.evaluate_breakout(
      current_spot_price=latest.close,
      current_candle_close=latest.close,
      current_rvol=nifty_rvol,
      current_time_utc=ts,
      regime_label=regime_label,
      is_expiry_day=is_expiry_day,
  )
  if order_req is None:
    return _tag_rvol({
        "status": "NO_BREAKOUT",
        "spot": str(latest.close),
        "orb_high": str(runner.options_engine.orb_high),
        "orb_low": str(runner.options_engine.orb_low),
    })

  opt_type = "CE" if order_req.symbol.endswith("CE") else "PE"
  if reg is not None:
    if (opt_type == "CE" and reg.bear_prob > 0.75) or (opt_type == "PE" and reg.bull_prob > 0.75):
      return _tag_rvol({"status": "REGIME_FILTERED", "option_type": opt_type, "regime": reg.regime.value})

  rms = eff_gw.get_margins()
  avail_cash = rms.available_cash
  trading_budget, surplus_above_cap = runner.options_engine.compute_compounding_budget(avail_cash)
  if runner.options_engine.morning_budget_inr is None:
    runner.options_engine.morning_budget_inr = trading_budget
  find_kwargs: dict[str, Any] = {
      "available_cash": trading_budget,
      "spot": latest.close,
      "option_type": opt_type,
      "min_premium": runner.options_engine.MIN_OPTION_PREMIUM_INR,
  }
  if expiry is not None:
    find_kwargs["expiry"] = expiry
  find_params = inspect.signature(eff_gw.find_budget_option).parameters
  if "prefer_high_delta" in find_params:
    find_kwargs["prefer_high_delta"] = trading_budget >= Decimal("20000.00")
  contract, ltp = eff_gw.find_budget_option(runner.options_resolver, **find_kwargs)
  if not contract:
    logger.info("F&O tick skipped: QUOTE_UNAVAILABLE (option_type=%s, budget=%s, spot=%s)", opt_type, trading_budget, latest.close)
    return _tag_rvol({
        "status": "QUOTE_UNAVAILABLE",
        "available_cash_inr": str(avail_cash),
        "trading_budget_inr": str(trading_budget),
        "surplus_above_cap_inr": str(surplus_above_cap),
        "option_type": opt_type,
    })

  if hasattr(eff_gw, "get_option_spread_pct"):
    spread_pct = eff_gw.get_option_spread_pct(contract.token)
    if spread_pct is not None and spread_pct > Decimal("0.015"):
      logger.info("F&O tick rejected: SPREAD_TOO_WIDE (%s spread_pct=%s)", contract.symbol, spread_pct)
      return _tag_rvol({
          "status": "SPREAD_TOO_WIDE",
          "spread_pct": str(spread_pct),
          "symbol": contract.symbol,
      })

  max_notional_budget = trading_budget
  if active_tier is not None and active_tier.max_option_notional_pct > Decimal("0"):
    max_notional_budget = min(trading_budget, avail_cash * active_tier.max_option_notional_pct)
  target_lots = runner.options_engine.compute_target_lots(max_notional_budget, ltp, contract.lotsize)
  if target_lots < 1:
    return _tag_rvol({
        "status": "NO_AFFORDABLE_STRIKE",
        "available_cash_inr": str(avail_cash),
        "trading_budget_inr": str(trading_budget),
        "option_type": opt_type,
    })
  order_qty = target_lots * contract.lotsize

  notional_inr = ltp * Decimal(order_qty)
  if notional_inr > Decimal("0"):
    est_rt_fee = runner.cost_engine.estimate_fno_option_roundtrip_cost(order_qty, ltp)
    fee_pct = est_rt_fee / notional_inr
    fee_cap = active_tier.max_fee_to_notional_pct if active_tier is not None else Decimal("0.0150")
    if fee_pct > fee_cap:
      logger.info(
          "F&O tick rejected: FEE_TO_NOTIONAL_EXCEEDED (%s fee=%s pct=%s cap=%s)",
          contract.symbol,
          est_rt_fee,
          fee_pct,
          fee_cap,
      )
      return _tag_rvol({
          "status": "FEE_TO_NOTIONAL_EXCEEDED",
          "fee_pct": str(fee_pct),
          "max_fee_pct": str(fee_cap),
          "estimated_roundtrip_fee_inr": str(est_rt_fee),
      })

  expiry_date = datetime.strptime(contract.expiry, "%d%b%Y").date()
  fno_risk = runner.risk_engine.validate_fno_order(
      symbol=contract.symbol,
      quantity=order_qty,
      lotsize=contract.lotsize,
      premium=ltp,
      available_margin_inr=trading_budget,
      dte=(expiry_date - dt_ist.date()).days,
      max_premium_at_risk_inr=max(Decimal("850.00"), trading_budget * Decimal("0.90")),
  )
  if not fno_risk.approved:
    return _tag_rvol({"status": "RISK_REJECTED", "reason": fno_risk.reason_code, "explanation": fno_risk.explanation})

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
  resp = eff_gw.place_order(entry_req)
  if resp.status == "ACCEPTED" and resp.broker_order_id and hasattr(eff_gw, "get_order_status"):
    timemod.sleep(1.0)
    checked = eff_gw.get_order_status(resp.broker_order_id)
    if checked is not None:
      resp = checked
  if resp.status == "ACCEPTED" and resp.broker_order_id:
    with runner.SessionLocal() as db:
      owner_user_id = require_owner_user_id(db)
      db.add(OrderRecord(
          user_id=owner_user_id,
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
  pos = runner.options_engine.on_order_filled(contract=contract, fill_price=fill_p, fill_quantity=fill_qty, fill_time_utc=ts)
  with runner.SessionLocal() as db:
    owner_user_id = require_owner_user_id(db)
    db.add(OrderRecord(
        user_id=owner_user_id,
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
        user_id=owner_user_id,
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
