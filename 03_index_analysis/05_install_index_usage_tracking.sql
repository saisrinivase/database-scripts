/*
PostgreSQL DBA Script: Install Standalone Index Usage Tracking
Purpose: Install a complete reset-aware index usage history repository, capture procedures, and reporting views in one script.
Area: Index Analysis
Compatibility: PostgreSQL 15+ including self-managed PostgreSQL, Amazon RDS for PostgreSQL, and Aurora PostgreSQL.
Usage: Run once in each database to be tracked. The script creates schema dba_index_tracking and takes an initial baseline.
       Schedule: CALL dba_index_tracking.capture_index_usage('scheduled', NULL);
       Report:   SELECT * FROM dba_index_tracking.index_usage_current ORDER BY index_size_bytes DESC;
       Review:   SELECT * FROM dba_index_tracking.unused_index_review_candidates ORDER BY index_size_bytes DESC;
Sample Output: See SAMPLE_OUTPUT_BEGIN at the bottom.
Notes: Stateful installer. Requires CREATE privilege in the database. Index statistics are database-local.
       idx_scan counts index scan operations, not SQL executions. A zero counter is never sufficient evidence to drop an index.
       PostgreSQL 16+ exposes native last_idx_scan; PostgreSQL 15 last-use time is inferred as the end of the capture interval
       where idx_scan increased. Statistics resets and counter decreases invalidate the affected interval automatically.
       No view or procedure executes DROP INDEX. Always validate constraints, foreign-key workload, rare jobs, replicas,
       prepared plans, and representative EXPLAIN output before changing an index.
*/

CREATE SCHEMA IF NOT EXISTS dba_index_tracking;

CREATE TABLE IF NOT EXISTS dba_index_tracking.capture_run (
    run_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    captured_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    database_oid oid NOT NULL,
    database_name name NOT NULL,
    server_version_num integer NOT NULL,
    stats_reset timestamptz,
    capture_source text NOT NULL,
    notes text
);

CREATE TABLE IF NOT EXISTS dba_index_tracking.index_usage_snapshot (
    run_id bigint NOT NULL REFERENCES dba_index_tracking.capture_run(run_id) ON DELETE CASCADE,
    captured_at timestamptz NOT NULL,
    database_oid oid NOT NULL,
    database_name name NOT NULL,
    stats_reset timestamptz,
    index_oid oid NOT NULL,
    table_oid oid NOT NULL,
    schema_name name NOT NULL,
    table_name name NOT NULL,
    index_name name NOT NULL,
    index_owner name NOT NULL,
    access_method name NOT NULL,
    tablespace_name name,
    index_size_bytes bigint NOT NULL,
    table_total_size_bytes bigint NOT NULL,
    idx_scan bigint NOT NULL,
    idx_tup_read bigint NOT NULL,
    idx_tup_fetch bigint NOT NULL,
    native_last_idx_scan timestamptz,
    table_seq_scan bigint NOT NULL,
    table_idx_scan bigint NOT NULL,
    is_unique boolean NOT NULL,
    is_primary boolean NOT NULL,
    is_exclusion boolean NOT NULL,
    is_replica_identity boolean NOT NULL,
    is_valid boolean NOT NULL,
    is_ready boolean NOT NULL,
    is_live boolean NOT NULL,
    is_partial boolean NOT NULL,
    constraint_name name,
    constraint_type "char",
    index_definition text NOT NULL,
    predicate_definition text,
    PRIMARY KEY (run_id, index_oid)
);

CREATE INDEX IF NOT EXISTS index_usage_snapshot_identity_time_idx
    ON dba_index_tracking.index_usage_snapshot
    (database_oid, index_oid, captured_at);

CREATE INDEX IF NOT EXISTS capture_run_database_time_idx
    ON dba_index_tracking.capture_run
    (database_oid, captured_at);

CREATE OR REPLACE PROCEDURE dba_index_tracking.capture_index_usage(
    p_capture_source text DEFAULT 'manual',
    p_notes text DEFAULT NULL
)
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog, dba_index_tracking
AS $$
DECLARE
    v_run_id bigint;
    v_captured_at timestamptz := clock_timestamp();
    v_database_oid oid;
    v_database_name name := current_database();
    v_stats_reset timestamptz;
