# Phase 3 mean-reversion and failed-breakout study

**PIVOT_TO_SWING**

Offline PAPER only. No production strategy edits or filled/forward-filled candles. The chronological holdout was exposed by earlier ORB research; these new rules were selected only on Train and evaluated once after freeze, but this is not a pristine unseen confirmation dataset.

Train: 2025-11-21 through 2026-04-23, 102 sessions (20 warmup, 82 measured). Holdout: 2026-04-24 through 2026-07-31, 68 sessions; zero date overlap.

## Predeclared rules

- **bars:** 1m; OHLCV timestamp denotes bar OPEN; knowledge timestamp is open + 1 minute
- **trap:** first close outside 15m ORB from inside, then strictly inside within 1-3 closed bars; 09:30-11:30 confirmation
- **vwap:** prior-bar |close-VWAP| / rolling30 volume-weighted std around session VWAP >=1.5 or >=2; reversal close/body; 09:45-14:00 confirmation
- **drive:** first15 close versus prior close >=1% absolute; first opposing close/body during 09:30-10:30
- **dedup:** first confirmation per setup/direction/symbol/session
- **stop:** beyond known setup extreme by one tick, at least 1.5 causal ATR14 from signal close
- **target:** fixed at confirmation: ORB midpoint for traps; session VWAP otherwise
- **passive:** signal-close tick-rounded limit, strictly subsequent trade-through; expires after 3 bars; no entry spread/slippage; normal fees and full exit friction
- **fills:** next-open market; pending orders reserve cash/exposure/slots; stop before target; no target exit on entry bar; 15:00 open forced liquidation
- **selection:** 30m raw and matched-control excess >0, >=100 events, >=30 per direction, positive excess on >=5/8 symbols; best threshold per family; top2 families by excess
- **fallback:** if fewer than 2 qualify, only qualified families are simulated; if none qualify, top2 families are exploratory cost benchmarks and cannot GO
- **capital:** profile cash/risk/deployment/position/sector/daily caps; no leverage on shorts; fixed initial-capital sizing; one accepted trade per symbol/day
- **scope:** standalone setup exits; ORB-specific fixed stops and cost-to-risk rejection are not applied, so cost drag can be measured
- **go:** train-qualified; positive holdout net expectancy, net PF>=1.25, gross>=2x actual friction in BOTH bps and INR, >=5 positive symbols and winners>losers, DD within profile daily-loss percentage

Controls are the other dates in the same split, matched by symbol, entry minute, horizon and direction. They exclude the event date and are unconditional on setup. Returns start at the next bar open; 15/30/60m end at the corresponding closed bar; 1500 means the 14:59 candle close, known at 15:00. Overlapping horizons/events are descriptive, not independent hypothesis tests. All returns are signed in the fade direction; continuation returns are their negatives. Holdout controls are retrospective diagnostics and never feed simulation or candidate selection.

## Forward returns versus matched controls (bps)

