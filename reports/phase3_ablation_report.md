# Phase 3 ORB ablation study

**FAIL: no variant clears the portfolio holdout bar**

Offline PAPER research; production orb_v2.json unchanged. No candles filled or synthesized.

Chronological holdout is previously exposed: its baseline performance was included in the earlier Phase 3 OOS run. New candidate selection uses training only, but this is not a pristine unseen confirmation sample.

Split: 102 training dates (first 20 warmup only), 68 holdout dates. Exact dates and input/config hashes are in JSON.

Shared portfolio per profile, fixed initial-capital sizing, chronological minute events, alphabetical simultaneous-signal priority, reserved pending cash/exposure/slots, next-minute-open fills, pessimistic stops and 15:00 liquidation. Train/holdout accounts start separately with profile capital. Max DD uses minute-by-minute liquidation equity including estimated exit costs; the gate conservatively uses the profile daily-loss percentage as the whole-period DD limit.

Mechanism notes: baseline already requires close > VWAP; vwap_cap adds the existing 2.5-sigma exhaustion cap. two_day_high uses the existing previous-session-high predicate, not a new two-session maximum. macro is the existing same-symbol intraday 60m helper (permissive before three complete hourly bars; SMA fallback, not a warmed-up EMA50). No NIFTY macro series exists locally. Regime HMM uses only current-session prefixes, min_bars=30/max_iter=20 as in the backtester. Trail presets change only activation/drop at 1R/0.5R and 2R/1R using initial_stop_pct, without a profit target.

Raw gross is the same executed trades/quantities at raw open/exit-trigger prices; it is an accounting attribution, not a zero-cost counterfactual strategy rerun. Fill prices affect stops and selection. Cost schedule is the frozen configured schedule applied throughout history, not date-specific historical statutory schedules.

## Train and chronological holdout comparison

| Profile | Variant | Split | Trades | Win % | Net PF | Gross exp INR | Net exp INR | Max DD % | Symbols + / - / flat | Gate |
|---|---|---|---:|---:|---:|---:|---:|---:|---|---|
| NANO_5K | baseline | train | 75 | 40.00 | 1.082 | 3.98 | 0.56 | 3.416 | 3 / 4 / 1 | selection only |
| NANO_5K | baseline | holdout | 41 | 36.59 | 0.355 | -2.98 | -6.46 | 6.476 | 0 / 6 / 2 | FAIL |
| NANO_5K | combined_top_filters | train | 73 | 46.58 | 1.275 | 5.15 | 1.76 | 2.880 | 4 / 3 / 1 | selection only |
| NANO_5K | combined_top_filters | holdout | 41 | 36.59 | 0.326 | -3.28 | -6.76 | 6.669 | 0 / 6 / 2 | FAIL |
| NANO_5K | macro | train | 75 | 40.00 | 1.082 | 3.98 | 0.56 | 3.416 | 3 / 4 / 1 | selection only |
| NANO_5K | macro | holdout | 41 | 36.59 | 0.355 | -3.01 | -6.48 | 6.497 | 0 / 6 / 2 | FAIL |
| NANO_5K | regime | train | 74 | 44.59 | 1.192 | 4.74 | 1.33 | 3.480 | 4 / 3 / 1 | selection only |
| NANO_5K | regime | holdout | 41 | 36.59 | 0.352 | -3.05 | -6.52 | 6.510 | 0 / 6 / 2 | FAIL |
| NANO_5K | trail_1R_halfR | train | 74 | 40.54 | 1.099 | 4.09 | 0.68 | 3.416 | 3 / 4 / 1 | selection only |
| NANO_5K | trail_1R_halfR | holdout | 41 | 36.59 | 0.355 | -2.98 | -6.46 | 6.476 | 0 / 6 / 2 | FAIL |
| NANO_5K | trail_2R_1R | train | 74 | 40.54 | 1.099 | 4.09 | 0.68 | 3.416 | 3 / 4 / 1 | selection only |
| NANO_5K | trail_2R_1R | holdout | 41 | 36.59 | 0.355 | -2.98 | -6.46 | 6.476 | 0 / 6 / 2 | FAIL |
| NANO_5K | two_day_high | train | 60 | 45.00 | 0.943 | 3.10 | -0.40 | 3.901 | 3 / 4 / 1 | selection only |
| NANO_5K | two_day_high | holdout | 31 | 29.03 | 0.216 | -5.39 | -8.87 | 5.752 | 0 / 6 / 2 | FAIL |
| NANO_5K | vwap_cap | train | 75 | 41.33 | 1.139 | 4.28 | 0.88 | 2.940 | 3 / 4 / 1 | selection only |
| NANO_5K | vwap_cap | holdout | 41 | 36.59 | 0.347 | -3.05 | -6.53 | 6.487 | 0 / 6 / 2 | FAIL |

