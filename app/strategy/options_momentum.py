"""High-Velocity NIFTY Index Options Momentum Strategy.

Executes systematic Opening Range Breakout (ORB) on NIFTY 50 index options,
selecting optimal OTM Call/Put contracts, managing asymmetric risk-to-reward
with automated trailing profit locks and strict EOD liquidation.
"""

from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal
import logging
from typing import Literal

from app.core.clock import to_ist
from app.core.money import round_to_tick
from app.data.option_chain import AngelOptionChainResolver, OptionContract
from app.execution.gateway import BrokerOrderRequest

logger = logging.getLogger(__name__)


@dataclass
class OptionPositionTracker:
  """Tracks an active option position, trailing stop, and profit milestones."""
  position_id: str
  symbol: str
  token: str
  option_type: Literal["CE", "PE"]
  strike: Decimal
  expiry: str
  quantity: int  # e.g. 65 shares (1 lot)
  entry_price: Decimal
  entry_time: datetime
  status: Literal["OPEN", "CLOSED"] = "OPEN"
  exit_price: Decimal | None = None
  exit_time: datetime | None = None
  exit_reason: str | None = None
  realized_pnl: Decimal = Decimal("0.00")

  # Dynamic Risk Bounds
  initial_stop_price: Decimal = Decimal("0.00")
  current_stop_price: Decimal = Decimal("0.00")
  target_price_1: Decimal = Decimal("0.00")
  trailing_activation_price: Decimal = Decimal("0.00")
  trailing_activated: bool = False
  highest_price_since_entry: Decimal = Decimal("0.00")

  def __post_init__(self):
    if self.initial_stop_price == Decimal("0.00"):
      # Hard stop loss: -25% of premium
      self.initial_stop_price = round_to_tick(self.entry_price * Decimal("0.75"), Decimal("0.05"))
      self.current_stop_price = self.initial_stop_price
    if self.target_price_1 == Decimal("0.00"):
      # Target 1: +50% of premium (+₹250+ on 1 lot)
      self.target_price_1 = round_to_tick(self.entry_price * Decimal("1.50"), Decimal("0.05"))
    if self.trailing_activation_price == Decimal("0.00"):
      # Trailing activates at +30% profit
      self.trailing_activation_price = round_to_tick(self.entry_price * Decimal("1.30"), Decimal("0.05"))
    if self.highest_price_since_entry == Decimal("0.00"):
      self.highest_price_since_entry = self.entry_price

  def update_mark_price(self, current_price: Decimal) -> None:
    """Updates peak tracking and ratchets trailing stop."""
    if current_price > self.highest_price_since_entry:
      self.highest_price_since_entry = current_price

    # Check trailing activation
    if not self.trailing_activated and current_price >= self.trailing_activation_price:
      self.trailing_activated = True
      # Move stop immediately to breakeven (entry price)
      self.current_stop_price = max(self.current_stop_price, self.entry_price)
      logger.info(
          "NIFTY Option Trailing Activated for %s at Rs.%.2f. Stop moved to Breakeven (Rs.%.2f)",
          self.symbol, current_price, self.entry_price,
      )

    # If trailing is active, trail 10% below peak (+30%..+49%) and tighten to 5% below peak at +50%+
    if self.trailing_activated:
      trail_multiplier = (
          Decimal("0.95")
          if self.highest_price_since_entry >= self.target_price_1
          else Decimal("0.90")
      )
      trail_stop = round_to_tick(self.highest_price_since_entry * trail_multiplier, Decimal("0.05"))
      if trail_stop > self.current_stop_price:
        self.current_stop_price = trail_stop
        logger.info(
            "NIFTY Option Stop Ratcheted Higher for %s: Rs.%.2f (Peak: Rs.%.2f)",
            self.symbol, self.current_stop_price, self.highest_price_since_entry,
        )

  def check_exit_trigger(self, current_price: Decimal, current_time_ist: time) -> str | None:
    """Evaluates whether current price or time mandates an immediate exit."""
    # 1. Mandatory 15:10 IST EOD auto-liquidation
    if current_time_ist >= time(15, 10):
      return "EOD_FORCED_LIQUIDATION_1510"

    # 2. Hard or Trailing Stop Loss Hit
    if current_price <= self.current_stop_price:
      if self.trailing_activated:
        return "TRAILING_PROFIT_STOP_HIT"
      return "INITIAL_STOP_LOSS_HIT"

    # 3. Super Target Hit (+100% gain)
    super_target = round_to_tick(self.entry_price * Decimal("2.00"), Decimal("0.05"))
    if current_price >= super_target:
      return "SUPER_TARGET_100PCT_GAIN_HIT"

    return None


