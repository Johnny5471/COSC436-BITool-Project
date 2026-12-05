-- =====================================================================
-- 03_load_dw.sql  -  TRANSFORM + LOAD: staging -> warehouse (schema dw)
--
-- Run AFTER: 01_schema.sql, load_staging.py, the company step (load_companies.py,
--            or the empty staging.stg_company run_etl.py creates until N3 lands),
--            02_staging_backtest.sql and the COPY of the three backtest CSVs.
-- `python etl/run_etl.py` does all of that in order and logs every step.
--
-- Order matters (dimensions before facts, so every foreign key can be resolved):
--   1. DimInstrument   staging.stg_market_ohlcv  + staging.stg_company (enrichment, AssetClass)
--   2. DimDate         generated calendar        + trading-day flags from the prices
--   3. DimStrategy     staging.stg_bt_strategies (trader folded in)
--   4. FactMarketData  staging.stg_market_ohlcv  (+ AdjClose fallback, DailyReturn)
--   5. FactTrades      staging.stg_bt_trades     (+ HoldingDays)
--   6. Derived layer   mv_daily_positions, v_strategy_performance (not base facts)
-- Natural keys (ticker, date, strategy name) are swapped for surrogate keys here.
-- =====================================================================

SET search_path TO dw, public;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'dw') THEN
        RAISE EXCEPTION 'schema dw does not exist - run sql/01_schema.sql first';
    END IF;
END $$;

-- The derived objects depend on the facts, so drop them before truncating.
DROP MATERIALIZED VIEW IF EXISTS mv_daily_positions;
DROP VIEW IF EXISTS v_strategy_performance;

TRUNCATE TABLE FactTrades, FactMarketData, DimDate, DimInstrument, DimStrategy;

-- 1. DimInstrument -----------------------------------------------------
--    One row per ticker in the price data. Company attributes come from the
--    company file when it has the ticker; otherwise 'Unknown' (the ticker left the
--    index or the company file is missing). Never NULL, so GROUP BY Sector is complete.
--    AssetClass comes from staging too ('Index' for the S&P 500 benchmark, N6);
--    a ticker with no company row is a stock, so it defaults to 'Equity'.
INSERT INTO DimInstrument (InstrumentKey, Symbol, CompanyName, AssetClass, Sector, Industry,
                           Exchange, Headquarters, FirstDate, LastDate, BarCount)
SELECT ROW_NUMBER() OVER (ORDER BY p.ticker),
       p.ticker,
       COALESCE(c.company_name, p.ticker),
       COALESCE(c.asset_class, 'Equity'),
       COALESCE(c.sector, 'Unknown'),
       COALESCE(c.industry, 'Unknown'),
       COALESCE(c.exchange, 'Unknown'),
       COALESCE(c.headquarters, 'Unknown'),
       p.first_date, p.last_date, p.bar_count
FROM (SELECT ticker, MIN(trade_date) AS first_date, MAX(trade_date) AS last_date,
             COUNT(*) AS bar_count
      FROM staging.stg_market_ohlcv
      GROUP BY ticker) p
LEFT JOIN staging.stg_company c ON c.symbol = p.ticker;

-- 2. DimDate -----------------------------------------------------------
--    One row per calendar day in the data's range. A day is a trading day if the
--    source has at least one bar for it. TradingDayNum numbers the trading days
--    (used for HoldingDays); IsMonthEnd marks the last trading day of each month.
WITH trading_days AS (
  SELECT trade_date,
         ROW_NUMBER() OVER (ORDER BY trade_date) AS TradingDayNum,
         trade_date = MAX(trade_date) OVER (PARTITION BY date_trunc('month', trade_date)) AS IsMonthEnd
  FROM (SELECT DISTINCT trade_date FROM staging.stg_market_ohlcv) d
)
INSERT INTO DimDate (DateKey, FullDate, Year, Quarter, Month, MonthName, MonthStart, Day,
                     DayOfWeek, DayName, IsWeekend, IsTradingDay, IsMonthEnd, TradingDayNum)
SELECT to_char(g.d, 'YYYYMMDD')::int,
       g.d::date,
       EXTRACT(YEAR FROM g.d)::smallint,
       EXTRACT(QUARTER FROM g.d)::smallint,
       EXTRACT(MONTH FROM g.d)::smallint,
       TRIM(TO_CHAR(g.d, 'Month')),
       date_trunc('month', g.d)::date,
       EXTRACT(DAY FROM g.d)::smallint,
       EXTRACT(ISODOW FROM g.d)::smallint,
       TRIM(TO_CHAR(g.d, 'Day')),
       EXTRACT(ISODOW FROM g.d) IN (6, 7),
       td.TradingDayNum IS NOT NULL,
       COALESCE(td.IsMonthEnd, FALSE),
       td.TradingDayNum