NANO_5K: train-selected primary = **combined_top_filters**. Tighter cutoff N/A: Train has fewer than 10 afternoon trades or non-negative afternoon expectancy.


| Profile | Variant | Split | Trades | Win % | Net PF | Gross exp INR | Net exp INR | Max DD % | Symbols + / - / flat | Gate |
|---|---|---|---:|---:|---:|---:|---:|---:|---|---|
| STANDARD_RESEARCH_100K | baseline | train | 133 | 42.11 | 0.871 | 57.45 | -24.14 | 9.459 | 3 / 5 / 0 | selection only |
| STANDARD_RESEARCH_100K | baseline | holdout | 71 | 39.44 | 0.543 | -12.04 | -93.20 | 7.762 | 0 / 7 / 1 | FAIL |
| STANDARD_RESEARCH_100K | macro | train | 133 | 42.11 | 0.871 | 57.45 | -24.14 | 9.459 | 3 / 5 / 0 | selection only |
| STANDARD_RESEARCH_100K | macro | holdout | 71 | 39.44 | 0.543 | -12.04 | -93.20 | 7.762 | 0 / 7 / 1 | FAIL |
| STANDARD_RESEARCH_100K | regime | train | 129 | 42.64 | 0.883 | 59.47 | -22.11 | 9.390 | 3 / 5 / 0 | selection only |
| STANDARD_RESEARCH_100K | regime | holdout | 71 | 39.44 | 0.534 | -13.31 | -94.46 | 7.701 | 0 / 7 / 1 | FAIL |
| STANDARD_RESEARCH_100K | trail_1R_halfR | train | 141 | 41.84 | 0.703 | 27.94 | -53.63 | 10.545 | 3 / 5 / 0 | selection only |
| STANDARD_RESEARCH_100K | trail_1R_halfR | holdout | 72 | 40.28 | 0.563 | -6.75 | -87.91 | 7.387 | 1 / 6 / 1 | FAIL |
| STANDARD_RESEARCH_100K | trail_2R_1R | train | 132 | 41.67 | 0.853 | 53.94 | -27.64 | 9.498 | 3 / 5 / 0 | selection only |
| STANDARD_RESEARCH_100K | trail_2R_1R | holdout | 69 | 39.13 | 0.553 | -11.00 | -92.15 | 7.506 | 1 / 6 / 1 | FAIL |
| STANDARD_RESEARCH_100K | two_day_high | train | 87 | 43.68 | 0.842 | 52.80 | -28.88 | 6.117 | 5 / 3 / 0 | selection only |
| STANDARD_RESEARCH_100K | two_day_high | holdout | 53 | 32.08 | 0.388 | -58.32 | -139.34 | 8.040 | 1 / 6 / 1 | FAIL |
| STANDARD_RESEARCH_100K | vwap_cap | train | 129 | 42.64 | 0.861 | 55.60 | -25.96 | 9.037 | 3 / 5 / 0 | selection only |
| STANDARD_RESEARCH_100K | vwap_cap | holdout | 69 | 40.58 | 0.572 | -3.75 | -84.92 | 7.070 | 0 / 7 / 1 | FAIL |

STANDARD_RESEARCH_100K: train-selected primary = **regime**. Combined filters N/A: fewer than two single filters improve both Train PF and expectancy with >=30 trades and >=50% baseline count. Tighter cutoff N/A: Train has fewer than 10 afternoon trades or non-negative afternoon expectancy.

## Baseline loss attribution (train and holdout reported separately)

| Profile | Split | Raw gross INR | Spread | Slippage | Brokerage | Statutory | Rounding | Net INR |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| NANO_5K | train | 298.20 | 62.21 | 62.21 | 74.64 | 57.00 | 0.06 | 42.08 |
| NANO_5K | holdout | -122.25 | 34.56 | 34.56 | 41.53 | 31.76 | 0.07 | -264.73 |
| STANDARD_RESEARCH_100K | train | 7640.23 | 2629.88 | 2629.88 | 3155.81 | 2434.90 | -0.06 | -3210.18 |
| STANDARD_RESEARCH_100K | holdout | -854.52 | 1396.94 | 1396.94 | 1676.30 | 1292.89 | -0.05 | -6617.54 |

## Independent-symbol baseline diagnosis

Each row uses its own profile-capital account, matching the earlier Phase 3 account convention. These are diagnostics, not a shared portfolio. They use the current chronological split and expanding prior-session RVOL, so they are not exact reproductions of the earlier fold resets.

