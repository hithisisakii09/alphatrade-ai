"""Standalone read-only PAPER scanner and CSV trade logger for STOCK_OPT_BO_V1.

Hard safety rules:
- Strictly enforces PAPER mode via assert_paper_mode().
- Read-only market data access only; never dispatches or mutates any broker order.
- Pure Decimal arithmetic for prices, fees, slippage, R-multiples, and P&L.
- Zero synthetic option quotes or bars; fails closed with explicit reject reasons.
"""
from __future__ import annotations

import argparse
from collections import Counter
import csv
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_DOWN
import json
import logging
import os
from pathlib import Path
import sys
import time as timemod
from typing import Any

# Ensure repo root is importable when executed as a standalone script
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
  sys.path.insert(0, str(_REPO_ROOT))

import httpx

from app.core.clock import IST, NSECalendar, to_ist
from app.core.config import load_app_config
from app.core.execution_guard import assert_paper_mode
from app.core.money import round_paise, round_price, to_decimal
from app.data.option_chain import SCRIP_MASTER_URL
from app.data.providers import ANGEL_SYMBOL_TOKENS, AngelSmartAPIDataProvider
from app.execution.costs import NSECostEngine
from app.execution.paper_options_gateway import NIFTY_SPOT_TOKEN, PaperOptionsQuoteGateway

logger = logging.getLogger("stock_opt_bo_v1")

SIGNAL_COLUMNS = [
    "timestamp_ist",
    "symbol",
    "direction",
    "spot_price",
    "nifty_regime",
    "trigger_type",
    "rvol",
    "option_symbol",
    "expiry",
    "dte",
    "strike",
    "lot_size",
    "bid",
    "ask",
    "spread_pct",
    "oi_lots",
    "vol_lots",
    "est_rt_fee",
    "fee_to_notional_pct",
    "delta_source",
    "status",
    "reject_reason",
]

TRADE_COLUMNS = [
    "trade_id",
    "symbol",
    "option_symbol",
    "direction",
    "lot_size",
    "lots",
    "entry_ts_ist",
    "entry_ask",
    "entry_fill",
    "entry_fees",
    "exit_ts_ist",
    "exit_bid",
    "exit_fill",
    "exit_fees",
    "exit_reason",
    "peak_bid",
    "gross_pnl",
    "net_pnl",
    "r_multiple",
    "spread_cost_est",
]


@dataclass(frozen=True)
class OptStkContract:
  symbol: str
  token: str
  name: str
  strike: Decimal
  option_type: str  # "CE" or "PE"
  expiry: str       # e.g. "28JAN2027"
  lot_size: int
  tick_size: Decimal = Decimal("0.05")
  exchange: str = "NFO"


@dataclass(frozen=True)
class OptionQuote:
  bid: Decimal
  ask: Decimal
  ltp: Decimal
  oi_lots: int
  vol_lots: int
  delta: Decimal | None = None
  delta_source: str = "STRIKE_FALLBACK_OTM"


@dataclass
class OpenPaperPosition:
  trade_id: str
  symbol: str
  option_symbol: str
  token: str
  direction: str  # "LONG" or "SHORT"
  expiry: str
  lot_size: int
  lots: int
  remaining_lots: int
  entry_ts_ist: datetime
  entry_ask: Decimal
  entry_fill: Decimal
  entry_fees: Decimal
  entry_underlying_level: Decimal
  risk_inr: Decimal
  spread_cost_est: Decimal
  peak_bid: Decimal
  tp_partial_taken: bool = False
  trailing_active: bool = False
  partial_gross_pnl: Decimal = Decimal("0.00")
  partial_fees: Decimal = Decimal("0.00")


def load_config(config_path: str | Path = "config/research/stock_opt_bo_v1.json") -> dict[str, Any]:
  with open(config_path, "r", encoding="utf-8") as f:
    return json.load(f)


def trading_days_between(start_d: date, end_d: date) -> int:
  """Counts NSE trading days strictly after start_d up to and including end_d."""
  if end_d <= start_d:
    return 0
  cal = NSECalendar()
  count = 0
  cur = start_d + timedelta(days=1)
  while cur <= end_d:
    if cal.is_trading_day(cur):
      count += 1
    cur += timedelta(days=1)
  return count


def parse_expiry_date(expiry_str: str) -> date:
  return datetime.strptime(expiry_str.strip().upper(), "%d%b%Y").date()


def build_cost_engine() -> NSECostEngine:
  cfg = load_app_config(execution_mode="PAPER")
  cost_prof = next(iter(cfg.costs.values())) if isinstance(cfg.costs, dict) else cfg.costs
  return NSECostEngine(cost_prof)


def load_earnings_blackout(cfg: dict[str, Any]) -> dict[str, list[date]]:
  path = Path(cfg.get("earnings_blackout_file", "config/research/earnings_blackout.json"))
  if not path.exists():
    return {}
  try:
    raw = json.loads(path.read_text(encoding="utf-8"))
    out: dict[str, list[date]] = {}
    if isinstance(raw, dict):
      for sym, dates in raw.items():
        if isinstance(dates, list):
          out[sym.upper()] = [date.fromisoformat(str(d)) for d in dates]
    return out
  except Exception as exc:
    logger.warning("Failed reading earnings blackout file: %s", exc)
    return {}


def is_in_earnings_blackout(
    symbol: str,
    today_ist: date,
    blackout_map: dict[str, list[date]],
    buffer_days: int,
) -> bool:
  for edate in blackout_map.get(symbol.upper(), []):
    if abs((edate - today_ist).days) <= buffer_days:
      return True
  return False


