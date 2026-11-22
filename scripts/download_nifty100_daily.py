"""Read-only PAPER downloader for the current NIFTY 100 survivor universe.

Raw candles are never adjusted, interpolated, or overwritten after validation.
"""
import argparse
import csv
from datetime import date
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx
from app.core.config import _load_env_file
from app.core.clock import to_ist
from app.core.execution_guard import assert_paper_mode
from scripts.download_daily_candles import DailyAngelAdapter, read_only_request, validate_daily, windows
from scripts.run_orb_ablation_study import digest, dump

MASTER_URL = 'https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json'
CONSTITUENTS_URL = 'https://www.niftyindices.com/IndexConstituent/ind_nifty100list.csv'
REQUIRED = ('ANGEL_API_KEY', 'ANGEL_CLIENT_CODE', 'ANGEL_PASSWORD', 'ANGEL_TOTP_SECRET')


def resolve(master, symbols):
  """Return exact NSE EQ mappings, reporting absent/ambiguous symbols fail-closed."""
  index = {}
  for row in master:
    if row.get('exch_seg') == 'NSE' and str(row.get('symbol', '')).endswith('-EQ'):
      index.setdefault(str(row['symbol'])[:-3], []).append(row)
  resolved, excluded = {}, {}
  for symbol in sorted(set(symbols)):
    rows = index.get(symbol, [])
    if len(rows) == 1:
      resolved[symbol] = str(rows[0]['token'])
    else:
      excluded[symbol] = 'MISSING_OR_AMBIGUOUS_NSE_EQ_TOKEN'
  return resolved, excluded


def main(argv=None):
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument('--start-date', type=date.fromisoformat, default=date(2021, 11, 21))
  parser.add_argument('--end-date', type=date.fromisoformat, default=date(2026, 11, 20))
  parser.add_argument('--output-dir', type=Path, default=ROOT / 'data/historical_daily_nifty100')
  parser.add_argument('--constituents-url', default=CONSTITUENTS_URL)
  parser.add_argument('--master-url', default=MASTER_URL)
  args = parser.parse_args(argv)
  _load_env_file(); assert_paper_mode()
  missing = [key for key in REQUIRED if not os.environ.get(key)]
  if missing:
    print('MISSING_CREDENTIALS: ' + ', '.join(missing)); return 2
  response = httpx.get(args.constituents_url, timeout=30, headers={'User-Agent': 'alphatrade-ai research/1.0'})
  response.raise_for_status()
  symbols = [row['Symbol'].strip().upper() for row in csv.DictReader(response.text.splitlines()) if row.get('Series') == 'EQ']
  master_response = httpx.get(args.master_url, timeout=60); master_response.raise_for_status()
  universe, excluded = resolve(master_response.json(), symbols)
  universe['NIFTY50'] = '99926000'
  args.output_dir.mkdir(parents=True, exist_ok=True)
  manifest = {'status': 'IN_PROGRESS', 'requested_start': str(args.start_date), 'requested_end': str(args.end_date),
      'constituents_source': args.constituents_url, 'master_source': args.master_url, 'requested_constituents': len(symbols),
      'survivorship_bias': 'CURRENT constituent list only; not point-in-time membership. Do not interpret as a historical investable universe.',
      'excluded': excluded, 'symbols': {}}
  provider = DailyAngelAdapter(); provider._client.close()
  provider._client = httpx.Client(timeout=30, event_hooks={'request': [read_only_request]})
  try:
    for symbol, token in universe.items():
      rows, failures = [], []
      for start, end in windows(args.start_date, args.end_date, 2000):
        try:
          for bar in provider.fetch_daily(symbol, token, start, end):
            rows.append({'symbol': symbol, 'date': to_ist(bar.timestamp_utc).date().isoformat(),
              'timestamp_utc': bar.timestamp_utc.isoformat(), 'open': str(bar.open), 'high': str(bar.high),
              'low': str(bar.low), 'close': str(bar.close), 'volume': str(bar.volume)})
        except Exception as exc:
          failures.append({'type': type(exc).__name__, 'start': str(start), 'end': str(end)})
      path = args.output_dir / f'{symbol}_1d.csv'
      with path.open('w', newline='', encoding='utf-8') as stream:
        writer = csv.DictWriter(stream, fieldnames=['symbol','date','timestamp_utc','open','high','low','close','volume'])
        writer.writeheader(); writer.writerows(rows)
      audit = validate_daily(rows, index=symbol == 'NIFTY50'); audit.update({'token': token, 'sha256': digest(path), 'download_errors': failures})
      if audit['status'] != 'CLEAN' or failures or audit['rows'] < 1000:
        manifest['excluded'][symbol] = 'VALIDATION_OR_TRUNCATION: ' + audit['status']
      manifest['symbols'][symbol] = audit; dump(args.output_dir / 'nifty100_download_manifest.json', manifest)
      print(f'{symbol}: {audit["rows"]} {audit["status"]}', flush=True)
  finally:
    provider.close()
  manifest['status'] = 'COMPLETE'; dump(args.output_dir / 'nifty100_download_manifest.json', manifest)
  return 1 if manifest['excluded'] else 0


if __name__ == '__main__':
  raise SystemExit(main())
