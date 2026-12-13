"""Unit tests for Phase 1 P0 security, multi-tenant, PostgreSQL, daily_runner, and frontend fixes."""

from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from app.api import deps
from app.core.config import load_app_config
from app.core.database import (
    OrderRecord,
    PortfolioSnapshotRecord,
    PositionRecord,
    _deserialize_value,
    init_db,
    translate_ddl_for_postgres,
)
from app.main import app
from app.risk.allocation import RiskParityAllocator
from app.risk.var import PortfolioVaREngine
from app.services.daily_runner import ScheduledDailyRunner
from app.services.preflight import GateStatus, PreFlightReadinessEngine


def _setup_isolated_runtime(monkeypatch, tmp_path):
  db_url = f"sqlite:///{tmp_path / 'phase1_test.db'}"
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  monkeypatch.setenv("ALPHATRADE_DATABASE_URL", db_url)
  monkeypatch.setenv("ALPHATRADE_API_KEY", "TEST_OP_KEY_123456")
  monkeypatch.setenv("ALPHATRADE_JWT_SECRET", "test-jwt-secret-key-at-least-32-chars-long")
  monkeypatch.setenv("ALPHATRADE_OWNER_EMAIL", "owner@example.com")

  eng, sf = init_db(db_url)
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="STANDARD_RESEARCH_100K", database_url=db_url)
  monkeypatch.setitem(deps._runtime, "_SessionLocal", sf)
  monkeypatch.setitem(deps._runtime, "_cfg", cfg)
  monkeypatch.setitem(deps._runtime, "_engine", eng)
  monkeypatch.delitem(app.dependency_overrides, deps.require_api_key, raising=False)
  monkeypatch.delitem(app.dependency_overrides, deps.require_owner, raising=False)
  return db_url, sf, eng


def test_rbac_user_blocked_and_owner_bootstrap_guarded(monkeypatch, tmp_path):
  _, _, eng = _setup_isolated_runtime(monkeypatch, tmp_path)
  client = TestClient(app)

  # Registering owner email WITHOUT bootstrap header must downgrade to USER
  r_fake_owner = client.post("/auth/register", json={"email": "owner@example.com", "password": "Password123!"})
  assert r_fake_owner.status_code == 201
  assert r_fake_owner.json()["role"] == "USER"

  # Password > 128 chars rejected (scrypt DoS protection)
  r_long = client.post("/auth/register", json={"email": "long@example.com", "password": "x" * 129})
  assert r_long.status_code == 400

  # Register normal USER and login
  r_user = client.post("/auth/register", json={"email": "trader@example.com", "password": "Password123!"})
  assert r_user.status_code == 201
  tok = client.post("/auth/login", json={"email": "trader@example.com", "password": "Password123!"}).json()["access_token"]
  hdr = {"Authorization": f"Bearer {tok}"}

  for method, path, body in [
      ("POST", "/system/kill-switch/reset", None),
      ("POST", "/system/execution-mode", {"mode": "PAPER"}),
      ("POST", "/system/execution-mode", {"mode": "LIVE_CASH", "confirmation": "LIVE CASH"}),
      ("POST", "/runner/start", None),
      ("POST", "/runner/stop", None),
      ("POST", "/runner/poller/enable", None),
      ("POST", "/runner/poller/disable", None),
      ("POST", "/runner/tick", None),
      ("GET", "/compliance/audit-trail", None),
      ("POST", "/positions/INFY/exit", None),
      ("POST", "/positions/exit-all", None),
      ("POST", "/options/tick", None),
      ("POST", "/options/exit", None),
  ]:
    resp = client.request(method, path, json=body, headers=hdr)
    assert resp.status_code == 403, f"Expected 403 for {method} {path}, got {resp.status_code}: {resp.text}"

  eng.close()


