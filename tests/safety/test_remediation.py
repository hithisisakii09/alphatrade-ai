"""Regression contracts for fail-closed authentication and options execution."""
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.api import fno
from app.api.deps import require_api_key
from app.core.execution_guard import LiveTradingProhibitedError, assert_paper_mode
from app.main import app


@pytest.fixture
def secured_client(monkeypatch):
  app.dependency_overrides.pop(require_api_key, None)
  monkeypatch.setenv("ALPHATRADE_API_KEY", "test-secret")
  return TestClient(app)


def test_every_protected_route_rejects_unauthenticated_requests(secured_client):
  paths = app.openapi()["paths"]
  checked = 0
  for path, operations in paths.items():
    if path in ("/health", "/", "/dashboard", "/dashboard/", "/auth/register", "/auth/login", "/auth/logout"):
      continue
    url = path.replace("{symbol}", "SBIN")
    for method in operations:
      if method not in ("get", "post", "put", "patch", "delete"):
        continue
      assert secured_client.request(method, url).status_code == 401, (method, path)
      checked += 1
  assert checked >= 30


def test_unconfigured_key_fails_closed_and_both_header_formats_work(secured_client, monkeypatch):
  monkeypatch.delenv("ALPHATRADE_API_KEY")
  assert secured_client.get("/runner/status").status_code == 401
  monkeypatch.setenv("ALPHATRADE_API_KEY", "test-secret")
  for headers in ({"X-API-Key": "test-secret"}, {"Authorization": "Bearer test-secret"}):
    assert secured_client.get("/runner/status", headers=headers).status_code == 200


def test_paper_guard_rejects_live_even_with_confirmation(monkeypatch):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "LIVE")
  monkeypatch.setenv("ALPHATRADE_LIVE_CONFIRMATION", "I_ACCEPT_FINANCIAL_RISK")
  with pytest.raises(LiveTradingProhibitedError):
    assert_paper_mode()


@pytest.fixture
def options_gateway(monkeypatch):
  gateway = MagicMock()
  gateway.fno_paper_mode_only = True
  gateway.is_connected.return_value = True
  gateway.get_margins.return_value.available_cash = Decimal("5000")
  gateway.get_nifty_spot_quote.return_value = Decimal("25000")
  contract = SimpleNamespace(symbol="NIFTY_TEST_CE", lotsize=65, token="123",
                             expiry=datetime.now(timezone.utc).strftime("%d%b%Y"))
  gateway.find_budget_option.return_value = (contract, Decimal("9.50"))
  risk = MagicMock()
  risk.kill_switch_active = False
  risk.validate_fno_order.return_value.approved = True
  monkeypatch.setattr(fno, "_daily_runner", SimpleNamespace(live_gateway=gateway, risk_engine=risk))
  ledger = MagicMock()
  ledger.reconcile.return_value = (True, "OK")
  monkeypatch.setattr(fno, "PortfolioLedger", lambda *args, **kwargs: ledger)
  monkeypatch.setattr(fno, "require_owner_user_id", lambda _db: 1)
  return gateway, risk


@pytest.mark.parametrize("failure", ["get_margins", "get_nifty_spot_quote", "find_budget_option"])
def test_options_quote_and_margin_failures_close_execution(options_gateway, failure):
  gateway, _ = options_gateway
  getattr(gateway, failure).side_effect = RuntimeError("unavailable")
  with pytest.raises(HTTPException) as exc:
    fno.trigger_options_tick()
  assert exc.value.status_code == 503
  gateway.place_order.assert_not_called()


def test_options_kill_switch_policy_risk_and_rejection(options_gateway, monkeypatch):
  gateway, risk = options_gateway
  risk.kill_switch_active = True
  with pytest.raises(HTTPException) as exc:
    fno.trigger_options_tick()
  assert exc.value.status_code == 422
  gateway.get_margins.assert_not_called()
  risk.kill_switch_active = False
  gateway.fno_paper_mode_only = False
  monkeypatch.setenv("ALPHATRADE_FNO_PAPER_ONLY", "true")
  with pytest.raises(HTTPException):
    fno.trigger_options_tick()
  gateway.fno_paper_mode_only = True
  risk.validate_fno_order.return_value.approved = False
  with pytest.raises(HTTPException):
    fno.trigger_options_tick()
  gateway.place_order.assert_not_called()
  risk.validate_fno_order.return_value.approved = True
  gateway.place_order.return_value.status = "REJECTED"
  result = fno.trigger_options_tick()
  assert result["status"] == "ORDER_FAILED"
  assert result["position"] is None
  risk.validate_fno_order.assert_called()


def test_accepted_order_does_not_fabricate_a_fill(options_gateway):
  gateway, _ = options_gateway
  gateway.place_order.return_value.status = "ACCEPTED"
  result = fno.trigger_options_tick()
  assert result["position"] is None


@pytest.fixture
def live_env(monkeypatch):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "LIVE")
  monkeypatch.setenv("ALPHATRADE_LIVE_CONFIRMATION", "I_ACCEPT_FINANCIAL_RISK")
  monkeypatch.setenv("ALPHATRADE_FNO_PAPER_ONLY", "false")