| Split | Setup | Side | N | +15 raw/control/excess | +30 raw/control/excess | +60 raw/control/excess | 15:00 raw/control/excess |
|---|---|---|---:|---|---|---|---|
| train | trap_fade | LONG | 198 | 4.65 / 0.03 / 4.62 | -1.20 / -0.49 / -0.71 | -5.60 / -0.61 / -4.99 | 0.89 / 4.78 / -3.89 |
| train | trap_fade | SHORT | 194 | -0.33 / -0.60 / 0.27 | -0.63 / -0.31 / -0.32 | -1.07 / -0.22 / -0.85 | -6.17 / -5.71 / -0.45 |
| train | trap_fade | Combined | 392 | 2.18 / -0.28 / 2.47 | -0.92 / -0.40 / -0.52 | -3.36 / -0.42 / -2.94 | -2.60 / -0.41 / -2.19 |
| train | vwap_1_5 | LONG | 558 | 0.09 / -0.59 / 0.68 | -0.87 / -0.50 / -0.38 | -3.55 / -1.43 / -2.12 | 2.75 / 4.85 / -2.10 |
| train | vwap_1_5 | SHORT | 528 | 0.93 / 0.65 / 0.28 | 1.10 / 0.58 / 0.52 | 0.41 / 1.21 / -0.81 | -8.84 / -5.11 / -3.73 |
| train | vwap_1_5 | Combined | 1086 | 0.50 / 0.01 / 0.48 | 0.09 / 0.03 / 0.06 | -1.63 / -0.15 / -1.48 | -2.88 / 0.01 / -2.89 |
| train | vwap_2_0 | LONG | 455 | -0.87 / -0.46 / -0.42 | -2.93 / -0.45 / -2.48 | -4.32 / -1.18 / -3.13 | 2.58 / 5.74 / -3.15 |
| train | vwap_2_0 | SHORT | 424 | -0.63 / 0.59 / -1.22 | -1.14 / 0.63 / -1.77 | -2.37 / 1.17 / -3.54 | -11.59 / -5.35 / -6.25 |
| train | vwap_2_0 | Combined | 879 | -0.76 / 0.05 / -0.81 | -2.06 / 0.07 / -2.14 | -3.38 / -0.05 / -3.33 | -4.26 / 0.39 / -4.64 |
| train | opening_drive | LONG | 87 | 9.43 / -0.84 / 10.27 | -4.08 / -1.23 / -2.85 | -9.82 / -0.80 / -9.01 | 11.60 / 0.80 / 10.80 |
| train | opening_drive | SHORT | 100 | 11.38 / -0.97 / 12.35 | 8.30 / 0.57 / 7.73 | 2.02 / -1.31 / 3.33 | 12.18 / -7.80 / 19.98 |
| train | opening_drive | Combined | 187 | 10.47 / -0.91 / 11.38 | 2.54 / -0.27 / 2.81 | -3.49 / -1.07 / -2.41 | 11.91 / -3.80 / 15.71 |
| holdout | trap_fade | LONG | 163 | -1.99 / 0.82 / -2.81 | -1.08 / 1.20 / -2.28 | -1.58 / 0.30 / -1.89 | -8.48 / -4.97 / -3.50 |
| holdout | trap_fade | SHORT | 144 | 0.85 / -0.14 / 0.99 | 0.88 / -0.57 / 1.45 | -3.51 / 0.05 / -3.56 | 13.04 / 6.14 / 6.91 |
| holdout | trap_fade | Combined | 307 | -0.66 / 0.37 / -1.03 | -0.16 / 0.37 / -0.53 | -2.49 / 0.19 / -2.67 | 1.62 / 0.24 / 1.38 |
| holdout | vwap_1_5 | LONG | 469 | 0.19 / 0.11 / 0.08 | -0.28 / 0.61 / -0.89 | -3.29 / -0.43 / -2.85 | -7.31 / -5.43 / -1.88 |
| holdout | vwap_1_5 | SHORT | 452 | -0.32 / -0.01 / -0.31 | -1.39 / -0.35 / -1.04 | -2.82 / 0.79 / -3.60 | 8.89 / 5.94 / 2.95 |
| holdout | vwap_1_5 | Combined | 921 | -0.06 / 0.05 / -0.11 | -0.82 / 0.14 / -0.97 | -3.06 / 0.17 / -3.22 | 0.64 / 0.15 / 0.49 |
| holdout | vwap_2_0 | LONG | 379 | 0.96 / -0.23 / 1.20 | 1.91 / -0.40 / 2.32 | -0.44 / -1.32 / 0.88 | -1.27 / -5.42 / 4.15 |
| holdout | vwap_2_0 | SHORT | 368 | 1.29 / 0.35 / 0.94 | -1.30 / 0.33 / -1.62 | -4.36 / 1.43 / -5.79 | 7.72 / 5.89 / 1.83 |
| holdout | vwap_2_0 | Combined | 747 | 1.13 / 0.06 / 1.07 | 0.33 / -0.04 / 0.38 | -2.37 / 0.03 / -2.41 | 3.16 / 0.15 / 3.01 |
| holdout | opening_drive | LONG | 51 | -8.06 / 0.41 / -8.47 | -7.34 / 2.90 / -10.24 | -9.82 / 4.59 / -14.41 | -21.37 / -4.53 / -16.84 |
| holdout | opening_drive | SHORT | 56 | -0.99 / -0.26 / -0.73 | -2.53 / -2.58 / 0.05 | -7.99 / -4.57 / -3.42 | -12.30 / 5.58 / -17.88 |
| holdout | opening_drive | Combined | 107 | -4.36 / 0.06 / -4.42 | -4.82 / 0.03 / -4.85 | -8.86 / -0.20 / -8.66 | -16.62 / 0.76 / -17.38 |

## Frozen selection

Selected setups: opening_drive, vwap_1_5.

Qualification by Train 30m diagnostic: trap_fade=False, vwap_1_5=False, vwap_2_0=False, opening_drive=False.

## Cost-realistic shared portfolios

