"""Research domain router: Signals, trade reports, journals, backtests, Monte Carlo, and factor ablation."""

from datetime import datetime, date, timezone
from decimal import Decimal
import logging
import threading
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from app.api.deps import (
    _cfg,
    _SessionLocal,
    require_api_key,
    get_tenant_user_id,
    is_live_mode_authorized,
    to_decimal,
    to_ist,
    BacktestTradeRecord,
    compute_trade_analytics,
    generate_daily_report,
    generate_trade_journal_csv,
    list_backtest_summaries,
    PortfolioLedger,
    PositionRecord,
    run_augmented_factor_ablation_from_db,
    run_hyperparameter_optimization,
    run_monte_carlo_resampling,
    TradeSignalRecord,
)

router = APIRouter(tags=["Research & Reports"])
_research_lock = threading.Lock()
_DEFAULT_EQUITY_FALLBACK = ["TATASTEEL", "NTPC", "POWERGRID", "BEL", "WIPRO", "ITC"]


def _resolve_default_equity_symbols(db) -> list[str]:
  """Resolves active populated equity symbols from market_candles (excluding NIFTY index)."""
  try:
    rows = db.conn.cursor().execute(
        "SELECT DISTINCT symbol FROM market_candles WHERE symbol != 'NIFTY' ORDER BY symbol"
    ).fetchall()
    syms = [str(r[0]).strip().upper() for r in rows if r and r[0]]
    if syms:
      return syms
  except Exception:
    pass
  return list(_DEFAULT_EQUITY_FALLBACK)


def _fetch_closed_positions_with_legacy(db, tenant_uid: int | None):
  """Returns closed PositionRecord rows including legacy user_id IS NULL rows for owner."""
  pq = db.query(PositionRecord).filter(PositionRecord.status == "CLOSED")
  if tenant_uid is not None:
    rows = list(pq.filter(PositionRecord.user_id == tenant_uid).all())
    legacy = list(
        db.query(PositionRecord)
        .filter(PositionRecord.status == "CLOSED")
        .filter(("user_id", None))
        .all()
    )
    seen = {r.position_id for r in rows if getattr(r, "position_id", None)}
    for lr in legacy:
      if getattr(lr, "position_id", None) not in seen:
        rows.append(lr)
    return rows
  return pq.all()


@router.get("/signals", dependencies=[Depends(require_api_key)])
def get_signals():
  with _SessionLocal() as db:
    sigs = db.query(TradeSignalRecord).order_by(TradeSignalRecord.id.desc()).limit(100).all()
    return {
        "signals": [
            {
                "signal_id": s.signal_id,
                "symbol": s.symbol,
                "session_date": s.session_date,
                "signal_price": str(s.signal_price),
                "orb_high": str(s.orb_high),
                "orb_low": str(s.orb_low),
                "vwap": str(s.vwap),
                "rvol": str(s.rvol),
                "status": s.status,
            }
            for s in sigs
        ]
    }


@router.get("/reports/analytics", dependencies=[Depends(require_api_key)])
def get_trade_analytics_endpoint(request: Request, session_date: str | None = None):
  tenant_uid = get_tenant_user_id(request)
  with _SessionLocal() as db:
    return compute_trade_analytics(db, session_date=session_date, user_id=tenant_uid)


@router.get("/reports/journal", dependencies=[Depends(require_api_key)])
def get_trade_journal_endpoint(request: Request, session_date: str | None = None):
  tenant_uid = get_tenant_user_id(request)
  with _SessionLocal() as db:
    analytics = compute_trade_analytics(db, session_date=session_date, user_id=tenant_uid)
    return {
        "summary": {
            "total_trades": analytics["total_trades"],
            "win_rate_pct": analytics["win_rate_pct"],
            "profit_factor": analytics["profit_factor"],
            "payoff_ratio": analytics["payoff_ratio"],
            "avg_mfe_r": analytics["avg_mfe_r"],
            "avg_mae_r": analytics["avg_mae_r"],
            "capture_efficiency_pct": analytics["capture_efficiency_pct"],
        },
        "journal": analytics["trades"],
    }


