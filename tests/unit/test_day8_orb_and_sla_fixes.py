"""Regression tests for Day 8 premature NIFTY ORB lock and SLA warning instrumentation."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from app.core.clock import ist_datetime
from app.strategy.options_momentum import NiftyOptionsMomentumEngine


def _orb_bars(count: int, late_high: Decimal = Decimal("25468.40")):
  open_utc = ist_datetime(2026, 12, 30, 9, 15)
  bars = []
  for i in range(count):
    hi = Decimal("25445.05") if i == 5 else Decimal("25380.00")
    if i >= 13:  # 09:28 / 09:29 IST peak
      hi = late_high
    bars.append({
        "timestamp_utc": open_utc + timedelta(minutes=i),
        "high": hi,
        "low": Decimal("25285.80") if i == 2 else Decimal("25310.00"),
    })
  return bars


def test_orb_does_not_lock_prematurely_at_12_bars():
  engine = NiftyOptionsMomentumEngine()
  formed = engine.update_opening_range(_orb_bars(12))
  assert formed is False
  assert engine.orb_formed is False
  assert engine.orb_high is None
  assert engine.orb_low is None


def test_orb_locks_on_full_15_bars_and_captures_0929_peak_deterministically():
  full_bars = _orb_bars(15, late_high=Decimal("25468.40"))
  eng1 = NiftyOptionsMomentumEngine()
  assert eng1.update_opening_range(full_bars) is True
  assert eng1.orb_formed is True
  assert eng1.orb_high == Decimal("25468.40")
  assert eng1.orb_low == Decimal("25285.80")

  # Restart re-hydration produces identical ORB boundaries
  eng2 = NiftyOptionsMomentumEngine()
  assert eng2.update_opening_range(full_bars) is True
  assert eng2.orb_high == eng1.orb_high
  assert eng2.orb_low == eng1.orb_low


def test_sla_warning_includes_iso_ist_timestamp_and_phase_timings():
  src = (Path(__file__).resolve().parents[2] / "app" / "services" / "runner_equity.py").read_text(encoding="utf-8")
  assert "[%s] Intraday tick compute exceeded 500ms internal SLA:" in src
  assert "loop=%.2f ms db_snap=%.2f ms other=%.2f ms" in src
  assert "dt_ist.isoformat()" in src
