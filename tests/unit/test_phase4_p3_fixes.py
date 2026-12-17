"""Unit tests verifying Phase 4 (P3) recovery, API bounds, money edge cases, and impact session_factory fixes."""

from datetime import datetime, timezone
from decimal import Decimal
import os
import time

from fastapi.testclient import TestClient
import pytest

from app.api.deps import require_api_key
from app.core.database import FillRecord, MarketCandleRecord, OrderRecord, init_db
from app.core.money import round_to_tick, to_decimal
from app.execution.impact import ExecutionAnalyticsEngine
from app.main import app
from app.services.recovery import HotStateSnapshotManager, SnapshotIntegrityError


def test_recovery_atomic_snapshot_corrupt_json_stale_date_and_mtime_age(tmp_path):
  mgr = HotStateSnapshotManager(snapshot_dir=str(tmp_path))
  snap = mgr.create_snapshot(
      session_date="2026-11-11",
      open_positions=[{"position_id": "P1", "symbol": "SBIN", "quantity": 10, "entry_price": "800.00"}],
  )
  assert snap.session_date == "2026-11-11"
  assert snap.ledger_state["cash_balance_inr"] is None
  assert snap.ledger_state["data_status"] == "UNAVAILABLE"
  assert os.path.exists(mgr.latest_snapshot_path)

  # Stale expected_session_date must reject snapshot
  stale_report = mgr.rehydrate_system_state(expected_session_date="2026-11-12")
  assert stale_report.positions_restored == 0
  assert stale_report.reconciliation_status == "STALE_SNAPSHOT_REJECTED"

  # get_telemetry() must compute age from os.path.getmtime()
  old_mtime = time.time() - 120.0
  os.utime(mgr.latest_snapshot_path, (old_mtime, old_mtime))
  tel = mgr.get_telemetry()
  assert tel["snapshot_age_seconds"] >= 100.0

  # Corrupt JSON must raise SnapshotIntegrityError
  with open(mgr.latest_snapshot_path, "w", encoding="utf-8") as f:
    f.write("{corrupt json")
  with pytest.raises(SnapshotIntegrityError):
    mgr.load_latest_snapshot()


def test_api_query_bounds_reject_excessive_values_with_422():
  app.dependency_overrides[require_api_key] = lambda: {"auth_type": "api_key", "role": "OWNER"}
  try:
    client = TestClient(app)
    r_mc = client.get("/research/monte-carlo?iterations=999999")
    assert r_mc.status_code == 422

    r_ruin = client.get("/research/monte-carlo?ruin_drawdown_pct=1.5")
    assert r_ruin.status_code == 422

    r_opt = client.get("/research/hyperparameter-optimization?coarse_evals=5000")
    assert r_opt.status_code == 422

    r_snaps = client.get("/portfolio/snapshots?limit=50000")
    assert r_snaps.status_code == 422

    r_var = client.get("/risk/var?lookback_bars=99999")
    assert r_var.status_code == 422
  finally:
    app.dependency_overrides.pop(require_api_key, None)


def test_money_rejects_bool_nonfinite_and_invalid_round_direction():
  with pytest.raises(TypeError):
    to_decimal(True)
  with pytest.raises(TypeError):
    to_decimal(False)
  with pytest.raises(ValueError):
    to_decimal(Decimal("NaN"))
  with pytest.raises(ValueError):
    to_decimal(Decimal("Infinity"))
  with pytest.raises(ValueError):
    to_decimal("NaN")
  with pytest.raises(ValueError):
    round_to_tick(Decimal("100.03"), Decimal("0.05"), direction="SIDEWAYS")


def test_impact_engine_works_via_session_factory():
  _conn, SessionLocal = init_db("sqlite:///:memory:")
  now = datetime.now(timezone.utc)
  with SessionLocal() as db:
    db.add(MarketCandleRecord(
        symbol="SBIN",
        interval_minutes=1,
        timestamp_utc=now,
        open=Decimal("800.00"),
        high=Decimal("805.00"),
        low=Decimal("798.00"),
        close=Decimal("802.00"),
        volume=15000,
        source="TEST",
    ))
    db.add(OrderRecord(
        order_id="ORD_SF_1",
        idempotency_key="KEY_SF_1",
        symbol="SBIN",
        session_date="2026-11-11",
        side="BUY",
        order_type="MARKET",
        requested_qty=10,
        filled_qty=10,
        reference_price=Decimal("800.00"),
        status="FILLED",
        created_at_utc=now,
        updated_at_utc=now,
    ))
    db.add(FillRecord(
        fill_id="FIL_SF_1",
        order_id="ORD_SF_1",
        symbol="SBIN",
        side="BUY",
        quantity=10,
        raw_bar_price=Decimal("800.00"),
        fill_price=Decimal("801.00"),
        spread_cost_inr=Decimal("1.00"),
        slippage_cost_inr=Decimal("1.00"),
        brokerage_inr=Decimal("2.00"),
        statutory_taxes_inr=Decimal("1.00"),
        total_fees_inr=Decimal("5.00"),
        timestamp_utc=now,
    ))
    db.commit()

  eng = ExecutionAnalyticsEngine(db_path=":memory:", session_factory=SessionLocal)
  assert eng.get_average_bar_volume("SBIN") == 15000
  summary = eng.analyze_historical_executions()
  assert summary.total_orders_analyzed == 1
  assert summary.by_symbol["SBIN"]["total_shares"] == 10
  _conn.close()
