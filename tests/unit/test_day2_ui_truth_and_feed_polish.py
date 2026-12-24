"""Focused regression tests for Day 2 UI truth & feed polish fixes."""
from __future__ import annotations

import pathlib
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

import app.api.deps as deps
from app.core.database import PositionRecord, UserRecord, init_db
from app.core.security import create_access_token, hash_password
from app.main import app
from app.reporting.analytics import compute_trade_analytics
from app.services.watchdog import FeedWatchdog

IST = ZoneInfo("Asia/Kolkata")


def test_watchdog_flags_stale_active_symbol_during_market_hours():
  wd = FeedWatchdog(staleness_threshold_seconds=180)
  now_ist = datetime(2026, 12, 21, 11, 30, 0, tzinfo=IST)
  now_utc = now_ist.astimezone(timezone.utc)
  wd.record_tick(now_utc - timedelta(seconds=15))
  wd.record_symbol_bar("RELIANCE", now_utc - timedelta(seconds=420))

  snap = wd.get_health_snapshot(now_utc)
  assert snap["status"] == "STALE_SYMBOLS"
  assert snap["is_healthy"] is False
  assert len(snap["stale_symbols"]) == 1
  assert snap["stale_symbols"][0]["symbol"] == "RELIANCE"


def test_watchdog_flags_registered_symbol_with_no_bars_after_grace_period():
  wd = FeedWatchdog(staleness_threshold_seconds=180)
  now_ist = datetime(2026, 12, 21, 12, 30, 0, tzinfo=IST)
  now_utc = now_ist.astimezone(timezone.utc)
  wd.started_at_utc = now_utc - timedelta(seconds=240)
  wd.register_active_symbols(["TATASTEEL", "NTPC"])
  wd.record_tick(now_utc - timedelta(seconds=10))

  snap = wd.get_health_snapshot(now_utc)
  assert snap["status"] == "STALE_SYMBOLS"
  assert snap["is_healthy"] is False
  assert {s["symbol"] for s in snap["stale_symbols"]} == {"TATASTEEL", "NTPC"}


def test_assets_serve_no_cache_header():
  client = TestClient(app)
  resp = client.get("/assets/app.js")
  assert resp.status_code == 200
  assert resp.headers.get("cache-control") == "no-cache"


def test_health_includes_git_sha_build_stamp_and_symbol_freshness():
  client = TestClient(app)
  resp = client.get("/health")
  assert resp.status_code == 200
  data = resp.json()
  assert "git_sha" in data
  assert "build_stamp" in data
  assert "symbol_freshness" in data


def test_analytics_reconciles_zero_entry_fees_and_returns_none_profit_factor_on_zero_losses(tmp_path):
  db_url = f"sqlite:///{tmp_path / 'analytics_day2.db'}"
  _, SessionLocal = init_db(db_url)
  now = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
  with SessionLocal() as db:
    db.add(
        PositionRecord(
            position_id="POS_TATA_DAY1",
            symbol="TATAMOTORS",
            session_date="2026-12-18",
            status="CLOSED",
            quantity=7,
            entry_price=Decimal("253.3266"),
            exit_price=Decimal("254.6726"),
            initial_stop_price=Decimal("240.65"),
            current_stop_price=Decimal("240.65"),
            trailing_activation_price=Decimal("260.95"),
            trailing_drop_pct=Decimal("0.0150"),
            highest_price_since_entry=Decimal("254.6726"),
            realized_pnl_inr=Decimal("7.56"),
            entry_fees_inr=Decimal("0.00"),
            exit_fees_inr=Decimal("1.13"),
            exit_reason="EOD_FORCED_LIQUIDATION",
            opened_at_utc=now - timedelta(hours=3),
            closed_at_utc=now,
        )
    )
    db.commit()
    res = compute_trade_analytics(db)
  assert res["profit_factor"] is None
  assert res["sector_breakdown"][0]["total_fees_inr"] == "1.86"
  assert res["trades"][0]["entry_fees_inr"] == "0.73"
  assert res["trades"][0]["total_fees_inr"] == "1.86"


