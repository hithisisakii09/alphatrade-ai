"""Offline PAPER momentum turnover study; four predeclared variants, no parameter search."""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.execution_guard import assert_paper_mode
from app.core.money import round_paise
from scripts.run_orb_ablation_study import digest, dump
from scripts.run_swing_research_study import (
    CNCCosts, SOURCES, indicator_series, load_dataset, momentum_targets, performance, split_dates,
)

D = Decimal
COMPONENTS = ('dp', 'brokerage', 'statutory', 'spread', 'slippage')
CAPITALS = (D(100000), D(250000), D(500000))


@dataclass(frozen=True)
class Variant:
  name: str
  cadence: int
  deployment: Decimal
  partial_trims: bool


VARIANTS = (Variant('M0', 10, D('.80'), True), Variant('M1', 21, D('.80'), False),
            Variant('M2', 42, D('.80'), False), Variant('M3', 21, D('.95'), False))
RULES = {
    'M0': 'Exact Pivot B control: 10-session rebalances, partial equal-weight trims/adds. User explicitly chose reproduction over the monthly label.',
    'M1_M3': '21-session rank-buffer rebalance; no partial sells or top-ups. Retain rank<=10; daily prior-close SMA200 or NIFTY200 breaks cause full next-open exits. New slots buy eligible top5 only on rebalance dates.',
    'M2': 'Same no-trim/full-exit rule, rank-buffer rebalances every42 common observed sessions.',
    'ranking': 'All25 ranked by close[t-5]/close[t-131]-1; buy candidates require positive momentum and close>SMA200. Existing positions exit rank>10 only at rebalance; negative momentum alone is not an exit.',
    'allocation': 'Maximum5 holdings, new-position weight deployment/5; cap limits new buys, never forces appreciation-driven trims. Unused cash remains idle until a rebalance. M3 has95% versus80% for M0-M2.',
    'clock': 'Prior-close signals, next-session-open whole-share fills; global cadence anchor index205; separate fresh Train/Holdout accounts; predeclared final-date-open liquidation.',
    'train_selection': 'Qualified: PF>=1.35, positive net expectancy>2x actual round-trip friction INR, DD<=15%. Highest Train Sharpe wins; ties lower DD then variant name. No holdout-based selection.',
    'gate': 'Train-qualified; Holdout net expectancy>0 and>2x friction INR; PF>=1.35; DD<=15%; higher Sharpe AND lower DD than same-capital equal-weight B&H. No inherited24-rebalance threshold on42-session variants.',
    'costs': 'Reuse frozen current Angel CNC costs: STT0.1% each leg, min5/cap20 brokerage, GST, sell DP23.60, halfspread/slippage2.5bps each per leg; not historical fee-plan reconstruction.',
    'reporting': 'Every realized sell is classified full or partial at the time of sale. Bps are mean per-realized-exit ratios; also report notional-weighted bps because tiny trims distort equal-exit means. INR decomposition totals reconcile through a rounding residual.',
    'limitations': 'Current survivor universe, unknown provider corporate-action adjustment provenance, no dividends; theoretical fractional B&H98.5% raw allocation with fee/cash buffer. This holdout was exposed by prior studies; results are not pristine unseen confirmation.',
}


def rankings(data, indicators, i):
  if i < 204:
    return {}, []
  scores = sorted(((bars[i-5].close / bars[i-131].close - 1, symbol) for symbol, bars in data.items()),
                  key=lambda value: (-value[0], value[1]))
  ranks = {symbol: rank for rank, (_, symbol) in enumerate(scores, 1)}
  eligible = [symbol for score, symbol in scores if score > 0 and data[symbol][i].close > indicators[symbol]['sma'][200][i]][:5]
  return ranks, eligible


def components(leg):
  return {'dp': leg['dp_inr'], 'brokerage': leg['brokerage_inr'], 'statutory': leg['statutory_taxes_inr'],
          'spread': leg['spread_cost_inr'], 'slippage': leg['slippage_cost_inr']}


