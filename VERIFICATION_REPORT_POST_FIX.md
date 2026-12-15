# AlphaTrade AI — Post-Fix End-to-End Verification Report

**Verification Window:** `2026-12-15 19:01:33 IST` → `2026-12-15 19:12:33 IST` (3 samples, 5 minutes apart; post-NSE market close)
**Branch:** `fix/frontend-auth-buttons-and-contrast` (uncommitted local edits in `app/api/market.py`, `app/api/risk.py`, `dashboard/index.html`, `frontend/index.html`, `tests/unit/test_capital_allocation_m23.py`, plus untracked `tests/unit/test_market_candles_endpoint.py` and `MONITORING_REPORT_1H.md`)
**Server:** `http://127.0.0.1:8000` (PID `26240`, RSS `22.14–23.46 MB`, `PAPER` mode, `NANO_5K` profile)
**Secret Redaction:** `ALPHATRADE_API_KEY` (`SET:64`, redacted)

---

## 1. Overall Verdict & Component Scores

| Component | Score | Verdict | Summary |
| :--- | :---: | :---: | :--- |
| **Backend API** | **10 / 10** | **PASS** | All **20/20** tested endpoints returned `200 OK` across all 3 stability samples (`GET /risk/allocation` `503` fix verified at `8.32 ms`). |
| **Scheduler & DB** | **9.5 / 10** | **PASS** | APScheduler running (`12` jobs, `is_running: true`, `poller_enabled: true`, `avg_latency_ms: 3.81 ms`, `budget_compliant: true`). `portfolio_snapshots = 2252`, `market_candles = 47`, `total_ticks_executed = 90` (steady post-15:30 IST close). |
| **Tests & Lint** | **7.5 / 10** | **PARTIAL** | `ruff check` (`0` issues) and `git diff --check` (clean) passed. `pytest -q`: **400 passed, 3 failed, 4 skipped** — all 3 failures are `frontend/index.html` vs `dashboard/index.html` byte-sync checks (`CRLF` vs `LF` and unsynced content). |
| **Frontend & SVG Charts** | **5 / 10** | **FAIL (JS Bug)** | Playwright caught `ReferenceError: polyStr is not defined` inside `renderEquityCurve()` (`frontend/index.html:4146`), which leaves `#equity-svg` empty (`children: 0`) and aborts downstream SVG rendering for 5 other charts. `#market-price-svg` + hover tooltip + symbol switching passed. |
| **PR / Deploy Readiness** | **NO-GO (2 quick fixes needed)** | **CONDITIONAL** | Fix the `polyStr` → `polylineStr` typo at `frontend/index.html:4146` and re-sync `dashboard/index.html` with `frontend/index.html` (LF line endings), then re-run the 3 sync tests + Playwright. |

---

## 2. Sync, Pytest & Ruff Results

- **`git status -sb`:** `## fix/frontend-auth-buttons-and-contrast...origin/fix/frontend-auth-buttons-and-contrast`
- **`git diff --check`:** Clean (exit code `0`)
- **`ruff check app/ tests/ scripts/`:** `All checks passed!` (exit code `0`)
- **`frontend/index.html` vs `dashboard/index.html`:** **Out of sync** (SHA-256 `72561b2cb4e4` vs `c2f18ca6533e`; line-ending `LF` vs `CRLF` + content drift)
- **`pytest -q`** (with `ALPHATRADE_DATABASE_URL="sqlite:///./alphatrade_v2.db"`): **`400 passed, 3 failed, 4 skipped, 1 warning in 131.27s`**
  - Failed tests (all 3 assert `fe_bytes == db_bytes`):
    1. `tests/unit/test_credential_free_paper_mode.py::test_frontend_all_tables_wrapped_and_dashboard_in_sync`
    2. `tests/unit/test_final_10x10_hardening.py::test_frontend_vercel_security_headers_and_table_sync`
    3. `tests/unit/test_final_polish_10x10.py::test_tab_indicator_uses_gpu_transform_and_html_synced`

