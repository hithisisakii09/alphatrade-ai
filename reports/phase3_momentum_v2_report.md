# Phase 3 Momentum v2

**FAIL**

Offline PAPER; raw history and intraday configuration unchanged. The daily holdout was already inspected in Pivot B; candidates/scaling selection here used Train only, with one new evaluation per frozen variant/capital. This is not pristine unseen confirmation.

## Fixed rules

- **M0:** Exact Pivot B control: 10-session rebalances, partial equal-weight trims/adds. User explicitly chose reproduction over the monthly label.
- **M1_M3:** 21-session rank-buffer rebalance; no partial sells or top-ups. Retain rank<=10; daily prior-close SMA200 or NIFTY200 breaks cause full next-open exits. New slots buy eligible top5 only on rebalance dates.
- **M2:** Same no-trim/full-exit rule, rank-buffer rebalances every42 common observed sessions.
- **ranking:** All25 ranked by close[t-5]/close[t-131]-1; buy candidates require positive momentum and close>SMA200. Existing positions exit rank>10 only at rebalance; negative momentum alone is not an exit.
- **allocation:** Maximum5 holdings, new-position weight deployment/5; cap limits new buys, never forces appreciation-driven trims. Unused cash remains idle until a rebalance. M3 has95% versus80% for M0-M2.
- **clock:** Prior-close signals, next-session-open whole-share fills; global cadence anchor index205; separate fresh Train/Holdout accounts; predeclared final-date-open liquidation.
- **train_selection:** Qualified: PF>=1.35, positive net expectancy>2x actual round-trip friction INR, DD<=15%. Highest Train Sharpe wins; ties lower DD then variant name. No holdout-based selection.
- **gate:** Train-qualified; Holdout net expectancy>0 and>2x friction INR; PF>=1.35; DD<=15%; higher Sharpe AND lower DD than same-capital equal-weight B&H. No inherited24-rebalance threshold on42-session variants.
- **costs:** Reuse frozen current Angel CNC costs: STT0.1% each leg, min5/cap20 brokerage, GST, sell DP23.60, halfspread/slippage2.5bps each per leg; not historical fee-plan reconstruction.
- **reporting:** Every realized sell is classified full or partial at the time of sale. Bps are mean per-realized-exit ratios; also report notional-weighted bps because tiny trims distort equal-exit means. INR decomposition totals reconcile through a rounding residual.
- **limitations:** Current survivor universe, unknown provider corporate-action adjustment provenance, no dividends; theoretical fractional B&H98.5% raw allocation with fee/cash buffer. This holdout was exposed by prior studies; results are not pristine unseen confirmation.

Train-selected scaling variant: **M1**. Dates: {'holdout_end': '2026-11-20', 'holdout_sessions': 495, 'holdout_start': '2024-11-25', 'train_end': '2024-11-22', 'train_sessions': 741, 'train_start': '2021-11-30', 'warmup_sessions': 205}.

Six excluded initial TATAMOTORS dates: 2021-11-22, 2021-11-23, 2021-11-24, 2021-11-25, 2021-11-26, 2021-11-29.

## Train versus holdout (STANDARD_RESEARCH_100K)

| Variant | Split | Full exits | Partial trims | CAGR % | Return % | Win % | Gross bps / INR | Friction bps / INR | Net exp INR | Net PF | Sharpe | Max DD % | Gate |
|---|---|---:|---:|---:|---:|---:|---|---|---:|---:|---:|---:|---|
| B&H | train | 25 | 0 | 20.68 | 50.02 | 84.00 | 5211.86 / 2053.47 | 134.00 / 52.80 | 2000.68 | 21.592 | 1.597 | 10.87 | Benchmark |
| M0 | train | 60 | 72 | 13.84 | 32.28 | 58.33 | 1659.14 / 318.86 | 459.71 / 74.35 | 244.52 | 2.107 | 0.949 | 12.42 | Train only |
| M1 | train | 33 | 0 | 14.80 | 34.69 | 45.45 | 861.03 / 1157.35 | 74.62 / 106.10 | 1051.26 | 3.094 | 0.996 | 13.80 | Train only |
| M2 | train | 25 | 0 | 13.54 | 31.52 | 40.00 | 1008.15 / 1368.56 | 74.82 / 107.74 | 1260.82 | 3.142 | 0.970 | 11.76 | Train only |
| M3 | train | 33 | 0 | 17.51 | 41.63 | 45.45 | 861.03 / 1387.45 | 70.23 / 125.86 | 1261.59 | 3.047 | 1.006 | 16.81 | Train only |
| B&H | holdout | 25 | 0 | 0.88 | 1.75 | 60.00 | 300.84 / 118.53 | 122.94 / 48.44 | 70.09 | 1.143 | 0.133 | 15.31 | Benchmark |
| M0 | holdout | 40 | 19 | -0.38 | -0.75 | 57.63 | 403.00 / 73.19 | 211.28 / 85.93 | -12.74 | 0.957 | -0.013 | 10.36 | FAIL |
| M1 | holdout | 30 | 0 | -1.80 | -3.55 | 33.33 | -0.60 / -11.33 | 71.72 / 107.01 | -118.33 | 0.622 | -0.290 | 7.09 | FAIL |
| M2 | holdout | 18 | 0 | -1.44 | -2.84 | 33.33 | -30.71 / -50.18 | 71.47 / 107.66 | -157.84 | 0.468 | -0.238 | 8.22 | FAIL |
| M3 | holdout | 28 | 0 | -0.81 | -1.60 | 35.71 | 30.29 / 65.10 | 69.49 / 122.13 | -57.02 | 0.814 | -0.088 | 7.33 | FAIL |

