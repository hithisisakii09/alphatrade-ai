"""Offline, frozen-rule CNC swing research. Raw daily prices and intraday configs stay unchanged."""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
import json
import math
from pathlib import Path
import statistics
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.config import CostProfileConfig
from app.core.execution_guard import assert_paper_mode
from app.core.money import round_paise
from app.execution.costs import NSECostEngine
from scripts.download_daily_candles import read_daily, validate_daily
from scripts.run_orb_ablation_study import digest, dump

D = Decimal
ARCHETYPES = ('trend_pullback', 'donchian20', 'momentum126_skip5')
SOURCES = {
    'stt_stamp_sebi': 'https://www.nseindia.com/static/invest/first-time-investor-sebi-turnover-fees-stt-other-levies',
    'exchange_ipft': 'https://nsearchives.nseindia.com/content/circulars/FA73061.pdf',
    'brokerage': 'https://www.angelone.in/support/charges-and-cashbacks/brokerage-charges',
    'dp': 'https://www.angelone.in/support/charges-and-cashbacks/dp-charges',
}
RULES = {
    'trend_pullback': 'close>SMA20>SMA50>SMA200; SMA200 rising versus 5 sessions ago; 3 declining closes; exit close>SMA5 at next open or prior-close 2.5 ATR14 trailing stop',
    'donchian20': 'close above prior 20-day HIGH (today excluded), above SMA200; prior-close 2.5 ATR14 trailing stop',
    'momentum126_skip5': 'rank close[t-5]/close[t-131]-1; positive momentum and above SMA200; top5; target equal 16% NAV weights, rebalance every10 common sessions including retained-share trims/adds',
    'regime': 'all new allocations require actual prior-day NIFTY50 close>SMA200; NIFTY absence blocks evaluation',
    'portfolio': '100000 cash; max5 holdings; max80% deployed; 0.5% current-equity entry stop-risk for ATR strategies; no leverage; whole shares; NANO is feasibility only',
    'timing': 'signals only prior daily close; fills at next session open; stops from prior close only, gap-before-touch priority; no stop on entry day (minimum overnight CNC hold); final date open liquidation predeclared',
    'selection': 'three predeclared archetypes, no tuning; select Train PF>=1, positive expectancy and >=20 closed exits (or >=12 invested rebalance periods); all fixed archetypes receive one descriptive holdout evaluation; only Train-qualified can PASS',
    'benchmark': 'same current 25 equities, theoretical fractional equal-weight buy-and-hold with 98.5% raw allocation and fee/cash buffer; same fees/slippage/final-open liquidation; price returns exclude dividends',
    'cost_scope': 'frozen current Angel delivery schedule applied throughout history, not historically reconstructed broker fees; 0.1% STT each side; minimum5/cap20 brokerage; sell DP20+GST; 2.5bps halfspread+2.5bps slippage each leg',
    'bias': 'current fixed universe is survivorship/selection biased; corporate-action adjustments and dividend total-return provenance are not certified by a clean jump screen',
}


@dataclass(frozen=True)
class Daily:
  day: str
  open: Decimal
  high: Decimal
  low: Decimal
  close: Decimal
  volume: Decimal


def split_dates(dates):
  dates = sorted(set(dates))
  boundary = int(D(len(dates)) * D('.60'))
  if boundary <= 205 or len(dates) - boundary < 252:
    raise ValueError('Insufficient history for 205-session warmup and one-year holdout')
  return dates[:boundary], dates[boundary:]


class CNCCosts:
  def __init__(self, friction=True):
    self.profile = CostProfileConfig(brokerage_pct=D('.001'), brokerage_flat_cap_inr=D(20),
        stt_buy_pct=D('.001'), stt_sell_pct=D('.001'), exchange_txn_pct=D('.000030699'),
        sebi_turnover_pct=D('.000001'), ipft_pct=D('.000000001'), stamp_duty_buy_pct=D('.00015'),
        stamp_duty_sell_pct=D(0), gst_pct=D('.18'), half_spread_pct=D('.00025') if friction else D(0),
        slippage_pct=D('.00025') if friction else D(0))
    self.engine = NSECostEngine(self.profile)

  def leg(self, side, qty, raw):
    base = self.engine.compute_leg_costs(side, qty, raw)
    brokerage = max(D(5), base.brokerage_inr)
    extra = brokerage - base.brokerage_inr
    extra_gst = round_paise(extra * D('.18'))
    dp = D('23.60') if side == 'SELL' else D(0)
    return {**asdict(base), 'brokerage_inr': brokerage, 'gst_inr': base.gst_inr + extra_gst,
            'statutory_taxes_inr': base.statutory_taxes_inr + extra_gst,
            'dp_inr': dp, 'total_fees_inr': base.total_fees_inr + extra + extra_gst + dp}