BEGIN
    PERFORM pg_stat_clear_snapshot();

    SELECT d.oid, s.stats_reset
    INTO v_database_oid, v_stats_reset
    FROM pg_database d
    LEFT JOIN pg_stat_database s ON s.datid = d.oid
    WHERE d.datname = current_database();

    INSERT INTO dba_index_tracking.capture_run (
        captured_at,
        database_oid,
        database_name,
        server_version_num,
        stats_reset,
        capture_source,
        notes
    )
    VALUES (
        v_captured_at,
        v_database_oid,
        v_database_name,
        current_setting('server_version_num')::integer,
        v_stats_reset,
        coalesce(nullif(btrim(p_capture_source), ''), 'manual'),
        p_notes
    )
    RETURNING run_id INTO v_run_id;

    INSERT INTO dba_index_tracking.index_usage_snapshot (
        run_id,
        captured_at,
        database_oid,
        database_name,
        stats_reset,
        index_oid,
        table_oid,
        schema_name,
        table_name,
        index_name,
        index_owner,
        access_method,
        tablespace_name,
        index_size_bytes,
        table_total_size_bytes,
        idx_scan,
        idx_tup_read,
        idx_tup_fetch,
        native_last_idx_scan,
        table_seq_scan,
        table_idx_scan,
        is_unique,
        is_primary,
        is_exclusion,
        is_replica_identity,
        is_valid,
        is_ready,
        is_live,
        is_partial,
        constraint_name,
        constraint_type,
        index_definition,
        predicate_definition
    )
    SELECT
        v_run_id,
        v_captured_at,
        v_database_oid,
        v_database_name,
        v_stats_reset,
        s.indexrelid,
        s.relid,
        s.schemaname,
        s.relname,
        s.indexrelname,
        pg_get_userbyid(index_class.relowner),
        am.amname,
        tablespace.spcname,
        pg_relation_size(s.indexrelid),
        pg_total_relation_size(s.relid),
        s.idx_scan,
        s.idx_tup_read,
        s.idx_tup_fetch,
        nullif(to_jsonb(s)->>'last_idx_scan', '')::timestamptz,
        coalesce(table_stats.seq_scan, 0),
        coalesce(table_stats.idx_scan, 0),
        i.indisunique,
        i.indisprimary,
        i.indisexclusion,
        i.indisreplident,
        i.indisvalid,
        i.indisready,
        i.indislive,
        i.indpred IS NOT NULL,
        backing_constraint.conname,
        backing_constraint.contype,
        pg_get_indexdef(s.indexrelid),
        pg_get_expr(i.indpred, i.indrelid)
    FROM pg_stat_user_indexes s
    JOIN pg_index i ON i.indexrelid = s.indexrelid
    JOIN pg_class index_class ON index_class.oid = s.indexrelid
    JOIN pg_am am ON am.oid = index_class.relam
    LEFT JOIN pg_tablespace tablespace ON tablespace.oid = index_class.reltablespace
    LEFT JOIN pg_stat_user_tables table_stats ON table_stats.relid = s.relid
    LEFT JOIN LATERAL (
        SELECT c.conname, c.contype
        FROM pg_constraint c
        WHERE c.conindid = s.indexrelid
        ORDER BY c.oid
        LIMIT 1
    ) backing_constraint ON true
    WHERE s.schemaname <> 'dba_index_tracking';
END;
$$;

CREATE OR REPLACE PROCEDURE dba_index_tracking.purge_index_usage_history(
    p_keep_days integer DEFAULT 400
)
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog, dba_index_tracking
AS $$
BEGIN
    IF p_keep_days < 30 THEN
        RAISE EXCEPTION 'Retention must be at least 30 days so rare index usage remains observable';
    END IF;

    DELETE FROM dba_index_tracking.capture_run
    WHERE captured_at < clock_timestamp() - make_interval(days => p_keep_days);
