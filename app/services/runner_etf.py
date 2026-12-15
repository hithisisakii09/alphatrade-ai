"""ETF Dual Momentum scheduling, daily close loading, and next-open execution."""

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
)
from app.core.execution_guard import assert_safe_execution_mode, is_live_mode_authorized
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
from app.portfolio.ledger import PortfolioLedger
from app.strategy.etf_dual_momentum import ETFS

logger = logging.getLogger(__name__)


def is_first_trading_day_of_month(runner, ts: datetime) -> bool:
  """Returns True if ts is the first trading session of the calendar month."""
  dt = to_ist(ts)
  if not runner.calendar.is_trading_day(ts):
    return False
  for day in range(1, dt.day):
    prior_ts = dt.replace(day=day, hour=10, minute=0, second=0, microsecond=0)
    if runner.calendar.is_trading_day(prior_ts):
      return False
  return True


def load_etf_daily_closes(runner, up_to_date: str | None = None) -> dict[str, list[Decimal]]:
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


def run_etf_trailing_stop_check(
    runner,
    now_utc: datetime | None = None,
    session_date: str | None = None,
    etf_closes: dict[str, Decimal] | None = None,
) -> dict[str, Any]:
  """Daily 15:25 IST risk check: check open ETF position against 8% trailing stop."""
  assert_safe_execution_mode()
  ts = now_utc or datetime.now(timezone.utc)
  dt_ist = to_ist(ts)
  s_date = session_date or dt_ist.strftime("%Y-%m-%d")
  runner.last_etf_evaluation_date = s_date

  if not runner.calendar.is_trading_day(ts):
    return {"status": "NON_TRADING_DAY", "session_date": s_date}

  with runner.SessionLocal() as db:
    ledger = PortfolioLedger(db, runner.risk_profile.reference_capital)
    open_positions = {p.symbol: p for p in ledger.get_open_positions() if p.symbol in ETFS}

  symbol = runner.etf_strategy.current_symbol
  if not symbol and open_positions:
    symbol = next(iter(open_positions.keys()))
    runner.etf_strategy.current_symbol = symbol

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
    cached = runner.candle_cache.get_bars(symbol)
    if cached:
      current_close = cached[-1].close
    else:
      history = runner.load_etf_daily_closes(up_to_date=s_date)
      if history.get(symbol):
        current_close = history[symbol][-1]

  if current_close is None:
    logger.warning("No close price available for ETF %s on %s", symbol, s_date)
    return {
        "status": "MISSING_PRICE",
        "symbol": symbol,
        "session_date": s_date,
    }

  if runner.etf_strategy.peak_price <= Decimal("0.00"):
    pos = open_positions.get(symbol)
    init_price = to_decimal(pos.entry_price) if pos else current_close
    runner.etf_strategy.peak_price = init_price
    runner.etf_strategy.active_stop_level = init_price * (Decimal("1.00") - runner.etf_strategy.trailing_stop_pct)

  stop_breached = runner.etf_strategy.check_trailing_stop(current_close)
  if stop_breached:
    runner.pending_etf_action = {
        "action": "EXIT",
        "symbol": symbol,
        "reason": "TRAILING_STOP_8PCT_BREACH",
        "stop_price": str(round(runner.etf_strategy.active_stop_level, 2)),
        "breach_close": str(round(current_close, 2)),
        "queued_at": ts.isoformat(),
        "session_date": s_date,
    }
    runner.notification_service.send_alert(
        title="ETF Dual Momentum Trailing Stop Breached",
        message=(
            f"8% trailing stop breached for {symbol} at close ₹{current_close:.2f} "
            f"(stop was ₹{runner.etf_strategy.active_stop_level:.2f}). Queued NEXT-OPEN exit."
        ),
        severity="WARNING",
        details=runner.pending_etf_action,
    )
    return {
        "status": "TRAILING_STOP_BREACHED",
        "symbol": symbol,
        "stop_price": str(runner.etf_strategy.active_stop_level),
        "breach_close": str(current_close),
        "pending_action": runner.pending_etf_action,
    }

  return {
      "status": "STOP_ACTIVE_IN_TACT",
      "symbol": symbol,
      "peak_price": str(runner.etf_strategy.peak_price),
      "stop_price": str(runner.etf_strategy.active_stop_level),
      "current_close": str(current_close),
      "trailing_stop_breached": False,
  }