def ensure_csv_with_header(csv_path: Path, columns: list[str]) -> None:
  csv_path.parent.mkdir(parents=True, exist_ok=True)
  if not csv_path.exists() or csv_path.stat().st_size == 0:
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
      csv.writer(f).writerow(columns)


def append_csv_row(csv_path: Path, columns: list[str], row: dict[str, Any]) -> None:
  ensure_csv_with_header(csv_path, columns)
  with open(csv_path, "a", newline="", encoding="utf-8") as f:
    w = csv.DictWriter(f, fieldnames=columns)
    w.writerow({c: row.get(c, "") for c in columns})


def select_contract(
    contracts: list[OptStkContract],
    spot_price: Decimal,
    option_type: str,
    today_ist: date,
    min_dte_trading_days: int,
) -> tuple[OptStkContract | None, int, str]:
  """Selects valid NFO stock option meeting DTE >= min_dte, auto-rolling to next expiry if needed."""
  matching = [c for c in contracts if c.option_type.upper() == option_type.upper()]
  if not matching:
    return None, 0, "NO_MATCHING_CONTRACTS"

  by_expiry: dict[date, list[OptStkContract]] = {}
  for c in matching:
    try:
      exp_d = parse_expiry_date(c.expiry)
    except ValueError:
      continue
    by_expiry.setdefault(exp_d, []).append(c)

  eligible_expiries = sorted(
      exp_d for exp_d in by_expiry
      if trading_days_between(today_ist, exp_d) >= min_dte_trading_days
  )
  if not eligible_expiries:
    return None, 0, "NO_EXPIRY_MEETING_MIN_DTE"

  chosen_exp = eligible_expiries[0]
  dte = trading_days_between(today_ist, chosen_exp)
  chain = sorted(by_expiry[chosen_exp], key=lambda c: c.strike)

  # Fallback strike selection: 1-2 strikes OTM (tagged explicitly)
  if option_type.upper() == "CE":
    otm = [c for c in chain if c.strike > spot_price]
    if not otm:
      return None, dte, "NO_OTM_STRIKE"
    chosen = otm[1] if len(otm) >= 2 else otm[0]
  else:
    otm = [c for c in chain if c.strike < spot_price]
    if not otm:
      return None, dte, "NO_OTM_STRIKE"
    chosen = otm[-2] if len(otm) >= 2 else otm[-1]
  return chosen, dte, "OK"


