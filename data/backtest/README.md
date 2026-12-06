# Backtest source data (simulated)

`make_sample_backtest.py` writes `strategies.csv`, `trades.csv` and `results.csv` into this
folder from `data/sp500_stocks.csv` (Kaggle S&P 500 daily OHLCV, 2010–2024). These files are
the **source system** for `dw.FactTrades`: the ETL loads them into staging and the warehouse
computes positions and performance from them. They are not committed — regenerate them.

```
python etl/make_sample_backtest.py --max-trades 0 --all-tickers   # the full run (what setup.sh uses)
python etl/make_sample_backtest.py                                # quick check: 8 trades per strategy
```

Prices are read through `etl/load_staging.py`, so the backtest and the ETL see exactly the same
bars and skip the same blank calendar rows. `^GSPC` (the benchmark) is excluded from trading.

## Capital and position sizing (task N4)

Each strategy starts with **$100,000** (`initial_capital` in `strategies.csv`, which becomes
`DimStrategy.InitialCapital`).

- Each entry buys `floor(5% of capital / entry price)` shares. If one share costs more than 5%
  of capital, the trade is skipped.
- At most **20 open positions** per strategy at a time; further entry signals are skipped until
  one closes.
- Exposure **at cost** therefore cannot exceed 20 × 5% = **100% of capital**. Measured peak on the
  full run: **99.8%** for all three strategies.
- Exposure **at market** can exceed 100% — positions bought at 5% of capital in 2010 are worth far
  more by 2024. That is market appreciation, not leverage. The generator prints both figures.

## Trading rules

- Entry and exit happen at that day's real **Close**; `entry_price`/`exit_price` equal it
  (validation check 3 verifies this against `FactMarketData`).
- `side` is `BUY`; `quantity > 0`; at most one open trade per strategy per symbol.
- Every trade is force-closed on the symbol's last bar, so there are no open trades in `trades.csv`.
- Symbols with fewer than 50 bars (the longest lookback) are skipped — only `AMTM` in the full run.
- Fixed parameters, deterministic output: same input file, same CSVs.
- No profit/loss or positions in the CSVs; the database computes both.

## Strategies

| Strategy | Logic | Parameters |
|---|---|---|
| SMA Crossover 20/50 | Long when the 20-day SMA crosses above the 50-day SMA; exit when it crosses back below | fast=20, slow=50, position 5% of capital, max 20 open |
| RSI 14 Mean Reversion | Long when RSI(14) < 30 and crosses back above; exit at RSI > 70 | rsi=14, oversold=30, overbought=70, position 5%, max 20 open |
| 20-Day Breakout | Long when the close breaks above the highest close of the previous 20 days; exit 10 days later | channel=20, hold=10, position 5%, max 20 open |

## results.csv formulas

These match `dw.v_strategy_performance` exactly, which is what makes the reconciliation check
(`etl/validate.py` check 7) pass: trade count exact, money within 0.01, ratios within 0.0001.

Capital base: **$100,000** per strategy.

- **total_pnl** = Σ quantity × (exit_price − entry_price).
- **total_return** = total_pnl / capital.
- **max_drawdown** = min(equity / running_max(equity) − 1), where equity = capital + cumulative
  realised P&L by exit date. Negative value.
- **sharpe** = mean(r) / sample_std(r) × √252, where r = daily realised P&L / capital, spread over
  **every trading day from the first entry to the last exit** (zero on days with no exit),
  risk-free rate 0. Sample standard deviation (ddof=1), matching `STDDEV_SAMP`.
- **win_rate** = fraction of trades with positive P&L.

## Measured result of the full run (2010-01-04 → 2024-11-27)

| Strategy | Trades | Win rate | Total return | Max drawdown | Sharpe | Peak exposure at cost |
|---|---:|---:|---:|---:|---:|---:|
| 20-Day Breakout | 7,269 | 56.8% | 197.9% | −11.1% | 1.59 | 99.8% |
| RSI 14 Mean Reversion | 1,871 | 71.6% | 202.7% | −8.3% | 2.19 | 99.8% |
| SMA Crossover 20/50 | 1,365 | 46.1% | 234.2% | −12.4% | 1.73 | 99.8% |

Total return is over **15 years**, so these are roughly 7–8% compound annual returns, not the
700%+ figures produced before positions were sized against capital. These are simulated numbers
for a data-warehousing project, not investment performance claims.