def run_etf_monthly_rebalance(
    runner,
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

  if not force and not runner.is_first_trading_day_of_month(ts):
    return {"status": "NOT_FIRST_TRADING_DAY_OF_MONTH", "session_date": s_date}

  runner.last_etf_evaluation_date = s_date

  with runner.SessionLocal() as db:
    ledger = PortfolioLedger(db, runner.risk_profile.reference_capital)
    open_etfs = {p.symbol: p for p in ledger.get_open_positions() if p.symbol in ETFS}

  curr_sym = next(iter(open_etfs.keys())) if open_etfs else None

  history = custom_history or runner.load_etf_daily_closes(up_to_date=s_date)
  signal = runner.etf_strategy.evaluate_rebalance_signal(history, signal_date=s_date)
  new_sym = signal.selected_symbol

  if curr_sym != new_sym:
    if curr_sym and new_sym:
      runner.pending_etf_action = {
          "action": "REBALANCE_SWITCH",
          "exit_symbol": curr_sym,
          "buy_symbol": new_sym,
          "target_weight": str(signal.target_weight),
          "reason": f"MONTHLY_REBALANCE_{new_sym}",
          "session_date": s_date,
      }
    elif curr_sym and not new_sym:
      runner.pending_etf_action = {
          "action": "EXIT",
          "symbol": curr_sym,
          "reason": "MONTHLY_REBALANCE_TO_CASH",
          "session_date": s_date,
      }
    elif not curr_sym and new_sym:
      runner.pending_etf_action = {
          "action": "BUY",
          "symbol": new_sym,
          "target_weight": str(signal.target_weight),
          "reason": f"MONTHLY_REBALANCE_BUY_{new_sym}",
          "session_date": s_date,
      }
  elif new_sym:
    runner.pending_etf_action = {
        "action": "REBALANCE_WEIGHT",
        "symbol": new_sym,
        "target_weight": str(signal.target_weight),
        "reason": "MONTHLY_REBALANCE_WEIGHT_UPDATE",
        "session_date": s_date,
    }
  else:
    runner.pending_etf_action = None

  runner.notification_service.send_alert(
      title="ETF Dual Momentum Monthly Rebalance Evaluated",
      message=f"Rebalance signal for {s_date}: Selected {new_sym or 'CASH'} with target weight {signal.target_weight * 100:.1f}%.",
      severity="INFO",
      details={"signal": signal.__dict__, "pending_action": runner.pending_etf_action},
  )

  if execute_now or dt_ist.time() >= time(9, 15):
    exec_res = runner.execute_pending_etf_action(now_utc=ts, open_prices=open_prices)
    return {
        "status": "REBALANCED_AND_EXECUTED",
        "signal": signal,
        "execution": exec_res,
        "session_date": s_date,
    }

  return {
      "status": "REBALANCE_SIGNAL_QUEUED",
      "signal": signal,
      "pending_action": runner.pending_etf_action,
      "session_date": s_date,
  }


def execute_pending_etf_action_locked(
    runner,
    now_utc: datetime | None = None,
    open_prices: dict[str, Decimal] | None = None,
) -> dict[str, Any]:

  if not runner.pending_etf_action:
    return {"status": "NO_PENDING_ACTION"}

  if runner.risk_engine.kill_switch_active:
    logger.warning("ETF execution blocked by kill switch: %s", runner.risk_engine.kill_switch_reason)
    return {
        "status": "BLOCKED_BY_KILL_SWITCH",
        "reason": runner.risk_engine.kill_switch_reason,
    }

  ts = now_utc or datetime.now(timezone.utc)
  dt_ist = to_ist(ts)
  s_date = runner.pending_etf_action.get("session_date") or dt_ist.strftime("%Y-%m-%d")
  action_type = runner.pending_etf_action.get("action")
  executed_fills = []

  with runner.SessionLocal() as db:
    ledger = PortfolioLedger(db, runner.risk_profile.reference_capital)
    broker = PaperBroker(
        db, ledger, runner.cost_engine, runner.risk_engine, notification_service=runner.notification_service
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
          runner.live_gateway
          if (is_live_mode_authorized() and runner._is_live_gateway_connected())
          else runner.etf_paper_gateway
      )
      gw_resp = etf_gw.place_order(gw_req)
      if etf_gw is runner.live_gateway and gw_resp.status not in ("ACCEPTED", "FILLED"):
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
      runner.notification_service.send_alert(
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
        h = runner.load_etf_daily_closes(up_to_date=s_date)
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
          runner.live_gateway
          if (is_live_mode_authorized() and runner._is_live_gateway_connected())
          else runner.etf_paper_gateway
      )
      gw_resp = etf_gw.place_order(gw_req)
      if etf_gw is runner.live_gateway and gw_resp.status not in ("ACCEPTED", "FILLED"):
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
      runner.etf_strategy.current_symbol = sym
      runner.etf_strategy.peak_price = fill_p
      runner.etf_strategy.active_stop_level = fill_p * (Decimal("1.00") - runner.etf_strategy.trailing_stop_pct)
      runner.etf_strategy.current_weight = weight
      runner.etf_strategy.cash_weight = Decimal("1.00") - weight
      fill_res = {
          "order_id": order.order_id,
          "broker_order_id": gw_resp.broker_order_id,
          "symbol": sym,
          "side": "BUY",
          "quantity": qty,
          "fill_price": str(fill_p),
          "reason": reason_str,
      }
      runner.notification_service.send_alert(
          title="ETF Dual Momentum Position Opened",
          message=f"Filled NEXT-OPEN buy for {sym}: {qty} shares @ ₹{fill_res['fill_price']} (weight: {weight * 100:.1f}%)",
          severity="INFO",
          details=fill_res,
      )
      return fill_res

    if action_type == "EXIT":
      res = _execute_exit(runner.pending_etf_action["symbol"], runner.pending_etf_action.get("reason", "ETF_EXIT"))
      if res:
        executed_fills.append(res)
      runner.etf_strategy.current_symbol = None
      runner.etf_strategy.current_weight = Decimal("0.00")
      runner.etf_strategy.cash_weight = Decimal("1.00")
      runner.etf_strategy.active_stop_level = Decimal("0.00")

    elif action_type == "BUY":
      tgt_weight = to_decimal(runner.pending_etf_action["target_weight"])
      res = _execute_buy(runner.pending_etf_action["symbol"], tgt_weight, runner.pending_etf_action.get("reason", "ETF_BUY"))
      if res:
        executed_fills.append(res)

    elif action_type == "REBALANCE_SWITCH":
      exit_res = _execute_exit(runner.pending_etf_action["exit_symbol"], runner.pending_etf_action.get("reason", "ETF_SWITCH_EXIT"))
      if exit_res:
        executed_fills.append(exit_res)
      tgt_weight = to_decimal(runner.pending_etf_action["target_weight"])
      buy_res = _execute_buy(runner.pending_etf_action["buy_symbol"], tgt_weight, runner.pending_etf_action.get("reason", "ETF_SWITCH_BUY"))
      if buy_res:
        executed_fills.append(buy_res)

    elif action_type == "REBALANCE_WEIGHT":
      tgt_weight = to_decimal(runner.pending_etf_action["target_weight"])
      rebal_sym = runner.pending_etf_action.get("symbol") or runner.etf_strategy.current_symbol
      if rebal_sym:
        open_etf = next((p for p in ledger.get_open_positions() if p.symbol == rebal_sym), None)
        cur_qty = open_etf.quantity if open_etf else 0
        px = open_prices.get(rebal_sym) if open_prices else None
        if px is None:
          px = runner.candle_cache.get_latest_price(rebal_sym) or (
              to_decimal(open_etf.entry_price) if open_etf else Decimal("200.00")
          )
        total_eq = ledger.get_cash_balance() + (Decimal(cur_qty) * px)
        target_qty = int((total_eq * tgt_weight * Decimal("0.99")) // px) if px > Decimal("0") else cur_qty
        delta_qty = target_qty - cur_qty
        etf_gw = (
            runner.live_gateway
            if (is_live_mode_authorized() and runner._is_live_gateway_connected())
            else runner.etf_paper_gateway
        )
        if delta_qty > 0:
          buy_idem = f"ETF_REBAL_BUY_{rebal_sym}_{dt_ist.strftime('%H%M%S')}"
          gw_resp = etf_gw.place_order(BrokerOrderRequest(
              symbol=rebal_sym, side="BUY", quantity=delta_qty, price=px,
              order_type="MARKET", product_type="CNC", idempotency_key=buy_idem,
          ))
          if etf_gw is not runner.live_gateway or gw_resp.status in ("ACCEPTED", "FILLED"):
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
            if etf_gw is not runner.live_gateway or gw_resp.status in ("ACCEPTED", "FILLED"):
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
      runner.etf_strategy.current_weight = tgt_weight
      runner.etf_strategy.cash_weight = Decimal("1.00") - tgt_weight

    runner.pending_etf_action = None

  return {
      "status": "EXECUTED",
      "action": action_type,
      "fills": executed_fills,
      "session_date": s_date,
  }
