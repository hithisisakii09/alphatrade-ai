"""Invariant coverage for the frozen, offline Momentum v2 study."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from scripts.run_momentum_v2_study import VARIANTS, simulate
from scripts.run_swing_research_study import Daily, split_dates


D = Decimal


def _bars(symbol_offset: int, count: int = 270) -> list[Daily]:
  """Deterministic rising bars that permit the 200-session warmup."""
  rows = []
  start = date(2024, 1, 1)
  for index in range(count):
    price = D(100 + symbol_offset) + D(index) * D('0.25')
    rows.append(Daily(
        day=(start + timedelta(days=index)).isoformat(), open=price, high=price + 1,
        low=price - 1, close=price + D('0.10'), volume=D(1000),
    ))
  return rows


def _fixture():
  data = {f'S{index:02d}': _bars(index) for index in range(12)}
  nifty = _bars(50)
  dates = [bar.day for bar in nifty]
  return data, nifty, dates, dates[205:]


def test_no_trim_variants_emit_full_position_sells_only():
  data, nifty, dates, evaluation = _fixture()

  for variant in (item for item in VARIANTS if not item.partial_trims):
    result = simulate(data, nifty, dates, evaluation, variant)
    sells = [order for order in result['orders'] if order['side'] == 'SELL']
    assert sells
    assert all(order['full_exit'] for order in sells)
    assert result['metrics']['partial_trims'] == 0


def test_orders_use_previous_close_signal_and_next_open_fill():
  data, nifty, dates, evaluation = _fixture()
  result = simulate(data, nifty, dates, evaluation, VARIANTS[1])
  order_dates = {day: index for index, day in enumerate(dates)}

  assert result['orders']
  assert all(order_dates[order['fill_date']] == order_dates[order['signal_date']] + 1
             for order in result['orders'])


def test_train_holdout_split_has_zero_date_overlap():
  start = date(2021, 1, 1)
  dates = [(start + timedelta(days=index)).isoformat() for index in range(1300)]
  train, holdout = split_dates(dates)

  assert set(train).isdisjoint(holdout)
  assert max(train) < min(holdout)