END;
$$;

CREATE OR REPLACE VIEW dba_index_tracking.index_usage_delta AS
WITH ordered AS (
    SELECT
        s.*,
        lag(s.captured_at) OVER identity_window AS previous_captured_at,
        lag(s.stats_reset) OVER identity_window AS previous_stats_reset,
        lag(s.idx_scan) OVER identity_window AS previous_idx_scan,
        lag(s.idx_tup_read) OVER identity_window AS previous_idx_tup_read,
        lag(s.idx_tup_fetch) OVER identity_window AS previous_idx_tup_fetch,
        lag(s.index_definition) OVER identity_window AS previous_index_definition
    FROM dba_index_tracking.index_usage_snapshot s
    WINDOW identity_window AS (
        PARTITION BY s.database_oid, s.index_oid
        ORDER BY s.captured_at, s.run_id
    )
)
SELECT
    run_id,
    captured_at,
    previous_captured_at,
    database_oid,
    database_name,
    stats_reset,
    previous_stats_reset,
    index_oid,
    table_oid,
    schema_name,
    table_name,
    index_name,
    index_owner,
    access_method,
    index_size_bytes,
    table_total_size_bytes,
    idx_scan,
    idx_tup_read,
    idx_tup_fetch,
    native_last_idx_scan,
    CASE
        WHEN previous_idx_scan IS NULL THEN NULL
        WHEN stats_reset IS DISTINCT FROM previous_stats_reset THEN NULL
        WHEN index_definition IS DISTINCT FROM previous_index_definition THEN NULL
        WHEN idx_scan < previous_idx_scan THEN NULL
        ELSE idx_scan - previous_idx_scan
    END AS delta_idx_scan,
    CASE
        WHEN previous_idx_tup_read IS NULL THEN NULL
        WHEN stats_reset IS DISTINCT FROM previous_stats_reset THEN NULL
        WHEN index_definition IS DISTINCT FROM previous_index_definition THEN NULL
        WHEN idx_tup_read < previous_idx_tup_read THEN NULL
        ELSE idx_tup_read - previous_idx_tup_read
    END AS delta_idx_tup_read,
    CASE
        WHEN previous_idx_tup_fetch IS NULL THEN NULL
        WHEN stats_reset IS DISTINCT FROM previous_stats_reset THEN NULL
        WHEN index_definition IS DISTINCT FROM previous_index_definition THEN NULL
        WHEN idx_tup_fetch < previous_idx_tup_fetch THEN NULL
        ELSE idx_tup_fetch - previous_idx_tup_fetch
    END AS delta_idx_tup_fetch,
    CASE
        WHEN previous_idx_scan IS NULL THEN 'FIRST_OBSERVATION'
        WHEN stats_reset IS DISTINCT FROM previous_stats_reset THEN 'STATS_RESET_CHANGED'
        WHEN index_definition IS DISTINCT FROM previous_index_definition THEN 'INDEX_REDEFINED_OR_OID_REUSED'
        WHEN idx_scan < previous_idx_scan
          OR idx_tup_read < previous_idx_tup_read
          OR idx_tup_fetch < previous_idx_tup_fetch THEN 'COUNTER_DECREASE_DETECTED'
        ELSE 'VALID_INTERVAL'
    END AS interval_quality,
    is_unique,
    is_primary,
    is_exclusion,
    is_replica_identity,
    is_valid,
    is_ready,
    is_live,
    is_partial,
    constraint_name,
    constraint_type,
    index_definition,
    predicate_definition
FROM ordered;

