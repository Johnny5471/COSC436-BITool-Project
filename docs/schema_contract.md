# Schema contract v2

Status: **proposed by Daniel C., Sun Nov 1.** Tested against the real S&P 500 data in PostgreSQL.
Changes after this go through a pull request and are announced to the team.
Source of truth: `sql/01_schema.sql` (DDL), `sql/03_load_dw.sql` (loading).

## Run order

```
docker compose exec warehouse psql -U dw_admin -d trading_dw -v ON_ERROR_STOP=1 -f /sql/01_schema.sql
python etl/load_staging.py data/all_stocks_5yr.csv             # staging.stg_market_ohlcv
python etl/make_sample_backtest.py                             # data/backtest/*.csv (test data)
docker compose exec warehouse psql -U dw_admin -d trading_dw -v ON_ERROR_STOP=1 -f /sql/02_staging_backtest.sql
# load the three backtest CSVs into staging.stg_bt_* (COPY ... CSV HEADER)
docker compose exec warehouse psql -U dw_admin -d trading_dw -v ON_ERROR_STOP=1 -f /sql/03_load_dw.sql
```
`01` drops and recreates schema `dw`, so always run `01` before `03`. `02` recreates the empty
staging tables, so run it just before the COPY of the CSVs. Run all of the `docker compose exec`
commands from the repo root: the SQL folder is mounted at `/sql` inside the container.

Or run the whole pipeline at once: `python etl/run_etl.py` (it needs `data/backtest/*.csv`, which
`make_sample_backtest.py` writes).

## Tables and grain

| Table | Grain (one row per...) | Real or simulated |
|---|---|---|
| DimDate | calendar day in the data range (1,826 rows) | real |
| DimInstrument | ticker (505 rows) | real |
| DimStrategy | strategy | simulated |
| DimTrader | trader or trading system | simulated |
| FactMarketData | instrument per trading day (daily OHLCV bar, 619,040 rows) | real |
| FactTrades | completed round-trip trade (entry + matching exit) by one strategy in one instrument | simulated |
| FactPositions | strategy, trader, instrument and trading day with a non-flat end-of-day position; **derived from FactTrades** | simulated |
| FactBacktestResults | strategy per backtest run | simulated |

## Columns

**DimDate:** DateKey (yyyymmdd, PK), FullDate, Year, Quarter, Month, MonthName, Day, DayOfWeek (ISO 1=Mon), DayName, IsWeekend, IsTradingDay, TradingDayNum
**DimInstrument:** InstrumentKey (PK), Symbol (unique), AssetClass, FirstDate, LastDate, BarCount
**DimStrategy:** StrategyKey (PK), StrategyName (unique), StrategyType, StrategyDescription, Parameters
**DimTrader:** TraderKey (PK), TraderName (unique), TraderType ('System' or 'Human')
**FactMarketData:** MarketDataKey (PK), InstrumentKey, DateKey, Open, High, Low, Close, Volume; unique (InstrumentKey, DateKey)
**FactTrades:** TradeKey (PK), InstrumentKey, StrategyKey, TraderKey, EntryDateKey, ExitDateKey, Side ('BUY' = long, 'SELL' = short), Quantity, EntryPrice, ExitPrice, **ProfitLoss (computed by the database)**
**FactPositions:** PositionKey (PK), InstrumentKey, DateKey, StrategyKey, TraderKey, Quantity (signed), MarketValue; unique (StrategyKey, TraderKey, InstrumentKey, DateKey)
**FactBacktestResults:** BacktestKey (PK), StrategyKey, StartDateKey, EndDateKey, NumTrades, WinRate, TotalPnL, TotalReturn, MaxDrawdown, Sharpe

### What changed from Milestone 1

| Before | Now | Why |
|---|---|---|
| DimTime (down to seconds) | DimDate | data is daily |
| FactTrades.TimeKey, Price | EntryDateKey, ExitDateKey, EntryPrice, ExitPrice | a trade opens and closes on different days |
| ProfitLoss loaded as a value | ProfitLoss computed from Quantity, prices, Side | cannot disagree with the prices |
| FactPositions: monthly, random | daily, derived from FactTrades | positions always equal the trades |
| DimInstrument.InstrumentName, Exchange | removed | no source data; name only duplicated the ticker |
| FactMarketData.Volume NUMERIC | BIGINT | matches staging |
| random() trade generation | removed | trades come from the backtest |
| (none) | FactBacktestResults, DimStrategy.Parameters | strategy-level results for the report |

Orders are not modelled: each trade row stands for one entry order and one exit order.

## For Dan: backtest output (three CSVs, with a header row, dates as YYYY-MM-DD)

**strategies.csv**: `strategy_name, strategy_type, description, parameters, trader_name, trader_type`
One row per strategy. `trader_type` is `System` or `Human`. Strategy and trader names must be unique.

