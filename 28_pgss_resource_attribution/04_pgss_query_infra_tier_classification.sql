/*
PostgreSQL DBA Script: Pg Stat Statements Query Infra Tier Classification
Purpose: Classify queries by elapsed-time, measured-I/O, and temp-spill contribution using percentages.
Area: PGSS Resource Attribution
Usage: Requires pg_stat_statements. Enable track_io_timing before the observation window for timing-derived tiers.
Sample Output: See SAMPLE_OUTPUT_BEGIN block at the bottom for a representative result shape.
Notes: Read-only. Non-I/O elapsed time is a CPU-candidate proxy, not measured CPU. Temp writes measure spill I/O, not allocated RAM.
*/

SELECT
    stats_reset AS pgss_stats_reset,
    clock_timestamp() - stats_reset AS statistics_age,
    'All following counters are cumulative since pgss_stats_reset; use snapshots for an incident interval.' AS measurement_boundary
FROM pg_stat_statements_info;

WITH settings AS (
    SELECT current_setting('track_io_timing') = 'on' AS io_timing_enabled
),
q AS (
    SELECT
        s.queryid,
        s.calls,
        s.total_exec_time,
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
        coalesce((to_jsonb(s)->>'shared_blk_read_time')::numeric, (to_jsonb(s)->>'blk_read_time')::numeric, 0)
        + coalesce((to_jsonb(s)->>'shared_blk_write_time')::numeric, (to_jsonb(s)->>'blk_write_time')::numeric, 0)
        + coalesce((to_jsonb(s)->>'local_blk_read_time')::numeric, 0)
        + coalesce((to_jsonb(s)->>'local_blk_write_time')::numeric, 0)
        + coalesce((to_jsonb(s)->>'temp_blk_read_time')::numeric, 0)
        + coalesce((to_jsonb(s)->>'temp_blk_write_time')::numeric, 0) AS io_time,
        coalesce(s.temp_blks_written, 0) * current_setting('block_size')::bigint AS temp_bytes,
        s.query AS query_snippet
    FROM pg_stat_statements s
    CROSS JOIN settings cfg
),
t AS (
    SELECT
        sum(total_exec_time) AS tot_exec,
        sum(non_io_elapsed_proxy_time) AS tot_non_io_proxy,
        sum(io_time) AS tot_io,
        sum(temp_bytes) AS tot_temp
    FROM q
)
SELECT
    q.queryid,
    q.calls,
    q.total_exec_time,
    round((100.0 * q.total_exec_time / NULLIF(t.tot_exec, 0))::numeric, 2) AS pct_exec,
    q.io_timing_enabled,
    round((100.0 * q.non_io_elapsed_proxy_time / NULLIF(t.tot_non_io_proxy, 0))::numeric, 2) AS pct_non_io_elapsed_proxy,
    CASE WHEN q.io_timing_enabled THEN round((100.0 * q.io_time / NULLIF(t.tot_io, 0))::numeric, 2) END AS pct_measured_io_time,
    round((100.0 * q.temp_bytes / NULLIF(t.tot_temp, 0))::numeric, 2) AS pct_temp_spill,
    CASE
        WHEN (100.0 * q.temp_bytes / NULLIF(t.tot_temp, 0)) >= 5 THEN 'TEMP-SPILL tier'
        WHEN NOT q.io_timing_enabled THEN 'TIMING DATA unavailable'
        WHEN (100.0 * q.io_time / NULLIF(t.tot_io, 0)) >= 5 THEN 'MEASURED-IO tier'
        WHEN (100.0 * q.non_io_elapsed_proxy_time / NULLIF(t.tot_non_io_proxy, 0)) >= 5 THEN 'NON-IO elapsed candidate'
        ELSE 'LOW-TIER impact'
    END AS infra_tier,
    q.query_snippet
FROM q
CROSS JOIN t
ORDER BY pct_exec DESC NULLS LAST
LIMIT 400;




-- SAMPLE_OUTPUT_BEGIN
-- Sample output captured from database: vet_db (PostgreSQL 18.4, track_io_timing=on)
--
--        queryid        | calls |   total_exec_time    | pct_exec | io_timing_enabled | pct_non_io_elapsed_proxy | pct_measured_io_time | pct_temp_spill |        infra_tier        |                   query_snippet
-- ----------------------+-------+----------------------+----------+-------------------+--------------------------+----------------------+----------------+--------------------------+----------------------------------------------------
--   5096705549128301860 |     6 |             5156.901 |    26.62 | t                 |                    26.95 |                 2.76 |           0.00 | NON-IO elapsed candidate | CALL dba_metrics.sp_capture_operational_snapshot()
--  -4403266382112086212 |     1 |            2217.1348 |    11.45 | t                 |                    11.23 |                26.90 |          41.20 | TEMP-SPILL tier          | CREATE MATERIALIZED VIEW mv_order_stats AS SELECT cust_id, count(*) n FROM t_orders GROUP BY 1
-- SAMPLE_OUTPUT_END
