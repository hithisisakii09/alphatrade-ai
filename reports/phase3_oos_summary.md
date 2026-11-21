# Phase 3 OOS validation

Overall gate: **PENDING_DATA**

Each profile/symbol is an independent account. Parameters are frozen; expanding training windows supply only prior-session prices and same-minute volume history.

Drawdown is measured on realized closed-trade equity, continuously across OOS folds. The overall drawdown gate conservatively uses the profile daily-loss percentage; this does not prove an intraday mark-to-market limit.

| Profile | Symbol | OOS trades | Win % | Profit factor | Max DD % | Net expectancy INR | Gate |
|---|---|---:|---:|---:|---:|---:|---|

PENDING_DATA: no historical CSV files present; no 100-trade evidence exists.

PASS requires at least 100 disjoint OOS trades, positive expectancy after configured fees/spread/slippage, and drawdown within the stated limit for every profile/symbol. CSV hashes establish reproducibility, not independent proof of exchange provenance.
