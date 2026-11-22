"""Offline PAPER trap-fade and mean-reversion research; no broker or config writes."""
from __future__ import annotations

import argparse
from collections import defaultdict, deque, Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.clock import to_ist
from app.core.execution_guard import assert_paper_mode
from app.core.money import round_paise, round_price, round_to_tick
from app.data.instruments import InstrumentRegistry
from app.execution.costs import NSECostEngine
from app.market.indicators import compute_atr_series
from scripts.run_orb_ablation_study import (
    Features, PROFILES, SYMBOLS, WARMUP, Variant, chronological_split, config_for, digest, dump,
)
from scripts.run_phase3_validation import load_csvs

D = Decimal
MINUTE = timedelta(minutes=1)
SETUPS = ('trap_fade', 'vwap_1_5', 'vwap_2_0', 'opening_drive')
HORIZONS = ('15m', '30m', '60m', '1500')
RULES = {
    'bars': '1m; OHLCV timestamp denotes bar OPEN; knowledge timestamp is open + 1 minute',
    'trap': 'first close outside 15m ORB from inside, then strictly inside within 1-3 closed bars; 09:30-11:30 confirmation',
    'vwap': 'prior-bar |close-VWAP| / rolling30 volume-weighted std around session VWAP >=1.5 or >=2; reversal close/body; 09:45-14:00 confirmation',
    'drive': 'first15 close versus prior close >=1% absolute; first opposing close/body during 09:30-10:30',
    'dedup': 'first confirmation per setup/direction/symbol/session',
    'stop': 'beyond known setup extreme by one tick, at least 1.5 causal ATR14 from signal close',
    'target': 'fixed at confirmation: ORB midpoint for traps; session VWAP otherwise',
    'passive': 'signal-close tick-rounded limit, strictly subsequent trade-through; expires after 3 bars; no entry spread/slippage; normal fees and full exit friction',
    'fills': 'next-open market; pending orders reserve cash/exposure/slots; stop before target; no target exit on entry bar; 15:00 open forced liquidation',
    'selection': '30m raw and matched-control excess >0, >=100 events, >=30 per direction, positive excess on >=5/8 symbols; best threshold per family; top2 families by excess',
    'fallback': 'if fewer than 2 qualify, only qualified families are simulated; if none qualify, top2 families are exploratory cost benchmarks and cannot GO',
    'capital': 'profile cash/risk/deployment/position/sector/daily caps; no leverage on shorts; fixed initial-capital sizing; one accepted trade per symbol/day',
    'scope': 'standalone setup exits; ORB-specific fixed stops and cost-to-risk rejection are not applied, so cost drag can be measured',
    'go': 'train-qualified; positive holdout net expectancy, net PF>=1.25, gross>=2x actual friction in BOTH bps and INR, >=5 positive symbols and winners>losers, DD within profile daily-loss percentage',
}


@dataclass(frozen=True)
class Signal:
  setup: str
  symbol: str
  day: str
  index: int
  known_at: datetime
  side: int
  price: Decimal
  stop: Decimal
  target: Decimal


