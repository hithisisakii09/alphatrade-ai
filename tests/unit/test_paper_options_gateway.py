"""Unit tests for read-only PaperOptionsQuoteGateway (real NFO quotes, PAPER-only fills)."""
from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from app.data.option_chain import OptionContract
from app.execution.gateway import BrokerOrderRequest
from app.execution.paper_options_gateway import ANGEL_QUOTE_URL, PaperOptionsQuoteGateway


def _make_contract(symbol="NIFTY29DEC2625300PE", token="54321", strike=Decimal("25300"), opt_type="PE"):
  return OptionContract(
      symbol=symbol,
      token=token,
      name="NIFTY",
      strike=strike,
      option_type=opt_type,
      expiry="29DEC2026",
      lotsize=65,
      tick_size=Decimal("0.05"),
      exchange="NFO",
  )


def _mock_resp(status_code=200, payload=None):
  r = MagicMock()
  r.status_code = status_code
  r.json.return_value = payload if payload is not None else {}
  return r


def test_paper_options_gateway_never_calls_broker_order_apis_and_simulates_fill():
  prov = MagicMock(api_key="k", client_code="C1", jwt_token="jwt", password=None)
  http = MagicMock()
  gw = PaperOptionsQuoteGateway(provider=prov, reference_capital=Decimal("4977.78"), http_client=http)
  assert gw.fno_paper_mode_only is True

  req = BrokerOrderRequest(
      symbol="NIFTY29DEC2625300PE",
      side="BUY",
      quantity=65,
      order_type="LIMIT",
      price=Decimal("15.00"),
      exchange="NFO",
      symbol_token="54321",
      idempotency_key="TEST_PAPER_FNO_1",
  )
  resp = gw.place_order(req)
  assert resp.status == "FILLED"
  assert resp.broker_order_id.startswith("PAPER_FNO_")
  assert resp.filled_quantity == 65
  assert resp.average_price >= Decimal("15.00")
  # Zero HTTP calls made for order placement
  assert http.post.call_count == 0
  assert prov.place_order.call_count == 0

  # Non-NFO refused
  with pytest.raises(RuntimeError):
    gw.place_order(BrokerOrderRequest(symbol="TATASTEEL", side="BUY", quantity=1, price=Decimal("160.00"), exchange="NSE"))


def test_missing_or_failed_nfo_quotes_fail_closed_no_synthetic_fallback():
  prov = MagicMock(api_key="k", client_code="C1", jwt_token="jwt", password=None)
  http = MagicMock()
  http.post.return_value = _mock_resp(200, {"status": False, "message": "No data", "errorcode": "AB1000"})
  gw = PaperOptionsQuoteGateway(provider=prov, reference_capital=Decimal("4977.78"), http_client=http)

  resolver = MagicMock()
  resolver.resolve_strike.return_value = _make_contract()
  contract, ltp = gw.find_budget_option(resolver, Decimal("4977.78"), Decimal("25350.00"), option_type="PE")
  assert contract is None
  assert ltp == Decimal("0.00")
  assert gw.get_option_ltp("54321") is None
  with pytest.raises(RuntimeError, match="QUOTE_UNAVAILABLE"):
    gw.get_nifty_spot_quote()


def test_real_format_nfo_quote_and_spread_pct_calculation():
  prov = MagicMock(api_key="k", client_code="C1", jwt_token="jwt", password=None)
  http = MagicMock()

  def fake_post(url, json=None, headers=None):
    assert url == ANGEL_QUOTE_URL
    if json["mode"] == "LTP":
      return _mock_resp(200, {"status": True, "data": {"fetched": [{"ltp": 14.50}]}})
    return _mock_resp(
        200,
        {
            "status": True,
            "data": {
                "fetched": [{
                    "ltp": 14.50,
                    "depth": {
                        "buy": [{"price": 14.40}],
                        "sell": [{"price": 14.60}],
                    },
                }]
            },
        },
    )

  http.post.side_effect = fake_post
  gw = PaperOptionsQuoteGateway(provider=prov, reference_capital=Decimal("4977.78"), http_client=http)
  resolver = MagicMock()
  resolver.resolve_strike.return_value = _make_contract()

  contract, ltp = gw.find_budget_option(resolver, Decimal("4977.78"), Decimal("25350.00"), option_type="PE")
  assert contract is not None
  assert ltp == Decimal("14.50")
  spread = gw.get_option_spread_pct("54321")
  assert spread is not None
  # (14.60 - 14.40) / 14.50 = 0.01379... (< 1.5%)
  assert Decimal("0.013") < spread < Decimal("0.015")