class NiftyOptionsMomentumEngine:
  """Systematic Intraday NIFTY Options Breakout Trading Engine."""

  COMPOUNDING_CAP_INR = Decimal("20000.00")
  MIN_OPTION_PREMIUM_INR = Decimal("3.00")
  MAX_OPTION_PREMIUM_INR = Decimal("50.00")

  def __init__(
      self,
      resolver: AngelOptionChainResolver | None = None,
      max_daily_trades: int = 2,
      max_risk_per_trade_inr: Decimal = Decimal("200.00"),
      max_budget_per_trade_inr: Decimal = Decimal("850.00"),
  ):
    self.resolver = resolver or AngelOptionChainResolver()
    self.max_daily_trades = max_daily_trades
    self.max_risk_per_trade_inr = max_risk_per_trade_inr
    self.max_budget_per_trade_inr = max_budget_per_trade_inr

    # Opening Range State
    self.orb_high: Decimal | None = None
    self.orb_low: Decimal | None = None
    self.orb_formed: bool = False

    # Daily Session Tracking
    self.session_trades_count: int = 0
    self.session_realized_pnl: Decimal = Decimal("0.00")
    self.morning_budget_inr: Decimal | None = None
    self.last_trade_won: bool | None = None
    self.active_position: OptionPositionTracker | None = None
    self.trade_history: list[OptionPositionTracker] = []

  @classmethod
  def compute_compounding_budget(cls, available_cash: Decimal) -> tuple[Decimal, Decimal]:
    """Caps active trading budget at Rs. 20,000 and returns (trading_budget, surplus_above_cap)."""
    safe_cash = max(Decimal("0.00"), available_cash)
    trading_budget = min(safe_cash, cls.COMPOUNDING_CAP_INR).quantize(Decimal("0.01"))
    surplus = max(Decimal("0.00"), safe_cash - cls.COMPOUNDING_CAP_INR).quantize(Decimal("0.01"))
    return trading_budget, surplus

  @staticmethod
  def compute_target_lots(trading_budget: Decimal, option_ltp: Decimal, lot_size: int) -> int:
    """Computes integer lot count fitting inside 90% of trading_budget."""
    if trading_budget <= Decimal("0") or option_ltp <= Decimal("0") or lot_size <= 0:
      return 0
    usable_cash = trading_budget * Decimal("0.90")
    cost_per_lot = option_ltp * Decimal(lot_size)
    return int(usable_cash // cost_per_lot)

  @staticmethod
  def is_high_momentum_window(current_time_ist: time) -> bool:
    """Allows entries only in 09:30-11:15 and 13:30-14:30 IST, avoiding lunchtime chop."""
    morning_window = time(9, 30) <= current_time_ist < time(11, 15)
    afternoon_window = time(13, 30) <= current_time_ist < time(14, 30)
    return morning_window or afternoon_window

  def can_open_new_trade(self, current_time_ist: time) -> tuple[bool, str | None]:
    """Checks daily trade count, win-gated 2nd trade, +50%/-25% circuit breakers, and time window."""
    if self.active_position is not None:
      return False, "POSITION_ALREADY_OPEN"
    if self.session_trades_count >= self.max_daily_trades:
      return False, "MAX_DAILY_TRADES_REACHED"
    if self.last_trade_won is False:
      return False, "TRADE_1_LOSS_DAILY_STOP"
    if self.morning_budget_inr is not None and self.morning_budget_inr > Decimal("0"):
      if self.session_realized_pnl >= (self.morning_budget_inr * Decimal("0.50")):
        return False, "DAILY_PROFIT_TARGET_50PCT_HIT"
      if self.session_realized_pnl <= -(self.morning_budget_inr * Decimal("0.25")):
        return False, "DAILY_LOSS_LIMIT_25PCT_HIT"
    if not self.is_high_momentum_window(current_time_ist):
      return False, "OUTSIDE_MOMENTUM_WINDOW"
    return True, None

  def update_opening_range(self, candles: list[dict]) -> bool:
    """Computes ORB high and low only after the full 09:15-09:29 IST window is present."""
    orb_by_minute: dict[tuple[int, int], dict] = {}
    for c in candles:
      ts_ist = to_ist(c["timestamp_utc"])
      t = ts_ist.time()
      if time(9, 15) <= t < time(9, 30):
        orb_by_minute[(t.hour, t.minute)] = c

    # Require the complete 15-minute opening range (all 15 bars including 09:29 IST)
    if len(orb_by_minute) < 15 or (9, 29) not in orb_by_minute:
      return False

    orb_candles = list(orb_by_minute.values())
    self.orb_high = max(Decimal(str(c["high"])) for c in orb_candles)
    self.orb_low = min(Decimal(str(c["low"])) for c in orb_candles)
    self.orb_formed = True
    logger.info("NIFTY ORB Formed: High=Rs.%.2f, Low=Rs.%.2f (15/15 bars)", self.orb_high, self.orb_low)
    return True

  def evaluate_breakout(
      self,
      current_spot_price: Decimal,
      current_candle_close: Decimal,
      current_rvol: float,
      current_time_utc: datetime,
      option_ltp: Decimal | None = None,
      available_cash: Decimal | None = None,
      regime_label: str | None = None,
      is_expiry_day: bool = False,
      spread_pct: Decimal | None = None,
      estimated_roundtrip_fee_inr: Decimal | None = None,
  ) -> BrokerOrderRequest | None:
    """Evaluates 1-minute candle breakout against NIFTY ORB boundaries."""
    # Gates: Already in trade, max daily trades exceeded, or ORB not formed
    if self.active_position is not None:
      return None
    if self.session_trades_count >= self.max_daily_trades:
      return None
    if not self.orb_formed or self.orb_high is None or self.orb_low is None:
      return None

    # HMM Regime Gate: block entries in CHOPPY / SIDEWAYS regimes
    if regime_label is not None and regime_label.strip().upper() in ("CHOPPY", "SIDEWAYS"):
      logger.info("Options entry blocked by regime filter: %s", regime_label)
      return None

    current_time_ist = to_ist(current_time_utc).time()
    # Expiry-Day Theta Guard: block new option buyer entries after 13:30 IST
    if is_expiry_day and current_time_ist >= time(13, 30):
      logger.info("Options entry blocked by expiry-day theta guard at %s IST.", current_time_ist)
      return None

    # Bid-ask spread width gate (<= 1.5% of option LTP)
    if spread_pct is not None and spread_pct > Decimal("0.015"):
      logger.info("Options entry blocked: spread_pct=%s exceeds 1.5%% cap.", spread_pct)
      return None

    allowed, _ = self.can_open_new_trade(current_time_ist)
    if not allowed:
      return None

    # Check Relative Volume (RVOL) filter
    if current_rvol < 1.15:
      return None

    signal_direction: Literal["CE", "PE"] | None = None

    # Bullish Breakout
    if current_candle_close > self.orb_high:
      signal_direction = "CE"
    # Bearish Breakdown
    elif current_candle_close < self.orb_low:
      signal_direction = "PE"

    if not signal_direction:
      return None

    # High-delta strike selection when budget supports >= 20k (ATM 0 -> 1-OTM)
    target_offset = 0 if (available_cash is not None and available_cash >= Decimal("20000.00")) else 1
    contract = self.resolver.resolve_strike(
        underlying="NIFTY",
        option_type=signal_direction,
        spot_price=float(current_spot_price),
        offset_strikes=target_offset,
    )
    if not contract and target_offset == 0:
      contract = self.resolver.resolve_strike(
          underlying="NIFTY",
          option_type=signal_direction,
          spot_price=float(current_spot_price),
          offset_strikes=1,
      )
    if not contract:
      logger.warning("No valid NIFTY %s option contract found.", signal_direction)
      return None

    order_qty = contract.lotsize
    order_price: Decimal | None = None
    if option_ltp is not None:
      if option_ltp < self.MIN_OPTION_PREMIUM_INR or option_ltp > self.MAX_OPTION_PREMIUM_INR:
        logger.info("Option LTP %s outside [%s, %s] bounds.", option_ltp, self.MIN_OPTION_PREMIUM_INR, self.MAX_OPTION_PREMIUM_INR)
        return None
      risk_capped_budget = self.max_risk_per_trade_inr * Decimal("4")
      effective_budget = min(self.max_budget_per_trade_inr, risk_capped_budget)
      if available_cash is not None:
        effective_budget = min(effective_budget, available_cash)
      lots = self.compute_target_lots(effective_budget, option_ltp, contract.lotsize)
      if lots <= 0:
        logger.info("Insufficient budget %s for %s @ %s (lot=%d).", effective_budget, contract.symbol, option_ltp, contract.lotsize)
        return None
      order_qty = lots * contract.lotsize
      order_price = option_ltp
      if estimated_roundtrip_fee_inr is not None and order_price > Decimal("0") and order_qty > 0:
        notional = order_price * Decimal(order_qty)
        if (estimated_roundtrip_fee_inr / notional) > Decimal("0.015"):
          logger.info(
              "Options entry blocked: round-trip fee %s exceeds 1.5%% of notional %s.",
              estimated_roundtrip_fee_inr,
              notional,
          )
          return None

    logger.info(
        "NIFTY %s Breakout Detected @ Spot Rs.%.2f. Selected Contract: %s (Token: %s, Qty: %d)",
        signal_direction, current_spot_price, contract.symbol, contract.token, order_qty,
    )

    # Build order request
    order_req = BrokerOrderRequest(
        symbol=contract.symbol,
        side="BUY",
        quantity=order_qty,
        order_type="MARKET",
        price=order_price,
        exchange="NFO",
        symbol_token=contract.token,
        product_type="INTRADAY",
        tag=f"NIFTY_OPT_ORB_{signal_direction}",
    )
    return order_req

  def on_order_filled(
      self,
      contract: OptionContract,
      fill_price: Decimal,
      fill_quantity: int,
      fill_time_utc: datetime,
  ) -> OptionPositionTracker:
    """Initializes tracking for a filled option order."""
    pos = OptionPositionTracker(
        position_id=f"NOPT_{fill_time_utc.strftime('%H%M%S')}_{contract.symbol}",
        symbol=contract.symbol,
        token=contract.token,
        option_type=contract.option_type,  # type: ignore[arg-type]
        strike=contract.strike,
        expiry=contract.expiry,
        quantity=fill_quantity,
        entry_price=fill_price,
        entry_time=fill_time_utc,
    )
    self.active_position = pos
    self.session_trades_count += 1
    logger.info(
        "NIFTY Option Position Opened: %s | Qty: %d @ Rs.%.2f | Stop: Rs.%.2f | Target: Rs.%.2f",
        pos.symbol, pos.quantity, pos.entry_price, pos.current_stop_price, pos.target_price_1,
    )
    return pos

  def on_position_closed(
      self,
      exit_price: Decimal,
      exit_reason: str,
      exit_time_utc: datetime,
  ) -> OptionPositionTracker | None:
    """Closes and records an active option trade."""
    pos = self.active_position
    if not pos:
      return None

    pos.status = "CLOSED"
    pos.exit_price = exit_price
    pos.exit_reason = exit_reason
    pos.exit_time = exit_time_utc
    pos.realized_pnl = round_to_tick((exit_price - pos.entry_price) * Decimal(pos.quantity), Decimal("0.05"))

    self.session_realized_pnl += pos.realized_pnl
    self.last_trade_won = pos.realized_pnl > Decimal("0.00")
    self.trade_history.append(pos)
    self.active_position = None

    logger.info(
        "NIFTY Option Position Closed: %s | Exit: Rs.%.2f (%s) | PnL: Rs.%.2f",
        pos.symbol, exit_price, exit_reason, pos.realized_pnl,
    )
    return pos