@router.get("/reports/journal.csv", dependencies=[Depends(require_api_key)])
def get_trade_journal_csv_endpoint(session_date: date | None = None):
  sd_str = session_date.isoformat() if session_date else None
  with _SessionLocal() as db:
    csv_data = generate_trade_journal_csv(db, session_date=sd_str)
  fn = f"alphatrade_journal_{sd_str}.csv" if sd_str else "alphatrade_journal_all.csv"
  return Response(
      content=csv_data,
      media_type="text/csv",
      headers={"Content-Disposition": f'attachment; filename="{fn}"'},
  )


@router.get("/reports/daily", dependencies=[Depends(require_api_key)])
def get_daily_report_endpoint(request: Request, session_date: str | None = None):
  if not session_date:
    session_date = to_ist(datetime.now(timezone.utc)).strftime("%Y-%m-%d")
  tenant_uid = get_tenant_user_id(request)
  prof = _cfg.strategy.risk_profiles[_cfg.active_risk_profile]
  with _SessionLocal() as db:
    ledger = PortfolioLedger(db, prof.reference_capital, user_id=tenant_uid)
    rep = generate_daily_report(db, ledger, session_date)
    if is_live_mode_authorized() and tenant_uid is None:
      rep["execution_mode"] = "LIVE"
    return rep


@router.get("/backtests", dependencies=[Depends(require_api_key)])
def get_backtests():
  with _SessionLocal() as db:
    return {"backtest_runs": list_backtest_summaries(db)}


@router.post("/backtest/run", dependencies=[Depends(require_api_key)])
def trigger_backtest_run(symbols: str | None = None, dataset_id: str = "WEB_DASHBOARD_RUN"):
  if not _research_lock.acquire(blocking=False):
    raise HTTPException(status_code=409, detail="Another backtest or research job is already running.")
  try:
    from scripts.run_live_backtest import run_backtest_from_db
    if symbols:
      sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    else:
      with _SessionLocal() as db:
        sym_list = _resolve_default_equity_symbols(db)
    summary = run_backtest_from_db(symbols=sym_list, dataset_id=dataset_id, db_url=_cfg.database_url)
    if not summary:
      return {"status": "NO_DATA", "message": "No historical candle bars found in database.", "symbols": sym_list}
    return {
        "status": "SUCCESS",
        "run_id": summary.run_id,
        "symbols": sym_list,
        "total_trades": summary.total_trades,
        "win_rate_pct": str(summary.win_rate_pct),
        "profit_factor": str(summary.profit_factor) if summary.profit_factor is not None else None,
        "net_expectancy_inr": str(summary.net_expectancy_inr),
        "net_expectancy_r": str(summary.net_expectancy_r),
        "max_drawdown_pct": str(summary.max_drawdown_pct),
        "evidence_classification": summary.evidence_classification,
    }
  finally:
    _research_lock.release()


@router.get("/research/monte-carlo", dependencies=[Depends(require_api_key)])
def get_monte_carlo_endpoint(
    request: Request,
    source: str = "AUTO",
    iterations: int = Query(default=2000, ge=10, le=20000),
    ruin_drawdown_pct: Decimal = Query(default=Decimal("0.10"), gt=Decimal("0"), lt=Decimal("1")),
    seed: int = 42,
):
  tenant_uid = get_tenant_user_id(request)
  req_src = source.strip().upper()
  with _SessionLocal() as db:
    bt_trades = db.query(BacktestTradeRecord).all() if req_src in ("BACKTEST", "ALL", "AUTO") else []
    eff_src = req_src
    if req_src == "AUTO":
      eff_src = "LIVE" if not bt_trades else "ALL"
    pnls: list[Decimal] = []
    if eff_src in ("LIVE", "ALL"):
      positions = _fetch_closed_positions_with_legacy(db, tenant_uid)
      pnls.extend(to_decimal(p.realized_pnl_inr) for p in positions)
    if eff_src in ("BACKTEST", "ALL"):
      pnls.extend(to_decimal(t.net_pnl_inr) for t in bt_trades)

    prof = _cfg.strategy.risk_profiles[_cfg.active_risk_profile]
    res = run_monte_carlo_resampling(
        trade_pnls=pnls,
        starting_capital_inr=prof.reference_capital,
        iterations=iterations,
        ruin_drawdown_pct=Decimal(str(ruin_drawdown_pct)),
        seed=seed,
    )
    payload = res.to_dict()
    payload["source_used"] = eff_src
    return payload


