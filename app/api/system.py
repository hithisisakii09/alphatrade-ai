"""System domain router: Runner controls, surveillance drift, compliance audit, recovery, preflight, and dashboard HTML."""

from datetime import datetime, timezone
from decimal import Decimal
import os
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from app.core.clock import to_ist
from app.core.database import BacktestTradeRecord
from app.api.deps import (
    _worm_logger,
    _dispatch_journal,
    _cfg,
    _daily_runner,
    _drop_copy_feed,
    _preflight_engine,
    _recovery_mgr,
    _SessionLocal,
    _sor,
    require_api_key,
    require_owner,
    set_runtime_execution_mode,
    to_decimal,
    PortfolioLedger,
    PositionRecord,
)
from app.surveillance.drift import BaselineDistribution, StatisticalDriftEngine

router = APIRouter(tags=["System & Ops"])


class ExecutionModeRequest(BaseModel):
  mode: str
  confirmation: str | None = None


@router.post("/system/execution-mode", dependencies=[Depends(require_owner)])
def switch_execution_mode(payload: ExecutionModeRequest, request: Request):
  """Switches runtime execution mode between PAPER and LIVE_CASH (OWNER/operator only)."""
  target_mode = (payload.mode or "").strip().upper()
  if target_mode == "LIVE_CASH":
    if (payload.confirmation or "").strip() != "LIVE CASH":
      raise HTTPException(
          status_code=403,
          detail="Fail-closed: Exact confirmation string 'LIVE CASH' is required to switch to LIVE CASH.",
      )
  return set_runtime_execution_mode(target_mode)


@router.get("/system/execution-mode", dependencies=[Depends(require_api_key)])
def get_execution_mode():
  """Returns current execution mode and gateway routing configuration."""
  mode = os.environ.get("ALPHATRADE_EXECUTION_MODE", _cfg.execution_mode)
  fno_paper_only = os.environ.get("ALPHATRADE_FNO_PAPER_ONLY", "true").lower() in ("true", "1", "yes")
  default_gw = getattr(_sor, "default_gateway", "PAPER_INTERNAL")
  return {
      "execution_mode": mode,
      "fno_paper_only": fno_paper_only,
      "data_provider_name": _cfg.data_provider,
      "default_gateway": default_gw,
      "timestamp_utc": datetime.now(timezone.utc).isoformat(),
  }


@router.get("/system/burnin/status", dependencies=[Depends(require_api_key)])
def get_burnin_status():
  """Authoritative full-table EOD and ledger checks; never dispatches an order."""
  prof = _cfg.strategy.risk_profiles[_cfg.active_risk_profile]
  mode = os.environ.get("ALPHATRADE_EXECUTION_MODE", _cfg.execution_mode)
  fno_paper_only = os.environ.get("ALPHATRADE_FNO_PAPER_ONLY", "true").lower() in ("true", "1", "yes")
  with _SessionLocal() as db:
    ledger = PortfolioLedger(db, prof.reference_capital)
    reconciled, message = ledger.reconcile()
    count = len(db.query(PositionRecord).filter(PositionRecord.status == "OPEN").all())
  return {"execution_mode": mode, "fno_paper_only": fno_paper_only, "ledger_reconciled": reconciled,
          "ledger_message": message, "open_positions_count": count,
          "journal": _dispatch_journal.diagnostics(),
          "kill_switch_active": _daily_runner.risk_engine.kill_switch_active}


@router.post("/system/kill-switch/reset", dependencies=[Depends(require_owner)])
def reset_kill_switch():
  """Resets the risk engine kill switch after operational verification."""
  _daily_runner.risk_engine.reset_kill_switch()
  if hasattr(_daily_runner, "watchdog") and _daily_runner.watchdog:
    _daily_runner.watchdog.is_stalled = False
    _daily_runner.watchdog.last_tick_time_utc = datetime.now(timezone.utc)
  _worm_logger.append_entry(
      event_type="KILL_SWITCH_RESET",
      cl_ord_id=f"KSR_{int(datetime.now(timezone.utc).timestamp())}",
      symbol="SYSTEM",
      side="RESET",
      quantity=0,
      price="0.00",
      broker_order_id="OPERATIONAL_RESET",
  )
  return {
      "status": "RESET",
      "kill_switch_active": _daily_runner.risk_engine.kill_switch_active,
  }


