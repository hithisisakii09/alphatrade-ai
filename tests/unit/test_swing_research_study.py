"""CNC cost accuracy, causal daily signals, next-open fills and daily data validation."""
from datetime import date, timedelta
from decimal import Decimal as D

import httpx
import pytest

from scripts.download_daily_candles import DailyAngelAdapter, read_only_request, validate_daily, windows
from scripts.run_swing_research_study import (
    CNCCosts, Daily, entry_signal, holdout_gate, indicator_series, simulate, split_dates,
)


def daily_bars(n=230):
  return [Daily((date(2021, 1, 1) + timedelta(days=i)).isoformat(), D(100+i), D('100.5')+i,
                D('99.5')+i, D(100+i), D(1000)) for i in range(n)]


def test_daily_signals_ignore_future_ohlcv_and_exclude_today_from_donchian_high():
  bars = daily_bars()
  indicators = indicator_series(bars)
  assert entry_signal('donchian20', bars, indicators, 204)
  changed = bars[:205] + [Daily(b.day, D(9000), D(10000), D(8000), D(9500), D(1)) for b in bars[205:]]
  assert entry_signal('donchian20', changed, indicator_series(changed), 204)
  assert indicators['sma'][200][204] == indicator_series(changed)['sma'][200][204]
  # The first eligible signal cannot see the next day's open/high/low/close.
  assert not entry_signal('donchian20', bars, indicators, 203)


def test_next_day_open_fill_uses_prior_close_signal_only():
  bars = daily_bars()
  dates = [b.day for b in bars]
  result = simulate({'FIXTURE': bars}, bars, dates, dates[205:211], 'donchian20')
  assert result['trades']
  first = result['trades'][0]
  assert first['entry_date'] == dates[205]
  entry_price = bars[205].open
  assert first['gross_inr'] == (first['exit_costs']['raw_price'] - entry_price) * first['quantity']
  assert first['exit_date'] > first['entry_date']  # CNC requires an overnight hold


def test_cnc_delivery_stt_is_point_one_percent_on_both_legs():
  costs = CNCCosts(friction=False)
  buy = costs.leg('BUY', 10, D(1000))
  sell = costs.leg('SELL', 10, D(1000))
  assert buy['stt_inr'] == sell['stt_inr'] == D('10.00')
  assert buy['stamp_duty_inr'] == D('1.50') and sell['stamp_duty_inr'] == 0
  assert buy['dp_inr'] == 0 and sell['dp_inr'] == D('23.60')
  assert costs.leg('BUY', 1, D(100))['brokerage_inr'] == D(5)
  for side in ('BUY', 'SELL'):
    small = costs.leg(side, 1, D(100))
    assert small['total_fees_inr'] == small['brokerage_inr'] + small['statutory_taxes_inr'] + small['dp_inr']


def test_train_holdout_zero_date_overlap_with_warmup():
  dates = [(date(2021, 1, 1) + timedelta(days=i)).isoformat() for i in range(1200)]
  train, holdout = split_dates(dates)
  assert len(train) == 720 and len(holdout) == 480
  assert set(train).isdisjoint(holdout)
  assert max(train) < min(holdout)
  assert len(train[205:]) == 515


def test_daily_chunk_windows_are_inclusive_nonoverlapping_and_cover_leap_day():
  start, end = date(2023, 11, 21), date(2025, 11, 20)
  chunks = list(windows(start, end))
  expanded = [a + timedelta(days=i) for a, b in chunks for i in range((b-a).days+1)]
  assert len(expanded) == len(set(expanded)) == (end-start).days+1
  assert date(2024, 2, 29) in expanded


def test_daily_validation_flags_zero_values_duplicates_and_corporate_jump_without_adjustment():
  first = {'date': '2024-01-01', 'open': '100', 'high': '101', 'low': '99', 'close': '100', 'volume': '1000'}
  second = {**first, 'date': '2024-01-02', 'open': '50', 'high': '51', 'low': '49', 'close': '50'}
  rows = [first, second]
  original = [dict(row) for row in rows]
  audit = validate_daily(rows)
  assert len(audit['anomalies']) == 1 and rows == original
  assert validate_daily([first, first])['errors']
  assert validate_daily([{**first, 'volume': '0'}])['errors']
  assert not validate_daily([{**first, 'volume': '0'}], index=True)['errors']


def test_daily_adapter_requests_one_day_and_read_only_guard_blocks_order_endpoint():
  def respond(request):
    import json
    assert json.loads(request.content)['interval'] == 'ONE_DAY'
    return httpx.Response(200, json={'status': True, 'data': [['2025-01-02T00:00:00+05:30', 100, 101, 99, 100, 1000]]})
  provider = DailyAngelAdapter(api_key='fixture', client_code='fixture', jwt_token='fixture')
  provider._client.close()
  provider._client = httpx.Client(transport=httpx.MockTransport(respond), event_hooks={'request': [read_only_request]})
  try:
    bars = provider.fetch_daily('FIXTURE', '123', date(2025, 1, 1), date(2025, 1, 3))
    assert len(bars) == 1 and bars[0].interval_minutes == 1440
  finally:
    provider.close()
  with pytest.raises(RuntimeError, match='rejected'):
    read_only_request(httpx.Request('POST', 'https://apiconnect.angelone.in/rest/secure/angelbroking/order/v1/placeOrder'))


def test_swing_gate_checks_rebalance_sample_friction_and_benchmark():
  m = {'trades': 20, 'rebalance_periods': 24, 'profit_factor': D('1.35'), 'net_inr': D(31),
       'friction_inr': D(15), 'max_dd_pct': D(14), 'total_return_pct': D(20), 'sharpe': 1.2}
  benchmark = {'total_return_pct': D(15), 'sharpe': 1.0, 'max_dd_pct': D(20)}
  assert holdout_gate(m, benchmark, 'momentum126_skip5', True)['status'] == 'PASS'
  assert holdout_gate(m, benchmark, 'donchian20', True)['status'] == 'FAIL'
  assert holdout_gate({**m, 'net_inr': D(30)}, benchmark, 'momentum126_skip5', True)['status'] == 'FAIL'
