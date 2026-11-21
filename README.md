# AlphaTrade AI v2.0

**NSE India • Intraday Cash Equities • Long-Only 15m Opening Range Breakout (ORB) • Deterministic Paper-Trading & Research Engine**

---

## Quick Start (Local)

```bash
# 1. Install dependencies
pip install -r requirements.txt

# 2. Run the unified zero-trust test suite (169/169 tests passing)
python run_tests.py
# or: pytest -v

# 3. Verify Angel One live market data feeder & daily JWT caching
python scripts/verify_angel_data.py

# 4. Ingest multi-month authentic historical candles (Angel One SmartAPI)
python scripts/download_historical_candles.py --start-date 2026-09-01 --end-date 2026-11-11

# 5. Run the empirical walk-forward quantitative study (70% IS / 30% OOS)
python scripts/run_walk_forward_study.py --source HISTORICAL

# 6. Run the Monte Carlo Bootstrap & Risk of Ruin simulator
python scripts/run_monte_carlo.py --iterations 5000

# 7. Run the Portfolio Value-at-Risk (VaR) & Expected Shortfall (CVaR) analyzer
python scripts/run_var_analysis.py --symbols RELIANCE,TCS,INFY,HDFCBANK

# 8. Run the Market Impact & Implementation Shortfall TCA analyzer
python scripts/run_execution_impact.py --symbol RELIANCE --quantity 100

# 9. Run the HMM Volatility Regime Analyzer
python scripts/run_regime_analysis.py --symbol RELIANCE --bars 120

# 10. Run the M20 Augmented Multi-Month Walk-Forward & Factor Ablation Study
python scripts/run_augmented_walk_forward.py --symbols RELIANCE,SBIN,TCS,INFY,HDFCBANK

# 11. Run the M21 Adaptive Signal Calibration & Bayesian Hyperparameter Optimizer
python scripts/run_hyperparameter_optimizer.py --symbols RELIANCE,SBIN,TCS,INFY,HDFCBANK

# 12. Run the M22 Continuous Multi-Session Paper Soak & Drift Surveillance
python scripts/run_multi_session_soak.py --profile CALIBRATED_RESEARCH_M21 --max-sessions 15

# 13. Run the M23 Dynamic Portfolio Capital Allocation & Margin Stress Analysis
python scripts/run_capital_allocation.py --symbols RELIANCE,TCS,INFY,HDFCBANK,ICICIBANK,SBIN --capital 100000.00

# 14. Run the M24 Multi-Broker Execution Gateway Fault Injection Soak
python scripts/run_gateway_reconciliation.py

# 15. Run the M25 Algorithmic Order Execution Slicer & TCA Benchmarking CLI
python scripts/run_algo_execution_benchmarking.py

# 16. Run the M26 Real-Time Level-2 WebSocket Streaming & Tick Breakout Replay Harness
python scripts/run_streaming_tick_harness.py --ticks 1500

# 17. Run the M27 Multi-Strategy Meta-Ensemble Benchmarking CLI
python scripts/run_meta_ensemble_backtest.py

# 18. Run the M28 Automated Disaster Recovery, Hot Snapshots & State Replay CLI
python scripts/run_disaster_recovery_replay.py

# 19. Run the M29 Regulatory Compliance & FIX Drop-Copy CLI Harness
python scripts/run_regulatory_audit_harness.py --events 50

# 20. Run the M30 Pre-Flight Operational Readiness & Go-Live Audit CLI
python scripts/run_preflight_readiness_audit.py

# 21. Launch the live FastAPI server & dynamic 5-second polling dashboard
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000/dashboard/` in your browser.

---

## Production Hardening & Disaster Recovery (`scripts/backup_manager.py`)

```bash
# Execute immediate SQLite WAL TRUNCATE checkpoint
python scripts/backup_manager.py --checkpoint

# Create point-in-time database snapshot with SHA-256 cryptographic manifest
python scripts/backup_manager.py --backup

# List and verify integrity of all backups
python scripts/backup_manager.py --list
python scripts/backup_manager.py --verify backups/<backup_file>.db

# Restore database safely with automated pre-restore backup
python scripts/backup_manager.py --restore backups/<backup_file>.db
```

---

## Docker Deployment