def indicator_series(bars):
  closes = [b.close for b in bars]
  averages = {}
  for period in (5, 20, 50, 200):
    running = D(0)
    values = []
    for i, value in enumerate(closes):
      running += value
      if i >= period:
        running -= closes[i - period]
      values.append(running / period if i >= period - 1 else None)
    averages[period] = values
  atr, previous = [], None
  for i, bar in enumerate(bars):
    tr = bar.high - bar.low if i == 0 else max(bar.high - bar.low, abs(bar.high - bars[i-1].close), abs(bar.low - bars[i-1].close))
    if previous is None:
      previous = tr
    else:
      previous = (previous * 13 + tr) / 14
    atr.append(previous)
  return {'sma': averages, 'atr': atr}


def entry_signal(archetype, bars, indicators, signal_index):
  """Only indexes <= signal_index are inspected; caller executes on index+1."""
  i = signal_index
  if i < 204:
    return False
  close, sma = bars[i].close, indicators['sma']
  if archetype == 'trend_pullback':
    return (close > sma[20][i] > sma[50][i] > sma[200][i]
            and sma[200][i] > sma[200][i-5]
            and bars[i].close < bars[i-1].close < bars[i-2].close < bars[i-3].close)
  if archetype == 'donchian20':
    return close > sma[200][i] and close > max(b.high for b in bars[i-20:i])
  raise ValueError('Use cross-sectional rankings for momentum')


def momentum_targets(data, indicators, i):
  if i < 204:
    return []
  scores = []
  for symbol, bars in data.items():
    momentum = bars[i-5].close / bars[i-131].close - 1
    if momentum > 0 and bars[i].close > indicators[symbol]['sma'][200][i]:
      scores.append((momentum, symbol))
  return [symbol for _, symbol in sorted(scores, key=lambda x: (-x[0], x[1]))[:5]]


def performance(trades, curve, dates, rebalance_periods=0):
  returns = [float(b / a - 1) for a, b in zip(curve, curve[1:]) if a > 0]
  sharpe = statistics.mean(returns) / statistics.stdev(returns) * math.sqrt(252) if len(returns) > 1 and statistics.stdev(returns) > 0 else 0.0
  peak, dd = curve[0], D(0)
  for nav in curve:
    peak = max(peak, nav)
    dd = max(dd, (peak - nav) / peak * 100)
  years = max(1, (date.fromisoformat(dates[-1]) - date.fromisoformat(dates[0])).days) / 365.25
  total = (curve[-1] / curve[0] - 1) * 100
  cagr = (float(curve[-1] / curve[0]) ** (1 / years) - 1) * 100 if curve[-1] > 0 else -100
  n = len(trades)
  gains = sum((t['net_inr'] for t in trades if t['net_inr'] > 0), D(0))
  losses = -sum((t['net_inr'] for t in trades if t['net_inr'] < 0), D(0))
  return {'trades': n, 'rebalance_periods': rebalance_periods, 'total_return_pct': total, 'cagr_pct': cagr,
          'win_pct': D(sum(t['net_inr'] > 0 for t in trades) * 100) / n if n else D(0),
          'profit_factor': gains / losses if losses else (D('Infinity') if gains else D(0)),
          'sharpe': sharpe, 'max_dd_pct': dd, 'ending_equity_inr': curve[-1],
          **{key: sum((t[key] for t in trades), D(0)) / n if n else D(0)
             for key in ('gross_inr', 'friction_inr', 'net_inr', 'gross_bps', 'friction_bps')}}


