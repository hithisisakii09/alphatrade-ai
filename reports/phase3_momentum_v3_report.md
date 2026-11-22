# Phase 3 Momentum v3

**FAIL**

Universe: 72 clean non-truncated equities + separately validated NIFTY50; 24 validation quarantines and 4 truncated-history exclusions. Current constituents create survivorship bias; no point-in-time membership is claimed.

NIFTY50 exception: User-authorized previously validated regime/benchmark source. New manifest NIFTY50 was also CLEAN (1242 rows, no errors); no manifest index failure existed.

| Variant | Capital | Split | Exits | Partial | CAGR % | Return % | Win % | Gross bps | Weighted friction bps | Net expectancy INR | Net PF | Sharpe | Max DD % | Gate |
|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| NIFTY50 | 500000 | train | 24 | 0 | 4.10 | 12.73 | 50.00 | 89.29 | 33.77 | 2651.34 | 1.523 | 0.599 | 10.42 | Benchmark |
| EW | 500000 | train | 513 | 0 | 16.60 | 58.01 | 31.97 | 985.88 | 91.31 | 565.43 | 4.590 | 1.730 | 9.72 | Benchmark |
| V1 | 100000 | train | 39 | 0 | 25.13 | 94.97 | 56.41 | 2644.06 | 81.51 | 2435.18 | 4.769 | 1.721 | 14.06 | Train only |
| V1 | 500000 | train | 37 | 0 | 27.65 | 106.93 | 59.46 | 2798.58 | 47.69 | 14450.41 | 5.654 | 1.849 | 13.66 | Train only |
| V2 | 100000 | train | 39 | 0 | 25.13 | 94.97 | 56.41 | 2644.06 | 81.51 | 2435.18 | 4.769 | 1.721 | 14.06 | Train only |
| V2 | 500000 | train | 37 | 0 | 27.65 | 106.93 | 59.46 | 2798.58 | 47.69 | 14450.41 | 5.654 | 1.849 | 13.66 | Train only |
| V3 | 100000 | train | 20 | 0 | 25.50 | 96.70 | 50.00 | 2831.34 | 61.40 | 4834.91 | 4.170 | 1.601 | 17.25 | Train only |
| V3 | 250000 | train | 20 | 0 | 24.86 | 93.76 | 50.00 | 2831.34 | 45.74 | 11720.26 | 3.997 | 1.539 | 18.81 | Train only |
| NIFTY50 | 500000 | holdout | 23 | 0 | -6.62 | -12.71 | 30.43 | -25.76 | 33.76 | -2762.15 | 0.301 | -1.144 | 13.45 | Benchmark |
| EW | 500000 | holdout | 973 | 0 | -6.27 | -12.06 | 24.25 | -10.79 | 96.54 | -61.99 | 0.497 | -1.068 | 13.66 | Benchmark |
| V1 | 100000 | holdout | 58 | 0 | -7.05 | -13.50 | 32.76 | -160.40 | 83.86 | -232.79 | 0.601 | -0.390 | 21.11 | FAIL |
| V1 | 500000 | holdout | 62 | 0 | -7.81 | -14.91 | 30.65 | -174.29 | 48.80 | -1202.47 | 0.591 | -0.406 | 20.57 | FAIL |
| V2 | 100000 | holdout | 32 | 0 | -7.04 | -13.49 | 31.25 | -377.22 | 82.38 | -421.64 | 0.336 | -0.577 | 15.72 | FAIL |
| V2 | 500000 | holdout | 34 | 0 | -7.42 | -14.18 | 26.47 | -402.08 | 47.81 | -2085.40 | 0.382 | -0.539 | 16.99 | FAIL |
| V3 | 100000 | holdout | 20 | 0 | -16.17 | -29.53 | 10.00 | -777.01 | 68.36 | -1476.55 | 0.067 | -1.190 | 30.92 | FAIL |
| V3 | 250000 | holdout | 20 | 0 | -14.41 | -26.57 | 15.00 | -706.41 | 48.18 | -3320.93 | 0.135 | -1.008 | 27.93 | FAIL |
