-- =====================================================================
-- Metabase "ETL monitor" dashboard tab (J7): is the last load complete and correct?
-- Everything here reads the ETL's own log in schema etl, which run_etl.py writes on
-- every run (full or --incremental) and which survives the rebuild of schema dw.
--
--   M0  Last run at a glance      [Table, one row; or one Number card per column]
--   M1  Rows per step             [Bar]    rows read / loaded / rejected, per step
--   M2  Every run                 [Table]  mode, status, duration, checks, new rows
--   M3  Rejects by reason         [Bar or Table]
--   M4  Last validation           [Table]  every check of the run, graded and INFO
--
-- Create one SQL question per block (New > SQL query), paste the query, and set the
-- variable type below. Column aliases are the axis labels; chart types in brackets.
--   run   Number  (optional)  -- M0, M1, M3, M4: show this run instead of the last one
-- On the tab, add a Number filter "Run" connected to {{run}} on M0, M1, M3 and M4.
-- Left empty, every question shows the latest run, so right after a demo run the tab
-- shows the run that just happened. M2 always lists every run.
-- Run mode comes from etl.load_watermark (J6); runs from before J6 were full loads.
-- =====================================================================

-- M0  Last run at a glance  [Table with one row; or a Number card per column]
WITH r AS (
  SELECT COALESCE(MAX(run_id), 0) AS run_id
  FROM etl.etl_run_log
  WHERE 1 = 1
    [[AND run_id = {{run}}]]
),
steps AS (
  SELECT COUNT(*) FILTER (WHERE l.status = 'SUCCESS') AS ok,
         BOOL_OR(l.status = 'FAILED')                AS failed,
         BOOL_OR(l.status = 'RUNNING')               AS running,
         MIN(l.started_at)                           AS started,
         MAX(l.finished_at)                          AS finished
  FROM etl.etl_run_log l JOIN r USING (run_id)
),
checks AS (
  SELECT COUNT(*) FILTER (WHERE v.status <> 'INFO')   AS graded,
         COUNT(*) FILTER (WHERE v.status = 'PASS')    AS passed
  FROM etl.validation_result v JOIN r USING (run_id)
)
SELECT r.run_id                                                    AS "Run",
       COALESCE(w.mode, 'full')                                    AS "Mode",
       CASE WHEN s.failed THEN 'FAILED'
            WHEN s.running THEN 'RUNNING'
            WHEN s.ok = 8 THEN 'PASSED'
            ELSE 'INCOMPLETE' END                                  AS "Result",
       s.ok || ' of 8'                                             AS "Steps succeeded",
       c.passed || ' of ' || c.graded                              AS "Graded checks passed",
       w.new_rows                                                  AS "New market rows",
       ROUND(EXTRACT(EPOCH FROM s.finished - s.started)::numeric, 1) AS "Run time (s)",
       s.started                                                   AS "Started"
FROM r
CROSS JOIN steps s
CROSS JOIN checks c
LEFT JOIN etl.load_watermark w ON w.run_id = r.run_id;

-- M1  Rows per step  [Bar; X = Step, Y = Rows read, Rows loaded, Rows rejected]
--     One bar group per step of the run, in run order. Steps that only run SQL
--     (schema_dw, staging_backtest, tune) log no row counts and show no bars.
--     The staging step (~1.8 million rows) dwarfs the others: in the chart settings,
--     Axes > Scale "Log" keeps the small steps visible. In an incremental run,
--     load_incremental shows only the new rows (about 5 days x 500 tickers).
WITH r AS (
  SELECT COALESCE(MAX(run_id), 0) AS run_id
  FROM etl.etl_run_log
  WHERE 1 = 1
    [[AND run_id = {{run}}]]
)
SELECT l.step_no || ' ' || l.step                                AS "Step",
       l.rows_read                                               AS "Rows read",
       l.rows_loaded                                             AS "Rows loaded",
       l.rows_rejected                                           AS "Rows rejected",
       l.status                                                  AS "Status",
       ROUND(EXTRACT(EPOCH FROM l.finished_at - l.started_at)::numeric, 1) AS "Time (s)"
FROM etl.etl_run_log l
JOIN r USING (run_id)
ORDER BY l.step_no, l.log_id;