def signal_events(bars, prev_close, tick, as_of):
  """Only closed prefixes affect events. No forward return is used in this function."""
  if as_of.tzinfo is None:
    raise ValueError('as_of must be timezone-aware')
  closed = [b for b in bars if b.timestamp_utc + MINUTE <= as_of]
  if len(closed) < 16:
    return []
  atr = compute_atr_series(closed, 14)
  hi, lo = max(b.high for b in closed[:15]), min(b.low for b in closed[:15])
  midpoint = (hi + lo) / 2
  drive = (closed[14].close / prev_close - 1) if prev_close > 0 else D(0)
  seen, events = set(), []
  pv, vol = D(0), 0
  window = deque()
  wv, wp, wp2 = 0, D(0), D(0)
  previous_z = D(0)
  outside = None
  run_hi, run_lo = closed[0].high, closed[0].low
  for i, bar in enumerate(closed):
    tp = (bar.high + bar.low + bar.close) / 3
    pv += tp * bar.volume
    vol += bar.volume
    window.append((bar.volume, tp))
    wv += bar.volume
    wp += tp * bar.volume
    wp2 += tp * tp * bar.volume
    if len(window) > 30:
      old_v, old_p = window.popleft()
      wv -= old_v
      wp -= old_v * old_p
      wp2 -= old_v * old_p * old_p
    vwap = round_price(pv / vol) if vol else bar.close
    variance = max(D(0), wp2 / wv - 2 * vwap * wp / wv + vwap * vwap) if wv else D(0)
    std = variance.sqrt() if variance > 0 else D(0)
    z = (bar.close - vwap) / std if std > 0 else D(0)
    run_hi, run_lo = max(run_hi, bar.high), min(run_lo, bar.low)
    if i < 15:
      previous_z = z
      continue
    clock = to_ist(bar.timestamp_utc + MINUTE)
    minute = clock.hour * 60 + clock.minute
    proposals = []
    if 570 <= minute <= 690:
      if outside is not None:
        start, direction, extreme = outside
        extreme = max(extreme, bar.high) if direction == 1 else min(extreme, bar.low)
        outside = (start, direction, extreme)
        if 1 <= i - start <= 3 and lo < bar.close < hi:
          proposals.append(('trap_fade', -direction, extreme, midpoint))
          outside = None
        elif i - start >= 3:
          outside = None
      if outside is None and lo <= closed[i - 1].close <= hi:
        if bar.close > hi:
          outside = (i, 1, bar.high)
        elif bar.close < lo:
          outside = (i, -1, bar.low)
    reversal_short = bar.close < closed[i - 1].close and bar.close < bar.open
    reversal_long = bar.close > closed[i - 1].close and bar.close > bar.open
    if 585 <= minute <= 840 and i >= 30:
      for threshold, name in ((D('1.5'), 'vwap_1_5'), (D('2.0'), 'vwap_2_0')):
        if previous_z >= threshold and reversal_short:
          proposals.append((name, -1, max(closed[i - 1].high, bar.high), vwap))
        if previous_z <= -threshold and reversal_long:
          proposals.append((name, 1, min(closed[i - 1].low, bar.low), vwap))
    if 570 <= minute <= 630 and abs(drive) >= D('.01'):
      if drive > 0 and reversal_short:
        proposals.append(('opening_drive', -1, run_hi, vwap))
      if drive < 0 and reversal_long:
        proposals.append(('opening_drive', 1, run_lo, vwap))
    for name, side, extreme, target in proposals:
      if (name, side) in seen or atr[i] is None:
        continue
      stop = (min(extreme - tick, bar.close - atr[i] * D('1.5')) if side == 1
              else max(extreme + tick, bar.close + atr[i] * D('1.5')))
      stop = round_to_tick(stop, tick, direction='DOWN' if side == 1 else 'UP')
      events.append(Signal(name, bar.symbol, clock.date().isoformat(), i, bar.timestamp_utc + MINUTE,
                           side, bar.close, stop, target))
      seen.add((name, side))
    previous_z = z
  return events


def passive_fill(signal, bar, limit, as_of):
  if bar.timestamp_utc < signal.known_at:
    return False
  if as_of < bar.timestamp_utc + MINUTE:
    return False
  return bar.low < limit if signal.side == 1 else bar.high > limit


def raw_forward(bars, index, horizon):
  j = index + 1
  end = 344 if horizon == '1500' else j + int(horizon[:-1]) - 1
  if j >= len(bars) or end >= len(bars) or j > end:
    return None
  return (bars[end].close / bars[j].open - 1) * 10000


