"""Reproducible, paper-only CSV walk-forward validation; no broker connections."""
import argparse
from collections import defaultdict
import csv
from datetime import datetime, time
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.backtest.engine import EventDrivenBacktester
from app.core.clock import ensure_utc, to_ist
from app.core.config import load_app_config
from app.core.database import BacktestTradeRecord, PositionRecord, init_db
from app.core.execution_guard import assert_paper_mode
from app.data.instruments import InstrumentRegistry
from app.data.models import CandleBar
from app.research.walk_forward import session_walk_forward_folds

PROFILES = ("NANO_5K", "STANDARD_RESEARCH_100K")


def validation_gate(trades, expectancy, drawdown_pct, limit_pct, historical=True):
  checks = {"minimum_100_oos_trades": trades >= 100,
            "positive_net_expectancy": expectancy.is_finite() and expectancy > 0,
            "drawdown_within_limit": limit_pct.is_finite() and limit_pct >= 0 and drawdown_pct.is_finite() and Decimal("0") <= drawdown_pct <= limit_pct,
            "historical_input": historical}
  return {"status": "PASS" if all(checks.values()) else "FAIL", "checks": checks}


def load_csvs(paths, skip_incomplete_sessions=False, data_quality=None):
  by_symbol = defaultdict(list)
  seen = set()
  registry = InstrumentRegistry()
  for path in sorted(paths):
    with path.open(encoding="utf-8-sig", newline="") as stream:
      reader = csv.DictReader(stream)
      required = {"symbol", "timestamp_utc", "open", "high", "low", "close", "volume"}
      if not required <= set(reader.fieldnames or []):
        raise ValueError(f"{path.name}: required columns are {sorted(required)}")
      for row in reader:
        symbol = row["symbol"].strip().upper()
        if registry.get(symbol) is None:
          raise ValueError(f"Symbol {symbol} is absent from the backtest instrument registry")
        if row.get("source", "").upper().startswith(("SYNTHETIC", "SIMULATED", "UNIT_TEST", "FIXTURE")):
          raise ValueError("Synthetic/fixture candles cannot establish historical validation")
        if row.get("interval_minutes", "1") != "1":
          raise ValueError("Only one-minute candles are accepted")
        stamp = ensure_utc(datetime.fromisoformat(row["timestamp_utc"].replace("Z", "+00:00")))
        if stamp.second or stamp.microsecond or not time(9, 15) <= to_ist(stamp).time() <= time(15, 30):
          raise ValueError("Candle must be minute-aligned during the regular NSE session")
        key = (symbol, stamp)
        if key in seen:
          raise ValueError(f"Duplicate candle: {symbol} {stamp.isoformat()}")
        seen.add(key)
        prices = {name: Decimal(row[name]) for name in ("open", "high", "low", "close")}
        if any(not value.is_finite() or value <= 0 for value in prices.values()):
          raise ValueError("Prices must be finite and positive")
        if not prices["low"] <= min(prices["open"], prices["close"]) <= max(prices["open"], prices["close"]) <= prices["high"]:
          raise ValueError("Invalid OHLC envelope")
        volume = int(row["volume"])
        if volume < 0:
          raise ValueError("Volume cannot be negative")
        by_symbol[symbol].append(CandleBar(symbol=symbol, timestamp_utc=stamp, volume=volume,
                                         source="HISTORICAL_CSV", **prices))
  for symbol, bars in by_symbol.items():
    bars.sort(key=lambda bar: bar.timestamp_utc)
    sessions = defaultdict(set)
    for bar in bars:
      local = to_ist(bar.timestamp_utc)
      sessions[local.date()].add(local.hour * 60 + local.minute)
    required_minutes = set(range(9 * 60 + 15, 15 * 60 + 30))
    missing = {day.isoformat(): [f"{minute // 60:02d}:{minute % 60:02d}" for minute in sorted(required_minutes - minutes)]
               for day, minutes in sorted(sessions.items()) if not required_minutes <= minutes}
    if data_quality is not None:
      data_quality[symbol] = {"input_sessions": len(sessions), "complete_sessions": len(sessions) - len(missing),
                              "incomplete_sessions": len(missing), "excluded_dates": list(missing) if skip_incomplete_sessions else [],
                              "missing_minutes_ist": missing}
    if missing and not skip_incomplete_sessions:
      raise ValueError(f"{symbol}: incomplete regular session (09:15 through 15:29 required)")
    if missing:
      # Exclude whole sessions only. Never create or change a source candle.
      by_symbol[symbol] = [bar for bar in bars if to_ist(bar.timestamp_utc).date().isoformat() not in missing]
    if not by_symbol[symbol]:
      raise ValueError(f"{symbol}: no complete regular sessions remain")
    if data_quality is not None:
      data_quality[symbol]["retained_start"] = to_ist(by_symbol[symbol][0].timestamp_utc).date().isoformat()
      data_quality[symbol]["retained_end"] = to_ist(by_symbol[symbol][-1].timestamp_utc).date().isoformat()
  if not by_symbol:
    raise ValueError("No historical candles supplied")
  return by_symbol


