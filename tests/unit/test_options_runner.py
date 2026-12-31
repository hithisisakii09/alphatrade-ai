"""Unit and integration tests for automated NIFTY options selection, entry, and trailing-stop exits."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from types import SimpleNamespace
import httpx

from app.core.clock import ist_datetime
from app.core.config import load_app_config
from app.core.database import UserRecord
from app.data.models import CandleBar
from app.execution.gateway import LiveAngelSmartAPIGateway
from app.services.daily_runner import ScheduledDailyRunner
from app.strategy.options_momentum import NiftyOptionsMomentumEngine


def test_find_budget_option_updates_ltp_and_respects_buffer(monkeypatch):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "LIVE")
  monkeypatch.setenv("ALPHATRADE_LIVE_CONFIRMATION", "I_ACCEPT_FINANCIAL_RISK")

  def handler(request: httpx.Request) -> httpx.Response:
    if "quote" in str(request.url):
      return httpx.Response(
          200,
          json={
              "status": True,
              "data": {
                  "fetched": [
                      {"symbolToken": "101", "ltp": "14.00"},  # 14 * 65 * 1.1 = 1001 > 850 (too expensive)
                      {"symbolToken": "102", "ltp": "10.60"},  # 10.60 * 65 * 1.1 = 757.90 <= 850 (fits, highest LTP)
                      {"symbolToken": "103", "ltp": "6.20"},   # 6.20 * 65 * 1.1 = 443.30 <= 850 (fits, lower LTP)
                  ]
              },
          },
      )
    return httpx.Response(404)

  gw = LiveAngelSmartAPIGateway(
      jwt_token="MOCK_JWT",
      http_client=httpx.Client(transport=httpx.MockTransport(handler)),
  )
  gw._rate_limiter.wait = lambda: None

  resolver = SimpleNamespace(
      _contracts=[
          {"name": "NIFTY", "expiry": "01DEC2026", "symbol": "NIFTY01DEC2626900CE", "strike": "26900", "token": "101", "lotsize": 65},
          {"name": "NIFTY", "expiry": "01DEC2026", "symbol": "NIFTY01DEC2626950CE", "strike": "26950", "token": "102", "lotsize": 65},
          {"name": "NIFTY", "expiry": "01DEC2026", "symbol": "NIFTY01DEC2627000CE", "strike": "27000", "token": "103", "lotsize": 65},
      ],
      get_nearest_expiry=lambda u: "01DEC2026",
  )

  contract, ltp = gw.find_budget_option(resolver, available_cash=Decimal("850.00"), spot=Decimal("25770"))
  assert contract is not None
  assert contract.symbol == "NIFTY01DEC2626950CE"
  assert ltp == Decimal("10.60")
  gw.close()


def test_options_runner_entry_peak_ratchet_and_trailing_exit(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "LIVE")
  monkeypatch.setenv("ALPHATRADE_LIVE_CONFIRMATION", "I_ACCEPT_FINANCIAL_RISK")
  monkeypatch.setenv("ALPHATRADE_FNO_PAPER_ONLY", "true")

  db_url = f"sqlite:///{tmp_path / 'opts.db'}"
  cfg = load_app_config(execution_mode="LIVE", risk_profile_name="NANO_5K", database_url=db_url)

  def handler(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if "getRMS" in url:
      return httpx.Response(200, json={"status": True, "data": {"availablecash": "19000.00", "net": "19000.00"}})
    if "quote" in url:
      return httpx.Response(200, json={"status": True, "data": {"fetched": [{"symbolToken": "102", "ltp": "50.00"}]}})
    return httpx.Response(404)

  gw = LiveAngelSmartAPIGateway(
      jwt_token="MOCK_JWT",
      http_client=httpx.Client(transport=httpx.MockTransport(handler)),
      order_journal_path=str(tmp_path / "journal.sqlite3"),
  )
  gw._rate_limiter.wait = lambda: None

  # Build dynamic future expiry <= 7 DTE so RiskEngine DTE gate passes regardless of run date
  exp_str = (datetime.now(timezone.utc) + timedelta(days=3)).strftime("%d%b%Y").upper()
  resolver = SimpleNamespace(
      _contracts=[
          {"name": "NIFTY", "expiry": exp_str, "symbol": f"NIFTY{exp_str}26000CE", "strike": "26000", "token": "102", "lotsize": 65},
      ],
      get_nearest_expiry=lambda u: exp_str,
      get_contract_by_symbol=lambda s: None,
      resolve_strike=lambda underlying, option_type, spot_price, offset_strikes=1: SimpleNamespace(
          symbol=f"NIFTY{exp_str}26000{option_type}", token="102", lotsize=65
      ),
  )
  engine = NiftyOptionsMomentumEngine(resolver=resolver)

  runner = ScheduledDailyRunner(
      config=cfg,
      database_url=db_url,
      enable_intraday_poll=False,
      options_engine=engine,
      options_resolver=resolver,
      enable_options_runner=True,
  )
  runner.live_gateway = gw

  with runner.SessionLocal() as db:
    db.add(UserRecord(email="owner@example.test", password_hash="test", role="OWNER", execution_mode="LIVE", created_at_utc=datetime.now(timezone.utc)))
    db.commit()

  # Build 15m ORB bars (09:15-09:29 IST) + 1 breakout bar at 09:35 IST
  today_ist = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
  bars = []
  for m in range(15):
    ts = ist_datetime(today_ist.year, today_ist.month, today_ist.day, 9, 15 + m)
    bars.append(CandleBar(
        symbol="NIFTY",
        interval_minutes=1,
        timestamp_utc=ts,
        open=Decimal("25700"),
        high=Decimal("25750"),
        low=Decimal("25680"),
        close=Decimal("25720"),
        volume=1000,
    ))
  # Breakout bar above 25750
  entry_ts = ist_datetime(today_ist.year, today_ist.month, today_ist.day, 9, 35)
  bars.append(CandleBar(
      symbol="NIFTY",
      interval_minutes=1,
      timestamp_utc=entry_ts,
      open=Decimal("25740"),
      high=Decimal("25790"),
      low=Decimal("25735"),
      close=Decimal("25785"),
      volume=2500,
  ))

  res_entry = runner.job_options_tick(now_utc=entry_ts, custom_nifty_bars=bars, expiry=exp_str)
  assert res_entry["status"] == "ENTERED"
  assert res_entry["entry_price"] == "50.00"
  assert engine.active_position is not None

  # Price rallies to Rs 80.00 (+60% -> >= +50% tightens trailing stop to 80 * 0.95 = 76.00)
  res_hold = runner.job_options_tick(
      now_utc=entry_ts + timedelta(minutes=2),
      option_ltp_override=Decimal("80.00"),
  )
  assert res_hold["status"] == "HOLDING"
  assert res_hold["trailing_activated"] is True
  assert Decimal(res_hold["stop_price"]) == Decimal("76.00")

  # A pullback below the tightened stop triggers the automated trailing-profit exit.
  res_exit = runner.job_options_tick(
      now_utc=entry_ts + timedelta(minutes=3),
      option_ltp_override=Decimal("71.00"),
  )
  assert res_exit["status"] == "CLOSED"
  assert res_exit["exit_reason"] == "TRAILING_PROFIT_STOP_HIT"
  assert engine.active_position is None
  gw.close()


def test_options_runner_rehydrates_open_position_after_restart(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "LIVE")
  monkeypatch.setenv("ALPHATRADE_LIVE_CONFIRMATION", "I_ACCEPT_FINANCIAL_RISK")
  monkeypatch.setenv("ALPHATRADE_FNO_PAPER_ONLY", "true")

  db_url = f"sqlite:///{tmp_path / 'opts_recover.db'}"
  cfg = load_app_config(execution_mode="LIVE", risk_profile_name="NANO_5K", database_url=db_url)
  exp_str = (datetime.now(timezone.utc) + timedelta(days=3)).strftime("%d%b%Y").upper()
  sym = f"NIFTY{exp_str}26000CE"

  def handler(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if "getRMS" in url:
      return httpx.Response(200, json={"status": True, "data": {"availablecash": "19000.00", "net": "19000.00"}})
    if "quote" in url:
      return httpx.Response(200, json={"status": True, "data": {"fetched": [{"symbolToken": "102", "ltp": "50.00"}]}})
    return httpx.Response(404)

  gw = LiveAngelSmartAPIGateway(
      jwt_token="MOCK_JWT",
      http_client=httpx.Client(transport=httpx.MockTransport(handler)),
      order_journal_path=str(tmp_path / "journal.sqlite3"),
  )
  gw._rate_limiter.wait = lambda: None
  resolver = SimpleNamespace(
      _contracts=[{"name": "NIFTY", "expiry": exp_str, "symbol": sym, "strike": "26000", "token": "102", "lotsize": 65}],
      get_nearest_expiry=lambda u: exp_str,
      get_contract_by_symbol=lambda s: SimpleNamespace(token="102", strike=Decimal("26000"), expiry=exp_str) if s == sym else None,
      resolve_strike=lambda underlying, option_type, spot_price, offset_strikes=1: SimpleNamespace(symbol=sym, token="102", lotsize=65),
  )

  # Runner 1 opens a position
  today_ist = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
  bars = [
      CandleBar(
          symbol="NIFTY",
          interval_minutes=1,
          timestamp_utc=ist_datetime(today_ist.year, today_ist.month, today_ist.day, 9, 15 + m),
          open=Decimal("25700"),
          high=Decimal("25750"),
          low=Decimal("25680"),
          close=Decimal("25720"),
          volume=1000,
      )
      for m in range(15)
  ]
  entry_ts = ist_datetime(today_ist.year, today_ist.month, today_ist.day, 9, 35)
  bars.append(CandleBar(symbol="NIFTY", interval_minutes=1, timestamp_utc=entry_ts, open=Decimal("25740"), high=Decimal("25790"), low=Decimal("25735"), close=Decimal("25785"), volume=2500))

  runner1 = ScheduledDailyRunner(config=cfg, database_url=db_url, enable_intraday_poll=False, options_engine=NiftyOptionsMomentumEngine(resolver=resolver), options_resolver=resolver, enable_options_runner=True)
  runner1.live_gateway = gw
  with runner1.SessionLocal() as db:
    db.add(UserRecord(email="owner@example.test", password_hash="test", role="OWNER", execution_mode="LIVE", created_at_utc=datetime.now(timezone.utc)))
    db.commit()
  assert runner1.job_options_tick(now_utc=entry_ts, custom_nifty_bars=bars, expiry=exp_str)["status"] == "ENTERED"

  # Fresh runner2 simulates server restart (active_position=None in memory)
  engine2 = NiftyOptionsMomentumEngine(resolver=resolver)
  runner2 = ScheduledDailyRunner(config=cfg, database_url=db_url, enable_intraday_poll=False, options_engine=engine2, options_resolver=resolver, enable_options_runner=True)
  runner2.live_gateway = gw
  res = runner2.job_options_tick(now_utc=entry_ts + timedelta(minutes=1), option_ltp_override=Decimal("55.00"))
  assert res["status"] == "HOLDING"
  assert res["symbol"] == sym
  gw.close()


def test_compounding_cap_lot_scaling_and_trade_rules():
  from datetime import time as dtime
  from app.strategy.options_momentum import OptionPositionTracker

  # 1. Compounding cap & weekly surplus math
  assert NiftyOptionsMomentumEngine.compute_compounding_budget(Decimal("1000.00")) == (
      Decimal("1000.00"),
      Decimal("0.00"),
  )
  assert NiftyOptionsMomentumEngine.compute_compounding_budget(Decimal("24500.00")) == (
      Decimal("20000.00"),
      Decimal("4500.00"),
  )

  # 2. Multi-lot scaling with 10% buffer
  assert NiftyOptionsMomentumEngine.compute_target_lots(Decimal("1000.00"), Decimal("10.00"), 65) == 1
  assert NiftyOptionsMomentumEngine.compute_target_lots(Decimal("10000.00"), Decimal("30.00"), 65) == 4
  assert NiftyOptionsMomentumEngine.compute_target_lots(Decimal("20000.00"), Decimal("30.00"), 65) == 9

  # 3. Trailing ratchet: 10% below peak at +35%, 5% below peak at +60%
  tracker = OptionPositionTracker(
      position_id="TEST_1",
      symbol="NIFTYTESTCE",
      token="1",
      option_type="CE",
      strike=Decimal("26000"),
      expiry="01DEC2026",
      quantity=65,
      entry_price=Decimal("10.00"),
      entry_time=datetime.now(timezone.utc),
  )
  tracker.update_mark_price(Decimal("13.50"))
  assert tracker.trailing_activated is True
  assert tracker.current_stop_price == Decimal("12.15")
  tracker.update_mark_price(Decimal("16.00"))
  assert tracker.current_stop_price == Decimal("15.20")

  # 4. High-momentum window & win-gated 2nd trade
  engine = NiftyOptionsMomentumEngine()
  engine.morning_budget_inr = Decimal("1000.00")
  assert engine.is_high_momentum_window(dtime(10, 0)) is True
  assert engine.is_high_momentum_window(dtime(12, 0)) is False
  assert engine.is_high_momentum_window(dtime(13, 45)) is True

  engine.last_trade_won = False
  allowed, reason = engine.can_open_new_trade(dtime(10, 0))
  assert allowed is False
  assert reason == "TRADE_1_LOSS_DAILY_STOP"

  engine.last_trade_won = True
  engine.session_trades_count = 1
  engine.session_realized_pnl = Decimal("500.00")
  allowed2, reason2 = engine.can_open_new_trade(dtime(10, 0))
  assert allowed2 is False
  assert reason2 == "DAILY_PROFIT_TARGET_50PCT_HIT"


def test_find_budget_option_enforces_min_premium_and_weekly_sweep(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "LIVE")
  monkeypatch.setenv("ALPHATRADE_LIVE_CONFIRMATION", "I_ACCEPT_FINANCIAL_RISK")
  monkeypatch.setenv("ALPHATRADE_FNO_PAPER_ONLY", "true")

  db_url = f"sqlite:///{tmp_path / 'sweep.db'}"
  cfg = load_app_config(execution_mode="LIVE", risk_profile_name="NANO_5K", database_url=db_url)
  exp_str = (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%d%b%Y").upper()

  def handler(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if "getRMS" in url:
      return httpx.Response(200, json={"status": True, "data": {"availablecash": "23450.00", "net": "23450.00"}})
    if "quote" in url:
      return httpx.Response(
          200,
          json={
              "status": True,
              "data": {
                  "fetched": [
                      {"symbolToken": "201", "ltp": "2.10"},
                      {"symbolToken": "202", "ltp": "4.20"},
                  ]
              },
          },
      )
    return httpx.Response(404)

  gw = LiveAngelSmartAPIGateway(
      jwt_token="MOCK_JWT",
      http_client=httpx.Client(transport=httpx.MockTransport(handler)),
      order_journal_path=str(tmp_path / "journal.sqlite3"),
  )
  gw._rate_limiter.wait = lambda: None
  resolver = SimpleNamespace(
      _contracts=[
          {"name": "NIFTY", "expiry": exp_str, "symbol": f"NIFTY{exp_str}26500CE", "strike": "26500", "token": "201", "lotsize": 65},
          {"name": "NIFTY", "expiry": exp_str, "symbol": f"NIFTY{exp_str}26100CE", "strike": "26100", "token": "202", "lotsize": 65},
      ],
      get_nearest_expiry=lambda u: exp_str,
  )

  # Sub-Rs.3 option (2.10) is skipped; Rs.4.20 option is selected
  con, ltp = gw.find_budget_option(resolver, available_cash=Decimal("1000.00"), spot=Decimal("26000"))
  assert con.token == "202"
  assert ltp == Decimal("4.20")

  # Weekly sweep computes surplus above Rs.20,000 cap
  engine = NiftyOptionsMomentumEngine(resolver=resolver)
  runner = ScheduledDailyRunner(config=cfg, database_url=db_url, enable_intraday_poll=False, options_engine=engine, options_resolver=resolver, enable_options_runner=True)
  runner.live_gateway = gw
  sweep = runner.job_weekly_sweep(now_utc=ist_datetime(2026, 12, 11, 15, 20))
  assert sweep["status"] == "SWEEP_COMPUTED"
  assert Decimal(sweep["locked_trading_budget_inr"]) == Decimal("20000.00")
  assert Decimal(sweep["weekly_withdrawable_surplus_inr"]) == Decimal("3450.00")
  gw.close()
