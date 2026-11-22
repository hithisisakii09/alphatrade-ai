"""Causal signals, matched controls, conservative passive fills and signed accounting."""
from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from app.core.clock import ist_datetime
from app.data.models import CandleBar
from scripts.run_mean_reversion_study import (
    MINUTE, SETUPS, Signal, chronological_split, choose_setups, forward_diagnostic,
    go_gate, passive_fill, signal_events, simulate,
)


def make_bars(day=5):
  start = ist_datetime(2026, 1, day, 9, 15)
  return [CandleBar(symbol='ITC', timestamp_utc=start + timedelta(minutes=i), open=D(100),
                    high=D('100.2'), low=D('99.8'), close=D(100), volume=1000, source='UNIT_TEST') for i in range(375)]


def changed(bar, **prices):
  return bar.model_copy(update={key: D(str(value)) for key, value in prices.items()})


@pytest.mark.parametrize('side', [1, -1])
def test_trap_requires_closed_confirmation_and_is_future_prefix_invariant(side):
  bars = make_bars()
  if side == -1:
    bars[15] = changed(bars[15], open=100, high='101.2', low=100, close=101)
    bars[16] = changed(bars[16], open=101, high=101, low=100, close='100.1')
  else:
    bars[15] = changed(bars[15], open=100, high=100, low='98.8', close=99)
    bars[16] = changed(bars[16], open=99, high=100, low=99, close='99.9')
  before = signal_events(bars, D(100), D('.05'), bars[16].timestamp_utc)
  assert not [e for e in before if e.setup == 'trap_fade']
  now = bars[16].timestamp_utc + MINUTE
  events = signal_events(bars, D(100), D('.05'), now)
  traps = [e for e in events if e.setup == 'trap_fade']
  assert len(traps) == 1 and traps[0].side == side and traps[0].known_at == now
  future = bars[:17] + [changed(b, open=900, high=999, low=800, close=900) for b in bars[17:]]
  assert signal_events(future, D(100), D('.05'), now) == events
  assert signal_events(bars[:17], D(100), D('.05'), now) == events


def test_trap_return_after_three_bars_is_not_a_confirmation():
  bars = make_bars()
  for i in range(15, 19):
    bars[i] = changed(bars[i], high=102, low=100, close=101)
  bars[19] = changed(bars[19], open=101, high=101, low=100, close='100.1')
  assert not [e for e in signal_events(bars, D(100), D('.05'), bars[19].timestamp_utc + MINUTE) if e.setup == 'trap_fade']


@pytest.mark.parametrize('side', [1, -1])
def test_vwap_stretch_needs_reversal_close_and_supports_both_directions(side):
  bars = make_bars()
  if side == -1:
    bars[30] = changed(bars[30], open=100, high='102.2', low='101.8', close=102)
    bars[31] = changed(bars[31], open=102, high=102, low='101.4', close='101.5')
  else:
    bars[30] = changed(bars[30], open=100, high='98.2', low='97.8', close=98)
    bars[31] = changed(bars[31], open=98, high='98.6', low=98, close='98.5')
  first = signal_events(bars, D(100), D('.05'), bars[31].timestamp_utc)
  assert not [e for e in first if e.setup.startswith('vwap')]
  events = signal_events(bars, D(100), D('.05'), bars[31].timestamp_utc + MINUTE)
  assert {(e.setup, e.side) for e in events if e.setup.startswith('vwap')} == {('vwap_1_5', side), ('vwap_2_0', side)}


@pytest.mark.parametrize('side', [1, -1])
def test_passive_fill_requires_subsequent_closed_bar_strict_trade_through(side):
  bars = make_bars()
  event = Signal('trap_fade', 'ITC', '2026-01-05', 30, bars[30].timestamp_utc + MINUTE, side, D(100), D(99), D(101))
  touch = changed(bars[31], low=100, high=100)
  through = changed(bars[31], low='99.99', high='100.01')
  assert not passive_fill(event, touch, D(100), touch.timestamp_utc + MINUTE)
  assert passive_fill(event, through, D(100), through.timestamp_utc + MINUTE)
  assert not passive_fill(event, bars[30], D(100), bars[30].timestamp_utc + MINUTE)
  assert not passive_fill(event, through, D(100), through.timestamp_utc)


def test_train_holdout_dates_have_zero_overlap_and_stable_boundary():
  dates = [(date(2025, 11, 21) + timedelta(days=i)).isoformat() for i in range(170)]
  train, holdout = chronological_split(dates)
  assert len(train) == 102 and len(holdout) == 68
  assert not set(train) & set(holdout)
  assert max(train) < min(holdout)


