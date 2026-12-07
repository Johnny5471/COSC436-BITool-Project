-- =====================================================================
-- 05_incremental.sql  -  INCREMENTAL LOAD: only the new days (J6)
--
-- Run by `python etl/run_etl.py --incremental`, in place of 03_load_dw.sql, after
-- the price file, the company file and the backtest CSVs have been staged as usual.
-- Needs a warehouse built by a full load first (03); it never truncates
-- FactMarketData, DimDate or DimInstrument.
--
-- Watermark = MAX(DateKey) in FactMarketData when this file starts. Then:
--   1. DimDate         add the calendar days after the last one, continue
--                      TradingDayNum, and recompute IsMonthEnd from the
--                      watermark's month on (that month may have gained days)
--   2. DimInstrument   add tickers that are new in the price file
--   3. FactMarketData  insert only the bars after the watermark (ON CONFLICT DO
--                      NOTHING); DailyReturn uses each ticker's last bar already
--                      in the warehouse as the previous bar
--   4. DimInstrument   move LastDate / BarCount forward for the tickers that grew
--   5. Trades          reloaded in full (the backtest reruns on the whole history)
--   6. Derived layer   REFRESH mv_daily_positions and mv_monthly_pnl
-- Steps 1-4 mirror sections 1, 2 and 4 of 03_load_dw.sql, and step 5 repeats
-- sections 3 and 5 as they are, so both files load the same way.
--
-- Bars dated on or before the watermark are not touched: a corrected old price, or
-- the history of a ticker that is new in the file, needs a full load. Validation
-- check 1 (staging rows = FactMarketData rows) reports it if that happens.
-- =====================================================================

SET search_path TO dw, public;

DO $$
BEGIN
    IF to_regclass('dw.factmarketdata') IS NULL
       OR NOT EXISTS (SELECT 1 FROM dw.FactMarketData) THEN
        RAISE EXCEPTION 'the warehouse is empty: run a full load first (python etl/run_etl.py)';
    END IF;
END $$;

-- The state before this load. Everything below compares against it.
-- The watermark is the last EQUITY bar, not the last bar overall: the ^GSPC
-- benchmark is reloaded in full on every run, so its max date is always the
-- file's last day. Using MAX over everything would make the watermark look
-- up to date even when the stock file gained days (the cut-file demo:
-- stocks stop 2024-11-20 but ^GSPC still reaches 2024-11-27).
CREATE TEMP TABLE inc_watermark ON COMMIT DROP AS
SELECT MAX(f.DateKey) FILTER (WHERE i.AssetClass <> 'Index') AS wm_key,
       to_date(MAX(f.DateKey) FILTER (WHERE i.AssetClass <> 'Index')::text, 'YYYYMMDD') AS wm_date,
       COUNT(*)                                              AS rows_before,
       (SELECT MAX(FullDate) FROM DimDate)                   AS last_day,
       (SELECT COALESCE(MAX(TradingDayNum), 0) FROM DimDate) AS last_trading_num,
       (SELECT COALESCE(MAX(InstrumentKey), 0) FROM DimInstrument) AS last_instrument_key
FROM FactMarketData f
JOIN DimInstrument i ON i.InstrumentKey = f.InstrumentKey;

-- The staged bars after the watermark: the only market rows this load inserts.
CREATE TEMP TABLE inc_bars ON COMMIT DROP AS
SELECT s.*
FROM staging.stg_market_ohlcv s
CROSS JOIN inc_watermark w
WHERE s.trade_date > w.wm_date;

