# Aurora PostgreSQL OOM log forensics

Local Python 3.10+ tool for uploading or analyzing PostgreSQL text/CSV/JSON logs, CloudWatch JSON/CSV exports, gzip files and ZIP bundles. No database or AWS connection is required.

```sh
python -m aurora_oom_finder serve --port 8095
python -m aurora_oom_finder analyze samples/aurora_postgresql_oom_sample.log --format html --output report.html
python -m unittest discover -s tests
```

Open http://localhost:8095 to upload logs. The report leads with a concise conclusion, supporting evidence and one next action; expand investigation details for full SQL, process associations, memory contexts and recovery evidence.

SQL text is retained up to **1,000,000 Unicode characters per query**. Longer queries are explicitly marked truncated with their original character count. Input files are unchanged. Captured SQL may contain sensitive values.

An allocation error identifies a failure, not necessarily host-wide OOM. SIGKILL alone does not prove the OOM killer acted. Missing protocol completion records do not prove the active phase. Direct failure SQL and earlier query candidates are labeled separately. Context names, elapsed durations and spill bytes do not prove which query exhausted host memory. AWS/OS memory telemetry and session-linked process evidence are needed when the logs cannot establish causality. Absent or upstream-truncated SQL cannot be reconstructed.

CloudWatch streams are isolated. For plain files, keep one instance per upload; instance identity and PID reuse cannot always be resolved from an incomplete export. Synthetic tests are regression evidence, not production accuracy certification.

## Bind investigation

Explicit Bind parameter-count/format errors and portal-parameter error contexts are reported separately, even without an OOM incident. Named Parse SQL is recovered only with a matching stream, PID, session ID and statement name; absent identity means no cross-record recovery. JSON includes the recent protocol timeline. Completed Bind durations and missing completions are not classified as Bind failures. Bind processing can include planning; this does not prove which sub-operation allocated memory or caused a restart.


## Reader incident evidence correlation (0.2.0 preview)

The existing log-first engine remains the foundation. In the local upload form, select the affected reader's logs and optionally supply the exact AWS Support window, Enhanced Monitoring JSON export, or an existing pgHealth native query/plan snapshot. No AWS credentials or live database connection are required. Use only an approved local workstation and one instance per plain-text upload. The default server is loopback-only; do not expose it over a network. Reports may include full SQL, bind values, and identifiers: do not commit, share, or upload production data.

The equivalent CLI is:

```sh
python -m aurora_oom_finder analyze /secure/path/reader-logs.zip \
  --instance READER_DB_INSTANCE_ID \
  --support-start 2026-01-01T10:00:00Z --support-end 2026-01-01T10:30:00Z \
  --format html --output /secure/path/reader-incident.html
```

Add `--enhanced-monitoring /secure/path/em.json --resource-id DB_RESOURCE_ID` for a complete existing AWS CLI filter-log-events export from the RDSOSMetrics group (stream is the immutable DbiResourceId). For PostgreSQL CloudWatch exports with stream identities, also provide `--log-stream EXACT_POSTGRESQL_STREAM` to permit cross-source matching. Plain logs have no verifiable instance identity; the supplied reader label is an operator assertion. An optional `--native-peaks /secure/path/snapshot.json` accepts the pgHealth Insights history.py LIVE snapshot format for the same labeled reader, provided all identity fields and capture times agree and the snapshot predates the first incident marker. Keep original inputs outside Git. CLI output files are created privately and cannot overwrite existing files.

The tool reports independently:
- Structured SQLSTATE 53200 or recognized primary allocation errors; OOM alone is not evidence of host exhaustion.
- Terminated process / parallel leader, explicitly associated SQL, earlier candidates, memory-context observations and recovery markers. Postmaster identity is not the victim's. Stale, differently scoped or distant attachments/dumps are not joined. Unprefixed dumps remain low-confidence proximity evidence with no fabricated PID.
- The AWS Support time window is an operator-supplied filter for relevance, not proof of causality. Existing incidents outside the selected window are retained and labeled.
- Up to 20 process RSS observations from matching reader samples within five minutes before the first marker. RSS includes shared pages; no sums, no query-level memory claims, no post-restart samples used as pre-incident evidence. A PID match does not establish session identity.
- Historical native Aurora query/plan peak memory records. High-water marks are cumulative and cannot establish which execution or time produced the peak. Query ID overlap is only a candidate, not an identity or causal proof.
- Evidence gaps are explicit. No detected OOM is not a PASS or proof of database health.

Thresholds (five-second error attachment, five-minute pre-incident RSS window) are conservative initial heuristics, not measured sensitivity/precision. Test on sanitized known incidents and negative controls using `python -m unittest discover -s tests`. 60-second Enhanced Monitoring may entirely miss an abrupt spike. This preview does not promise exact causal-query recovery when logs or telemetry lack sufficient evidence.

References: https://www.postgresql.org/docs/17/errcodes-appendix.html ; https://www.postgresql.org/docs/17/runtime-config-logging.html ; https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/USER_Monitoring.OS.CloudWatchLogs.html ; https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/USER_Monitoring-Available-OS-Metrics.html ; https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/AuroraPostgreSQL.Monitoring.Query.Plans.html
