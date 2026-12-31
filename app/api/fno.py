"""F&O domain router: NIFTY index options momentum engine status and live tick execution."""

from datetime import datetime, timezone
from decimal import Decimal
import logging
import os
from fastapi import APIRouter, Depends, HTTPException, status

from app.core.execution_guard import is_live_mode_authorized
from app.core.money import round_to_tick
from app.api.deps import (
    _cfg,
    _daily_runner,
    _options_engine,
    _options_resolver,
    _SessionLocal,
    MarketCandleRecord,
    require_api_key,
    require_owner,
    round_paise,
    to_decimal,
    to_ist,
    BrokerOrderRequest,
    PortfolioLedger,
    PositionRecord,
)
from app.core.database import require_owner_user_id

router = APIRouter(tags=["F&O Options"])
logger = logging.getLogger(__name__)


def _is_option_symbol(symbol: str) -> bool:
  s = (symbol or "").strip().upper()
  return len(s) > 3 and s[-2:] in ("CE", "PE") and s[-3].isdigit()


@router.get("/options/status", dependencies=[Depends(require_api_key)])
def get_options_engine_status():
  """Returns the live status of the NIFTY weekly index options momentum engine."""
  nearest_exp = _options_resolver.get_nearest_expiry("NIFTY", non_blocking=True)
  active_pos = _options_engine.active_position
  pos_data = None
  if active_pos:
    pos_data = {
        "position_id": active_pos.position_id,
        "symbol": active_pos.symbol,
        "token": active_pos.token,
        "option_type": active_pos.option_type,
        "strike": str(active_pos.strike),
        "expiry": active_pos.expiry,
        "quantity": active_pos.quantity,
        "entry_price": str(active_pos.entry_price),
        "current_stop_price": str(active_pos.current_stop_price),
        "target_price_1": str(active_pos.target_price_1),
        "trailing_activated": active_pos.trailing_activated,
        "highest_price": str(active_pos.highest_price_since_entry),
    }
  elif not pos_data:
    with _SessionLocal() as db:
      open_db_positions = db.query(PositionRecord).filter(PositionRecord.status == "OPEN").all()
      open_db_pos = next((p for p in open_db_positions if _is_option_symbol(p.symbol)), None)
      if open_db_pos:
        contract = _options_resolver.get_contract_by_symbol(open_db_pos.symbol)
        pos_data = {
            "position_id": open_db_pos.position_id,
            "symbol": open_db_pos.symbol,
            "token": contract.token if contract else "",
            "option_type": "CE" if "CE" in open_db_pos.symbol else "PE",
            "strike": str(contract.strike) if contract else "",
            "expiry": contract.expiry if contract else "",
            "quantity": open_db_pos.quantity,
            "entry_price": str(open_db_pos.entry_price),
            "current_stop_price": str(open_db_pos.current_stop_price),
            "target_price_1": str(round_paise(open_db_pos.entry_price * Decimal("1.50"))),
            "trailing_activated": open_db_pos.trailing_activated,
            "highest_price": str(open_db_pos.highest_price_since_entry),
        }

  session_pnl = _options_engine.session_realized_pnl
  trades_count = _options_engine.session_trades_count
  today_ist = to_ist(datetime.now(timezone.utc)).strftime("%Y-%m-%d")
  now_utc = datetime.now(timezone.utc)
  session_start_utc = datetime.fromisoformat(f"{today_ist}T09:15:00+05:30").astimezone(timezone.utc)
  with _SessionLocal() as db:
    nifty_candles = (
        db.query(MarketCandleRecord)
        .filter(
            MarketCandleRecord.symbol == "NIFTY",
            MarketCandleRecord.interval_minutes == 1,
        )
        .all()
    )
    nifty_bars_count = 0
    for candle in nifty_candles:
      timestamp = candle.timestamp_utc
      if isinstance(timestamp, str):
        timestamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
      if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
      timestamp = timestamp.astimezone(timezone.utc)
      if session_start_utc <= timestamp <= now_utc:
        nifty_bars_count += 1
    opt_positions = db.query(PositionRecord).filter(PositionRecord.session_date == today_ist).all()
    opt_closed = [p for p in opt_positions if p.status == "CLOSED" and _is_option_symbol(p.symbol)]
    if opt_closed:
      trades_count = len(opt_closed)
      session_pnl = sum([to_decimal(p.realized_pnl_inr) for p in opt_closed], Decimal("0.00"))
    else:
      trades_count = 0
      session_pnl = Decimal("0.00")

  fno_policy = (
      "PAPER_TRADING_ONLY"
      if os.environ.get("ALPHATRADE_FNO_PAPER_ONLY", "true").lower() in ("true", "1", "yes")
      else "ANGEL_LIVE_WALLET_NFO"
  )
  fno_paper_only = os.environ.get("ALPHATRADE_FNO_PAPER_ONLY", "true").lower() in ("true", "1", "yes")
  system_execution_mode = os.environ.get("ALPHATRADE_EXECUTION_MODE", _cfg.execution_mode)

  morning_budget = _options_engine.morning_budget_inr
  cap_inr = _options_engine.COMPOUNDING_CAP_INR
  surplus_inr = Decimal("0.00")
  margin_error: str | None = None
  if _daily_runner.live_gateway is not None and _daily_runner.live_gateway.is_connected():
    try:
      live_cash = _daily_runner.live_gateway.get_margins().available_cash
      morning_budget, surplus_inr = _options_engine.compute_compounding_budget(live_cash)
    except Exception as exc:
      margin_error = str(exc)
      logger.warning("Failed to fetch live Angel One margin for /options/status: %s", exc)
  elif morning_budget is None and fno_paper_only:
    # Populate real PAPER wallet cash so Tab 7 never shows Budget: — during MIDDAY_CHOP/off-window.
    try:
      prof = _cfg.strategy.risk_profiles[_cfg.active_risk_profile]
      with _SessionLocal() as db:
        paper_cash = PortfolioLedger(
            db, prof.reference_capital, user_id=1, include_legacy_positions=True
        ).get_cash_balance()
      morning_budget, surplus_inr = _options_engine.compute_compounding_budget(paper_cash)
    except Exception as exc:
      logger.warning("Failed to fetch PAPER wallet cash for /options/status: %s", exc)

  active_tier = _daily_runner.capital_router.get_active_tier() if getattr(_daily_runner, "capital_router", None) is not None else None
  now_ist_t = to_ist(datetime.now(timezone.utc)).time()
  from datetime import time as dt_time
  chop_window_active = bool(
      (active_tier.exclude_midday_chop if active_tier is not None else True)
      and dt_time(11, 15) <= now_ist_t < dt_time(13, 30)
  )
  return {
      "strategy": "NIFTY_WEEKLY_OPTION_ORB_MOMENTUM",
      "execution_mode": fno_policy,
      "system_execution_mode": system_execution_mode,
      "fno_paper_only": fno_paper_only,
      "nifty_bars_count": nifty_bars_count,
      "nearest_expiry": nearest_exp,
      "orb_formed": _options_engine.orb_formed or bool(trades_count > 0),
      "orb_high": str(_options_engine.orb_high) if _options_engine.orb_high else None,
      "orb_low": str(_options_engine.orb_low) if _options_engine.orb_low else None,
      "session_trades_count": trades_count,
      "max_daily_trades": _options_engine.max_daily_trades,
      "session_realized_pnl_inr": str(session_pnl),
      "last_trade_won": _options_engine.last_trade_won,
      "compounding_cap_inr": str(cap_inr),
      "trading_budget_inr": str(morning_budget) if morning_budget is not None else None,
      "surplus_above_cap_inr": str(surplus_inr),
      "margin_error": margin_error,
      "last_weekly_sweep": _daily_runner.last_weekly_sweep,
      "active_position": pos_data,
      "trade_history_count": trades_count,
      "capital_tier": active_tier.to_dict() if active_tier is not None else None,
      "chop_window_active": chop_window_active,
      "last_tick_status": getattr(_daily_runner, "_last_options_status", None),
  }