CREATE OR REPLACE VIEW dba_index_tracking.index_usage_current AS
WITH latest AS (
    SELECT DISTINCT ON (s.database_oid, s.index_oid, s.index_definition)
        s.*
    FROM dba_index_tracking.index_usage_snapshot s
    ORDER BY s.database_oid, s.index_oid, s.index_definition, s.captured_at DESC, s.run_id DESC
),
history AS (
    SELECT
        d.database_oid,
        d.index_oid,
        d.index_definition,
        min(d.captured_at) AS first_observed_at,
        max(d.captured_at) AS last_observed_at,
        count(*) AS snapshot_count,
        count(*) FILTER (WHERE d.interval_quality = 'VALID_INTERVAL') AS valid_interval_count,
        count(*) FILTER (WHERE d.interval_quality NOT IN ('VALID_INTERVAL', 'FIRST_OBSERVATION')) AS invalid_interval_count,
        coalesce(sum(d.delta_idx_scan) FILTER (WHERE d.interval_quality = 'VALID_INTERVAL'), 0) AS observed_idx_scan_delta,
        max(d.captured_at) FILTER (
            WHERE d.interval_quality = 'VALID_INTERVAL'
              AND d.delta_idx_scan > 0
        ) AS inferred_last_used_at,
        max(d.native_last_idx_scan) AS native_last_used_at
    FROM dba_index_tracking.index_usage_delta d
    GROUP BY d.database_oid, d.index_oid, d.index_definition
),
catalog_now AS (
    SELECT
        indexrelid,
        schemaname,
        indexrelname,
        pg_get_indexdef(indexrelid) AS index_definition
    FROM pg_stat_user_indexes
)
SELECT
    l.database_name,
    l.schema_name,
    l.table_name,
    l.index_name,
    l.index_owner,
    l.index_oid,
    l.table_oid,
    l.access_method,
    l.tablespace_name,
    l.index_size_bytes,
    pg_size_pretty(l.index_size_bytes) AS index_size_pretty,
    l.table_total_size_bytes,
    pg_size_pretty(l.table_total_size_bytes) AS table_total_size_pretty,
    l.idx_scan AS current_idx_scan,
    l.idx_tup_read AS current_idx_tup_read,
    l.idx_tup_fetch AS current_idx_tup_fetch,
    h.observed_idx_scan_delta,
    greatest(h.native_last_used_at, h.inferred_last_used_at) AS last_used_at,
    CASE
        WHEN h.native_last_used_at IS NOT NULL THEN 'NATIVE_LAST_IDX_SCAN'
        WHEN h.inferred_last_used_at IS NOT NULL THEN 'INFERRED_INTERVAL_END'
        ELSE 'NO_USE_OBSERVED_IN_CAPTURE_HISTORY'
    END AS last_used_accuracy,
    h.first_observed_at,
    h.last_observed_at,
    h.snapshot_count,
    h.valid_interval_count,
    h.invalid_interval_count,
    round(extract(epoch FROM (h.last_observed_at - h.first_observed_at))::numeric / 86400, 2) AS observation_days,
    catalog_now.indexrelid IS NOT NULL AS currently_present,
    CASE
        WHEN catalog_now.indexrelid IS NULL THEN 'DROPPED_OR_NOT_VISIBLE'
        WHEN NOT l.is_valid OR NOT l.is_ready OR NOT l.is_live THEN 'INDEX_STATE_REQUIRES_REVIEW'
        WHEN h.observed_idx_scan_delta > 0 THEN 'USED_DURING_OBSERVATION_WINDOW'
        WHEN l.idx_scan > 0 THEN 'USED_BEFORE_OR_OUTSIDE_OBSERVATION_WINDOW'
        ELSE 'NO_USE_OBSERVED'
    END AS usage_status,
    CASE
        WHEN l.is_primary THEN 'PRIMARY_KEY_INDEX'
        WHEN l.constraint_name IS NOT NULL THEN 'CONSTRAINT_BACKING_INDEX'
        WHEN l.is_unique THEN 'UNIQUE_INDEX'
        WHEN l.is_exclusion THEN 'EXCLUSION_INDEX'
        WHEN l.is_replica_identity THEN 'REPLICA_IDENTITY_INDEX'
        ELSE NULL
    END AS protected_reason,
    l.is_unique,
    l.is_primary,
    l.is_exclusion,
    l.is_replica_identity,
    l.is_valid,
    l.is_ready,
    l.is_live,
    l.is_partial,
    l.constraint_name,
    l.constraint_type,
    l.table_seq_scan,
    l.table_idx_scan,
    l.index_definition,
    l.predicate_definition,
    CASE
        WHEN catalog_now.indexrelid IS NULL THEN 'Historical row only; the index is no longer visible in this database.'
        WHEN l.is_primary OR l.constraint_name IS NOT NULL OR l.is_unique OR l.is_exclusion OR l.is_replica_identity
            THEN 'Protected index. Usage counters are not permission to drop it.'
        WHEN h.invalid_interval_count > 0
            THEN 'Some intervals are invalid because of reset, recreation, or counter decrease; extend clean observation history.'
        WHEN h.snapshot_count < 2
            THEN 'Capture at least one more snapshot after representative workload.'
        WHEN h.observed_idx_scan_delta = 0
            THEN 'No scans were observed between valid snapshots; continue through monthly/quarterly jobs and validate plans before action.'
        ELSE 'Usage observed; retain unless a separate duplicate/redundancy analysis proves otherwise.'
    END AS review_guidance