def simulate(data, nifty, dates, evaluation_dates, archetype, capital=D(100000)):
  indicators = {s: indicator_series(bars) for s, bars in data.items()}
  ni = indicator_series(nifty)
  costs = CNCCosts()
  cash, positions, trades, curve = capital, {}, [], [capital]
  indices = [dates.index(day) for day in evaluation_dates]
  rebalances = 0

  def sell(symbol, qty, raw, i, reason):
    nonlocal cash
    p = positions[symbol]
    leg = costs.leg('SELL', qty, raw)
    fraction = D(qty) / p['qty']
    allocated = {k: p[k] if qty == p['qty'] else round_paise(p[k] * fraction) for k in ('basis', 'raw_basis', 'entry_fees')}
    gross = round_paise(raw * qty - allocated['raw_basis'])
    net = leg['turnover_inr'] - leg['total_fees_inr'] - allocated['basis'] - allocated['entry_fees']
    friction = gross - net
    trades.append({'symbol': symbol, 'entry_date': p['entry_date'], 'exit_date': dates[i], 'reason': reason,
                   'quantity': qty, 'gross_inr': gross, 'friction_inr': friction, 'net_inr': net,
                   'gross_bps': gross / allocated['raw_basis'] * 10000,
                   'friction_bps': friction / allocated['raw_basis'] * 10000, 'exit_costs': leg})
    cash += leg['turnover_inr'] - leg['total_fees_inr']
    p['qty'] -= qty
    for key, amount in allocated.items():
      p[key] -= amount
    if p['qty'] == 0:
      del positions[symbol]

  def buy(symbol, desired, i, nav):
    nonlocal cash
    raw = data[symbol][i].open
    qty = max(0, desired)
    deployed = sum((p['qty'] * data[s][i].open for s, p in positions.items()), D(0))
    while qty:
      leg = costs.leg('BUY', qty, raw)
      if leg['turnover_inr'] + leg['total_fees_inr'] <= cash and deployed + leg['turnover_inr'] <= nav * D('.80'):
        break
      qty -= 1
    if not qty:
      return
    cash -= leg['turnover_inr'] + leg['total_fees_inr']
    if symbol not in positions:
      positions[symbol] = {'qty': 0, 'basis': D(0), 'raw_basis': D(0), 'entry_fees': D(0),
                           'entry_date': dates[i], 'entry_i': i, 'peak': raw, 'stop': raw - indicators[symbol]['atr'][i-1] * D('2.5')}
    p = positions[symbol]
    p['qty'] += qty
    p['basis'] += leg['turnover_inr']
    p['raw_basis'] += raw * qty
    p['entry_fees'] += leg['total_fees_inr']

  for position, i in enumerate(indices):
    signal_i = i - 1
    final = position == len(indices) - 1
    nav_open = cash + sum((p['qty'] * data[s][i].open for s, p in positions.items()), D(0))
    regime = ni['sma'][200][signal_i] is not None and nifty[signal_i].close > ni['sma'][200][signal_i]
    if final:
      for symbol in sorted(list(positions)):
        sell(symbol, positions[symbol]['qty'], data[symbol][i].open, i, 'PREDECLARED_FINAL_OPEN')
    elif archetype == 'buy_hold':
      if position == 0:
        allocation = capital * D('.985') / len(data)
        # Benchmark is fully funded; bypass strategy 80% deployment cap explicitly.
        for symbol in sorted(data):
          raw = data[symbol][i].open
          qty = allocation / raw
          if qty:
            leg = costs.leg('BUY', qty, raw)
            cash -= leg['turnover_inr'] + leg['total_fees_inr']
            positions[symbol] = {'qty': qty, 'basis': leg['turnover_inr'], 'raw_basis': raw * qty,
                                 'entry_fees': leg['total_fees_inr'], 'entry_date': dates[i], 'entry_i': i}
    elif archetype == 'momentum126_skip5':
      if (i - 205) % 10 == 0:
        targets = momentum_targets(data, indicators, signal_i) if regime else []
        target_qty = {s: int(nav_open * D('.16') / data[s][i].open) for s in targets}
        for symbol in sorted(list(positions)):
          excess = positions[symbol]['qty'] - target_qty.get(symbol, 0)
          if excess > 0:
            sell(symbol, excess, data[symbol][i].open, i, 'REBALANCE')
        for symbol in targets:
          buy(symbol, max(0, target_qty[symbol] - positions.get(symbol, {}).get('qty', 0)), i, nav_open)
        if targets and positions:
          rebalances += 1
    else:
      for symbol in sorted(list(positions)):
        p, bar = positions[symbol], data[symbol][i]
        recovery = archetype == 'trend_pullback' and data[symbol][signal_i].close > indicators[symbol]['sma'][5][signal_i]
        if recovery:
          sell(symbol, p['qty'], bar.open, i, 'PRIOR_CLOSE_RECOVERY')
        elif p['entry_i'] < i and bar.open <= p['stop']:
          sell(symbol, p['qty'], bar.open, i, 'GAP_BELOW_PRIOR_STOP')
      if regime:
        for symbol in sorted(data):
          if len(positions) >= 5:
            break
          if symbol not in positions and entry_signal(archetype, data[symbol], indicators[symbol], signal_i):
            raw = data[symbol][i].open
            distance = indicators[symbol]['atr'][signal_i] * D('2.5')
            qty = min(int(nav_open * D('.16') / raw), int(nav_open * D('.005') / distance))
            buy(symbol, qty, i, nav_open)
      # Intraday stops cannot release cash/slots for an earlier same-day OPEN entry.
      for symbol in sorted(list(positions)):
        p, bar = positions[symbol], data[symbol][i]
        if p['entry_i'] < i and bar.low <= p['stop']:
          sell(symbol, p['qty'], p['stop'], i, 'PRIOR_CLOSE_ATR_STOP')
      for symbol, p in positions.items():
        p['peak'] = max(p['peak'], data[symbol][i].high)
        p['stop'] = max(p['stop'], p['peak'] - indicators[symbol]['atr'][i] * D('2.5'))
    nav = cash + sum((p['qty'] * data[s][i].close for s, p in positions.items()), D(0))
    curve.append(nav)
  if positions:
    raise ValueError('Terminal positions not flat')
  if abs(cash - capital - sum((t['net_inr'] for t in trades), D(0))) > D('.02'):
    raise ValueError('Swing cash and trade accounting failed reconciliation')
  return {'metrics': performance(trades, curve, evaluation_dates, rebalances), 'trades': trades,
          'equity': [str(v) for v in curve]}