def training_volumes(bars):
  """Same-minute cumulative volume distributions, using training data only."""
  volumes = defaultdict(list)
  cumulative = 0
  previous = None
  for bar in bars:
    local = to_ist(bar.timestamp_utc)
    if local.date() != previous:
      cumulative = 0
      previous = local.date()
    cumulative += bar.volume
    volumes[local.strftime("%H:%M")].append(cumulative)
  return dict(volumes)


def evaluate_symbol(symbol, bars, profile, train_sessions, test_sessions, slippage_multiplier):
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name=profile, database_url="sqlite:///:memory:")
  risk = cfg.strategy.risk_profiles[profile]
  cost = cfg.costs[cfg.active_cost_profile]
  initial = risk.reference_capital
  capital = initial
  equity = peak = initial
  drawdown = Decimal("0")
  pnls = []
  fees = Decimal("0")
  folds = []
  for training, testing in session_walk_forward_folds(bars, train_sessions, test_sessions):
    if capital <= 0:
      raise ValueError("OOS capital exhausted; later folds cannot be evaluated")
    fold_cfg = cfg.model_copy(deep=True)
    fold_cfg.strategy.risk_profiles[profile].reference_capital = capital
    conn, sessions = init_db("sqlite:///:memory:")
    try:
      with sessions() as db:
        engine = EventDrivenBacktester(db, fold_cfg)
        summary = engine.run_backtest(
            {symbol: testing}, {symbol: training[-1].close},
            dataset_id="PHASE3_HISTORICAL_CSV_OOS",
            custom_slippage_pct=cost.slippage_pct * slippage_multiplier,
            historical_volumes_by_minute={symbol: training_volumes(training)},
        )
        if db.query(PositionRecord).filter_by(status="OPEN").all():
          raise ValueError("OOS window ended with an open position")
        trades = db.query(BacktestTradeRecord).order_by(BacktestTradeRecord.id.asc()).all()
        for trade in trades:
          pnl = Decimal(str(trade.net_pnl_inr))
          pnls.append(pnl)
          fees += Decimal(str(trade.total_fees_inr))
          equity += pnl
          peak = max(peak, equity)
          drawdown = max(drawdown, (peak - equity) / peak * Decimal("100"))
        capital = equity
        folds.append({"training_end": training[-1].timestamp_utc.isoformat(),
                      "oos_start": testing[0].timestamp_utc.isoformat(),
                      "oos_end": testing[-1].timestamp_utc.isoformat(), "trades": summary.total_trades})
    finally:
      conn.close()
  count = len(pnls)
  wins = sum(pnl > 0 for pnl in pnls)
  profits = sum((pnl for pnl in pnls if pnl > 0), Decimal("0"))
  losses = -sum((pnl for pnl in pnls if pnl < 0), Decimal("0"))
  expectancy = sum(pnls, Decimal("0")) / count if count else Decimal("0")
  limit = risk.max_daily_loss_pct * Decimal("100")
  return {"profile": profile, "symbol": symbol, "total_oos_trades": count,
          "win_rate_pct": str(Decimal(wins * 100) / count if count else Decimal("0")),
          "profit_factor": str(profits / losses) if losses else ("Infinity" if profits else "0"),
          "max_drawdown_pct": str(drawdown), "net_expectancy_inr": str(expectancy),
          "statutory_and_broker_fees_inr": str(fees), "initial_capital_inr": str(initial),
          "ending_capital_inr": str(capital), "drawdown_limit_pct": str(limit),
          "cost_version": cfg.cost_version, "cost_profile": cost.model_dump(mode="json"),
          "slippage_multiplier": str(slippage_multiplier),
          "gate": validation_gate(count, expectancy, drawdown, limit), "folds": folds}


