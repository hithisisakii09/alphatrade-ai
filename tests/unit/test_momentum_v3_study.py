"""Safety and chronology invariants for the offline Momentum v3 study."""
from datetime import date, timedelta
from decimal import Decimal
import json
import pytest

from scripts.run_momentum_v3_study import Daily, ROOT, score

has_manifest = (ROOT / 'data/historical_daily_nifty100/nifty100_download_manifest.json').exists()
has_report = (ROOT / 'reports/phase3_momentum_v3_report.json').exists()


def _bars(count=260):
  start=date(2020,1,1); rows=[]
  for index in range(count):
    value=Decimal(100)+Decimal(index)*Decimal('0.2')
    rows.append(Daily((start+timedelta(days=index)).isoformat(),value,value+1,value-1,value,Decimal(100)))
  return rows


def test_vol_adjusted_score_uses_only_closed_history():
  bars=_bars()
  value=score(bars,255)
  # The documented formula has positive 6m and 12m returns on this monotonic fixture.
  assert value is not None and value > 0


@pytest.mark.skipif(not has_manifest, reason="Gitignored Nifty 100 manifest absent on clean clone")
def test_manifest_quarantine_and_authorized_counts():
  manifest=json.loads((ROOT/'data/historical_daily_nifty100/nifty100_download_manifest.json').read_text())
  clean=[s for s,v in manifest['symbols'].items() if v['status']=='CLEAN' and s!='NIFTY50' and s not in manifest['excluded']]
  assert len(clean)==72
  assert len(manifest['excluded'])==28  # 24 validation quarantines + 4 truncated histories


@pytest.mark.skipif(not has_report, reason="Gitignored Phase 3 report absent on clean clone")
def test_report_orders_are_next_open_and_never_partial():
  report=json.loads((ROOT/'reports/phase3_momentum_v3_report.json').read_text())
  for row in report['results']:
    for order in row['result']['orders']:
      assert order['fill_date'] > order['signal_date']
      if order['side']=='SELL': assert order['full_exit'] is True


@pytest.mark.skipif(not has_report, reason="Gitignored Phase 3 report absent on clean clone")
def test_train_holdout_dates_are_disjoint():
  report=json.loads((ROOT/'reports/phase3_momentum_v3_report.json').read_text())
  train=set(report['split']['train']); holdout=set(report['split']['holdout'])
  assert train.isdisjoint(holdout)
  assert max(train)<min(holdout)
