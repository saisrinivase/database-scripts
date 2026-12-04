/*
PostgreSQL DBA Script: DR RTO RPO Replication Evidence
Purpose: Produce DR evidence for RPO/RTO discussions from replication and replay state.
Area: Backup, Restore, PITR, and DR
Usage: Run on both primary and standby and compare outputs. Safe for pgAdmin and psql.
Sample Output: See SAMPLE_OUTPUT_BEGIN block at the bottom for a representative result shape.
Notes: Read-only diagnostic. On a standby, replay_lag_seconds grows when the primary is idle
       (nothing to replay) without indicating data-loss risk; corroborate with the
       receive/replay LSN gap. On the primary, NULL lag columns mean no recent lag
       measurement is available, not zero lag.
*/
SELECT
    'standby' AS node_role,
    current_database() AS database_name,
    NULL::text AS application_name,
    NULL::inet AS client_addr,
    NULL::text AS state,
    NULL::text AS sync_state,
    pg_last_wal_receive_lsn() AS sent_lsn,
    NULL::pg_lsn AS write_lsn,
    NULL::pg_lsn AS flush_lsn,
    pg_last_wal_replay_lsn() AS replay_lsn,
    pg_wal_lsn_diff(pg_last_wal_receive_lsn(), pg_last_wal_replay_lsn()) AS send_replay_gap_bytes,
    round(extract(epoch FROM (clock_timestamp() - pg_last_xact_replay_timestamp()))::numeric, 2) AS replay_lag_seconds,
    NULL::numeric AS write_lag_seconds,
    NULL::numeric AS flush_lag_seconds,
    CASE
        WHEN pg_last_xact_replay_timestamp() IS NULL THEN 'NO_REPLAY_EVIDENCE'
        WHEN clock_timestamp() - pg_last_xact_replay_timestamp() > interval '60 seconds' THEN 'RPO_RISK_GT_60S'
        ELSE 'RPO_OK_LE_60S'
    END AS rpo_status
WHERE pg_is_in_recovery()

UNION ALL

SELECT
    'primary' AS node_role,
    current_database() AS database_name,
    application_name,
    client_addr,
    state,
    sync_state,
    sent_lsn,
    write_lsn,
    flush_lsn,
    replay_lsn,
    pg_wal_lsn_diff(sent_lsn, replay_lsn) AS send_replay_gap_bytes,
    extract(epoch FROM replay_lag)::numeric(18,2) AS replay_lag_seconds,
    extract(epoch FROM write_lag)::numeric(18,2) AS write_lag_seconds,
    extract(epoch FROM flush_lag)::numeric(18,2) AS flush_lag_seconds,
    CASE
        WHEN state <> 'streaming' THEN 'NOT_STREAMING'
        WHEN replay_lag IS NULL THEN 'NO_RECENT_LAG_MEASUREMENT'
        WHEN extract(epoch FROM replay_lag) > 60 THEN 'RPO_RISK_GT_60S'
        ELSE 'RPO_OK_LE_60S'
    END AS rpo_status
FROM pg_stat_replication
WHERE NOT pg_is_in_recovery()
ORDER BY replay_lag_seconds DESC NULLS LAST, send_replay_gap_bytes DESC NULLS LAST;

-- SAMPLE_OUTPUT_BEGIN
-- node_role | database_name | application_name | client_addr | state | sync_state | sent_lsn | write_lsn | flush_lsn | replay_lsn | send_replay_gap_bytes | replay_lag_seconds | rpo_status
-- ----------+---------------+------------------+-------------+-------+------------+----------+-----------+-----------+------------+-----------------------+--------------------+------------
-- (0 rows)
-- SAMPLE_OUTPUT_END
