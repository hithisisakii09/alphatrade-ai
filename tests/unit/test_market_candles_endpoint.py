"""Unit tests for GET /market/candles/{symbol} intraday charting endpoint."""

from datetime import datetime, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.api import market as market_api
from app.api.deps import require_api_key
from app.core.database import MarketCandleRecord, init_db
from app.main import app


@pytest.fixture
def isolated_market_db(monkeypatch):
    conn, SessionLocal = init_db("sqlite:///:memory:")
    monkeypatch.setattr(market_api, "_SessionLocal", SessionLocal)
    try:
        yield SessionLocal
    finally:
        conn.close()


def test_market_candles_requires_auth(monkeypatch, isolated_market_db):
    monkeypatch.delitem(app.dependency_overrides, require_api_key, raising=False)
    monkeypatch.setenv("ALPHATRADE_API_KEY", "test-candles-secret")
    client = TestClient(app)
    resp = client.get("/market/candles/RELIANCE")
    assert resp.status_code == 401


def test_market_candles_empty_symbol_returns_200(monkeypatch, isolated_market_db):
    monkeypatch.setenv("ALPHATRADE_API_KEY", "test-candles-secret")
    client = TestClient(app)
    resp = client.get(
        "/market/candles/UNKNOWN_SYM",
        headers={"X-API-Key": "test-candles-secret"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["symbol"] == "UNKNOWN_SYM"
    assert data["count"] == 0
    assert data["candles"] == []
    assert data["orb_high"] is None
    assert data["orb_low"] is None


def test_market_candles_returns_chronological_bars_and_orb(monkeypatch, isolated_market_db):
    monkeypatch.setenv("ALPHATRADE_API_KEY", "test-candles-secret")
    # 09:15 IST = 03:45 UTC, 09:20 IST = 03:50 UTC, 09:35 IST = 04:05 UTC
    bars = [
        MarketCandleRecord(
            symbol="RELIANCE",
            interval_minutes=1,
            timestamp_utc=datetime(2026, 12, 14, 3, 45, tzinfo=timezone.utc),
            open=Decimal("2500.00"),
            high=Decimal("2512.50"),
            low=Decimal("2498.00"),
            close=Decimal("2510.00"),
            volume=1200,
        ),
        MarketCandleRecord(
            symbol="RELIANCE",
            interval_minutes=1,
            timestamp_utc=datetime(2026, 12, 14, 3, 50, tzinfo=timezone.utc),
            open=Decimal("2510.00"),
            high=Decimal("2518.00"),
            low=Decimal("2495.25"),
            close=Decimal("2515.00"),
            volume=1500,
        ),
        MarketCandleRecord(
            symbol="RELIANCE",
            interval_minutes=1,
            timestamp_utc=datetime(2026, 12, 14, 4, 5, tzinfo=timezone.utc),
            open=Decimal("2515.00"),
            high=Decimal("2540.00"),
            low=Decimal("2514.00"),
            close=Decimal("2535.00"),
            volume=2100,
        ),
    ]
    with isolated_market_db() as db:
        for b in bars:
            db.add(b)
        db.commit()

    client = TestClient(app)
    resp = client.get(
        "/market/candles/reliance?limit=120",
        headers={"X-API-Key": "test-candles-secret"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["symbol"] == "RELIANCE"
    assert data["count"] == 3
    # Chronological order: closes should be 2510.0, 2515.0, 2535.0
    assert [c["close"] for c in data["candles"]] == [2510.0, 2515.0, 2535.0]
    # ORB window (09:15-09:30 IST) excludes the 09:35 IST bar (high 2540.00)
    assert Decimal(data["orb_high"]) == Decimal("2518.00")
    assert Decimal(data["orb_low"]) == Decimal("2495.25")
