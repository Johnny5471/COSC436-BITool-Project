Measured on PostgreSQL 16.15 (Debian 16.15-1.pgdg13+2) on x86_64-pc-linux-gnu; FactMarketData 1,785,779 rows, FactTrades 10,505, mv_daily_positions 211,666. Median Execution Time of 7 runs after one warm-up run (EXPLAIN ANALYZE).

| Query | Operation | Before (ms) | After (ms) | Speed-up | Scans before | Scans after |
|---|---|---:|---:|---:|---|---|
| q1_rollup | Roll-up | 16.03 | 15.08 | 1.1x | Seq Scan facttrades; Seq Scan dimdate; Seq Scan dimstrategy | Seq Scan facttrades; Seq Scan dimdate; Seq Scan dimstrategy |
| q1_rollup_mv | Roll-up (materialized view) |  | 1.49 | 10.8x vs untuned q1_rollup |  | Seq Scan mv_monthly_pnl |
| q2_drilldown | Drill-down | 1.69 | 1.77 | 1.0x | Seq Scan dimstrategy; Seq Scan facttrades; Seq Scan dimdate | Seq Scan dimstrategy; Bitmap Heap Scan facttrades; Bitmap Index Scan ix_ft_strategy_exit; Seq Scan dimdate |
| q3_slice | Slice | 1.43 | 0.62 | 2.3x | Seq Scan diminstrument; Index Scan factmarketdata_instrumentkey_datekey_key | Bitmap Heap Scan factmarketdata; Bitmap Index Scan ix_fmd_date; Seq Scan diminstrument |
| q4_dice | Dice | 97.72 | 95.06 | 1.0x | Seq Scan factmarketdata; Seq Scan dimdate; Seq Scan diminstrument | Seq Scan factmarketdata; Seq Scan dimdate; Seq Scan diminstrument |
| q5_pivot | Pivot | 9.32 | 8.73 | 1.1x | Seq Scan facttrades; Seq Scan dimdate; Seq Scan dimstrategy | Seq Scan facttrades; Seq Scan dimdate; Seq Scan dimstrategy |
| q6_exposure | Slice (dashboard query) | 38.02 | 24.25 | 1.6x | Seq Scan mv_daily_positions; Seq Scan dimdate; Seq Scan dimstrategy | Seq Scan mv_daily_positions; Seq Scan dimdate; Seq Scan dimstrategy |
| q7_sector_rollup | Roll-up | 10.1 | 8.43 | 1.2x | Seq Scan facttrades; Seq Scan diminstrument | Seq Scan facttrades; Seq Scan diminstrument |
| q8_sector_drilldown | Drill-down | 2.65 | 3.01 | 0.9x | Seq Scan facttrades; Seq Scan diminstrument | Seq Scan facttrades; Seq Scan diminstrument |
| q9_sector_year_cube | Cube | 12.42 | 12.58 | 1.0x | Seq Scan facttrades; Seq Scan diminstrument; Seq Scan dimdate | Seq Scan facttrades; Seq Scan diminstrument; Seq Scan dimdate |