def write_report(report, output):
  output.mkdir(parents=True, exist_ok=True)
  (output / "phase3_oos_summary.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  lines = ["# Phase 3 OOS validation", "", f"Overall gate: **{report['status']}**", "",
           "Each profile/symbol is an independent account. Parameters are frozen; expanding training windows supply only prior-session prices and same-minute volume history.", "",
           "Drawdown is measured on realized closed-trade equity, continuously across OOS folds. The overall drawdown gate conservatively uses the profile daily-loss percentage; this does not prove an intraday mark-to-market limit.", "",
           "| Profile | Symbol | OOS trades | Win % | Profit factor | Max DD % | Net expectancy INR | Gate |",
           "|---|---|---:|---:|---:|---:|---:|---|"]
  for result in report["results"]:
    cells = [result["profile"], result["symbol"], str(result["total_oos_trades"]),
             f"{Decimal(result['win_rate_pct']):.2f}", f"{Decimal(result['profit_factor']):.4f}",
             f"{Decimal(result['max_drawdown_pct']):.4f}", f"{Decimal(result['net_expectancy_inr']):.2f}"]
    lines.append("| " + " | ".join(cells) + f" | {result['gate']['status']} |")
  quality = report.get("data_quality", {})
  if quality:
    lines += ["", "## Session completeness", "",
              f"Policy: **{report.get('session_policy', 'STRICT')}**. No OHLCV values were filled, interpolated, or changed.", "",
              "| Symbol | Input sessions | Complete sessions | Excluded sessions | Retained dates |",
              "|---|---:|---:|---:|---|"]
    for symbol, audit in sorted(quality.items()):
      lines.append(f"| {symbol} | {audit['input_sessions']} | {audit['complete_sessions']} | {len(audit['excluded_dates'])} | {audit.get('retained_start', 'N/A')} to {audit.get('retained_end', 'N/A')} |")
    groups = {}
    for symbol, audit in sorted(quality.items()):
      if audit["excluded_dates"]:
        groups.setdefault(tuple(audit["excluded_dates"]), []).append(symbol)
    for dates, symbols in groups.items():
      lines += ["", f"Exact excluded dates ({len(dates)} per symbol) for {', '.join(symbols)}:", "", ", ".join(dates)]
    if groups:
      lines += ["", "Results are conditional on complete-session selection. Missing recent sessions are not evidence of current-regime performance. Exact missing IST minutes for every date are recorded in the JSON report."]
  if report.get("error"):
    lines += ["", report["error"]]
  lines += ["", "PASS requires at least 100 disjoint OOS trades, positive expectancy after configured fees/spread/slippage, and drawdown within the stated limit for every profile/symbol. CSV hashes establish reproducibility, not independent proof of exchange provenance."]
  (output / "phase3_oos_summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv=None):
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--csv", nargs="+", type=Path, default=[])
  parser.add_argument("--data-dir", type=Path, default=ROOT / "data/historical_1m")
  parser.add_argument("--train-sessions", type=int, default=20)
  parser.add_argument("--test-sessions", type=int, default=20)
  parser.add_argument("--slippage-multiplier", type=Decimal, default=Decimal("1"))
  parser.add_argument("--output-dir", type=Path, default=ROOT / "reports")
  parser.add_argument("--skip-incomplete-sessions", action="store_true",
                      help="Explicitly exclude whole incomplete sessions and report their dates; never fill missing candles")
  args = parser.parse_args(argv)
  report = {"status": "FAIL", "results": [], "inputs": [], "drawdown_basis": "REALIZED_CLOSED_TRADE_EQUITY",
            "session_policy": "SKIP_INCOMPLETE_SESSIONS" if args.skip_incomplete_sessions else "STRICT", "data_quality": {}}
  try:
    assert_paper_mode()
    if not args.slippage_multiplier.is_finite() or args.slippage_multiplier < 1:
      raise ValueError("Slippage multiplier must be finite and at least 1")
    if not args.csv:
      args.csv = sorted(args.data_dir.glob("*.csv"))
    if not args.csv:
      report["status"] = "PENDING_DATA"
      raise ValueError("PENDING_DATA: no historical CSV files present; no 100-trade evidence exists.")
    report["inputs"] = [{"file": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()} for path in sorted(args.csv)]
    bars_by_symbol = load_csvs(args.csv, args.skip_incomplete_sessions, report["data_quality"])
    report["configuration_sha256"] = {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in (ROOT / "config/strategy/orb_v2.json", ROOT / "config/costs/nse_intraday_costs.json", ROOT / "config/instruments/nse_nifty100.json", ROOT / "config/instruments.json")}
    for profile in PROFILES:
      for symbol, bars in sorted(bars_by_symbol.items()):
        report["results"].append(evaluate_symbol(symbol, bars, profile, args.train_sessions, args.test_sessions, args.slippage_multiplier))
    report["status"] = "PASS" if all(result["gate"]["status"] == "PASS" for result in report["results"]) else "FAIL"
  except (ValueError, OSError, ArithmeticError, RuntimeError) as exc:
    report["error"] = str(exc)
  write_report(report, args.output_dir)
  print(f"{report['status']}: {args.output_dir / 'phase3_oos_summary.md'}")
  if report["status"] == "PENDING_DATA":
    print("Expected filename: SYMBOL_1m.csv, e.g. TATASTEEL_1m.csv")
    print("Columns: symbol,timestamp_utc,open,high,low,close,volume; optional interval_minutes=1,source")
    print("Timestamps: timezone-aware ISO 8601; complete regular IST sessions 09:15–15:29.")
    print("Read-only broker download (run yourself with ANGEL credentials and PAPER mode):")
    print("python scripts/download_historical_candles.py --symbols TATASTEEL,ITC,WIPRO,NTPC,POWERGRID,RELIANCE,TCS,SBIN --start-date 2025-11-21 --end-date 2026-11-20 --db-url sqlite:///./data/historical_download.db --csv-dir ./data/historical_1m")
    return 2
  return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
  raise SystemExit(main())