def forward_diagnostic(sessions, dates, events):
  @lru_cache(maxsize=None)
  def controls(symbol, index, horizon):
    vals = [raw_forward(sessions[symbol][day], index, horizon) for day in dates]
    vals = [v for v in vals if v is not None]
    return sum(vals, D(0)), len(vals)
  grouped = defaultdict(list)
  for event in events:
    for horizon in HORIZONS:
      raw = raw_forward(sessions[event.symbol][event.day], event.index, horizon)
      total, n = controls(event.symbol, event.index, horizon)
      if raw is None or n < 2:
        continue
      control = (total - raw) / (n - 1)
      row = (event.side * raw, event.side * control, event.symbol)
      for direction in ('LONG' if event.side == 1 else 'SHORT', 'Combined'):
        grouped[(event.setup, direction, horizon)].append(row)
  out = {}
  for setup in SETUPS:
    out[setup] = {}
    for direction in ('LONG', 'SHORT', 'Combined'):
      out[setup][direction] = {}
      for horizon in HORIZONS:
        rows = grouped[(setup, direction, horizon)]
        by_symbol = {}
        for symbol in SYMBOLS:
          values = [raw - control for raw, control, sym in rows if sym == symbol]
          by_symbol[symbol] = sum(values, D(0)) / len(values) if values else D(0)
        out[setup][direction][horizon] = {
            'events': len(rows), 'raw_bps': sum((r[0] for r in rows), D(0)) / len(rows) if rows else D(0),
            'control_bps': sum((r[1] for r in rows), D(0)) / len(rows) if rows else D(0),
            'excess_bps': sum((r[0] - r[1] for r in rows), D(0)) / len(rows) if rows else D(0),
            'symbol_excess_bps': by_symbol, 'positive_symbols': sum(v > 0 for v in by_symbol.values())}
  return out


def choose_setups(diagnostic):
  eligible = {}
  for setup in SETUPS:
    m = diagnostic[setup]['Combined']['30m']
    eligible[setup] = (m['events'] >= 100 and m['raw_bps'] > 0 and m['excess_bps'] > 0
                       and m['positive_symbols'] >= 5
                       and all(diagnostic[setup][side]['30m']['events'] >= 30 for side in ('LONG', 'SHORT')))
  ranked = sorted(SETUPS, key=lambda s: (diagnostic[s]['Combined']['30m']['excess_bps'], s), reverse=True)
  qualified = [s for s in ranked if eligible[s]]
  selected, families = [], set()
  for setup in qualified or ranked:
    family = 'vwap' if setup.startswith('vwap') else setup
    if family not in families:
      selected.append(setup)
      families.add(family)
    if len(selected) == 2:
      break
  return selected, eligible


def summarize(trades, capital, curve, submitted, filled, rejected):
  n = len(trades)
  total = lambda key: sum((t[key] for t in trades), D(0))
  gains = sum((t['net_inr'] for t in trades if t['net_inr'] > 0), D(0))
  losses = -sum((t['net_inr'] for t in trades if t['net_inr'] < 0), D(0))
  peak, dd = capital, D(0)
  for equity in curve:
    peak = max(peak, equity)
    dd = max(dd, (peak - equity) / peak * 100)
  by_symbol = {s: sum((t['net_inr'] for t in trades if t['symbol'] == s), D(0)) for s in SYMBOLS}
  return {'trades': n, 'submitted_orders': submitted, 'filled_orders': filled,
          'fill_pct': D(filled * 100) / submitted if submitted else D(0),
          'win_pct': D(sum(t['net_inr'] > 0 for t in trades) * 100) / n if n else D(0),
          'profit_factor': gains / losses if losses else (D('Infinity') if gains else D(0)),
          'max_dd_pct': dd, 'symbol_net_inr': by_symbol,
          'winners': sum(v > 0 for v in by_symbol.values()), 'losers': sum(v < 0 for v in by_symbol.values()),
          'flat': sum(v == 0 for v in by_symbol.values()), 'rejections': dict(sorted(rejected.items())),
          **{key: total(key) / n if n else D(0) for key in ('gross_bps', 'friction_bps', 'gross_inr', 'friction_inr', 'net_inr')},
          'total_net_inr': total('net_inr')}


