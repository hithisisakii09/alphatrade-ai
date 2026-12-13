"""Institutional 4-ETF Dual Momentum Engine with Volatility Targeting & Trailing Stop.

Phase 4.1 Production Module.
Assets: NIFTYBEES, JUNIORBEES, MID150BEES, GOLDBEES
Execution: Strictly zero-lookahead, next-open execution.
Safety: Enforces assert_safe_execution_mode().
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
import math
import statistics
from typing import Any

from app.core.execution_guard import assert_safe_execution_mode
from app.core.money import to_decimal

assert_safe_execution_mode()

ETFS = ("NIFTYBEES", "JUNIORBEES", "MID150BEES", "GOLDBEES")


@dataclass
class ETFRebalanceSignal:
  """Structured month-end rebalance signal."""
  signal_date: str
  selected_symbol: str | None
  target_weight: Decimal
  realized_vol_20d_ann: Decimal
  momentum_score_6m: Decimal | None
  is_trend_qualified: bool
  notes: str = ""


class ETFDualMomentumStrategy:
  """4-ETF Dual Momentum Strategy with Volatility Targeting and Trailing Stop.

  Rules:
  1. Universe: NIFTYBEES, JUNIORBEES, MID150BEES, GOLDBEES.
  2. Trend Filter: Price > 200-day Simple Moving Average (SMA200).
  3. Absolute Momentum: 6-month (126-day) return > 0.
  4. Relative Momentum: Select Top 1 performing asset among trend-qualified ETFs.
  5. Volatility Targeting: Size position based on target annual volatility (e.g. 10% or 12%)
     using 20-day annualized realized volatility:
     weight = min(1.0, target_vol / vol_20d_ann). Remainder in cash.
  6. Intra-month Trailing Stop: If active asset drops >= 8% from highest peak close since
     entry, exit immediately at next open to 100% cash until next month-end.
  """

  def __init__(
      self,
      target_vol: Decimal = Decimal("0.10"),
      trailing_stop_pct: Decimal = Decimal("0.08"),
  ):
    assert_safe_execution_mode()
    self.target_vol = to_decimal(target_vol)
    self.trailing_stop_pct = to_decimal(trailing_stop_pct)
    self.last_signal: ETFRebalanceSignal | None = None
    self.current_symbol: str | None = None
    self.peak_price: Decimal = Decimal("0.00")
    self.active_stop_level: Decimal = Decimal("0.00")
    self.current_weight: Decimal = Decimal("0.00")
    self.cash_weight: Decimal = Decimal("1.00")

  @staticmethod
  def calculate_sma(closes: list[Decimal], window: int = 200) -> Decimal | None:
    if len(closes) < window:
      return None
    return sum(closes[-window:], Decimal("0.00")) / Decimal(window)

  @staticmethod
  def calculate_volatility_20d_ann(closes: list[Decimal]) -> Decimal:
    """Computes 20-day annualized realized volatility from daily closing prices."""
    if len(closes) < 21:
      return Decimal("0.00")
    daily_returns = [
        float(closes[i] / closes[i - 1] - Decimal("1.0"))
        for i in range(len(closes) - 20, len(closes))
    ]
    stdev = statistics.stdev(daily_returns) if len(daily_returns) > 1 else 0.0
    ann_vol = stdev * math.sqrt(252)
    return Decimal(str(round(ann_vol, 6)))

  def calculate_momentum_scores(
      self,
      history: dict[str, list[Decimal]],
  ) -> dict[str, dict[str, Any]]:
    """Calculates SMA200, 6-month return, and eligibility for all 4 ETFs."""
    results = {}
    for s in ETFS:
        closes = history.get(s, [])
        if len(closes) < 252:
            results[s] = {"eligible": False, "reason": "INSUFFICIENT_HISTORY"}
            continue

        c = closes[-1]
        sma = self.calculate_sma(closes, 200)
        c_126 = closes[-127]
        if c <= Decimal("0") or c_126 <= Decimal("0"):
          results[s] = {"eligible": False, "reason": "INVALID_NON_POSITIVE_PRICE"}
          continue
        r_6m = (c / c_126) - Decimal("1.0")

        trend_ok = (sma is not None and c > sma)
        abs_mom_ok = (r_6m > Decimal("0.00"))
        eligible = trend_ok and abs_mom_ok

        results[s] = {
            "symbol": s,
            "close": c,
            "sma200": sma,
            "return_6m": r_6m,
            "trend_ok": trend_ok,
            "abs_mom_ok": abs_mom_ok,
            "eligible": eligible,
        }
    return results

  def evaluate_rebalance_signal(
      self,
      history: dict[str, list[Decimal]],
      signal_date: str | None = None,
  ) -> ETFRebalanceSignal:
    """Evaluates month-end rebalance and generates allocation signal."""
    assert_safe_execution_mode()
    sig_date = signal_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    scores = self.calculate_momentum_scores(history)

    eligible = [v for v in scores.values() if v.get("eligible")]
    if not eligible:
      sig = ETFRebalanceSignal(
          signal_date=sig_date,
          selected_symbol=None,
          target_weight=Decimal("0.00"),
          realized_vol_20d_ann=Decimal("0.00"),
          momentum_score_6m=None,
          is_trend_qualified=False,
          notes="No trend-qualified ETF with positive 6M momentum. Allocation: 100% Cash.",
      )
      self.last_signal = sig
      self.current_symbol = None
      self.current_weight = Decimal("0.00")
      self.cash_weight = Decimal("1.00")
      self.active_stop_level = Decimal("0.00")
      return sig

    # Sort descending by 6-month return
    eligible.sort(key=lambda x: x["return_6m"], reverse=True)
    winner = eligible[0]
    symbol = winner["symbol"]

    # Calculate 20d volatility for winner
    vol_20d = self.calculate_volatility_20d_ann(history[symbol])
    if vol_20d > Decimal("0.00"):
      raw_weight = self.target_vol / vol_20d
      target_weight = min(Decimal("1.00"), raw_weight)
    else:
      target_weight = Decimal("0.00")

    sig = ETFRebalanceSignal(
        signal_date=sig_date,
        selected_symbol=symbol,
        target_weight=target_weight,
        realized_vol_20d_ann=vol_20d,
        momentum_score_6m=winner["return_6m"],
        is_trend_qualified=True,
        notes=f"Selected {symbol} (6M: {winner['return_6m']*100:.2f}%, Vol20d: {vol_20d*100:.2f}%). Target weight: {target_weight*100:.1f}%.",
    )
    prev_symbol = self.current_symbol
    self.last_signal = sig
    self.current_symbol = symbol
    self.current_weight = target_weight
    self.cash_weight = Decimal("1.00") - target_weight

    latest_price = history[symbol][-1]
    if prev_symbol != symbol or self.peak_price <= Decimal("0.00"):
      self.peak_price = latest_price
    elif latest_price > self.peak_price:
      self.peak_price = latest_price
    self.active_stop_level = self.peak_price * (Decimal("1.00") - self.trailing_stop_pct)
    return sig

  def check_trailing_stop(self, current_close: Decimal) -> bool:
    """Checks whether intra-month trailing stop has been breached."""
    if not self.current_symbol:
      return False
    if current_close > self.peak_price:
      self.peak_price = current_close
      self.active_stop_level = self.peak_price * (Decimal("1.00") - self.trailing_stop_pct)

    if current_close <= self.active_stop_level:
      # Breached! Exit position to cash
      self.current_symbol = None
      self.current_weight = Decimal("0.00")
      self.cash_weight = Decimal("1.00")
      self.peak_price = Decimal("0.00")
      self.active_stop_level = Decimal("0.00")
      return True
    return False

  def get_current_status(self) -> dict[str, Any]:
    """Returns read-only status dictionary for operational monitoring and API."""
    weights = {}
    if self.current_symbol:
      weights[self.current_symbol] = str(round(self.current_weight, 4))
    weights["CASH"] = str(round(self.cash_weight, 4))

    return {
        "strategy": "ETF_DUAL_MOMENTUM_PHASE_4",
        "mode": "PAPER_RESEARCH",
        "universe": list(ETFS),
        "target_annual_vol": str(self.target_vol),
        "trailing_stop_pct": str(self.trailing_stop_pct),
        "active_symbol": self.current_symbol,
        "target_weights": weights,
        "trailing_stop_level": str(round(self.active_stop_level, 2)) if self.active_stop_level > 0 else None,
        "peak_price_since_entry": str(round(self.peak_price, 2)) if self.peak_price > 0 else None,
        "last_signal": {
            "signal_date": self.last_signal.signal_date,
            "selected_symbol": self.last_signal.selected_symbol,
            "target_weight": str(round(self.last_signal.target_weight, 4)),
            "realized_vol_20d_ann": str(round(self.last_signal.realized_vol_20d_ann, 4)),
            "momentum_score_6m": str(round(self.last_signal.momentum_score_6m, 4)) if self.last_signal.momentum_score_6m is not None else None,
            "is_trend_qualified": self.last_signal.is_trend_qualified,
            "notes": self.last_signal.notes,
        } if self.last_signal else None,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
    }