---

## 3. Endpoint & 10-Minute Stability Table

### A. Full 20-Endpoint Verification (Sample 0 @ `19:01:33 IST`)

| Endpoint | Status | Latency (ms) | Key Payload Observation |
| :--- | :---: | :---: | :--- |
| `GET /health` | `200` | `114.48` | `execution_mode: "PAPER"`, `active_risk_profile: "NANO_5K"` |
| `GET /portfolio` | `200` | `39.28` | `starting_capital_inr: "5000.00"`, `cash: "5000.00"`, `net_equity: "5000.00"` |
| `GET /portfolio/snapshots?limit=100` | `200` | `24.74` | `100` returned (`2252` in DB); latest `2026-12-15T09:29:00.015586+00:00` |
| `GET /market/candles/RELIANCE?limit=120` | `200` | `11.21` | `46` bars returned |
| `GET /market/candles/NIFTY?limit=120` | `200` | `2.19` | `0` bars returned |
| `GET /market/candles-summary` | `200` | `4.21` | Summary returned cleanly |
| `GET /market/regime?symbol=RELIANCE&lookback_bars=60` | `200` | `23.75` | `regime: "BULL"`, `hmm_trained: true` |
| `GET /market/depth/RELIANCE` | `200` | `5.01` | `status: "NOT_SUBSCRIBED"` |
| `GET /orders` | `200` | `33.61` | `12` historical orders |
| `GET /reports/analytics` | `200` | `26.38` | `sector_breakdown` present |
| `GET /risk/status` | `200` | `18.41` | `open_positions_count: 0` |
| `GET /risk/allocation` | **`200`** | `8.32` | **Fixed** (no longer `503` on partial symbols) |
| `GET /risk/margin-stress` | `200` | `6.00` | `passed: true`, `composite_utilization_pct: "0.00"` |
| `GET /risk/var` | `200` | `4.31` | Valid VaR response |
| `GET /surveillance/drift` | `200` | `30.23` | Valid drift response |
| `GET /runner/status` | `200` | `32.28` | `is_running: true`, `poller_enabled: true`, `jobs_count: 12`, `avg_latency_ms: 3.81`, `budget_compliant: true` |
| `GET /backtests` | `200` | `31.53` | `1` stored run (`BTR_63052939fb`) |
| `GET /research/monte-carlo?iterations=1000` | `200` | `18.92` | Valid Monte Carlo simulation response |
| `GET /options/status` | `200` | `30.53` | `active_position: null`, `session_realized_pnl_inr: "0.00"` |
| `GET /strategy/etf-momentum/status` | `200` | `3.44` | `active_symbol: null` |

### B. 10-Minute Stability Check (3 Samples, 5 Minutes Apart)

| Sample | Time (IST) | `/health` (ms) | `/risk/allocation` | `portfolio_snapshots` | `market_candles` | Tick Avg Latency (ms) | RSS Memory (MB) |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **0** | 19:01:33 | 114.48 | `200` | 2252 | 47 | 3.81 | 23.46 |
| **1 (+5m)** | 19:07:16 | 35.12 | `200` | 2252 | 47 | 3.81 | 22.14 |
| **2 (+10m)** | 19:12:33 | 38.41 | `200` | 2252 | 47 | 3.81 | 23.18 |

---

## 4. Live Browser Tab-by-Tab & SVG Audit (Tabs 1–7)

Executed via headless Chromium (Playwright) against `http://127.0.0.1:8000/dashboard` (`1440×900`, authenticated with `ALPHATRADE_API_KEY` → `🔓 AUTHENTICATED`):