def evaluate_signal_and_gates(
    *,
    cfg: dict[str, Any],
    cost_engine: NSECostEngine,
    now_ist: datetime,
    symbol: str,
    direction: str,
    spot_price: Decimal,
    nifty_regime: str,
    trigger_type: str,
    rvol: Decimal | None,
    contract: OptStkContract | None,
    dte: int,
    quote: OptionQuote | None,
    daily_pnl: Decimal = Decimal("0.00"),
    consecutive_losses: int = 0,
    entries_today: int = 0,
    symbols_entered_today: set[str] | None = None,
    blackout_map: dict[str, list[date]] | None = None,
) -> tuple[dict[str, Any], OpenPaperPosition | None]:
  """Evaluates all risk, liquidity, spread, DTE, and fee gates in pure Decimal."""
  sim_cap = to_decimal(cfg["simulated_capital"])
  max_risk_inr = round_paise(sim_cap * to_decimal(cfg["max_risk_per_trade_pct"]))
  max_daily_loss_inr = round_paise(sim_cap * to_decimal(cfg["max_daily_loss_pct"]))
  max_spread = to_decimal(cfg["max_spread_pct"])
  min_oi = int(cfg["min_oi_lots"])
  min_vol = int(cfg["min_volume_lots"])
  max_fee_pct = to_decimal(cfg["max_fee_to_notional_pct"])
  rvol_min = to_decimal(cfg["rvol_min"])
  entry_slip = to_decimal(cfg["entry_slippage_pct"])
  sl_pct = to_decimal(cfg["stop_loss_pct"])
  min_dte = int(cfg["min_dte_trading_days"])
  max_entries = int(cfg["max_new_entries_per_day"])
  max_consec = int(cfg.get("max_consecutive_losses", 2))
  buffer_days = int(cfg.get("excluded_earnings_buffer_days", 3))
  ew_start, ew_end = cfg["entry_window_ist"]
  cur_hhmm = now_ist.strftime("%H:%M")

  sig: dict[str, Any] = {
      "timestamp_ist": now_ist.isoformat(),
      "symbol": symbol,
      "direction": direction,
      "spot_price": f"{spot_price:.2f}",
      "nifty_regime": nifty_regime,
      "trigger_type": trigger_type,
      "rvol": f"{rvol:.2f}" if rvol is not None else "",
      "option_symbol": contract.symbol if contract else "",
      "expiry": contract.expiry if contract else "",
      "dte": str(dte) if contract else "",
      "strike": f"{contract.strike:.2f}" if contract else "",
      "lot_size": str(contract.lot_size) if contract else "",
      "bid": f"{quote.bid:.2f}" if quote else "",
      "ask": f"{quote.ask:.2f}" if quote else "",
      "spread_pct": "",
      "oi_lots": str(quote.oi_lots) if quote else "",
      "vol_lots": str(quote.vol_lots) if quote else "",
      "est_rt_fee": "",
      "fee_to_notional_pct": "",
      "delta_source": quote.delta_source if quote else "",
      "status": "REJECTED",
      "reject_reason": "",
  }

  def _reject(reason: str) -> tuple[dict[str, Any], None]:
    sig["status"] = "REJECTED"
    sig["reject_reason"] = reason
    return sig, None

  # Day / window / risk-halt gates
  if cur_hhmm < ew_start or cur_hhmm > ew_end:
    return _reject("OUTSIDE_ENTRY_WINDOW")
  if daily_pnl <= -max_daily_loss_inr:
    return _reject("DAILY_LOSS_LIMIT_HIT")
  if consecutive_losses >= max_consec:
    return _reject("CONSECUTIVE_LOSS_HALT")
  if entries_today >= max_entries:
    return _reject("MAX_DAILY_ENTRIES_REACHED")
  if symbols_entered_today and symbol.upper() in symbols_entered_today:
    return _reject("MAX_PER_SYMBOL_REACHED")
  if blackout_map and is_in_earnings_blackout(symbol, now_ist.date(), blackout_map, buffer_days):
    return _reject("EARNINGS_BLACKOUT")

  # NIFTY regime alignment gate
  if direction == "LONG" and nifty_regime == "BEAR":
    return _reject("REGIME_MISALIGNED")
  if direction == "SHORT" and nifty_regime == "BULL":
    return _reject("REGIME_MISALIGNED")

  # RVOL gate (fail closed if unavailable)
  if rvol is None:
    return _reject("RVOL_UNAVAILABLE")
  if rvol < rvol_min:
    return _reject("RVOL_BELOW_MIN")

  # Contract & DTE gates
  if contract is None:
    return _reject("CONTRACT_UNAVAILABLE")
  if dte < min_dte:
    return _reject("DTE_BELOW_MIN")
  if contract.lot_size <= 0:
    return _reject("LOT_SIZE_MISSING")

  # Quote fail-closed gate
  if quote is None or quote.bid <= Decimal("0") or quote.ask <= Decimal("0") or quote.ask < quote.bid:
    return _reject("QUOTE_UNAVAILABLE")

  mid = (quote.ask + quote.bid) / Decimal("2")
  spread_pct = (quote.ask - quote.bid) / mid
  sig["spread_pct"] = f"{spread_pct:.6f}"
  if spread_pct > max_spread:
    return _reject("SPREAD_EXCEEDS_MAX")

  if quote.oi_lots < min_oi:
    return _reject("OI_BELOW_MIN")
  if quote.vol_lots < min_vol:
    return _reject("VOLUME_BELOW_MIN")

  # Fee-to-notional gate (real NSE F&O fees)
  lot_notional = quote.ask * Decimal(contract.lot_size)
  est_rt_fee = cost_engine.estimate_fno_option_roundtrip_cost(contract.lot_size, quote.ask)
  fee_pct = est_rt_fee / lot_notional if lot_notional > Decimal("0") else Decimal("1")
  sig["est_rt_fee"] = f"{est_rt_fee:.2f}"
  sig["fee_to_notional_pct"] = f"{fee_pct:.6f}"
  if fee_pct > max_fee_pct:
    return _reject("FEE_TO_NOTIONAL_EXCEEDED")

  # Risk cap per lot: ask * lot_size * stop_loss_pct <= max_risk_inr (1.5% of simulated_capital)
  one_lot_risk = round_paise(lot_notional * sl_pct)
  if one_lot_risk > max_risk_inr:
    return _reject("RISK_CAP_EXCEEDED")

  lots = int((max_risk_inr / one_lot_risk).to_integral_value(rounding=ROUND_DOWN))
  if lots < 1:
    return _reject("RISK_CAP_EXCEEDED")

  order_qty = lots * contract.lot_size
  entry_fill = round_price(quote.ask * (Decimal("1") + entry_slip))
  # Single-leg entry fee estimate (half of round-trip statutory + flat leg cost)
  entry_fees = round_paise(
      cost_engine.estimate_fno_option_roundtrip_cost(order_qty, entry_fill) / Decimal("2")
  )
  spread_cost_est = round_paise((quote.ask - quote.bid) * Decimal(order_qty))

  sig["status"] = "ACCEPTED"
  sig["reject_reason"] = ""
  pos = OpenPaperPosition(
      trade_id=f"SOBO_{symbol}_{now_ist.strftime('%Y%m%d_%H%M%S')}",
      symbol=symbol,
      option_symbol=contract.symbol,
      token=contract.token,
      direction=direction,
      expiry=contract.expiry,
      lot_size=contract.lot_size,
      lots=lots,
      remaining_lots=lots,
      entry_ts_ist=now_ist,
      entry_ask=quote.ask,
      entry_fill=entry_fill,
      entry_fees=entry_fees,
      entry_underlying_level=spot_price,
      risk_inr=round_paise(one_lot_risk * Decimal(lots)),
      spread_cost_est=spread_cost_est,
      peak_bid=quote.bid,
  )
  return sig, pos


