"""Targeted tests for PAPER-only F&O (OPTIONS_MOMENTUM) below Rs. 20,000."""
from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock

from app.core.clock import ist_datetime
from app.core.config import load_app_config
from app.services.capital_router import CapitalTierRouter
from app.services.daily_runner import ScheduledDailyRunner
from app.services.runner_options import run_options_tick


def test_micro_under_5k_enables_options_momentum_paper_only_and_blocks_live(monkeypatch):
  monkeypatch.setenv("ALPHATRADE_FNO_PAPER_ONLY", "false")
  router = CapitalTierRouter()
  decision = router.evaluate_and_lock(Decimal("4977.78"), now_utc=ist_datetime(2026, 12, 24, 9, 10))
  assert decision.tier_name == "MICRO_UNDER_5K"
  assert "OPTIONS_MOMENTUM" in decision.enabled_strategies
  assert decision.fno_paper_only is True
  assert decision.max_option_notional_pct == Decimal("0.25")
  assert decision.high_delta_options_allowed is False


def test_builder_5k_20k_enables_options_momentum_paper_only_and_blocks_live(monkeypatch):
  monkeypatch.setenv("ALPHATRADE_FNO_PAPER_ONLY", "false")
  router = CapitalTierRouter()
  decision = router.evaluate_and_lock(Decimal("12000.00"), now_utc=ist_datetime(2026, 12, 24, 9, 10))
  assert decision.tier_name == "BUILDER_5K_20K"
  assert "OPTIONS_MOMENTUM" in decision.enabled_strategies
  assert decision.fno_paper_only is True
  assert decision.max_option_notional_pct == Decimal("0.25")
  assert decision.high_delta_options_allowed is False


def test_growth_20k_unlocks_full_multi_strategy_and_respects_env_override(monkeypatch):
  monkeypatch.setenv("ALPHATRADE_FNO_PAPER_ONLY", "false")
  router = CapitalTierRouter()
  decision = router.evaluate_and_lock(Decimal("25000.00"), now_utc=ist_datetime(2026, 12, 24, 9, 10))
  assert decision.tier_name == "GROWTH_20K"
  assert "OPTIONS_MOMENTUM" in decision.enabled_strategies
  assert "META_ENSEMBLE" in decision.enabled_strategies
  assert "VWAP_REVERSION" in decision.enabled_strategies
  assert decision.fno_paper_only is False
  assert decision.high_delta_options_allowed is True


def test_runner_options_hard_blocks_live_gateway_under_20k_even_if_env_false(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_FNO_PAPER_ONLY", "false")
  db_url = f"sqlite:///{tmp_path / 'fno_guard.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="NANO_5K", database_url=db_url)
  runner = ScheduledDailyRunner(config=cfg, database_url=db_url, enable_intraday_poll=False)
  runner.options_engine = MagicMock(orb_formed=True, orb_high=Decimal("25500"), orb_low=Decimal("25400"))
  runner.options_resolver = MagicMock()
  runner.live_gateway = MagicMock(fno_paper_mode_only=False)

  t_now = ist_datetime(2026, 12, 24, 10, 0)
  runner.capital_router.evaluate_and_lock(Decimal("4977.78"), now_utc=t_now)
  res_micro = run_options_tick(runner, now_utc=t_now)
  assert res_micro["status"] == "FNO_BLOCKED_BY_CAPITAL_TIER"
  assert res_micro["tier"] == "MICRO_UNDER_5K"

  runner.capital_router.evaluate_and_lock(Decimal("12000.00"), now_utc=t_now, force_recompute=True)
  res_builder = run_options_tick(runner, now_utc=t_now)
  assert res_builder["status"] == "FNO_BLOCKED_BY_CAPITAL_TIER"
  assert res_builder["tier"] == "BUILDER_5K_20K"
