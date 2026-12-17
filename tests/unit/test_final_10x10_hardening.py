"""Final 10/10 hardening tests: Yahoo rounding, auth rate limits, CSP, pooling, and provenance."""

from datetime import datetime, timezone
from decimal import Decimal
import json
import pathlib
import re
import sys
import types
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app.api.auth import reset_auth_rate_limiter
from app.core.database import init_db
from app.data.providers import YahooFinanceDataProvider
from app.main import app
from app.reporting.reports import list_backtest_summaries


def test_yahoo_finance_rounds_binary_floats_with_round_price(monkeypatch):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  provider = YahooFinanceDataProvider()
  ts_int = int(datetime(2026, 11, 11, 4, 0, tzinfo=timezone.utc).timestamp())
  payload = {
      "chart": {
          "result": [
              {
                  "timestamp": [ts_int],
                  "indicators": {
                      "quote": [
                          {
                              "open": [1283.699951171875],
                              "high": [1285.0999755859375],
                              "low": [1280.050048828125],
                              "close": [1283.699951171875],
                              "volume": [1500],
                          }
                      ]
                  },
              }
          ],
          "error": None,
      }
  }
  mock_resp = MagicMock()
  mock_resp.status_code = 200
  mock_resp.json.return_value = payload
  mock_client = MagicMock()
  mock_client.__enter__ = MagicMock(return_value=mock_client)
  mock_client.__exit__ = MagicMock(return_value=False)
  mock_client.get.return_value = mock_resp

  with patch("app.data.providers.httpx.Client", return_value=mock_client):
    bars = provider.fetch_1m_candles(
        "RELIANCE",
        datetime(2026, 11, 11, 3, 55, tzinfo=timezone.utc),
        datetime(2026, 11, 11, 4, 5, tzinfo=timezone.utc),
    )

  assert len(bars) == 1
  assert bars[0].open == Decimal("1283.70")
  assert bars[0].high == Decimal("1285.10")
  assert bars[0].low == Decimal("1280.05")
  assert bars[0].close == Decimal("1283.70")


def test_auth_login_and_register_rate_limit_returns_429_with_retry_after(monkeypatch):
  monkeypatch.setenv("ALPHATRADE_AUTH_RATE_LIMIT_LOGIN", "2")
  monkeypatch.setenv("ALPHATRADE_AUTH_RATE_LIMIT_REGISTER", "2")
  reset_auth_rate_limiter()
  client = TestClient(app)

  # 2 login attempts from same IP succeed/fail normally (not 429), 3rd hits 429
  for _ in range(2):
    r = client.post(
        "/auth/login",
        json={"email": "nobody@example.com", "password": "wrongpassword"},
        headers={"X-Forwarded-For": "203.0.113.50"},
    )
    assert r.status_code != 429

  r_limited = client.post(
      "/auth/login",
      json={"email": "nobody@example.com", "password": "wrongpassword"},
      headers={"X-Forwarded-For": "203.0.113.50"},
  )
  assert r_limited.status_code == 429
  assert int(r_limited.headers["Retry-After"]) >= 1

  # Register rate limit per IP
  for idx in range(2):
    r = client.post(
        "/auth/register",
        json={"email": f"user{idx}@example.com", "password": "short"},
        headers={"X-Forwarded-For": "203.0.113.51"},
    )
    assert r.status_code != 429

  r_reg_limited = client.post(
      "/auth/register",
      json={"email": "user2@example.com", "password": "short"},
      headers={"X-Forwarded-For": "203.0.113.51"},
  )
  assert r_reg_limited.status_code == 429
  assert int(r_reg_limited.headers["Retry-After"]) >= 1