def go_gate(m, qualified, dd_limit):
  checks = {'train_qualified': qualified, 'gross_2x_friction_bps': m['gross_bps'] > 0 and m['gross_bps'] >= 2 * m['friction_bps'],
            'gross_2x_friction_inr': m['gross_inr'] > 0 and m['gross_inr'] >= 2 * m['friction_inr'],
            'net_pf_1_25': m['profit_factor'] >= D('1.25'), 'positive_expectancy': m['net_inr'] > 0,
            'positive_breadth': m['winners'] >= 5 and m['winners'] > m['losers'],
            'drawdown_within_profile_limit': m['max_dd_pct'] <= dd_limit}
  return {'status': 'GO_MEAN_REVERSION' if all(checks.values()) else 'PIVOT_TO_SWING', 'checks': checks}


def simulate(sessions, dates, events, setup, profile, mode, symbols=SYMBOLS):
  cfg = config_for(profile, Variant('baseline', {}, {}))
  rp, cp = cfg.strategy.risk_profiles[profile], cfg.costs[cfg.active_cost_profile]
  costs = NSECostEngine(cp)
  passive_costs = NSECostEngine(cp.model_copy(update={'half_spread_pct': D(0), 'slippage_pct': D(0), 'enable_market_impact': False}))
  registry = InstrumentRegistry()
  capital = cash = rp.reference_capital
  positions, pending = {}, {}
  trades, curve = [], [cash]
  rejected = Counter()
  submitted = filled = 0
  signal_map = defaultdict(list)
  for event in events:
    if event.setup == setup and event.symbol in symbols:
      signal_map[(event.day, event.index)].append(event)
  for day in dates:
    data = {s: sessions[s][day] for s in symbols}
    accepted, killed = set(), False
    day_start = cash
    for i in range(375):
      for symbol in sorted(list(pending)):
        event, qty, limit, reserve = pending[symbol]
        if i >= 345 or i > event.index + 3 or killed:
          del pending[symbol]
          continue
        bar = data[symbol][i]
        if mode == 'PASSIVE' and not passive_fill(event, bar, limit, bar.timestamp_utc + MINUTE):
          continue
        raw = bar.open if mode == 'MARKET' else limit
        entry_side = 'BUY' if event.side == 1 else 'SELL'
        entry = (costs if mode == 'MARKET' else passive_costs).compute_leg_costs(entry_side, qty, raw)
        exit_side = 'SELL' if event.side == 1 else 'BUY'
        stop_leg = costs.compute_leg_costs(exit_side, qty, event.stop)
        stop_loss = -event.side * (stop_leg.turnover_inr - entry.turnover_inr) + entry.total_fees_inr + stop_leg.total_fees_inr
        deployed = sum((p['entry'].turnover_inr for p in positions.values()), D(0))
        other_reserves = sum((v[3] for s, v in pending.items() if s != symbol), D(0))
        if (event.side * (entry.effective_fill_price - event.stop) <= 0 or event.side * (event.target - entry.effective_fill_price) <= 0
            or entry.turnover_inr + entry.total_fees_inr > cash - other_reserves
            or entry.turnover_inr > capital * rp.max_single_position_pct
            or deployed + other_reserves + entry.turnover_inr > capital * rp.max_capital_deployed_pct
            or stop_loss > capital * rp.max_risk_per_trade_pct):
          rejected['FILL_GAP_OR_FRICTION_RISK'] += 1
          del pending[symbol]
          continue
        cash -= entry.turnover_inr + entry.total_fees_inr
        positions[symbol] = {'event': event, 'entry': entry, 'qty': qty, 'index': i,
                             'timestamp': bar.timestamp_utc.isoformat()}
        filled += 1
        del pending[symbol]
      for symbol in sorted(list(positions)):
        pos, bar = positions[symbol], data[symbol][i]
        event, entry, qty = pos['event'], pos['entry'], pos['qty']
        raw, reason = None, None
        if i >= 345:
          raw, reason = bar.open, 'EOD_1500'
        elif event.side == 1:
          if bar.open <= event.stop or bar.low <= event.stop:
            raw, reason = min(bar.open, event.stop), 'STOP'
          elif i > pos['index'] and bar.high >= event.target:
            raw, reason = event.target, 'TARGET'
        else:
          if bar.open >= event.stop or bar.high >= event.stop:
            raw, reason = max(bar.open, event.stop), 'STOP'
          elif i > pos['index'] and bar.low <= event.target:
            raw, reason = event.target, 'TARGET'
        if raw is None:
          continue
        exit_leg = costs.compute_leg_costs('SELL' if event.side == 1 else 'BUY', qty, raw)
        gross = round_paise(event.side * (raw - entry.raw_price) * qty)
        net = event.side * (exit_leg.turnover_inr - entry.turnover_inr) - entry.total_fees_inr - exit_leg.total_fees_inr
        friction = gross - net
        cash += entry.turnover_inr + event.side * (exit_leg.turnover_inr - entry.turnover_inr) - exit_leg.total_fees_inr
        notional = entry.raw_price * qty
        trades.append({'symbol': symbol, 'direction': 'LONG' if event.side == 1 else 'SHORT',
                       'signal_known_at': event.known_at.isoformat(), 'entry': pos['timestamp'],
                       'exit': bar.timestamp_utc.isoformat(), 'exit_reason': reason, 'quantity': qty,
                       'entry_time_precision': 'bar containing trade-through' if mode == 'PASSIVE' else 'bar open',
                       'gross_inr': gross, 'friction_inr': friction, 'net_inr': net,
                       'gross_bps': gross / notional * 10000, 'friction_bps': friction / notional * 10000,
                       'entry_costs': asdict(entry), 'exit_costs': asdict(exit_leg)})
        del positions[symbol]
      liquidation_equity = cash
      for symbol, pos in positions.items():
        leg = costs.compute_leg_costs('SELL' if pos['event'].side == 1 else 'BUY', pos['qty'], data[symbol][i].close)
        liquidation_equity += pos['entry'].turnover_inr + pos['event'].side * (leg.turnover_inr - pos['entry'].turnover_inr) - leg.total_fees_inr
      curve.append(liquidation_equity)
      if liquidation_equity <= day_start - capital * rp.max_daily_loss_pct:
        killed = True
      if i >= 344 or killed:
        continue
      for event in sorted(signal_map[(day, i)], key=lambda e: (e.symbol, -e.side)):
        symbol = event.symbol
        if symbol in accepted or symbol in positions or symbol in pending:
          continue
        if len(positions) + len(pending) >= rp.max_open_positions:
          rejected['POSITION_CAP'] += 1
          continue
        sector = registry.get_sector(symbol)
        if sector != 'GENERAL' and sum(registry.get_sector(s) == sector for s in set(positions) | set(pending)) >= rp.max_positions_per_sector:
          rejected['SECTOR_CAP'] += 1
          continue
        tick = registry.get(symbol).tick_size
        limit = round_to_tick(event.price, tick, direction='DOWN' if event.side == 1 else 'UP')
        if event.side * (event.target - limit) <= 0 or event.side * (limit - event.stop) <= 0:
          rejected['TARGET_OR_STOP_WRONG_SIDE'] += 1
          continue
        deployed = sum((p['entry'].turnover_inr for p in positions.values()), D(0))
        reserved = sum((v[3] for v in pending.values()), D(0))
        usable = max(D(0), min(capital * rp.max_single_position_pct,
                     capital * rp.max_capital_deployed_pct - deployed - reserved, cash - reserved))
        qty = min(int(usable / limit), int(capital * rp.max_risk_per_trade_pct / abs(limit - event.stop)))
        # Include both legs' fees and stop-execution friction in the trade risk budget.
        while qty > 0:
          entry = (costs if mode == 'MARKET' else passive_costs).compute_leg_costs('BUY' if event.side == 1 else 'SELL', qty, limit)
          stop_leg = costs.compute_leg_costs('SELL' if event.side == 1 else 'BUY', qty, event.stop)
          stop_loss = -event.side * (stop_leg.turnover_inr - entry.turnover_inr) + entry.total_fees_inr + stop_leg.total_fees_inr
          if stop_loss <= capital * rp.max_risk_per_trade_pct and entry.turnover_inr + entry.total_fees_inr <= usable:
            break
          qty -= 1
        if qty < 1:
          rejected[f'{symbol}:QUANTITY_BELOW_ONE_SHARE'] += 1
          continue
        reserve = entry.turnover_inr + entry.total_fees_inr
        pending[symbol] = (event, qty, limit, reserve)
        accepted.add(symbol)
        submitted += 1
    if positions or pending:
      raise ValueError('Session not flat; fail closed without fabricated liquidation')
  m = summarize(trades, capital, curve, submitted, filled, rejected)
  if abs(cash - capital - m['total_net_inr']) > D('.01'):
    raise ValueError('Cash and trade P&L failed reconciliation')
  return {'metrics': m, 'trades': trades}