| Profile | Symbol | Trades | Raw gross INR | Spread | Slippage | Brokerage | Statutory | Net INR |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| NANO_5K | ITC | 26 | 118.76 | 24.05 | 24.05 | 28.92 | 22.17 | 19.46 |
| NANO_5K | NTPC | 39 | 127.00 | 35.53 | 35.53 | 42.61 | 32.53 | -19.15 |
| NANO_5K | POWERGRID | 20 | 182.00 | 18.02 | 18.02 | 21.67 | 16.37 | 107.81 |
| NANO_5K | RELIANCE | 33 | -23.50 | 22.77 | 22.77 | 27.30 | 20.66 | -117.03 |
| NANO_5K | SBIN | 47 | -69.00 | 29.16 | 29.16 | 34.97 | 26.56 | -188.76 |
| NANO_5K | TATASTEEL | 29 | 28.69 | 27.43 | 27.43 | 32.93 | 25.29 | -84.47 |
| NANO_5K | TCS | 0 | 0.00 | 0.00 | 0.00 | 0.00 | 0.00 | 0.00 |
| NANO_5K | WIPRO | 40 | -90.68 | 37.77 | 37.77 | 45.30 | 34.78 | -246.24 |
| STANDARD_RESEARCH_100K | ITC | 24 | 2498.11 | 476.91 | 476.91 | 572.30 | 441.66 | 530.29 |
| STANDARD_RESEARCH_100K | NTPC | 38 | 2823.45 | 754.71 | 754.71 | 905.61 | 698.75 | -290.26 |
| STANDARD_RESEARCH_100K | POWERGRID | 20 | 2930.95 | 397.11 | 397.11 | 476.53 | 367.76 | 1292.46 |
| STANDARD_RESEARCH_100K | RELIANCE | 32 | -1460.95 | 628.91 | 628.91 | 754.69 | 581.95 | -4055.39 |
| STANDARD_RESEARCH_100K | SBIN | 45 | -3097.35 | 886.41 | 886.41 | 1063.67 | 820.12 | -6753.94 |
| STANDARD_RESEARCH_100K | TATASTEEL | 29 | -1575.25 | 573.45 | 573.45 | 688.17 | 530.66 | -3940.98 |
| STANDARD_RESEARCH_100K | TCS | 36 | -1322.13 | 699.89 | 699.89 | 839.87 | 647.77 | -4209.55 |
| STANDARD_RESEARCH_100K | WIPRO | 39 | -222.86 | 773.91 | 773.91 | 928.70 | 716.28 | -3415.67 |

## Baseline exit_reason

| Profile | Split | Bucket | Trades | Win % | Net exp INR | Net INR |
|---|---|---|---:|---:|---:|---:|
| NANO_5K | train | EOD_FORCED_LIQUIDATION_1500 | 74 | 39.19 | 0.15 | 11.31 |
| NANO_5K | train | TRAILING_STOP_EXIT | 1 | 100.00 | 30.77 | 30.77 |
| NANO_5K | holdout | EOD_FORCED_LIQUIDATION_1500 | 41 | 36.59 | -6.46 | -264.73 |
| STANDARD_RESEARCH_100K | train | EOD_FORCED_LIQUIDATION_1500 | 95 | 53.68 | 89.44 | 8497.09 |
| STANDARD_RESEARCH_100K | train | INITIAL_STOP_LOSS | 33 | 0.00 | -530.72 | -17513.70 |
| STANDARD_RESEARCH_100K | train | TRAILING_STOP_EXIT | 5 | 100.00 | 1161.29 | 5806.43 |
| STANDARD_RESEARCH_100K | holdout | EOD_FORCED_LIQUIDATION_1500 | 52 | 50.00 | 2.40 | 124.90 |
| STANDARD_RESEARCH_100K | holdout | INITIAL_STOP_LOSS | 17 | 0.00 | -511.74 | -8699.51 |
| STANDARD_RESEARCH_100K | holdout | TRAILING_STOP_EXIT | 2 | 100.00 | 978.54 | 1957.07 |

## Baseline entry_bucket

| Profile | Split | Bucket | Trades | Win % | Net exp INR | Net INR |
|---|---|---|---:|---:|---:|---:|
| NANO_5K | train | 09:30-10:30 | 55 | 41.82 | 1.15 | 63.19 |
| NANO_5K | train | 10:30-12:00 | 11 | 45.45 | -0.60 | -6.58 |
| NANO_5K | train | 12:00-14:30 | 9 | 22.22 | -1.61 | -14.53 |
| NANO_5K | holdout | 09:30-10:30 | 27 | 33.33 | -9.52 | -256.96 |
| NANO_5K | holdout | 10:30-12:00 | 7 | 42.86 | 0.18 | 1.29 |
| NANO_5K | holdout | 12:00-14:30 | 7 | 42.86 | -1.29 | -9.06 |
| STANDARD_RESEARCH_100K | train | 09:30-10:30 | 86 | 39.53 | -29.75 | -2558.67 |
| STANDARD_RESEARCH_100K | train | 10:30-12:00 | 26 | 46.15 | -38.12 | -991.13 |
| STANDARD_RESEARCH_100K | train | 12:00-14:30 | 21 | 47.62 | 16.17 | 339.62 |
| STANDARD_RESEARCH_100K | holdout | 09:30-10:30 | 43 | 37.21 | -124.46 | -5351.96 |
| STANDARD_RESEARCH_100K | holdout | 10:30-12:00 | 14 | 42.86 | -46.65 | -653.15 |
| STANDARD_RESEARCH_100K | holdout | 12:00-14:30 | 14 | 42.86 | -43.74 | -612.43 |

