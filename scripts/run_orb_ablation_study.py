"""Offline chronological ORB ablations using existing strategy, risk and cost mechanisms.

No broker adapter, database or production configuration writes. A single shared account
processes all symbols at each minute, reserving pending orders before the next open.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.clock import to_ist
from app.core.config import load_app_config
from app.core.execution_guard import assert_paper_mode
from app.core.money import round_paise
from app.data.instruments import InstrumentRegistry
from app.data.validator import CandleIngestionValidator, aggregate_1m_to_nm
from app.execution.costs import NSECostEngine
from app.market.indicators import (
    compute_atr_series, compute_higher_timeframe_ema, compute_opening_range,
    compute_session_vwap, compute_session_vwap_std, compute_time_of_day_rvol,
)
from app.market.regime import VolatilityRegimeClassifier
from app.risk.engine import RiskEngine
from app.strategy.orb.engine import ORBStrategyEngine
from scripts.run_phase3_validation import PROFILES, load_csvs

D = Decimal
SYMBOLS = tuple(sorted(('TATASTEEL', 'ITC', 'WIPRO', 'NTPC', 'POWERGRID', 'RELIANCE', 'TCS', 'SBIN')))
WARMUP = 20


def chronological_split(dates, fraction=D('0.60')):
  dates = sorted(set(dates))
  if not D('0') < fraction < D('1'):
    raise ValueError('Split fraction must be between zero and one')
  boundary = int(D(len(dates)) * fraction)
  if boundary <= WARMUP or boundary >= len(dates):
    raise ValueError('Insufficient sessions for warmup, training and holdout')
  return dates[:boundary], dates[boundary:]


def digest(path):
  return hashlib.sha256(path.read_bytes()).hexdigest()


def dump(path, value):
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(json.dumps(value, indent=2, sort_keys=True, default=str) + '\n', encoding='utf-8')


def metrics(trades, capital, curve=None):
  net = [D(t['net']) for t in trades]
  gross = [D(t['raw_gross']) for t in trades]
  gains = sum((v for v in net if v > 0), D(0))
  losses = -sum((v for v in net if v < 0), D(0))
  count = len(net)
  by_symbol = {s: sum((D(t['net']) for t in trades if t['symbol'] == s), D(0)) for s in SYMBOLS}
  peak = capital
  dd = D(0)
  for equity in curve or []:
    peak = max(peak, equity)
    dd = max(dd, (peak - equity) / peak * 100)
  return {'trades': count, 'win_pct': D(sum(v > 0 for v in net) * 100) / count if count else D(0),
          'profit_factor': gains / losses if losses else (D('Infinity') if gains else D(0)),
          'gross_expectancy': sum(gross, D(0)) / count if count else D(0),
          'net_expectancy': sum(net, D(0)) / count if count else D(0),
          'raw_gross': sum(gross, D(0)), 'net': sum(net, D(0)), 'max_dd_pct': dd,
          'symbol_net': by_symbol, 'winners': sum(v > 0 for v in by_symbol.values()),
          'losers': sum(v < 0 for v in by_symbol.values()),
          'flat_symbols': sum(v == 0 for v in by_symbol.values()),
          **{key: sum((D(t[key]) for t in trades), D(0)) for key in ('spread', 'slippage', 'brokerage', 'statutory', 'rounding')}}


def holdout_gate(m, limit):
  checks = {'trades_100': m['trades'] >= 100, 'net_pf_1_25': D(m['profit_factor']) >= D('1.25'),
            'positive_net_expectancy': D(m['net_expectancy']) > 0,
            'drawdown_within_limit': D(m['max_dd_pct']) <= limit}
  return {'status': 'PASS' if all(checks.values()) else 'FAIL', 'checks': checks}


def time_bucket(stamp):
  t = to_ist(datetime.fromisoformat(stamp))
  minute = t.hour * 60 + t.minute
  if minute < 630:
    return '09:30-10:30'
  if minute < 720:
    return '10:30-12:00'
  return '12:00-14:30'


def attribution(trades, capital):
  grouped = {}
  for label, key in [('exit_reason', lambda t: t['exit_reason']), ('entry_bucket', lambda t: time_bucket(t['entry'])),
                     ('weekday', lambda t: to_ist(datetime.fromisoformat(t['entry'])).strftime('%A'))]:
    groups = defaultdict(list)
    for trade in trades:
      groups[key(trade)].append(trade)
    grouped[label] = {name: metrics(rows, capital) for name, rows in sorted(groups.items())}
  return {'total': metrics(trades, capital), **grouped}


class Features:
  """Lazy per-session snapshots; never compute holdout features before freeze.

  RVOL uses expanding *earlier* sessions, including normal past holdout observations.
  HMM refits are causal to the current prefix, matching the existing backtester.
  """
  def __init__(self, by_symbol):
    self.sessions = {}
    for symbol, bars in by_symbol.items():
      grouped = defaultdict(list)
      validator = CandleIngestionValidator()
      for bar in bars:
        valid, _ = validator.validate_bar(bar)
        if not valid:
          raise ValueError(f'{symbol}: invalid/corporate-action quarantine; explicit adjustment review required')
        grouped[to_ist(bar.timestamp_utc).date().isoformat()].append(bar)
      if any(len(bars) != 375 for bars in grouped.values()):
        raise ValueError('Each retained session must contain exactly 375 real bars')
      self.sessions[symbol] = dict(grouped)
    date_sets = [set(sessions) for sessions in self.sessions.values()]
    if any(dates != date_sets[0] for dates in date_sets):
      raise ValueError('Symbols must share the same complete session dates; no implicit date intersection')
    self.dates = sorted(date_sets[0])

  @lru_cache(maxsize=None)
  def cumulative(self, symbol, day):
    running = 0
    values = []
    for bar in self.sessions[symbol][day]:
      running += bar.volume
      values.append(running)
    return values

  @lru_cache(maxsize=None)
  def session(self, symbol, day):
    bars = self.sessions[symbol][day]
    previous = [d for d in self.dates if d < day]
    if len(previous) < WARMUP:
      raise ValueError('Insufficient strictly prior RVOL sessions')
    prev = self.sessions[symbol][previous[-1]]
    orb = compute_opening_range(bars[:15], 15)
    atr = compute_atr_series(bars, 14)  # recurrence at index i uses only bars <= i
    result = {}
    for i in range(19, 315, 5):
      prefix = bars[:i + 1]
      vwap = compute_session_vwap(prefix)
      result[i] = {'bar_5m': aggregate_1m_to_nm(bars[i - 4:i + 1], 5)[0],
                   'orb_state': orb, 'vwap': vwap,
                   'vwap_std': compute_session_vwap_std(prefix, vwap),
                   'rvol': compute_time_of_day_rvol(self.cumulative(symbol, day)[i],
                            [self.cumulative(symbol, d)[i] for d in previous]),
                   'estimated_spread_pct': D('0.0005'), 'prev_daily_close': prev[-1].close,
                   'prev_day_high': max(b.high for b in prev),
                   'htf_ema': compute_higher_timeframe_ema(prefix, 60, 50), 'atr': atr[i]}
    return result

  @lru_cache(maxsize=None)
  def regime(self, symbol, day, i):
    prefix = self.sessions[symbol][day][:i + 1]
    if len(prefix) < 30:
      return None
    clf = VolatilityRegimeClassifier(min_bars=30, max_iter=20)
    clf.fit([float(b.close) for b in prefix], [float(b.high) for b in prefix], [float(b.low) for b in prefix])
    return clf.predict_current()


@dataclass(frozen=True)
class Variant:
  name: str
  strategy: dict
  risk: dict


def variants():
  return [Variant('baseline', {}, {}), Variant('vwap_cap', {'require_vwap_volatility_cap': True}, {}),
          Variant('two_day_high', {'require_two_day_high_breakout': True}, {}),
          Variant('regime', {'require_regime_filter': True}, {}),
          Variant('macro', {'require_macro_trend_alignment': True}, {}),
          Variant('trail_1R_halfR', {}, {'activation_R': '1', 'drop_R': '0.5'}),
          Variant('trail_2R_1R', {}, {'activation_R': '2', 'drop_R': '1'})]


def config_for(profile, variant):
  cfg = load_app_config(execution_mode='PAPER', risk_profile_name=profile, database_url='sqlite:///:memory:')
  cfg = cfg.model_copy(deep=True)
  for key, value in variant.strategy.items():
    setattr(cfg.strategy, key, value)
  risk = cfg.strategy.risk_profiles[profile]
  if variant.risk:
    risk.trailing_activation_pct = risk.initial_stop_pct * D(variant.risk['activation_R'])
    risk.trailing_drop_pct = risk.initial_stop_pct * D(variant.risk['drop_R'])
  return cfg


def simulate(features, dates, profile, variant, symbols=SYMBOLS):
  cfg = config_for(profile, variant)
  rp = cfg.strategy.risk_profiles[profile]
  registry = InstrumentRegistry()
  costs = NSECostEngine(cfg.costs[cfg.active_cost_profile])
  risk = RiskEngine(rp, costs, entry_cutoff_ist=cfg.strategy.entry_cutoff_ist, registry=registry)
  strategy = ORBStrategyEngine(cfg.strategy, registry)
  capital = cash = rp.reference_capital
  positions, pending = {}, {}
  trades, curve = [], [capital]
  rejections = Counter()
  for day in dates:
    risk.reset_kill_switch()
    daily_realized = D(0)
    data = {s: features.sessions[s][day] for s in symbols}
    snapshots = {s: features.session(s, day) for s in symbols}
    # Fixed alphabetical order resolves simultaneous signals; all markets advance together.
    for i in range(375):
      for symbol in sorted(list(pending)):
        qty, orb_low, _ = pending.pop(symbol)
        bar = data[symbol][i]
        prev = snapshots[symbol][19]['prev_daily_close']
        _, upper = registry.compute_price_bands(symbol, prev)
        if bar.open >= upper:
          rejections[f'{symbol}:UPPER_CIRCUIT_FREEZE'] += 1
          continue
        buy = costs.compute_leg_costs('BUY', qty, bar.open)
        if buy.turnover_inr + buy.total_fees_inr > cash:
          rejections[f'{symbol}:NEXT_OPEN_CASH_SHORTFALL'] += 1
          continue
        cash -= buy.turnover_inr + buy.total_fees_inr
        levels = risk.compute_exit_levels(buy.effective_fill_price, orb_low)
        positions[symbol] = {'quantity': qty, 'buy': buy, 'levels': levels,
                             'peak': buy.effective_fill_price, 'activated': False,
                             'entry': bar.timestamp_utc.isoformat()}
      # Exits happen before signals. Both legs use existing cost calculator.
      for symbol in sorted(list(positions)):
        pos, bar = positions[symbol], data[symbol][i]
        lv = pos['levels']
        ev = risk.evaluate_position_bar_1m(bar.open, bar.high, bar.low, bar.close, bar.timestamp_utc,
              lv.initial_stop_price, lv.trailing_activation_price, lv.trailing_drop_pct, pos['activated'], pos['peak'])
        pos['activated'], pos['peak'] = ev.trailing_activated, ev.highest_price_since_entry
        if not ev.should_exit:
          continue
        prev = snapshots[symbol][19]['prev_daily_close']
        lower, _ = registry.compute_price_bands(symbol, prev)
        if ev.trigger_price <= lower:
          rejections[f'{symbol}:LOWER_CIRCUIT_FREEZE'] += 1
          continue
        sell = costs.compute_leg_costs('SELL', pos['quantity'], ev.trigger_price)
        buy = pos['buy']
        cash += sell.turnover_inr - sell.total_fees_inr
        raw = round_paise((sell.raw_price - buy.raw_price) * pos['quantity'])
        # Cash uses each leg's paisa-rounded turnover, not a rounded price difference.
        fill_gross = sell.turnover_inr - buy.turnover_inr
        net = fill_gross - buy.total_fees_inr - sell.total_fees_inr
        spread = buy.spread_cost_inr + sell.spread_cost_inr
        slip = buy.slippage_cost_inr + sell.slippage_cost_inr
        brokerage = buy.brokerage_inr + sell.brokerage_inr
        statutory = buy.statutory_taxes_inr + sell.statutory_taxes_inr
        rounding = raw - spread - slip - brokerage - statutory - net
        trades.append({'symbol': symbol, 'entry': pos['entry'], 'exit': bar.timestamp_utc.isoformat(),
                       'exit_reason': ev.exit_reason, 'quantity': pos['quantity'], 'raw_gross': raw,
                       'fill_gross': fill_gross, 'spread': spread, 'slippage': slip, 'brokerage': brokerage,
                       'statutory': statutory, 'rounding': rounding, 'net': net})
        daily_realized += net
        del positions[symbol]
      equity = cash + sum((p['quantity'] * data[s][i].close for s, p in positions.items()), D(0))
      # Conservative equity deducts estimated liquidation fees and sell friction.
      liquid_equity = cash + sum((costs.compute_leg_costs('SELL', p['quantity'], data[s][i].close).turnover_inr
                             - costs.compute_leg_costs('SELL', p['quantity'], data[s][i].close).total_fees_inr
                             for s, p in positions.items()), D(0))
      curve.append(liquid_equity)
      if i not in snapshots[symbols[0]]:
        continue
      for symbol in symbols:
        if symbol in positions or symbol in pending:
          continue
        snap = snapshots[symbol][i]
        args = {k: v for k, v in snap.items() if k != 'atr'}
        # Preserve baseline context: optional prior-high input only matters when enabled.
        sig = strategy.evaluate_5m_bar(**args)
        if not sig.triggered:
          continue
        deployed = sum((p['buy'].turnover_inr for p in positions.values()), D(0))
        reserved = sum((p[2] for p in pending.values()), D(0))
        unrealized = equity - cash - deployed - sum((p['buy'].total_fees_inr for p in positions.values()), D(0))
        dec = risk.evaluate_entry_signal(symbol, day, data[symbol][i].timestamp_utc,
              data[symbol][i].close, snap['orb_state'].orb_low, capital, cash - reserved,
              deployed + reserved, set(positions) | set(pending), daily_realized, unrealized,
              atr_value=snap['atr'], bar_volume=data[symbol][i].volume)
        if not dec.approved:
          rejections[f'{symbol}:{dec.reason_code}'] += 1
          continue
        # Fit the expensive HMM only if the signal can actually be funded. Risk
        # approval does not accept/reserve an order; that happens after all filters.
        if cfg.strategy.require_regime_filter:
          state = features.regime(symbol, day, i)
          if state is not None and state.regime.value not in cfg.strategy.allowed_regimes:
            rejections[f'{symbol}:REGIME'] += 1
            continue
        q = dec.approved_quantity
        reserve_leg = costs.compute_leg_costs('BUY', q, data[symbol][i].close)
        pending[symbol] = (q, snap['orb_state'].orb_low, reserve_leg.turnover_inr + reserve_leg.total_fees_inr)
        risk.record_order_accepted(day, symbol)
    if positions or pending:
      raise ValueError(f'{day}: positions not flat; liquidity constraints invalidate evaluation')
  m = metrics(trades, capital, curve)
  if abs(cash - capital - m['net']) > D('0.01'):
    raise ValueError('Cash/trade P&L reconciliation failed')
  return {'metrics': m, 'trades': trades, 'rejections': dict(sorted(rejections.items())),
          'gate': holdout_gate(m, rp.max_daily_loss_pct * 100)}


def improves(candidate, baseline):
  return (candidate['trades'] >= max(30, baseline['trades'] // 2)
          and candidate['net_expectancy'] > baseline['net_expectancy']
          and candidate['profit_factor'] > baseline['profit_factor'])


def write_report(report, output):
  dump(output / 'phase3_ablation_report.json', report)
  lines = ['# Phase 3 ORB ablation study', '', '**' + report['verdict'] + '**', '',
           'Offline PAPER research; production orb_v2.json unchanged. No candles filled or synthesized.', '',
           'Chronological holdout is previously exposed: its baseline performance was included in the earlier Phase 3 OOS run. '
           'New candidate selection uses training only, but this is not a pristine unseen confirmation sample.', '',
           f"Split: {len(report['split']['train'])} training dates (first {WARMUP} warmup only), "
           f"{len(report['split']['holdout'])} holdout dates. Exact dates and input/config hashes are in JSON.", '',
           'Shared portfolio per profile, fixed initial-capital sizing, chronological minute events, alphabetical simultaneous-signal priority, '
           'reserved pending cash/exposure/slots, next-minute-open fills, pessimistic stops and 15:00 liquidation. '
           'Train/holdout accounts start separately with profile capital. Max DD uses minute-by-minute liquidation equity including estimated exit costs; '
           'the gate conservatively uses the profile daily-loss percentage as the whole-period DD limit.', '',
           'Mechanism notes: baseline already requires close > VWAP; vwap_cap adds the existing 2.5-sigma exhaustion cap. '
           'two_day_high uses the existing previous-session-high predicate, not a new two-session maximum. '
           'macro is the existing same-symbol intraday 60m helper (permissive before three complete hourly bars; SMA fallback, not a warmed-up EMA50). '
           'No NIFTY macro series exists locally. Regime HMM uses only current-session prefixes, min_bars=30/max_iter=20 as in the backtester. '
           'Trail presets change only activation/drop at 1R/0.5R and 2R/1R using initial_stop_pct, without a profit target.', '',
           'Raw gross is the same executed trades/quantities at raw open/exit-trigger prices; it is an accounting attribution, '
           'not a zero-cost counterfactual strategy rerun. Fill prices affect stops and selection. Cost schedule is the frozen configured schedule '
           'applied throughout history, not date-specific historical statutory schedules.', '',
           '## Train and chronological holdout comparison', '',
           '| Profile | Variant | Split | Trades | Win % | Net PF | Gross exp INR | Net exp INR | Max DD % | Symbols + / - / flat | Gate |',
           '|---|---|---|---:|---:|---:|---:|---:|---:|---|---|']
  for profile, study in report['profiles'].items():
    if profile != next(iter(report['profiles'])):
      lines += ['', '| Profile | Variant | Split | Trades | Win % | Net PF | Gross exp INR | Net exp INR | Max DD % | Symbols + / - / flat | Gate |',
                '|---|---|---|---:|---:|---:|---:|---:|---:|---|---|']
    for name, result in study['variants'].items():
      for split in ('train', 'holdout'):
        m = result[split]['metrics']
        gate = result[split]['gate']['status'] if split == 'holdout' else 'selection only'
        lines.append(f"| {profile} | {name} | {split} | {m['trades']} | {m['win_pct']:.2f} | {m['profit_factor']:.3f} | "
                     f"{m['gross_expectancy']:.2f} | {m['net_expectancy']:.2f} | {m['max_dd_pct']:.3f} | "
                     f"{m['winners']} / {m['losers']} / {m['flat_symbols']} | {gate} |")
    lines += ['', f"{profile}: train-selected primary = **{study['primary']}**. " + ' '.join(study['notes']), '']
  lines += ['## Baseline loss attribution (train and holdout reported separately)', '',
            '| Profile | Split | Raw gross INR | Spread | Slippage | Brokerage | Statutory | Rounding | Net INR |',
            '|---|---|---:|---:|---:|---:|---:|---:|---:|']
  for profile, study in report['profiles'].items():
    for split in ('train', 'holdout'):
      m = study['attribution'][split]['total']
      lines.append('| ' + ' | '.join([profile, split] + [f"{m[k]:.2f}" for k in ('raw_gross', 'spread', 'slippage', 'brokerage', 'statutory', 'rounding', 'net')]) + ' |')
  lines += ['', '## Independent-symbol baseline diagnosis', '',
            'Each row uses its own profile-capital account, matching the earlier Phase 3 account convention. '
            'These are diagnostics, not a shared portfolio. They use the current chronological split and expanding prior-session RVOL, '
            'so they are not exact reproductions of the earlier fold resets.', '',
            '| Profile | Symbol | Trades | Raw gross INR | Spread | Slippage | Brokerage | Statutory | Net INR |',
            '|---|---|---:|---:|---:|---:|---:|---:|---:|']
  for profile, study in report['profiles'].items():
    for symbol, audit in study['independent_baseline'].items():
      m = audit['attribution']['total']
      lines.append('| ' + ' | '.join([profile, symbol, str(m['trades'])] + [f"{m[k]:.2f}" for k in ('raw_gross', 'spread', 'slippage', 'brokerage', 'statutory', 'net')]) + ' |')
  for group in ('exit_reason', 'entry_bucket', 'weekday'):
    lines += ['', f'## Baseline {group}', '', '| Profile | Split | Bucket | Trades | Win % | Net exp INR | Net INR |',
              '|---|---|---|---:|---:|---:|---:|']
    for profile, study in report['profiles'].items():
      for split in ('train', 'holdout'):
        for name, m in study['attribution'][split][group].items():
          lines.append(f"| {profile} | {split} | {name} | {m['trades']} | {m['win_pct']:.2f} | {m['net_expectancy']:.2f} | {m['net']:.2f} |")
  lines += ['', '## NANO sizing and rejection audit', '',
            'At Rs 5,000, risk budget is Rs 100 and fixed stop distance is 5%. Thus the one-share risk ceiling is roughly Rs 2,000, '
            'stricter than the Rs 4,000 deployment ceiling. ATR and existing reservations can tighten it further. '
            'Candidate-level counters and isolated RiskEngine decisions are in JSON.', '',
            '| Symbol | Min close | Max close | Closes above Rs 2,000 | Total bars |', '|---|---:|---:|---:|---:|']
  for symbol, audit in report['sizing'].items():
    lines.append(f"| {symbol} | {audit['min_close']} | {audit['max_close']} | {audit['above_risk_ceiling']} | {audit['bars']} |")
  lines += ['', report['recommendation'], '',
            'Holdout PASS requires >=100 portfolio trades, net PF >=1.25, positive net expectancy and DD within profile limit. '
            'Family results are descriptive multiple comparisons; no parameter promotion or live authorization follows from this study. '
            'Missing August-November sessions remain excluded, limiting regime coverage.']
  (output / 'phase3_ablation_report.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')


def main(argv=None):
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument('--data-dir', type=Path, default=ROOT / 'data/historical_1m')
  parser.add_argument('--output-dir', type=Path, default=ROOT / 'reports')
  args = parser.parse_args(argv)
  assert_paper_mode()
  if (args.output_dir / 'phase3_ablation_freeze.json').exists():
    raise ValueError('A frozen study already exists here; use a new --output-dir for an explicitly separate replication. Do not retune against the exposed holdout.')
  paths = [args.data_dir / (s + '_1m.csv') for s in SYMBOLS]
  quality = {}
  inputs = {str(p): digest(p) for p in paths}
  strategy_path = ROOT / 'config/strategy/orb_v2.json'
  config_hashes = {str(p.relative_to(ROOT)): digest(p) for p in (strategy_path,
                   ROOT / 'config/costs/nse_intraday_costs.json', ROOT / 'config/instruments/nse_nifty100.json')}
  features = Features(load_csvs(paths, skip_incomplete_sessions=True, data_quality=quality))
  train, holdout = chronological_split(features.dates)
  report = {'split': {'train': train, 'warmup': train[:WARMUP], 'holdout': holdout},
            'data_quality': quality, 'inputs_sha256': inputs, 'configuration_sha256': config_hashes,
            'holdout_pristine': False, 'profiles': {}, 'sizing': {}, 'freeze': {}}
  frozen = {}
  for profile in PROFILES:
    candidates = variants()
    study = {'variants': {}, 'notes': []}
    report['profiles'][profile] = study
    for variant in candidates:
      print(f'TRAIN {profile} {variant.name}', flush=True)
      study['variants'][variant.name] = {'definition': asdict(variant), 'train': simulate(features, train[WARMUP:], profile, variant)}
    study['independent_baseline'] = {}
    for symbol in SYMBOLS:
      study['independent_baseline'][symbol] = {'train': simulate(features, train[WARMUP:], profile, candidates[0], (symbol,))}
    baseline = study['variants']['baseline']['train']
    good = [v for v in candidates[1:5] if improves(study['variants'][v.name]['train']['metrics'], baseline['metrics'])]
    good.sort(key=lambda v: (study['variants'][v.name]['train']['metrics']['net_expectancy'], v.name), reverse=True)
    if len(good) >= 2:
      combined = Variant('combined_top_filters', {k: val for v in good[:2] for k, val in v.strategy.items()}, {})
      print(f'TRAIN {profile} combined_top_filters', flush=True)
      combined_train = simulate(features, train[WARMUP:], profile, combined)
      if improves(combined_train['metrics'], baseline['metrics']):
        candidates.append(combined)
        study['variants'][combined.name] = {'definition': asdict(combined), 'train': combined_train}
      else:
        study['rejected_combination_train'] = {'definition': asdict(combined), 'train': combined_train}
        study['notes'].append('Combined filters N/A for holdout: the combined Train result failed the predeclared PF/expectancy/sample improvement rule; full rejected Train result is in JSON.')
    else:
      study['notes'].append('Combined filters N/A: fewer than two single filters improve both Train PF and expectancy with >=30 trades and >=50% baseline count.')
    afternoon = [t for t in baseline['trades'] if time_bucket(t['entry']) == '12:00-14:30']
    if len(afternoon) >= 10 and metrics(afternoon, D(1))['net_expectancy'] < 0:
      cutoff = Variant('cutoff_1130', {'entry_cutoff_ist': '11:30'}, {})
      candidates.append(cutoff)
      print(f'TRAIN {profile} cutoff_1130', flush=True)
      study['variants'][cutoff.name] = {'definition': asdict(cutoff), 'train': simulate(features, train[WARMUP:], profile, cutoff)}
    else:
      study['notes'].append('Tighter cutoff N/A: Train has fewer than 10 afternoon trades or non-negative afternoon expectancy.')
    viable = [v for v in candidates[1:] if improves(study['variants'][v.name]['train']['metrics'], baseline['metrics'])]
    primary = max(viable, key=lambda v: (study['variants'][v.name]['train']['metrics']['net_expectancy'], v.name)).name if viable else 'baseline'
    study['primary'] = primary
    frozen[profile] = candidates
    report['freeze'][profile] = {'primary': primary, 'variants': [asdict(v) for v in candidates]}
  # No holdout performance/feature reads above this point. Persist immutable review evidence first.
  report['freeze']['timestamp_utc'] = datetime.now(timezone.utc).isoformat()
  report['freeze']['inputs_sha256'] = inputs
  report['freeze']['configuration_sha256'] = config_hashes
  report['freeze']['research_source_sha256'] = digest(Path(__file__))
  report['freeze']['train_metrics'] = {p: {n: v['train']['metrics'] for n, v in s['variants'].items()} for p, s in report['profiles'].items()}
  freeze_path = args.output_dir / 'phase3_ablation_freeze.json'
  dump(freeze_path, report['freeze'])
  freeze_hash = digest(freeze_path)
  for profile, candidates in frozen.items():
    study = report['profiles'][profile]
    for variant in candidates:
      print(f'HOLDOUT ONCE {profile} {variant.name}', flush=True)
      study['variants'][variant.name]['holdout'] = simulate(features, holdout, profile, variant)
    capital = config_for(profile, candidates[0]).strategy.risk_profiles[profile].reference_capital
    study['attribution'] = {split: attribution(study['variants']['baseline'][split]['trades'], capital) for split in ('train', 'holdout')}
    for symbol, audit in study['independent_baseline'].items():
      audit['holdout'] = simulate(features, holdout, profile, candidates[0], (symbol,))
      audit['attribution'] = attribution(audit['train']['trades'] + audit['holdout']['trades'], capital)
  nano = config_for('NANO_5K', frozen['NANO_5K'][0])
  nr = nano.strategy.risk_profiles['NANO_5K']
  risk = RiskEngine(nr, NSECostEngine(nano.costs[nano.active_cost_profile]), registry=InstrumentRegistry())
  for symbol, sessions in features.sessions.items():
    bars = [bar for rows in sessions.values() for bar in rows]
    audit = {'min_close': min(b.close for b in bars), 'max_close': max(b.close for b in bars),
             'above_risk_ceiling': sum(b.close > D('2000') for b in bars), 'bars': len(bars)}
    bar = sessions[train[WARMUP]][30]
    decision = risk.evaluate_entry_signal(symbol, train[WARMUP], bar.timestamp_utc, bar.close, None,
                                          nr.reference_capital, nr.reference_capital, D(0), set(), D(0), D(0))
    audit['isolated_risk_decision'] = asdict(decision)
    report['sizing'][symbol] = audit
  if digest(freeze_path) != freeze_hash or any(digest(Path(p)) != sha for p, sha in inputs.items()):
    raise ValueError('Frozen candidates or source candles changed during execution')
  if any(digest(ROOT / p) != sha for p, sha in config_hashes.items()):
    raise ValueError('Production configuration changed during research')
  report['freeze_sha256'] = freeze_hash
  passed = [(p, n) for p, s in report['profiles'].items() for n, v in s['variants'].items() if v['holdout']['gate']['status'] == 'PASS']
  report['verdict'] = 'PASS (descriptive chronological holdout only)' if passed else 'FAIL: no variant clears the portfolio holdout bar'
  baseline_gross = sum((s['variants']['baseline']['holdout']['metrics']['raw_gross'] for s in report['profiles'].values()), D(0))
  if not passed:
    report['recommendation'] = ('LONG_ONLY 15m ORB lacks demonstrated net edge on this eight-stock universe in this sample. '
        + ('Next research pivot: measure raw breakout follow-through versus failed-breakout/mean-reversion behavior with matched time-of-day controls before tuning exits.'
           if baseline_gross <= 0 else 'Next research pivot: test a predeclared cost-aware breakout selection hypothesis using raw follow-through and turnover controls; do not optimize exit decimals.')
        + ' Validate any pivot on genuinely new, complete data; this exposed holdout cannot establish a fresh discovery.')
  else:
    report['recommendation'] = 'Some frozen variants meet descriptive numeric gates; obtain a genuinely unseen sample before claiming confirmation or promoting parameters.'
  write_report(report, args.output_dir)
  print(report['verdict'], flush=True)
  return 0


if __name__ == '__main__':
  raise SystemExit(main())