def collect_events(features, dates):
  registry = InstrumentRegistry()
  events = []
  for symbol in SYMBOLS:
    for day in dates:
      previous = max(d for d in features.dates if d < day)
      bars = features.sessions[symbol][day]
      events.extend(signal_events(bars, features.sessions[symbol][previous][-1].close,
                                  registry.get(symbol).tick_size, bars[-1].timestamp_utc + MINUTE))
  return events


def write_report(report, output):
  dump(output / 'phase3_mean_reversion_report.json', report)
  lines = ['# Phase 3 mean-reversion and failed-breakout study', '', '**' + report['verdict'] + '**', '',
           'Offline PAPER only. No production strategy edits or filled/forward-filled candles. '
           'The chronological holdout was exposed by earlier ORB research; these new rules were selected only on Train and evaluated once after freeze, '
           'but this is not a pristine unseen confirmation dataset.', '',
           'Train: 2025-11-21 through 2026-04-23, 102 sessions (20 warmup, 82 measured). '
           'Holdout: 2026-04-24 through 2026-07-31, 68 sessions; zero date overlap.', '',
           '## Predeclared rules', '']
  lines += [f'- **{key}:** {value}' for key, value in RULES.items()]
  lines += ['', 'Controls are the other dates in the same split, matched by symbol, entry minute, horizon and direction. '
            'They exclude the event date and are unconditional on setup. Returns start at the next bar open; 15/30/60m end at the corresponding closed bar; '
            '1500 means the 14:59 candle close, known at 15:00. Overlapping horizons/events are descriptive, not independent hypothesis tests. '
            'All returns are signed in the fade direction; continuation returns are their negatives. '
            'Holdout controls are retrospective diagnostics and never feed simulation or candidate selection.', '',
            '## Forward returns versus matched controls (bps)', '',
            '| Split | Setup | Side | N | +15 raw/control/excess | +30 raw/control/excess | +60 raw/control/excess | 15:00 raw/control/excess |',
            '|---|---|---|---:|---|---|---|---|']
  for split, diagnostic in report['forward'].items():
    for setup in SETUPS:
      for direction in ('LONG', 'SHORT', 'Combined'):
        row = diagnostic[setup][direction]
        cells = [split, setup, direction, str(row['30m']['events'])]
        cells += [' / '.join(f"{row[h][k]:.2f}" for k in ('raw_bps', 'control_bps', 'excess_bps')) for h in HORIZONS]
        lines.append('| ' + ' | '.join(cells) + ' |')
  lines += ['', '## Frozen selection', '', f"Selected setups: {', '.join(report['selected'])}.", '',
            'Qualification by Train 30m diagnostic: ' + ', '.join(f"{s}={report['qualified'][s]}" for s in SETUPS) + '.', '',
            '## Cost-realistic shared portfolios', '',
            '| Profile | Setup | Entry | Split | Trades | Fill % | Win % | Gross bps / INR | Friction bps / INR | Net exp INR | Net PF | Max DD % | + / - / 0 | Gate |',
            '|---|---|---|---|---:|---:|---:|---|---|---:|---:|---:|---|---|']
  for row in report['simulations']:
    m = row['result']['metrics']
    gate = row['gate']['status'] if row['split'] == 'holdout' else 'Train only'
    lines.append(f"| {row['profile']} | {row['setup']} | {row['mode']} | {row['split']} | {m['trades']} | {m['fill_pct']:.2f} | {m['win_pct']:.2f} | "
                 f"{m['gross_bps']:.2f} / {m['gross_inr']:.2f} | {m['friction_bps']:.2f} / {m['friction_inr']:.2f} | {m['net_inr']:.2f} | "
                 f"{m['profit_factor']:.3f} | {m['max_dd_pct']:.3f} | {m['winners']} / {m['losers']} / {m['flat']} | {gate} |")
  lines += ['', 'Long and short trades use the existing NSECostEngine with the correct BUY/SELL statutory sides. '
            'Passive entry zeroes only entry spread/slippage, retains all fees, and uses normal market exit friction. '
            'Friction includes fees, spread, slippage and turnover rounding. It is the mean raw gross minus net for the same trades, '
            'not an assumed fixed rate. Fill % counts filled/submitted risk-approved orders; unfilled passive orders incur no fees. '
            'Passive and market samples can differ because of fill selection; their difference is not a pure transaction-cost experiment. '
            'No queue, borrow-availability or price-impact calibration is claimed. Shorts reserve full notional collateral (no leverage). '
            'Frozen current fee and instrument schedules apply throughout history, not point-in-time historical schedules.', '',
            'Max DD uses minute liquidation equity including estimated exit costs. The profile daily-loss cap blocks new orders; '
            'the whole-period DD gate conservatively uses the same percentage. NANO eligibility uses the new setup stop and whole-share affordability, '
            'not ORB\'s unrelated fixed 5% stop. Accepted orders, even unfilled ones, consume that symbol\'s daily opportunity.', '',
            report['recommendation']]
  (output / 'phase3_mean_reversion_report.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')