def test_live_dispatch_deduplicates_across_restart(tmp_path, live_env):
  import httpx
  from app.execution.gateway import BrokerOrderRequest, LiveAngelSmartAPIGateway
  posts = []
  def handler(request):
    if request.method == "POST":
      import json
      posts.append(json.loads(request.content))
      return httpx.Response(200, json={"status": True, "data": {"orderid": "O1"}})
    return httpx.Response(200, json={"status": True, "data": []})
  path = str(tmp_path / "dispatch.sqlite3")
  def gateway():
    return LiveAngelSmartAPIGateway(client_code="TEST_ACCOUNT", jwt_token="test",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)), order_journal_path=path)
  req = BrokerOrderRequest(symbol="SBIN", side="BUY", quantity=1, idempotency_key="stable-key")
  first = gateway()
  result = first.place_order(req)
  assert first.place_order(req) == result
  first.close()
  second = gateway()
  assert second.place_order(req) == result
  assert len(posts) == 1
  assert posts[0]["ordertag"].startswith("AT")
  with pytest.raises(ValueError):
    second.place_order(BrokerOrderRequest(symbol="SBIN", side="BUY", quantity=2, idempotency_key="stable-key"))
  second.close()


def test_timeout_reconciles_exact_unique_tag(tmp_path, live_env):
  import httpx, json
  from app.execution.gateway import BrokerOrderRequest, LiveAngelSmartAPIGateway
  posts = []
  def handler(request):
    if request.method == "POST":
      posts.append(json.loads(request.content))
      raise httpx.ReadTimeout("reply lost", request=request)
    return httpx.Response(200, json={"status": True, "data": [
      {"orderid": "WRONG", "ordertag": "shared-strategy-tag", "tradingsymbol": "SBIN-EQ"},
      {"orderid": "MATCHED", "ordertag": posts[0]["ordertag"], "tradingsymbol": "SBIN-EQ",
       "status": "complete", "quantity": "1", "filledshares": "1", "averageprice": "100"}
    ]})
  gateway = LiveAngelSmartAPIGateway(client_code="TEST_ACCOUNT", jwt_token="test",
      http_client=httpx.Client(transport=httpx.MockTransport(handler)),
      order_journal_path=str(tmp_path / "dispatch.sqlite3"))
  req = BrokerOrderRequest(symbol="SBIN", side="BUY", quantity=1,
                          idempotency_key="timeout-key", tag="shared-strategy-tag")
  result = gateway.place_order(req)
  assert result.status == "FILLED"
  assert result.broker_order_id == "MATCHED"
  assert gateway.place_order(req) == result
  assert len(posts) == 1
  gateway.close()


def test_unresolved_timeout_never_redispatches(tmp_path, live_env):
  import httpx
  from app.execution.gateway import BrokerOrderRequest, LiveAngelSmartAPIGateway
  posts = []
  def handler(request):
    if request.method == "POST":
      posts.append(request)
      raise httpx.ReadTimeout("reply lost", request=request)
    return httpx.Response(200, json={"status": True, "data": []})
  gateway = LiveAngelSmartAPIGateway(client_code="TEST_ACCOUNT", jwt_token="test",
      http_client=httpx.Client(transport=httpx.MockTransport(handler)),
      order_journal_path=str(tmp_path / "dispatch.sqlite3"))
  req = BrokerOrderRequest(symbol="SBIN", side="BUY", quantity=1, idempotency_key="unknown-key")
  assert gateway.place_order(req).status == "UNKNOWN"
  assert gateway.place_order(req).status == "UNKNOWN"
  assert len(posts) == 1
  gateway.close()


def test_broker_reads_backoff_on_transient_status(live_env, monkeypatch):
  import httpx
  from app.execution.gateway import LiveAngelSmartAPIGateway
  statuses = iter([429, 503, 200])
  delays = []
  monkeypatch.setattr("app.execution.gateway.time.sleep", lambda seconds: delays.append(seconds))
  gateway = LiveAngelSmartAPIGateway(jwt_token="test", http_client=httpx.Client(
      transport=httpx.MockTransport(lambda request: httpx.Response(next(statuses), json={"status":True,"data":[]}))))
  gateway._rate_limiter.wait = lambda: None
  assert gateway._read_get(gateway.ORDER_BOOK_URL).status_code == 200
  assert Decimal("0.2") == Decimal(str(delays[0]))
  assert Decimal("0.4") == Decimal(str(delays[1]))
  gateway.close()