FROM generate_series(
       (SELECT MIN(trade_date) FROM staging.stg_market_ohlcv)::timestamp,
       (SELECT MAX(trade_date) FROM staging.stg_market_ohlcv)::timestamp,
       INTERVAL '1 day') AS g(d)
LEFT JOIN trading_days td ON td.trade_date = g.d::date;

-- 3. DimStrategy -------------------------------------------------------
--    One row per strategy; the trader that runs it is an attribute (1:1).
INSERT INTO DimStrategy (StrategyKey, StrategyName, StrategyType, StrategyDescription,
                         Parameters, TraderName, TraderType, InitialCapital)
SELECT ROW_NUMBER() OVER (ORDER BY s.strategy_name),
       s.strategy_name, s.strategy_type, s.description, s.parameters,
       s.trader_name, s.trader_type, COALESCE(s.initial_capital, 100000)
FROM staging.stg_bt_strategies s;

-- 4. FactMarketData ----------------------------------------------------
--    Surrogate keys replace ticker and date. AdjClose falls back to Close when the
--    source has no adjusted price. DailyReturn is computed here, once, so every
--    report uses the same definition: AdjClose / previous bar's AdjClose - 1.
INSERT INTO FactMarketData (InstrumentKey, DateKey, Open, High, Low, Close, AdjClose,
                            Volume, DailyReturn)
SELECT i.InstrumentKey,
       to_char(s.trade_date, 'YYYYMMDD')::int,
       s.open_price, s.high_price, s.low_price, s.close_price,
       COALESCE(s.adj_close, s.close_price),
       s.volume,
       COALESCE(s.adj_close, s.close_price)
         / NULLIF(LAG(COALESCE(s.adj_close, s.close_price))
                  OVER (PARTITION BY s.ticker ORDER BY s.trade_date), 0) - 1
FROM staging.stg_market_ohlcv s
JOIN DimInstrument i ON i.Symbol = s.ticker
ORDER BY s.ticker, s.trade_date;

-- 5. FactTrades --------------------------------------------------------
--    HoldingDays = trading days between entry and exit (0 = same-day round trip).
--    ProfitLoss and ReturnPct are generated columns (see 01_schema.sql).
INSERT INTO FactTrades (InstrumentKey, StrategyKey, EntryDateKey, ExitDateKey,
                        Side, Quantity, EntryPrice, ExitPrice, HoldingDays)
SELECT i.InstrumentKey, st.StrategyKey, de.DateKey, dx.DateKey,
       b.side, b.quantity, b.entry_price, b.exit_price,
       dx.TradingDayNum - de.TradingDayNum
FROM staging.stg_bt_trades b
JOIN DimInstrument i ON i.Symbol       = upper(b.symbol)
JOIN DimStrategy  st ON st.StrategyName = b.strategy_name
JOIN DimDate      de ON de.FullDate     = b.entry_date
JOIN DimDate      dx ON dx.FullDate     = b.exit_date
ORDER BY b.entry_date, b.strategy_name, b.symbol;

-- Every staged trade must arrive: an inner join that silently loses rows (unknown
-- symbol, strategy, or a date outside DimDate) fails the load instead.
DO $$
DECLARE staged bigint; loaded bigint;
BEGIN
    SELECT COUNT(*) INTO staged FROM staging.stg_bt_trades;
    SELECT COUNT(*) INTO loaded FROM dw.FactTrades;
    IF staged <> loaded THEN
        RAISE EXCEPTION 'FactTrades row mismatch: % staged, % loaded (unknown symbol, strategy or date?)',
                        staged, loaded;
    END IF;
END $$;

-- 6. Derived layer -----------------------------------------------------
-- These replace the v2 fact tables FactPositions and FactBacktestResults. They are
-- computed FROM the two facts, so they can never disagree with them.

-- 6a. Daily positions: one row per (strategy, instrument, trading day) with a
--     non-flat end-of-day position. A trade is held from its entry day up to, but
--     not including, its exit day. Valued at that day's Close. Materialized because
--     it expands every trade into one row per day held (hundreds of thousands of rows).
--     Refresh after a reload: REFRESH MATERIALIZED VIEW dw.mv_daily_positions;
CREATE MATERIALIZED VIEW mv_daily_positions AS
SELECT t.StrategyKey, t.InstrumentKey, d.DateKey,
       SUM(CASE WHEN t.Side = 'BUY' THEN t.Quantity ELSE -t.Quantity END)           AS Quantity,
       SUM(CASE WHEN t.Side = 'BUY' THEN t.Quantity ELSE -t.Quantity END * m.Close) AS MarketValue
