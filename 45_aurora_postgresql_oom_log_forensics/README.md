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