@router.get("/research/augmented-study", dependencies=[Depends(require_api_key)])
def get_augmented_study_endpoint(
    symbols: str | None = None,
    bars_limit: int | None = Query(default=500, ge=10, le=5000),
):
  if not _research_lock.acquire(blocking=False):
    raise HTTPException(status_code=409, detail="Another backtest or research job is already running.")
  try:
    if symbols:
      target_syms = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    else:
      with _SessionLocal() as db:
        target_syms = _resolve_default_equity_symbols(db)
    res = run_augmented_factor_ablation_from_db(
        db_url=_cfg.database_url,
        symbols=target_syms,
        max_bars_per_symbol=bars_limit,
    )
    return res.to_dict()
  finally:
    _research_lock.release()


@router.get("/research/hyperparameter-optimization", dependencies=[Depends(require_api_key)])
def get_hyperparameter_optimization_endpoint(
    symbols: str | None = None,
    bars_limit: int | None = Query(default=300, ge=10, le=5000),
    coarse_evals: int = Query(default=20, ge=1, le=200),
    bayes_iters: int = Query(default=6, ge=0, le=50),
):
  if not _research_lock.acquire(blocking=False):
    raise HTTPException(status_code=409, detail="Another backtest or research job is already running.")
  try:
    if symbols:
      target_syms = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    else:
      with _SessionLocal() as db:
        target_syms = _resolve_default_equity_symbols(db)
    res = run_hyperparameter_optimization(
        db_url=_cfg.database_url,
        symbols=target_syms,
        bars_limit=bars_limit,
        max_coarse_evals=coarse_evals,
        bayesian_iterations=bayes_iters,
    )
    return res.to_dict()
  finally:
    _research_lock.release()


_etf_strategy_instance = None


def _get_etf_strategy():
  global _etf_strategy_instance
  if _etf_strategy_instance is None:
    from app.strategy.etf_dual_momentum import ETFDualMomentumStrategy
    _etf_strategy_instance = ETFDualMomentumStrategy()
  return _etf_strategy_instance


@router.get("/strategy/etf-momentum/status", dependencies=[Depends(require_api_key)])
def get_etf_momentum_status():
  """Returns real-time status, target weights, volatility, and trailing-stop levels for Phase 4.1 ETF Dual Momentum."""
  strat = _get_etf_strategy()
  base = strat.get_current_status()

  runner_enabled = False
  pending_action = None
  last_evaluated = None
  active_variant = "DM1_VOL10_TRAIL8"

  try:
    from app.api.deps import _daily_runner
    if _daily_runner:
      runner_enabled = bool(getattr(_daily_runner, "is_running", False))
      pending_action = getattr(_daily_runner, "pending_etf_action", None)
      last_evaluated = getattr(_daily_runner, "last_etf_evaluation_date", None)
      if getattr(_daily_runner, "etf_strategy", None):
        strat = _daily_runner.etf_strategy
        base = strat.get_current_status()
  except Exception as exc:
    logging.getLogger(__name__).debug("ETF strategy status unavailable: %s", exc)

  curr_holding = base.get("active_symbol")
  weights = base.get("target_weights", {})
  curr_weight = weights.get(curr_holding, "0.00") if curr_holding else "0.00"
  target_weight_pct = str(round(Decimal(curr_weight) * Decimal("100"), 2))
  trailing_stop = base.get("trailing_stop_level")

  return {
      **base,
      "runner_enabled": runner_enabled,
      "active_variant": active_variant,
      "current_holding": curr_holding,
      "target_weight_pct": target_weight_pct,
      "trailing_stop_price": trailing_stop,
      "pending_next_open_action": pending_action,
      "last_evaluated_date": last_evaluated,
  }
