"""Capital-Tiered Strategy Router: locks daily strategy eligibility based on available cash."""

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import logging
import os
from typing import Any

from app.core.clock import to_ist
from app.core.money import to_decimal

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CapitalTierDecision:
  """Locked session-level strategy allocation and safety gates for a capital tier."""

  tier_name: str
  session_date: str
  available_cash_inr: Decimal
  enabled_strategies: tuple[str, ...]
  fno_paper_only: bool
  max_fee_to_notional_pct: Decimal
  exclude_midday_chop: bool
  high_delta_options_allowed: bool
  stat_arb_allowed: bool
  max_option_notional_pct: Decimal
  locked_at_utc: str

  def to_dict(self) -> dict[str, Any]:
    return {
        "tier_name": self.tier_name,
        "session_date": self.session_date,
        "available_cash_inr": str(self.available_cash_inr),
        "enabled_strategies": list(self.enabled_strategies),
        "fno_paper_only": self.fno_paper_only,
        "max_fee_to_notional_pct": str(self.max_fee_to_notional_pct),
        "exclude_midday_chop": self.exclude_midday_chop,
        "high_delta_options_allowed": self.high_delta_options_allowed,
        "stat_arb_allowed": self.stat_arb_allowed,
        "max_option_notional_pct": str(self.max_option_notional_pct),
        "locked_at_utc": self.locked_at_utc,
    }


class CapitalTierRouter:
  """Evaluates wallet available_cash once per session at 09:10 IST and locks the tier."""

  def __init__(self, worm_logger: Any = None):
    self.worm_logger = worm_logger
    self._locked_by_session: dict[str, CapitalTierDecision] = {}

  def get_active_tier(self, session_date: str | None = None) -> CapitalTierDecision | None:
    if session_date is not None:
      return self._locked_by_session.get(session_date)
    if not self._locked_by_session:
      return None
    latest_date = sorted(self._locked_by_session.keys())[-1]
    return self._locked_by_session[latest_date]

  def evaluate_and_lock(
      self,
      available_cash_inr: Decimal,
      now_utc: datetime | None = None,
      force_recompute: bool = False,
  ) -> CapitalTierDecision:
    ts = now_utc or datetime.now(timezone.utc)
    session_date = to_ist(ts).strftime("%Y-%m-%d")
    if not force_recompute and session_date in self._locked_by_session:
      return self._locked_by_session[session_date]

    cash = to_decimal(available_cash_inr)
    fno_override_live = os.environ.get("ALPHATRADE_FNO_PAPER_ONLY", "true").strip().lower() == "false"

    if cash < Decimal("5000.00"):
      decision = CapitalTierDecision(
          tier_name="MICRO_UNDER_5K",
          session_date=session_date,
          available_cash_inr=cash,
          enabled_strategies=("ORB_V2", "ETF_DUAL_MOMENTUM", "OPTIONS_MOMENTUM"),
          fno_paper_only=True,
          max_fee_to_notional_pct=Decimal("0.0200"),
          exclude_midday_chop=True,
          high_delta_options_allowed=False,
          stat_arb_allowed=False,
          max_option_notional_pct=Decimal("0.25"),
          locked_at_utc=ts.isoformat(),
      )
    elif cash < Decimal("20000.00"):
      decision = CapitalTierDecision(
          tier_name="BUILDER_5K_20K",
          session_date=session_date,
          available_cash_inr=cash,
          enabled_strategies=("ORB_V2", "VWAP_REVERSION", "ETF_DUAL_MOMENTUM", "OPTIONS_MOMENTUM"),
          fno_paper_only=True,
          max_fee_to_notional_pct=Decimal("0.0200"),
          exclude_midday_chop=True,
          high_delta_options_allowed=False,
          stat_arb_allowed=False,
          max_option_notional_pct=Decimal("0.25"),
          locked_at_utc=ts.isoformat(),
      )
    elif cash < Decimal("50000.00"):
      decision = CapitalTierDecision(
          tier_name="GROWTH_20K",
          session_date=session_date,
          available_cash_inr=cash,
          enabled_strategies=("ORB_V2", "VWAP_REVERSION", "ETF_DUAL_MOMENTUM", "META_ENSEMBLE", "OPTIONS_MOMENTUM"),
          fno_paper_only=not fno_override_live,
          max_fee_to_notional_pct=Decimal("0.0150"),
          exclude_midday_chop=True,
          high_delta_options_allowed=True,
          stat_arb_allowed=False,
          max_option_notional_pct=Decimal("0.25"),
          locked_at_utc=ts.isoformat(),
      )
    else:
      decision = CapitalTierDecision(
          tier_name="FULL_SUITE_50K",
          session_date=session_date,
          available_cash_inr=cash,
          enabled_strategies=(
              "ORB_V2",
              "VWAP_REVERSION",
              "ETF_DUAL_MOMENTUM",
              "META_ENSEMBLE",
              "STAT_ARB",
              "OPTIONS_MOMENTUM",
          ),
          fno_paper_only=not fno_override_live,
          max_fee_to_notional_pct=Decimal("0.0150"),
          exclude_midday_chop=False,
          high_delta_options_allowed=True,
          stat_arb_allowed=True,
          max_option_notional_pct=Decimal("0.25"),
          locked_at_utc=ts.isoformat(),
      )

    self._locked_by_session[session_date] = decision
    logger.info(
        "CapitalTierRouter locked tier=%s for %s (cash=Rs. %s, fno_paper_only=%s, strategies=%s)",
        decision.tier_name,
        session_date,
        cash,
        decision.fno_paper_only,
        ",".join(decision.enabled_strategies),
    )

    if self.worm_logger is not None:
      try:
        self.worm_logger.append_entry(
            event_type="CAPITAL_TIER_LOCKED",
            cl_ord_id=f"TIER_{session_date}",
            symbol=decision.tier_name,
            side="INFO",
            quantity=0,
            price=cash,
            custom_timestamp_utc=ts,
        )
      except Exception as exc:
        logger.warning("Failed to log capital tier to WORM logger: %s", exc)

    return decision