def test_quote_cache_prevents_burst_http_calls():
  prov = MagicMock(api_key="k", client_code="C1", jwt_token="jwt", password=None)
  http = MagicMock()
  http.post.return_value = _mock_resp(200, {"status": True, "data": {"fetched": [{"ltp": 19.05}]}})
  gw = PaperOptionsQuoteGateway(
      provider=prov,
      reference_capital=Decimal("4977.78"),
      http_client=http,
      quote_cache_ttl_seconds=30.0,
      min_request_interval_seconds=0.0,
  )
  assert gw.get_option_ltp("64040") == Decimal("19.05")
  assert gw.get_option_ltp("64040") == Decimal("19.05")
  assert http.post.call_count == 1  # second read served from TTL cache


def test_paper_fno_uses_real_fno_fees_and_updates_orb_before_midday_chop(tmp_path):
  from datetime import timedelta
  from app.core.clock import ist_datetime
  from app.core.config import load_app_config
  from app.data.models import CandleBar
  from app.services.daily_runner import ScheduledDailyRunner
  from app.services.runner_options import run_options_tick
  from app.strategy.options_momentum import NiftyOptionsMomentumEngine

  db_url = f"sqlite:///{tmp_path / 'fno_real_fee.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="NANO_5K", database_url=db_url)
  runner = ScheduledDailyRunner(config=cfg, database_url=db_url, enable_intraday_poll=False)
  runner.options_engine = NiftyOptionsMomentumEngine()
  runner.options_resolver = MagicMock()
  runner.live_gateway = MagicMock(fno_paper_mode_only=True)
  runner.live_gateway.get_margins.return_value = MagicMock(available_cash=Decimal("4977.78"))
  runner.live_gateway.find_budget_option.return_value = (_make_contract(token="64040"), Decimal("14.85"))
  runner.live_gateway.get_option_spread_pct.return_value = Decimal("0.0026")

  # Provide 15 ORB bars (09:15-09:29 IST) + 1 breakdown bar at 12:00 IST (inside MIDDAY_CHOP)
  open_utc = ist_datetime(2026, 12, 24, 9, 15)
  bars = [
      CandleBar(
          symbol="NIFTY",
          timestamp_utc=open_utc + timedelta(minutes=i),
          open=Decimal("25450"),
          high=Decimal("25496.10") if i == 2 else Decimal("25460"),
          low=Decimal("25418.40") if i == 5 else Decimal("25440"),
          close=Decimal("25450"),
          volume=1000,
          interval_minutes=1,
          source="ANGEL_WS",
      )
      for i in range(15)
  ]
  chop_ts = ist_datetime(2026, 12, 24, 12, 0)
  res_chop = run_options_tick(runner, now_utc=chop_ts, custom_nifty_bars=bars)
  assert res_chop["status"] == "OUTSIDE_MOMENTUM_WINDOW"
  assert runner.options_engine.orb_formed is True
  assert runner.options_engine.orb_high == Decimal("25496.10")
  assert runner.options_engine.orb_low == Decimal("25418.40")

  # Post-chop breakdown (13:35 IST) with real Rs. 19.05 option MUST be rejected by REAL F&O fee (> 2%)
  post_chop_ts = ist_datetime(2026, 12, 24, 13, 35)
  runner.capital_router.evaluate_and_lock(Decimal("4977.78"), now_utc=post_chop_ts, force_recompute=True)
  bars.append(
      CandleBar(
          symbol="NIFTY",
          timestamp_utc=post_chop_ts,
          open=Decimal("25350"),
          high=Decimal("25360"),
          low=Decimal("25300"),
          close=Decimal("25310"),
          volume=3000,
          interval_minutes=1,
          source="ANGEL_WS",
      )
  )
  res_fee = run_options_tick(runner, now_utc=post_chop_ts, custom_nifty_bars=bars)
  assert res_fee["status"] == "FEE_TO_NOTIONAL_EXCEEDED"
  assert Decimal(res_fee["estimated_roundtrip_fee_inr"]) > Decimal("40.00")