def simulate(data, nifty, dates, evaluation_dates, variant, capital=D(100000), benchmark=False):
  indicators = {s: indicator_series(bars) for s, bars in data.items()}
  ni, costs = indicator_series(nifty), CNCCosts()
  cash, positions, trades, orders, curve = capital, {}, [], [], [capital]
  indices = [dates.index(day) for day in evaluation_dates]
  rebalances = 0

  def sell(symbol, qty, raw, i, reason):
    nonlocal cash
    p = positions[symbol]
    before = p['qty']
    full = qty == before
    if not benchmark and not variant.partial_trims and not full:
      raise ValueError('No-trim invariant violated')
    leg = costs.leg('SELL', qty, raw)
    fraction = D(qty) / before
    keys = ('basis', 'raw_basis', 'entry_fees') + COMPONENTS
    allocated = {key: p[key] if full else round_paise(p[key] * fraction) for key in keys}
    gross = round_paise(raw * qty - allocated['raw_basis'])
    net = leg['turnover_inr'] - leg['total_fees_inr'] - allocated['basis'] - allocated['entry_fees']
    friction = gross - net
    comp = {key: allocated[key] + components(leg)[key] for key in COMPONENTS}
    comp['rounding'] = friction - sum(comp.values(), D(0))
    orders.append({'symbol': symbol, 'side': 'SELL', 'signal_date': dates[i-1], 'fill_date': dates[i],
                   'raw_price': raw, 'quantity': qty, 'position_quantity_before': before, 'full_exit': full, 'reason': reason})
    trades.append({'symbol': symbol, 'entry_date': p['entry_date'], 'exit_date': dates[i],
                   'full_exit': full, 'quantity': qty, 'raw_entry_notional_inr': allocated['raw_basis'],
                   'gross_inr': gross, 'friction_inr': friction, 'net_inr': net,
                   'gross_bps': gross / allocated['raw_basis'] * 10000,
                   'friction_bps': friction / allocated['raw_basis'] * 10000,
                   'friction_components_inr': comp, 'exit_costs': leg})
    cash += leg['turnover_inr'] - leg['total_fees_inr']
    p['qty'] -= qty
    for key, value in allocated.items():
      p[key] -= value
    if full:
      del positions[symbol]

  def buy(symbol, desired, i, nav, fractional_benchmark=False):
    nonlocal cash
    if not fractional_benchmark and not variant.partial_trims and symbol in positions:
      raise ValueError('No-top-up invariant violated')
    raw = data[symbol][i].open
    qty = max(0, desired)
    deployed = sum((p['qty'] * data[s][i].open for s, p in positions.items()), D(0))
    while qty:
      leg = costs.leg('BUY', qty, raw)
      if leg['turnover_inr'] + leg['total_fees_inr'] <= cash and (
          fractional_benchmark or deployed + leg['turnover_inr'] <= nav * variant.deployment):
        break
      qty -= 1
    if not qty:
      return
    cash -= leg['turnover_inr'] + leg['total_fees_inr']
    if symbol not in positions:
      positions[symbol] = {'qty': 0, 'basis': D(0), 'raw_basis': D(0), 'entry_fees': D(0),
                           'entry_date': dates[i], **{key: D(0) for key in COMPONENTS}}
    p = positions[symbol]
    p['qty'] += qty
    p['basis'] += leg['turnover_inr']
    p['raw_basis'] += raw * qty
    p['entry_fees'] += leg['total_fees_inr']
    for key, value in components(leg).items():
      p[key] += value
    orders.append({'symbol': symbol, 'side': 'BUY', 'signal_date': dates[i-1], 'fill_date': dates[i],
                   'raw_price': raw, 'quantity': qty, 'reason': 'PREDECLARED_BENCHMARK' if fractional_benchmark else 'PRIOR_CLOSE_RANK'})

  for step, i in enumerate(indices):
    signal_i = i - 1
    nav_open = cash + sum((p['qty'] * data[s][i].open for s, p in positions.items()), D(0))
    regime = ni['sma'][200][signal_i] is not None and nifty[signal_i].close > ni['sma'][200][signal_i]
    if step == len(indices) - 1:
      for symbol in sorted(list(positions)):
        sell(symbol, positions[symbol]['qty'], data[symbol][i].open, i, 'PREDECLARED_FINAL_OPEN')
    elif benchmark:
      if step == 0:
        for symbol in sorted(data):
          buy(symbol, capital * D('.985') / len(data) / data[symbol][i].open, i, capital, True)
    elif variant.partial_trims:
      if (i - 205) % variant.cadence == 0:
        targets = momentum_targets(data, indicators, signal_i) if regime else []
        target_qty = {s: int(nav_open * variant.deployment / 5 / data[s][i].open) for s in targets}
        for symbol in sorted(list(positions)):
          excess = positions[symbol]['qty'] - target_qty.get(symbol, 0)
          if excess > 0:
            sell(symbol, excess, data[symbol][i].open, i, 'REBALANCE')
        for symbol in targets:
          buy(symbol, max(0, target_qty[symbol] - positions.get(symbol, {}).get('qty', 0)), i, nav_open)
        if targets and positions:
          rebalances += 1
    else:
      # Daily hard exits depend only on yesterday's close, never today's OHLC path.
      for symbol in sorted(list(positions)):
        if not regime or data[symbol][signal_i].close < indicators[symbol]['sma'][200][signal_i]:
          sell(symbol, positions[symbol]['qty'], data[symbol][i].open, i, 'PRIOR_CLOSE_REGIME_OR_SMA')
      if (i - 205) % variant.cadence == 0:
        ranks, targets = rankings(data, indicators, signal_i)
        for symbol in sorted(list(positions)):
          if ranks[symbol] > 10:
            sell(symbol, positions[symbol]['qty'], data[symbol][i].open, i, 'RANK_BELOW_10')
        if regime:
          for symbol in targets:
            if len(positions) >= 5:
              break
            if symbol not in positions:
              qty = int(nav_open * variant.deployment / 5 / data[symbol][i].open)
              buy(symbol, qty, i, nav_open)
          if positions:
            rebalances += 1
    curve.append(cash + sum((p['qty'] * data[s][i].close for s, p in positions.items()), D(0)))
  if positions or abs(cash - capital - sum((t['net_inr'] for t in trades), D(0))) > D('.02'):
    raise ValueError('Portfolio liquidation/cash reconciliation failed')
  m = performance(trades, curve, evaluation_dates, rebalances)
  friction = sum((t['friction_inr'] for t in trades), D(0))
  notional = sum((t['raw_entry_notional_inr'] for t in trades), D(0))
  m.update({'full_exits': sum(t['full_exit'] for t in trades), 'partial_trims': sum(not t['full_exit'] for t in trades),
            'friction_total_inr': friction, 'friction_weighted_bps': friction / notional * 10000 if notional else D(0),
            'friction_components_total_inr': {key: sum((t['friction_components_inr'][key] for t in trades), D(0))
                                               for key in COMPONENTS + ('rounding',)}})
  return {'metrics': m, 'trades': trades, 'orders': orders, 'equity': [str(v) for v in curve]}