FROM latest l
JOIN history h
  ON h.database_oid = l.database_oid
 AND h.index_oid = l.index_oid
 AND h.index_definition = l.index_definition
LEFT JOIN catalog_now
  ON catalog_now.indexrelid = l.index_oid
 AND catalog_now.schemaname = l.schema_name
 AND catalog_now.indexrelname = l.index_name
 AND catalog_now.index_definition = l.index_definition;

CREATE OR REPLACE VIEW dba_index_tracking.unused_index_review_candidates AS
SELECT
    database_name,
    schema_name,
    table_name,
    index_name,
    index_owner,
    index_oid,
    access_method,
    index_size_bytes,
    index_size_pretty,
    current_idx_scan,
    observed_idx_scan_delta,
    last_used_at,
    last_used_accuracy,
    first_observed_at,
    last_observed_at,
    snapshot_count,
    valid_interval_count,
    invalid_interval_count,
    observation_days,
    usage_status,
    is_partial,
    index_definition,
    predicate_definition,
    'REVIEW_ONLY'::text AS decision_status,
    'No valid scan increase was observed for at least 30 days; this is not proof that the index is unnecessary.'::text AS candidate_reason,
    'Validate rare jobs, foreign-key workload, replicas, constraints, prepared plans, and representative EXPLAIN plans before any index change.'::text AS required_validation
FROM dba_index_tracking.index_usage_current
WHERE currently_present
  AND protected_reason IS NULL
  AND is_valid
  AND is_ready
  AND is_live
  AND snapshot_count >= 2
  AND valid_interval_count >= 1
  AND invalid_interval_count = 0
  AND observation_days >= 30
  AND observed_idx_scan_delta = 0;

CALL dba_index_tracking.capture_index_usage(
    'installer_baseline',
    'Initial baseline captured by 05_install_index_usage_tracking.sql'
);

SELECT
    'step_01_schema' AS setup_step,
    'dba_index_tracking' AS object_name,
    CASE WHEN to_regnamespace('dba_index_tracking') IS NOT NULL THEN 'READY' ELSE 'FAILED' END AS status,
    'Dedicated schema for index usage history.' AS purpose,
    'Grant only approved monitoring roles access.' AS next_action;

SELECT
    'step_02_objects' AS setup_step,
    object_name,
    CASE
        WHEN object_kind = 'table' AND to_regclass(object_name) IS NOT NULL THEN 'READY'
        WHEN object_kind = 'view' AND to_regclass(object_name) IS NOT NULL THEN 'READY'
        WHEN object_kind = 'procedure' AND to_regprocedure(object_name) IS NOT NULL THEN 'READY'
        ELSE 'MISSING'
    END AS status,
    purpose,
    next_action