def test_zero_volume_spot_nifty_bypasses_rvol_only_in_paper_and_records_status(tmp_path):
  from datetime import timedelta

  from app.core.clock import ist_datetime
  from app.core.config import load_app_config
  from app.data.models import CandleBar
  from app.services.daily_runner import ScheduledDailyRunner
  from app.services.runner_options import run_options_tick
  from app.strategy.options_momentum import NiftyOptionsMomentumEngine

  db_url = f"sqlite:///{tmp_path / 'fno_spot_rvol.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="NANO_5K", database_url=db_url)
  runner = ScheduledDailyRunner(config=cfg, database_url=db_url, enable_intraday_poll=False)
  runner.options_engine = NiftyOptionsMomentumEngine()
  runner.options_resolver = MagicMock()
  runner.live_gateway = MagicMock(fno_paper_mode_only=True)
  runner.live_gateway.get_margins.return_value = MagicMock(available_cash=Decimal("4977.78"))
  runner.live_gateway.find_budget_option.return_value = (_make_contract(token="64040"), Decimal("14.85"))
  runner.live_gateway.get_option_spread_pct.return_value = Decimal("0.0026")

  open_utc = ist_datetime(2026, 12, 24, 9, 15)
  zero_vol_bars = [
      CandleBar(
          symbol="NIFTY",
          timestamp_utc=open_utc + timedelta(minutes=i),
          open=Decimal("25450"),
          high=Decimal("25496.10") if i == 2 else Decimal("25460"),
          low=Decimal("25418.40") if i == 5 else Decimal("25440"),
          close=Decimal("25450"),
          volume=0,
          interval_minutes=1,
          source="ANGEL_WS",
      )
      for i in range(15)
  ]

  # 1. Chop window updates _last_options_status
  chop_ts = ist_datetime(2026, 12, 24, 12, 0)
  res_chop = run_options_tick(runner, now_utc=chop_ts, custom_nifty_bars=zero_vol_bars)
  assert res_chop["status"] == "OUTSIDE_MOMENTUM_WINDOW"
  assert runner._last_options_status == "OUTSIDE_MOMENTUM_WINDOW"

  # 2. Post-chop inside ORB with volume=0 -> NO_BREAKOUT (not stale OUTSIDE_MOMENTUM_WINDOW or RVOL_UNAVAILABLE)
  post_ts = ist_datetime(2026, 12, 24, 13, 35)
  runner.capital_router.evaluate_and_lock(Decimal("4977.78"), now_utc=post_ts, force_recompute=True)
  res_nb = run_options_tick(runner, now_utc=post_ts, custom_nifty_bars=zero_vol_bars)
  assert res_nb["status"] == "NO_BREAKOUT"
  assert res_nb["rvol_mode"] == "RVOL_BYPASSED_SPOT_INDEX"
  assert "NO_BREAKOUT" in runner._last_options_status
  assert "RVOL_BYPASSED_SPOT_INDEX" in runner._last_options_status

  # 3. Breakdown with volume=0 in PAPER mode reaches real quote + real F&O fee (~Rs. 50) gate
  bd_bars = list(zero_vol_bars) + [
      CandleBar(
          symbol="NIFTY",
          timestamp_utc=post_ts,
          open=Decimal("25350"),
          high=Decimal("25360"),
          low=Decimal("25300"),
          close=Decimal("25310"),
          volume=0,
          interval_minutes=1,
          source="ANGEL_WS",
      )
  ]
  res_fee = run_options_tick(runner, now_utc=post_ts, custom_nifty_bars=bd_bars)
  assert res_fee["status"] == "FEE_TO_NOTIONAL_EXCEEDED"
  assert res_fee["rvol_mode"] == "RVOL_BYPASSED_SPOT_INDEX"
  assert Decimal(res_fee["estimated_roundtrip_fee_inr"]) > Decimal("40.00")
  assert "FEE_TO_NOTIONAL_EXCEEDED" in runner._last_options_status
  assert "RVOL_BYPASSED_SPOT_INDEX" in runner._last_options_status

  # 4. SPREAD_TOO_WIDE updates _last_options_status
  runner.live_gateway.get_option_spread_pct.return_value = Decimal("0.0250")
  res_sp = run_options_tick(runner, now_utc=post_ts, custom_nifty_bars=bd_bars)
  assert res_sp["status"] == "SPREAD_TOO_WIDE"
  assert "SPREAD_TOO_WIDE" in runner._last_options_status
  assert "2.50%" in runner._last_options_status

  # 5. QUOTE_UNAVAILABLE updates _last_options_status
  runner.live_gateway.find_budget_option.return_value = (None, None)
  res_qu = run_options_tick(runner, now_utc=post_ts, custom_nifty_bars=bd_bars)
  assert res_qu["status"] == "QUOTE_UNAVAILABLE"
  assert "QUOTE_UNAVAILABLE" in runner._last_options_status

  # 6. NO_AFFORDABLE_STRIKE updates _last_options_status
  runner.live_gateway.find_budget_option.return_value = (_make_contract(token="64040"), Decimal("50.00"))
  runner.live_gateway.get_option_spread_pct.return_value = Decimal("0.0020")
  res_na = run_options_tick(runner, now_utc=post_ts, custom_nifty_bars=bd_bars)
  assert res_na["status"] == "NO_AFFORDABLE_STRIKE"
  assert "NO_AFFORDABLE_STRIKE" in runner._last_options_status

  # 7. Non-paper live gateway with volume=0 still fails closed at RVOL_UNAVAILABLE and updates _last_options_status
  runner.live_gateway.fno_paper_mode_only = False
  import os
  prev_fno_only = os.environ.get("ALPHATRADE_FNO_PAPER_ONLY")
  os.environ["ALPHATRADE_FNO_PAPER_ONLY"] = "false"
  try:
    runner.capital_router.evaluate_and_lock(Decimal("25000.00"), now_utc=post_ts, force_recompute=True)
    res_live = run_options_tick(runner, now_utc=post_ts, custom_nifty_bars=bd_bars)
  finally:
    if prev_fno_only is None:
      os.environ.pop("ALPHATRADE_FNO_PAPER_ONLY", None)
    else:
      os.environ["ALPHATRADE_FNO_PAPER_ONLY"] = prev_fno_only
  assert res_live["status"] == "RVOL_UNAVAILABLE"
  assert "RVOL_UNAVAILABLE" in runner._last_options_status
  assert "INSUFFICIENT_VALID_VOLUME_HISTORY" in runner._last_options_status