def holdout_gate(m, benchmark, archetype, qualified):
  checks = {'train_qualified': qualified, 'sample': m['rebalance_periods'] >= 24 if archetype == 'momentum126_skip5' else m['trades'] >= 100,
            'net_pf_1_35': m['profit_factor'] >= D('1.35'),
            'net_expectancy_2x_friction': m['net_inr'] > 2 * m['friction_inr'] and m['net_inr'] > 0,
            'dd_15': m['max_dd_pct'] <= D(15),
            'beats_or_improves_benchmark': m['total_return_pct'] > benchmark['total_return_pct'] or
                (m['sharpe'] > benchmark['sharpe'] and m['max_dd_pct'] < benchmark['max_dd_pct'])}
  return {'status': 'PASS' if all(checks.values()) else 'FAIL', 'checks': checks}


def load_dataset(folder, skip_unmatched=False):
  config = json.loads((ROOT / 'config/instruments.json').read_text())
  symbols = [s for s, v in config.items() if v['exchange'] == 'NSE' and v['tradingsymbol'].endswith('-EQ')]
  data, audit, hashes, issues = {}, {}, {}, []
  manifest_path = folder / 'daily_download_manifest.json'
  manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
  for symbol in symbols + ['NIFTY50']:
    path = folder / (symbol + '_1d.csv')
    if not path.exists():
      issues.append(f'{symbol}: missing CSV')
      continue
    rows = read_daily(path)
    hashes[str(path)] = digest(path)
    result = validate_daily(rows, index=symbol == 'NIFTY50')
    audit[symbol] = result
    if result['errors'] or result['anomalies']:
      issues.append(f'{symbol}: {len(result["errors"])} validation errors; {len(result["anomalies"])} unresolved >35% jumps')
    if len(rows) < 1000 or (rows and (rows[0]['date'] > '2021-12-05' or rows[-1]['date'] < '2026-11-06')):
      issues.append(f'{symbol}: insufficient 4-5 year coverage')
    saved = manifest.get('symbols', {}).get(symbol, {})
    if saved.get('download_errors'):
      issues.append(f'{symbol}: acquisition chunk errors')
    data[symbol] = [] if result['errors'] else [Daily(r['date'], *(D(r[k]) for k in ('open', 'high', 'low', 'close', 'volume'))) for r in rows]
  if data:
    reference = set(b.day for b in next(iter(data.values())))
    for symbol, bars in data.items():
      if set(b.day for b in bars) != reference and not skip_unmatched:
        issues.append(f'{symbol}: unmatched observed session dates; no intersection or filling permitted')
    if skip_unmatched:
      common = set.intersection(*(set(b.day for b in bars) for bars in data.values()))
      all_dates = set.union(*(set(b.day for b in bars) for bars in data.values()))
      audit['session_exclusion_policy'] = {'policy': 'EXPLICIT_COMMON_SESSIONS_ONLY', 'excluded_dates': sorted(all_dates - common),
                                          'note': 'Excluded globally; raw CSVs unchanged, no candles filled; indicators use retained observed sessions'}
      data = {s: [bar for bar in bars if bar.day in common] for s, bars in data.items()}
  return data, audit, hashes, issues


