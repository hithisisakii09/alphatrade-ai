"""Chronology, accounting, portfolio and selection safeguards for offline ablations."""
from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from scripts.run_orb_ablation_study import (
    SYMBOLS, WARMUP, Variant, chronological_split, config_for, holdout_gate,
    improves, metrics, simulate, time_bucket,
)


def test_train_holdout_has_zero_date_overlap():
  dates = [(date(2025, 11, 21) + timedelta(days=i)).isoformat() for i in range(170)]
  train, holdout = chronological_split(list(reversed(dates)) + dates[:3])
  assert len(train) == 102 and len(holdout) == 68
  assert set(train).isdisjoint(holdout)
  assert max(train) < min(holdout)
  assert train + holdout == dates
  assert len(train[WARMUP:]) == 82


def test_split_requires_real_warmup_and_holdout():
  with pytest.raises(ValueError, match='Insufficient'):
    chronological_split(['2026-01-01', '2026-01-02'])


def test_ablation_does_not_mutate_baseline_configuration():
  baseline = config_for('NANO_5K', Variant('baseline', {}, {}))
  changed = config_for('NANO_5K', Variant('trial', {'require_vwap_volatility_cap': True},
                                        {'activation_R': '1', 'drop_R': '0.5'}))
  again = config_for('NANO_5K', Variant('baseline', {}, {}))
  assert baseline == again
  assert not baseline.strategy.require_vwap_volatility_cap
  assert changed.strategy.require_vwap_volatility_cap
  assert changed.strategy.risk_profiles['NANO_5K'].trailing_activation_pct == D('0.05')


def test_holdout_bar_is_strict_and_uses_portfolio_drawdown():
  m = {'trades': 100, 'profit_factor': D('1.25'), 'net_expectancy': D('1'), 'max_dd_pct': D('1.5')}
  assert holdout_gate(m, D('1.5'))['status'] == 'PASS'
  for key, value in [('trades', 99), ('profit_factor', D('1.249')), ('net_expectancy', D('0')),
                     ('max_dd_pct', D('1.501'))]:
    assert holdout_gate({**m, key: value}, D('1.5'))['status'] == 'FAIL'


def test_train_selection_rejects_trade_count_collapse():
  baseline = {'trades': 100, 'profit_factor': D('.5'), 'net_expectancy': D('-1')}
  candidate = {'trades': 49, 'profit_factor': D('2'), 'net_expectancy': D('10')}
  assert not improves(candidate, baseline)
  assert improves({**candidate, 'trades': 50}, baseline)


def test_cost_bridge_and_equity_drawdown():
  trade = {'symbol': SYMBOLS[0], 'net': D('-2'), 'raw_gross': D('5'),
           'spread': D('1'), 'slippage': D('1'), 'brokerage': D('2'),
           'statutory': D('3'), 'rounding': D('0')}
  m = metrics([trade], D('100'), [D('100'), D('95'), D('98')])
  assert m['raw_gross'] - sum(m[k] for k in ('spread', 'slippage', 'brokerage', 'statutory', 'rounding')) == m['net']
  assert m['max_dd_pct'] == 5
  assert m['losers'] == 1 and m['flat_symbols'] == 7


@pytest.mark.parametrize('stamp,bucket', [
    ('2026-01-01T04:59:00+00:00', '09:30-10:30'),
    ('2026-01-01T05:00:00+00:00', '10:30-12:00'),
    ('2026-01-01T06:30:00+00:00', '12:00-14:30'),
])
def test_entry_buckets_use_ist_boundaries(stamp, bucket):
  assert time_bucket(stamp) == bucket


@pytest.mark.parametrize('price', [D('1000'), D('100.104')])
@pytest.mark.parametrize('use_regime', [False, True])
def test_shared_portfolio_reserves_pending_slots_and_costs(monkeypatch, price, use_regime):
  from datetime import timedelta
  from types import SimpleNamespace
  from app.core.clock import ist_datetime
  from app.data.models import CandleBar
  from app.market.indicators import compute_opening_range
  from app.strategy.orb.engine import ORBStrategyEngine
  day = '2026-01-05'
  sessions = {s: {day: [CandleBar(symbol=s, timestamp_utc=ist_datetime(2026, 1, 5, 9, 15) + timedelta(minutes=i),
                 open=price, high=price + 1, low=price - 1, close=price, volume=1000,
                 source='UNIT_TEST') for i in range(375)]} for s in SYMBOLS}
  def snapshot(symbol, day):
    bars = sessions[symbol][day]
    return {19: {'bar_5m': bars[19], 'orb_state': compute_opening_range(bars[:15]),
                 'vwap': D('1000'), 'rvol': D('2'), 'estimated_spread_pct': D('.0005'),
                 'prev_daily_close': price, 'atr': None}}
  monkeypatch.setattr(ORBStrategyEngine, 'evaluate_5m_bar', lambda *a, **kw: SimpleNamespace(triggered=True))
  regime_calls = []
  def regime(*args):
    regime_calls.append(args)
    return None
  features = SimpleNamespace(sessions=sessions, session=snapshot, regime=regime)
  result = simulate(features, [day], 'NANO_5K', Variant('trial', {'require_regime_filter': use_regime}, {}))
  assert result['metrics']['trades'] == 1  # shared max_open_positions=1, not eight sleeves
  trade = result['trades'][0]
  assert trade['symbol'] == SYMBOLS[0]
  assert trade['entry'].startswith('2026-01-05T04:05:00')  # next-minute open, 09:35 IST
  assert trade['exit_reason'] == 'EOD_FORCED_LIQUIDATION_1500'
  assert trade['raw_gross'] == 0 and trade['net'] < 0
  assert trade['raw_gross'] - sum(trade[k] for k in ('spread', 'slippage', 'brokerage', 'statutory', 'rounding')) == trade['net']
  assert sum(n for reason, n in result['rejections'].items() if reason.endswith('MAX_OPEN_POSITIONS_REACHED')) == 7
  assert len(regime_calls) == (1 if use_regime else 0)