-- M2  Every run  [Table]  newest first; compare a full and an incremental run here
--     Result: PASSED = all 8 steps succeeded; FAILED = a step failed (the run stops
--     there, "Failed step" names it); RUNNING = still going, or stopped by a crash.
SELECT l.run_id                                                    AS "Run",
       COALESCE(w.mode, 'full')                                    AS "Mode",
       MIN(l.started_at)                                           AS "Started",
       ROUND(EXTRACT(EPOCH FROM MAX(l.finished_at) - MIN(l.started_at))::numeric, 1)
                                                                   AS "Run time (s)",
       CASE WHEN BOOL_OR(l.status = 'FAILED') THEN 'FAILED'
            WHEN BOOL_OR(l.status = 'RUNNING') THEN 'RUNNING'
            WHEN COUNT(*) FILTER (WHERE l.status = 'SUCCESS') = 8 THEN 'PASSED'
            ELSE 'INCOMPLETE' END                                  AS "Result",
       COUNT(*) FILTER (WHERE l.status = 'SUCCESS') || ' of 8'     AS "Steps succeeded",
       MIN(l.step_no || ' ' || l.step) FILTER (WHERE l.status <> 'SUCCESS')
                                                                   AS "Failed step",
       v.passed || ' of ' || v.graded                              AS "Graded checks passed",
       w.new_rows                                                  AS "New market rows",
       SUM(l.rows_rejected)                                        AS "Rows rejected"
FROM etl.etl_run_log l
LEFT JOIN etl.load_watermark w ON w.run_id = l.run_id
LEFT JOIN (SELECT run_id,
                  COUNT(*) FILTER (WHERE status <> 'INFO') AS graded,
                  COUNT(*) FILTER (WHERE status = 'PASS')  AS passed
           FROM etl.validation_result
           GROUP BY run_id) v ON v.run_id = l.run_id
GROUP BY l.run_id, w.mode, w.new_rows, v.passed, v.graded
ORDER BY l.run_id DESC;

-- M3  Rejects by reason  [Bar; X = Reason, Y = Rows rejected; or Table]
--     Source rows that could not be loaded, grouped by file and reason. Nothing is
--     dropped without a row in etl.etl_reject. A clean run shows a single
--     "no rejected rows" line instead of an empty card.
WITH r AS (
  SELECT COALESCE(MAX(run_id), 0) AS run_id
  FROM etl.etl_run_log
  WHERE 1 = 1
    [[AND run_id = {{run}}]]
),
by_reason AS (
  SELECT j.source, j.reason, COUNT(*) AS n
  FROM etl.etl_reject j JOIN r USING (run_id)
  GROUP BY j.source, j.reason
)
SELECT reason                                                      AS "Reason",
       source                                                      AS "Source",
       n                                                           AS "Rows rejected"
FROM by_reason
UNION ALL
SELECT '(no rejected rows in run ' || r.run_id || ')', NULL, 0
FROM r
WHERE NOT EXISTS (SELECT 1 FROM by_reason)
ORDER BY 3 DESC, 1;

-- M4  Last validation  [Table]  every check of the run: graded checks decide whether
--     the run passes, INFO checks report known source quirks loaded as they are.
--     Conditional formatting: Status = FAIL or ERROR in red, PASS in green.
--     (Like Q9 on the main tab, plus the run number and the Run filter.)
WITH r AS (
  SELECT COALESCE(MAX(run_id), 0) AS run_id
  FROM etl.validation_result
  WHERE 1 = 1
    [[AND run_id = {{run}}]]
)
SELECT v.run_id                                                    AS "Run",
       v.check_id                                                  AS "Check",
       v.check_name                                                AS "What is checked",
       CASE WHEN v.status = 'INFO' THEN 'info' ELSE 'graded' END   AS "Kind",
       v.expected                                                  AS "Expected",
       v.actual                                                    AS "Actual",
       v.status                                                    AS "Status",
       v.details                                                   AS "Details"
FROM etl.validation_result v
JOIN r USING (run_id)
ORDER BY CASE WHEN v.status = 'INFO' THEN 1 ELSE 0 END, v.result_id;
