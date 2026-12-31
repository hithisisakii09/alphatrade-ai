"""Isolated, strictly PAPER-only Rs. 2,500 NIFTY F&O ORB experiment engine.

Hard safety invariants:
- Calls assert_paper_mode() on init, entry, exit, and persistence.
- NEVER calls live broker order APIs (placeOrder, modifyOrder, cancelOrder).
- ZERO synthetic quotes or bars: consumes ONLY real Angel One NFO FULL quotes and real NIFTY 1m bars.
- Enforces strict > Rs. 4,000.00 wallet cash floor before any entry.
"""

from __future__ import annotations

from datetime import datetime, time, timezone
from decimal import Decimal
import json
import logging
from pathlib import Path
from typing import Any
import uuid

from app.core.clock import to_ist
from app.core.execution_guard import assert_paper_mode
from app.core.money import round_paise, to_decimal

logger = logging.getLogger(__name__)

PROFILE_NAME = "EXPERIMENT_2500_PAPER"
WALLET_FLOOR_INR = Decimal("4000.00")
BUDGET_INR = Decimal("2500.00")
MAX_SPREAD_PCT = Decimal("0.035")  # 3.5% max (ask - bid) / mid
HARD_SL_MULT = Decimal("0.65")  # -35% on option bid
TARGET_MULT = Decimal("1.60")  # +60% on option bid
TRAIL_ACT_MULT = Decimal("1.35")  # activate trailing at +35%
TRAIL_KEEP_MULT = Decimal("0.80")  # trail -20% from peak bid
NIFTY_LOT_SIZE = 65
ORB_START_TIME = time(9, 15)
ORB_END_TIME = time(9, 29)
ENTRY_START_TIME = time(9, 30)
ENTRY_END_TIME = time(14, 30)
EOD_EXIT_TIME = time(15, 10)
DEFAULT_DATA_DIR = Path("data/research/fno_2500_paper")


def compute_nifty_orb_vwap(bars: list[Any]) -> dict[str, Any]:
  """Computes strict 15-minute 09:15-09:29 IST ORB, day open, and session VWAP."""
  if not bars:
    return {
        "orb_formed": False,
        "orb_high": None,
        "orb_low": None,
        "orb_mid": None,
        "day_open": None,
        "vwap": None,
        "series": [],
    }
  sorted_bars = sorted(bars, key=lambda b: b.timestamp_utc)
  orb_minutes_seen: set[tuple[int, int]] = set()
  orb_high: Decimal | None = None
  orb_low: Decimal | None = None
  day_open: Decimal | None = None

  cum_pv = Decimal("0")
  cum_vol = Decimal("0")
  cum_tp = Decimal("0")
  tp_count = 0
  series: list[dict[str, Any]] = []
  last_vwap: Decimal | None = None

  for bar in sorted_bars:
    dt_i = to_ist(bar.timestamp_utc)
    t = dt_i.time()
    if t < ORB_START_TIME or t > time(15, 29):
      continue
    b_open = to_decimal(bar.open)
    b_high = to_decimal(bar.high)
    b_low = to_decimal(bar.low)
    b_close = to_decimal(bar.close)
    b_vol = Decimal(max(0, int(bar.volume or 0)))

    if day_open is None and (t.hour, t.minute) >= (9, 15):
      day_open = b_open

    if ORB_START_TIME <= t <= ORB_END_TIME:
      orb_minutes_seen.add((t.hour, t.minute))
      orb_high = b_high if orb_high is None else max(orb_high, b_high)
      orb_low = b_low if orb_low is None else min(orb_low, b_low)

    typical = (b_high + b_low + b_close) / Decimal("3")
    if b_vol > Decimal("0"):
      cum_pv += typical * b_vol
      cum_vol += b_vol
      last_vwap = round_paise(cum_pv / cum_vol)
    else:
      cum_tp += typical
      tp_count += 1
      # Fall back to equal-weighted typical price when spot NIFTY index reports volume=0.
      last_vwap = round_paise(cum_tp / Decimal(tp_count))

    series.append({
        "ts_ist": dt_i.strftime("%H:%M"),
        "close": float(round_paise(b_close)),
        "vwap": float(last_vwap),
    })

  required_minutes = {(9, m) for m in range(15, 30)}
  orb_formed = required_minutes.issubset(orb_minutes_seen) and orb_high is not None and orb_low is not None
  orb_mid = round_paise((orb_high + orb_low) / Decimal("2")) if (orb_formed and orb_high is not None and orb_low is not None) else None
  return {
      "orb_formed": orb_formed,
      "orb_high": orb_high if orb_formed else None,
      "orb_low": orb_low if orb_formed else None,
      "orb_mid": orb_mid,
      "day_open": day_open,
      "vwap": last_vwap,
      "series": series,
  }