def write_report(report, output):
  dump(output / 'phase3_swing_report.json', report)
  lines = ['# Phase 3 CNC swing research', '', '**' + report['status'] + '**', '',
           'Offline PAPER only; raw CSVs and orb_v2.json unchanged. Current 25-stock survivor universe; '
           'price-only returns exclude dividends and do not certify point-in-time constituent/adjustment provenance. '
           'Current CNC costs are frozen across history, not a reconstruction of each historical brokerage plan.', '',
           '## Rules and costs', '']
  lines += [f'- **{k}:** {v}' for k, v in RULES.items()]
  policy = report['data_audit'].get('session_exclusion_policy')
  if policy:
    lines += ['', 'Explicit common-session policy: raw CSVs unchanged; globally excluded observed dates: '
              + ', '.join(policy['excluded_dates']) + '. Indicators and rebalance counts use retained common observations.']
  lines += ['', 'Source references: ' + ', '.join(f'[{k}]({v})' for k, v in SOURCES.items()), '',
            '## Train / holdout results', '',
            '| Archetype | Split | Trades | Rebalances | CAGR % | Return % | Win % | Gross bps / INR | CNC friction bps / INR | Net exp INR | Net PF | Sharpe | Max DD % | Gate |',
            '|---|---|---:|---:|---:|---:|---:|---|---|---:|---:|---:|---:|---|']
  if report.get('issues'):
    for name in ARCHETYPES:
      for split in ('train', 'holdout'):
        lines.append(f'| {name} | {split} | N/A | N/A | N/A | N/A | N/A | N/A | N/A | N/A | N/A | N/A | N/A | BLOCKED_DATA |')
    lines += ['', 'No numeric validation pass is claimed. Raw data remain unaltered; unresolved anomalies require verified corporate-action/identity review.', '']
    lines += ['- ' + issue for issue in report['issues']]
  else:
    for row in report['results']:
      m = row['result']['metrics']
      gate = 'Benchmark' if row['archetype'] == 'buy_hold' else row.get('gate', {}).get('status', 'Train only')
      lines.append(f"| {row['archetype']} | {row['split']} | {m['trades']} | {m['rebalance_periods']} | {m['cagr_pct']:.2f} | {m['total_return_pct']:.2f} | {m['win_pct']:.2f} | "
          f"{m['gross_bps']:.2f} / {m['gross_inr']:.2f} | {m['friction_bps']:.2f} / {m['friction_inr']:.2f} | {m['net_inr']:.2f} | {m['profit_factor']:.3f} | {m['sharpe']:.3f} | {m['max_dd_pct']:.2f} | {gate} |")
    lines += ['', 'Dates: ' + str(report['split']), '', 'Benchmark metrics are included as buy_hold rows above. '
              'CAGR uses calendar years; Sharpe is daily close NAV returns with zero risk-free rate, annualized sqrt(252). '
              'DD uses daily marked NAV; final liquidation costs are realized. Partial momentum trims are closed exits, not independent full-position trades.', '']
  lines += ['', 'NANO_5K feasibility: five-way equal weights leave roughly Rs 800 per slot at 80% deployment. '
            'Many current equities cannot fit a whole share; minimum brokerage and Rs 23.60 DP on each sell can dominate small positions. '
            'No NANO performance pass is inferred from the Rs 100,000 portfolio.', '',
            'PASS requires sufficient holdout sample, net PF>=1.35, positive net expectancy exceeding twice realized round-trip CNC friction, '
            'DD<=15%, and outperforming benchmark return or improving BOTH benchmark Sharpe and DD. '
            'A previously inspected intraday date range overlaps this daily holdout; it is not a pristine unseen confirmation dataset.']
  if report.get('nano_feasibility'):
    nf = report['nano_feasibility']
    lines += ['', f"At {nf['as_of']}, only {len(nf['one_share_eligible'])}/25 symbols fit one whole share plus entry costs in an Rs 800 slot: "
              + ', '.join(nf['one_share_eligible']) + '. '
              'Minimum round-trip brokerage plus GST and sell DP is Rs 35.40 before STT, other statutory charges and spread/slippage.']
  (output / 'phase3_swing_report.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')


