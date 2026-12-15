# AlphaTrade AI — 1-Hour Local Monitoring Report

**Monitoring Window:** `2026-12-15 11:16:00 IST` → `2026-12-15 12:20:03 IST` (13 probes / 12 × 5-minute intervals)
**Branch:** `fix/frontend-auth-buttons-and-contrast` (local uncommitted edits present in `app/api/market.py`, `dashboard/index.html`, `frontend/index.html`, and untracked `tests/unit/test_market_candles_endpoint.py`)
**Backend / Frontend URL:** `http://127.0.0.1:8000` (`/dashboard`)
**Database:** Local SQLite (`alphatrade_v2.db`, overridden via `ALPHATRADE_DATABASE_URL`)
**Execution Mode:** `PAPER` (`NANO_5K` risk profile, `₹5,000.00` capital)
**Secret Redaction:** `ALPHATRADE_API_KEY` (`SET:64`), `ANGEL_API_KEY` (`SET:8`), `ANGEL_TOTP_SECRET` (`SET:26`), `ANGEL_PASSWORD` (`SET:4`), `ALPHATRADE_DATABASE_URL` (`SET:126`)

---

## 1. Executive Health Score & Verdict

| Component | Score | Verdict | Summary |
| :--- | :---: | :---: | :--- |
| **Backend API** | **9 / 10** | **PASS** | `17/18` monitored endpoints returned `200 OK` across all 13 cycles (`0` `500` errors, `0` uncaught tracebacks). Only `/risk/allocation` returned `503` consistently due to missing candles for some default symbols. |
| **Scheduler & Data Pipeline** | **7.5 / 10** | **CONDITIONAL** | APScheduler (`12` jobs, `Asia/Kolkata`) ran reliably every minute (`20 → 84` ticks, `avg_latency_ms` `5.21–7.56 ms` vs `500 ms` SLA, `portfolio_snapshots` `2029 → 2093`). However, live candle ingestion did not grow (`47` static `market_candles`), and `symbols_evaluated` remained `0` (`NANO_5K` skips equity scan; options tick reports `OPTIONS_NOT_CONFIGURED`). |
| **Frontend & SVG Charts** | **5 / 10** | **DRIFT / BLOCKED** | `frontend/index.html` contains all 10 animated SVG chart IDs, whereas `dashboard/index.html` (served at `/dashboard`) only has `equity-svg` (`9/10` new SVG charts missing from `dashboard/index.html`). Live Chrome DevTools inspection was blocked because `DevToolsActivePort` was unavailable. |
| **Overall Readiness (Local Paper)** | **7.5 / 10** | **CONDITIONAL GO** | Core FastAPI server, SQLite persistence, and APScheduler are rock-solid with ~`20 MB` RSS and zero memory leaks. Sync `dashboard/index.html` with `frontend/index.html` and fix `/risk/allocation` partial-symbol handling before sign-off. |

---

## 2. 12-Cycle Telemetry Summary Table

| Cycle | Time (IST) | `/health` (ms) | `/portfolio` (ms) | `market_candles` | `portfolio_snapshots` | Tick Avg Latency (ms) | Endpoint Errors | RSS Memory (MB) |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **0** | 11:16:00 | 58.51 | 4.52 | 47 | 2029 | 5.21 | 1 (`/risk/allocation` 503) | 27.45 |
| **1** | 11:21:29 | 59.08 | 6.44 | 47 | 2034 | 5.77 | 1 (`/risk/allocation` 503) | 21.88 |
| **2** | 11:26:46 | 41.79 | 28.43 | 47 | 2039 | 5.85 | 1 (`/risk/allocation` 503) | 19.51 |
| **3** | 11:32:12 | 32.02 | 27.44 | 47 | 2045 | 5.87 | 1 (`/risk/allocation` 503) | 19.81 |
| **4** | 11:37:27 | 26.31 | 5.69 | 47 | 2050 | 5.81 | 1 (`/risk/allocation` 503) | 19.98 |
| **5** | 11:42:43 | 36.05 | 5.92 | 47 | 2055 | 6.03 | 1 (`/risk/allocation` 503) | 19.39 |
| **6** | 11:48:08 | 31.44 | 6.11 | 47 | 2061 | 6.59 | 1 (`/risk/allocation` 503) | 19.95 |
| **7** | 11:53:26 | 36.89 | 30.81 | 47 | 2066 | 7.36 | 1 (`/risk/allocation` 503) | 19.39 |
| **8** | 11:58:44 | 31.19 | 28.05 | 47 | 2071 | 7.52 | 1 (`/risk/allocation` 503) | 19.53 |
| **9** | 12:03:58 | 43.46 | 7.54 | 47 | 2076 | 7.37 | 1 (`/risk/allocation` 503) | 20.20 |
| **10** | 12:09:19 | 33.23 | 23.88 | 47 | 2082 | 7.25 | 1 (`/risk/allocation` 503) | 19.00 |
| **11** | 12:14:40 | 30.90 | 27.85 | 47 | 2087 | 7.55 | 1 (`/risk/allocation` 503) | 19.60 |
| **12** | 12:20:03 | 50.92 | 4.97 | 47 | 2093 | 7.56 | 1 (`/risk/allocation` 503) | 19.97 |

