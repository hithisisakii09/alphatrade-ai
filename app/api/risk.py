from app.api.deps import require_api_key
"""Risk domain router: Risk status, VaR, ERC capital allocation, and intraday margin stress."""

from decimal import Decimal, ROUND_DOWN
from fastapi import Depends, APIRouter, HTTPException, Query, Request

from app.core.database import MarketCandleRecord
from app.services.notifications import WebhookNotificationService
from app.api.deps import (
    _cfg,
    _daily_runner,
    _SessionLocal,
    get_tenant_user_id,
    get_portfolio_ledger_scope,
    to_decimal,
    IntradayMarginStressEngine,
    PortfolioLedger,
    PortfolioVaREngine,
    PositionRecord,
    RiskParityAllocator,
)

router = APIRouter(tags=["Risk"])


@router.get("/risk/status", dependencies=[Depends(require_api_key)])
def get_risk_status(request: Request):
  tenant_uid = get_tenant_user_id(request)
  prof = _cfg.strategy.risk_profiles[_cfg.active_risk_profile]
  with _SessionLocal() as db:
    ledger_user_id, include_legacy = get_portfolio_ledger_scope(db, tenant_uid)
    ledger = PortfolioLedger(
        db, prof.reference_capital, user_id=ledger_user_id, include_legacy_positions=include_legacy
    )
    reconciled, msg = ledger.reconcile()
    active_tier = (
        _daily_runner.capital_router.get_active_tier()
        if hasattr(_daily_runner, "capital_router") and _daily_runner.capital_router is not None
        else None
    )
    return {
        "active_risk_profile": _cfg.active_risk_profile,
        "capital_tier": active_tier.to_dict() if active_tier is not None else None,
        "exit_mode": prof.exit_mode,
        "max_risk_per_trade_pct": str(prof.max_risk_per_trade_pct),
        "max_daily_loss_pct": str(prof.max_daily_loss_pct),
        "initial_stop_pct": str(prof.initial_stop_pct),
        "trailing_activation_pct": str(prof.trailing_activation_pct),
        "trailing_drop_pct": str(prof.trailing_drop_pct),
        "max_cost_to_risk_ratio": str(prof.max_cost_to_risk_ratio),
        "max_open_positions": prof.max_open_positions,
        "open_positions_count": len(ledger.get_open_positions()),
        "deployed_exposure_inr": str(ledger.get_deployed_exposure()),
        "ledger_reconciled": reconciled,
        "reconciliation_status": msg,
        "kill_switch_active": bool(_daily_runner.risk_engine.kill_switch_active),
    }


@router.get("/risk/var", dependencies=[Depends(require_api_key)])
def get_portfolio_var_endpoint(
    request: Request,
    symbols: str | None = None,
    lookback_bars: int = Query(default=1500, ge=10, le=5000),
):
  tenant_uid = get_tenant_user_id(request)
  prof = _cfg.strategy.risk_profiles[_cfg.active_risk_profile]
  with _SessionLocal() as db:
    ledger_user_id, include_legacy = get_portfolio_ledger_scope(db, tenant_uid)
    ledger = PortfolioLedger(
        db, prof.reference_capital, user_id=ledger_user_id, include_legacy_positions=include_legacy
    )
    cash_bal = ledger.get_cash_balance()
    deployed = ledger.get_deployed_exposure()
    unrealized = ledger.get_daily_unrealized_pnl()
    total_eq = PortfolioLedger.calculate_net_equity(
        cash_bal, deployed, unrealized, ledger.get_open_position_entry_fees()
    )
    holdings: dict[str, Decimal] = {}

    if symbols:
      sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()]
      equal_weight = total_eq / Decimal(len(sym_list)) if sym_list else Decimal("0")
      for s in sym_list:
        holdings[s] = equal_weight
    else:
      for p in ledger.get_open_positions():
        notional = to_decimal(p.quantity) * to_decimal(p.entry_price)
        holdings[p.symbol] = holdings.get(p.symbol, Decimal("0")) + notional

    db_file = _cfg.database_url.replace("sqlite:///", "")
    engine = PortfolioVaREngine(db_file, session_factory=_SessionLocal)
    report = engine.compute_portfolio_risk(
        holdings=holdings,
        total_equity_inr=total_eq,
        lookback_bars=lookback_bars,
    )

    return {
        "timestamp_utc": report.timestamp_utc.isoformat(),
        "total_equity_inr": str(report.total_equity_inr),
        "total_exposure_inr": str(report.total_exposure_inr),
        "holdings_count": report.metrics.holdings_count,
        "metrics": {
            "portfolio_volatility_daily_pct": str(report.metrics.portfolio_volatility_daily_pct),
            "var_95_pct": str(report.metrics.var_95_pct),
            "var_95_inr": str(report.metrics.var_95_inr),
            "var_99_pct": str(report.metrics.var_99_pct),
            "var_99_inr": str(report.metrics.var_99_inr),
            "cvar_95_pct": str(report.metrics.cvar_95_pct),
            "cvar_95_inr": str(report.metrics.cvar_95_inr),
            "cvar_99_pct": str(report.metrics.cvar_99_pct),
            "cvar_99_inr": str(report.metrics.cvar_99_inr),
            "cf_var_95_pct": str(report.metrics.cf_var_95_pct),
            "cf_var_95_inr": str(report.metrics.cf_var_95_inr),
            "cf_var_99_pct": str(report.metrics.cf_var_99_pct),
            "cf_var_99_inr": str(report.metrics.cf_var_99_inr),
            "undiversified_var_95_inr": str(report.metrics.undiversified_var_95_inr),
            "diversification_benefit_pct": str(report.metrics.diversification_benefit_pct),
            "portfolio_skewness": str(report.metrics.portfolio_skewness),
            "portfolio_excess_kurtosis": str(report.metrics.portfolio_excess_kurtosis),
        },
        "weights": {s: str(w) for s, w in report.weights.items()},
        "individual_volatilities_daily_pct": {
            s: str(v) for s, v in report.individual_volatilities_daily_pct.items()
        },
        "correlation_matrix": {
            s1: {s2: str(c) for s2, c in inner.items()}
            for s1, inner in report.correlation_matrix.items()
        },
    }