@router.post("/runner/start", dependencies=[Depends(require_owner)])
def start_runner():
  _daily_runner.start()
  return {"status": "STARTED", "is_running": _daily_runner.is_running}


@router.post("/runner/stop", dependencies=[Depends(require_owner)])
def stop_runner():
  _daily_runner.stop()
  return {"status": "STOPPED", "is_running": _daily_runner.is_running}


@router.post("/runner/poller/enable", dependencies=[Depends(require_owner)])
def enable_runner_poller():
  _daily_runner.enable_intraday_tick_job()
  return {
      "status": "POLLER_ENABLED",
      "jobs_count": len(_daily_runner.get_jobs_summary()),
      "is_running": _daily_runner.is_running,
  }


@router.post("/runner/poller/disable", dependencies=[Depends(require_owner)])
def disable_runner_poller():
  _daily_runner.disable_intraday_tick_job()
  return {
      "status": "POLLER_DISABLED",
      "jobs_count": len(_daily_runner.get_jobs_summary()),
      "is_running": _daily_runner.is_running,
  }


@router.post("/runner/tick", dependencies=[Depends(require_owner)])
def trigger_runner_tick(symbols: str | None = None):
  sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()] if symbols else None
  summary = _daily_runner.job_intraday_tick(symbols=sym_list)
  return {"status": "SUCCESS", "summary": summary}


@router.get("/runner/status", dependencies=[Depends(require_api_key)])
def get_runner_status():
  has_poller = any(j["id"] == "nse_intraday_tick" for j in _daily_runner.get_jobs_summary())
  active_tier = (
      _daily_runner.capital_router.get_active_tier()
      if hasattr(_daily_runner, "capital_router") and _daily_runner.capital_router is not None
      else None
  )
  return {
      "is_running": _daily_runner.is_running,
      "poller_enabled": has_poller,
      "scheduler_timezone": "Asia/Kolkata",
      "capital_tier": active_tier.to_dict() if active_tier is not None else None,
      "jobs_count": len(_daily_runner.get_jobs_summary()),
      "jobs": _daily_runner.get_jobs_summary(),
      "telemetry": _daily_runner.get_telemetry_summary(),
      "watchdog": _daily_runner.watchdog.check_health(),
  }


@router.get("/surveillance/drift", dependencies=[Depends(require_api_key)])
def get_strategy_drift_endpoint(
    request: Request,
    lookback_trades: int = 100,
    baseline_profile: str = "M21",
    source: str = "ALL",
):
  baseline = (
      BaselineDistribution.calibrated_m21_baseline()
      if baseline_profile.upper() == "M21"
      else BaselineDistribution.default_m20_baseline()
  )
  engine = StatisticalDriftEngine(baseline=baseline)
  src = source.strip().upper()
  if src not in ("LIVE", "BACKTEST", "ALL"):
    src = "ALL"

  r_multiples: list[Decimal] = []
  source_used = src
  with _SessionLocal() as session:
    bt_recs = []
    if src in ("BACKTEST", "ALL"):
      bt_recs = (
          session.query(BacktestTradeRecord)
          .order_by(BacktestTradeRecord.id.desc())
          .limit(lookback_trades)
          .all()
      )
    live_recs = []
    if src in ("LIVE", "ALL"):
      from app.api.deps import get_tenant_user_id, PositionRecord
      tenant_uid = get_tenant_user_id(request)
      pq = session.query(PositionRecord).filter(PositionRecord.status == "CLOSED")
      if tenant_uid is not None:
        live_recs = list(pq.filter(PositionRecord.user_id == tenant_uid).all())
        legacy = list(
            session.query(PositionRecord)
            .filter(PositionRecord.status == "CLOSED")
            .filter(("user_id", None))
            .all()
        )
        seen = {p.position_id for p in live_recs if getattr(p, "position_id", None)}
        for lp in legacy:
          if getattr(lp, "position_id", None) not in seen:
            live_recs.append(lp)
      else:
        live_recs = list(pq.all())

    if bt_recs and src in ("BACKTEST", "ALL"):
      r_multiples.extend(to_decimal(str(r.r_multiple_net)) for r in reversed(bt_recs))
    if live_recs and (src == "LIVE" or (src == "ALL")):
      for p in sorted(live_recs, key=lambda x: x.id)[-lookback_trades:]:
        qty = Decimal(max(1, int(p.quantity or 1)))
        entry_p = to_decimal(str(p.entry_price or "0"))
        init_sl = to_decimal(str(p.initial_stop_price or "0"))
        one_r = max(Decimal("1.00"), abs(entry_p - init_sl) * qty)
        r_multiples.append(round(to_decimal(str(p.realized_pnl_inr or "0")) / one_r, 4))
      if src == "ALL" and not bt_recs:
        source_used = "LIVE"

  report = engine.analyze_trades(r_multiples[-lookback_trades:])
  payload = report.to_dict()
  payload["source_used"] = source_used
  payload["low_sample"] = len(r_multiples[-lookback_trades:]) < 10
  return payload


