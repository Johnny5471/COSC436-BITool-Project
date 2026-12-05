-- =====================================================================
-- Metabase dashboard questions, schema v3 (python etl/run_etl.py builds everything they read)
-- Q1-Q6 as before (Q3, Q4 now read the derived views); Q7-Q10 are new in v3.
--
-- Create one SQL question per block (New > SQL query), paste the query, then in the
-- variable panel set the types below. Column aliases are the axis labels.
--   strategy    Text  (optional)
--   start_date  Date  (optional)
--   end_date    Date  (optional)
--   ticker      Text  (REQUIRED, default value AAPL)  -- Q6 only
--   sector      Text  (optional)                      -- Q5, Q7, Q8
-- On the dashboard, add a Text filter "Strategy", a Date filter "From", a Date filter
-- "To" and a Text filter "Ticker", and connect each to the matching variable.
-- Chart types in brackets.
-- =====================================================================

-- Q1  Cumulative P&L by strategy  [Line; X = Month, Y = Cumulative P&L ($), series = Strategy]
SELECT MonthStart AS "Month",
       StrategyName AS "Strategy",
       ROUND(SUM(PnL) OVER (PARTITION BY StrategyName ORDER BY MonthStart), 2) AS "Cumulative P&L ($)"
FROM dw.mv_monthly_pnl
WHERE 1 = 1
  [[AND StrategyName = {{strategy}}]]
  [[AND MonthStart >= {{start_date}}]]
  [[AND MonthStart <= {{end_date}}]]
ORDER BY 1, 2;

-- Q2  Win rate by strategy  [Bar; X = Strategy, Y = Win rate (%)]
SELECT StrategyName AS "Strategy",
       ROUND(100.0 * SUM(Wins) / NULLIF(SUM(Trades), 0), 1) AS "Win rate (%)"
FROM dw.mv_monthly_pnl
WHERE 1 = 1
  [[AND StrategyName = {{strategy}}]]
  [[AND MonthStart >= {{start_date}}]]
  [[AND MonthStart <= {{end_date}}]]
GROUP BY 1
ORDER BY 1;

-- Q3  Strategy performance  [Table]  (computed by the warehouse from FactTrades)
SELECT StrategyName                     AS "Strategy",
       TraderName                       AS "Trader",
       NumTrades                        AS "Trades",
       ROUND(100 * WinRate, 1)          AS "Win rate (%)",
       ROUND(TotalPnL, 0)               AS "Total P&L ($)",
       ROUND(100 * TotalReturn, 1)      AS "Return on capital (%)",
       ROUND(100 * MaxDrawdown, 1)      AS "Max drawdown (%)",
       ROUND(Sharpe, 2)                 AS "Sharpe",
       AvgHoldingDays                   AS "Avg days held"
FROM dw.v_strategy_performance
ORDER BY 1;

-- Q4  Net exposure at month-end  [Line; X = Month, Y = Net exposure ($), series = Strategy]
SELECT d.MonthStart                     AS "Month",
       s.StrategyName                   AS "Strategy",
       ROUND(SUM(p.MarketValue), 2)     AS "Net exposure ($)"
FROM dw.mv_daily_positions p
JOIN dw.DimDate d     ON d.DateKey     = p.DateKey AND d.IsMonthEnd
JOIN dw.DimStrategy s ON s.StrategyKey = p.StrategyKey
WHERE 1 = 1
  [[AND s.StrategyName = {{strategy}}]]
  [[AND d.FullDate >= {{start_date}}]]
  [[AND d.FullDate <= {{end_date}}]]
GROUP BY 1, 2
ORDER BY 1, 2;

-- Q5  Top 10 instruments by return on capital  [Bar; X = Ticker, Y = Return (%)]
   SELECT i.Symbol AS "Ticker",
          ROUND(100 * SUM(t.ProfitLoss) / NULLIF(SUM(t.EntryPrice * t.Quantity), 0), 2)
            AS "Return on capital deployed (%)"
FROM dw.FactTrades t
JOIN dw.DimInstrument i ON i.InstrumentKey = t.InstrumentKey
JOIN dw.DimStrategy s   ON s.StrategyKey   = t.StrategyKey
JOIN dw.DimDate d       ON d.DateKey       = t.ExitDateKey
WHERE 1 = 1
  [[AND s.StrategyName = {{strategy}}]]
  [[AND i.Sector = {{sector}}]]
  [[AND d.FullDate >= {{start_date}}]]
  [[AND d.FullDate <= {{end_date}}]]
   GROUP BY i.Symbol
   HAVING COUNT(*) >= 30
   ORDER BY 2 DESC LIMIT 10;