def train_qualified(m):
  return m['net_inr'] > 0 and m['net_inr'] > 2 * m['friction_inr'] and m['profit_factor'] >= D('1.35') and m['max_dd_pct'] <= 15


def gate(m, benchmark, qualified):
  checks = {'train_qualified': qualified, 'positive_net_expectancy_2x_friction': m['net_inr'] > 0 and m['net_inr'] > 2 * m['friction_inr'],
            'net_pf_1_35': m['profit_factor'] >= D('1.35'), 'dd_15': m['max_dd_pct'] <= 15,
            'higher_benchmark_sharpe': m['sharpe'] > benchmark['sharpe'],
            'lower_benchmark_dd': m['max_dd_pct'] < benchmark['max_dd_pct']}
  return {'status': 'PASS' if all(checks.values()) else 'FAIL', 'checks': checks}


def assert_baseline_parity(result, previous):
  for key in ('trades', 'rebalance_periods', 'total_return_pct', 'win_pct', 'profit_factor', 'sharpe', 'max_dd_pct',
              'gross_inr', 'friction_inr', 'net_inr', 'gross_bps', 'friction_bps'):
    if abs(D(str(result['metrics'][key])) - D(str(previous[key]))) > D('.000000001'):
      raise ValueError('M0 failed Pivot B reproduction: ' + key)