def detect_breakout_side(
    spot_close: Decimal,
    orb_info: dict[str, Any],
) -> str | None:
  """Returns 'CE', 'PE', or None based on strict ORB + VWAP + day-open breakout."""
  if not orb_info.get("orb_formed"):
    return None
  orb_high = orb_info.get("orb_high")
  orb_low = orb_info.get("orb_low")
  vwap = orb_info.get("vwap")
  day_open = orb_info.get("day_open")
  if None in (orb_high, orb_low, vwap, day_open):
    return None
  close_d = to_decimal(spot_close)
  if close_d > orb_high and close_d > vwap and close_d > day_open:
    return "CE"
  if close_d < orb_low and close_d < vwap and close_d < day_open:
    return "PE"
  return None


class Fno2500PaperEngine:
  """Persisted, strictly PAPER-only Rs. 2,500 NIFTY weekly options experiment engine."""

  def __init__(self, cost_engine: Any, data_dir: Path | str = DEFAULT_DATA_DIR):
    assert_paper_mode()
    self.cost_engine = cost_engine
    self.data_dir = Path(data_dir)
    self.trades_path = self.data_dir / "trades.json"
    self.samples_path = self.data_dir / "samples.jsonl"
    self.data_dir.mkdir(parents=True, exist_ok=True)
    self._last_status: str = "INITIALIZED"
    self._last_reason: str = ""
    self._trades: list[dict[str, Any]] = self._load_trades()

  def _load_trades(self) -> list[dict[str, Any]]:
    if not self.trades_path.exists():
      return []
    try:
      data = json.loads(self.trades_path.read_text(encoding="utf-8"))
      return data if isinstance(data, list) else []
    except Exception as exc:
      logger.warning("Failed to load fno_2500_paper trades.json: %s", exc)
      return []

  def _save_trades(self) -> None:
    self.data_dir.mkdir(parents=True, exist_ok=True)
    tmp = self.trades_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(self._trades, indent=2), encoding="utf-8")
    tmp.replace(self.trades_path)

  def _append_sample(self, sample: dict[str, Any]) -> None:
    self.data_dir.mkdir(parents=True, exist_ok=True)
    with self.samples_path.open("a", encoding="utf-8") as fh:
      fh.write(json.dumps(sample) + "\n")

  def _load_samples(self, trade_id: str | None = None, limit: int = 300) -> list[dict[str, Any]]:
    if not self.samples_path.exists():
      return []
    out: list[dict[str, Any]] = []
    try:
      for line in self.samples_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
          continue
        row = json.loads(line)
        if trade_id is not None and row.get("trade_id") != trade_id:
          continue
        out.append(row)
    except Exception as exc:
      logger.warning("Failed to read fno_2500_paper samples.jsonl: %s", exc)
      return []
    return out[-limit:]

  def get_active_trade(self) -> dict[str, Any] | None:
    for t in reversed(self._trades):
      if t.get("status") == "OPEN":
        return t
    return None

  def _session_trades_count(self, session_date: str) -> int:
    return sum(1 for t in self._trades if t.get("session_date") == session_date)

  def select_best_contract(
      self,
      resolver: Any,
      gateway: Any,
      spot: Decimal,
      option_type: str,
      expiry: str | None = None,
      max_budget: Decimal = BUDGET_INR,
      max_spread_pct: Decimal = MAX_SPREAD_PCT,
  ) -> dict[str, Any] | None:
    """Scans real NFO quotes and returns the highest-premium qualifying contract <= Rs. 2,500."""
    best: dict[str, Any] | None = None
    best_ask = Decimal("-1")
    for offset in range(0, 11):
      kwargs: dict[str, Any] = {"offset_strikes": offset}
      if expiry is not None:
        kwargs["expiry"] = expiry
      contract = resolver.resolve_strike("NIFTY", option_type, to_decimal(spot), **kwargs)
      if not contract:
        continue
      q = gateway.get_option_quote_full(contract.token)
      if not q:
        continue
      bid = q.get("bid")
      ask = q.get("ask")
      ltp = q.get("ltp")
      spread_pct = q.get("spread_pct")
      if bid is None or ask is None or bid <= Decimal("0") or ask < bid:
        continue
      mid = (bid + ask) / Decimal("2")
      eff_spread = spread_pct if spread_pct is not None else ((ask - bid) / mid)
      if eff_spread > max_spread_pct:
        continue
      lot_size = int(getattr(contract, "lotsize", NIFTY_LOT_SIZE) or NIFTY_LOT_SIZE)
      fee_1lot = self.cost_engine.estimate_fno_option_roundtrip_cost(lot_size, ask, ask)
      cost_1lot = round_paise(ask * Decimal(lot_size) + fee_1lot)
      if cost_1lot > max_budget:
        continue
      lots = int(max_budget // cost_1lot)
      if lots < 1:
        continue
      while lots >= 1:
        qty = lots * lot_size
        est_fee = self.cost_engine.estimate_fno_option_roundtrip_cost(qty, ask, ask)
        total_outlay = round_paise(ask * Decimal(qty) + est_fee)
        if total_outlay <= max_budget:
          break
        lots -= 1
      if lots < 1:
        continue
      if ask > best_ask:
        best_ask = ask
        best = {
            "contract": contract,
            "symbol": contract.symbol,
            "token": str(contract.token),
            "expiry": contract.expiry,
            "strike": str(contract.strike),
            "option_type": option_type,
            "lot_size": lot_size,
            "lots": lots,
            "quantity": lots * lot_size,
            "bid": round_paise(bid),
            "ask": round_paise(ask),
            "ltp": round_paise(ltp if ltp is not None else mid),
            "spread_pct": eff_spread,
            "est_fees": est_fee,
            "total_outlay": total_outlay,
        }
    return best

  def _close_trade(
      self,
      trade: dict[str, Any],
      exit_bid: Decimal,
      exit_reason: str,
      now_utc: datetime,
      spot: Decimal,
      wallet_cash: Decimal,
  ) -> dict[str, Any]:
    assert_paper_mode()
    qty = int(trade["quantity"])
    entry_ask = to_decimal(trade["entry_ask"])
    exit_bid_r = round_paise(exit_bid)
    exact_fees = self.cost_engine.estimate_fno_option_roundtrip_cost(qty, entry_ask, exit_bid_r)
    gross_pnl = round_paise((exit_bid_r - entry_ask) * Decimal(qty))
    net_pnl = round_paise(gross_pnl - exact_fees)
    dt_i = to_ist(now_utc)
    trade["status"] = "CLOSED"
    trade["exit_reason"] = exit_reason
    trade["exit_bid"] = str(exit_bid_r)
    trade["live_bid"] = str(exit_bid_r)
    trade["exit_spot"] = str(round_paise(spot))
    trade["exit_ts_ist"] = dt_i.isoformat()
    trade["exact_fees_inr"] = str(exact_fees)
    trade["net_pnl_inr"] = str(net_pnl)
    trade["gross_pnl_inr"] = str(gross_pnl)
    self._save_trades()
    self._append_sample({
        "ts_ist": dt_i.isoformat(),
        "trade_id": trade["trade_id"],
        "symbol": trade["symbol"],
        "status": "CLOSED",
        "exit_reason": exit_reason,
        "spot": float(round_paise(spot)),
        "bid": float(exit_bid_r),
        "ask": float(to_decimal(trade.get("live_ask") or exit_bid_r)),
        "peak_bid": float(to_decimal(trade["peak_bid"])),
        "est_fees": float(exact_fees),
        "unrealized_net_pnl": float(net_pnl),
        "wallet_cash": float(round_paise(wallet_cash)),
    })
    self._last_status = f"CLOSED_{exit_reason}"
    self._last_reason = f"{trade['symbol']} exited @ bid Rs.{exit_bid_r} ({exit_reason}), net PnL Rs.{net_pnl}"
    return {"status": self._last_status, "trade": trade}

  def evaluate_tick(
      self,
      now_utc: datetime,
      wallet_cash: Decimal,
      nifty_bars: list[Any],
      resolver: Any | None = None,
      gateway: Any | None = None,
      expiry: str | None = None,
  ) -> dict[str, Any]:
    """Evaluates active exit rules or ORB+VWAP entry rules strictly in PAPER mode."""
    assert_paper_mode()
    dt_i = to_ist(now_utc)
    t_ist = dt_i.time()
    session_date = dt_i.strftime("%Y-%m-%d")
    wallet_d = round_paise(to_decimal(wallet_cash))
    orb_info = compute_nifty_orb_vwap(nifty_bars)
    latest_spot = to_decimal(nifty_bars[-1].close) if nifty_bars else None

    active = self.get_active_trade()
    if active is not None:
      if gateway is None:
        self._last_status = "QUOTE_UNAVAILABLE"
        return {"status": "QUOTE_UNAVAILABLE", "reason": "No quote gateway attached"}
      q = gateway.get_option_quote_full(active["token"])
      if not q or q.get("bid") is None or q.get("bid") <= Decimal("0"):
        self._last_status = "QUOTE_UNAVAILABLE"
        return {"status": "QUOTE_UNAVAILABLE", "reason": "Live option bid unavailable"}
      bid = round_paise(q["bid"])
      ask = round_paise(q["ask"] if q.get("ask") is not None else bid)
      ltp = round_paise(q["ltp"] if q.get("ltp") is not None else bid)
      spot = latest_spot if latest_spot is not None else to_decimal(active.get("entry_spot") or "0")

      entry_ask = to_decimal(active["entry_ask"])
      peak_bid = max(to_decimal(active.get("peak_bid") or entry_ask), bid)
      active["peak_bid"] = str(peak_bid)
      active["live_bid"] = str(bid)
      active["live_ask"] = str(ask)
      active["live_ltp"] = str(ltp)
      qty = int(active["quantity"])
      est_fees = self.cost_engine.estimate_fno_option_roundtrip_cost(qty, entry_ask, bid)
      gross_pnl = round_paise((bid - entry_ask) * Decimal(qty))
      net_pnl = round_paise(gross_pnl - est_fees)
      active["est_fees_inr"] = str(est_fees)
      active["net_pnl_inr"] = str(net_pnl)

      sl_price = to_decimal(active["sl_price"])
      tp_price = to_decimal(active["tp_price"])
      trail_active = bool(active.get("trailing_active")) or peak_bid >= round_paise(entry_ask * TRAIL_ACT_MULT)
      active["trailing_active"] = trail_active
      trail_stop = round_paise(peak_bid * TRAIL_KEEP_MULT) if trail_active else None
      active["trailing_stop_price"] = str(trail_stop) if trail_stop is not None else None

      orb_mid = to_decimal(active["orb_mid"]) if active.get("orb_mid") is not None else orb_info.get("orb_mid")
      side = active["option_type"]

      exit_reason: str | None = None
      if t_ist >= EOD_EXIT_TIME:
        exit_reason = "EOD_SQUARE_OFF_1510"
      elif bid <= sl_price:
        exit_reason = "HARD_SL_35PCT"
      elif bid >= tp_price:
        exit_reason = "TARGET_60PCT"
      elif trail_active and trail_stop is not None and bid <= trail_stop:
        exit_reason = "TRAILING_STOP_20PCT"
      elif orb_mid is not None and ((side == "CE" and spot <= orb_mid) or (side == "PE" and spot >= orb_mid)):
        exit_reason = "ORB_MIDPOINT_EXIT"

      if exit_reason is not None:
        return self._close_trade(active, bid, exit_reason, now_utc, spot, wallet_d)

      self._save_trades()
      self._append_sample({
          "ts_ist": dt_i.isoformat(),
          "trade_id": active["trade_id"],
          "symbol": active["symbol"],
          "status": "OPEN",
          "spot": float(round_paise(spot)),
          "bid": float(bid),
          "ask": float(ask),
          "peak_bid": float(peak_bid),
          "est_fees": float(est_fees),
          "unrealized_net_pnl": float(net_pnl),
          "wallet_cash": float(wallet_d),
      })
      self._last_status = "HOLDING"
      return {"status": "HOLDING", "trade": active}

    # Entry gates
    if wallet_d <= WALLET_FLOOR_INR:
      self._last_status = "WALLET_FLOOR_BLOCKED"
      self._last_reason = f"Wallet cash Rs.{wallet_d} <= Rs.{WALLET_FLOOR_INR} safety floor."
      return {"status": "WALLET_FLOOR_BLOCKED", "reason": self._last_reason}

    if self._session_trades_count(session_date) >= 1:
      self._last_status = "DAILY_LIMIT_REACHED"
      self._last_reason = "Max 1 experiment trade/day already used."
      return {"status": "DAILY_LIMIT_REACHED", "reason": self._last_reason}

    if t_ist < ENTRY_START_TIME or not orb_info["orb_formed"]:
      self._last_status = "PRE_ORB"
      self._last_reason = "Awaiting full 09:15-09:29 IST NIFTY ORB."
      return {"status": "PRE_ORB", "reason": self._last_reason}

    if t_ist > ENTRY_END_TIME:
      self._last_status = "WINDOW_CLOSED"
      self._last_reason = "Outside 09:30-14:30 IST entry window."
      return {"status": "WINDOW_CLOSED", "reason": self._last_reason}

    if latest_spot is None:
      self._last_status = "NO_SIGNAL"
      self._last_reason = "No NIFTY bar available."
      return {"status": "NO_SIGNAL", "reason": self._last_reason}

    side = detect_breakout_side(latest_spot, orb_info)
    if side is None:
      self._last_status = "WAITING_BREAKOUT"
      self._last_reason = f"Spot {latest_spot} inside ORB/VWAP/day-open filters."
      return {"status": "WAITING_BREAKOUT", "reason": self._last_reason}

    if resolver is None or gateway is None:
      self._last_status = "QUOTE_UNAVAILABLE"
      self._last_reason = "Option resolver/gateway unavailable."
      return {"status": "QUOTE_UNAVAILABLE", "reason": self._last_reason}

    pick = self.select_best_contract(resolver, gateway, latest_spot, side, expiry=expiry)
    if pick is None:
      self._last_status = "NO_QUALIFYING_CONTRACT"
      self._last_reason = "No liquid contract passed spread <= 3.5% and outlay+fees <= Rs. 2,500."
      return {"status": "NO_QUALIFYING_CONTRACT", "reason": self._last_reason}

    entry_ask = pick["ask"]
    sl_price = round_paise(entry_ask * HARD_SL_MULT)
    tp_price = round_paise(entry_ask * TARGET_MULT)
    trade_id = f"EXP2500_{uuid.uuid4().hex[:10]}"
    trade = {
        "trade_id": trade_id,
        "profile": PROFILE_NAME,
        "session_date": session_date,
        "symbol": pick["symbol"],
        "token": pick["token"],
        "expiry": pick["expiry"],
        "strike": pick["strike"],
        "option_type": side,
        "lot_size": pick["lot_size"],
        "lots": pick["lots"],
        "quantity": pick["quantity"],
        "status": "OPEN",
        "entry_ts_ist": dt_i.isoformat(),
        "entry_spot": str(round_paise(latest_spot)),
        "entry_ask": str(entry_ask),
        "live_bid": str(pick["bid"]),
        "live_ask": str(entry_ask),
        "live_ltp": str(pick["ltp"]),
        "peak_bid": str(pick["bid"]),
        "sl_price": str(sl_price),
        "tp_price": str(tp_price),
        "trailing_active": False,
        "trailing_stop_price": None,
        "orb_mid": str(orb_info["orb_mid"]),
        "spread_pct": str(round(pick["spread_pct"], 5)),
        "est_fees_inr": str(pick["est_fees"]),
        "total_outlay_inr": str(pick["total_outlay"]),
        "net_pnl_inr": str(round_paise((pick["bid"] - entry_ask) * Decimal(pick["quantity"]) - pick["est_fees"])),
        "exit_reason": None,
    }
    self._trades.append(trade)
    self._save_trades()
    self._append_sample({
        "ts_ist": dt_i.isoformat(),
        "trade_id": trade_id,
        "symbol": trade["symbol"],
        "status": "OPEN",
        "spot": float(round_paise(latest_spot)),
        "bid": float(pick["bid"]),
        "ask": float(entry_ask),
        "peak_bid": float(pick["bid"]),
        "est_fees": float(pick["est_fees"]),
        "unrealized_net_pnl": float(to_decimal(trade["net_pnl_inr"])),
        "wallet_cash": float(wallet_d),
    })
    self._last_status = "ENTERED"
    self._last_reason = f"Entered {trade['symbol']} x{trade['lots']} lot(s) @ ask Rs.{entry_ask}"
    return {"status": "ENTERED", "trade": trade}

  def build_state_payload(
      self,
      wallet_cash: Decimal,
      nifty_bars: list[Any],
      now_utc: datetime | None = None,
  ) -> dict[str, Any]:
    ts = now_utc or datetime.now(timezone.utc)
    dt_i = to_ist(ts)
    wallet_d = round_paise(to_decimal(wallet_cash))
    orb_info = compute_nifty_orb_vwap(nifty_bars)
    active = self.get_active_trade()
    session_date = dt_i.strftime("%Y-%m-%d")

    floor_ok = wallet_d > WALLET_FLOOR_INR
    if active is not None:
      gate_status = "ACTIVE_TRADE"
    elif not floor_ok:
      gate_status = "WALLET_FLOOR_BLOCKED"
    elif self._session_trades_count(session_date) >= 1:
      gate_status = "DAILY_LIMIT_REACHED"
    elif dt_i.time() < ENTRY_START_TIME or not orb_info["orb_formed"]:
      gate_status = "PRE_ORB"
    elif dt_i.time() > ENTRY_END_TIME:
      gate_status = "WINDOW_CLOSED"
    else:
      gate_status = self._last_status if self._last_status in ("NO_SIGNAL", "NO_QUALIFYING_CONTRACT", "QUOTE_UNAVAILABLE") else "WAITING_BREAKOUT"

    target_trade = active or (self._trades[-1] if self._trades else None)
    trade_samples = self._load_samples(trade_id=target_trade["trade_id"]) if target_trade else []

    # Build cumulative wallet equity curve relative to current live wallet cash.
    closed_trades = [t for t in self._trades if t.get("status") == "CLOSED"]
    total_exp_pnl = sum((to_decimal(t.get("net_pnl_inr") or "0") for t in closed_trades), Decimal("0.00"))
    base_wallet = round_paise(wallet_d - total_exp_pnl)
    wallet_curve: list[dict[str, Any]] = [{"ts_ist": "Start", "wallet_inr": float(base_wallet)}]
    running = base_wallet
    for t in closed_trades:
      running = round_paise(running + to_decimal(t.get("net_pnl_inr") or "0"))
      ts_lbl = str(t.get("exit_ts_ist") or "")[:16].replace("T", " ")
      wallet_curve.append({"ts_ist": ts_lbl or t.get("session_date", ""), "wallet_inr": float(running)})
    if active is not None:
      unreal = to_decimal(active.get("net_pnl_inr") or "0")
      wallet_curve.append({"ts_ist": "Live MTM", "wallet_inr": float(round_paise(running + unreal))})
    else:
      wallet_curve.append({"ts_ist": "Now", "wallet_inr": float(wallet_d)})

    effective_last_status = gate_status if self._last_status == "INITIALIZED" else self._last_status
    return {
        "profile": PROFILE_NAME,
        "execution_mode": "PAPER",
        "wallet_cash_inr": str(wallet_d),
        "wallet_floor_inr": str(WALLET_FLOOR_INR),
        "wallet_floor_ok": floor_ok,
        "budget_inr": str(BUDGET_INR),
        "gate_status": gate_status,
        "last_status": effective_last_status,
        "last_reason": self._last_reason,
        "orb_formed": orb_info["orb_formed"],
        "orb_high": str(orb_info["orb_high"]) if orb_info["orb_high"] is not None else None,
        "orb_low": str(orb_info["orb_low"]) if orb_info["orb_low"] is not None else None,
        "orb_mid": str(orb_info["orb_mid"]) if orb_info["orb_mid"] is not None else None,
        "day_open": str(orb_info["day_open"]) if orb_info["day_open"] is not None else None,
        "vwap": str(orb_info["vwap"]) if orb_info["vwap"] is not None else None,
        "session_trades_count": self._session_trades_count(session_date),
        "max_daily_trades": 1,
        "active_trade": active,
        "nifty_series": orb_info["series"],
        "trade_samples": trade_samples,
        "wallet_curve": wallet_curve,
        "trades": list(reversed(self._trades)),
    }