@pytest.mark.parametrize('side', [1, -1])
def test_controls_match_symbol_minute_and_direction_excluding_event_date(side):
  first, second = make_bars(5), make_bars(6)
  first = [changed(b, high=103, close=101) for b in first]
  second = [changed(b, high=103, close=102) for b in second]
  event = Signal('trap_fade', 'ITC', '2026-01-05', 30, first[30].timestamp_utc + MINUTE, side, D(101), D(99), D(102))
  diagnostic = forward_diagnostic({'ITC': {'2026-01-05': first, '2026-01-06': second}},
                                  ['2026-01-05', '2026-01-06'], [event])
  m = diagnostic['trap_fade']['Combined']['30m']
  assert m['raw_bps'] == side * 100
  assert m['control_bps'] == side * 200
  assert m['excess_bps'] == -side * 100


@pytest.mark.parametrize('side', [1, -1])
@pytest.mark.parametrize('mode', ['MARKET', 'PASSIVE'])
def test_long_short_cash_bridge_and_passive_entry_preserves_statutory_fees(side, mode):
  bars = make_bars()
  if side == 1:
    bars[32] = changed(bars[32], high='101.2', close=101)
  else:
    bars[32] = changed(bars[32], low='98.8', close=99)
  event = Signal('trap_fade', 'ITC', '2026-01-05', 30, bars[30].timestamp_utc + MINUTE,
                 side, D(100), D(99 if side == 1 else 101), D(101 if side == 1 else 99))
  result = simulate({'ITC': {'2026-01-05': bars}}, ['2026-01-05'], [event], 'trap_fade', 'NANO_5K', mode, ('ITC',))
  assert result['metrics']['trades'] == 1
  trade = result['trades'][0]
  assert trade['gross_inr'] - trade['friction_inr'] == trade['net_inr']
  assert trade['exit_reason'] == 'TARGET'
  assert trade['entry_costs']['side'] == ('BUY' if side == 1 else 'SELL')
  assert trade['exit_costs']['side'] == ('SELL' if side == 1 else 'BUY')
  assert trade['entry_costs']['total_fees_inr'] > 0 and trade['exit_costs']['slippage_cost_inr'] > 0
  if mode == 'PASSIVE':
    assert trade['entry_costs']['spread_cost_inr'] == trade['entry_costs']['slippage_cost_inr'] == 0
  else:
    assert trade['entry_costs']['spread_cost_inr'] > 0


def test_go_requires_edge_covering_twice_actual_friction_and_breadth():
  m = {'gross_bps': D(40), 'friction_bps': D(20), 'gross_inr': D(4), 'friction_inr': D(2),
       'profit_factor': D('1.25'), 'net_inr': D(2), 'winners': 5, 'losers': 3, 'max_dd_pct': D(1)}
  assert go_gate(m, True, D('1.5'))['status'] == 'GO_MEAN_REVERSION'
  assert go_gate({**m, 'gross_bps': D('39.9')}, True, D('1.5'))['status'] == 'PIVOT_TO_SWING'
  assert go_gate(m, False, D('1.5'))['status'] == 'PIVOT_TO_SWING'
  assert go_gate({**m, 'winners': 4}, True, D('1.5'))['status'] == 'PIVOT_TO_SWING'


@pytest.mark.parametrize('side', [1, -1])
def test_ambiguous_entry_bar_uses_stop_and_never_optimistic_target(side):
  bars = make_bars()
  bars[31] = changed(bars[31], low=98, high=102)
  event = Signal('trap_fade', 'ITC', '2026-01-05', 30, bars[30].timestamp_utc + MINUTE,
                 side, D(100), D(99 if side == 1 else 101), D(101 if side == 1 else 99))
  result = simulate({'ITC': {'2026-01-05': bars}}, ['2026-01-05'], [event], 'trap_fade', 'NANO_5K', 'PASSIVE', ('ITC',))
  assert result['trades'][0]['exit_reason'] == 'STOP'
  assert result['trades'][0]['net_inr'] < 0


@pytest.mark.parametrize('side', [1, -1])
def test_touch_only_passive_order_expires_with_no_fill_or_fees(side):
  bars = [changed(b, high=100, low=100) for b in make_bars()]
  event = Signal('trap_fade', 'ITC', '2026-01-05', 30, bars[30].timestamp_utc + MINUTE,
                 side, D(100), D(99 if side == 1 else 101), D(101 if side == 1 else 99))
  # A later trade-through after the three-bar lifetime must not revive the order.
  bars[34] = changed(bars[34], high=102, low=98)
  result = simulate({'ITC': {'2026-01-05': bars}}, ['2026-01-05'], [event], 'trap_fade', 'NANO_5K', 'PASSIVE', ('ITC',))
  assert result['metrics']['submitted_orders'] == 1
  assert result['metrics']['filled_orders'] == 0
  assert result['metrics']['total_net_inr'] == 0 and not result['trades']


def test_train_selection_chooses_at_most_one_vwap_threshold():
  diagnostic = {}
  for i, setup in enumerate(SETUPS):
    m = {'events': 100, 'raw_bps': D(5), 'excess_bps': D(i + 1), 'positive_symbols': 5}
    diagnostic[setup] = {side: {'30m': m} for side in ('LONG', 'SHORT', 'Combined')}
  selected, qualified = choose_setups(diagnostic)
  assert all(qualified.values())
  assert selected == ['opening_drive', 'vwap_2_0']