def test_import_does_not_initialize_runtime():
  import os, subprocess, sys
  env = dict(os.environ, ALPHATRADE_TESTING="0", ALPHATRADE_EXECUTION_MODE="PAPER")
  code = """
from unittest.mock import Mock
import app.core.config as config
import app.core.database as database
import app.services.daily_runner as runner
config.load_app_config = Mock(side_effect=AssertionError('config during import'))
database.init_db = Mock(side_effect=AssertionError('database during import'))
runner.ScheduledDailyRunner = Mock(side_effect=AssertionError('runner during import'))
import app.main
import app.api.deps as deps
assert not deps._runtime
"""
  result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=30)
  assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("change", [
  {"quantity": 64}, {"dte": -1}, {"dte": 8}, {"dte": None},
  {"premium": Decimal("NaN")}, {"available_margin_inr": Decimal("1")},
  {"premium": Decimal("20"), "max_premium_at_risk_inr": Decimal("100")},
])
def test_fno_rms_rejects_invalid_or_excess_risk(change):
  from app.core.config import load_app_config
  from app.execution.costs import NSECostEngine
  from app.risk.engine import RiskEngine
  cfg = load_app_config()
  engine = RiskEngine(cfg.strategy.risk_profiles["STANDARD_RESEARCH_100K"], NSECostEngine(cfg.costs[cfg.active_cost_profile]))
  args = dict(symbol="NIFTY", quantity=65, lotsize=65, premium=Decimal("9.5"),
              available_margin_inr=Decimal("5000"), dte=3)
  args.update(change)
  assert not engine.validate_fno_order(**args).approved


def test_nano_trade_risk_is_below_daily_cap():
  from app.core.config import load_app_config
  profile = load_app_config(risk_profile_name="NANO_5K").strategy.risk_profiles["NANO_5K"]
  assert profile.max_risk_per_trade_pct < profile.max_daily_loss_pct
  assert profile.max_cost_to_risk_ratio < Decimal("0.50")


def test_journal_csv_rejects_header_injection(secured_client):
  response = secured_client.get("/reports/journal.csv", params={"session_date": "2026-11-21\r\nX-Injected: yes"}, headers={"X-API-Key":"test-secret"})
  assert response.status_code == 422
  assert "X-Injected" not in response.headers


def test_sqlite_concurrent_rollback_isolation_and_identifier_validation(tmp_path):
  from concurrent.futures import ThreadPoolExecutor
  from app.core.database import init_db, PositionRecord
  conn, sessions = init_db("sqlite:///" + str(tmp_path / "concurrency.db"))
  conn.execute("CREATE TABLE probe(id INTEGER PRIMARY KEY, value TEXT)")
  conn.commit()
  assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
  assert conn.execute("PRAGMA busy_timeout").fetchone()[0] >= 10000
  def write(index):
    try:
      with sessions() as db:
        db.conn.execute("INSERT INTO probe VALUES(?,?)", (index, "'; DROP TABLE probe; --"))
        if index % 7 == 0:
          raise ValueError("rollback this session")
    except ValueError:
      pass
  with ThreadPoolExecutor(max_workers=4) as pool:
    list(pool.map(write, range(40)))
  assert conn.execute("SELECT COUNT(*) FROM probe").fetchone()[0] == 34
  with sessions() as db:
    assert db.query(PositionRecord).filter_by(symbol="' OR 1=1 --").all() == []
    with pytest.raises(ValueError):
      db.query(PositionRecord).filter_by(**{"symbol] OR 1=1 --": "x"}).all()
  conn.close()


def test_lifespan_owns_runtime_and_demo_defaults_off(tmp_path):
  import os, subprocess, sys
  env = dict(os.environ, ALPHATRADE_TESTING="0", DEMO_MODE="false",
             ALPHATRADE_EXECUTION_MODE="PAPER", ALPHATRADE_DATA_PROVIDER="LOCAL_CSV",
             ALPHATRADE_DATABASE_URL="sqlite:///" + str(tmp_path / "lifecycle.db"))
  code = """
from types import SimpleNamespace
import app.api.deps as deps
assert not deps._runtime
deps.AngelOptionChainResolver = lambda: SimpleNamespace()
deps.startup_lifespan()
assert deps._daily_runner.is_running
assert not deps._streaming_handler.books
assert not deps._algo_coordinator.active_algorithms
assert deps._drop_copy_feed.get_stats()['total_messages_broadcast'] == 0
deps.shutdown_lifespan()
assert not deps._runtime
"""
  result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=30)
  assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("gateway_name", ["PaperBrokerGateway", "MockAngelSmartAPIGateway"])
@pytest.mark.parametrize("price", [None, Decimal("0"), Decimal("NaN")])
def test_simulated_gateways_never_invent_a_missing_quote(gateway_name, price):
  from app.execution import gateway as module
  gateway = getattr(module, gateway_name)()
  response = gateway.place_order(module.BrokerOrderRequest(symbol="SBIN", side="BUY", quantity=1, price=price))
  assert response.status == "REJECTED"
  assert response.filled_quantity == 0
  assert response.rejection_reason == "VALID_REFERENCE_PRICE_REQUIRED"


def test_preflight_respects_configured_database(monkeypatch, tmp_path):
  from app.core.database import init_db
  from app.services.preflight import GateStatus, PreFlightReadinessEngine
  path = tmp_path / "configured.db"
  conn, _ = init_db("sqlite:///" + str(path))
  conn.close()
  monkeypatch.setenv("ALPHATRADE_DATABASE_URL", "sqlite:///" + str(path))
  engine = PreFlightReadinessEngine(audit_dir=str(tmp_path))
  assert engine.db_path == str(path)
  assert engine._audit_database_wal_hygiene().status == GateStatus.PASSED