-- 1. DimDate -----------------------------------------------------------
--    New calendar days up to the last new bar. A day is a trading day if it has a
--    bar; TradingDayNum carries on from the last one, so HoldingDays still counts
--    trading days across the old and the new part of the calendar.
WITH new_trading AS (
  SELECT d.trade_date,
         w.last_trading_num + ROW_NUMBER() OVER (ORDER BY d.trade_date) AS TradingDayNum
  FROM (SELECT DISTINCT trade_date FROM inc_bars) d
  CROSS JOIN inc_watermark w
  WHERE d.trade_date > w.last_day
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
       FALSE,                                   -- set just below
       td.TradingDayNum
FROM inc_watermark w
CROSS JOIN generate_series((w.last_day + 1)::timestamp,
                           (SELECT MAX(trade_date) FROM inc_bars)::timestamp,
                           INTERVAL '1 day') AS g(d)
LEFT JOIN new_trading td ON td.trade_date = g.d::date;

--    IsMonthEnd = last trading day of its month (same rule as 03). Only the
--    watermark's month and later can change: if the old last day was, say, Nov 20
--    and the new bars reach Nov 27, Nov 20 stops being the month end.
UPDATE DimDate d
SET IsMonthEnd = COALESCE(d.IsTradingDay AND d.FullDate = m.last_trading_day, FALSE)
FROM (SELECT MonthStart, MAX(FullDate) FILTER (WHERE IsTradingDay) AS last_trading_day
      FROM DimDate
      WHERE MonthStart >= (SELECT date_trunc('month', wm_date)::date FROM inc_watermark)
      GROUP BY MonthStart) m
WHERE d.MonthStart = m.MonthStart
  AND d.IsMonthEnd IS DISTINCT FROM COALESCE(d.IsTradingDay AND d.FullDate = m.last_trading_day, FALSE);

-- 2. DimInstrument: new tickers ----------------------------------------
--    Same attributes and 'Unknown' / 'Equity' defaults as 03; keys continue after
--    the highest existing one, so no existing key changes.
INSERT INTO DimInstrument (InstrumentKey, Symbol, CompanyName, AssetClass, Sector, Industry,
                           Exchange, Headquarters, FirstDate, LastDate, BarCount)
SELECT w.last_instrument_key + ROW_NUMBER() OVER (ORDER BY p.ticker),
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
      FROM inc_bars
      GROUP BY ticker) p
CROSS JOIN inc_watermark w
LEFT JOIN staging.stg_company c ON c.symbol = p.ticker
WHERE NOT EXISTS (SELECT 1 FROM DimInstrument i WHERE i.Symbol = p.ticker);

-- 3. FactMarketData: only the bars after the watermark -----------------
--    DailyReturn needs the previous bar, which for a ticker's first new bar is
--    already in the warehouse. So each ticker's last stored bar is put in front of
--    its new bars, the LAG runs over both, and only the new bars are inserted.
--    A ticker that is new to the warehouse has no stored bar: its first bar gets a
--    NULL DailyReturn, exactly like in a full load (validation check 5).
INSERT INTO FactMarketData (InstrumentKey, DateKey, Open, High, Low, Close, AdjClose,
                            Volume, DailyReturn)
SELECT InstrumentKey, DateKey, Open, High, Low, Close, AdjClose, Volume, DailyReturn
FROM (
  SELECT x.*,
         x.AdjClose / NULLIF(LAG(x.AdjClose) OVER (PARTITION BY x.InstrumentKey
                                                   ORDER BY x.DateKey), 0) - 1 AS DailyReturn
  FROM (
    -- each ticker's last bar already stored (only its AdjClose is used)
    SELECT t.InstrumentKey, last_bar.DateKey,
           NULL::numeric AS Open, NULL::numeric AS High, NULL::numeric AS Low,
           NULL::numeric AS Close, last_bar.AdjClose, NULL::bigint AS Volume,
           FALSE AS is_new
    FROM (SELECT DISTINCT i.InstrumentKey
          FROM inc_bars b JOIN DimInstrument i ON i.Symbol = b.ticker) t
    CROSS JOIN LATERAL (SELECT f.DateKey, f.AdjClose
                        FROM FactMarketData f
                        WHERE f.InstrumentKey = t.InstrumentKey
                        ORDER BY f.DateKey DESC
                        LIMIT 1) last_bar
    UNION ALL
    -- the new bars, transformed as in 03 (AdjClose falls back to Close)
    SELECT i.InstrumentKey, to_char(b.trade_date, 'YYYYMMDD')::int,
           b.open_price, b.high_price, b.low_price, b.close_price,
           COALESCE(b.adj_close, b.close_price), b.volume,
           TRUE
    FROM inc_bars b
    JOIN DimInstrument i ON i.Symbol = b.ticker
  ) x
) y
WHERE y.is_new
ORDER BY InstrumentKey, DateKey
ON CONFLICT (InstrumentKey, DateKey) DO NOTHING;

