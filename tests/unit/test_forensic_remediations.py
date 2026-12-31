"""Regression coverage for forensic ledger, ownership, and market-data fixes."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.api import market as market_api
from app.api.deps import require_api_key
from app.core.database import (
    FillRecord,
    LedgerEntryRecord,
    MarketCandleRecord,
    OrderRecord,
    PositionRecord,
    UserRecord,
    backfill_legacy_user_ids,
    init_db,
)
from app.main import app
from app.portfolio.ledger import build_pnl_reconciliation


def test_pnl_reconciliation_exact_match_is_ok():
  result = build_pnl_reconciliation(Decimal("-10.00"), Decimal("-10.00"))
  assert result["reconciled"] is True
  assert result["reconciliation_delta_inr"] == "0.00"
  assert result["reconciliation_status"] == "RECONCILED_OK"


def test_pnl_reconciliation_discloses_one_paisa_tolerance():
  result = build_pnl_reconciliation(Decimal("-36.73"), Decimal("-36.74"))
  assert result["reconciled"] is True
  assert result["reconciliation_delta_inr"] == "0.01"
  assert result["rounding_tolerance_inr"] == "0.01"
  assert result["reconciliation_status"] == "RECONCILED_WITHIN_TOLERANCE"


def test_pnl_reconciliation_fails_above_one_paisa():
  result = build_pnl_reconciliation(Decimal("10.02"), Decimal("10.00"))
  assert result["reconciled"] is False
  assert result["reconciliation_delta_inr"] == "0.02"
  assert result["reconciliation_status"] == "RECONCILIATION_MISMATCH"


def test_legacy_owner_backfill_is_dry_run_transactional_and_idempotent(tmp_path):
  db_path = tmp_path / "legacy-copy.db"
  conn, SessionLocal = init_db(f"sqlite:///{db_path}")
  timestamp = datetime(2026, 12, 18, 5, 59, tzinfo=timezone.utc)
  with SessionLocal() as db:
    owner = UserRecord(email="owner@example.test", password_hash="test", role="OWNER", created_at_utc=timestamp)
    db.add(owner)
    db.commit()
    owner_id = owner.id
    db.add(OrderRecord(
        user_id=None,
        order_id="ORD_LEGACY_ENTRY",
        idempotency_key="LEGACY_ENTRY",
        symbol="TATAMOTORS",
        session_date="2026-12-18",
        side="BUY",
        requested_qty=1,
        filled_qty=1,
        reference_price=Decimal("100.00"),
        status="FILLED",
        created_at_utc=timestamp,
        updated_at_utc=timestamp,
    ))
    db.add(FillRecord(
        user_id=None,
        fill_id="FIL_LEGACY_ENTRY",
        order_id="ORD_LEGACY_ENTRY",
        symbol="TATAMOTORS",
        side="BUY",
        quantity=1,
        raw_bar_price=Decimal("100.00"),
        fill_price=Decimal("100.00"),
        spread_cost_inr=Decimal("0.00"),
        slippage_cost_inr=Decimal("0.00"),
        brokerage_inr=Decimal("0.00"),
        statutory_taxes_inr=Decimal("0.00"),
        total_fees_inr=Decimal("0.00"),
        timestamp_utc=timestamp,
    ))
    db.add(PositionRecord(
        user_id=None,
        position_id="POS_LEGACY_ENTRY",
        symbol="TATAMOTORS",
        session_date="2026-12-18",
        status="CLOSED",
        quantity=1,
        entry_price=Decimal("100.00"),
        exit_price=Decimal("101.00"),
        initial_stop_price=Decimal("95.00"),
        current_stop_price=Decimal("95.00"),
        trailing_activation_price=Decimal("103.00"),
        trailing_activated=False,
        highest_price_since_entry=Decimal("101.00"),
        trailing_drop_pct=Decimal("0.01"),
        entry_fees_inr=Decimal("0.00"),
        exit_fees_inr=Decimal("0.00"),
        realized_pnl_inr=Decimal("1.00"),
        unrealized_pnl_inr=Decimal("0.00"),
        exit_reason="EOD",
        opened_at_utc=timestamp,
        closed_at_utc=timestamp + timedelta(minutes=2),
    ))
    db.add(LedgerEntryRecord(
        user_id=owner_id,
        entry_id="LED_LEGACY_ENTRY",
        timestamp_utc=timestamp,
        entry_type="BUY_DEBIT",
        symbol="TATAMOTORS",
        reference_id="FIL_LEGACY_ENTRY",
        amount_inr=Decimal("-100.00"),
        balance_after_inr=Decimal("4900.00"),
        description="legacy fixture",
    ))
    db.commit()

  dry_run = backfill_legacy_user_ids(conn, dry_run=True)
  assert dry_run["before_null"] == {"orders": 1, "fills": 1, "positions": 1}
  assert dry_run["matched"] == {"orders": 1, "fills": 1, "positions": 1}
  assert dry_run["after_null"] == {"orders": 0, "fills": 0, "positions": 0}
  assert conn.execute("SELECT count(*) FROM orders WHERE user_id IS NULL").fetchone()[0] == 1
  assert conn.execute("SELECT count(*) FROM fills WHERE user_id IS NULL").fetchone()[0] == 1
  assert conn.execute("SELECT count(*) FROM positions WHERE user_id IS NULL").fetchone()[0] == 1

  applied = backfill_legacy_user_ids(conn, dry_run=False)
  assert applied["after_null"] == {"orders": 0, "fills": 0, "positions": 0}
  assert backfill_legacy_user_ids(conn, dry_run=False)["matched"] == {"orders": 0, "fills": 0, "positions": 0}
  assert conn.execute("SELECT count(*) FROM orders WHERE user_id = ?", (owner_id,)).fetchone()[0] == 1
  assert conn.execute("SELECT count(*) FROM fills WHERE user_id = ?", (owner_id,)).fetchone()[0] == 1
  assert conn.execute("SELECT count(*) FROM positions WHERE user_id = ?", (owner_id,)).fetchone()[0] == 1
  conn.close()


def test_market_summary_marks_historical_and_live_symbols(monkeypatch):
  conn, SessionLocal = init_db("sqlite:///:memory:")
  now = datetime.now(timezone.utc)
  old = now - timedelta(days=30)
  with SessionLocal() as db:
    for symbol, timestamp in (("TATASTEEL", now), ("TATAMOTORS", old)):
      db.add(MarketCandleRecord(
          symbol=symbol,
          interval_minutes=1,
          timestamp_utc=timestamp,
          open=Decimal("100.00"),
          high=Decimal("101.00"),
          low=Decimal("99.00"),
          close=Decimal("100.50"),
          volume=100,
          source="TEST",
      ))
    db.commit()

  monkeypatch.setattr(market_api, "_SessionLocal", SessionLocal)
  monkeypatch.setattr(market_api, "_daily_runner", SimpleNamespace(candle_cache=None))
  monkeypatch.setattr(market_api, "_streaming_handler", SimpleNamespace(
      get_telemetry=lambda: {"ws_connected": True, "subscribed_symbols": ["TATASTEEL"]},
      symbol_to_token={},
  ))
  monkeypatch.setattr(market_api, "_calendar", SimpleNamespace(is_trading_day=lambda _day: True))
  monkeypatch.setenv("ALPHATRADE_API_KEY", "market-test-api-key")
  monkeypatch.delitem(app.dependency_overrides, require_api_key, raising=False)
  client = TestClient(app)

  summary = client.get("/market/candles-summary", headers={"X-API-Key": "market-test-api-key"}).json()
  by_symbol = {item["symbol"]: item for item in summary["by_symbol"]}
  assert by_symbol["TATASTEEL"]["is_live_universe"] is True
  assert by_symbol["TATASTEEL"]["is_stale"] is False
  assert by_symbol["TATAMOTORS"]["is_live_universe"] is False
  assert by_symbol["TATAMOTORS"]["latest_session_date"] is not None
  assert by_symbol["TATAMOTORS"]["is_stale"] is True

  quality = client.get("/market/data-quality", headers={"X-API-Key": "market-test-api-key"}).json()
  assert quality["derived_quality_events_count"] == 1
  assert quality["events"][0]["event_type"] == "OUT_OF_LIVE_UNIVERSE"
  conn.close()


def test_spot_index_depth_is_explicitly_not_applicable(monkeypatch):
  monkeypatch.setattr(market_api, "_streaming_handler", SimpleNamespace(symbol_to_token={}))
  monkeypatch.setenv("ALPHATRADE_API_KEY", "market-test-api-key")
  monkeypatch.delitem(app.dependency_overrides, require_api_key, raising=False)
  client = TestClient(app)
  for symbol in ("NIFTY", "NIFTY 50", "BANKNIFTY"):
    response = client.get(f"/market/depth/{symbol}", headers={"X-API-Key": "market-test-api-key"})
    assert response.status_code == 200
    assert response.json()["status"] == "NOT_APPLICABLE_SPOT_INDEX"
    assert response.json()["reason"] == "Spot index has no NSE Level 1/2 order book"