@router.post("/options/tick", dependencies=[Depends(require_owner)])
def trigger_options_tick(
    spot_price: Decimal | None = None,
    rvol: Decimal = Decimal("1.35"),
    target_price: Decimal | None = None,
    option_type: str = "CE",
    expiry: str | None = None,
):
  """Evaluates NIFTY options ORB breakout and routes budget-aware live order to Angel One."""
  option_type = option_type.strip().upper()
  if option_type not in ("CE", "PE"):
    raise HTTPException(status_code=422, detail="option_type must be 'CE' or 'PE'.")
  if _daily_runner.risk_engine.kill_switch_active:
    raise HTTPException(status_code=422, detail="Trading kill switch is active.")
  now_utc = datetime.now(timezone.utc)
  from app.services.runner_options import get_effective_options_gateway
  gateway = get_effective_options_gateway(_daily_runner)
  if gateway is None:
    raise HTTPException(status_code=503, detail="Broker gateway unavailable; no order placed.")

  # Gate 1: F&O paper-only enforcement & live mode authorization
  fno_paper_only = os.environ.get("ALPHATRADE_FNO_PAPER_ONLY", "true").lower() in ("true", "1", "yes")
  if not getattr(gateway, "fno_paper_mode_only", False):
    if fno_paper_only:
      raise HTTPException(
          status_code=422,
          detail="F&O live execution is blocked. Set ALPHATRADE_FNO_PAPER_ONLY=false to enable (after thorough testing).",
      )
    if not is_live_mode_authorized():
      raise HTTPException(
          status_code=status.HTTP_403_FORBIDDEN,
          detail="Live trading is not authorized (missing ALPHATRADE_EXECUTION_MODE=LIVE or confirmation).",
      )

  # Gate 2: Ensure gateway connected
  if not gateway.is_connected():
    try:
      gateway.connect()
    except Exception as exc:
      raise HTTPException(
          status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
          detail=f"Angel One gateway connection failed: {exc}",
      ) from exc

  # Gate 3: Kill-switch check via RiskEngine
  prof = _cfg.strategy.risk_profiles[_cfg.active_risk_profile]
  with _SessionLocal() as db:
    owner_user_id = require_owner_user_id(db)
    ledger = PortfolioLedger(db, prof.reference_capital, user_id=owner_user_id)
    reconciled, reconcile_msg = ledger.reconcile()
  if not reconciled:
    raise HTTPException(
        status_code=422,
        detail=f"Kill-switch active — ledger reconciliation failed: {reconcile_msg}",
    )

  # Gate 4: Query live wallet available cash from Angel One RMS (fail closed)
  try:
    rms = gateway.get_margins()
    avail_cash = rms.available_cash
  except Exception as exc:
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=f"Live margin query failed — cannot determine available cash. No order placed. Error: {exc}",
    ) from exc

  # Gate 5: Query live NIFTY spot price (fail closed unless explicitly provided)
  spot = spot_price
  if spot is None:
    try:
      spot = gateway.get_nifty_spot_quote()
    except Exception as exc:
      raise HTTPException(
          status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
          detail=f"Live NIFTY spot quote failed — cannot determine market price. No order placed. Error: {exc}",
      ) from exc

  if not spot.is_finite() or spot <= 0 or not avail_cash.is_finite() or avail_cash < 0:
    raise HTTPException(status_code=422, detail="Invalid spot price or available cash.")
  try:
    find_kwargs: dict = {
        "available_cash": avail_cash,
        "spot": spot,
        "target_price": target_price,
        "option_type": option_type,
    }
    if expiry is not None:
      find_kwargs["expiry"] = expiry
    contract, ltp = gateway.find_budget_option(_options_resolver, **find_kwargs)
  except Exception as exc:
    raise HTTPException(status_code=503, detail="Option quotes unavailable; no order placed.") from exc

  if not contract:
    return {
        "status": "NO_AFFORDABLE_STRIKE",
        "available_cash_inr": str(avail_cash),
        "nifty_spot": str(spot),
        "explanation": "No NIFTY options found within available wallet balance.",
    }

  try:
    expiry_date = datetime.strptime(contract.expiry, "%d%b%Y").date()
  except (TypeError, ValueError) as exc:
    raise HTTPException(status_code=422, detail="Invalid contract expiry.") from exc

  # Gate 6: RiskEngine F&O validation (budget cap aligned with options engine budget)
  fno_budget = getattr(_options_engine, "max_budget_per_trade_inr", Decimal("850.00"))
  fno_risk = _daily_runner.risk_engine.validate_fno_order(
      symbol=contract.symbol,
      quantity=contract.lotsize,
      lotsize=contract.lotsize,
      premium=ltp,
      available_margin_inr=avail_cash,
      dte=(expiry_date - to_ist(now_utc).date()).days,
      max_premium_at_risk_inr=max(fno_budget, avail_cash * Decimal("0.75")),
  )
  if not fno_risk.approved:
    raise HTTPException(
        status_code=422,
        detail=f"F&O RMS gate rejection: {fno_risk.explanation}",
    )

  order_req = BrokerOrderRequest(
      symbol=contract.symbol,
      side="BUY",
      quantity=contract.lotsize,
      order_type="LIMIT",
      price=ltp,
      exchange="NFO",
      symbol_token=contract.token,
      product_type="INTRADAY",
      idempotency_key=f"FNO_ENTRY_{contract.symbol}_{to_ist(now_utc).strftime('%Y%m%d_%H%M')}",
      tag=f"NIFTY_OPT_ORB_{option_type}",
  )

  resp = gateway.place_order(order_req)

  pos = None
  if resp.status == "FILLED":
    try:
      fill_p = resp.average_price if resp.average_price is not None and resp.average_price > 0 else ltp
    except TypeError:
      fill_p = ltp
    try:
      fill_qty = resp.filled_quantity if resp.filled_quantity is not None and resp.filled_quantity > 0 else contract.lotsize
    except TypeError:
      fill_qty = contract.lotsize
    pos = _options_engine.on_order_filled(
        contract=contract,
        fill_price=fill_p,
        fill_quantity=fill_qty,
        fill_time_utc=now_utc,
    )
    if pos is not None:
      with _SessionLocal() as db:
        from app.core.database import OrderRecord
        db_ord = OrderRecord(
            user_id=owner_user_id,
            order_id=resp.broker_order_id or f"ORD_{pos.position_id}",
            session_date=to_ist(now_utc).strftime("%Y-%m-%d"),
            idempotency_key=f"FNO_{pos.position_id}",
            symbol=pos.symbol,
            side="BUY",
            requested_qty=pos.quantity,
            filled_qty=pos.quantity if resp.status == "FILLED" else 0,
            reference_price=pos.entry_price,
            status=resp.status,
            reason=f"NIFTY_ORB_HIGH_BREAKOUT_{option_type}",
            created_at_utc=now_utc,
            updated_at_utc=now_utc,
        )
        db_pos = PositionRecord(
            user_id=owner_user_id,
            position_id=pos.position_id,
            symbol=pos.symbol,
            session_date=to_ist(now_utc).strftime("%Y-%m-%d"),
            status="OPEN",
            quantity=pos.quantity,
            entry_price=pos.entry_price,
            initial_stop_price=pos.initial_stop_price,
            current_stop_price=pos.current_stop_price,
            trailing_activation_price=pos.trailing_activation_price,
            trailing_activated=pos.trailing_activated,
            highest_price_since_entry=pos.highest_price_since_entry,
            trailing_drop_pct=Decimal("0.10"),
            opened_at_utc=now_utc,
        )
        db.add(db_ord)
        db.add(db_pos)
        db.commit()

  return {
      "status": "ORDER_PLACED" if resp.status in ("ACCEPTED", "FILLED", "SUBMITTED") else "ORDER_FAILED",
      "order_request": {
          "symbol": order_req.symbol,
          "side": order_req.side,
          "quantity": order_req.quantity,
          "exchange": order_req.exchange,
          "symbol_token": order_req.symbol_token,
          "estimated_cost_inr": str(ltp * contract.lotsize),
      },
      "broker_response": {
          "broker_order_id": resp.broker_order_id,
          "status": resp.status,
          "rejection_reason": resp.rejection_reason,
      },
      "target_levels": {
          "entry_price": str(pos.entry_price) if pos else str(ltp),
          "stop_loss_price_25pct": str(pos.initial_stop_price) if pos else str(round_to_tick(ltp * Decimal("0.75"), Decimal("0.05"))),
          "breakeven_activation_30pct": str(pos.trailing_activation_price) if pos else str(round_to_tick(ltp * Decimal("1.30"), Decimal("0.05"))),
          "target_price_1_50pct": str(pos.target_price_1) if pos else str(round_to_tick(ltp * Decimal("1.50"), Decimal("0.05"))),
          "super_target_100pct": str(round_to_tick(pos.entry_price * Decimal("2.00"), Decimal("0.05"))) if pos else str(round_to_tick(ltp * Decimal("2.00"), Decimal("0.05"))),
      },
      "position": {
          "symbol": pos.symbol if pos else None,
          "entry_price": str(pos.entry_price) if pos else None,
          "stop_price": str(pos.initial_stop_price) if pos else None,
          "target_price": str(pos.target_price_1) if pos else None,
      } if pos else None,
  }


