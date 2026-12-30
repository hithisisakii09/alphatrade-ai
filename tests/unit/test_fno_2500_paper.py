"""Unit tests for strictly PAPER-only EXPERIMENT_2500_PAPER NIFTY F&O engine."""

from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from app.core.clock import ist_datetime
from app.core.config import load_app_config
from app.execution.costs import NSECostEngine
from app.strategy.fno_2500_paper import Fno2500PaperEngine, compute_nifty_orb_vwap


def _bar(ts: datetime, o: str, h: str, l: str, c: str, v: int = 0):
  return SimpleNamespace(
      symbol="NIFTY",
      timestamp_utc=ts,
      open=Decimal(o),
      high=Decimal(h),
      low=Decimal(l),
      close=Decimal(c),
      volume=v,
  )


def _full_orb_bars(breakout_close: str | None = None, breakout_time=(9, 31)):
  bars = []
  for m in range(15, 30):
    bars.append(_bar(ist_datetime(2026, 12, 31, 9, m), "25000", "25050", "24950", "25010"))
  if breakout_close is not None:
    hh, mm = breakout_time
    bars.append(_bar(ist_datetime(2026, 12, 31, hh, mm), "25020", breakout_close, "25010", breakout_close))
  return bars


class _FakeResolver:
  def __init__(self, contracts):
    self._contracts = contracts

  def resolve_strike(self, symbol, opt_type, spot, offset_strikes=0, expiry=None):
    return self._contracts.get(offset_strikes)


class _FakeGateway:
  def __init__(self, quotes):
    self._quotes = quotes
    self.called_methods = []

  def get_option_quote_full(self, token):
    self.called_methods.append(("get_option_quote_full", token))
    return self._quotes.get(str(token))

  def place_order(self, *a, **k):
    raise AssertionError("place_order MUST NEVER be called by EXPERIMENT_2500_PAPER")


def _cost_engine():
  cfg = load_app_config()
  return NSECostEngine(cfg.costs[cfg.active_cost_profile])


def test_wallet_floor_blocks_entry_at_or_below_4000(tmp_path):
  eng = Fno2500PaperEngine(_cost_engine(), data_dir=tmp_path)
  bars = _full_orb_bars("25120")
  res = eng.evaluate_tick(
      now_utc=ist_datetime(2026, 12, 31, 9, 31),
      wallet_cash=Decimal("4000.00"),
      nifty_bars=bars,
  )
  assert res["status"] == "WALLET_FLOOR_BLOCKED"
  assert eng.get_active_trade() is None


def test_orb_does_not_lock_prematurely_at_12_bars(tmp_path):
  eng = Fno2500PaperEngine(_cost_engine(), data_dir=tmp_path)
  bars = [_bar(ist_datetime(2026, 12, 31, 9, m), "25000", "25050", "24950", "25020") for m in range(15, 27)]
  info = compute_nifty_orb_vwap(bars)
  assert info["orb_formed"] is False
  res = eng.evaluate_tick(
      now_utc=ist_datetime(2026, 12, 31, 9, 31),
      wallet_cash=Decimal("4963.27"),
      nifty_bars=bars,
  )
  assert res["status"] == "PRE_ORB"


def test_picks_highest_premium_qualifying_strike_within_2500(tmp_path):
  eng = Fno2500PaperEngine(_cost_engine(), data_dir=tmp_path)
  contracts = {
      0: SimpleNamespace(symbol="NIFTY05JAN2725100CE", token="100", expiry="05JAN2027", strike=Decimal("25100"), lotsize=65),
      1: SimpleNamespace(symbol="NIFTY05JAN2725150CE", token="101", expiry="05JAN2027", strike=Decimal("25150"), lotsize=65),
      2: SimpleNamespace(symbol="NIFTY05JAN2725200CE", token="102", expiry="05JAN2027", strike=Decimal("25200"), lotsize=65),
      3: SimpleNamespace(symbol="NIFTY05JAN2725250CE", token="103", expiry="05JAN2027", strike=Decimal("25250"), lotsize=65),
  }
  quotes = {
      "100": {"ltp": Decimal("120.00"), "bid": Decimal("119.00"), "ask": Decimal("120.00"), "spread_pct": Decimal("0.008")},  # > 2500
      "101": {"ltp": Decimal("35.00"), "bid": Decimal("32.00"), "ask": Decimal("35.00"), "spread_pct": Decimal("0.09")},    # spread > 3.5%
      "102": {"ltp": Decimal("34.00"), "bid": Decimal("33.50"), "ask": Decimal("34.00"), "spread_pct": Decimal("0.015")},   # best qualifying! (34*65=2210 + ~52 = 2262 <= 2500)
      "103": {"ltp": Decimal("15.00"), "bid": Decimal("14.80"), "ask": Decimal("15.00"), "spread_pct": Decimal("0.013")},   # lower premium
  }
  gw = _FakeGateway(quotes)
  bars = _full_orb_bars("25120")
  res = eng.evaluate_tick(
      now_utc=ist_datetime(2026, 12, 31, 9, 31),
      wallet_cash=Decimal("4963.27"),
      nifty_bars=bars,
      resolver=_FakeResolver(contracts),
      gateway=gw,
  )
  assert res["status"] == "ENTERED"
  assert res["trade"]["symbol"] == "NIFTY05JAN2725200CE"
  assert res["trade"]["entry_ask"] == "34.00"
  assert res["trade"]["lots"] == 1
  assert Decimal(res["trade"]["total_outlay_inr"]) <= Decimal("2500.00")


