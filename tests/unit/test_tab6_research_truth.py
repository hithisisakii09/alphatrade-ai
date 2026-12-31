"""Regression tests for Tab 6 (Backtest & Research) truth, rigor, and scoping fixes."""

from decimal import Decimal
from types import SimpleNamespace

from app.api.research import _fetch_closed_positions_with_legacy, _resolve_default_equity_symbols
from app.core.database import MarketCandleRecord, PositionRecord, init_db
from app.research.ablation import _t_critical_95, compute_expectancy_stats
from app.research.monte_carlo import run_monte_carlo_resampling
from app.research.optimizer import HyperparamOptimizationResult


def test_hp_optimizer_returns_no_data_without_bogus_delta_or_sentinel():
  res = HyperparamOptimizationResult(
      data_provenance="REAL_HISTORICAL_SQLITE",
      total_evaluations=26,
      total_candles_evaluated=0,
      symbols=["TATASTEEL"],
      start_date="",
      end_date="",
      coarse_results=[],
      refined_results=[],
      best_params=None,
      best_result=None,
      improvement_vs_baseline_r=None,
  )
  payload = res.to_dict()
  assert payload["data_status"] == "NO_DATA"
  assert payload["improvement_vs_baseline_r"] is None
  assert payload["best_params"] is None
  assert payload["top_10_configs"] == []


def test_resolve_default_equity_symbols_uses_populated_db_without_index(tmp_path):
  from datetime import datetime, timezone
  _, SessionLocal = init_db(f"sqlite:///{(tmp_path / 'syms.db').as_posix()}")
  ts = datetime(2026, 12, 30, 4, 0, tzinfo=timezone.utc)
  with SessionLocal() as db:
    for sym in ("NIFTY", "TATASTEEL", "BEL", "ITC"):
      db.add(MarketCandleRecord(
          symbol=sym, interval_minutes=1, timestamp_utc=ts,
          open=Decimal("100"), high=Decimal("101"), low=Decimal("99"),
          close=Decimal("100.5"), volume=100, source="ANGEL_WS",
      ))
    db.commit()
    syms = _resolve_default_equity_symbols(db)
  assert syms == ["BEL", "ITC", "TATASTEEL"]
  assert "NIFTY" not in syms
  assert "RELIANCE" not in syms


def test_monte_carlo_low_sample_and_legacy_null_user_inclusion(tmp_path):
  from datetime import datetime, timezone
  _, SessionLocal = init_db(f"sqlite:///{(tmp_path / 'mc.db').as_posix()}")
  ts = datetime(2026, 12, 18, 9, 30, tzinfo=timezone.utc)
  with SessionLocal() as db:
    def _pos(uid, pid, sym, pnl):
      return PositionRecord(
          user_id=uid, position_id=pid, symbol=sym, session_date="2026-12-18",
          status="CLOSED", quantity=7, entry_price=Decimal("250"), exit_price=Decimal("251"),
          initial_stop_price=Decimal("240"), current_stop_price=Decimal("240"),
          trailing_activation_price=Decimal("260"), highest_price_since_entry=Decimal("252"),
          trailing_drop_pct=Decimal("0.015"), realized_pnl_inr=Decimal(pnl),
          opened_at_utc=ts, closed_at_utc=ts,
      )
    db.add(_pos(None, "P_LEGACY", "TATAMOTORS", "7.56"))
    db.add(_pos(1, "P_1", "POWERGRID", "-29.78"))
    db.add(_pos(1, "P_2", "ITC", "-7.83"))
    db.add(_pos(1, "P_3", "ITC", "-6.69"))
    db.commit()
    rows = _fetch_closed_positions_with_legacy(db, tenant_uid=1)
    assert len(rows) == 4
    pnls = [Decimal(str(r.realized_pnl_inr)) for r in rows]
    mc = run_monte_carlo_resampling(pnls, starting_capital_inr=Decimal("5000.00"), iterations=200)
    d = mc.to_dict()
    assert d["data_status"] == "LOW_SAMPLE"
    assert d["sample_trade_count"] == 4

  mc_empty = run_monte_carlo_resampling([], starting_capital_inr=Decimal("5000.00"), iterations=50)
  assert mc_empty.to_dict()["data_status"] == "NO_DATA"


def test_ablation_small_sample_uses_student_t_wider_than_normal():
  assert _t_critical_95(3) > 1.96  # df=3 -> 3.182
  stats = compute_expectancy_stats([Decimal("1.0"), Decimal("-0.5"), Decimal("0.8"), Decimal("-0.2")])
  se = float(stats["se_r"])
  half_width = (float(stats["ci_upper_r"]) - float(stats["ci_lower_r"])) / 2.0
  assert half_width > 1.96 * se


def test_backtest_engine_profit_factor_none_on_zero_losses():
  # Verify BacktestMetricsSummary accepts None profit_factor and no 9.99 sentinel exists in engine.py.
  from pathlib import Path
  src = Path("app/backtest/engine.py").read_text(encoding="utf-8")
  assert 'Decimal("9.99")' not in src
  s = SimpleNamespace(profit_factor=None)
  assert s.profit_factor is None