*Process PID `3340`: CPU time progressed smoothly from `9.44s` → `18.98s` over the hour; RSS memory stayed flat at `19.00–27.45 MB` (no leak).*
*Other DB tables remained stable as expected in idle PAPER mode: `orders = 12`, `positions = 6` (all closed from prior sessions), `backtest_runs = 1`.*

---

## 3. Tab-by-Tab Functional & Chart Audit (Tabs 1–7)

> **Browser Audit Note:** Live Chrome DevTools (`chrome_devtools`) execution at Minute 0 was blocked because Chrome remote debugging was not enabled (`ENOENT: ...\DevToolsActivePort` missing) and the subagent `.env` read prompt timed out. Below are the **verified live API payloads** for each tab paired with **static DOM/SVG inspection** of `frontend/index.html` vs. `dashboard/index.html` (SHA-256 mismatch: `72561b2cb4e4` vs. `c2f18ca6533e`).

| Tab | Target SVGs | `frontend/index.html` | `dashboard/index.html` (Served at `/dashboard`) | Live Backend Payload Observation |
| :--- | :--- | :---: | :---: | :--- |
| **1. Market Overview** | `#market-price-svg`, `#regime-bars-svg`, `#streaming-depth-svg` | **Present** | **MISSING** | `/market/candles/RELIANCE?limit=120`: `200 OK` (`46` bars, `orb_high/low: None`); `/market/candles/NIFTY?limit=120`: `200 OK` (`0` bars); `/market/regime?symbol=RELIANCE&lookback_bars=60`: `200 OK` (`BULL: 1.0, NEUTRAL: 0.0, BEAR: 0.0`, `regime_distribution` sums to `1.0000`); `/market/depth/RELIANCE`: `200 OK` (`status: NOT_SUBSCRIBED`). *(Note: route is `/market/candles-summary`, not `/market/candles/summary`.)* |
| **2. Portfolio & Ledger** | `#equity-svg` | **Present** | **Present** | `/portfolio`: `200 OK` (`cash_balance_inr: "5000.00"`, `net_equity_inr: "5000.00"`, `starting_capital_inr: "5000.00"`). `/portfolio/snapshots?limit=5`: `200 OK`, advancing every minute (`2029 → 2093`). |
| **3. Orders & Fills** | `#sector-pnl-svg` | **Present** | **MISSING** | `/reports/analytics`: `200 OK` (`sector_breakdown: true`); `/orders`: `200 OK` (`12` historical filled orders). |
| **4. Risk & Kill-Switch** | `#risk-alloc-svg`, `#margin-stress-gauge-svg` | **Present** | **MISSING** | `/risk/status`, `/risk/margin-stress`, `/risk/var`, `/surveillance/drift`: all `200 OK`. **`/risk/allocation`: `503 Service Unavailable`** (`Market price unavailable for ...`). |
| **5. Auto Scheduler** | `#tick-latency-svg` | **Present** | **MISSING** | `/runner/status`: `200 OK`, `is_running: true`, `poller_enabled: true`, `jobs_count: 12`, `scheduler_timezone: "Asia/Kolkata"`, `avg_latency_ms: 7.56`, `budget_compliant: true` (`< 500 ms`). |
| **6. Backtest & Research** | `#bt-curve-svg` | **Present** | **MISSING** | `/backtests`: `200 OK` (`1` stored run: `BTR_63052939fb`, `total_trades: 0`, `INCONCLUSIVE`). |
| **7. F&O Options Engine** | `#options-ratchet-svg` | **Present** | **MISSING** | `/options/status`: `200 OK` (`active_position: None`, `session_realized_pnl_inr: "0.00"`, `orb_formed: false`). `/strategy/etf-momentum/status`: `200 OK` (`active_symbol: None`). |