def write_report(report, output):
  dump(output / 'phase3_momentum_v2_report.json', report)
  lines = ['# Phase 3 Momentum v2', '', '**' + report['verdict'] + '**', '',
           'Offline PAPER; raw history and intraday configuration unchanged. The daily holdout was already inspected in Pivot B; '
           'candidates/scaling selection here used Train only, with one new evaluation per frozen variant/capital. This is not pristine unseen confirmation.', '',
           '## Fixed rules', '']
  lines += [f'- **{k}:** {v}' for k, v in RULES.items()]
  lines += ['', f"Train-selected scaling variant: **{report['scaling_variant']}**. Dates: {report['split']}.", '',
            'Six excluded initial TATAMOTORS dates: ' + ', '.join(report['session_exclusion_policy']['excluded_dates']) + '.', '',
            '## Train versus holdout (STANDARD_RESEARCH_100K)', '',
            '| Variant | Split | Full exits | Partial trims | CAGR % | Return % | Win % | Gross bps / INR | Friction bps / INR | Net exp INR | Net PF | Sharpe | Max DD % | Gate |',
            '|---|---|---:|---:|---:|---:|---:|---|---|---:|---:|---:|---:|---|']
  for row in report['results']:
    m = row['result']['metrics']
    status = 'Benchmark' if row['variant'] == 'B&H' else row.get('gate', {}).get('status', 'Train only')
    lines.append(f"| {row['variant']} | {row['split']} | {m['full_exits']} | {m['partial_trims']} | {m['cagr_pct']:.2f} | {m['total_return_pct']:.2f} | {m['win_pct']:.2f} | "
        f"{m['gross_bps']:.2f} / {m['gross_inr']:.2f} | {m['friction_bps']:.2f} / {m['friction_inr']:.2f} | {m['net_inr']:.2f} | {m['profit_factor']:.3f} | {m['sharpe']:.3f} | {m['max_dd_pct']:.2f} | {status} |")
  lines += ['', '## Total friction decomposition (INR)', '',
            '| Variant | Split | DP | Brokerage | Statutory incl GST | Spread | Slippage | Rounding | Total | Mean exit bps | Notional-weighted bps |',
            '|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|']
  for row in report['results']:
    m = row['result']['metrics']
    c = m['friction_components_total_inr']
    lines.append('| ' + ' | '.join([row['variant'], row['split']] + [f'{c[k]:.2f}' for k in COMPONENTS + ('rounding',)]
                                  + [f"{m['friction_total_inr']:.2f}", f"{m['friction_bps']:.2f}", f"{m['friction_weighted_bps']:.2f}"]) + ' |')
  lines += ['', '## Capital scaling: frozen best Train-qualified variant', '',
            '| Capital INR | Split | Full / partial | CAGR % | Return % | Mean friction bps / INR | Weighted friction bps | DP / brokerage INR total | Net exp INR | Net PF | Sharpe | DD % | Gate |',
            '|---|---|---|---:|---:|---|---:|---|---:|---:|---:|---:|---|']
  for row in report['scaling']:
    m, c = row['result']['metrics'], row['result']['metrics']['friction_components_total_inr']
    lines.append(f"| {row['capital_inr']} | {row['split']} | {m['full_exits']} / {m['partial_trims']} | {m['cagr_pct']:.2f} | {m['total_return_pct']:.2f} | "
        f"{m['friction_bps']:.2f} / {m['friction_inr']:.2f} | {m['friction_weighted_bps']:.2f} | {c['dp']:.2f} / {c['brokerage']:.2f} | {m['net_inr']:.2f} | "
        f"{m['profit_factor']:.3f} | {m['sharpe']:.3f} | {m['max_dd_pct']:.2f} | {row.get('gate', {}).get('status', 'Train only')} |")
  lines += ['', report['recommendation'], '',
            'CNC sources: ' + ', '.join(f'[{key}]({url})' for key, url in SOURCES.items()) + '.', '',
            'Partial trims can inflate equal-exit mean friction bps and alter win/PF/expectancy counting; full/partial counts, absolute costs '
            'and weighted bps are supplied to avoid mistaking a denominator change for economic improvement. Daily NAV Sharpe uses zero risk-free rate; '
            'DD is daily marked NAV, including realized final-open liquidation. Cashflow and friction bridges reconcile; no dividends are credited.']
  (output / 'phase3_momentum_v2_report.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')


