"""Targeted verification for CI/Docker configs, ETF Dual Momentum runner hook, and API status."""

from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
import yaml
from fastapi.testclient import TestClient
import pytest

from app.core.clock import ist_datetime
from app.core.database import PositionRecord
from app.main import app
from app.portfolio.ledger import PortfolioLedger
from app.services.daily_runner import ScheduledDailyRunner
from app.strategy.etf_dual_momentum import ETFS


def test_ci_and_docker_compose_configurations():
  """Verifies .github/workflows/ci.yml parses cleanly without duplicate keys and docker-compose binds 127.0.0.1."""
  ci_yaml_path = Path(".github/workflows/ci.yml")
  assert ci_yaml_path.exists(), "ci.yml must exist"
  ci_text = ci_yaml_path.read_text(encoding="utf-8")

  # Strict duplicate key check for YAML
  class UniqueKeyLoader(yaml.SafeLoader):
    pass

  def construct_mapping(loader, node, deep=False):
    loader.flatten_mapping(node)
    mapping = {}
    for key_node, value_node in node.value:
      key = loader.construct_object(key_node, deep=deep)
      if key in mapping:
        raise ValueError(f"Duplicate YAML key found: {key}")
      mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping

  UniqueKeyLoader.add_constructor(
      yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
      construct_mapping,
  )

  parsed_ci = yaml.load(ci_text, Loader=UniqueKeyLoader)
  assert "jobs" in parsed_ci
  assert "docker" in parsed_ci["jobs"]
  docker_job = parsed_ci["jobs"]["docker"]
  assert docker_job.get("needs") == ["test", "security", "ui_playwright"]

  # Docker compose check
  docker_compose_path = Path("docker-compose.yml")
  assert docker_compose_path.exists(), "docker-compose.yml must exist"
  parsed_compose = yaml.safe_load(docker_compose_path.read_text(encoding="utf-8"))
  service_def = parsed_compose["services"].get("alphatrade-ai") or parsed_compose["services"].get("web")
  assert service_def is not None, "alphatrade-ai service must be defined in docker-compose.yml"
  ports = service_def["ports"]
  assert any("127.0.0.1:${PORT:-8000}:${PORT:-8000}" in p for p in ports)


def test_runner_etf_trailing_stop_queues_next_open_exit(tmp_path):
  """ScheduledDailyRunner queues an exit at 15:25 IST on an 8% trailing-stop breach and executes next open."""
  from app.execution.paper_broker import PaperBroker
  test_db = f"sqlite:///{tmp_path}/test_runner_stop.db"
  runner = ScheduledDailyRunner(database_url=test_db, auto_start=False)
  runner.live_gateway = None

  # Create an open position in NIFTYBEES in PortfolioLedger using PaperBroker
  now_utc = ist_datetime(2026, 11, 10, 9, 15)
  with runner.SessionLocal() as db:
    ledger = PortfolioLedger(db, Decimal("500000.00"))
    broker = PaperBroker(db, ledger, runner.cost_engine, runner.risk_engine)
    order, _ = broker.submit_order(
        idempotency_key="INIT_ETF_BUY_001",
        symbol="NIFTYBEES",
        session_date="2026-11-10",
        side="BUY",
        quantity=1000,
        reference_price=Decimal("250.00"),
        timestamp_utc=now_utc,
    )
    broker.execute_fill_on_bar(order, bar_open_price=Decimal("250.00"), timestamp_utc=now_utc)

  runner.etf_strategy.current_symbol = "NIFTYBEES"
  runner.etf_strategy.peak_price = Decimal("250.00")
  runner.etf_strategy.active_stop_level = Decimal("230.00")  # 8% stop: 250 * 0.92 = 230

  # 15:25 IST: Close drops to 225.00 (-10% > -8%), trailing stop breached
  eval_time = ist_datetime(2026, 11, 10, 15, 25)
  res = runner.job_etf_trailing_stop_check(
      now_utc=eval_time,
      session_date="2026-11-10",
      etf_closes={"NIFTYBEES": Decimal("225.00")},
  )

  assert res["status"] == "TRAILING_STOP_BREACHED"
  assert runner.pending_etf_action is not None
  assert runner.pending_etf_action["action"] == "EXIT"
  assert runner.pending_etf_action["symbol"] == "NIFTYBEES"
  assert runner.pending_etf_action["reason"] == "TRAILING_STOP_8PCT_BREACH"

  # Zero lookahead check: position remains open until next-day open
  with runner.SessionLocal() as db:
    ledger = PortfolioLedger(db, Decimal("500000.00"))
    assert len(ledger.get_open_positions()) == 1

  # Next-day open (09:15 IST): execute queued exit
  next_open_time = ist_datetime(2026, 11, 11, 9, 15)
  exec_res = runner.execute_pending_etf_action(
      now_utc=next_open_time,
      open_prices={"NIFTYBEES": Decimal("224.50")},
  )

  assert exec_res["status"] == "EXECUTED"
  assert len(exec_res["fills"]) == 1
  assert exec_res["fills"][0]["symbol"] == "NIFTYBEES"
  assert exec_res["fills"][0]["side"] == "SELL"
  assert runner.pending_etf_action is None

  # Position is now settled and closed in ledger
  with runner.SessionLocal() as db:
    ledger = PortfolioLedger(db, Decimal("500000.00"))
    assert len(ledger.get_open_positions()) == 0