@router.get("/compliance/audit-trail", dependencies=[Depends(require_owner)])
def get_compliance_audit_trail(limit: int = Query(default=20, ge=1, le=1000)):
  stats = _worm_logger.get_stats()
  stats["recent_entries"] = _worm_logger.get_recent_entries(limit=limit)
  return stats


@router.get("/compliance/drop-copy/status", dependencies=[Depends(require_owner)])
def get_compliance_drop_copy_status(limit: int = Query(default=20, ge=1, le=1000)):
  stats = _drop_copy_feed.get_stats()
  stats["recent_messages"] = _drop_copy_feed.get_recent_messages(limit=limit)
  return stats


@router.get("/system/recovery/status", dependencies=[Depends(require_api_key)])
def get_recovery_status():
  return _recovery_mgr.get_telemetry()


@router.post("/system/recovery/checkpoint", dependencies=[Depends(require_api_key)])
def trigger_hot_checkpoint():
  ist_today = to_ist(datetime.now(timezone.utc)).date().isoformat()
  with _SessionLocal() as session:
    prof = _cfg.strategy.risk_profiles[_cfg.active_risk_profile]
    ledger = PortfolioLedger(session, prof.reference_capital)
    open_pos = session.query(PositionRecord).filter(PositionRecord.status == "OPEN").all()
    snapshot = _recovery_mgr.create_snapshot(
        session_date=ist_today,
        open_positions=[
            {
                "position_id": p.position_id,
                "symbol": p.symbol,
                "quantity": p.quantity,
                "entry_price": str(p.entry_price),
                "current_stop_price": str(p.current_stop_price),
                "highest_price_since_entry": str(p.highest_price_since_entry),
                "trailing_activated": p.trailing_activated,
            }
            for p in open_pos
        ],
        ledger_state={
            "cash_balance_inr": str(ledger.get_cash_balance()),
            "deployed_exposure_inr": str(ledger.get_deployed_exposure()),
            "realized_pnl_inr": str(ledger.get_daily_realized_pnl(ist_today)),
        },
    )
  return {
      "status": "SNAPSHOT_CREATED",
      "snapshot_id": snapshot.snapshot_id,
      "sha256": snapshot.sha256_checksum[:16] + "...",
      "positions_captured": len(snapshot.open_positions),
  }


@router.get("/system/preflight/status", dependencies=[Depends(require_api_key)])
def get_preflight_status():
  return _preflight_engine.get_status()


@router.post("/system/preflight/run", dependencies=[Depends(require_api_key)])
def trigger_preflight_audit():
  report = _preflight_engine.execute_full_audit()
  return report.to_dict()


@router.get("/", response_class=HTMLResponse)
@router.get("/dashboard", response_class=HTMLResponse)
@router.get("/dashboard/", response_class=HTMLResponse)
def get_dashboard_html():
  base = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
  for rel in ("frontend/index.html", "dashboard/index.html"):
    dash_path = os.path.join(base, rel)
    if os.path.exists(dash_path):
      with open(dash_path, "r", encoding="utf-8") as f:
        html = f.read()
      return HTMLResponse(content=html)
  return "<h1>AlphaTrade AI v2.0 Read-Only Dashboard</h1>"
