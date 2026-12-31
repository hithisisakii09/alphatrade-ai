"""Orders domain router: Orders, positions, exit endpoints, portfolio, and execution status."""

from datetime import datetime, timezone
from decimal import Decimal
import logging
import os
from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.core.clock import format_ist_timestamp, format_utc_timestamp
from app.core.database import FillRecord, MarketCandleRecord
from app.api.deps import (
    _algo_coordinator,
    _options_resolver,
    _cfg,
    _daily_runner,
    _SessionLocal,
    _shadow_reconciler,
    _sor,
    require_api_key,
    require_owner,
    get_tenant_user_id,
    get_portfolio_ledger_scope,
    is_live_mode_authorized,
    round_paise,
    to_decimal,
    to_ist,
    BrokerOrderRequest,
    ExecutionAnalyticsEngine,
    OrderRecord,
    PaperBroker,
    PortfolioLedger,
    PortfolioSnapshotRecord,
    PositionRecord,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Orders & Execution"])


@router.get("/orders", dependencies=[Depends(require_api_key)])
def get_orders(request: Request):
  tenant_uid = get_tenant_user_id(request)
  with _SessionLocal() as db:
    q = db.query(OrderRecord)
    if tenant_uid is not None:
      q = q.filter(OrderRecord.user_id == tenant_uid)
    orders = q.order_by(OrderRecord.id.desc()).limit(100).all()
    order_data = []
    for order in orders:
      latest_fill = None
      if order.filled_qty > 0:
        latest_fill = (
            db.query(FillRecord)
            .filter(FillRecord.order_id == order.order_id)
            .order_by(FillRecord.timestamp_utc.desc())
            .first()
        )
      filled_at = latest_fill.timestamp_utc if latest_fill is not None else (
          order.updated_at_utc if order.filled_qty > 0 else None
      )
      order_data.append({
          "order_id": order.order_id,
          "idempotency_key": order.idempotency_key,
          "symbol": order.symbol,
          "side": order.side,
          "requested_qty": order.requested_qty,
          "filled_qty": order.filled_qty,
          "reference_price": str(order.reference_price),
          "status": order.status,
          "reason": order.reason,
          "created_at_utc": format_utc_timestamp(order.created_at_utc),
          "created_at_ist": format_ist_timestamp(order.created_at_utc) or "Unavailable",
          "filled_at_utc": format_utc_timestamp(filled_at),
          "filled_at_ist": format_ist_timestamp(filled_at) or "—",
      })
    return {
        "orders": order_data
    }


@router.get("/positions", dependencies=[Depends(require_api_key)])
def get_positions(request: Request):
  tenant_uid = get_tenant_user_id(request)
  with _SessionLocal() as db:
    q = db.query(PositionRecord)
    if tenant_uid is not None:
      q = q.filter(PositionRecord.user_id == tenant_uid)
    positions = q.order_by(PositionRecord.id.desc()).limit(100).all()
    pos_rows = []
    for p in positions:
      entry_fees = to_decimal(p.entry_fees_inr)
      exit_fees = to_decimal(p.exit_fees_inr)
      if entry_fees == Decimal("0.00") and p.status == "CLOSED" and p.exit_price is not None:
        gross_closed = (to_decimal(p.exit_price) - to_decimal(p.entry_price)) * Decimal(p.quantity)
        implied_entry = round_paise(gross_closed - to_decimal(p.realized_pnl_inr) - exit_fees)
        if implied_entry > Decimal("0.00"):
          entry_fees = implied_entry
      total_fees = round_paise(entry_fees + exit_fees)
      pos_rows.append({
          "position_id": p.position_id,
          "symbol": p.symbol,
          "session_date": p.session_date,
          "status": p.status,
          "quantity": p.quantity,
          "entry_price": str(p.entry_price),
          "exit_price": str(p.exit_price) if p.exit_price is not None else None,
          "initial_stop_price": str(p.initial_stop_price),
          "current_stop_price": str(p.current_stop_price),
          "trailing_activation_price": str(p.trailing_activation_price),
          "trailing_activated": p.trailing_activated,
          "highest_price_since_entry": str(p.highest_price_since_entry),
          "realized_pnl_inr": str(p.realized_pnl_inr),
          "entry_fees_inr": str(entry_fees),
          "exit_fees_inr": str(exit_fees),
          "total_fees_inr": str(total_fees),
          "exit_reason": p.exit_reason,
          "opened_at_utc": format_utc_timestamp(p.opened_at_utc),
          "opened_at_ist": format_ist_timestamp(p.opened_at_utc) or "Unavailable",
          "closed_at_utc": format_utc_timestamp(p.closed_at_utc),
          "closed_at_ist": format_ist_timestamp(p.closed_at_utc) or "—",
      })
    return {"positions": pos_rows}


@router.post("/positions/{symbol}/exit", dependencies=[Depends(require_owner)])
def exit_position_by_symbol(
    symbol: str,
    request: Request,
    reason: str = "AUTONOMOUS_MANUAL_EXIT_ASAP",
):
  """Autonomously closes an open position at latest market price, immediately credits wallet margin, and allows cycling to the next trade."""
  sym_upper = symbol.strip().upper()
  prof = _cfg.strategy.risk_profiles[_cfg.active_risk_profile]
  now_utc = datetime.now(timezone.utc)
  dt_ist = to_ist(now_utc)
  session_date = dt_ist.strftime("%Y-%m-%d")
  tenant_uid = get_tenant_user_id(request)

  with _SessionLocal() as db:
    ledger_user_id, include_legacy = get_portfolio_ledger_scope(db, tenant_uid)
    ledger = PortfolioLedger(
        db, prof.reference_capital, user_id=ledger_user_id, include_legacy_positions=include_legacy
    )
    broker = PaperBroker(
        db, ledger, _daily_runner.cost_engine, _daily_runner.risk_engine, notification_service=_daily_runner.notification_service
    )
    broker.recover_state_after_restart()
    pos = ledger.get_open_position_by_symbol(sym_upper)
    if not pos:
      return {"status": "NOT_FOUND", "message": f"No open position found for {sym_upper}"}

    cached_bars = _daily_runner.candle_cache.get_bars(sym_upper)
    if cached_bars:
      ref_price = cached_bars[-1].close
    else:
      raise HTTPException(status_code=503, detail="Current market price unavailable; no exit submitted.")
    pos_id = pos.position_id
    pos_qty = pos.quantity

  if is_live_mode_authorized() and _daily_runner.live_gateway:
    is_nfo = _options_resolver.get_contract_by_symbol(sym_upper) is not None
    live_req = BrokerOrderRequest(
        symbol=sym_upper,
        side="SELL",
        quantity=pos_qty,
        price=ref_price,
        order_type="MARKET",
        exchange="NFO" if is_nfo else "NSE",
        product_type="INTRADAY" if is_nfo else "MIS",
        idempotency_key=f"ASAP_EXIT_{pos_id}_{dt_ist.strftime('%H%M%S')}",
    )
    try:
      live_resp = _daily_runner.live_gateway.place_order(live_req)
    except Exception as e:
      logger.warning(f"Error placing live exit order for {sym_upper}: {e}")
      raise HTTPException(status_code=503, detail=f"Live broker exit failed for {sym_upper}: {e}") from e
    if live_resp.status not in ("ACCEPTED", "FILLED"):
      raise HTTPException(
          status_code=502,
          detail=f"Live broker rejected exit for {sym_upper}: {live_resp.status} ({live_resp.rejection_reason})",
      )

  with _SessionLocal() as db:
    ledger_user_id, include_legacy = get_portfolio_ledger_scope(db, tenant_uid)
    ledger = PortfolioLedger(
        db, prof.reference_capital, user_id=ledger_user_id, include_legacy_positions=include_legacy
    )
    broker = PaperBroker(
        db, ledger, _daily_runner.cost_engine, _daily_runner.risk_engine, notification_service=_daily_runner.notification_service
    )
    broker.recover_state_after_restart()
    pos = ledger.get_open_position_by_symbol(sym_upper)
    if not pos:
      return {"status": "NOT_FOUND", "message": f"No open position found for {sym_upper}"}

    order, _ = broker.submit_order(
        idempotency_key=f"ASAP_EXIT_{pos_id}_{dt_ist.strftime('%H%M%S')}",
        symbol=sym_upper,
        session_date=session_date,
        side="SELL",
        quantity=pos_qty,
        reference_price=ref_price,
        timestamp_utc=now_utc,
    )
    order.reason = reason
    fill = broker.execute_fill_on_bar(
        order,
        bar_open_price=ref_price,
        timestamp_utc=now_utc,
    )

    reconciled, msg = ledger.reconcile()
    pnl_reconciliation = ledger.get_pnl_reconciliation()
    reconciled = reconciled and bool(pnl_reconciliation["reconciled"])
    if reconciled:
      msg = str(pnl_reconciliation["reconciliation_status"])
    elif msg == "RECONCILED_OK":
      msg = str(pnl_reconciliation["reconciliation_status"])
    cash_bal = ledger.get_cash_balance()

    return {
        "status": "SUCCESS",
        "symbol": sym_upper,
        "quantity": pos_qty,
        "exit_price": str(fill.fill_price) if fill else str(ref_price),
        "realized_pnl_inr": str(pos.realized_pnl_inr),
        "new_cash_balance_inr": str(cash_bal),
        "freed_for_next_trade": True,
        "reconciled": reconciled,
    }


@router.post("/positions/exit-all", dependencies=[Depends(require_owner)])
def exit_all_positions(
    request: Request,
    reason: str = "AUTONOMOUS_EXIT_ALL_ASAP",
):
  """Autonomously closes all open positions at market price to immediately free 100% of capital for new trades."""
  prof = _cfg.strategy.risk_profiles[_cfg.active_risk_profile]
  now_utc = datetime.now(timezone.utc)
  dt_ist = to_ist(now_utc)
  session_date = dt_ist.strftime("%Y-%m-%d")
  results = []
  tenant_uid = get_tenant_user_id(request)

  with _SessionLocal() as db:
    ledger_user_id, include_legacy = get_portfolio_ledger_scope(db, tenant_uid)
    ledger = PortfolioLedger(
        db, prof.reference_capital, user_id=ledger_user_id, include_legacy_positions=include_legacy
    )
    broker = PaperBroker(
        db, ledger, _daily_runner.cost_engine, _daily_runner.risk_engine, notification_service=_daily_runner.notification_service
    )
    broker.recover_state_after_restart()
    open_positions = ledger.get_open_positions()
    exit_targets: list[tuple[str, str, int, Decimal]] = []
    for pos in open_positions:
      cached_bars = _daily_runner.candle_cache.get_bars(pos.symbol)
      if not cached_bars:
        raise HTTPException(status_code=503, detail="Current market price unavailable; no exit submitted.")
      exit_targets.append((pos.position_id, pos.symbol, pos.quantity, cached_bars[-1].close))

  approved_targets: list[tuple[str, str, int, Decimal]] = []
  failed_symbols: list[str] = []
  live_active = is_live_mode_authorized() and _daily_runner.live_gateway is not None
  for pos_id, sym, qty, ref_price in exit_targets:
    if live_active:
      is_nfo = _options_resolver.get_contract_by_symbol(sym) is not None
      live_req = BrokerOrderRequest(
          symbol=sym,
          side="SELL",
          quantity=qty,
          price=ref_price,
          order_type="MARKET",
          exchange="NFO" if is_nfo else "NSE",
          product_type="INTRADAY" if is_nfo else "MIS",
          idempotency_key=f"ASAP_EXIT_ALL_{pos_id}_{dt_ist.strftime('%H%M%S')}",
      )
      try:
        live_resp = _daily_runner.live_gateway.place_order(live_req)
        if live_resp.status not in ("ACCEPTED", "FILLED"):
          logger.warning(f"Live exit-all rejected for {sym}: {live_resp.status} ({live_resp.rejection_reason})")
          failed_symbols.append(sym)
          continue
      except Exception as e:
        logger.warning(f"Error in live exit-all for {sym}: {e}")
        failed_symbols.append(sym)
        continue
    approved_targets.append((pos_id, sym, qty, ref_price))

  if live_active and failed_symbols and not approved_targets:
    raise HTTPException(
        status_code=502,
        detail=f"Live broker exit-all failed for: {', '.join(failed_symbols)}",
    )

  with _SessionLocal() as db:
    ledger_user_id, include_legacy = get_portfolio_ledger_scope(db, tenant_uid)
    ledger = PortfolioLedger(
        db, prof.reference_capital, user_id=ledger_user_id, include_legacy_positions=include_legacy
    )
    broker = PaperBroker(
        db, ledger, _daily_runner.cost_engine, _daily_runner.risk_engine, notification_service=_daily_runner.notification_service
    )
    broker.recover_state_after_restart()
    for pos_id, sym, qty, ref_price in approved_targets:
      pos = ledger.get_open_position_by_symbol(sym)
      if not pos:
        continue
      order, _ = broker.submit_order(
          idempotency_key=f"ASAP_EXIT_ALL_{pos_id}_{dt_ist.strftime('%H%M%S')}",
          symbol=sym,
          session_date=session_date,
          side="SELL",
          quantity=qty,
          reference_price=ref_price,
          timestamp_utc=now_utc,
      )
      order.reason = reason
      fill = broker.execute_fill_on_bar(order, bar_open_price=ref_price, timestamp_utc=now_utc)
      results.append({
          "symbol": sym,
          "exit_price": str(fill.fill_price) if fill else str(ref_price),
          "realized_pnl_inr": str(pos.realized_pnl_inr),
      })

    cash_bal = ledger.get_cash_balance()
    return {
        "status": "SUCCESS" if not failed_symbols else "PARTIAL",
        "positions_closed": results,
        "failed_symbols": failed_symbols,
        "total_closed": len(results),
        "available_cash_inr": str(cash_bal),
        "freed_for_next_trade": True,
    }


@router.get("/portfolio", dependencies=[Depends(require_api_key)])
def get_portfolio(request: Request):
  tenant_uid = get_tenant_user_id(request)
  prof = _cfg.strategy.risk_profiles[_cfg.active_risk_profile]
  rms = None
  if is_live_mode_authorized() and tenant_uid is None:
    if _daily_runner.live_gateway is None:
      raise HTTPException(status_code=503, detail="Live broker gateway unavailable.")
    try:
      rms = _daily_runner.live_gateway.get_margins()
    except Exception as exc:
      raise HTTPException(status_code=503, detail="Live broker balance unavailable.") from exc

  with _SessionLocal() as db:
    ledger_user_id, include_legacy = get_portfolio_ledger_scope(db, tenant_uid)
    ledger = PortfolioLedger(
        db, prof.reference_capital, user_id=ledger_user_id, include_legacy_positions=include_legacy
    )
    unrealized = ledger.get_daily_unrealized_pnl()
    cash_bal = ledger.get_cash_balance()
    deployed = ledger.get_deployed_exposure()
    net_equity = PortfolioLedger.calculate_net_equity(
        cash_bal, deployed, unrealized, ledger.get_open_position_entry_fees()
    )
    reconciled, msg = ledger.reconcile()
    pnl_reconciliation = ledger.get_pnl_reconciliation()
    reconciled = reconciled and bool(pnl_reconciliation["reconciled"])
    if reconciled or msg == "RECONCILED_OK":
      msg = str(pnl_reconciliation["reconciliation_status"])

    if rms is not None:
        broker_balances = {
            "cash_balance_inr": str(rms.available_cash),
            "used_margin_inr": str(rms.used_margin),
            "total_equity_inr": str(rms.total_equity),
        }
    else:
        broker_balances = None

    return {
        "starting_capital_inr": str(ledger.starting_capital_inr),
        "cash_balance_inr": str(cash_bal),
        "deployed_exposure_inr": str(deployed),
        "unrealized_pnl_inr": str(unrealized),
        "net_equity_inr": str(net_equity),
        "reconciled": reconciled,
        "reconciliation_message": msg,
        "ledger_cash_pnl_inr": pnl_reconciliation["ledger_cash_pnl_inr"],
        "position_realized_pnl_inr": pnl_reconciliation["position_realized_pnl_inr"],
        "reconciliation_delta_inr": pnl_reconciliation["reconciliation_delta_inr"],
        "rounding_tolerance_inr": pnl_reconciliation["rounding_tolerance_inr"],
        "broker_balances": broker_balances,
        "candle_cache": _daily_runner.candle_cache.get_cache_stats(),
    }


@router.get("/portfolio/summary", dependencies=[Depends(require_api_key)])
def get_portfolio_summary(request: Request):
  return get_portfolio(request)


@router.get("/portfolio/snapshots", dependencies=[Depends(require_api_key)])
def get_portfolio_snapshots(request: Request, limit: int = Query(default=150, ge=1, le=1000)):
  tenant_uid = get_tenant_user_id(request)
  with _SessionLocal() as db:
    ledger_user_id, include_legacy = get_portfolio_ledger_scope(db, tenant_uid)
    q = db.query(PortfolioSnapshotRecord)
    if tenant_uid is not None:
      q = q.filter(PortfolioSnapshotRecord.user_id == tenant_uid)
    elif ledger_user_id is not None:
      snaps = q.filter(PortfolioSnapshotRecord.user_id == ledger_user_id).order_by(PortfolioSnapshotRecord.id.desc()).limit(limit).all()
      if include_legacy and len(snaps) < limit:
        legacy_snaps = (
            db.query(PortfolioSnapshotRecord)
            .filter(("user_id", None))
            .order_by(PortfolioSnapshotRecord.id.desc())
            .limit(limit - len(snaps))
            .all()
        )
        snaps.extend(legacy_snaps)
        snaps.sort(key=lambda s: s.id, reverse=True)
    else:
      snaps = q.order_by(PortfolioSnapshotRecord.id.desc()).limit(limit).all()
    if tenant_uid is not None:
      snaps = (
          q.order_by(PortfolioSnapshotRecord.id.desc())
          .limit(limit)
          .all()
      )
    return {
        "count": len(snaps),
        "snapshots": [
            {
                "timestamp_utc": s.timestamp_utc.isoformat(),
                "cash_balance_inr": str(s.cash_balance_inr),
                "deployed_exposure_inr": str(s.deployed_exposure_inr),
                "unrealized_pnl_inr": str(s.unrealized_pnl_inr),
                "realized_pnl_today_inr": str(s.realized_pnl_inr),
                "net_equity_inr": str(s.net_equity_inr),
            }
            for s in reversed(snaps)
        ],
    }


@router.get("/execution/gateway/status", dependencies=[Depends(require_api_key)])
def get_execution_gateway_status_endpoint():
  statuses = [gw.get_status() for gw in _sor.gateways.values()]
  return {
      "default_gateway": _sor.default_gateway,
      "gateways_count": len(_sor.gateways),
      "gateways": [
          {
              "name": s.gateway_name,
              "protocol": s.protocol,
              "connected": s.connected,
              "latency_ms": s.latency_ms,
              "last_heartbeat_utc": s.last_heartbeat_utc.isoformat(),
          }
          for s in statuses
      ],
  }


@router.get("/execution/reconciliation/status", dependencies=[Depends(require_api_key)])
def get_execution_reconciliation_status_endpoint(request: Request):
  tenant_uid = get_tenant_user_id(request)
  with _SessionLocal() as session:
    q = session.query(PositionRecord).filter(PositionRecord.status == "OPEN")
    if tenant_uid is not None:
      q = q.filter(PositionRecord.user_id == tenant_uid)
    open_positions = q.all()
    internal_pos_map: dict[str, tuple[int, Decimal]] = {
        p.symbol: (p.quantity, to_decimal(p.entry_price)) for p in open_positions
    }
    prof = _cfg.strategy.risk_profiles[_cfg.active_risk_profile]
    ledger = PortfolioLedger(session, prof.reference_capital, user_id=tenant_uid)
    internal_margin = round_paise(ledger.get_deployed_exposure() * Decimal("0.20"))
    local_ledger_ok, local_ledger_status = ledger.reconcile()

  live_authorized = is_live_mode_authorized()
  execution_mode = os.environ.get(
      "ALPHATRADE_EXECUTION_MODE",
      str(_cfg.execution_mode),
  ).strip().upper()
  is_paper_mode = execution_mode == "PAPER"
  if not live_authorized and is_paper_mode:
    discrepancies = [] if local_ledger_ok else [{
        "type": "LOCAL_LEDGER",
        "message": local_ledger_status,
        "severity": "CRITICAL",
    }]
    return {
        "status": "HEALTHY" if local_ledger_ok else "LOCAL_LEDGER_ERROR",
        "reconciliation_status": "RECONCILED_OK" if local_ledger_ok else local_ledger_status,
        "reconciliation_mode": "PAPER_LOCAL_ONLY",
        "is_reconciled": local_ledger_ok,
        "audit_id": "PAPER_LOCAL_ONLY",
        "discrepancies_count": len(discrepancies),
        "discrepancies": discrepancies,
        "internal_positions_count": len(internal_pos_map),
        "broker_positions_count": None,
        "internal_margin_inr": str(internal_margin),
        "broker_margin_inr": None,
        "margin_discrepancy_inr": None,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
    }

  if not live_authorized:
    return {
        "status": "BROKER_UNAVAILABLE",
        "is_reconciled": False,
        "error": "Live mode is not authorized; reconciliation is unavailable.",
        "audit_id": "UNAVAILABLE",
        "discrepancies_count": 0,
        "discrepancies": [],
        "internal_positions_count": len(internal_pos_map),
        "broker_positions_count": 0,
        "margin_discrepancy_inr": "0.00",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
    }

  if _daily_runner.live_gateway is None:
    return {
        "status": "BROKER_UNAVAILABLE",
        "is_reconciled": False,
        "error": "Live broker gateway is not configured; reconciliation is unavailable.",
        "audit_id": "UNAVAILABLE",
        "discrepancies_count": 0,
        "discrepancies": [],
        "internal_positions_count": len(internal_pos_map),
        "broker_positions_count": 0,
        "margin_discrepancy_inr": "0.00",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
    }

  _shadow_reconciler.gateway = _daily_runner.live_gateway
  try:
    report = _shadow_reconciler.reconcile(
        explicit_internal_positions=internal_pos_map,
        explicit_internal_margin=internal_margin,
    )
    return report.to_dict()
  except Exception as exc:
    return {
        "status": "BROKER_UNAVAILABLE",
        "is_reconciled": False,
        "error": str(exc),
        "audit_id": "UNAVAILABLE",
        "discrepancies_count": 0,
        "discrepancies": [],
        "internal_positions_count": len(internal_pos_map),
        "broker_positions_count": 0,
        "margin_discrepancy_inr": "0.00",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/execution/algo/status", dependencies=[Depends(require_api_key)])
def get_execution_algo_status_endpoint():
  algos = [algo.to_dict() for algo in _algo_coordinator.active_algorithms.values()]
  total_active = sum(1 for a in algos if a["status"] == "ACTIVE")
  total_completed = sum(1 for a in algos if a["status"] == "COMPLETED")
  return {
      "active_algorithms_count": total_active,
      "completed_algorithms_count": total_completed,
      "algorithms": algos,
      "timestamp_utc": datetime.now(timezone.utc).isoformat(),
  }


@router.get("/execution/impact", dependencies=[Depends(require_api_key)])
def get_execution_impact_endpoint(
    symbol: str | None = None,
    side: str = "BUY",
    quantity: int = 100,
    price: Decimal | None = None,
):
  db_file = _cfg.database_url.replace("sqlite:///", "") if _cfg.database_url.startswith("sqlite:///") else ":memory:"
  engine = ExecutionAnalyticsEngine(db_file, session_factory=_SessionLocal)
  summary = engine.analyze_historical_executions()

  sim_breakdown = None
  if symbol:
    if price is None:
      with _SessionLocal() as db:
        latest = (
            db.query(MarketCandleRecord)
            .filter(MarketCandleRecord.symbol == symbol.upper())
            .order_by(MarketCandleRecord.timestamp_utc.desc())
            .first()
        )
      if latest is None:
        raise HTTPException(status_code=503, detail="Market price unavailable.")
      price = Decimal(str(latest.close))
    if not price.is_finite() or price <= 0:
      raise HTTPException(status_code=422, detail="Price must be finite and positive.")
    ref_p = price
    b = engine.compute_order_market_impact(
        symbol=symbol.upper(),
        side=side,
        quantity=quantity,
        raw_price=ref_p,
    )
    sim_breakdown = {
        "symbol": b.symbol,
        "side": b.side,
        "quantity": b.quantity,
        "raw_arrival_price": str(b.raw_arrival_price),
        "reference_volume": b.reference_volume,
        "participation_rate_pct": str(b.participation_rate_pct),
        "daily_volatility_pct": str(b.daily_volatility_pct),
        "temporary_impact_pct": str(b.temporary_impact_pct),
        "temporary_impact_inr": str(b.temporary_impact_inr),
        "permanent_impact_pct": str(b.permanent_impact_pct),
        "permanent_impact_inr": str(b.permanent_impact_inr),
        "total_impact_bps": str(b.total_impact_bps),
        "effective_execution_price": str(b.effective_execution_price),
        "implementation_shortfall_inr": str(b.implementation_shortfall_inr),
        "is_participation_compliant": b.is_participation_compliant,
        "max_allowed_participation_pct": str(b.max_allowed_participation_pct),
    }

  return {
      "summary": {
          "total_orders_analyzed": summary.total_orders_analyzed,
          "avg_slippage_bps": str(summary.avg_slippage_bps),
          "total_implementation_shortfall_inr": str(summary.total_implementation_shortfall_inr),
          "avg_participation_rate_pct": str(summary.avg_participation_rate_pct),
          "total_fees_and_impact_inr": str(summary.total_fees_and_impact_inr),
      },
      "by_symbol": summary.by_symbol,
      "simulation": sim_breakdown,
  }



@router.get("/execution/tca/summary", dependencies=[Depends(require_api_key)])
def get_execution_tca_summary_endpoint():
  tca_reports = []
  for algo in _algo_coordinator.active_algorithms.values():
    if algo.fills:
      rep = algo.compute_tca(
          final_market_price=algo.parent.arrival_price,
          interval_vwap=algo.parent.arrival_price,
          interval_twap=algo.parent.arrival_price,
      )
      tca_reports.append(rep.to_dict())

  return {
      "total_tca_reports": len(tca_reports),
      "reports": tca_reports,
      "timestamp_utc": datetime.now(timezone.utc).isoformat(),
  }