| Tab | Target SVG(s) | Dimensions (W×H) | SVG Children | Status & Observations |
| :--- | :--- | :---: | :---: | :--- |
| **1. Market Overview** | `#market-price-svg`<br>`#regime-bars-svg`<br>`#streaming-depth-svg` | `1170×178`<br>`1192×96`<br>`1174×117` | `8`<br>`0`<br>`0` | **PARTIAL:** `#market-price-svg` rendered (`₹1269.6` / `₹985.4`), symbol switching (`RELIANCE`, `TCS`, `INFY`, `NIFTY`) worked, and `mousemove` hover tooltip `#market-chart-tooltip` displayed (`"RELIANCE @ 09:37 am IST • ₹1022.00 (Vol 2,000)"`). `#regime-bars-svg` and `#streaming-depth-svg` stayed empty (`0` children) due to the `polyStr` exception aborting `refreshAllData()`. |
| **2. Portfolio & Ledger** | `#equity-svg` | `1170×158` | `0` | **FAIL:** `ReferenceError: polyStr is not defined` at `frontend/index.html:4146` aborted `renderEquityCurve()`, leaving `#equity-svg` empty and `#equity-chart-tooltip` `display: none`. |
| **3. Orders & Fills** | `#sector-pnl-svg` | `1174×132` | `0` | **FAIL (Cascade):** `#sector-tbody` had `1` row, `#sector-pnl-svg` empty (`0` children) due to `polyStr` abort. |
| **4. Risk & Kill-Switch** | `#risk-alloc-svg`<br>`#margin-stress-gauge-svg` | `562×150`<br>`562×150` | `0`<br>`0` | **FAIL (Cascade):** No `503` errors, but both SVGs stayed empty (`0` children) due to `polyStr` abort. |
| **5. Auto Scheduler** | `#tick-latency-svg` | `1174×87` | `1` | **PASS:** Rendered clean empty-state SVG text (`"Collecting intraday tick latency samples..."`). |
| **6. Backtest & Research** | `#bt-curve-svg` | `1174×127` | `1` | **PASS:** Selecting run `BTR_63052939fb` rendered `"No trades in run BTR_63052939fb to plot."` and `#bt-trades-tbody` (`1` row). |
| **7. F&O Options Engine** | `#options-ratchet-svg` | N/A | N/A | **PASS (Empty State):** `active_position` is `null`, so `#options-ratchet-svg` is not mounted. |

- **SVG Sanity Check:** Zero `NaN`, `Infinity`, or `undefined` tokens appeared in any SVG attribute or text across all 7 tabs.

---

## 5. Browser Console, Network & Server Log Errors

- **Playwright `pageerror` (5×):** `ReferenceError: polyStr is not defined` (`frontend/index.html:4146` inside `renderEquityCurve()`).
- **Playwright `console.error` (1×):** `Failed to load resource: the server responded with a status of 404 (Not Found)` (`/favicon.ico`).
- **Uvicorn Server Logs (`task-1111.log`):**
  - `ERROR` / `Traceback`: **`0`**
  - `WARNING`: **`0`**
  - `4xx`/`5xx`: `12` × `401 Unauthorized` on initial unauthenticated load before signing in, and `4` × `404 Not Found` for `GET /favicon.ico`.

---

## 6. Remaining Issues & PR/Deploy Readiness

1. **`P0` — `ReferenceError: polyStr is not defined` (`frontend/index.html:4146`):**
   - Line 4126 declares `const polylineStr = ...`, while line 4146 interpolates `${polyStr}`. Rename `polyStr` → `polylineStr` (and sync `dashboard/index.html`).
2. **`P0` — `frontend/index.html` vs `dashboard/index.html` Byte-Sync Failure (`3` failing `pytest` tests):**
   - Copy `frontend/index.html` → `dashboard/index.html` with matching `LF` line endings so all 3 sync tests pass (`403/403` non-skipped).
3. **`P2` — `openKeyModal()` Modal Sub-Tab (`frontend/index.html:2968`):**
   - `openKeyModal()` calls `openAccountModal()` without `'vault'`, leaving `#key-input` hidden on the Sign In sub-tab. Pass `'vault'` so operator key entry opens directly.
4. **`P2` — Missing `/favicon.ico` (`404`):**
   - Add an inline `<link rel="icon" href="data:,">` or serve a favicon to eliminate the `404` console error.