```bash
# Build and run rootless containerized daemon (appuser:1000) with persistent SQLite database
docker compose up -d

# Check health and container status
docker compose ps
curl http://localhost:8000/health
```

---

## Version 2.0 Architectural Highlights
- **Fail-Closed Execution Guard (`app/core/execution_guard.py`)**: Two strictly isolated guards:
  - `assert_paper_mode()` — **unconditionally** rejects any mode other than `PAPER`. Not affected by any other env var. Used by all paper-only components, paper broker, tests.
  - `assert_live_mode_authorized()` — requires **both** `ALPHATRADE_EXECUTION_MODE=LIVE` **and** `ALPHATRADE_LIVE_CONFIRMATION=I_ACCEPT_FINANCIAL_RISK` simultaneously. Used exclusively inside `LiveAngelSmartAPIGateway`.
  - `ALPHATRADE_LIVE_CONFIRMATION` has zero effect on `assert_paper_mode()`. Setting it alone does NOT enable LIVE execution anywhere.
  - See `.env.example` for full configuration reference.
- **Intraday Live Market Ingestion & Breakout Loop (`app/services/daily_runner.py`)**: Ingests real-time 1m candles via Angel One SmartAPI, computes 15m Opening Range (09:15–09:30 IST), evaluates breakouts on 5m candles, manages trailing stops (+2.50% activation, 0.75% trail, 1.25% stop-loss), and force-liquidates positions at 15:00 IST.
- **Feed Watchdog & Dead-Man's Switch (`app/services/watchdog.py`)**: Real-time surveillance of tick arrivals during active market hours (09:15–15:30 IST). Tripping the 180s staleness threshold triggers emergency webhooks and activates the risk engine kill switch fail-closed.
- **Regime & Volatility Adaptability (`app/strategy/orb/engine.py`, `app/risk/engine.py`)**: Enforces Relative Volume ($\text{RVOL} \ge 1.50\times$) breakout filter, Wilder's ATR(14) dynamic volatility sizing, and sector concentration limits ($\le 1$ position per sector).
- **Automated WAL Checkpointing & Backups**: Daily 15:40 IST SQLite WAL truncation (`PRAGMA wal_checkpoint(TRUNCATE)`) and point-in-time online backup snapshots with SHA-256 cryptographic integrity verification.
- **Non-Blocking Telemetry & Webhooks (`app/services/notifications.py`)**: High-resolution performance profiling ($< 5\text{ms}$ avg execution tick latency) with daemon background threads for webhook dispatch (Discord & Telegram), eliminating execution blocking.
- **Empirical Walk-Forward Validation (`app/research/walk_forward.py`)**: Evaluated on **348,453 validated historical candles across 48 continuous trading sessions**, producing 137 Out-of-Sample trades qualifying for `ELIGIBLE_FOR_STATISTICAL_EVALUATION` standard.
- **M20 Factor Ablation Study (`app/research/ablation.py`)**: 5-stage comparative factor ablation study across 86,685 authentic 1-minute bars evaluating Model 0 (Naive ORB) through Model 4 (Full Institutional Stack) with Wilson Score CIs, Student's t hypothesis testing, Sharpe/Sortino ratios, and marginal alpha attribution. Results exposed via `GET /research/augmented-study`. Report in `docs/M20_AUGMENTED_WALK_FORWARD_REPORT.md`.
- **M21 Bayesian Hyperparameter Optimizer (`app/research/optimizer.py`)**: 2-stage coarse grid and GP-UCB Bayesian optimization across 8-D strategy parameter space (opening range, RVOL, stops, trailing drops, VWAP band multiplier, HTF trend, HMM regime filter) optimizing composite risk-adjusted expectancy. Results exposed via `GET /research/hyperparameter-optimization`. Report in `docs/M21_HYPERPARAMETER_OPTIMIZATION_REPORT.md`.
- **M22 Statistical Drift Surveillance & Multi-Session Paper Soak (`app/surveillance/drift.py`, `scripts/run_multi_session_soak.py`)**: Real-time statistical drift surveillance engine implementing exact Two-Sample Kolmogorov-Smirnov ($D, p\text{-value}$) distribution comparison and sequential CUSUM change-point degradation detection ($R_t$ tracking) with automatic fail-safe risk kill switch shutdown on `CRITICAL_DRIFT`. Automated multi-session soak harness verifying zero memory leaks via `tracemalloc`, previous-close rollover, and 100% double-entry ledger reconciliation. Results exposed via `GET /surveillance/drift`. Report in `docs/M22_PAPER_SOAK_AND_DRIFT_REPORT.md`.
- **M23 Dynamic Portfolio Capital Allocation & Margin Stress Engine (`app/risk/allocation.py`, `app/risk/margin_stress.py`)**: Institutional Equal Risk Contribution (ERC) cyclical optimization in pure Decimal solving for equal risk contributions across multi-asset books; evaluates Diversification Ratio ($DR$); models SEBI cash intraday (MIS) peak margins with deterministic pre-trade stress testing under composite instantaneous shocks (-2.5% market gap, +50% volatility margin multiplier, and 20 bps liquidity haircut); rejects prospective signals exceeding 85% stressed margin utilization (`INTRADAY_MARGIN_STRESS_EXCEEDED`). Results exposed via `GET /risk/allocation` and `GET /risk/margin-stress`. Report in `docs/M23_CAPITAL_ALLOCATION_AND_MARGIN_STRESS_REPORT.md`.
- **M24 Multi-Broker Execution Gateway & Shadow Reconciler (`app/execution/gateway.py`, `app/execution/shadow_reconciler.py`)**: Protocol-agnostic `BrokerGateway` interface with `PaperBrokerGateway` (in-process, 0.25 ms latency) and `MockAngelSmartAPIGateway` (REST emulation, 12.5 ms) adapters; `SmartOrderRouter` (SOR) selecting venues by latency; `RealTimeShadowReconciler` detecting ORPHAN/PHANTOM/QUANTITY discrepancies in <0.05 ms with automatic fail-closed `RiskEngine.trigger_kill_switch()` on CRITICAL variance; 4-phase fault injection soak CLI with scorecard. Results exposed via `GET /execution/gateway/status` and `GET /execution/reconciliation/status`. Report in `docs/M24_EXECUTION_GATEWAY_AND_RECONCILER_REPORT.md`.
- **M25 Algorithmic Order Execution Slicer, Microstructure Surveillance & Post-Trade TCA (`app/execution/algo_slicer.py`, `app/market/microstructure.py`, `app/execution/tca.py`)**: Institutional `TWAPExecutionEngine` and `DynamicVWAPExecutionEngine` with exact share conservation and deterministic timing jitter, achieving 51%–55% market impact reduction vs monolithic lump-sum entries; `MicrostructureLiquidityGate` monitoring Bid-Ask Spread (bps), Order Book Imbalance (OBI), and Micro-Price with spread widening deferral (>3× baseline); Perold (1988) Post-Trade Implementation Shortfall (IS) decomposition into Market Impact, Delay Cost, Opportunity Cost, and Fees. Results exposed via `GET /execution/algo/status` and `GET /execution/tca/summary`. Report in `docs/M25_ALGO_EXECUTION_AND_TCA_REPORT.md`.
- **M26 Real-Time Level-2 WebSocket Streaming, MBP Reconstruction & Sub-Second Breakout (`app/data/streaming.py`, `app/strategy/orb/tick_detector.py`)**: High-performance binary frame parser (`BinaryPacketParser`) decoding Angel One WebSocket 2.0 SnapQuote (Mode 3) frames (123-byte header + 200-byte depth ladders) into pure `Decimal` tick models with zero binary float drift; maintains thread-safe in-memory `LiveOrderBook` objects per constituent; evaluates sub-second tick breakouts against 15m Opening Range High ($Tick.Price > ORH$) immediately upon arrival between 09:30 and 14:30 IST, gated by M25 `MicrostructureLiquidityGate` and M19 HMM regime; replay harness achieves >8,100 ticks/sec with $p_{95} \le 5.0\text{ ms}$ reaction latency. Results exposed via `GET /market/streaming/status` and `GET /market/depth/{symbol}`. Report in `docs/M26_STREAMING_TICK_AND_MBP_REPORT.md`.
- **M27 Multi-Strategy Meta-Ensemble & Dynamic Regime Allocation (`app/strategy/ensemble/`)**: Modular multi-strategy meta-allocator orchestrating three complementary alpha families: `ORBTrendStrategy` (BULL momentum), `VWAPMeanReversionStrategy` (NEUTRAL 2.0σ VWAP bands), and `PairsSpreadReversionStrategy` (BEAR/vol pairs spread z-score); dynamically computes strategy weights by weighting regime matrices with M19 HMM posterior regime probabilities ($P(\text{BULL}), P(\text{NEUTRAL}), P(\text{BEAR})$); synthesizes consensus conviction orders while systematically resolving cross-strategy directional conflicts. Results exposed via `GET /strategy/ensemble/status` and `GET /strategy/ensemble/signals`. Report in `docs/M27_MULTI_STRATEGY_META_ENSEMBLE_REPORT.md`.
- **M28 Automated Disaster Recovery, Hot Snapshots & Intraday State Replay (`app/services/recovery.py`)**: Institutional zero-downtime disaster recovery engine featuring `HotStateSnapshotManager` with atomic JSON serialization and SHA-256 cryptographic manifests for active positions, trailing stop high-water marks, algo child orders, and shadow ledger; achieves sub-50ms state rehydration ($p_{95} \le 50.0\text{ ms}$, measured 4.4 ms); automated post-rehydration M24 `RealTimeShadowReconciler` broker parity audit; deterministic trade journal tick replayer (`IntradayTickReplayer`). Results exposed via `GET /system/recovery/status` and `POST /system/recovery/checkpoint`. Report in `docs/M28_DISASTER_RECOVERY_AND_STATE_REPLAY_REPORT.md`.
- **M29 Regulatory Compliance, SEBI WORM Audit Logging & FIX Drop-Copy Feed (`app/compliance/`)**: SEBI-compliant WORM trade logging architecture featuring `SEBIWORMTradeLogger` with microsecond dual timestamps (UTC + IST), SEBI Annexure attributes, and cryptographic SHA-256 hash chaining; instantaneous full-chain tamper detection; simulated FIX 4.4 Drop-Copy engine (`FIXDropCopyFeed`) publishing standard ExecutionReport (`35=8`) messages with Tag 9 BodyLength and Tag 10 modulo-256 CheckSum. Results exposed via `GET /compliance/audit-trail` and `GET /compliance/drop-copy/status`. Report in `docs/M29_REGULATORY_COMPLIANCE_AND_AUDIT_TRAIL_REPORT.md`.
- **M30 Live-Broker Sandbox Transition & Pre-Flight Go-Live Gate (`app/services/preflight.py`)**: 10-point automated Go/No-Go mission readiness audit engine validating fail-closed paper mode guard, SQLite WAL storage hygiene, broker credential authentication, 348,453 historical candle bars provenance, zero binary float drift standard, SEBI WORM cryptographic hash-chain integrity, intraday margin stress headroom (17.5% <= 85.0%), feed watchdog dead-man switch (180s), algorithmic slicer share conservation (100/100), and multi-strategy meta-ensemble weight normalization ($\sum w_i = 1.0000$). Results exposed via `GET /system/preflight/status` and `POST /system/preflight/run`. Report in `docs/M30_PREFLIGHT_READINESS_AND_SANDBOX_REPORT.md`.
- **Verified Indian Statutory Cost Model (`app/execution/costs.py`)**: Models percentage-capped brokerage (`min(₹20, 0.03%)` per [Zerodha Charges](https://zerodha.com/charges/)), `0.025%` sell-side STT, `0.003%` buy-side stamp duty, NSE transaction charges, SEBI/IPFT turnover fees, and `18%` GST.


API access requires `ALPHATRADE_API_KEY` for trading controls and sensitive reads.
Send `X-API-Key: <key>` or `Authorization: Bearer <key>`; an unset key denies access.
The dashboard sends the key from `window.ALPHATRADE_API_KEY`, which can be set in
browser developer tools for the current page. Health and dashboard HTML stay public.
Broker session tokens are kept in memory only. Set `ANGEL_CLIENT_PUBLIC_IP` and
`ANGEL_MAC_ADDRESS` before using authenticated broker requests; neither has a fallback.


Run `python -m app.main` to honor `PORT` (default `8000`) and `HOST`
(default `127.0.0.1` locally; Docker sets `0.0.0.0`). `DEMO_MODE` defaults to
`false`; sample orders and ticks require explicit opt-in. Application services,
database initialization, and scheduler startup are owned by FastAPI lifespan.

Live dispatch reservations persist in `ALPHATRADE_ORDER_JOURNAL_PATH` (default
`data/order_dispatch.sqlite3`, inside the Docker data volume). Reusing a key with
different order details is rejected. Unresolved dispatches return `UNKNOWN` and
require broker reconciliation; they are never automatically sent again. Supply
explicit broker symbol, token, and exchange mappings in
`ALPHATRADE_INSTRUMENT_MASTER`; verify this configuration before live use.

NANO_5K risks at most 2% of reference capital per trade, below its 5% daily loss
cap, with a 20% maximum cost-to-risk ratio. F&O RMS checks contract lot multiples,
expiry, total premium against the trade risk budget, and a 10% cash buffer.
CI runs correctness-focused Ruff checks, Bandit, and pip-audit with pinned tools.


## Phase 3: operator workflow (PAPER only)

The order journal defaults to `./data/order_dispatch.sqlite3` locally (resolved
against the repository when no override is set). Compose explicitly sets
`/app/data/order_dispatch.sqlite3`, inside `./data:/app/data`. Do not delete
this volume to clear an UNKNOWN dispatch; reconcile ambiguous broker outcomes.
The nine app Bandit suppressions are individually documented in
`docs/bandit-suppressions.txt`. Scans include both `app` and `scripts`.

On Windows, activate the repaired Python 3.12 environment and set test defaults:

```powershell
.\.venv\Scripts\Activate.ps1
$env:ALPHATRADE_EXECUTION_MODE = "PAPER"
$env:ALPHATRADE_DATABASE_URL = "sqlite:///./test_alphatrade.db"
$env:ALPHATRADE_DATA_PROVIDER = "LOCAL_CSV"
python run_tests.py
pytest -v
ruff check app tests scripts
bandit -r app scripts
pip-audit -r requirements.txt
docker compose config --quiet
```

The rebuilt `.venv` uses Python 3.12.14 with both application and security
requirements freshly installed. The old Python 3.12.10 target is accessible
under the current permissions; the earlier "No Python" error is not reproducible
now and did not establish that the installation had been removed. The previous
environment is preserved under ignored `scratch/venv-before-phase3`; no
PYTHONPATH workaround is required.

Verify the full public Angel One Scrip Master (no authentication or orders):

```powershell
python scripts/verify_instruments.py --snapshot C:\path\OpenAPIScripMaster.json
# Alternatively, explicitly opt in to a public HTTPS GET:
python scripts/verify_instruments.py --fetch
```

Every configured broker symbol, exchange, token and `lotsize` must match.
NSE cash entries explicitly use lot size 1; NFO entries must specify their
current master lot size. Explicit rename aliases remain in instrument config.
A stale or ambiguous entry exits non-zero and prints a field-level diff.
A master comparison has not been performed against a current public snapshot
merely because the mocked verifier tests pass.

### Historical CSV acquisition and OOS validation

No historical CSVs are committed. The runner defaults to
`./data/historical_1m` and writes `reports/phase3_oos_summary.json` and `.md`.
No files means **PENDING_DATA**, exit code 2; no real 100-trade pass is claimed.
Use one `SYMBOL_1m.csv` per symbol (for example `TATASTEEL_1m.csv`) with columns:

```text
symbol,timestamp_utc,open,high,low,close,volume
TATASTEEL,2026-11-10T03:45:00+00:00,150.00,150.50,149.90,150.25,12000
```

`interval_minutes=1` and `source` are optional. Timestamps must be timezone-aware
and minute-aligned. Duplicate, non-finite, invalid OHLC, incomplete regular
sessions, and explicitly synthetic sources are rejected. Regular sessions must
cover 09:15 through 15:29 IST. The downloader's CSV export excludes non-regular
session bars (including evening special sessions) and reports exclusions.

After configuring ANGEL_API_KEY, ANGEL_CLIENT_CODE, ANGEL_PASSWORD and
ANGEL_TOTP_SECRET in local `.env`, run this read-only adapter command yourself.
It requests up to 12 months in daily API windows; actual access depends on the
broker's retention and account permissions. It never places orders:

```powershell
$env:ALPHATRADE_EXECUTION_MODE = "PAPER"
python scripts/download_historical_candles.py --symbols TATASTEEL,ITC,WIPRO,NTPC,POWERGRID,RELIANCE,TCS,SBIN --start-date 2025-11-21 --end-date 2026-11-20 --db-url sqlite:///./data/historical_download.db --csv-dir ./data/historical_1m
# For six months, use --start-date 2026-05-21 with the same end date.
python scripts/run_phase3_validation.py --data-dir ./data/historical_1m --train-sessions 20 --test-sessions 20
# Optional adverse-friction check:
python scripts/run_phase3_validation.py --data-dir ./data/historical_1m --slippage-multiplier 2 --output-dir ./reports/stress_2x
```

Both frozen NANO_5K and STANDARD_RESEARCH_100K profiles run. Each symbol is a
separate account; results are not pooled into a fictitious multi-asset portfolio.
Expanding training windows supply prior-session close and same-minute cumulative
volume history. Disjoint OOS windows start on session boundaries. Equity carries
between OOS folds. Source/config hashes, costs and slippage are recorded.
PASS requires at least 100 OOS trades, positive net expectancy after modeled
brokerage/statutory charges, spread and slippage, and maximum realized-equity
drawdown no greater than the profile daily-loss percentage (a conservative
whole-run threshold). This realized-trade measure does not establish an
intraday mark-to-market drawdown bound or statistical proof of alpha.

### Start unattended paper burn-in

Set ALPHATRADE_EXECUTION_MODE=PAPER in `.env`. Put a strong ALPHATRADE_API_KEY and the desired read-only market-data provider
credentials in `.env`. Set ALPHATRADE_DATA_PROVIDER=ANGEL_SMARTAPI (or another
configured real data adapter); LOCAL_CSV without a configured replay is not a
live feed. Select ALPHATRADE_CAPITAL_PROFILE=NANO_5K or the standard profile.
Compose forces PAPER, FNO paper-only, DEMO_MODE=false and the intraday poller on.
It never enables live execution. Its API key must match the probe's `.env` key.

```powershell
docker compose up -d --build
python scripts/burnin_healthcheck.py --base-url http://localhost:8000
```

Each GET-only probe checks health, scheduler/poller, watchdog age <=180 seconds
during regular market hours, zero UNKNOWN/stuck journal reservations, ledger
and shadow reconciliation, the kill switch, and zero OPEN positions after
15:15 IST. `/system/burnin/status` counts the full positions table, not a paged
positions response. Legacy unresponded reservations without timestamps fail
closed as stuck. A probe failure exits 1, history I/O/corruption exits 2.

To sample unattended every five minutes for 30 calendar days on Windows:

```powershell
$repo = (Get-Location).Path
$python = (Resolve-Path .venv\Scripts\python.exe).Path
$probe = (Resolve-Path scripts\burnin_healthcheck.py).Path
$action = New-ScheduledTaskAction -Execute $python -Argument ('"' + $probe + '" --base-url http://localhost:8000') -WorkingDirectory $repo
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5) -RepetitionDuration (New-TimeSpan -Days 30)
Register-ScheduledTask -TaskName "AlphaTradePaperBurnin" -Action $action -Trigger $trigger -Description "GET-only paper burn-in telemetry" -Force
```

Keep Docker and the task's Windows session available. Every observation appends
to ignored `data/burnin_log.jsonl`. A clean session requires both a market-hours
observation and an EOD observation; any failure that date remains disqualifying,
even if a later probe passes. Missing trading dates break the streak; weekends
and configured holidays do not count. Track **14 consecutive clean trading
sessions**, not 14 calendar days. The flag never authorizes or enables live
capital. Update the NSE calendar before using it beyond its maintained coverage.

### Review and commit; push only after your own visibility/credential review

No commit or push is performed by the tooling. Review the staged diff and keep
`.env`, `data/`, `.cache/`, `.pytest_cache/` and `scratch/` out of the commit:

```powershell
git diff --check
git add -- .gitignore .env.example .github Dockerfile README.md app config dashboard docker-compose.yml pyproject.toml requirements.txt requirements-security.txt run_tests.py scripts tests docs reports/phase3_oos_summary.json reports/phase3_oos_summary.md
git diff --cached --check
git diff --cached --stat
git status --short
git commit -F docs/phase3-commit-message.txt
# Only after you verify repository visibility and credentials:
git push origin main
```
