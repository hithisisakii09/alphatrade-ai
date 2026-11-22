# Phase 3 CNC swing research

**FAIL**

Offline PAPER only; raw CSVs and orb_v2.json unchanged. Current 25-stock survivor universe; price-only returns exclude dividends and do not certify point-in-time constituent/adjustment provenance. Current CNC costs are frozen across history, not a reconstruction of each historical brokerage plan.

## Rules and costs

- **trend_pullback:** close>SMA20>SMA50>SMA200; SMA200 rising versus 5 sessions ago; 3 declining closes; exit close>SMA5 at next open or prior-close 2.5 ATR14 trailing stop
- **donchian20:** close above prior 20-day HIGH (today excluded), above SMA200; prior-close 2.5 ATR14 trailing stop
- **momentum126_skip5:** rank close[t-5]/close[t-131]-1; positive momentum and above SMA200; top5; target equal 16% NAV weights, rebalance every10 common sessions including retained-share trims/adds
- **regime:** all new allocations require actual prior-day NIFTY50 close>SMA200; NIFTY absence blocks evaluation
- **portfolio:** 100000 cash; max5 holdings; max80% deployed; 0.5% current-equity entry stop-risk for ATR strategies; no leverage; whole shares; NANO is feasibility only
- **timing:** signals only prior daily close; fills at next session open; stops from prior close only, gap-before-touch priority; no stop on entry day (minimum overnight CNC hold); final date open liquidation predeclared
- **selection:** three predeclared archetypes, no tuning; select Train PF>=1, positive expectancy and >=20 closed exits (or >=12 invested rebalance periods); all fixed archetypes receive one descriptive holdout evaluation; only Train-qualified can PASS
- **benchmark:** same current 25 equities, theoretical fractional equal-weight buy-and-hold with 98.5% raw allocation and fee/cash buffer; same fees/slippage/final-open liquidation; price returns exclude dividends
- **cost_scope:** frozen current Angel delivery schedule applied throughout history, not historically reconstructed broker fees; 0.1% STT each side; minimum5/cap20 brokerage; sell DP20+GST; 2.5bps halfspread+2.5bps slippage each leg
- **bias:** current fixed universe is survivorship/selection biased; corporate-action adjustments and dividend total-return provenance are not certified by a clean jump screen

Explicit common-session policy: raw CSVs unchanged; globally excluded observed dates: 2021-11-22, 2021-11-23, 2021-11-24, 2021-11-25, 2021-11-26, 2021-11-29. Indicators and rebalance counts use retained common observations.

Source references: [stt_stamp_sebi](https://www.nseindia.com/static/invest/first-time-investor-sebi-turnover-fees-stt-other-levies), [exchange_ipft](https://nsearchives.nseindia.com/content/circulars/FA73061.pdf), [brokerage](https://www.angelone.in/support/charges-and-cashbacks/brokerage-charges), [dp](https://www.angelone.in/support/charges-and-cashbacks/dp-charges)

## Train / holdout results

| Archetype | Split | Trades | Rebalances | CAGR % | Return % | Win % | Gross bps / INR | CNC friction bps / INR | Net exp INR | Net PF | Sharpe | Max DD % | Gate |
|---|---|---:|---:|---:|---:|---:|---|---|---:|---:|---:|---:|---|
| buy_hold | train | 25 | 0 | 20.68 | 50.02 | 84.00 | 5211.86 / 2053.47 | 134.00 / 52.80 | 2000.68 | 21.592 | 1.597 | 10.87 | Benchmark |
| trend_pullback | train | 135 | 0 | -2.80 | -5.94 | 46.67 | 30.54 / 30.52 | 83.02 / 74.55 | -44.03 | 0.587 | -1.217 | 6.19 | Train only |
| donchian20 | train | 145 | 0 | -5.19 | -10.86 | 35.17 | 1.21 / 1.47 | 82.15 / 76.37 | -74.90 | 0.652 | -0.924 | 11.63 | Train only |
| momentum126_skip5 | train | 132 | 51 | 13.84 | 32.28 | 58.33 | 1659.14 / 318.86 | 459.71 / 74.35 | 244.52 | 2.107 | 0.949 | 12.42 | Train only |
| buy_hold | holdout | 25 | 0 | 0.88 | 1.75 | 60.00 | 300.84 / 118.53 | 122.94 / 48.44 | 70.09 | 1.143 | 0.133 | 15.31 | Benchmark |
| trend_pullback | holdout | 41 | 0 | -1.85 | -3.63 | 39.02 | -7.84 / -3.23 | 78.27 / 85.30 | -88.52 | 0.347 | -1.669 | 3.78 | FAIL |
| donchian20 | holdout | 88 | 0 | -7.64 | -14.60 | 30.68 | -88.54 / -91.78 | 83.26 / 74.12 | -165.90 | 0.278 | -1.900 | 16.07 | FAIL |
| momentum126_skip5 | holdout | 59 | 24 | -0.38 | -0.75 | 57.63 | 403.00 / 73.19 | 211.28 / 85.93 | -12.74 | 0.957 | -0.013 | 10.36 | FAIL |

Dates: {'train_start': '2021-11-30', 'train_end': '2024-11-22', 'train_sessions': 741, 'warmup_sessions': 205, 'holdout_start': '2024-11-25', 'holdout_end': '2026-11-20', 'holdout_sessions': 495}

Benchmark metrics are included as buy_hold rows above. CAGR uses calendar years; Sharpe is daily close NAV returns with zero risk-free rate, annualized sqrt(252). DD uses daily marked NAV; final liquidation costs are realized. Partial momentum trims are closed exits, not independent full-position trades.


NANO_5K feasibility: five-way equal weights leave roughly Rs 800 per slot at 80% deployment. Many current equities cannot fit a whole share; minimum brokerage and Rs 23.60 DP on each sell can dominate small positions. No NANO performance pass is inferred from the Rs 100,000 portfolio.

PASS requires sufficient holdout sample, net PF>=1.35, positive net expectancy exceeding twice realized round-trip CNC friction, DD<=15%, and outperforming benchmark return or improving BOTH benchmark Sharpe and DD. A previously inspected intraday date range overlaps this daily holdout; it is not a pristine unseen confirmation dataset.

At 2026-11-20, only 8/25 symbols fit one whole share plus entry costs in an Rs 800 slot: ITC, KOTAKBANK, TATAMOTORS, NTPC, POWERGRID, TATASTEEL, WIPRO, BEL. Minimum round-trip brokerage plus GST and sell DP is Rs 35.40 before STT, other statutory charges and spread/slippage.