-- Q6  Price history for one ticker  [Line; X = Date, Y = Close price ($)]
SELECT d.FullDate AS "Date",
       m.Close    AS "Close price ($)"
FROM dw.FactMarketData m
JOIN dw.DimDate d       ON d.DateKey       = m.DateKey
JOIN dw.DimInstrument i ON i.InstrumentKey = m.InstrumentKey
WHERE i.Symbol = {{ticker}}
  [[AND d.FullDate >= {{start_date}}]]
  [[AND d.FullDate <= {{end_date}}]]
ORDER BY 1;

-- Q7  P&L by sector (roll-up of the instrument hierarchy)  [Bar; X = Sector, Y = P&L ($), series = Strategy]
--     Click a bar and use the drill-through to Q8 (filter sector) to drill down.
SELECT i.Sector                         AS "Sector",
       s.StrategyName                   AS "Strategy",
       ROUND(SUM(t.ProfitLoss), 0)      AS "P&L ($)"
FROM dw.FactTrades t
JOIN dw.DimInstrument i ON i.InstrumentKey = t.InstrumentKey
JOIN dw.DimStrategy s   ON s.StrategyKey   = t.StrategyKey
JOIN dw.DimDate d       ON d.DateKey       = t.ExitDateKey
WHERE 1 = 1
  [[AND s.StrategyName = {{strategy}}]]
  [[AND d.FullDate >= {{start_date}}]]
  [[AND d.FullDate <= {{end_date}}]]
GROUP BY 1, 2
ORDER BY 1, 2;

-- Q8  Market: average daily return by sector and year  [Pivot table or heat map; rows = Sector, columns = Year]
SELECT i.Sector                                   AS "Sector",
       d.Year                                     AS "Year",
       ROUND(100 * AVG(m.DailyReturn), 3)         AS "Avg daily return (%)"
FROM dw.FactMarketData m
JOIN dw.DimInstrument i ON i.InstrumentKey = m.InstrumentKey
JOIN dw.DimDate d       ON d.DateKey       = m.DateKey
WHERE m.DailyReturn IS NOT NULL
  [[AND i.Sector = {{sector}}]]
  [[AND d.FullDate >= {{start_date}}]]
  [[AND d.FullDate <= {{end_date}}]]
GROUP BY 1, 2
ORDER BY 1, 2;

-- Q9  Data quality: last ETL run  [Table]  (reads the ETL's own log, schema etl)
SELECT check_id   AS "Check",
       check_name AS "Validation",
       expected   AS "Expected",
       actual     AS "Actual",
       status     AS "Status",
       checked_at AS "Checked at"
FROM etl.v_last_validation
ORDER BY result_id;

-- Q10  Strategies against the S&P 500  [Line; X = Month, Y = Cumulative return (%), series = Series]
--      Strategy: cumulative realised P&L / InitialCapital. Benchmark: the S&P 500 (^GSPC,
--      loaded by N6) from its first month-end in the range. Empty benchmark line until N6.
WITH strat AS (
  SELECT p.MonthStart,
         p.StrategyName AS series,
         100 * SUM(p.PnL) OVER (PARTITION BY p.StrategyName ORDER BY p.MonthStart)
             / s.InitialCapital AS cum_return
  FROM dw.mv_monthly_pnl p
  JOIN dw.DimStrategy s ON s.StrategyKey = p.StrategyKey
  WHERE 1 = 1
    [[AND p.MonthStart >= {{start_date}}]]
    [[AND p.MonthStart <= {{end_date}}]]
), bench AS (
  SELECT d.MonthStart, m.AdjClose
  FROM dw.FactMarketData m
  JOIN dw.DimInstrument i ON i.InstrumentKey = m.InstrumentKey AND i.Symbol = '^GSPC'
  JOIN dw.DimDate d       ON d.DateKey       = m.DateKey AND d.IsMonthEnd
  WHERE 1 = 1
    [[AND d.MonthStart >= {{start_date}}]]
    [[AND d.MonthStart <= {{end_date}}]]
)
SELECT MonthStart AS "Month", series AS "Series", ROUND(cum_return, 2) AS "Cumulative return (%)"
FROM strat
UNION ALL
SELECT MonthStart, 'S&P 500',
       ROUND(100 * (AdjClose / FIRST_VALUE(AdjClose) OVER (ORDER BY MonthStart) - 1), 2)
FROM bench
ORDER BY 1, 2;