@router.post("/options/exit", dependencies=[Depends(require_owner)])
def exit_active_option(exit_price: Decimal | None = None):
  """Exits the active NIFTY option position at live LTP or explicit exit_price."""
  if _daily_runner.risk_engine.kill_switch_active:
    raise HTTPException(status_code=422, detail="Trading kill switch is active.")
  pos = _options_engine.active_position
  if pos is None:
    raise HTTPException(status_code=404, detail="No active NIFTY option position open.")
  from app.services.runner_options import get_effective_options_gateway
  gateway = get_effective_options_gateway(_daily_runner)
  if gateway is None:
    raise HTTPException(status_code=503, detail="Broker gateway unavailable; no exit placed.")
  fno_paper_only = os.environ.get("ALPHATRADE_FNO_PAPER_ONLY", "true").lower() in ("true", "1", "yes")
  if not getattr(gateway, "fno_paper_mode_only", False):
    if fno_paper_only:
      raise HTTPException(status_code=422, detail="F&O live execution is blocked.")
    if not is_live_mode_authorized():
      raise HTTPException(status_code=403, detail="Live trading is not authorized.")

  ltp = exit_price if exit_price is not None else gateway.get_option_ltp(pos.token)
  if ltp is None or not ltp.is_finite() or ltp <= Decimal("0"):
    raise HTTPException(status_code=503, detail="Option exit quote unavailable; no exit placed.")

  now_utc = datetime.now(timezone.utc)
  dt_ist = to_ist(now_utc)
  with _SessionLocal() as db:
    owner_user_id = require_owner_user_id(db)
  req = BrokerOrderRequest(
      symbol=pos.symbol,
      side="SELL",
      quantity=pos.quantity,
      order_type="LIMIT",
      price=ltp,
      exchange="NFO",
      symbol_token=pos.token,
      product_type="INTRADAY",
      idempotency_key=f"FNO_MANUAL_EXIT_{pos.position_id}_{dt_ist.strftime('%H%M%S')}",
      tag=f"NIFTY_OPT_EXIT_{pos.option_type}",
  )
  resp = gateway.place_order(req)
  if resp.status != "FILLED":
    return {"status": "EXIT_FAILED", "broker_status": resp.status, "rejection_reason": resp.rejection_reason}

  closed = _options_engine.on_position_closed(resp.average_price or ltp, "MANUAL_EXIT", now_utc)
  with _SessionLocal() as db:
    from app.core.database import OrderRecord
    db.add(OrderRecord(
        user_id=owner_user_id,
        order_id=resp.broker_order_id or f"ORD_EXIT_{pos.position_id}",
        session_date=dt_ist.strftime("%Y-%m-%d"),
        idempotency_key=req.idempotency_key,
        symbol=pos.symbol,
        side="SELL",
        requested_qty=pos.quantity,
        filled_qty=pos.quantity,
        reference_price=resp.average_price or ltp,
        status=resp.status,
        reason="MANUAL_EXIT",
        created_at_utc=now_utc,
        updated_at_utc=now_utc,
    ))
    db_pos = db.query(PositionRecord).filter(PositionRecord.position_id == pos.position_id).first()
    if db_pos is not None and closed is not None:
      db_pos.user_id = owner_user_id
      db_pos.status = "CLOSED"
      db_pos.exit_price = resp.average_price or ltp
      db_pos.exit_reason = "MANUAL_EXIT"
      db_pos.realized_pnl_inr = closed.realized_pnl
      db_pos.unrealized_pnl_inr = Decimal("0.00")
      db_pos.closed_at_utc = now_utc
    db.commit()
  return {
      "status": "CLOSED",
      "symbol": pos.symbol,
      "exit_price": str(resp.average_price or ltp),
      "realized_pnl_inr": str(closed.realized_pnl if closed else Decimal("0.00")),
  }


