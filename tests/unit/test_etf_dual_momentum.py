"""Unit tests for Phase 4.1 ETF Dual Momentum Strategy Module."""

from decimal import Decimal
import pytest
from fastapi.testclient import TestClient

from app.strategy.etf_dual_momentum import ETFDualMomentumStrategy, ETFRebalanceSignal, ETFS
from app.main import app


def test_etf_dual_momentum_initial_state():
  strat = ETFDualMomentumStrategy(target_vol=Decimal("0.12"), trailing_stop_pct=Decimal("0.08"))
  status = strat.get_current_status()
  assert status["strategy"] == "ETF_DUAL_MOMENTUM_PHASE_4"
  assert status["target_annual_vol"] == "0.12"
  assert status["trailing_stop_pct"] == "0.08"
  assert status["active_symbol"] is None
  assert Decimal(status["target_weights"]["CASH"]) == Decimal("1.0")
  assert status["last_signal"] is None


def test_volatility_20d_ann_calculation():
  strat = ETFDualMomentumStrategy()
  # 21 identical prices -> volatility = 0
  flat_prices = [Decimal("100.00")] * 25
  vol = strat.calculate_volatility_20d_ann(flat_prices)
  assert vol == Decimal("0.00")

  # alternating prices -> non-zero volatility
  alt_prices = [Decimal("100.00") if i % 2 == 0 else Decimal("102.00") for i in range(25)]
  vol_alt = strat.calculate_volatility_20d_ann(alt_prices)
  assert vol_alt > Decimal("0.00")


def test_rebalance_signal_no_trend_qualifies_all_cash():
  strat = ETFDualMomentumStrategy()
  # Prices below 200 SMA
  history = {}
  for s in ETFS:
    # 260 days descending: current price is below 200 SMA
    history[s] = [Decimal(str(300 - i * 0.5)) for i in range(260)]

  sig = strat.evaluate_rebalance_signal(history, signal_date="2026-11-20")
  assert sig.selected_symbol is None
  assert sig.target_weight == Decimal("0.00")
  assert sig.is_trend_qualified is False
  assert "100% Cash" in sig.notes

  status = strat.get_current_status()
  assert Decimal(status["target_weights"]["CASH"]) == Decimal("1.0")


def test_rebalance_signal_winner_selection_and_trailing_stop():
  strat = ETFDualMomentumStrategy(target_vol=Decimal("0.12"), trailing_stop_pct=Decimal("0.08"))
  # Ascending prices for NIFTYBEES, flat for others
  history = {}
  for s in ETFS:
    history[s] = [Decimal("100.00")] * 260

  # NIFTYBEES has strong uptrend
  history["NIFTYBEES"] = [Decimal(str(100 + i * 0.5)) for i in range(260)]

  sig = strat.evaluate_rebalance_signal(history, signal_date="2026-11-20")
  assert sig.selected_symbol == "NIFTYBEES"
  assert sig.is_trend_qualified is True
  assert sig.target_weight > Decimal("0.00")

  status = strat.get_current_status()
  assert status["active_symbol"] == "NIFTYBEES"
  assert status["trailing_stop_level"] is not None

  # Price stays above stop
  assert strat.check_trailing_stop(Decimal("225.00")) is False
  # Price breaches 8% stop
  peak = strat.peak_price
  breach_price = peak * Decimal("0.90")  # -10% breach > 8%
  assert strat.check_trailing_stop(breach_price) is True

  # Position exited to cash
  status_after = strat.get_current_status()
  assert status_after["active_symbol"] is None
  assert Decimal(status_after["target_weights"]["CASH"]) == Decimal("1.0")


def test_etf_momentum_status_endpoint_auth(monkeypatch):
  from app.api.deps import require_api_key
  app.dependency_overrides.pop(require_api_key, None)
  monkeypatch.setenv("ALPHATRADE_API_KEY", "test-secret-key")
  client = TestClient(app)

  # Unauthenticated
  assert client.get("/strategy/etf-momentum/status").status_code == 401

  # Authenticated
  resp = client.get("/strategy/etf-momentum/status", headers={"X-API-Key": "test-secret-key"})
  assert resp.status_code == 200
  data = resp.json()
  assert data["strategy"] == "ETF_DUAL_MOMENTUM_PHASE_4"
  assert "target_weights" in data
  assert data["universe"] == ["NIFTYBEES", "JUNIORBEES", "MID150BEES", "GOLDBEES"]