---

## 4. Console, Network & Server Log Errors

- **Uvicorn Server Logs (`task-977.log`):**
  - `ERROR` / `Traceback` count across all 13 cycles: **`0`**
  - `WARNING` count across all 13 cycles: **`0`**
  - HTTP `4xx` / `5xx` log lines:
    - Initial unauthenticated page load before login: `12` × `401 Unauthorized` (expected auth gate).
    - `1` × `503 Service Unavailable` per probe cycle on `GET /risk/allocation` (13 total from monitor probes + 14 from earlier/other calls).
- **Browser Console / Pageerror:** Not captured live due to Chrome `DevToolsActivePort` not being enabled on the host browser.

---

## 5. Data Pipeline & Scheduler Behavior Over 1 Hour

1. **Snapshot Pipeline (`portfolio_snapshots`):** Progressed deterministically by `+1` row every minute (`2029 → 2093`, `+64` rows in 64 minutes), with timestamps advancing in UTC corresponding to `11:16 → 12:20 IST`.
2. **Scheduler Ticks (`nse_intraday_tick`):** Executed `64` ticks (`20 → 84`) with average latency `5.21–7.56 ms` (well within the `500 ms` budget).
3. **Candle Ingestion & Trade Execution:**
   - `market_candles` remained at `47` rows (`46` `RELIANCE`, `0` `NIFTY`), and `symbols_evaluated` stayed `0` on every tick.
   - **Why:** In `NANO_5K` (`₹5,000`) mode with `enable_options_runner=True`, `app/services/daily_runner.py` skips scanning equity symbols unless an equity position is already open, and `job_options_tick()` returns `OPTIONS_NOT_CONFIGURED` because `live_gateway` is `None` in standalone `PAPER` sandbox mode.

---

## 6. Prioritized Issues & Recommended Next Actions

1. **`P0` — `dashboard/index.html` Missing 9 of 10 New Animated SVG Charts (`dashboard/index.html` vs `frontend/index.html`):**
   - `http://127.0.0.1:8000/dashboard` serves `dashboard/index.html`, which lacks `#market-price-svg`, `#regime-bars-svg`, `#streaming-depth-svg`, `#sector-pnl-svg`, `#risk-alloc-svg`, `#margin-stress-gauge-svg`, `#tick-latency-svg`, `#bt-curve-svg`, and `#options-ratchet-svg` (all present in `frontend/index.html`).
   - **Action:** Sync `dashboard/index.html` from `frontend/index.html` (or update `get_dashboard_html()` in `app/api/system.py` to serve `frontend/index.html` directly).
2. **`P1` — `GET /risk/allocation` Returns `503` When Any Default Symbol Lacks Candles (`app/api/risk.py:140-148`):**
   - A missing candle for even 1 of the 6 default symbols (`RELIANCE,TCS,INFY,HDFCBANK,ICICIBANK,SBIN`) aborts the entire endpoint with `503`.
   - **Action:** Filter `sym_list` to symbols with available `MarketCandleRecord` rows (or return `NO_MARKET_DATA` when `< 2` symbols have prices) instead of failing with `503`.
3. **`P2` — Endpoint Path & Snapshot Ordering Consistency (`app/api/market.py`, `app/api/portfolio.py`):**
   - The candle summary route is `/market/candles-summary` (ensure any client/docs referencing `/market/candles/summary` are aligned).
   - Enable Chrome remote debugging (`chrome://inspect/#remote-debugging`) before running the next live 7-tab Playwright/DevTools visual & hover-crosshair verification.