def test_risk_status_exposes_profile_pcts_and_frontend_p0_p1_guards():
  from pathlib import Path

  from fastapi.testclient import TestClient

  from app.api.deps import require_api_key
  from app.main import app

  app.dependency_overrides[require_api_key] = lambda: {"role": "OWNER", "auth_type": "api_key"}
  try:
    with TestClient(app) as client:
      resp = client.get("/risk/status")
      assert resp.status_code == 200
      body = resp.json()
      assert "max_risk_per_trade_pct" in body
      assert "max_daily_loss_pct" in body
  finally:
    app.dependency_overrides.pop(require_api_key, None)

  app_js = Path("frontend/assets/app.js").read_text(encoding="utf-8")
  index_html = Path("frontend/index.html").read_text(encoding="utf-8")
  assert "async function exitAllPositionsAsap()" in app_js
  assert "postJson('/positions/exit-all'" in app_js
  assert "riskData.max_daily_loss_pct" in app_js
  assert "riskData.max_risk_per_trade_pct" in app_js
  assert "WINDOW CLOSED (&gt;14:30 IST)" in app_js
  assert "/system/burnin/status" in app_js
  assert "Insufficient data" in app_js
  assert "low sample (n < 10)" in app_js
  assert "0.0% (Disabled)" in app_js
  assert "kpi-burnin-state" in index_html
  assert "?v=20261231g" in index_html