def evaluate_open_position_exit(
    *,
    cfg: dict[str, Any],
    cost_engine: NSECostEngine,
    pos: OpenPaperPosition,
    now_ist: datetime,
    current_bid: Decimal,
    underlying_15m_close: Decimal,
) -> dict[str, Any] | None:
  """Evaluates all exit rules on an open PAPER position using pessimistic bid - 0.5% fill."""
  if current_bid <= Decimal("0"):
    return None
  exit_slip = to_decimal(cfg["exit_slippage_pct"])
  sl_pct = to_decimal(cfg["stop_loss_pct"])
  tp_pct = to_decimal(cfg["profit_target_pct"])
  trail_drop = to_decimal(cfg.get("trail_drop_pct", "0.20"))
  time_stop_mins = int(cfg["time_stop_minutes_intraday"])
  time_stop_min_gain = to_decimal(cfg.get("time_stop_min_gain_pct", "0.15"))
  force_exit_dte = int(cfg["force_exit_dte_trading_days"])

  if current_bid > pos.peak_bid:
    pos.peak_bid = current_bid

  gain_pct = (current_bid - pos.entry_ask) / pos.entry_ask if pos.entry_ask > Decimal("0") else Decimal("0")
  peak_gain_pct = (pos.peak_bid - pos.entry_ask) / pos.entry_ask if pos.entry_ask > Decimal("0") else Decimal("0")
  dte = trading_days_between(now_ist.date(), parse_expiry_date(pos.expiry))
  elapsed_mins = (now_ist - pos.entry_ts_ist).total_seconds() / 60.0

  def _close_leg(lots_to_close: int, reason: str) -> dict[str, Any]:
    qty = lots_to_close * pos.lot_size
    exit_fill = round_price(current_bid * (Decimal("1") - exit_slip))
    exit_fees = round_paise(
        cost_engine.estimate_fno_option_roundtrip_cost(qty, exit_fill) / Decimal("2")
    )
    gross = round_paise((exit_fill - pos.entry_fill) * Decimal(qty))
    total_gross = round_paise(pos.partial_gross_pnl + gross)
    total_fees = round_paise(pos.entry_fees + pos.partial_fees + exit_fees)
    net = round_paise(total_gross - total_fees)
    r_mult = (net / pos.risk_inr) if pos.risk_inr > Decimal("0") else Decimal("0")
    return {
        "trade_id": pos.trade_id,
        "symbol": pos.symbol,
        "option_symbol": pos.option_symbol,
        "direction": pos.direction,
        "lot_size": str(pos.lot_size),
        "lots": str(pos.lots),
        "entry_ts_ist": pos.entry_ts_ist.isoformat(),
        "entry_ask": f"{pos.entry_ask:.2f}",
        "entry_fill": f"{pos.entry_fill:.2f}",
        "entry_fees": f"{pos.entry_fees:.2f}",
        "exit_ts_ist": now_ist.isoformat(),
        "exit_bid": f"{current_bid:.2f}",
        "exit_fill": f"{exit_fill:.2f}",
        "exit_fees": f"{exit_fees:.2f}",
        "exit_reason": reason,
        "peak_bid": f"{pos.peak_bid:.2f}",
        "gross_pnl": f"{total_gross:.2f}",
        "net_pnl": f"{net:.2f}",
        "r_multiple": f"{r_mult:.3f}",
        "spread_cost_est": f"{pos.spread_cost_est:.2f}",
    }

  # 1. DTE cutoff (force exit at DTE <= 4 trading days)
  if dte <= force_exit_dte:
    return _close_leg(pos.remaining_lots, "DTE_CUTOFF")

  # 2. Premium stop-loss (-30% on bid)
  if gain_pct <= -sl_pct:
    return _close_leg(pos.remaining_lots, "SL_PREMIUM")

  # 3. Trailing stop after partial TP hit (-20% from peak bid)
  if pos.trailing_active and current_bid <= round_price(pos.peak_bid * (Decimal("1") - trail_drop)):
    return _close_leg(pos.remaining_lots, "TRAIL_STOP")

  # 4. Profit target (+45%): exit 100% if 1 lot; else exit 50% and trail rest
  if gain_pct >= tp_pct and not pos.tp_partial_taken:
    if pos.remaining_lots <= 1:
      return _close_leg(pos.remaining_lots, "TP_HIT")
    half_lots = pos.remaining_lots // 2
    qty_half = half_lots * pos.lot_size
    exit_fill = round_price(current_bid * (Decimal("1") - exit_slip))
    exit_fees = round_paise(
        cost_engine.estimate_fno_option_roundtrip_cost(qty_half, exit_fill) / Decimal("2")
    )
    pos.partial_gross_pnl += round_paise((exit_fill - pos.entry_fill) * Decimal(qty_half))
    pos.partial_fees += exit_fees
    pos.remaining_lots -= half_lots
    pos.tp_partial_taken = True
    pos.trailing_active = True
    return None

  # 5. Underlying 15m close back inside broken level
  if pos.direction == "LONG" and underlying_15m_close < pos.entry_underlying_level:
    return _close_leg(pos.remaining_lots, "SL_UNDERLYING")
  if pos.direction == "SHORT" and underlying_15m_close > pos.entry_underlying_level:
    return _close_leg(pos.remaining_lots, "SL_UNDERLYING")

  # 6. Intraday time-stop (90m and peak gain < +15%)
  if elapsed_mins >= time_stop_mins and peak_gain_pct < time_stop_min_gain:
    return _close_leg(pos.remaining_lots, "TIME_STOP")

  return None