def test_exits_sl_tp_trailing_and_eod_1510(tmp_path):
  def _enter(subdir: str):
    eng = Fno2500PaperEngine(_cost_engine(), data_dir=tmp_path / subdir)
    contracts = {0: SimpleNamespace(symbol="NIFTY05JAN2725200CE", token="200", expiry="05JAN2027", strike=Decimal("25200"), lotsize=65)}
    gw = _FakeGateway({"200": {"ltp": Decimal("30.00"), "bid": Decimal("29.70"), "ask": Decimal("30.00"), "spread_pct": Decimal("0.01")}})
    res = eng.evaluate_tick(
        ist_datetime(2026, 12, 31, 9, 31), Decimal("4963.27"), _full_orb_bars("25120"), _FakeResolver(contracts), gw
    )
    assert res["status"] == "ENTERED"
    return eng, gw

  # 1. Hard SL -35% (30 * 0.65 = 19.50)
  e1, g1 = _enter("sl")
  g1._quotes["200"] = {"ltp": Decimal("19.40"), "bid": Decimal("19.40"), "ask": Decimal("19.60"), "spread_pct": Decimal("0.01")}
  r1 = e1.evaluate_tick(ist_datetime(2026, 12, 31, 9, 40), Decimal("4963.27"), _full_orb_bars("25080", (9, 40)), None, g1)
  assert r1["status"] == "CLOSED_HARD_SL_35PCT"

  # 2. Target +60% (30 * 1.60 = 48.00)
  e2, g2 = _enter("tp")
  g2._quotes["200"] = {"ltp": Decimal("48.20"), "bid": Decimal("48.20"), "ask": Decimal("48.40"), "spread_pct": Decimal("0.004")}
  r2 = e2.evaluate_tick(ist_datetime(2026, 12, 31, 9, 45), Decimal("4963.27"), _full_orb_bars("25200", (9, 45)), None, g2)
  assert r2["status"] == "CLOSED_TARGET_60PCT"

  # 3. Trailing stop -20% from peak bid after +35% activation (peak 42.00 -> trail 33.60)
  e3, g3 = _enter("trail")
  g3._quotes["200"] = {"ltp": Decimal("42.00"), "bid": Decimal("42.00"), "ask": Decimal("42.20"), "spread_pct": Decimal("0.005")}
  assert e3.evaluate_tick(ist_datetime(2026, 12, 31, 10, 0), Decimal("4963.27"), _full_orb_bars("25180", (10, 0)), None, g3)["status"] == "HOLDING"
  g3._quotes["200"] = {"ltp": Decimal("33.50"), "bid": Decimal("33.50"), "ask": Decimal("33.70"), "spread_pct": Decimal("0.006")}
  assert e3.evaluate_tick(ist_datetime(2026, 12, 31, 10, 5), Decimal("4963.27"), _full_orb_bars("25120", (10, 5)), None, g3)["status"] == "CLOSED_TRAILING_STOP_20PCT"

  # 4. EOD 15:10 IST square-off
  e4, g4 = _enter("eod")
  g4._quotes["200"] = {"ltp": Decimal("31.00"), "bid": Decimal("31.00"), "ask": Decimal("31.20"), "spread_pct": Decimal("0.006")}
  assert e4.evaluate_tick(ist_datetime(2026, 12, 31, 15, 10), Decimal("4963.27"), _full_orb_bars("25100", (15, 10)), None, g4)["status"] == "CLOSED_EOD_SQUARE_OFF_1510"


def test_source_contains_zero_live_order_calls():
  import ast
  tree = ast.parse(Path("app/strategy/fno_2500_paper.py").read_text(encoding="utf-8"))
  forbidden = {"placeOrder", "modifyOrder", "cancelOrder"}
  for node in ast.walk(tree):
    if isinstance(node, ast.Name):
      assert node.id not in forbidden
    elif isinstance(node, ast.Attribute):
      assert node.attr not in forbidden