## Baseline weekday

| Profile | Split | Bucket | Trades | Win % | Net exp INR | Net INR |
|---|---|---|---:|---:|---:|---:|
| NANO_5K | train | Friday | 16 | 12.50 | -9.37 | -149.90 |
| NANO_5K | train | Monday | 16 | 50.00 | 6.33 | 101.26 |
| NANO_5K | train | Thursday | 13 | 7.69 | -5.69 | -73.96 |
| NANO_5K | train | Tuesday | 14 | 71.43 | 8.35 | 116.96 |
| NANO_5K | train | Wednesday | 16 | 56.25 | 2.98 | 47.72 |
| NANO_5K | holdout | Friday | 7 | 42.86 | -6.63 | -46.38 |
| NANO_5K | holdout | Monday | 8 | 25.00 | -4.20 | -33.62 |
| NANO_5K | holdout | Thursday | 9 | 22.22 | -10.61 | -95.51 |
| NANO_5K | holdout | Tuesday | 8 | 50.00 | -7.53 | -60.25 |
| NANO_5K | holdout | Wednesday | 9 | 44.44 | -3.22 | -28.97 |
| STANDARD_RESEARCH_100K | train | Friday | 26 | 26.92 | -92.22 | -2397.71 |
| STANDARD_RESEARCH_100K | train | Monday | 37 | 43.24 | -62.90 | -2327.14 |
| STANDARD_RESEARCH_100K | train | Thursday | 24 | 16.67 | -153.97 | -3695.23 |
| STANDARD_RESEARCH_100K | train | Tuesday | 20 | 75.00 | 170.98 | 3419.56 |
| STANDARD_RESEARCH_100K | train | Wednesday | 26 | 53.85 | 68.86 | 1790.34 |
| STANDARD_RESEARCH_100K | holdout | Friday | 11 | 54.55 | -66.21 | -728.26 |
| STANDARD_RESEARCH_100K | holdout | Monday | 16 | 31.25 | -31.24 | -499.85 |
| STANDARD_RESEARCH_100K | holdout | Thursday | 13 | 23.08 | -232.25 | -3019.24 |
| STANDARD_RESEARCH_100K | holdout | Tuesday | 17 | 47.06 | -82.62 | -1404.58 |
| STANDARD_RESEARCH_100K | holdout | Wednesday | 14 | 42.86 | -68.97 | -965.61 |

## NANO sizing and rejection audit

At Rs 5,000, risk budget is Rs 100 and fixed stop distance is 5%. Thus the one-share risk ceiling is roughly Rs 2,000, stricter than the Rs 4,000 deployment ceiling. ATR and existing reservations can tighten it further. Candidate-level counters and isolated RiskEngine decisions are in JSON.

| Symbol | Min close | Max close | Closes above Rs 2,000 | Total bars |
|---|---:|---:|---:|---:|
| ITC | 275.15 | 408.85 | 0 | 63750 |
| NTPC | 315.55 | 414.3 | 0 | 63750 |
| POWERGRID | 250.6 | 324.7 | 0 | 63750 |
| RELIANCE | 1253.6 | 1609.7 | 0 | 63750 |
| SBIN | 935 | 1233.5 | 0 | 63750 |
| TATASTEEL | 160.17 | 224.2 | 0 | 63750 |
| TCS | 1978.6 | 3327.7 | 63658 | 63750 |
| WIPRO | 169.31 | 273.1 | 0 | 63750 |

LONG_ONLY 15m ORB lacks demonstrated net edge on this eight-stock universe in this sample. Next research pivot: measure raw breakout follow-through versus failed-breakout/mean-reversion behavior with matched time-of-day controls before tuning exits. Validate any pivot on genuinely new, complete data; this exposed holdout cannot establish a fresh discovery.

Holdout PASS requires >=100 portfolio trades, net PF >=1.25, positive net expectancy and DD within profile limit. Family results are descriptive multiple comparisons; no parameter promotion or live authorization follows from this study. Missing August-November sessions remain excluded, limiting regime coverage.