def main(argv=None):
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument('--data-dir', type=Path, default=ROOT / 'data/historical_daily')
  parser.add_argument('--output-dir', type=Path, default=ROOT / 'reports')
  parser.add_argument('--skip-unmatched-sessions', action='store_true', help='Explicit whole-market date exclusion, audited; never fills missing bars')
  args = parser.parse_args(argv)
  assert_paper_mode()
  freeze_path = args.output_dir / 'phase3_swing_freeze.json'
  if freeze_path.exists():
    raise ValueError('Frozen study exists; use a new --output-dir for explicit replication, not holdout retuning')
  data, audit, inputs, issues = load_dataset(args.data_dir, args.skip_unmatched_sessions)
  config_paths = [ROOT / 'config/strategy/orb_v2.json', ROOT / 'config/instruments.json']
  config_hashes = {str(p): digest(p) for p in config_paths}
  report = {'status': 'BLOCKED_DATA_QUALITY', 'issues': issues, 'data_audit': audit, 'inputs_sha256': inputs,
            'configuration_sha256': config_hashes, 'rules': RULES, 'cost_sources': SOURCES, 'results': []}
  if issues:
    write_report(report, args.output_dir)
    print('BLOCKED_DATA_QUALITY: see reports; no fabricated results', flush=True)
    return 2
  nifty = data.pop('NIFTY50')
  dates = [b.day for b in nifty]
  train, holdout = split_dates(dates)
  measured = train[205:]
  report['split'] = {'train_start': train[0], 'train_end': train[-1], 'train_sessions': len(train), 'warmup_sessions': 205,
                      'holdout_start': holdout[0], 'holdout_end': holdout[-1], 'holdout_sessions': len(holdout)}
  qualified = {}
  for archetype in ('buy_hold',) + ARCHETYPES:
    print('TRAIN ' + archetype, flush=True)
    result = simulate(data, nifty, dates, measured, archetype)
    report['results'].append({'archetype': archetype, 'split': 'train', 'result': result})
    m = result['metrics']
    qualified[archetype] = m['net_inr'] > 0 and m['profit_factor'] >= 1 and (m['rebalance_periods'] >= 12 if archetype == 'momentum126_skip5' else m['trades'] >= 20)
  freeze = {'timestamp_utc': datetime.now(timezone.utc).isoformat(), 'rules': RULES, 'qualified': qualified,
            'inputs_sha256': inputs, 'configuration_sha256': config_hashes, 'source_sha256': digest(Path(__file__)),
            'cost_profile': CNCCosts().profile.model_dump(mode='json'), 'split': report['split'],
            'train_metrics': {r['archetype']: r['result']['metrics'] for r in report['results']}}
  freeze['session_exclusion_policy'] = audit.get('session_exclusion_policy', {'policy': 'STRICT_IDENTICAL_DATES'})
  dump(freeze_path, freeze)
  frozen_hash = digest(freeze_path)
  benchmark = None
  for archetype in ('buy_hold',) + ARCHETYPES:
    print('HOLDOUT ONCE ' + archetype, flush=True)
    result = simulate(data, nifty, dates, holdout, archetype)
    if archetype == 'buy_hold':
      benchmark = result['metrics']
    row = {'archetype': archetype, 'split': 'holdout', 'result': result}
    if archetype != 'buy_hold':
      row['gate'] = holdout_gate(result['metrics'], benchmark, archetype, qualified[archetype])
    report['results'].append(row)
  if any(digest(Path(p)) != sha for p, sha in (inputs | config_hashes).items()) or digest(freeze_path) != frozen_hash:
    raise ValueError('Frozen data/config/manifest integrity failure')
  report['freeze_sha256'] = frozen_hash
  report['train_qualified'] = qualified
  cnc = CNCCosts()
  report['nano_feasibility'] = {'as_of': dates[-1], 'slot_inr': '800', 'one_share_eligible': [s for s, bars in data.items()
      if (leg := cnc.leg('BUY', 1, bars[-1].close))['turnover_inr'] + leg['total_fees_inr'] <= D(800)]}
  report['status'] = 'PASS' if any(r.get('gate', {}).get('status') == 'PASS' for r in report['results']) else 'FAIL'
  write_report(report, args.output_dir)
  print(report['status'], flush=True)
  return 0


if __name__ == '__main__':
  raise SystemExit(main())