class OptStkMasterCache:
  """Caches Angel One OPTSTK contracts locally under .cache/angel_nfo_optstk.json."""

  def __init__(self, cache_file: Path | None = None):
    self.cache_file = cache_file or (_REPO_ROOT / ".cache" / "angel_nfo_optstk.json")
    self._by_symbol: dict[str, list[OptStkContract]] = {}

  def load(self) -> dict[str, list[OptStkContract]]:
    if self._by_symbol:
      return self._by_symbol
    self.cache_file.parent.mkdir(parents=True, exist_ok=True)
    raw_list: list[dict[str, Any]] = []
    use_cache = False
    if self.cache_file.exists():
      age = datetime.now(timezone.utc) - datetime.fromtimestamp(self.cache_file.stat().st_mtime, tz=timezone.utc)
      use_cache = age < timedelta(hours=18)
    if use_cache:
      raw_list = json.loads(self.cache_file.read_text(encoding="utf-8"))
    else:
      logger.info("Downloading Angel One Scrip Master for OPTSTK contracts...")
      with httpx.Client(timeout=35.0, follow_redirects=True) as client:
        r = client.get(SCRIP_MASTER_URL)
        r.raise_for_status()
        full = r.json()
      for x in full:
        if x.get("exch_seg") == "NFO" and x.get("instrumenttype") == "OPTSTK":
          sym_str = str(x.get("symbol", ""))
          opt_type = "CE" if sym_str.endswith("CE") else ("PE" if sym_str.endswith("PE") else "")
          if not opt_type:
            continue
          raw_list.append({
              "symbol": sym_str,
              "token": str(x.get("token", "")),
              "name": str(x.get("name", "")).upper(),
              "strike": str(Decimal(str(x["strike"])) / Decimal("100")),
              "option_type": opt_type,
              "expiry": str(x.get("expiry", "")).upper(),
              "lot_size": int(x["lotsize"]),
              "tick_size": str(Decimal(str(x["tick_size"])) / Decimal("100")),
          })
      self.cache_file.write_text(json.dumps(raw_list), encoding="utf-8")

    grouped: dict[str, list[OptStkContract]] = {}
    for x in raw_list:
      c = OptStkContract(
          symbol=x["symbol"],
          token=x["token"],
          name=x["name"],
          strike=to_decimal(x["strike"]),
          option_type=x["option_type"],
          expiry=x["expiry"],
          lot_size=int(x["lot_size"]),
          tick_size=to_decimal(x.get("tick_size", "0.05")),
      )
      grouped.setdefault(c.name, []).append(c)
    self._by_symbol = grouped
    return self._by_symbol


def parse_live_option_quote(raw_quote: dict[str, Any] | None, lot_size: int) -> OptionQuote | None:
  if not raw_quote or lot_size <= 0:
    return None
  depth = raw_quote.get("depth") or {}
  buys = depth.get("buy") or []
  sells = depth.get("sell") or []
  if not buys or not sells:
    return None
  bid = to_decimal(str(buys[0].get("price", 0)))
  ask = to_decimal(str(sells[0].get("price", 0)))
  ltp = to_decimal(str(raw_quote.get("ltp", 0)))
  oi_raw = int(raw_quote.get("opnInterest") or raw_quote.get("openInterest") or 0)
  vol_raw = int(raw_quote.get("tradeVolume") or raw_quote.get("volume") or 0)
  if bid <= Decimal("0") or ask <= Decimal("0") or ask < bid:
    return None
  return OptionQuote(
      bid=bid,
      ask=ask,
      ltp=ltp if ltp > Decimal("0") else (bid + ask) / Decimal("2"),
      oi_lots=oi_raw // lot_size,
      vol_lots=vol_raw // lot_size,
      delta=None,
      delta_source="STRIKE_FALLBACK_OTM",
  )