def test_runner_etf_monthly_rebalance_paper_execution(tmp_path):
  """ScheduledDailyRunner executes monthly rebalance in PAPER mode with zero lookahead and DM1_VOL10_TRAIL8."""
  test_db = f"sqlite:///{tmp_path}/test_runner_rebal.db"
  runner = ScheduledDailyRunner(database_url=test_db, auto_start=False)
  runner.live_gateway = None

  # Build 260 days of synthetic prices where GOLDBEES has strong positive momentum above SMA200
  history = {}
  for s in ETFS:
    history[s] = [Decimal("100.00")] * 260
  # GOLDBEES ascending from 50 to 100
  history["GOLDBEES"] = [Decimal(str(50 + i * 0.25)) for i in range(260)]

  rebal_time = ist_datetime(2026, 11, 2, 9, 15)
  res = runner.job_etf_monthly_rebalance(
      now_utc=rebal_time,
      force=True,
      custom_history=history,
      open_prices={"GOLDBEES": Decimal("115.00")},
      execute_now=True,
  )

  assert res["status"] == "REBALANCED_AND_EXECUTED"
  assert res["signal"].selected_symbol == "GOLDBEES"
  assert runner.etf_strategy.current_symbol == "GOLDBEES"
  assert runner.etf_strategy.target_vol == Decimal("0.10")
  assert runner.etf_strategy.trailing_stop_pct == Decimal("0.08")
  assert runner.etf_strategy.active_stop_level > Decimal("0.00")

  with runner.SessionLocal() as db:
    ledger = PortfolioLedger(db, Decimal("500000.00"))
    open_pos = ledger.get_open_positions()
    assert len(open_pos) == 1
    assert open_pos[0].symbol == "GOLDBEES"
    reconciled, msg = ledger.reconcile()
    assert reconciled is True


def test_get_etf_momentum_status_endpoint(monkeypatch):
  """GET /strategy/etf-momentum/status enforces auth and returns all enhanced status fields."""
  from app.api.deps import require_api_key
  app.dependency_overrides.pop(require_api_key, None)
  monkeypatch.setenv("ALPHATRADE_API_KEY", "test-secret-key")
  client = TestClient(app)

  # 1. Unauthenticated -> 401
  unauth_resp = client.get("/strategy/etf-momentum/status")
  assert unauth_resp.status_code == 401

  # 2. Authenticated -> 200 with new runner-backed fields
  auth_resp = client.get("/strategy/etf-momentum/status", headers={"X-API-Key": "test-secret-key"})
  assert auth_resp.status_code == 200
  data = auth_resp.json()

  assert data["strategy"] == "ETF_DUAL_MOMENTUM_PHASE_4"
  assert data["active_variant"] == "DM1_VOL10_TRAIL8"
  assert "runner_enabled" in data
  assert "current_holding" in data
  assert "target_weight_pct" in data
  assert "trailing_stop_price" in data
  assert "pending_next_open_action" in data
  assert "last_evaluated_date" in data
  assert data["universe"] == ["NIFTYBEES", "JUNIORBEES", "MID150BEES", "GOLDBEES"]
