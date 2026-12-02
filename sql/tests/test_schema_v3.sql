-- Test for schema v3: generated columns ProfitLoss and ReturnPct.
-- Run AFTER 01_schema.sql. Everything is rolled back, so the warehouse is left empty.
BEGIN;
SET search_path TO dw;

INSERT INTO DimInstrument (InstrumentKey, Symbol, AssetClass, CompanyName, Sector, Industry, Exchange, Headquarters)
VALUES (1,'TEST','Equity','Test Co','Unknown','Unknown','Unknown','Unknown');

INSERT INTO DimDate VALUES
 (20240102,'2024-01-02',2024,1,1,'January','2024-01-01',2,2,'Tuesday',false,true,false,1),
 (20240103,'2024-01-03',2024,1,1,'January','2024-01-01',3,3,'Wednesday',false,true,false,2);

INSERT INTO DimStrategy (StrategyKey, StrategyName, TraderName, TraderType)
VALUES (1,'Test','Bot','System');

INSERT INTO FactTrades (InstrumentKey,StrategyKey,EntryDateKey,ExitDateKey,Side,Quantity,EntryPrice,ExitPrice,HoldingDays)
VALUES (1,1,20240102,20240103,'BUY', 10,100,110,1),   -- long win:   expect  100 /  0.10
       (1,1,20240102,20240103,'SELL',10,100,110,1),   -- short loss: expect -100 / -0.10
       (1,1,20240102,20240103,'BUY', 10,100, 90,1);   -- long loss:  expect -100 / -0.10

SELECT Side, EntryPrice, ExitPrice, ProfitLoss, ReturnPct FROM FactTrades;

ROLLBACK;