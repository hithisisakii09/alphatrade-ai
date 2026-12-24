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