-- 4. DimInstrument: LastDate and BarCount of the tickers that grew --------
--    (New tickers already got theirs in step 2.)
UPDATE DimInstrument i
SET LastDate = GREATEST(i.LastDate, n.last_date),
    BarCount = i.BarCount + n.bars
FROM (SELECT f.InstrumentKey,
             to_date(MAX(f.DateKey)::text, 'YYYYMMDD') AS last_date,
             COUNT(*) AS bars
      FROM FactMarketData f
      CROSS JOIN inc_watermark w
      WHERE f.DateKey > w.wm_key
      GROUP BY f.InstrumentKey) n,
     inc_watermark w
WHERE i.InstrumentKey = n.InstrumentKey
  AND i.InstrumentKey <= w.last_instrument_key;

-- 5. Trades: reloaded in full --------------------------------------------
--    The backtest reruns over the whole history, so its trades and strategies are
--    replaced, not appended. Same SQL as 03 sections 3 and 5, with its row guard.
TRUNCATE TABLE FactTrades, DimStrategy;

INSERT INTO DimStrategy (StrategyKey, StrategyName, StrategyType, StrategyDescription,
                         Parameters, TraderName, TraderType, InitialCapital)
SELECT ROW_NUMBER() OVER (ORDER BY s.strategy_name),
       s.strategy_name, s.strategy_type, s.description, s.parameters,
       s.trader_name, s.trader_type, COALESCE(s.initial_capital, 100000)
FROM staging.stg_bt_strategies s;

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

-- 6. Derived layer -------------------------------------------------------
--    v_strategy_performance is a plain view, so it is current already.
REFRESH MATERIALIZED VIEW mv_daily_positions;

DO $$
BEGIN
    -- mv_monthly_pnl is created by 04 (step 8 of a full run); refresh it if it exists.
    IF to_regclass('dw.mv_monthly_pnl') IS NOT NULL THEN
        REFRESH MATERIALIZED VIEW dw.mv_monthly_pnl;
    END IF;
END $$;

ANALYZE DimDate, DimInstrument, DimStrategy, FactMarketData, FactTrades;

-- What this load did (run_etl.py prints and logs it) -----------------------
SELECT 'watermark_before' AS item, w.wm_key::bigint AS value FROM inc_watermark w UNION ALL
SELECT 'watermark_after',          (SELECT MAX(DateKey) FROM FactMarketData)::bigint UNION ALL
SELECT 'rows_before',              w.rows_before FROM inc_watermark w UNION ALL
SELECT 'staged_bars_after_watermark', (SELECT COUNT(*) FROM inc_bars) UNION ALL
SELECT 'new_market_rows',          (SELECT COUNT(*) FROM FactMarketData f, inc_watermark w
                                    WHERE f.DateKey > w.wm_key) UNION ALL
SELECT 'new_trading_days',         (SELECT COUNT(*) FROM DimDate d, inc_watermark w
                                    WHERE d.FullDate > w.last_day AND d.IsTradingDay) UNION ALL
SELECT 'new_instruments',          (SELECT COUNT(*) FROM DimInstrument i, inc_watermark w
                                    WHERE i.InstrumentKey > w.last_instrument_key) UNION ALL
SELECT 'rows_after',               (SELECT COUNT(*) FROM FactMarketData) UNION ALL
SELECT 'FactTrades',               (SELECT COUNT(*) FROM FactTrades) UNION ALL
SELECT 'mv_daily_positions',       (SELECT COUNT(*) FROM mv_daily_positions);
