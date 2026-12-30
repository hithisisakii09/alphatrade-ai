"""Unit tests for standalone read-only PAPER scanner STOCK_OPT_BO_V1."""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
import sys

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
  sys.path.insert(0, str(_REPO_ROOT))

from app.core.clock import IST
from scripts.research.stock_opt_bo_v1_scanner import (
    OpenPaperPosition,
    OptionQuote,
    OptStkContract,
    build_cost_engine,
    evaluate_open_position_exit,
    evaluate_signal_and_gates,
    load_config,
    select_contract,
    trading_days_between,
)


def _cfg():
  return load_config(_REPO_ROOT / "config" / "research" / "stock_opt_bo_v1.json")


def _now_entry():
  return datetime(2026, 12, 29, 10, 15, tzinfo=IST)


def _contract(symbol="BEL28JAN27420CE", token="9001", strike="420", opt_type="CE", expiry="28JAN2027", lot_size=100):
  return OptStkContract(
      symbol=symbol,
      token=token,
      name="BEL",
      strike=Decimal(strike),
      option_type=opt_type,
      expiry=expiry,
      lot_size=lot_size,
  )


def test_spread_gate_rejects_above_3_5_pct():
  cfg = _cfg()
  ce = build_cost_engine()
  sig, pos = evaluate_signal_and_gates(
      cfg=cfg,
      cost_engine=ce,
      now_ist=_now_entry(),
      symbol="BEL",
      direction="LONG",
      spot_price=Decimal("412.00"),
      nifty_regime="BULL",
      trigger_type="ORB_15M",
      rvol=Decimal("2.10"),
      contract=_contract(),
      dte=20,
      quote=OptionQuote(Decimal("10.00"), Decimal("10.60"), Decimal("10.30"), oi_lots=500, vol_lots=200),
  )
  assert sig["status"] == "REJECTED"
  assert sig["reject_reason"] == "SPREAD_EXCEEDS_MAX"
  assert pos is None


def test_fee_gate_rejects_above_1_5_pct():
  cfg = _cfg()
  ce = build_cost_engine()
  # Very low premium -> lot_notional = 0.50 * 1000 = 500 -> ~Rs.48 fee (~9.6% > 1.5%)
  sig, pos = evaluate_signal_and_gates(
      cfg=cfg,
      cost_engine=ce,
      now_ist=_now_entry(),
      symbol="BEL",
      direction="LONG",
      spot_price=Decimal("412.00"),
      nifty_regime="BULL",
      trigger_type="ORB_15M",
      rvol=Decimal("2.10"),
      contract=_contract(lot_size=1000),
      dte=20,
      quote=OptionQuote(Decimal("0.50"), Decimal("0.51"), Decimal("0.50"), oi_lots=500, vol_lots=200),
  )
  assert sig["status"] == "REJECTED"
  assert sig["reject_reason"] == "FEE_TO_NOTIONAL_EXCEEDED"
  assert pos is None


def test_dte_auto_rolls_to_next_expiry_and_dte_cutoff_forces_exit():
  today = _now_entry().date()
  near_c = _contract(symbol="BEL31DEC26420CE", expiry="31DEC2026")
  next_c = _contract(symbol="BEL28JAN27420CE", expiry="28JAN2027")
  assert trading_days_between(today, datetime(2026, 12, 31).date()) < 7
  chosen, dte, status = select_contract([near_c, next_c], Decimal("412.00"), "CE", today, min_dte_trading_days=7)
  assert status == "OK"
  assert chosen is not None and chosen.expiry == "28JAN2027"
  assert dte >= 7

  cfg = _cfg()
  ce = build_cost_engine()
  pos = OpenPaperPosition(
      trade_id="T_DTE",
      symbol="BEL",
      option_symbol=near_c.symbol,
      token=near_c.token,
      direction="LONG",
      expiry="31DEC2026",
      lot_size=100,
      lots=1,
      remaining_lots=1,
      entry_ts_ist=_now_entry(),
      entry_ask=Decimal("30.00"),
      entry_fill=Decimal("30.15"),
      entry_fees=Decimal("25.00"),
      entry_underlying_level=Decimal("412.00"),
      risk_inr=Decimal("900.00"),
      spread_cost_est=Decimal("50.00"),
      peak_bid=Decimal("30.00"),
  )
  ex = evaluate_open_position_exit(
      cfg=cfg,
      cost_engine=ce,
      pos=pos,
      now_ist=_now_entry() + timedelta(minutes=15),
      current_bid=Decimal("31.00"),
      underlying_15m_close=Decimal("415.00"),
  )
  assert ex is not None
  assert ex["exit_reason"] == "DTE_CUTOFF"


def test_risk_cap_rejects_one_lot_exceeding_1_5_pct_capital():
  cfg = _cfg()
  ce = build_cost_engine()
  # lot_size=500, ask=12.00 -> notional=6000 -> 30% risk = 1800 > 1500 (1.5% of 100,000)
  sig, pos = evaluate_signal_and_gates(
      cfg=cfg,
      cost_engine=ce,
      now_ist=_now_entry(),
      symbol="BEL",
      direction="LONG",
      spot_price=Decimal("412.00"),
      nifty_regime="BULL",
      trigger_type="ORB_15M",
      rvol=Decimal("2.10"),
      contract=_contract(lot_size=500),
      dte=20,
      quote=OptionQuote(Decimal("11.90"), Decimal("12.00"), Decimal("11.95"), oi_lots=500, vol_lots=200),
  )
  assert sig["status"] == "REJECTED"
  assert sig["reject_reason"] == "RISK_CAP_EXCEEDED"
  assert pos is None


