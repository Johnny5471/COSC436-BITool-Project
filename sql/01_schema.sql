-- Build (or rebuild) the `dw` schema. It drops and recreates the schema, so it
-- is safe to run again after every change. Run BEFORE 03_load_dw.sql.
--
-- Run order: 01_schema.sql -> load_staging.py -> load_companies.py -> 02_staging_backtest.sql ->
-- copy the three backtest CSVs -> 03_load_dw.sql -> validate.py

DROP SCHEMA IF EXISTS dw CASCADE;
CREATE SCHEMA dw;
SET search_path TO dw, public;

CREATE TABLE DimDate (
  DateKey       INT         NOT NULL PRIMARY KEY,   
  FullDate      DATE        NOT NULL UNIQUE,
  Year          SMALLINT    NOT NULL,
  Quarter       SMALLINT    NOT NULL,                
  Month         SMALLINT    NOT NULL,                
  MonthName     VARCHAR(9)  NOT NULL,
  MonthStart    DATE        NOT NULL,
  Day           SMALLINT    NOT NULL,
  DayOfWeek     SMALLINT    NOT NULL,                
  DayName       VARCHAR(9)  NOT NULL,
  IsWeekend     BOOLEAN     NOT NULL,
  IsTradingDay  BOOLEAN     NOT NULL,
  IsMonthEnd    BOOLEAN     NOT NULL, -- last TRADING day of the month: the calendar month-end is often a weekend with no bars            
  TradingDayNum INT                                  
);

CREATE TABLE DimInstrument (
  InstrumentKey INT         NOT NULL PRIMARY KEY,
  Symbol        VARCHAR(32) NOT NULL UNIQUE,
  AssetClass    VARCHAR(64) NOT NULL,                -- 'Equity' for stocks, 'Index' for the S&P 500 benchmark
  FirstDate     DATE,                                
  LastDate      DATE,                                
  BarCount      INT,
  CompanyName   VARCHAR(256) NOT NULL,
  Sector        VARCHAR(256) NOT NULL,
  Industry      VARCHAR(256) NOT NULL,
  Exchange      VARCHAR(128) NOT NULL,
  Headquarters  VARCHAR(256) NOT NULL                                  
);

CREATE TABLE DimStrategy (
  StrategyKey         INT          NOT NULL PRIMARY KEY,
  StrategyName        VARCHAR(128) NOT NULL UNIQUE,
  StrategyType        VARCHAR(64),
  StrategyDescription VARCHAR(512),
  Parameters          VARCHAR(256),                   -- for example "fast=20, slow=50"
  TraderName          VARCHAR(128) NOT NULL,
  TraderType          VARCHAR(16) NOT NULL CHECK (TraderType IN ('System','Human')),
  InitialCapital      NUMERIC(18,2) NOT NULL DEFAULT 100000 CHECK (InitialCapital > 0)
);

CREATE TABLE FactMarketData (
  MarketDataKey BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  InstrumentKey INT    NOT NULL REFERENCES DimInstrument (InstrumentKey),
  DateKey       INT    NOT NULL REFERENCES DimDate (DateKey),
  Open          NUMERIC(18,6),
  High          NUMERIC(18,6),
  Low           NUMERIC(18,6),
  Close         NUMERIC(18,6) NOT NULL,
  Volume        BIGINT,
  UNIQUE (InstrumentKey, DateKey),
  AdjClose      NUMERIC(18,6) NOT NULL,
  DailyReturn   NUMERIC(14,8) -- AdjClose / previous bar's AdjClose - 1; NULL on each instrument's first bar
);

CREATE TABLE FactTrades (
  TradeKey BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  InstrumentKey INT NOT NULL REFERENCES DimInstrument (InstrumentKey),
  StrategyKey   INT NOT NULL REFERENCES DimStrategy (StrategyKey),
  EntryDateKey  INT NOT NULL REFERENCES DimDate (DateKey),
  ExitDateKey   INT NOT NULL REFERENCES DimDate (DateKey),
  Side          VARCHAR(4)    NOT NULL CHECK (Side IN ('BUY','SELL')),
  Quantity      NUMERIC(18,4) NOT NULL CHECK (Quantity > 0),
  EntryPrice    NUMERIC(18,6) NOT NULL CHECK (EntryPrice > 0),
  ExitPrice     NUMERIC(18,6) NOT NULL CHECK (ExitPrice > 0),
  -- Computed by the database so it can never disagree with the prices.
  ProfitLoss    NUMERIC(22,6) GENERATED ALWAYS AS (
                  Quantity * (ExitPrice - EntryPrice)
                  * CASE WHEN Side = 'BUY' THEN 1 ELSE -1 END
                ) STORED,
  CHECK (ExitDateKey >= EntryDateKey),
  HoldingDays   INT NOT NULL CHECK (HoldingDays >= 0),
  ReturnPct     NUMERIC(14,8) GENERATED ALWAYS AS (
                  (ExitPrice - EntryPrice) / EntryPrice
                  * CASE WHEN Side = 'BUY' THEN 1 ELSE -1 END
                ) STORED
);