def run_report(output_dir: Path) -> None:
  sig_path = output_dir / "signals.csv"
  trd_path = output_dir / "paper_trades.csv"
  signals = list(csv.DictReader(open(sig_path, encoding="utf-8"))) if sig_path.exists() else []
  trades = list(csv.DictReader(open(trd_path, encoding="utf-8"))) if trd_path.exists() else []

  total_sig = len(signals)
  accepted = sum(1 for s in signals if s.get("status") == "ACCEPTED")
  acc_rate = (accepted / total_sig * 100.0) if total_sig else 0.0
  reasons = Counter(s.get("reject_reason") or "UNKNOWN" for s in signals if s.get("status") != "ACCEPTED")

  print("=== STOCK_OPT_BO_V1 PAPER REPORT ===")
  print(f"Total Signals: {total_sig} | Accepted: {accepted} ({acc_rate:.1f}%) | Rejected: {total_sig - accepted}")
  if reasons:
    print("Rejection Breakdown:")
    for r, c in reasons.most_common():
      print(f"  {r:30s}: {c}")

  risk_rows = [s for s in signals if s.get("reject_reason") == "RISK_CAP_EXCEEDED" and s.get("ask") and s.get("lot_size")]
  if risk_rows:
    caps = sorted(
        (to_decimal(s["ask"]) * Decimal(int(s["lot_size"])) * Decimal("0.30")) / Decimal("0.015")
        for s in risk_rows
    )
    med = caps[len(caps) // 2]
    print(
        f"RISK_CAP_EXCEEDED min_capital_1_5pct ({len(caps)} rows): "
        f"min=Rs.{caps[0]:,.2f} | median=Rs.{med:,.2f} | max=Rs.{caps[-1]:,.2f}"
    )

  n_trd = len(trades)
  if n_trd == 0:
    print("Closed Paper Trades: 0 | Status: NO-GO (INSUFFICIENT_SAMPLE < 40 trades)")
    return
  wins = [to_decimal(t["net_pnl"]) for t in trades if to_decimal(t["net_pnl"]) > 0]
  losses = [to_decimal(t["net_pnl"]) for t in trades if to_decimal(t["net_pnl"]) <= 0]
  wr = len(wins) / n_trd * 100.0
  gw = sum(wins, Decimal("0.00"))
  gl = abs(sum(losses, Decimal("0.00")))
  pf = (gw / gl) if gl > 0 else Decimal("999.00")
  avg_r = sum((to_decimal(t["r_multiple"]) for t in trades), Decimal("0.00")) / Decimal(n_trd)
  tot_fees = sum((to_decimal(t["entry_fees"]) + to_decimal(t["exit_fees"]) for t in trades), Decimal("0.00"))
  tot_spread = sum((to_decimal(t["spread_cost_est"]) for t in trades), Decimal("0.00"))
  verdict = "GO" if (n_trd >= 40 and pf >= Decimal("1.30") and avg_r > Decimal("0.20")) else "NO-GO"
  print(
      f"Trades: {n_trd} | WinRate: {wr:.1f}% | PF: {pf:.2f} | AvgR: {avg_r:+.3f}R | "
      f"Fees: Rs.{tot_fees:.2f} | SpreadDrag: Rs.{tot_spread:.2f} | Verdict: {verdict}"
  )


def run_dry_run_fixtures(cfg: dict[str, Any], cost_engine: NSECostEngine, output_dir: Path) -> None:
  """Exercises all gates on clearly labeled offline fixture data (never touches live APIs)."""
  now_ist = datetime(2026, 12, 29, 10, 15, tzinfo=IST)
  sig_path = output_dir / "signals.csv"
  cases = [
      ("RELIANCE", "LONG", Decimal("1280.00"), "BULL", Decimal("2.10"),
       OptStkContract("RELIANCE28JAN271300CE", "1001", "RELIANCE", Decimal("1300"), "CE", "28JAN2027", 500),
       OptionQuote(Decimal("18.40"), Decimal("18.80"), Decimal("18.60"), 450, 220)),
      ("INFY", "LONG", Decimal("1540.00"), "BULL", Decimal("2.05"),
       OptStkContract("INFY28JAN271580CE", "1002", "INFY", Decimal("1580"), "CE", "28JAN2027", 400),
       OptionQuote(Decimal("10.00"), Decimal("10.90"), Decimal("10.45"), 300, 150)),  # wide spread >3.5%
      ("TATASTEEL", "LONG", Decimal("158.00"), "BULL", Decimal("1.95"),
       OptStkContract("TATASTEEL28JAN27162.5CE", "1003", "TATASTEEL", Decimal("162.5"), "CE", "28JAN2027", 5500),
       OptionQuote(Decimal("0.45"), Decimal("0.46"), Decimal("0.45"), 800, 400)),  # fee > 1.5%
      ("ITC", "LONG", Decimal("296.00"), "BULL", Decimal("1.40"),
       OptStkContract("ITC28JAN27305CE", "1004", "ITC", Decimal("305"), "CE", "28JAN2027", 1600),
       OptionQuote(Decimal("5.20"), Decimal("5.30"), Decimal("5.25"), 500, 120)),  # RVOL < 1.8
  ]
  for sym, direc, spot, reg, rvol, con, q in cases:
    dte = trading_days_between(now_ist.date(), parse_expiry_date(con.expiry))
    sig, _ = evaluate_signal_and_gates(
        cfg=cfg,
        cost_engine=cost_engine,
        now_ist=now_ist,
        symbol=sym,
        direction=direc,
        spot_price=spot,
        nifty_regime=reg,
        trigger_type="DRY_RUN_FIXTURE_ORB_15M",
        rvol=rvol,
        contract=con,
        dte=dte,
        quote=q,
    )
    append_csv_row(sig_path, SIGNAL_COLUMNS, sig)
    print(f"  {sym:10s} | {sig['status']:8s} | {sig['reject_reason'] or 'OK':26s} | spread={sig['spread_pct']} fee={sig['fee_to_notional_pct']}")
  run_report(output_dir)


ANGEL_HIST_URL = "https://apiconnect.angelone.in/rest/secure/angelbroking/historical/v1/getCandleData"


class EquityTokenCache:
  """Resolves missing NSE cash equity tokens (<TICKER>-EQ) from Scrip Master with disk cache."""

  def __init__(self, cache_file: Path | None = None):
    self.cache_file = cache_file or (_REPO_ROOT / ".cache" / "angel_nse_eq_tokens.json")
    self._tokens: dict[str, str] = {}

  def load(self) -> dict[str, str]:
    if self._tokens:
      return self._tokens
    self.cache_file.parent.mkdir(parents=True, exist_ok=True)
    use_cache = False
    if self.cache_file.exists():
      age = datetime.now(timezone.utc) - datetime.fromtimestamp(self.cache_file.stat().st_mtime, tz=timezone.utc)
      use_cache = age < timedelta(hours=18)
    if use_cache:
      self._tokens = json.loads(self.cache_file.read_text(encoding="utf-8"))
      return self._tokens

    logger.info("Downloading Angel One Scrip Master for NSE equity tokens...")
    with httpx.Client(timeout=35.0, follow_redirects=True) as client:
      r = client.get(SCRIP_MASTER_URL)
      r.raise_for_status()
      full = r.json()
    tokens: dict[str, str] = {}
    for x in full:
      if x.get("exch_seg") == "NSE":
        tsym = str(x.get("symbol", "")).upper()
        if tsym.endswith("-EQ"):
          ticker = tsym[:-3]
          if ticker and x.get("token"):
            tokens[ticker] = str(x["token"])
    self.cache_file.write_text(json.dumps(tokens), encoding="utf-8")
    self._tokens = tokens
    return self._tokens

  def resolve_universe(self, universe: list[str]) -> tuple[dict[str, str], list[str], list[str]]:
    """Returns (token_map, newly_resolved_from_master, still_missing)."""
    merged = {k.upper(): str(v) for k, v in ANGEL_SYMBOL_TOKENS.items()}
    newly_resolved: list[str] = []
    still_missing: list[str] = []
    missing_initial = [s.upper() for s in universe if s.upper() not in merged]
    if missing_initial:
      eq_map = self.load()
      for s in missing_initial:
        if s in eq_map:
          merged[s] = eq_map[s]
          newly_resolved.append(s)
        else:
          still_missing.append(s)
    return merged, newly_resolved, still_missing


def compute_15m_rvol_from_bars(bars: list[list[Any]], now_ist: datetime, min_prior_sessions: int = 5) -> Decimal | None:
  """Computes latest completed 15m bar volume / mean(prior 20 sessions same-slot vol).

  Expects Angel One candle rows: [iso_ist_ts, open, high, low, close, volume].
  Fails closed (returns None) if fewer than min_prior_sessions exist for that slot.
  """
  if not bars:
    return None
  today_str = now_ist.date().isoformat()
  slot_hist: dict[str, list[tuple[str, int]]] = {}
  today_bars: list[tuple[datetime, str, int]] = []

  for row in bars:
    try:
      dt = datetime.fromisoformat(str(row[0])).astimezone(IST)
      vol = int(row[5] or 0)
    except Exception:
      continue
    if vol < 0:
      continue
    slot = dt.strftime("%H:%M")
    d_str = dt.date().isoformat()
    if d_str == today_str:
      # Only include completed 15m bars (bar start + 15m <= now_ist)
      if dt + timedelta(minutes=15) <= now_ist:
        today_bars.append((dt, slot, vol))
    elif d_str < today_str:
      slot_hist.setdefault(slot, []).append((d_str, vol))

  if not today_bars:
    return None
  today_bars.sort(key=lambda x: x[0])
  _, target_slot, latest_vol = today_bars[-1]
  prior = sorted(slot_hist.get(target_slot, []), key=lambda x: x[0])[-20:]
  valid_vols = [v for _, v in prior if v > 0]
  if len(valid_vols) < min_prior_sessions:
    return None
  avg_vol = Decimal(sum(valid_vols)) / Decimal(len(valid_vols))
  if avg_vol <= Decimal("0"):
    return None
  return (Decimal(latest_vol) / avg_vol).quantize(Decimal("0.01"))


class Rvol15mCache:
  """Fetches & caches trailing 35d FIFTEEN_MINUTE bars once per symbol/session."""

  def __init__(self, cache_dir: Path, pacing_seconds: float = 2.0):
    self.cache_dir = cache_dir
    self.cache_dir.mkdir(parents=True, exist_ok=True)
    self.pacing_seconds = max(float(pacing_seconds), 2.0)
    self._last_fetch_mono: float = 0.0

  def get_bars(self, gw: PaperOptionsQuoteGateway, symbol: str, token: str, now_ist: datetime) -> list[list[Any]]:
    cache_path = self.cache_dir / f"{symbol.upper()}_{now_ist.date().isoformat()}.json"
    if cache_path.exists():
      try:
        return json.loads(cache_path.read_text(encoding="utf-8"))
      except Exception:
        pass
    with gw._quote_lock:
      wait_s = self.pacing_seconds - (timemod.monotonic() - gw._last_request_monotonic)
      if wait_s > 0:
        timemod.sleep(wait_s)
      gw._last_request_monotonic = timemod.monotonic()

    headers = gw._ensure_auth_headers()
    if not headers:
      return []
    from_dt = (now_ist - timedelta(days=35)).strftime("%Y-%m-%d 09:15")
    to_dt = now_ist.strftime("%Y-%m-%d %H:%M")
    payload = {
        "exchange": "NSE",
        "symboltoken": str(token),
        "interval": "FIFTEEN_MINUTE",
        "fromdate": from_dt,
        "todate": to_dt,
    }
    backoff = 4.0
    for attempt in range(1, 5):
      try:
        with httpx.Client(timeout=20.0) as client:
          r = client.post(ANGEL_HIST_URL, json=payload, headers=headers)
        if r.status_code in (403, 429):
          logger.warning("15m RVOL fetch HTTP %s for %s (attempt %d), sleeping %.1fs", r.status_code, symbol, attempt, backoff)
          timemod.sleep(backoff)
          backoff *= 2
          continue
        if r.status_code != 200:
          logger.warning("15m RVOL fetch HTTP %s for %s", r.status_code, symbol)
          return []
        body = r.json()
        if not body.get("status"):
          msg = str(body.get("message", ""))
          if "exceed" in msg.lower() or "rate" in msg.lower():
            logger.warning("15m RVOL fetch rate-limited for %s (attempt %d), sleeping %.1f s", symbol, attempt, backoff)
            timemod.sleep(backoff)
            backoff *= 2
            continue
          logger.warning("15m RVOL fetch rejected for %s: %s", symbol, msg)
          return []
        data = body.get("data") or []
        cache_path.write_text(json.dumps(data), encoding="utf-8")
        return data
      except Exception as exc:
        logger.warning("15m RVOL fetch error for %s: %s", symbol, exc)
        timemod.sleep(backoff)
        backoff *= 2
    return []


OPTSTK_SYMBOL_ALIASES = {"TATAMOTORS": "TMPV"}


def resolve_optstk_contracts(master: dict[str, list[OptStkContract]], symbol: str) -> list[OptStkContract]:
  sym_u = symbol.upper()
  if sym_u in master:
    return master[sym_u]
  alias = OPTSTK_SYMBOL_ALIASES.get(sym_u)
  if alias and alias in master:
    return master[alias]
  return []


def run_live_scan_once(cfg: dict[str, Any], cost_engine: NSECostEngine, output_dir: Path) -> None:
  """One read-only pass over the universe using real Angel One quotes & pacing >= 2.0s."""
  from dotenv import load_dotenv
  load_dotenv(str(_REPO_ROOT / ".env"), override=False)

  now_ist = to_ist(datetime.now(timezone.utc))
  ew_start, ew_end = cfg["entry_window_ist"]
  cur_hhmm = now_ist.strftime("%H:%M")
  if cur_hhmm < ew_start or cur_hhmm > ew_end:
    logger.info(
        "STOCK_OPT_BO_V1 scan skipped: OUTSIDE_ENTRY_WINDOW (%s IST not in %s-%s); no CSV spam appended.",
        cur_hhmm,
        ew_start,
        ew_end,
    )
    return

  pacing = max(float(cfg.get("api_pacing_seconds", 2.0)), 2.0)
  prov = AngelSmartAPIDataProvider()
  gw = PaperOptionsQuoteGateway(
      provider=prov,
      reference_capital=to_decimal(cfg["simulated_capital"]),
      min_request_interval_seconds=pacing,
      quote_cache_ttl_seconds=15.0,
  )
  blackout_map = load_earnings_blackout(cfg)
  master = OptStkMasterCache().load()
  tok_map, resolved_from_master, still_missing = EquityTokenCache().resolve_universe(cfg.get("universe", []))
  if resolved_from_master:
    logger.info("Resolved %d missing NSE equity tokens from Scrip Master: %s", len(resolved_from_master), resolved_from_master)
  if still_missing:
    logger.warning("Still missing NSE equity tokens: %s", still_missing)
  rvol_cache = Rvol15mCache(output_dir / "rvol_cache", pacing_seconds=max(pacing, 3.0))
  sig_path = output_dir / "signals.csv"

  # Determine NIFTY regime from read-only spot quote
  nifty_q = gw._fetch_quote("FULL", "NSE", NIFTY_SPOT_TOKEN)
  nifty_regime = "RANGE"
  if nifty_q:
    n_ltp = to_decimal(str(nifty_q.get("ltp", 0)))
    n_open = to_decimal(str(nifty_q.get("open", 0)))
    if n_ltp > n_open > Decimal("0"):
      nifty_regime = "BULL"
    elif Decimal("0") < n_ltp < n_open:
      nifty_regime = "BEAR"

  for sym in cfg.get("universe", []):
    tok = tok_map.get(sym.upper())
    contracts = resolve_optstk_contracts(master, sym)
    if not tok or not contracts:
      sig, _ = evaluate_signal_and_gates(
          cfg=cfg,
          cost_engine=cost_engine,
          now_ist=now_ist,
          symbol=sym,
          direction="LONG" if nifty_regime != "BEAR" else "SHORT",
          spot_price=Decimal("0.00"),
          nifty_regime=nifty_regime,
          trigger_type="LIVE_SCAN",
          rvol=None,
          contract=None,
          dte=0,
          quote=None,
          blackout_map=blackout_map,
      )
      sig["reject_reason"] = "CONTRACT_UNAVAILABLE" if not contracts else "UNDERLYING_TOKEN_MISSING"
      append_csv_row(sig_path, SIGNAL_COLUMNS, sig)
      continue

    spot_q = gw._fetch_quote("FULL", "NSE", tok)
    if not spot_q or to_decimal(str(spot_q.get("ltp", 0))) <= Decimal("0"):
      continue
    spot = to_decimal(str(spot_q["ltp"]))
    direction = "LONG" if nifty_regime != "BEAR" else "SHORT"
    opt_type = "CE" if direction == "LONG" else "PE"
    con, dte, _ = select_contract(contracts, spot, opt_type, now_ist.date(), int(cfg["min_dte_trading_days"]))
    opt_q = parse_live_option_quote(gw._fetch_quote("FULL", "NFO", con.token), con.lot_size) if con else None
    hist_15m = rvol_cache.get_bars(gw, sym, tok, now_ist)
    rvol = compute_15m_rvol_from_bars(hist_15m, now_ist, min_prior_sessions=5)
    sig, _ = evaluate_signal_and_gates(
        cfg=cfg,
        cost_engine=cost_engine,
        now_ist=now_ist,
        symbol=sym,
        direction=direction,
        spot_price=spot,
        nifty_regime=nifty_regime,
        trigger_type="LIVE_SCAN",
        rvol=rvol,
        contract=con,
        dte=dte,
        quote=opt_q,
        blackout_map=blackout_map,
    )
    append_csv_row(sig_path, SIGNAL_COLUMNS, sig)


def main() -> int:
  logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
  assert_paper_mode()

  parser = argparse.ArgumentParser(description="Read-only PAPER scanner for STOCK_OPT_BO_V1.")
  parser.add_argument("--config", default="config/research/stock_opt_bo_v1.json")
  parser.add_argument("--mode", choices=["scan-once", "monitor", "report"], default="scan-once")
  parser.add_argument("--dry-run-fixtures", action="store_true", help="Run gate evaluation on offline fixture rows.")
  parser.add_argument("--poll-seconds", type=int, default=60)
  args = parser.parse_args()

  cfg = load_config(args.config)
  output_dir = Path(cfg.get("output_dir", "data/research/stock_opt_bo_v1"))
  cost_engine = build_cost_engine()

  if args.dry_run_fixtures:
    run_dry_run_fixtures(cfg, cost_engine, output_dir)
    return 0
  if args.mode == "report":
    run_report(output_dir)
    return 0
  if args.mode == "scan-once":
    run_live_scan_once(cfg, cost_engine, output_dir)
    run_report(output_dir)
    return 0

  # --mode monitor: polls during NSE market hours
  logger.info("Starting STOCK_OPT_BO_V1 read-only PAPER monitor (poll=%ss)...", args.poll_seconds)
  try:
    while True:
      now_ist = to_ist(datetime.now(timezone.utc))
      if time(9, 15) <= now_ist.time() <= time(15, 30):
        run_live_scan_once(cfg, cost_engine, output_dir)
      timemod.sleep(max(args.poll_seconds, 15))
  except KeyboardInterrupt:
    logger.info("Monitor stopped by user.")
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