def _load_experiment_context():
  from app.services.runner_options import get_fno_2500_paper_engine
  engine = get_fno_2500_paper_engine(_daily_runner)
  now_utc = datetime.now(timezone.utc)
  today_ist = to_ist(now_utc).strftime("%Y-%m-%d")
  session_start_utc = datetime.fromisoformat(f"{today_ist}T09:15:00+05:30").astimezone(timezone.utc)
  prof = _cfg.strategy.risk_profiles[_cfg.active_risk_profile]
  with _SessionLocal() as db:
    ledger = PortfolioLedger(db, prof.reference_capital, user_id=1, include_legacy_positions=True)
    wallet_cash = ledger.get_cash_balance()
    rows = (
        db.query(MarketCandleRecord)
        .filter(
            MarketCandleRecord.symbol == "NIFTY",
            MarketCandleRecord.interval_minutes == 1,
        )
        .order_by(MarketCandleRecord.timestamp_utc.asc())
        .all()
    )
    nifty_bars = []
    for row in rows:
      ts = row.timestamp_utc
      if isinstance(ts, str):
        ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
      if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
      ts = ts.astimezone(timezone.utc)
      if session_start_utc <= ts <= now_utc:
        nifty_bars.append(row)
  return engine, wallet_cash, nifty_bars, now_utc


@router.get("/options/experiment/state", dependencies=[Depends(require_api_key)])
def get_options_experiment_state():
  """Returns live read-only state & inline chart series for EXPERIMENT_2500_PAPER."""
  engine, wallet_cash, nifty_bars, now_utc = _load_experiment_context()
  return engine.build_state_payload(wallet_cash, nifty_bars, now_utc=now_utc)


@router.get("/options/experiment/history", dependencies=[Depends(require_api_key)])
def get_options_experiment_history():
  """Returns all running & closed trades and persisted samples for EXPERIMENT_2500_PAPER."""
  engine, wallet_cash, nifty_bars, now_utc = _load_experiment_context()
  payload = engine.build_state_payload(wallet_cash, nifty_bars, now_utc=now_utc)
  return {
      "profile": payload["profile"],
      "execution_mode": payload["execution_mode"],
      "wallet_cash_inr": payload["wallet_cash_inr"],
      "wallet_floor_inr": payload["wallet_floor_inr"],
      "wallet_curve": payload["wallet_curve"],
      "trades": payload["trades"],
      "samples": engine._load_samples(limit=500),
  }