def test_portfolio_snapshots_owner_includes_legacy_null_rows(monkeypatch, tmp_path):
  from app.core.config import load_app_config

  db_url = f"sqlite:///{tmp_path / 'snaps_day2.db'}"
  monkeypatch.setenv("ALPHATRADE_DATABASE_URL", db_url)
  monkeypatch.setenv("ALPHATRADE_JWT_SECRET", "test-jwt-secret-at-least-32-chars-long-1234")
  eng, SessionLocal = init_db(db_url)
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="STANDARD_RESEARCH_100K", database_url=db_url)
  monkeypatch.setitem(deps._runtime, "_SessionLocal", SessionLocal)
  monkeypatch.setitem(deps._runtime, "_cfg", cfg)
  monkeypatch.setitem(deps._runtime, "_engine", eng)
  monkeypatch.setattr(deps, "_SessionLocal", SessionLocal)
  import app.api.orders as orders_api
  monkeypatch.setattr(orders_api, "_SessionLocal", SessionLocal)

  from app.core.database import PortfolioSnapshotRecord
  now = datetime.now(timezone.utc)
  with SessionLocal() as db:
    owner = UserRecord(
        email="owner_day2@alphatrade.in",
        password_hash=hash_password("Pass123!"),
        role="OWNER",
        execution_mode="PAPER",
        created_at_utc=now,
    )
    db.add(owner)
    db.flush()
    owner_id = owner.id
    db.add(
        PortfolioSnapshotRecord(
            timestamp_utc=now - timedelta(minutes=2),
            starting_capital_inr=Decimal("5000.00"),
            cash_balance_inr=Decimal("5007.56"),
            deployed_exposure_inr=Decimal("0.00"),
            realized_pnl_inr=Decimal("7.56"),
            unrealized_pnl_inr=Decimal("0.00"),
            total_fees_inr=Decimal("1.86"),
            net_equity_inr=Decimal("5007.56"),
            user_id=None,
        )
    )
    db.add(
        PortfolioSnapshotRecord(
            timestamp_utc=now,
            starting_capital_inr=Decimal("5000.00"),
            cash_balance_inr=Decimal("5007.56"),
            deployed_exposure_inr=Decimal("0.00"),
            realized_pnl_inr=Decimal("7.56"),
            unrealized_pnl_inr=Decimal("0.00"),
            total_fees_inr=Decimal("1.86"),
            net_equity_inr=Decimal("5007.56"),
            user_id=owner_id,
        )
    )
    db.commit()

  tok = create_access_token(user_id=owner_id, email="owner_day2@alphatrade.in", role="OWNER")
  client = TestClient(app)
  resp = client.get("/portfolio/snapshots?limit=100", headers={"Authorization": f"Bearer {tok}"})
  assert resp.status_code == 200
  assert resp.json()["count"] == 2


def test_frontend_day2_truth_guards():
  html = pathlib.Path("frontend/index.html").read_text(encoding="utf-8")
  app_js = pathlib.Path("frontend/assets/app.js").read_text(encoding="utf-8")

  assert "btn-run-tick-header" not in html
  assert "1.25% Stop" not in html
  assert "15.0% of 1R" not in html
  assert "-₹1,500 on 100K" not in html
  assert "Across 13 NIFTY 100 Constituents" not in html
  assert "₹1,000 Wallet" not in html
  assert ">5,923<" not in html
  assert 'id="kpi-exit-mode"' in html
  assert 'id="kpi-cost-to-risk"' in html

  assert "Number(opt.orb_high).toFixed(2)" in app_js
  assert "Total SLA:" in app_js
  assert "NOT TRIGGERED" in app_js
  assert "No active child order execution slices." in app_js
  assert "L2 depth: not subscribed" in app_js
  import re
  assert re.search(r"\?v=\d{8}[a-z]?", html)
  assert 'value="RELIANCE"' not in html
  assert "replace(/\\.\\d+(?=[+-]|$)/, '')" in app_js