@router.get("/risk/allocation", dependencies=[Depends(require_api_key)])
def get_risk_allocation_endpoint(
    request: Request,
    symbols: str = "RELIANCE,TCS,INFY,HDFCBANK,ICICIBANK,SBIN",
    method: str = "EQUAL_RISK_CONTRIBUTION",
    lookback_bars: int = Query(default=1500, ge=10, le=5000),
):
  tenant_uid = get_tenant_user_id(request)
  sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()]
  db_file = _cfg.database_url.replace("sqlite:///", "")
  allocator = RiskParityAllocator(db_path=db_file, session_factory=_SessionLocal)

  with _SessionLocal() as session:
    if session.query(MarketCandleRecord).first() is None:
      return {
          "status": "NO_MARKET_DATA",
          "method": method,
          "lookback_bars": lookback_bars,
          "portfolio_volatility_daily_pct": None,
          "diversification_ratio": None,
          "allocations": [],
      }
    prices: dict[str, Decimal] = {}
    for s in sym_list:
      latest = (
          session.query(MarketCandleRecord)
          .filter(MarketCandleRecord.symbol == s)
          .order_by(MarketCandleRecord.timestamp_utc.desc())
          .first()
      )
      if latest is not None:
        prices[s] = to_decimal(str(latest.close))

    active_symbols = [s for s in sym_list if s in prices]
    if not active_symbols:
      return {
          "status": "NO_MARKET_DATA",
          "method": method,
          "lookback_bars": lookback_bars,
          "portfolio_volatility_daily_pct": None,
          "diversification_ratio": None,
          "allocations": [],
      }

    prof = _cfg.strategy.risk_profiles[_cfg.active_risk_profile]
    ledger = PortfolioLedger(session, prof.reference_capital, user_id=tenant_uid)
    cash_bal = ledger.get_cash_balance()
    deployed = ledger.get_deployed_exposure()
    unrealized = ledger.get_daily_unrealized_pnl()
    total_eq = cash_bal + deployed + unrealized

  rep = allocator.allocate(
      symbols=active_symbols,
      prices=prices,
      total_capital_inr=total_eq,
      deployable_pct=prof.max_capital_deployed_pct,
      method=method.upper(),
      lookback_bars=lookback_bars,
  )
  return rep.to_dict()


@router.get("/risk/margin-stress", dependencies=[Depends(require_api_key)])
def get_margin_stress_endpoint(
    request: Request,
    symbols: str | None = None,
    candidate_symbol: str | None = None,
    candidate_qty: int = 0,
    candidate_price: Decimal | None = None,
):
  tenant_uid = get_tenant_user_id(request)
  engine = IntradayMarginStressEngine()
  with _SessionLocal() as session:
    prof = _cfg.strategy.risk_profiles[_cfg.active_risk_profile]
    ledger = PortfolioLedger(session, prof.reference_capital, user_id=tenant_uid)
    cash_bal = ledger.get_cash_balance()
    deployed = ledger.get_deployed_exposure()
    unrealized = ledger.get_daily_unrealized_pnl()
    total_eq = cash_bal + deployed + unrealized

    open_positions: dict[str, tuple[int, Decimal]] = {}
    pq = session.query(PositionRecord).filter(PositionRecord.status == "OPEN")
    if tenant_uid is not None:
      pq = pq.filter(PositionRecord.user_id == tenant_uid)
    db_positions = pq.all()
    for p in db_positions:
      open_positions[p.symbol] = (p.quantity, to_decimal(p.entry_price))

    if not open_positions and symbols:
      sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()]
      per_sym_notional = (total_eq * Decimal("0.80")) / Decimal(len(sym_list)) if sym_list else Decimal("0")
      for s in sym_list:
        latest = (
            session.query(MarketCandleRecord)
            .filter(MarketCandleRecord.symbol == s)
            .order_by(MarketCandleRecord.timestamp_utc.desc())
            .first()
        )
        if latest is None:
          raise HTTPException(status_code=503, detail=f"Market price unavailable for {s}.")
        p_val = to_decimal(str(latest.close))
        qty = int((per_sym_notional / p_val).to_integral_value(rounding=ROUND_DOWN)) if p_val > Decimal("0") else 1
        open_positions[s] = (max(1, qty), p_val)

  report = engine.evaluate_stress(
      open_positions=open_positions,
      candidate_symbol=candidate_symbol.upper() if candidate_symbol else None,
      candidate_qty=candidate_qty,
      candidate_price=Decimal(str(candidate_price)) if candidate_price is not None else Decimal("0.00"),
      total_equity_inr=total_eq,
      available_cash_inr=cash_bal,
  )
  if not report.passed:
    WebhookNotificationService().send_alert(
        title="Margin Stress Breach (>85%)",
        message="Intraday margin stress utilization exceeded 85% safety cap.",
        severity="CRITICAL",
        details={"utilization_pct": str(report.composite_utilization_pct)},
        background=True,
    )
  return report.to_dict()
