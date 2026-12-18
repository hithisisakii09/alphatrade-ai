"""Playwright headless Chromium smoke test for the 7-tab AlphaTrade AI dashboard."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
import socket
import subprocess
import sys
import time
import urllib.request

import pytest

from app.core.database import (
    BacktestRunRecord,
    BacktestTradeRecord,
    MarketCandleRecord,
    PortfolioSnapshotRecord,
    PositionRecord,
    init_db,
)


def _free_port() -> int:
  with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
    s.bind(("127.0.0.1", 0))
    return int(s.getsockname()[1])


def _seed_smoke_db(db_url: str) -> None:
  _, SessionLocal = init_db(db_url)
  now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
  with SessionLocal() as db:
    for symbol, base_px in (("RELIANCE", Decimal("1250.00")), ("TATASTEEL", Decimal("162.50"))):
      for i in range(50):
        ts = now - timedelta(minutes=50 - i)
        px = base_px + Decimal(str((i % 7) - 3))
        db.add(
            MarketCandleRecord(
                symbol=symbol,
                timestamp_utc=ts,
                open=px - Decimal("1"),
                high=px + Decimal("2"),
                low=px - Decimal("2"),
                close=px,
                volume=1500 + i * 25,
            )
        )
    for i in range(3):
      db.add(
          PortfolioSnapshotRecord(
              timestamp_utc=now - timedelta(minutes=3 - i),
              starting_capital_inr=Decimal("5000.00"),
              cash_balance_inr=Decimal("5000.00"),
              deployed_exposure_inr=Decimal("0.00"),
              realized_pnl_inr=Decimal("125.00"),
              unrealized_pnl_inr=Decimal("0.00"),
              total_fees_inr=Decimal("5.00"),
              net_equity_inr=Decimal("5000.00") + Decimal(str(i * 15)),
          )
      )
    db.add(
        PositionRecord(
            position_id="POS_SMOKE_1",
            symbol="RELIANCE",
            session_date=now.strftime("%Y-%m-%d"),
            side="BUY",
            quantity=5,
            entry_price=Decimal("1240.00"),
            exit_price=Decimal("1265.00"),
            initial_stop_price=Decimal("1220.00"),
            current_stop_price=Decimal("1220.00"),
            trailing_activation_price=Decimal("1260.00"),
            trailing_drop_pct=Decimal("0.015"),
            trailing_activated=False,
            highest_price_since_entry=Decimal("1265.00"),
            status="CLOSED",
            realized_pnl_inr=Decimal("125.00"),
            exit_reason="SMOKE_TEST",
            opened_at_utc=now - timedelta(hours=1),
            closed_at_utc=now - timedelta(minutes=10),
        )
    )
    db.add(
        BacktestRunRecord(
            run_id="BTR_SMOKE_01",
            engine_version="2.1",
            strategy_version="2.0.0",
            cost_version="2026.11.1",
            risk_profile="NANO_5K",
            dataset_id="SMOKE_DS",
            total_trades=1,
            win_rate_pct=Decimal("100.00"),
            profit_factor=Decimal("2.50"),
            net_expectancy_inr=Decimal("125.00"),
            max_drawdown_pct=Decimal("0.50"),
            avg_cost_to_risk_pct=Decimal("5.00"),
            evidence_classification="PROVISIONAL",
        )
    )
    db.add(
        BacktestTradeRecord(
            run_id="BTR_SMOKE_01",
            symbol="RELIANCE",
            session_date=now.strftime("%Y-%m-%d"),
            quantity=5,
            entry_price=Decimal("1240.00"),
            exit_price=Decimal("1265.00"),
            gross_pnl_inr=Decimal("130.00"),
            total_fees_inr=Decimal("5.00"),
            net_pnl_inr=Decimal("125.00"),
            r_multiple_net=Decimal("1.25"),
            holding_minutes=20,
            exit_reason="TAKE_PROFIT",
        )
    )
    db.commit()


@pytest.mark.ui
def test_ui_playwright_all_tabs_and_svgs(tmp_path):
  pw = pytest.importorskip("playwright.sync_api")
  db_path = tmp_path / "ui_smoke.db"
  db_url = f"sqlite:///{db_path}"
  _seed_smoke_db(db_url)

  port = _free_port()
  api_key = "playwright-smoke-test-key-32-chars-min"
  env = os.environ.copy()
  env["ALPHATRADE_DATABASE_URL"] = db_url
  env["ALPHATRADE_EXECUTION_MODE"] = "PAPER"
  env["ALPHATRADE_API_KEY"] = api_key
  env["ALPHATRADE_DATA_PROVIDER"] = "LOCAL_CSV"

  proc = subprocess.Popen(
      [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
      env=env,
      stdout=subprocess.PIPE,
      stderr=subprocess.PIPE,
  )
  try:
    base_url = f"http://127.0.0.1:{port}"
    for _ in range(40):
      try:
        with urllib.request.urlopen(f"{base_url}/health", timeout=2) as r:
          if r.status == 200:
            break
      except Exception:
        time.sleep(0.25)
    else:
      pytest.fail("Uvicorn server failed to start for Playwright smoke test")

    with pw.sync_playwright() as p:
      try:
        browser = p.chromium.launch(headless=True)
      except Exception as exc:
        if os.getenv("CI") != "true":
          pytest.skip(f"Playwright Chromium browser binary not installed locally: {exc}")
        raise

      page = browser.new_page(viewport={"width": 1440, "height": 900})

      console_errors: list[str] = []
      page_errors: list[str] = []
      post_login_failures: list[tuple[int, str]] = []
      logged_in = False

      page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
      page.on("pageerror", lambda e: page_errors.append(str(e)))
      page.on(
          "response",
          lambda r: post_login_failures.append((r.status, r.url)) if logged_in and r.status >= 400 else None,
      )

      page.goto(f"{base_url}/dashboard", wait_until="load", timeout=20000)

      # Real UI authentication via Broker Vault modal
      page.click("#badge-account")
      page.wait_for_selector("#account-modal", state="visible", timeout=5000)
      page.click("#modal-nav-vault")
      page.click("#advanced-auth-details summary")
      page.fill("#key-input", api_key)
      page.click("#btn-save-api-key")
      logged_in = True
      page.wait_for_selector("#account-modal", state="hidden", timeout=5000)

      # Tab 1: Market Overview + real refresh clicks + hover tooltip
      page.click(".tabs .tab-btn:nth-of-type(1)")
      page.click("#btn-refresh-candles")
      page.click("#btn-refresh-regime")
      page.wait_for_selector("#market-price-svg > *", state="attached", timeout=10000)
      page.wait_for_selector("#regime-bars-svg > *", state="attached", timeout=10000)
      mkt_svg = page.locator("#market-price-svg")
      mkt_svg.scroll_into_view_if_needed()
      mkt_box = mkt_svg.bounding_box()
      assert mkt_box is not None and mkt_box["width"] > 0
      page.mouse.move(mkt_box["x"] + mkt_box["width"] * 0.5, mkt_box["y"] + mkt_box["height"] * 0.5)
      page.wait_for_selector("#market-chart-tooltip", state="visible", timeout=5000)
      assert (page.text_content("#market-chart-tooltip") or "").strip() != ""

      # Tab 2: Portfolio & Ledger + hover tooltip
      page.click(".tabs .tab-btn:nth-of-type(2)")
      page.wait_for_selector("#equity-svg > *", state="attached", timeout=10000)
      eq_svg = page.locator("#equity-svg")
      eq_svg.scroll_into_view_if_needed()
      eq_svg.hover()
      eq_box = eq_svg.bounding_box()
      assert eq_box is not None and eq_box["width"] > 0
      page.mouse.move(eq_box["x"] + eq_box["width"] * 0.5, eq_box["y"] + eq_box["height"] * 0.5)
      page.wait_for_selector("#equity-chart-tooltip", state="visible", timeout=5000)
      assert (page.text_content("#equity-chart-tooltip") or "").strip() != ""

      # Tab 3: Orders & Fills
      page.click(".tabs .tab-btn:nth-of-type(3)")
      page.wait_for_selector("#sector-pnl-svg > *", state="attached", timeout=10000)

      # Tab 4: Risk & Kill-Switch + real refresh click
      page.click(".tabs .tab-btn:nth-of-type(4)")
      page.click("#btn-refresh-alloc")
      page.wait_for_selector("#risk-alloc-svg > *", state="attached", timeout=10000)
      page.wait_for_selector("#margin-stress-gauge-svg > *", state="attached", timeout=10000)

      # Tab 5: Auto Scheduler
      page.click(".tabs .tab-btn:nth-of-type(5)")
      page.wait_for_selector("#tick-latency-svg > *", state="attached", timeout=10000)

      # Tab 6: Backtest & Research
      page.click(".tabs .tab-btn:nth-of-type(6)")
      page.wait_for_selector("#backtests-tbody tr", state="attached", timeout=10000)
      page.click("#backtests-tbody tr")
      page.wait_for_selector("#bt-curve-svg > *", state="attached", timeout=10000)

      # Tab 7: F&O Options Engine
      page.click(".tabs .tab-btn:nth-of-type(7)")
      page.wait_for_timeout(300)

      required_svgs = [
          "market-price-svg",
          "regime-bars-svg",
          "equity-svg",
          "sector-pnl-svg",
          "risk-alloc-svg",
          "margin-stress-gauge-svg",
          "tick-latency-svg",
          "bt-curve-svg",
      ]
      svg_report = page.evaluate(
          """(ids) => {
            const out = {};
            for (const id of ids) {
              const el = document.getElementById(id);
              if (!el) { out[id] = { exists: false }; continue; }
              const txt = (el.textContent || '');
              const html = el.innerHTML || '';
              out[id] = {
                exists: true,
                children: el.children.length,
                hasBad: /\\b(NaN|undefined|Infinity)\\b/.test(txt + ' ' + html),
              };
            }
            return out;
          }""",
          required_svgs,
      )

      # Mobile viewport (375x812) horizontal overflow check on Tabs 1 and 2
      page.set_viewport_size({"width": 375, "height": 812})
      for tab_idx in (1, 2):
        page.click(f".tabs .tab-btn:nth-of-type({tab_idx})")
        page.wait_for_timeout(300)
        overflow = page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth + 2")
        assert overflow, f"Horizontal overflow detected on mobile viewport (375x812) at Tab {tab_idx}"

      browser.close()

    assert page_errors == [], f"Page errors: {page_errors}"
    assert console_errors == [], f"Console errors: {console_errors}"
    assert post_login_failures == [], f"HTTP >= 400 after login: {post_login_failures}"
    for svg_id, info in svg_report.items():
      assert info["exists"], f"Missing SVG #{svg_id}"
      assert info["children"] > 0, f"Empty SVG #{svg_id}"
      assert not info["hasBad"], f"NaN/undefined/Infinity found in #{svg_id}"
  finally:
    proc.terminate()
    try:
      proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
      proc.kill()