**trades.csv**: `strategy_name, symbol, side, entry_date, exit_date, quantity, entry_price, exit_price`
- `side` is `BUY` (long) or `SELL` (short). Not `LONG`/`SHORT`.
- Entry and exit both happen at that day's **Close**. `entry_price` and `exit_price` must equal the real Close for that symbol and date (validation will check this).
- `entry_date` and `exit_date` must be trading days, and `exit_date >= entry_date`.
- Every trade must be **closed** by the last bar. Force-close open trades on 2018-02-07. No open trades in the table.
- `quantity > 0`. Do **not** send profit/loss; the database computes it.
- Use a fixed seed and fixed parameters so a re-run gives the same file.
- Many tickers have short histories (the shortest has 44 bars). Skip tickers with fewer bars than your longest lookback (`DimInstrument.BarCount`, or count in the CSV) and say so in the report.
- Prefer at most one open trade per strategy per symbol at a time. If trades overlap, FactPositions nets them, which is correct but harder to explain.

**results.csv**: `strategy_name, start_date, end_date, num_trades, win_rate, total_pnl, total_return, max_drawdown, sharpe`
- `win_rate` is a fraction 0-1; `total_return` and `max_drawdown` are fractions (drawdown negative).
- Document the formulas (capital base, Sharpe annualisation, risk-free rate) in the backtest README. Do not leave them implicit.

## For John: validation checks to implement (store the results)

Already enforced by the database (the load fails, nothing is silently dropped): primary and foreign keys, `ExitDateKey >= EntryDateKey`, `Quantity/EntryPrice/ExitPrice > 0`, side in BUY/SELL, unique grain per fact table, FactTrades row count equals staged trades.

Checked by `etl/validate.py` (step 7 of `run_etl.py`) and stored per run in `etl.validation_result` (latest run: `etl.v_last_validation`). **Graded** checks must PASS or the run stops; **INFO** checks report a count and up to 10 examples without grading it (source problems are loaded as-is, never deleted, and their counts change with the dataset).

| ID | Kind | Check | Expected |
|---|---|---|---|
| 1 | graded | Staging market rows = FactMarketData rows | equal |
| 2 | graded | Staged trades (`staging.stg_bt_trades`) = FactTrades rows | equal |
| 3 | graded | FactTrades EntryPrice/ExitPrice differ from FactMarketData Close on the entry/exit date | 0 |
| 4 | graded | Trades entered or exited on a non-trading day (`DimDate.IsTradingDay`) | 0 |
| 5 | graded | Instruments without exactly one NULL DailyReturn (only the first bar has none) | 0 |
| 6 | graded | Duplicate (ticker, date) pairs in staging | 0 |
| 7 | graded | Reconciliation: `dw.v_strategy_performance` vs `staging.stg_bt_results` (results.csv), per strategy: num_trades exact, total_pnl within 0.01, win_rate / total_return / max_drawdown / sharpe within 0.0001; a strategy missing from either side also counts | 0 mismatches |
| 8 | graded | Incremental runs only: FactMarketData rows = rows before the run (`etl.load_watermark`) + staged bars after the watermark | equal |
| 9 | graded | Incremental runs only: duplicate (InstrumentKey, DateKey) rows in FactMarketData | 0 |
| I1 | info | Source rows with high < low | reported |
| I2 | info | Source rows with a null open, high or low | reported |
| I3 | info | Instruments with Sector = 'Unknown' (no company row) | reported |

v2 to v3: the FactPositions check is gone (positions are a view now); the known-source-problem counts (old 2a-2d) became INFO I1-I2; checks 2, 5, 7 and I3 are new.

A full run grades checks 1-7; an incremental run (`run_etl.py --incremental`, J6) grades 1-9.

### Incremental load (J6)

`python etl/run_etl.py --incremental` adds the new days to the existing warehouse instead of
rebuilding it. Step 1 reads the **watermark** (MAX(DateKey) in FactMarketData) instead of running
`01`, and step 6 runs `sql/05_incremental.sql` instead of `03`: new calendar days in DimDate
(TradingDayNum continues, IsMonthEnd recomputed from the watermark's month), new tickers in
DimInstrument (keys continue after the highest one), only the bars after the watermark in
FactMarketData (ON CONFLICT DO NOTHING; DailyReturn uses each ticker's last stored bar), trades
reloaded in full, then `mv_daily_positions` and `mv_monthly_pnl` refreshed. Bars on or before the
watermark are never changed; corrections to old prices need a full load.

Every run, full or incremental, writes one row to `etl.load_watermark`: `run_id`, `mode`
(`full` / `incremental`), `watermark_before`, `rows_before`, `watermark_after`, `rows_after`,
`new_rows`.
