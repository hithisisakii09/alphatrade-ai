"""Read-only ONE_DAY Angel history acquisition; raw prices are never adjusted."""
import argparse
import csv
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import json
import logging
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx
from app.core.clock import to_ist
from app.core.config import _load_env_file
from app.core.execution_guard import assert_paper_mode
from app.data.providers import AngelSmartAPIDataProvider, ProviderDataError
from scripts.run_orb_ablation_study import digest, dump

D = Decimal
CANDLE_PATH = '/rest/secure/angelbroking/historical/v1/getCandleData'
SOURCES = {'history': 'https://smartapi.angelone.in/docs/Historical'}


def windows(start, end, days=365):
  if start > end or not 1 <= days <= 2000:
    raise ValueError('Invalid historical window')
  while start <= end:
    finish = min(end, start + timedelta(days=days - 1))
    yield start, finish
    start = finish + timedelta(days=1)


def read_only_request(request):
  if request.method != 'POST' or request.url.host != 'apiconnect.angelone.in' or request.url.path not in (
      CANDLE_PATH, '/rest/auth/angelbroking/user/v1/loginByPassword'):
    raise RuntimeError('Read-only history client rejected an endpoint')


class DailyAngelAdapter(AngelSmartAPIDataProvider):
  """Reuse the existing adapter's authentication, throttling and candle parser."""
  def fetch_daily(self, symbol, token, start, end):
    assert_paper_mode()
    payload = {'exchange': 'NSE', 'symboltoken': str(token), 'interval': 'ONE_DAY',
               'fromdate': start.isoformat() + ' 00:00', 'todate': end.isoformat() + ' 23:59'}
    for attempt in range(3):
      if not self.jwt_token:
        self.login()
      auth = self.jwt_token if self.jwt_token.startswith('Bearer ') else 'Bearer ' + self.jwt_token
      headers = {'Content-Type': 'application/json', 'Accept': 'application/json', 'X-UserType': 'USER',
                 'X-SourceID': 'WEB', 'X-ClientLocalIP': '127.0.0.1',
                 'X-ClientPublicIP': os.environ.get('ANGEL_CLIENT_PUBLIC_IP', '127.0.0.1'),
                 'X-MACAddress': os.environ.get('ANGEL_MAC_ADDRESS', '02:00:00:00:00:00'),
                 'X-PrivateKey': self.api_key or '', 'Authorization': auth}
      self._rate_limiter.wait()
      try:
        response = self._get_client().post(self.BASE_URL + CANDLE_PATH, json=payload, headers=headers)
        if response.status_code == 429:
          time.sleep(2 ** attempt)
          continue
        if response.status_code == 401:
          self.jwt_token = None
          continue
        response.raise_for_status()
        data = response.json()
        if not data.get('status'):
          if data.get('errorcode') == 'AG8001':
            self.jwt_token = None
            continue
          if attempt < 2:
            time.sleep(2 ** attempt)
            continue
          raise ProviderDataError('ONE_DAY provider returned unsuccessful status after retries')
        return [bar.model_copy(update={'interval_minutes': 1440})
                for bar in self.parse_angel_response(symbol, data.get('data') or [])]
      except (httpx.TransportError, httpx.HTTPStatusError):
        if attempt == 2:
          raise ProviderDataError('ONE_DAY transport/HTTP failure') from None
        time.sleep(2 ** attempt)
    raise ProviderDataError('ONE_DAY retries exhausted; empty response not assumed')


def validate_daily(rows, index=False):
  errors, anomalies = [], []
  previous = None
  for row in rows:
    try:
      day = date.fromisoformat(row['date'])
      values = {k: D(str(row[k])) for k in ('open', 'high', 'low', 'close', 'volume')}
    except (ValueError, InvalidOperation, KeyError):
      errors.append({'date': row.get('date'), 'issue': 'INVALID_DAILY_ROW'})
      continue
    if any(not v.is_finite() for v in values.values()):
      errors.append({'date': row['date'], 'issue': 'NON_FINITE_OHLCV'})
      continue
    if previous and day <= date.fromisoformat(previous['date']):
      errors.append({'date': row['date'], 'issue': 'NON_MONOTONIC_OR_DUPLICATE'})
    if any(not v.is_finite() or (v < 0 if k == 'volume' and index else v <= 0) for k, v in values.items()):
      errors.append({'date': row['date'], 'issue': 'NON_POSITIVE_OR_NON_FINITE_OHLCV'})
    if not values['low'] <= min(values['open'], values['close']) <= max(values['open'], values['close']) <= values['high']:
      errors.append({'date': row['date'], 'issue': 'INVALID_OHLC'})
    if previous and D(str(previous['close'])) > 0:
      jumps = {k: abs(values[k] / D(str(previous['close'])) - 1) for k in ('open', 'close')}
      if max(jumps.values()) > D('.35'):
        anomalies.append({'date': row['date'], 'previous_date': previous['date'],
                          'previous_close': str(previous['close']), 'open': str(row['open']), 'close': str(row['close']),
                          'max_jump_pct': str(max(jumps.values()) * 100), 'issue': 'CORPORATE_ACTION_OR_PRICE_JUMP_REQUIRES_REVIEW'})
    previous = row
  if not rows:
    errors.append({'issue': 'NO_DATA'})
  return {'rows': len(rows), 'start': rows[0]['date'] if rows else None, 'end': rows[-1]['date'] if rows else None,
          'errors': errors, 'anomalies': anomalies, 'status': 'FAIL' if errors else ('REVIEW_REQUIRED' if anomalies else 'CLEAN'),
          'index_zero_volume_exemption': index}