def test_pessimistic_entry_and_exit_fills_and_all_exit_reasons():
  cfg = _cfg()
  ce = build_cost_engine()
  # Entry fill = ask * 1.005 (notional=4000, risk=1200 <= 1500, RT fee ~58 / 4000 = 1.45% <= 1.5%)
  sig, pos = evaluate_signal_and_gates(
      cfg=cfg,
      cost_engine=ce,
      now_ist=_now_entry(),
      symbol="BEL",
      direction="LONG",
      spot_price=Decimal("412.00"),
      nifty_regime="BULL",
      trigger_type="ORB_15M",
      rvol=Decimal("2.20"),
      contract=_contract(lot_size=100),
      dte=20,
      quote=OptionQuote(Decimal("39.50"), Decimal("40.00"), Decimal("39.80"), oi_lots=500, vol_lots=200),
  )
  assert sig["status"] == "ACCEPTED"
  assert pos is not None
  assert pos.entry_fill == Decimal("40.20")

  # SL_PREMIUM (-30% on bid)
  ex_sl = evaluate_open_position_exit(
      cfg=cfg, cost_engine=ce, pos=pos,
      now_ist=_now_entry() + timedelta(minutes=10),
      current_bid=Decimal("28.00"),
      underlying_15m_close=Decimal("415.00"),
  )
  assert ex_sl is not None and ex_sl["exit_reason"] == "SL_PREMIUM"
  assert Decimal(ex_sl["exit_fill"]) == Decimal("27.86")

  # SL_UNDERLYING (15m close back inside broken level)
  pos2 = OpenPaperPosition(**{**pos.__dict__, "peak_bid": Decimal("39.50")})
  ex_u = evaluate_open_position_exit(
      cfg=cfg, cost_engine=ce, pos=pos2,
      now_ist=_now_entry() + timedelta(minutes=20),
      current_bid=Decimal("39.00"),
      underlying_15m_close=Decimal("411.50"),
  )
  assert ex_u is not None and ex_u["exit_reason"] == "SL_UNDERLYING"

  # TIME_STOP (90m elapsed and peak gain < +15%)
  pos3 = OpenPaperPosition(**{**pos.__dict__, "peak_bid": Decimal("42.00")})
  ex_t = evaluate_open_position_exit(
      cfg=cfg, cost_engine=ce, pos=pos3,
      now_ist=_now_entry() + timedelta(minutes=95),
      current_bid=Decimal("41.00"),
      underlying_15m_close=Decimal("415.00"),
  )
  assert ex_t is not None and ex_t["exit_reason"] == "TIME_STOP"

  # TP_HIT (+45% on 1 lot -> exits 100%)
  pos4 = OpenPaperPosition(**{**pos.__dict__, "peak_bid": Decimal("58.00")})
  ex_tp = evaluate_open_position_exit(
      cfg=cfg, cost_engine=ce, pos=pos4,
      now_ist=_now_entry() + timedelta(minutes=45),
      current_bid=Decimal("58.00"),
      underlying_15m_close=Decimal("425.00"),
  )
  assert ex_tp is not None and ex_tp["exit_reason"] == "TP_HIT"
  assert Decimal(ex_tp["exit_fill"]) == Decimal("57.71")


def test_scanner_contains_no_broker_order_mutation_symbols():
  src = (_REPO_ROOT / "scripts" / "research" / "stock_opt_bo_v1_scanner.py").read_text(encoding="utf-8")
  for forbidden in ("placeOrder", "modifyOrder", "cancelOrder"):
    assert forbidden not in src


def test_compute_15m_rvol_from_bars_requires_min_prior_sessions():
  from scripts.research.stock_opt_bo_v1_scanner import compute_15m_rvol_from_bars

  now = datetime(2026, 12, 29, 10, 5, tzinfo=IST)
  # Only 3 prior sessions -> fail closed (None)
  few = [[f"2026-12-{22+i:02d}T09:45:00+05:30", 100, 101, 99, 100, 1000] for i in range(3)]
  few.append(["2026-12-29T09:45:00+05:30", 100, 102, 99, 101, 2000])
  assert compute_15m_rvol_from_bars(few, now, min_prior_sessions=5) is None

  # 6 prior sessions avg 1000 vs today 2000 -> RVOL = 2.00
  enough = [[f"2026-12-{15+i:02d}T09:45:00+05:30", 100, 101, 99, 100, 1000] for i in range(6)]
  enough.append(["2026-12-29T09:45:00+05:30", 100, 102, 99, 101, 2000])
  assert compute_15m_rvol_from_bars(enough, now, min_prior_sessions=5) == Decimal("2.00")


def test_optstk_alias_resolves_tatamotors_to_tmpv_and_report_prints_min_cap(tmp_path, capsys):
  from scripts.research.stock_opt_bo_v1_scanner import SIGNAL_COLUMNS, append_csv_row, resolve_optstk_contracts, run_report

  tmpv = _contract(symbol="TMPV25JAN27400PE", token="7777", strike="400", opt_type="PE", expiry="25JAN2027", lot_size=800)
  assert resolve_optstk_contracts({"TMPV": [tmpv]}, "TATAMOTORS") == [tmpv]

  sig_p = tmp_path / "signals.csv"
  append_csv_row(sig_p, SIGNAL_COLUMNS, {
      "timestamp_ist": "2026-12-30T10:00:00+05:30",
      "symbol": "HAL",
      "ask": "100.00",
      "lot_size": "150",
      "status": "REJECTED",
      "reject_reason": "RISK_CAP_EXCEEDED",
  })
  run_report(tmp_path)
  out = capsys.readouterr().out
  assert "min_capital_1_5pct" in out
  assert "300,000.00" in out