## Total friction decomposition (INR)

| Variant | Split | DP | Brokerage | Statutory incl GST | Spread | Slippage | Rounding | Total | Mean exit bps | Notional-weighted bps |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| B&H | train | 590.00 | 282.67 | 323.07 | 62.10 | 62.10 | -0.02 | 1319.92 | 134.00 | 134.00 |
| M0 | train | 3115.20 | 2645.09 | 2943.22 | 555.17 | 555.17 | 0.04 | 9813.89 | 459.71 | 90.10 |
| M1 | train | 778.80 | 960.98 | 1267.93 | 246.73 | 246.73 | -0.03 | 3501.14 | 74.62 | 73.81 |
| M2 | train | 590.00 | 742.42 | 979.72 | 190.72 | 190.72 | 0.00 | 2693.58 | 74.82 | 73.93 |
| M3 | train | 778.80 | 1169.09 | 1585.89 | 309.82 | 309.82 | 0.01 | 4153.43 | 70.23 | 69.60 |
| B&H | holdout | 590.00 | 253.48 | 267.52 | 50.10 | 50.10 | -0.21 | 1210.99 | 122.94 | 122.94 |
| M0 | holdout | 1392.40 | 1378.88 | 1662.61 | 317.92 | 317.92 | -0.05 | 5069.68 | 211.28 | 80.01 |
| M1 | holdout | 708.00 | 896.05 | 1158.13 | 224.02 | 224.02 | -0.04 | 3210.18 | 71.72 | 71.63 |
| M2 | holdout | 424.80 | 541.79 | 700.33 | 135.43 | 135.43 | 0.04 | 1937.82 | 71.47 | 71.42 |
| M3 | holdout | 660.80 | 987.88 | 1276.89 | 247.01 | 247.01 | -0.05 | 3419.54 | 69.49 | 69.35 |

## Capital scaling: frozen best Train-qualified variant

| Capital INR | Split | Full / partial | CAGR % | Return % | Mean friction bps / INR | Weighted friction bps | DP / brokerage INR total | Net exp INR | Net PF | Sharpe | DD % | Gate |
|---|---|---|---:|---:|---|---:|---|---:|---:|---:|---:|---|
| 100000 | train | 33 / 0 | 14.80 | 34.69 | 74.62 / 106.10 | 73.81 | 778.80 / 960.98 | 1051.26 | 3.094 | 0.996 | 13.80 | Train only |
| 250000 | train | 33 / 0 | 15.39 | 36.18 | 52.82 / 196.63 | 52.27 | 778.80 / 1320.00 | 2740.71 | 3.136 | 1.024 | 14.02 | Train only |
| 500000 | train | 33 / 0 | 15.60 | 36.71 | 43.04 / 326.08 | 42.71 | 778.80 / 1320.00 | 5562.81 | 3.186 | 1.036 | 13.81 | Train only |
| 100000 | holdout | 30 / 0 | -1.80 | -3.55 | 71.72 / 107.01 | 71.63 | 708.00 / 896.05 | -118.33 | 0.622 | -0.290 | 7.09 | FAIL |
| 250000 | holdout | 28 / 0 | -0.25 | -0.50 | 50.73 / 195.30 | 50.68 | 660.80 / 1120.00 | -44.35 | 0.927 | -0.014 | 6.30 | FAIL |
| 500000 | holdout | 28 / 0 | -0.14 | -0.29 | 41.31 / 324.83 | 41.31 | 660.80 / 1120.00 | -50.92 | 0.958 | 0.005 | 6.30 | FAIL |

No frozen variant/capital clears the strict holdout gate. A predeclared NIFTY100/200 universe study is the next test for cross-sectional dispersion, using point-in-time membership, verified corporate actions/dividends and genuinely new data. This study does not establish that expansion will create an edge.

CNC sources: [stt_stamp_sebi](https://www.nseindia.com/static/invest/first-time-investor-sebi-turnover-fees-stt-other-levies), [exchange_ipft](https://nsearchives.nseindia.com/content/circulars/FA73061.pdf), [brokerage](https://www.angelone.in/support/charges-and-cashbacks/brokerage-charges), [dp](https://www.angelone.in/support/charges-and-cashbacks/dp-charges).

Partial trims can inflate equal-exit mean friction bps and alter win/PF/expectancy counting; full/partial counts, absolute costs and weighted bps are supplied to avoid mistaking a denominator change for economic improvement. Daily NAV Sharpe uses zero risk-free rate; DD is daily marked NAV, including realized final-open liquidation. Cashflow and friction bridges reconcile; no dividends are credited.
