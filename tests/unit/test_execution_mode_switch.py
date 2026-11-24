"""Unit and API tests for fail-closed PAPER to LIVE CASH runtime execution mode switch."""

import os
from unittest.mock import MagicMock
import pytest
from fastapi.testclient import TestClient

from app.api.deps import _daily_runner, _sor, _worm_logger, initialize_runtime, require_api_key
from app.main import app
from app.services.preflight import GateStatus, PreFlightAuditReport, PreFlightCheckItem


@pytest.fixture
def auth_headers(monkeypatch):
  app.dependency_overrides.pop(require_api_key, None)
  monkeypatch.setenv("ALPHATRADE_API_KEY", "test-secret-key-123")
  return {"X-API-Key": "test-secret-key-123"}


@pytest.fixture
def client():
  return TestClient(app)


def test_post_execution_mode_rejects_unauthenticated(client, monkeypatch):
  """POST /system/execution-mode and GET /system/execution-mode must reject calls without API key."""
  app.dependency_overrides.pop(require_api_key, None)
  monkeypatch.setenv("ALPHATRADE_API_KEY", "test-secret-key-123")
  resp_post = client.post("/system/execution-mode", json={"mode": "PAPER"})
  assert resp_post.status_code == 401

  resp_get = client.get("/system/execution-mode")
  assert resp_get.status_code == 401


def test_switch_to_live_cash_fails_closed_without_2fa_or_confirmation(client, auth_headers, monkeypatch):
  """Switching to LIVE_CASH must fail closed (403) without payload confirmation or env 2FA."""
  app.dependency_overrides.pop(require_api_key, None)

  # Case 1: Missing payload confirmation
  resp1 = client.post(
      "/system/execution-mode",
      json={"mode": "LIVE_CASH"},
      headers=auth_headers,
  )
  assert resp1.status_code == 403
  assert "Exact confirmation string 'LIVE CASH' is required" in resp1.json()["detail"]

  # Case 2: Wrong payload confirmation
  resp2 = client.post(
      "/system/execution-mode",
      json={"mode": "LIVE_CASH", "confirmation": "YES_LIVE"},
      headers=auth_headers,
  )
  assert resp2.status_code == 403

  # Case 3: Valid payload confirmation, but missing ALPHATRADE_LIVE_CONFIRMATION in env
  monkeypatch.delenv("ALPHATRADE_LIVE_CONFIRMATION", raising=False)
  resp3 = client.post(
      "/system/execution-mode",
      json={"mode": "LIVE_CASH", "confirmation": "LIVE CASH"},
      headers=auth_headers,
  )
  assert resp3.status_code == 403
  assert "ALPHATRADE_LIVE_CONFIRMATION='I_ACCEPT_FINANCIAL_RISK'" in resp3.json()["detail"]


def test_switch_paper_to_live_cash_and_back(client, auth_headers, monkeypatch, tmp_path):
  """Switching PAPER -> LIVE_CASH -> PAPER updates gateways, isolates F&O, and logs to WORM."""
  app.dependency_overrides.pop(require_api_key, None)
  initialize_runtime()

  from app.api import deps
  from app.compliance.worm_logger import SEBIWORMTradeLogger
  temp_worm = SEBIWORMTradeLogger(log_dir=str(tmp_path))
  temp_worm.append_entry(
      event_type="ORDER_PLACED",
      cl_ord_id="TEST_INIT",
      symbol="RELIANCE",
      side="BUY",
      quantity=1,
      price="2850.00",
  )
  monkeypatch.setattr(deps, "_worm_logger", temp_worm)

  # Set up 2FA environment authorization
  monkeypatch.setenv("ALPHATRADE_LIVE_CONFIRMATION", "I_ACCEPT_FINANCIAL_RISK")

  # Mock connected LiveAngelSmartAPIGateway
  mock_gw = MagicMock()
  mock_gw.name = "ANGEL_SMARTAPI_LIVE"
  mock_gw.connected = True
  monkeypatch.setattr(_daily_runner, "live_gateway", mock_gw)

  # Mock preflight audit to pass
  mock_report = PreFlightAuditReport(
      audit_id="PREFLIGHT_TEST_GO",
      timestamp_utc="2026-11-24T12:00:00Z",
      overall_decision="GO",
      passed_count=10,
      warning_count=0,
      failed_count=0,
      total_latency_ms=10.0,
      checks=[PreFlightCheckItem("Mock Check", GateStatus.PASSED, 1.0, "OK", True)],
  )
  if deps._preflight_engine:
    monkeypatch.setattr(deps._preflight_engine, "execute_full_audit", lambda: mock_report)

  initial_worm_len = len(temp_worm._chain)

  # 1. Switch to LIVE_CASH
  resp_live = client.post(
      "/system/execution-mode",
      json={"mode": "LIVE_CASH", "confirmation": "LIVE CASH"},
      headers=auth_headers,
  )
  assert resp_live.status_code == 200
  data_live = resp_live.json()
  assert data_live["execution_mode"] == "LIVE"
  assert data_live["fno_paper_only"] is True
  assert data_live["default_gateway"] == "ANGEL_SMARTAPI_LIVE"
  assert _sor.default_gateway == "ANGEL_SMARTAPI_LIVE"
  assert os.environ.get("ALPHATRADE_FNO_PAPER_ONLY") == "true"
  assert len(temp_worm._chain) > initial_worm_len
  assert temp_worm._chain[-1].event_type == "MODE_SWITCH_LIVE_CASH"

  # GET /system/execution-mode reflects LIVE
  resp_get = client.get("/system/execution-mode", headers=auth_headers)
  assert resp_get.status_code == 200
  assert resp_get.json()["execution_mode"] == "LIVE"
  assert resp_get.json()["fno_paper_only"] is True

  # GET /health reflects LIVE
  resp_health = client.get("/health")
  assert resp_health.status_code == 200
  assert resp_health.json()["execution_mode"] == "LIVE"
  assert resp_health.json()["fno_paper_only"] is True

  # 2. Switch back to PAPER (instant emergency de-escalation)
  resp_paper = client.post(
      "/system/execution-mode",
      json={"mode": "PAPER"},
      headers=auth_headers,
  )
  assert resp_paper.status_code == 200
  data_paper = resp_paper.json()
  assert data_paper["execution_mode"] == "PAPER"
  assert data_paper["fno_paper_only"] is True
  assert data_paper["default_gateway"] == "PAPER_INTERNAL"
  assert _sor.default_gateway == "PAPER_INTERNAL"
  assert temp_worm._chain[-1].event_type == "MODE_SWITCH_PAPER"

  # Clean up mode
  os.environ["ALPHATRADE_EXECUTION_MODE"] = "PAPER"
