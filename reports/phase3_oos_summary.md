# Phase 3 OOS validation

Overall gate: **FAIL**

Each profile/symbol is an independent account. Parameters are frozen; expanding training windows supply only prior-session prices and same-minute volume history.

Drawdown is measured on realized closed-trade equity, continuously across OOS folds. The overall drawdown gate conservatively uses the profile daily-loss percentage; this does not prove an intraday mark-to-market limit.

| Profile | Symbol | OOS trades | Win % | Profit factor | Max DD % | Net expectancy INR | Gate |
|---|---|---:|---:|---:|---:|---:|---|
| NANO_5K | ITC | 31 | 48.39 | 1.1231 | 1.5511 | 0.81 | FAIL |
| NANO_5K | NTPC | 42 | 50.00 | 0.8935 | 2.8516 | -0.94 | FAIL |
| NANO_5K | POWERGRID | 23 | 43.48 | 1.8595 | 1.0700 | 4.35 | FAIL |
| NANO_5K | RELIANCE | 36 | 36.11 | 0.4768 | 3.0400 | -3.81 | FAIL |
| NANO_5K | SBIN | 45 | 42.22 | 0.5169 | 2.6974 | -2.61 | FAIL |
| NANO_5K | TATASTEEL | 28 | 35.71 | 0.8943 | 1.6413 | -0.97 | FAIL |
| NANO_5K | TCS | 0 | 0.00 | 0.0000 | 0.0000 | 0.00 | FAIL |
| NANO_5K | WIPRO | 41 | 36.59 | 0.3824 | 5.0216 | -5.76 | FAIL |
| STANDARD_RESEARCH_100K | ITC | 29 | 48.28 | 1.1221 | 1.4936 | 17.95 | FAIL |
| STANDARD_RESEARCH_100K | NTPC | 41 | 48.78 | 0.8504 | 3.7431 | -29.09 | FAIL |
| STANDARD_RESEARCH_100K | POWERGRID | 23 | 39.13 | 1.2232 | 1.4495 | 33.22 | FAIL |
| STANDARD_RESEARCH_100K | RELIANCE | 33 | 27.27 | 0.4304 | 4.2549 | -125.29 | FAIL |
| STANDARD_RESEARCH_100K | SBIN | 44 | 38.64 | 0.4296 | 4.9389 | -110.38 | FAIL |
| STANDARD_RESEARCH_100K | TATASTEEL | 28 | 32.14 | 0.6469 | 2.7238 | -95.66 | FAIL |
| STANDARD_RESEARCH_100K | TCS | 36 | 33.33 | 0.5049 | 5.2125 | -126.09 | FAIL |
| STANDARD_RESEARCH_100K | WIPRO | 40 | 37.50 | 0.4965 | 3.4621 | -78.62 | FAIL |

## Session completeness

Policy: **SKIP_INCOMPLETE_SESSIONS**. No OHLCV values were filled, interpolated, or changed.

| Symbol | Input sessions | Complete sessions | Excluded sessions | Retained dates |
|---|---:|---:|---:|---|
| ITC | 246 | 170 | 76 | 2025-11-21 to 2026-07-31 |
| NTPC | 246 | 170 | 76 | 2025-11-21 to 2026-07-31 |
| POWERGRID | 246 | 170 | 76 | 2025-11-21 to 2026-07-31 |
| RELIANCE | 246 | 170 | 76 | 2025-11-21 to 2026-07-31 |
| SBIN | 246 | 170 | 76 | 2025-11-21 to 2026-07-31 |
| TATASTEEL | 246 | 170 | 76 | 2025-11-21 to 2026-07-31 |
| TCS | 246 | 170 | 76 | 2025-11-21 to 2026-07-31 |
| WIPRO | 246 | 170 | 76 | 2025-11-21 to 2026-07-31 |

Exact excluded dates (76 per symbol) for ITC, NTPC, POWERGRID, RELIANCE, SBIN, TATASTEEL, TCS, WIPRO:

2026-08-03, 2026-08-04, 2026-08-05, 2026-08-06, 2026-08-07, 2026-08-10, 2026-08-11, 2026-08-12, 2026-08-13, 2026-08-14, 2026-08-17, 2026-08-18, 2026-08-19, 2026-08-20, 2026-08-21, 2026-08-24, 2026-08-25, 2026-08-26, 2026-08-27, 2026-08-28, 2026-08-31, 2026-09-01, 2026-09-02, 2026-09-03, 2026-09-04, 2026-09-07, 2026-09-08, 2026-09-09, 2026-09-10, 2026-09-11, 2026-09-15, 2026-09-16, 2026-09-17, 2026-09-18, 2026-09-21, 2026-09-22, 2026-09-23, 2026-09-24, 2026-09-25, 2026-09-28, 2026-09-29, 2026-09-30, 2026-10-01, 2026-10-05, 2026-10-06, 2026-10-07, 2026-10-08, 2026-10-09, 2026-10-12, 2026-10-13, 2026-10-14, 2026-10-15, 2026-10-16, 2026-10-19, 2026-10-21, 2026-10-22, 2026-10-23, 2026-10-26, 2026-10-27, 2026-10-28, 2026-10-29, 2026-10-30, 2026-11-02, 2026-11-03, 2026-11-04, 2026-11-05, 2026-11-06, 2026-11-09, 2026-11-11, 2026-11-12, 2026-11-13, 2026-11-16, 2026-11-17, 2026-11-18, 2026-11-19, 2026-11-20

Results are conditional on complete-session selection. Missing recent sessions are not evidence of current-regime performance. Exact missing IST minutes for every date are recorded in the JSON report.

PASS requires at least 100 disjoint OOS trades, positive expectancy after configured fees/spread/slippage, and drawdown within the stated limit for every profile/symbol. CSV hashes establish reproducibility, not independent proof of exchange provenance.