def main(argv=None):
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument('--data-dir', type=Path, default=ROOT / 'data/historical_1m')
  parser.add_argument('--output-dir', type=Path, default=ROOT / 'reports')
  args = parser.parse_args(argv)
  assert_paper_mode()
  freeze_path = args.output_dir / 'phase3_mean_reversion_freeze.json'
  if freeze_path.exists():
    raise ValueError('Frozen study already exists. Use a new --output-dir for a separate replication; do not retune this holdout.')
  paths = [args.data_dir / (s + '_1m.csv') for s in SYMBOLS]
  inputs = {str(p): digest(p) for p in paths}
  config_paths = [ROOT / 'config/strategy/orb_v2.json', ROOT / 'config/costs/nse_intraday_costs.json',
                  ROOT / 'config/instruments/nse_nifty100.json']
  hashes = {str(p.relative_to(ROOT)): digest(p) for p in config_paths}
  quality = {}
  features = Features(load_csvs(paths, skip_incomplete_sessions=True, data_quality=quality))
  train, holdout = chronological_split(features.dates)
  if (len(train), train[0], train[-1], len(holdout), holdout[0], holdout[-1]) != (
      102, '2025-11-21', '2026-04-23', 68, '2026-04-24', '2026-07-31'):
    raise ValueError('This study requires the exact previously verified 170-session split')
  print('TRAIN forward-return diagnostics', flush=True)
  train_events = collect_events(features, train[WARMUP:])
  train_diag = forward_diagnostic(features.sessions, train[WARMUP:], train_events)
  selected, qualified = choose_setups(train_diag)
  report = {'rules': RULES, 'split': {'train': train, 'warmup': train[:WARMUP], 'holdout': holdout},
            'holdout_pristine': False, 'data_quality': quality, 'inputs_sha256': inputs,
            'configuration_sha256': hashes, 'selected': selected, 'qualified': qualified,
            'forward': {'train': train_diag}, 'simulations': []}
  for profile in PROFILES:
    for setup in selected:
      for mode in ('MARKET', 'PASSIVE'):
        print(f'TRAIN cost simulation {profile} {setup} {mode}', flush=True)
        result = simulate(features.sessions, train[WARMUP:], train_events, setup, profile, mode)
        report['simulations'].append({'profile': profile, 'setup': setup, 'mode': mode, 'split': 'train', 'result': result})
  freeze = {'timestamp_utc': datetime.now(timezone.utc).isoformat(), 'rules': RULES, 'selected': selected, 'qualified': qualified,
            'inputs_sha256': inputs, 'configuration_sha256': hashes, 'split': report['split'],
            'source_sha256': {str(p.relative_to(ROOT)): digest(p) for p in (Path(__file__), ROOT / 'app/execution/costs.py',
                ROOT / 'app/market/indicators.py', ROOT / 'scripts/run_orb_ablation_study.py', ROOT / 'scripts/run_phase3_validation.py')},
            'train_diagnostic': train_diag, 'train_simulation_metrics': [
                {k: v for k, v in row.items() if k != 'result'} | {'metrics': row['result']['metrics']} for row in report['simulations']]}
  dump(freeze_path, freeze)
  freeze_hash = digest(freeze_path)
  print('FROZEN; HOLDOUT diagnostics and simulations ONCE', flush=True)
  holdout_events = collect_events(features, holdout)
  report['forward']['holdout'] = forward_diagnostic(features.sessions, holdout, holdout_events)
  for profile in PROFILES:
    cfg = config_for(profile, Variant('baseline', {}, {}))
    limit = cfg.strategy.risk_profiles[profile].max_daily_loss_pct * 100
    for setup in selected:
      for mode in ('MARKET', 'PASSIVE'):
        print(f'HOLDOUT ONCE {profile} {setup} {mode}', flush=True)
        result = simulate(features.sessions, holdout, holdout_events, setup, profile, mode)
        report['simulations'].append({'profile': profile, 'setup': setup, 'mode': mode, 'split': 'holdout', 'result': result,
                                      'gate': go_gate(result['metrics'], qualified[setup], limit)})
  if any(digest(Path(p)) != sha for p, sha in inputs.items()) or any(digest(ROOT / p) != sha for p, sha in hashes.items()):
    raise ValueError('Inputs or production configurations changed during research')
  if digest(freeze_path) != freeze_hash:
    raise ValueError('Frozen candidate manifest changed during evaluation')
  report['freeze_sha256'] = freeze_hash
  report['verdict'] = ('GO_MEAN_REVERSION' if any(row.get('gate', {}).get('status') == 'GO_MEAN_REVERSION'
                         for row in report['simulations']) else 'PIVOT_TO_SWING')
  report['recommendation'] = ('Pivot B: research a multi-day swing/positional horizon on genuinely new data. '
      'No frozen intraday candidate clears the edge/friction, profitability and breadth bar. '
      'Measure overnight gaps, holding costs and corporate actions explicitly; this is a research recommendation, not evidence that swing has an edge.'
      if report['verdict'] == 'PIVOT_TO_SWING' else 'Numeric research gates pass for a frozen candidate. Obtain genuinely unseen data and borrow/liquidity evidence before confirmation; do not promote production parameters from this exposed sample.')
  write_report(report, args.output_dir)
  print(report['verdict'], flush=True)
  return 0


if __name__ == '__main__':
  raise SystemExit(main())