def main(argv=None):
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument('--data-dir', type=Path, default=ROOT / 'data/historical_daily')
  parser.add_argument('--output-dir', type=Path, default=ROOT / 'reports')
  args = parser.parse_args(argv)
  assert_paper_mode()
  freeze_path = args.output_dir / 'phase3_momentum_v2_freeze.json'
  if freeze_path.exists():
    raise ValueError('Frozen study exists; use a new --output-dir for an explicit replication, not holdout retuning')
  data, audit, inputs, issues = load_dataset(args.data_dir, skip_unmatched=True)
  if issues:
    raise ValueError('Daily preflight failed: ' + '; '.join(issues))
  prior_path = ROOT / 'reports/phase3_swing_report.json'
  prior = json.loads(prior_path.read_text())
  policy = audit['session_exclusion_policy']
  # Hash identity is based on file names and bytes, not whether a caller chose a
  # relative or absolute --data-dir spelling.
  prior_inputs = {Path(path).name: value for path, value in prior['inputs_sha256'].items()}
  current_inputs = {Path(path).name: value for path, value in inputs.items()}
  if policy != prior['data_audit'].get('session_exclusion_policy') or current_inputs != prior_inputs:
    raise ValueError('Daily dataset/exclusion policy differs from Pivot B')
  nifty = data.pop('NIFTY50')
  dates = [b.day for b in nifty]
  train, holdout = split_dates(dates)
  if (len(train), train[0], train[-1], len(holdout), holdout[0], holdout[-1]) != (
      741, '2021-11-30', '2024-11-22', 495, '2024-11-25', '2026-11-20'):
    raise ValueError('Exact Pivot B split required')
  hashes = {str(p): digest(p) for p in (ROOT / 'config/strategy/orb_v2.json', ROOT / 'config/instruments.json', prior_path,
            ROOT / 'scripts/run_swing_research_study.py', ROOT / 'app/execution/costs.py', Path(__file__))}
  report = {'rules': RULES, 'variants': [asdict(v) for v in VARIANTS], 'split': prior['split'],
            'session_exclusion_policy': policy, 'inputs_sha256': inputs, 'configuration_source_sha256': hashes,
            'results': [], 'scaling': []}
  trained = {}
  print('TRAIN B&H', flush=True)
  trained['B&H'] = simulate(data, nifty, dates, train[205:], VARIANTS[0], benchmark=True)
  report['results'].append({'variant': 'B&H', 'split': 'train', 'result': trained['B&H']})
  for variant in VARIANTS:
    print('TRAIN ' + variant.name, flush=True)
    trained[variant.name] = simulate(data, nifty, dates, train[205:], variant)
    report['results'].append({'variant': variant.name, 'split': 'train', 'result': trained[variant.name]})
  previous_train = next(r['result']['metrics'] for r in prior['results'] if r['archetype'] == 'momentum126_skip5' and r['split'] == 'train')
  assert_baseline_parity(trained['M0'], previous_train)
  qualified = {v.name: train_qualified(trained[v.name]['metrics']) for v in VARIANTS}
  candidates = [v for v in VARIANTS if qualified[v.name]] or list(VARIANTS)
  selected = sorted(candidates, key=lambda v: (-trained[v.name]['metrics']['sharpe'], trained[v.name]['metrics']['max_dd_pct'], v.name))[0]
  report['scaling_variant'] = selected.name
  report['train_qualified'] = qualified
  scaled_benchmarks = {}
  for capital in CAPITALS:
    print(f'TRAIN SCALE {selected.name} {capital}', flush=True)
    result = trained[selected.name] if capital == CAPITALS[0] else simulate(data, nifty, dates, train[205:], selected, capital)
    bench = trained['B&H'] if capital == CAPITALS[0] else simulate(data, nifty, dates, train[205:], VARIANTS[0], capital, benchmark=True)
    report['scaling'].append({'capital_inr': capital, 'split': 'train', 'result': result, 'benchmark_metrics': bench['metrics']})
  freeze = {'timestamp_utc': datetime.now(timezone.utc).isoformat(), 'rules': RULES, 'variants': report['variants'],
            'selected_scaling_variant': selected.name, 'train_qualified': qualified, 'split': report['split'],
            'session_exclusion_policy': policy, 'inputs_sha256': inputs, 'configuration_source_sha256': hashes,
            'train_metrics': {name: result['metrics'] for name, result in trained.items()},
            'train_scaling_metrics': [{k: v for k, v in row.items() if k != 'result'} | {'metrics': row['result']['metrics']} for row in report['scaling']]}
  dump(freeze_path, freeze)
  frozen_hash = digest(freeze_path)
  print('FROZEN; HOLDOUT ONCE B&H', flush=True)
  bench = simulate(data, nifty, dates, holdout, VARIANTS[0], benchmark=True)
  held = {'B&H': bench}
  report['results'].append({'variant': 'B&H', 'split': 'holdout', 'result': bench})
  for variant in VARIANTS:
    print('HOLDOUT ONCE ' + variant.name, flush=True)
    result = simulate(data, nifty, dates, holdout, variant)
    held[variant.name] = result
    report['results'].append({'variant': variant.name, 'split': 'holdout', 'result': result,
                              'gate': gate(result['metrics'], bench['metrics'], qualified[variant.name])})
  previous_holdout = next(r['result']['metrics'] for r in prior['results'] if r['archetype'] == 'momentum126_skip5' and r['split'] == 'holdout')
  assert_baseline_parity(held['M0'], previous_holdout)
  for capital in CAPITALS:
    print(f'HOLDOUT ONCE SCALE {selected.name} {capital}', flush=True)
    result = held[selected.name] if capital == CAPITALS[0] else simulate(data, nifty, dates, holdout, selected, capital)
    matched = bench if capital == CAPITALS[0] else simulate(data, nifty, dates, holdout, VARIANTS[0], capital, benchmark=True)
    scaled_benchmarks[str(capital)] = matched['metrics']
    report['scaling'].append({'capital_inr': capital, 'split': 'holdout', 'result': result, 'benchmark_metrics': matched['metrics'],
                             'gate': gate(result['metrics'], matched['metrics'], qualified[selected.name])})
  if any(digest(Path(p)) != sha for p, sha in (inputs | hashes).items()) or digest(freeze_path) != frozen_hash:
    raise ValueError('Frozen input/configuration/source integrity failure')
  report['freeze_sha256'] = frozen_hash
  report['m0_pivot_b_parity'] = 'EXACT_WITHIN_1E-9_TRAIN_AND_HOLDOUT'
  report['verdict'] = 'PASS' if any(r.get('gate', {}).get('status') == 'PASS' for r in report['results'] + report['scaling']) else 'FAIL'
  report['recommendation'] = ('No frozen variant/capital clears the strict holdout gate. A predeclared NIFTY100/200 universe study is the next test '
      'for cross-sectional dispersion, using point-in-time membership, verified corporate actions/dividends and genuinely new data. '
      'This study does not establish that expansion will create an edge.' if report['verdict'] == 'FAIL' else
      'A frozen variant/capital clears numeric gates on this previously exposed sample. Require genuinely unseen confirmation; do not promote production parameters.')
  write_report(report, args.output_dir)
  print(report['verdict'], flush=True)
  return 0


if __name__ == '__main__':
  raise SystemExit(main())
