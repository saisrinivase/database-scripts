/*
PostgreSQL DBA Script: Pg Stat Statements Query Resource Percent
Purpose: Attribute query elapsed time, measured I/O time, and temp-file spill percentages from pg_stat_statements.
Area: PGSS Resource Attribution
Usage: Requires pg_stat_statements. Enable track_io_timing before the observation window for timing-derived columns.
Sample Output: See SAMPLE_OUTPUT_BEGIN block at the bottom for a representative result shape.
Notes: Read-only. Non-I/O elapsed time is only a CPU-candidate proxy, not measured CPU. Temp writes measure spill I/O, not allocated RAM.
*/

SELECT
    stats_reset AS pgss_stats_reset,
    clock_timestamp() - stats_reset AS statistics_age,
    'All following counters are cumulative since pgss_stats_reset; use snapshots for an incident interval.' AS measurement_boundary
FROM pg_stat_statements_info;

WITH settings AS (
    SELECT current_setting('track_io_timing') = 'on' AS io_timing_enabled
),
base AS (
    SELECT
        s.queryid,
        s.calls,
        s.total_exec_time,
        s.mean_exec_time,
        coalesce((to_jsonb(s)->>'shared_blk_read_time')::numeric, (to_jsonb(s)->>'blk_read_time')::numeric, 0)
        + coalesce((to_jsonb(s)->>'shared_blk_write_time')::numeric, (to_jsonb(s)->>'blk_write_time')::numeric, 0)
        + coalesce((to_jsonb(s)->>'local_blk_read_time')::numeric, 0)
        + coalesce((to_jsonb(s)->>'local_blk_write_time')::numeric, 0)
        + coalesce((to_jsonb(s)->>'temp_blk_read_time')::numeric, 0)
        + coalesce((to_jsonb(s)->>'temp_blk_write_time')::numeric, 0) AS io_time,
        coalesce(s.temp_blks_written, 0) * current_setting('block_size')::bigint AS temp_bytes_written,
        CASE WHEN cfg.io_timing_enabled THEN greatest(
            s.total_exec_time
            - (
                coalesce((to_jsonb(s)->>'shared_blk_read_time')::numeric, (to_jsonb(s)->>'blk_read_time')::numeric, 0)
                + coalesce((to_jsonb(s)->>'shared_blk_write_time')::numeric, (to_jsonb(s)->>'blk_write_time')::numeric, 0)
                + coalesce((to_jsonb(s)->>'local_blk_read_time')::numeric, 0)
                + coalesce((to_jsonb(s)->>'local_blk_write_time')::numeric, 0)
                + coalesce((to_jsonb(s)->>'temp_blk_read_time')::numeric, 0)
                + coalesce((to_jsonb(s)->>'temp_blk_write_time')::numeric, 0)
            ),
            0
        ) END AS non_io_elapsed_proxy_time,
        cfg.io_timing_enabled,
        s.query AS query_snippet
    FROM pg_stat_statements s
    CROSS JOIN settings cfg
),
totals AS (
    SELECT
        sum(total_exec_time) AS total_exec_time_all,
        sum(io_time) AS total_io_time_all,
        sum(non_io_elapsed_proxy_time) AS total_non_io_proxy_time_all,
        sum(temp_bytes_written) AS total_temp_bytes_all
    FROM base
)
SELECT
    b.queryid,
    b.calls,
    b.total_exec_time,
    b.mean_exec_time,
    b.io_timing_enabled,
    b.non_io_elapsed_proxy_time,
    b.io_time,
    b.temp_bytes_written,
    pg_size_pretty(b.temp_bytes_written::bigint) AS temp_pretty,
    round((100.0 * b.total_exec_time / NULLIF(t.total_exec_time_all, 0))::numeric, 2) AS pct_total_exec_time,
    round((100.0 * b.non_io_elapsed_proxy_time / NULLIF(t.total_non_io_proxy_time_all, 0))::numeric, 2) AS pct_non_io_elapsed_proxy,
    CASE WHEN b.io_timing_enabled THEN round((100.0 * b.io_time / NULLIF(t.total_io_time_all, 0))::numeric, 2) END AS pct_measured_io_time,
    round((100.0 * b.temp_bytes_written / NULLIF(t.total_temp_bytes_all, 0))::numeric, 2) AS pct_temp_spill,
    CASE
        WHEN b.temp_bytes_written >= 1024::bigint * 1024 * 1024 THEN 'Temp spill heavy'
        WHEN NOT b.io_timing_enabled THEN 'Timing split unavailable; enable track_io_timing'
        WHEN b.io_time > b.non_io_elapsed_proxy_time THEN 'Measured IO-time heavy'
        WHEN b.non_io_elapsed_proxy_time >= b.io_time THEN 'Non-IO elapsed-time candidate'
        ELSE 'Mixed signals'
    END AS dominant_resource_proxy,
    b.query_snippet
FROM base b
CROSS JOIN totals t
ORDER BY pct_total_exec_time DESC NULLS LAST
LIMIT 300;




-- SAMPLE_OUTPUT_BEGIN
-- Sample output captured from database: vet_db (PostgreSQL 18.4, track_io_timing=on)
--
--        queryid        | calls |  total_exec_time   |   mean_exec_time    | io_timing_enabled | non_io_elapsed_proxy_time | io_time | temp_bytes_written | temp_pretty | pct_total_exec_time | pct_non_io_elapsed_proxy | pct_measured_io_time | pct_temp_spill |    dominant_resource_proxy    |                   query_snippet
-- ----------------------+-------+--------------------+---------------------+-------------------+---------------------------+---------+--------------------+-------------+---------------------+--------------------------+----------------------+----------------+-------------------------------+----------------------------------------------------
--   5096705549128301860 |     6 |           5156.901 |   859.4834999999999 | t                 |                 5149.4956 |  7.4054 |                  0 | 0 bytes     |               26.82 |                    27.16 |                 2.76 |           0.00 | Non-IO elapsed-time candidate | CALL dba_metrics.sp_capture_operational_snapshot()
--  -4403266382112086212 |     1 |          2217.1348 |           2217.1348 | t                 |                 2145.0012 | 72.1336 |           19423232 | 19 MB       |               11.53 |                    11.31 |                26.90 |          41.20 | Temp spill heavy              | CREATE MATERIALIZED VIEW mv_order_stats AS SELECT cust_id, count(*) n FROM t_orders GROUP BY 1
-- SAMPLE_OUTPUT_END
