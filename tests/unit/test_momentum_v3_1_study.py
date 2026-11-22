"""Regression coverage for Momentum v3.1 benchmark and execution invariants."""
import json
from scripts.run_momentum_v3_1_study import ROOT


def _report():
  return json.loads((ROOT/'reports/phase3_momentum_v3_1_report.json').read_text())


def test_buy_hold_benchmarks_do_not_churn_mid_period():
  rows=_report()['results']
  for split in ('train','holdout'):
    nifty=next(x for x in rows if x['variant']=='NIFTY50_BH' and x['split']==split)
    equal=next(x for x in rows if x['variant']=='EW72_BH' and x['split']==split)
    assert nifty['result']['metrics']['full_exits']==1
    assert equal['result']['metrics']['full_exits']<=72


def test_all_study_sells_are_full_and_next_open():
  for row in _report()['results']:
    for order in row['result']['orders']:
      assert order['fill_date']>order['signal_date']
      if order['side']=='SELL': assert order['full_exit'] is True


def test_authorized_freeze_and_quarantine_counts():
  report=_report()
  assert report['split']['common_sessions']==1235
  assert len(report['audit']['quarantined'])==24
  assert len(report['audit']['truncated'])==4