FROM (VALUES
    ('table', 'dba_index_tracking.capture_run', 'Capture metadata and reset timestamps.', 'Retain enough history to include rare workload cycles.'),
    ('table', 'dba_index_tracking.index_usage_snapshot', 'Per-index cumulative counter snapshots.', 'Do not interpret one snapshot as last-use history.'),
    ('procedure', 'dba_index_tracking.capture_index_usage(text,text)', 'Capture current index counters and definitions.', 'Schedule hourly or daily using pg_cron or an external scheduler.'),
    ('procedure', 'dba_index_tracking.purge_index_usage_history(integer)', 'Purge history with a minimum 30-day guardrail.', 'Choose retention longer than monthly and quarterly jobs.'),
    ('view', 'dba_index_tracking.index_usage_delta', 'Reset-aware counter deltas between snapshots.', 'Use only rows with interval_quality = VALID_INTERVAL.'),
    ('view', 'dba_index_tracking.index_usage_current', 'Current lifecycle, last-use evidence, protection, and accuracy.', 'Start investigation from this view.'),
    ('view', 'dba_index_tracking.unused_index_review_candidates', 'Unprotected indexes with no observed use after 30 clean days.', 'Review only; never automate DROP INDEX from this view.')
) AS objects(object_kind, object_name, purpose, next_action)
ORDER BY object_kind, object_name;

SELECT
    'step_03_initial_capture' AS setup_step,
    max(run_id) AS run_id,
    max(captured_at) AS captured_at,
    max(database_name) AS database_name,
    max(stats_reset) AS stats_reset,
    count(*) AS captured_indexes,
    'Run another capture after representative workload; deltas require at least two snapshots.' AS next_action
FROM dba_index_tracking.index_usage_snapshot
WHERE run_id = (SELECT max(run_id) FROM dba_index_tracking.capture_run);

SELECT
    'step_04_current_report' AS setup_step,
    schema_name,
    table_name,
    index_name,
    index_size_pretty,
    current_idx_scan,
    observed_idx_scan_delta,
    last_used_at,
    last_used_accuracy,
    usage_status,
    protected_reason,
    review_guidance
FROM dba_index_tracking.index_usage_current
ORDER BY index_size_bytes DESC
LIMIT 20;

SELECT
    'step_05_scheduler_command' AS setup_step,
    'CALL dba_index_tracking.capture_index_usage(''scheduled'', NULL);' AS command_to_schedule,
    'Run hourly or daily in every database being tracked. PostgreSQL index statistics are database-local.' AS purpose;

SELECT
    'step_06_optional_read_only_grants' AS setup_step,
    'GRANT USAGE ON SCHEMA dba_index_tracking TO <monitoring_role>; GRANT SELECT ON ALL TABLES IN SCHEMA dba_index_tracking TO <monitoring_role>;' AS grant_template,
    'Replace <monitoring_role> and review with your security team before execution.' AS purpose;

-- SAMPLE_OUTPUT_BEGIN
-- setup_step             | object_name                                      | status | purpose
-- -----------------------+--------------------------------------------------+--------+---------------------------------------------
-- step_01_schema         | dba_index_tracking                               | READY  | Dedicated schema for index usage history.
-- step_02_objects        | dba_index_tracking.capture_run                   | READY  | Capture metadata and reset timestamps.
-- step_02_objects        | dba_index_tracking.index_usage_snapshot          | READY  | Per-index cumulative counter snapshots.
-- step_02_objects        | dba_index_tracking.index_usage_current           | READY  | Current lifecycle and last-use evidence.
--
-- setup_step             | run_id | database_name | captured_indexes | next_action
-- -----------------------+--------+---------------+------------------+---------------------------------------------
-- step_03_initial_capture| 1      | appdb         | 42               | Run another capture after workload.
--
-- schema_name | table_name | index_name       | last_used_at | last_used_accuracy | usage_status                  | protected_reason
-- ------------+------------+------------------+--------------+--------------------+-------------------------------+-------------------
-- public      | orders     | orders_pkey      | NULL         | NO_USE_OBSERVED... | NO_USE_OBSERVED               | PRIMARY_KEY_INDEX
-- public      | orders     | idx_orders_status| 2026-11-23   | NATIVE_LAST_IDX... | USED_DURING_OBSERVATION_WINDOW| NULL
-- SAMPLE_OUTPUT_END