| Profile | Setup | Entry | Split | Trades | Fill % | Win % | Gross bps / INR | Friction bps / INR | Net exp INR | Net PF | Max DD % | + / - / 0 | Gate |
|---|---|---|---|---:|---:|---:|---|---|---:|---:|---:|---|---|
| NANO_5K | opening_drive | MARKET | train | 67 | 94.37 | 37.31 | 3.08 / 0.54 | 20.65 / 7.13 | -6.58 | 0.339 | 9.270 | 1 / 7 / 0 | Train only |
| NANO_5K | opening_drive | PASSIVE | train | 67 | 97.10 | 40.30 | 2.97 / 0.48 | 15.65 / 5.40 | -4.92 | 0.449 | 7.348 | 2 / 6 / 0 | Train only |
| NANO_5K | vwap_1_5 | MARKET | train | 360 | 95.49 | 22.78 | 0.64 / 0.22 | 20.65 / 6.68 | -6.46 | 0.121 | 46.481 | 0 / 8 / 0 | Train only |
| NANO_5K | vwap_1_5 | PASSIVE | train | 358 | 93.96 | 28.49 | -0.65 / -0.22 | 15.65 / 5.28 | -5.50 | 0.179 | 39.390 | 0 / 8 / 0 | Train only |
| STANDARD_RESEARCH_100K | opening_drive | MARKET | train | 89 | 92.71 | 35.96 | -0.06 / -0.79 | 20.62 / 81.04 | -81.83 | 0.303 | 7.759 | 0 / 8 / 0 | Train only |
| STANDARD_RESEARCH_100K | opening_drive | PASSIVE | train | 92 | 96.84 | 35.87 | -1.75 / -6.92 | 15.63 / 61.34 | -68.26 | 0.362 | 6.946 | 0 / 8 / 0 | Train only |
| STANDARD_RESEARCH_100K | vwap_1_5 | MARKET | train | 489 | 96.64 | 23.31 | -0.45 / -2.18 | 20.63 / 77.76 | -79.94 | 0.147 | 39.090 | 0 / 8 / 0 | Train only |
| STANDARD_RESEARCH_100K | vwap_1_5 | PASSIVE | train | 467 | 92.11 | 26.98 | -1.71 / -6.83 | 15.63 / 60.65 | -67.49 | 0.202 | 31.571 | 0 / 8 / 0 | Train only |
| NANO_5K | opening_drive | MARKET | holdout | 46 | 100.00 | 26.09 | -6.63 / -1.91 | 20.62 / 6.73 | -8.64 | 0.139 | 8.483 | 1 / 7 / 0 | PIVOT_TO_SWING |
| NANO_5K | opening_drive | PASSIVE | holdout | 46 | 100.00 | 39.13 | -7.05 / -2.02 | 15.62 / 5.09 | -7.11 | 0.199 | 7.095 | 1 / 7 / 0 | PIVOT_TO_SWING |
| NANO_5K | vwap_1_5 | MARKET | holdout | 315 | 93.75 | 24.44 | 0.96 / 0.42 | 20.64 / 6.84 | -6.42 | 0.159 | 40.445 | 0 / 8 / 0 | PIVOT_TO_SWING |
| NANO_5K | vwap_1_5 | PASSIVE | holdout | 321 | 94.69 | 24.92 | -0.12 / 0.00 | 15.64 / 5.34 | -5.34 | 0.209 | 34.265 | 0 / 8 / 0 | PIVOT_TO_SWING |
| STANDARD_RESEARCH_100K | opening_drive | MARKET | holdout | 60 | 96.77 | 26.67 | -6.51 / -25.15 | 20.62 / 81.36 | -106.51 | 0.128 | 6.818 | 0 / 8 / 0 | PIVOT_TO_SWING |
| STANDARD_RESEARCH_100K | opening_drive | PASSIVE | holdout | 62 | 100.00 | 37.10 | -6.49 / -25.15 | 15.62 / 61.63 | -86.77 | 0.186 | 5.817 | 0 / 8 / 0 | PIVOT_TO_SWING |
| STANDARD_RESEARCH_100K | vwap_1_5 | MARKET | holdout | 406 | 94.20 | 24.38 | -0.29 / -1.17 | 20.62 / 80.09 | -81.25 | 0.152 | 32.989 | 0 / 8 / 0 | PIVOT_TO_SWING |
| STANDARD_RESEARCH_100K | vwap_1_5 | PASSIVE | holdout | 413 | 94.72 | 26.88 | -0.99 / -3.83 | 15.62 / 61.56 | -65.39 | 0.214 | 27.005 | 0 / 8 / 0 | PIVOT_TO_SWING |

Long and short trades use the existing NSECostEngine with the correct BUY/SELL statutory sides. Passive entry zeroes only entry spread/slippage, retains all fees, and uses normal market exit friction. Friction includes fees, spread, slippage and turnover rounding. It is the mean raw gross minus net for the same trades, not an assumed fixed rate. Fill % counts filled/submitted risk-approved orders; unfilled passive orders incur no fees. Passive and market samples can differ because of fill selection; their difference is not a pure transaction-cost experiment. No queue, borrow-availability or price-impact calibration is claimed. Shorts reserve full notional collateral (no leverage). Frozen current fee and instrument schedules apply throughout history, not point-in-time historical schedules.

Max DD uses minute liquidation equity including estimated exit costs. The profile daily-loss cap blocks new orders; the whole-period DD gate conservatively uses the same percentage. NANO eligibility uses the new setup stop and whole-share affordability, not ORB's unrelated fixed 5% stop. Accepted orders, even unfilled ones, consume that symbol's daily opportunity.

Pivot B: research a multi-day swing/positional horizon on genuinely new data. No frozen intraday candidate clears the edge/friction, profitability and breadth bar. Measure overnight gaps, holding costs and corporate actions explicitly; this is a research recommendation, not evidence that swing has an edge.
