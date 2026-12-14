"""Statistical Arbitrage / Pairs Spread Reversion Sub-Strategy (Milestone M27).

Tracks normalized price ratio spread z-scores across cointegrated liquid constituent pairs
(e.g., HDFCBANK vs ICICIBANK, TCS vs INFY).
"""

from datetime import time
from decimal import Decimal
import math
from typing import Any
import uuid

from app.core.clock import to_ist
from app.core.execution_guard import assert_safe_execution_mode
from app.core.money import round_price, to_decimal
from app.data.models import CandleBar
from app.market.regime import MarketRegime, RegimeState
from app.strategy.ensemble.base import (
    AbstractAlphaStrategy,
    EnsembleSignal,
    StrategyType,
)


class PairsSpreadReversionStrategy(AbstractAlphaStrategy):
  """Statistical Arbitrage pairs strategy evaluating relative spread z-scores."""

  def __init__(
      self,
      strategy_id: str = "STAT_ARB_PAIRS_V1",
      z_threshold: Decimal = Decimal("2.0"),
      lookback_window: int = 30,
  ):
    super().__init__(strategy_id=strategy_id, strategy_type=StrategyType.STAT_ARB)
    self.z_threshold = z_threshold
    self.lookback_window = lookback_window

    # Canonical correlated liquid pairs (NSE Cash)
    self.pairs: dict[str, str] = {
        "HDFCBANK": "ICICIBANK",
        "ICICIBANK": "HDFCBANK",
        "TCS": "INFY",
        "INFY": "TCS",
    }

  def compute_spread_zscore(
      self,
      bars_a: list[CandleBar],
      bars_b: list[CandleBar],
  ) -> tuple[Decimal, Decimal, Decimal]:
    """Computes price ratio z-score between two aligned price series.
    
    Returns:
      (latest_zscore, rolling_mean, rolling_std)
    """
    map_b = {b.timestamp_utc: b.close for b in bars_b}
    aligned: list[tuple[float, float]] = []
    for bar_a in sorted(bars_a, key=lambda b: b.timestamp_utc):
      if bar_a.timestamp_utc in map_b:
        p_a = float(bar_a.close)
        p_b = float(map_b[bar_a.timestamp_utc])
        if p_b > 0:
          aligned.append((p_a, p_b))

    windowed = aligned[-self.lookback_window :]
    if len(windowed) < 10:
      return Decimal("0.00"), Decimal("0.00"), Decimal("0.00")

    ratios: list[float] = [p_a / p_b for p_a, p_b in windowed]

    if len(ratios) < 10:
      return Decimal("0.00"), Decimal("0.00"), Decimal("0.00")

    mean_r = sum(ratios) / len(ratios)
    variance = sum((r - mean_r) ** 2 for r in ratios) / len(ratios)
    std_r = math.sqrt(variance) if variance > 0 else 0.0

    if std_r <= 1e-6:
      return Decimal("0.00"), to_decimal(Decimal(str(round(mean_r, 4)))), Decimal("0.00")

    curr_ratio = ratios[-1]
    z = (curr_ratio - mean_r) / std_r

    return (
        to_decimal(Decimal(str(round(z, 4)))),
        to_decimal(Decimal(str(round(mean_r, 4)))),
        to_decimal(Decimal(str(round(std_r, 4)))),
    )

  def evaluate(
      self,
      symbol: str,
      session_bars: list[CandleBar],
      regime_state: RegimeState | None = None,
      **kwargs: Any,
  ) -> list[EnsembleSignal]:
    assert_safe_execution_mode()
    pair_symbol = self.pairs.get(symbol)
    if not pair_symbol:
      return []

    pair_bars = kwargs.get("pair_bars")
    if not pair_bars or len(pair_bars) < 10 or len(session_bars) < 10:
      return []

    latest_bar = session_bars[-1]
    ist_t = to_ist(latest_bar.timestamp_utc).time()
    if ist_t < time(9, 30) or ist_t >= time(14, 30):
      return []

    z_score, mean_ratio, std_ratio = self.compute_spread_zscore(session_bars, pair_bars)
    if z_score > -self.z_threshold and z_score < self.z_threshold:
      return []

    ref_p = latest_bar.close
    map_b = {b.timestamp_utc: b.close for b in pair_bars}
    p_b_curr = map_b.get(latest_bar.timestamp_utc, pair_bars[-1].close)
    hedge_ratio = round_price(ref_p / p_b_curr) if p_b_curr > Decimal("0") else Decimal("1.0000")

    side = "BUY" if z_score <= -self.z_threshold else "SELL"
    if side == "BUY":
      if std_ratio > Decimal("0") and p_b_curr > Decimal("0"):
        stop_loss_p = round_price(max(Decimal("0.01"), ref_p - (Decimal("3") * std_ratio * p_b_curr)))
      else:
        stop_loss_p = round_price(ref_p * Decimal("0.9850"))
      if mean_ratio > Decimal("0") and p_b_curr > Decimal("0"):
        mean_target = round_price(mean_ratio * p_b_curr)
        target_p = mean_target if mean_target > ref_p else round_price(ref_p * Decimal("1.0250"))
      else:
        target_p = round_price(ref_p * Decimal("1.0250"))
    else:
      if std_ratio > Decimal("0") and p_b_curr > Decimal("0"):
        stop_loss_p = round_price(ref_p + (Decimal("3") * std_ratio * p_b_curr))
      else:
        stop_loss_p = round_price(ref_p * Decimal("1.0150"))
      if mean_ratio > Decimal("0") and p_b_curr > Decimal("0"):
        mean_target = round_price(mean_ratio * p_b_curr)
        target_p = mean_target if mean_target < ref_p else round_price(ref_p * Decimal("0.9750"))
      else:
        target_p = round_price(ref_p * Decimal("0.9750"))

    base_conf = Decimal("0.65")
    if regime_state:
      # Stat arb carries highest weight during volatile or neutral regimes
      if regime_state.regime in (MarketRegime.BEAR, MarketRegime.NEUTRAL):
        base_conf += Decimal("0.20")
    confidence = min(Decimal("0.90"), base_conf)

    sig = EnsembleSignal(
        signal_id=f"SIG_STATARB_{symbol}_{uuid.uuid4().hex[:8]}",
        strategy_id=self.strategy_id,
        strategy_type=self.strategy_type,
        symbol=symbol,
        side=side,
        reference_price=ref_p,
        stop_loss_price=stop_loss_p,
        target_price=target_p,
        timestamp_utc=latest_bar.timestamp_utc,
        confidence=confidence,
        metadata={
            "pair_symbol": pair_symbol,
            "hedge_ratio": str(hedge_ratio),
            "z_score": str(z_score),
            "mean_ratio": str(mean_ratio),
            "std_ratio": str(std_ratio),
            "regime": regime_state.regime.value if regime_state else "UNKNOWN",
        },
    )
    return [sig]