def test_frontend_vercel_security_headers_and_table_sync():
  root = pathlib.Path(__file__).resolve().parents[2]
  vercel_cfg = json.loads((root / "frontend" / "vercel.json").read_text(encoding="utf-8"))
  headers_list = vercel_cfg["headers"][0]["headers"]
  header_map = {h["key"]: h["value"] for h in headers_list}

  for req_key in (
      "Content-Security-Policy",
      "Strict-Transport-Security",
      "X-Frame-Options",
      "X-Content-Type-Options",
      "Referrer-Policy",
  ):
    assert req_key in header_map
    assert header_map[req_key]

  assert "frame-ancestors 'none'" in header_map["Content-Security-Policy"]
  assert "object-src 'none'" in header_map["Content-Security-Policy"]

  fe_bytes = (root / "frontend" / "index.html").read_bytes()
  assert not (root / "dashboard" / "index.html").exists()

  html_text = fe_bytes.decode("utf-8")
  css_text = (root / "frontend" / "assets" / "styles.css").read_text(encoding="utf-8")
  assert "LIVE REAL MONEY" not in html_text
  assert "GO (System Approved for Session)" not in html_text
  assert "System Approved for Session" not in html_text
  assert "F&amp;O MODE UNKNOWN" in html_text
  assert "NOT RUN" in html_text
  assert '[data-theme="dark"] select' in css_text
  assert "flex-wrap: nowrap;" in css_text
  assert "unsafe-inline" not in header_map["Content-Security-Policy"].split("script-src", 1)[1].split(";", 1)[0]
  for m in re.finditer(r"<table>", html_text):
    preceding = html_text[max(0, m.start() - 80) : m.start()]
    assert '<div class="table-container">' in preceding


def test_postgres_connection_pool_checkout_and_release(monkeypatch):
  returned: list[object] = []

  class _FakePoolCursor:
    description = None

    def execute(self, sql, params=None):
      self._sql = sql

    def fetchall(self):
      if "information_schema.columns" in getattr(self, "_sql", ""):
        return [("orders", "id", "INTEGER"), ("orders", "user_id", "INTEGER")]
      return []

  class _FakePoolConn:
    closed = False

    def cursor(self):
      return _FakePoolCursor()

    def commit(self):
      pass

    def rollback(self):
      pass

  fake_conn = _FakePoolConn()

  class _FakeConnectionPool:
    def __init__(self, conninfo, **kwargs):
      self.conninfo = conninfo
      self.kwargs = kwargs

    def getconn(self):
      return fake_conn

    def putconn(self, conn):
      returned.append(conn)

  fake_psycopg = types.ModuleType("psycopg")
  fake_psycopg_pool = types.ModuleType("psycopg_pool")
  fake_psycopg_pool.ConnectionPool = _FakeConnectionPool  # type: ignore[attr-defined]
  monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)
  monkeypatch.setitem(sys.modules, "psycopg_pool", fake_psycopg_pool)

  pool, SessionLocal = init_db("postgresql://user:pass@localhost:5432/alphatrade")
  assert isinstance(pool, _FakeConnectionPool)
  assert returned == [fake_conn]  # init connection returned after DDL

  with SessionLocal() as db:
    assert db.conn is fake_conn
  assert returned == [fake_conn, fake_conn]


def test_backtest_report_includes_engine_version_provenance():
  _, SessionLocal = init_db("sqlite:///:memory:")
  with SessionLocal() as db:
    db.conn.execute(
        "INSERT INTO backtest_runs(run_id, strategy_version, cost_version, risk_profile, dataset_id, "
        "total_trades, win_rate_pct, profit_factor, net_expectancy_inr, max_drawdown_pct, "
        "avg_cost_to_risk_pct, evidence_classification, created_at_utc) "
        "VALUES('RUN_1', '2.0', '1.0', 'STANDARD_RESEARCH_100K', 'DS_1', 10, 60.0, 1.5, 100.0, 2.0, 10.0, 'EXPLORATORY', '2026-11-11T00:00:00+00:00')"
    )
    summaries = list_backtest_summaries(db)
  assert len(summaries) == 1
  assert summaries[0]["engine_version"] == "2.1-chronological-hardened"