FROM FactTrades t
JOIN DimDate d        ON d.DateKey >= t.EntryDateKey AND d.DateKey < t.ExitDateKey AND d.IsTradingDay
JOIN FactMarketData m ON m.InstrumentKey = t.InstrumentKey AND m.DateKey = d.DateKey
GROUP BY t.StrategyKey, t.InstrumentKey, d.DateKey
HAVING SUM(CASE WHEN t.Side = 'BUY' THEN t.Quantity ELSE -t.Quantity END) <> 0;

CREATE UNIQUE INDEX ux_mv_positions ON mv_daily_positions (StrategyKey, InstrumentKey, DateKey);
CREATE INDEX ix_mv_positions_date  ON mv_daily_positions (DateKey);

-- 6b. Strategy performance: one row per strategy, computed from FactTrades.
--     Same formulas as the backtest engine (data/backtest/README.md):
--       daily return r_d = realised P&L booked on day d / InitialCapital, for every
--                          trading day from the first entry to the last exit (0 if none)
--       Sharpe           = mean(r_d) / stddev_samp(r_d) * sqrt(252), risk-free rate 0
--       equity_d         = InitialCapital + cumulative P&L;  MaxDrawdown = min(equity / running max - 1)
CREATE VIEW v_strategy_performance AS
WITH per_trade AS (
  SELECT StrategyKey,
         MIN(EntryDateKey) AS StartDateKey, MAX(ExitDateKey) AS EndDateKey,
         COUNT(*) AS NumTrades,
         AVG(CASE WHEN ProfitLoss > 0 THEN 1.0 ELSE 0.0 END) AS WinRate,
         SUM(ProfitLoss) AS TotalPnL,
         AVG(HoldingDays) AS AvgHoldingDays
  FROM FactTrades
  GROUP BY StrategyKey
), pnl_by_day AS (
  SELECT StrategyKey, ExitDateKey AS DateKey, SUM(ProfitLoss) AS PnL
  FROM FactTrades
  GROUP BY StrategyKey, ExitDateKey
), daily AS (
  SELECT p.StrategyKey, d.DateKey,
         COALESCE(b.PnL, 0) / s.InitialCapital AS r,
         s.InitialCapital + SUM(COALESCE(b.PnL, 0)) OVER w AS Equity
  FROM per_trade p
  JOIN DimStrategy s ON s.StrategyKey = p.StrategyKey
  JOIN DimDate d     ON d.DateKey BETWEEN p.StartDateKey AND p.EndDateKey AND d.IsTradingDay
  LEFT JOIN pnl_by_day b ON b.StrategyKey = p.StrategyKey AND b.DateKey = d.DateKey
  WINDOW w AS (PARTITION BY p.StrategyKey ORDER BY d.DateKey)
), drawdown AS (
  SELECT StrategyKey, r,
         Equity / MAX(Equity) OVER (PARTITION BY StrategyKey ORDER BY DateKey) - 1 AS Drawdown
  FROM daily
)
SELECT s.StrategyKey, s.StrategyName, s.TraderName,
       p.StartDateKey, p.EndDateKey, p.NumTrades,
       ROUND(p.WinRate, 4)                                      AS WinRate,
       ROUND(p.TotalPnL, 2)                                     AS TotalPnL,
       ROUND(p.TotalPnL / s.InitialCapital, 6)                  AS TotalReturn,
       ROUND(MIN(dd.Drawdown), 6)                               AS MaxDrawdown,
       ROUND(AVG(dd.r) / NULLIF(STDDEV_SAMP(dd.r), 0) * SQRT(252::numeric), 6) AS Sharpe,
       ROUND(p.AvgHoldingDays, 1)                               AS AvgHoldingDays
FROM per_trade p
JOIN DimStrategy s ON s.StrategyKey = p.StrategyKey
JOIN drawdown dd   ON dd.StrategyKey = p.StrategyKey
GROUP BY s.StrategyKey, s.StrategyName, s.TraderName, s.InitialCapital,
         p.StartDateKey, p.EndDateKey, p.NumTrades, p.WinRate, p.TotalPnL, p.AvgHoldingDays;

ANALYZE;

-- Row counts (run_etl.py prints this) ------------------------------------
SELECT 'DimDate' AS tbl, COUNT(*) AS row_count FROM DimDate UNION ALL
SELECT 'DimInstrument',          COUNT(*) FROM DimInstrument UNION ALL
SELECT 'DimStrategy',            COUNT(*) FROM DimStrategy UNION ALL
SELECT 'FactMarketData',         COUNT(*) FROM FactMarketData UNION ALL
SELECT 'FactTrades',             COUNT(*) FROM FactTrades UNION ALL
SELECT 'mv_daily_positions',     COUNT(*) FROM mv_daily_positions UNION ALL
SELECT 'v_strategy_performance', COUNT(*) FROM v_strategy_performance;