def test_tenant_isolation_hides_owner_orders_positions_and_snapshots(monkeypatch, tmp_path):
  _, sf, eng = _setup_isolated_runtime(monkeypatch, tmp_path)
  now = datetime.now(timezone.utc)
  with sf() as db:
    db.add(OrderRecord(
        user_id=None,
        order_id="OWNER_ORD_1",
        idempotency_key="KEY_OWNER_1",
        symbol="RELIANCE",
        session_date="2026-12-13",
        side="BUY",
        requested_qty=10,
        filled_qty=10,
        reference_price=Decimal("2500.00"),
        status="FILLED",
        reason="OWNER_TRADE",
        created_at_utc=now,
        updated_at_utc=now,
    ))
    db.add(PositionRecord(
        user_id=None,
        position_id="OWNER_POS_1",
        symbol="RELIANCE",
        session_date="2026-12-13",
        status="OPEN",
        quantity=10,
        entry_price=Decimal("2500.00"),
        initial_stop_price=Decimal("2450.00"),
        current_stop_price=Decimal("2450.00"),
        trailing_activation_price=Decimal("2550.00"),
        trailing_activated=False,
        highest_price_since_entry=Decimal("2500.00"),
        trailing_drop_pct=Decimal("0.01"),
        opened_at_utc=now,
    ))
    db.add(PortfolioSnapshotRecord(
        user_id=None,
        timestamp_utc=now,
        starting_capital_inr=Decimal("100000.00"),
        cash_balance_inr=Decimal("75000.00"),
        deployed_exposure_inr=Decimal("25000.00"),
        realized_pnl_inr=Decimal("0.00"),
        unrealized_pnl_inr=Decimal("0.00"),
        total_fees_inr=Decimal("20.00"),
        net_equity_inr=Decimal("100000.00"),
    ))
    db.commit()

  client = TestClient(app)
  client.post("/auth/register", json={"email": "tenant_a@example.com", "password": "Password123!"})
  tok = client.post("/auth/login", json={"email": "tenant_a@example.com", "password": "Password123!"}).json()["access_token"]
  hdr = {"Authorization": f"Bearer {tok}"}

  assert client.get("/orders", headers=hdr).json()["orders"] == []
  assert client.get("/positions", headers=hdr).json()["positions"] == []
  assert client.get("/portfolio/snapshots", headers=hdr).json()["count"] == 0
  eng.close()


def test_postgres_compatibility_and_timestamptz_deserialization(monkeypatch, tmp_path):
  pg_ddl = translate_ddl_for_postgres("CREATE TABLE t (ts TIMESTAMP NOT NULL);")
  assert "TIMESTAMPTZ NOT NULL" in pg_ddl

  naive_dt = datetime(2026, 12, 13, 10, 0, 0)
  aware_dt = _deserialize_value(naive_dt, "TIMESTAMP")
  assert aware_dt.tzinfo == timezone.utc
  aware_from_str = _deserialize_value("2026-12-13T10:00:00", "TIMESTAMPTZ")
  assert aware_from_str.tzinfo == timezone.utc

  db_url = f"sqlite:///{tmp_path / 'pg_sim.db'}"
  eng, sf = init_db(db_url)

  # PreFlightReadinessEngine with postgresql:// URL and session_factory
  pf = PreFlightReadinessEngine(
      db_path="postgresql://user:pass@localhost:5432/db",
      database_url="postgresql://user:pass@localhost:5432/db",
      session_factory=sf,
  )
  assert pf._is_postgres is True
  wal_item = pf._audit_database_wal_hygiene()
  assert wal_item.status == GateStatus.PASSED
  prov_item = pf._audit_market_data_provenance()
  assert prov_item.status in (GateStatus.PASSED, GateStatus.WARNING)

  # PortfolioVaREngine and RiskParityAllocator using session_factory (no sqlite3.connect)
  var_eng = PortfolioVaREngine(db_path="postgresql://unused", session_factory=sf)
  assert var_eng.get_aligned_minute_returns(["RELIANCE"], lookback_bars=10) == {"RELIANCE": []}

  alloc = RiskParityAllocator(db_path="postgresql://unused")
  alloc.session_factory = sf
  assert alloc.get_minute_returns(["RELIANCE"], lookback_bars=10) == {"RELIANCE": []}
  eng.close()


def test_daily_runner_rms_sync_uses_timemod_and_has_execution_lock(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "LIVE")
  monkeypatch.setenv("ALPHATRADE_LIVE_CONFIRMATION", "I_ACCEPT_FINANCIAL_RISK")
  db_url = f"sqlite:///{tmp_path / 'runner_rms.db'}"
  cfg = load_app_config(execution_mode="LIVE", risk_profile_name="NANO_5K", database_url=db_url)
  runner = ScheduledDailyRunner(config=cfg, database_url=db_url, enable_intraday_poll=False)
  assert hasattr(runner, "_execution_lock")

  mock_gw = MagicMock()
  mock_gw.get_margins.return_value = SimpleNamespace(available_cash=Decimal("1500.00"))
  runner.live_gateway = mock_gw
  runner.options_engine = MagicMock()
  runner.options_engine.COMPOUNDING_CAP_INR = Decimal("20000.00")
  runner.options_engine.compute_compounding_budget.return_value = (Decimal("1500.00"), Decimal("0.00"))

  # Trading day (Monday 2026-12-07 09:15 IST -> 03:45 UTC)
  res = runner.job_market_open(now_utc=datetime(2026, 12, 7, 3, 45, tzinfo=timezone.utc))
  assert "Market open" in res
  assert runner.options_engine.morning_budget_inr == Decimal("1500.00")
  runner._engine.close()