def read_daily(path):
  with path.open(encoding='utf-8-sig', newline='') as stream:
    return list(csv.DictReader(stream))


def main(argv=None):
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument('--start-date', type=date.fromisoformat, default=date(2021, 11, 21))
  parser.add_argument('--end-date', type=date.fromisoformat, default=date(2026, 11, 20))
  parser.add_argument('--output-dir', type=Path, default=ROOT / 'data/historical_daily')
  parser.add_argument('--include-nifty', action='store_true')
  parser.add_argument('--chunk-days', type=int, default=2000)
  args = parser.parse_args(argv)
  _load_env_file()
  assert_paper_mode()
  required = ('ANGEL_API_KEY', 'ANGEL_CLIENT_CODE', 'ANGEL_PASSWORD', 'ANGEL_TOTP_SECRET')
  missing = [key for key in required if not os.environ.get(key)]
  if missing:
    print('MISSING_CREDENTIALS: ' + ', '.join(missing))
    return 2
  config = json.loads((ROOT / 'config/instruments.json').read_text())
  universe = {s: str(v['token']) for s, v in config.items() if v['exchange'] == 'NSE' and v['tradingsymbol'].endswith('-EQ')}
  if args.include_nifty:
    universe['NIFTY50'] = '99926000'
  args.output_dir.mkdir(parents=True, exist_ok=True)
  manifest_path = args.output_dir / 'daily_download_manifest.json'
  manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {'symbols': {}}
  manifest.update({'requested_start': str(args.start_date), 'requested_end': str(args.end_date),
                   'interval': 'ONE_DAY', 'sources': SOURCES, 'corporate_action_adjustment': 'NO_LOCAL_ADJUSTMENT; PROVIDER_ADJUSTMENT_STATUS_UNVERIFIED'})
  logging.disable(logging.CRITICAL)
  provider = DailyAngelAdapter()
  provider._client.close()
  provider._client = httpx.Client(timeout=25, event_hooks={'request': [read_only_request]})
  try:
    for symbol, token in sorted(universe.items()):
      path = args.output_dir / (symbol + '_1d.csv')
      old = manifest['symbols'].get(symbol, {})
      if path.exists() and old.get('sha256') == digest(path) and old.get('requested_start') == str(args.start_date) and old.get('requested_end') == str(args.end_date) and not old.get('download_errors'):
        print(f'{symbol}: cached verified raw CSV ({old.get("rows", 0)} rows)', flush=True)
        continue
      rows, failures = [], []
      for start, end in windows(args.start_date, args.end_date, args.chunk_days):
        try:
          bars = provider.fetch_daily(symbol, token, start, end)
          for bar in bars:
            day = to_ist(bar.timestamp_utc).date()
            if not start <= day <= end:
              raise ValueError('Provider returned a date outside its requested chunk')
            rows.append({'symbol': symbol, 'date': day.isoformat(), 'timestamp_utc': bar.timestamp_utc.isoformat(),
                         **{k: str(getattr(bar, k)) for k in ('open', 'high', 'low', 'close', 'volume')}})
        except Exception as exc:
          failures.append({'start': str(start), 'end': str(end), 'error_type': type(exc).__name__})
      # Keep provider order; validation flags disorder/duplicates instead of silently sorting/deduplicating.
      with path.open('w', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=['symbol', 'date', 'timestamp_utc', 'open', 'high', 'low', 'close', 'volume'])
        writer.writeheader()
        writer.writerows(rows)
      audit = validate_daily(rows, index=symbol == 'NIFTY50')
      audit.update({'sha256': digest(path), 'token': token, 'requested_start': str(args.start_date),
                    'requested_end': str(args.end_date), 'download_errors': failures})
      manifest['symbols'][symbol] = audit
      dump(manifest_path, manifest)
      print(f'{symbol}: {len(rows)} rows; {audit["status"]}; acquisition_errors={len(failures)}', flush=True)
  finally:
    provider.close()
  dump(manifest_path, manifest)
  return 1 if any(v.get('errors') or v.get('download_errors') or v.get('anomalies') for v in manifest['symbols'].values()) else 0


if __name__ == '__main__':
  raise SystemExit(main())
