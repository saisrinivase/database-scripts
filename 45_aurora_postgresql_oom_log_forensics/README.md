# 45 - Aurora PostgreSQL OOM log forensics

Upload (or point the CLI at) Aurora PostgreSQL log files and get back every
out-of-memory incident, who died, what it was doing, which protocol step it
was in, how bad the outage was, and what to do about it. Standard library
only, Python 3.10+.

## What it detects

| Signature in the log | Reported as |
| --- | --- |
| `server process (PID n) was terminated by signal 9: Killed` (also checkpointer, parallel worker, logical replication worker ...) | Linux OOM killer -> full engine restart |
| `ERROR/FATAL/PANIC: out of memory` + `Failed on request of size N in memory context "X"` and the stderr `TopMemoryContext ... Grand total` dump that precedes it | Backend allocation failure (this is also what Aurora memory management raises when it cancels a transaction) |
| `out of shared memory` | Lock table exhausted |
| `could not resize shared memory segment ... No space left on device` | Dynamic shared memory (parallel query) exhausted |
| `could not fork new process for connection: Cannot allocate memory` | Host memory exhausted at fork |
| `killed by the OS due to excessive memory consumption` | RDS event text pasted alongside logs |

Primary events closer than `--incident-gap-seconds` (default 120) are one
incident. For every incident the tool re-reads the surrounding window and
builds:

* **Victim** - PID, user@database, client, process type, parallel leader PID,
  the statement from `Failed process was running` / `STATEMENT`.
* **Phase at death** - parse, bind or execute. `duration:` lines are written
  when a step finishes, so the last step logged for the PID tells you the step
  that completed; the process died in the next one. A victim whose last line is
  `parse` with no `bind` died while **planning**, not executing. That is the
  pattern behind "the query rebooted the writer within a minute and was only
  in bind": a generic plan over hundreds of partitions, a giant `IN` list or a
  many-join statement blew up `MessageContext` before a single row was read.
  Requires `log_min_duration_statement = 0` or `log_statement = 'all'`; the
  report says so when the evidence is missing.
* **Memory dump classification** - contexts aggregated by name and bucketed
  (planning, relcache/plan cache, hash join/aggregate, sort, execution,
  transaction/triggers, logical replication, maintenance, JIT ...) with the
  share of the grand total, e.g. `93% MessageContext [planning]`.
* **Blast radius** - sessions terminated by the postmaster, connections
  rejected with "database system is in recovery mode", redo duration and
  seconds until "ready to accept connections".
* **Pressure in the lookback window** - distinct backends, connections
  authorised/rejected, temp files and bytes (with the spilling statements),
  slowest parse/bind/execute steps, oversized bind parameter payloads,
  autovacuum runs, earlier out-of-memory errors.
* **Ranked causes** with the evidence line for each, and **Aurora-specific
  recommendations** (rds.enable_memory_management / rds.memory_allocation_guard,
  shared_buffers at 75% of instance memory, plan_cache_mode and pgJDBC
  prepareThreshold, apg_plan_mgmt, aurora_stat_memctx_usage(), RDS Proxy,
  Enhanced Monitoring per-PID RSS, Performance Insights).

## Inputs

* `postgresql.log.*` text from the console, `aws rds download-db-log-file-portion`,
  or CloudWatch S3 exports (`%t:%r:%u@%d:[%p]:` prefix; community prefixes also work)
* `csvlog` files
* CloudWatch Logs JSON (`get-log-events`, `filter-log-events`, Logs Insights export)
  and Logs Insights CSV; the log stream name becomes the instance label
* `.gz` files, `.zip` bundles and directories; several files are analysed as one timeline

Aurora log lines do not carry the instance identifier, so pass `--instance`
(or fill in the form field) when the files come from the console.

## Usage

```powershell
cd 45_aurora_postgresql_oom_log_forensics

# CLI
python -m aurora_oom_finder analyze samples\aurora_postgresql_oom_sample.log --instance prod-aurora-writer
python -m aurora_oom_finder analyze C:\logs\writer\ --format html --output oom-report.html
python -m aurora_oom_finder analyze cw-export.json --format json --fail-on-incident   # exit 2 when something is found

# Browser upload (loopback only unless --host is given; uploads stay in memory)
python -m aurora_oom_finder serve --port 8080
# then open http://localhost:8080  (keep the terminal open; Ctrl+C stops the server)
curl -F logs=@postgresql.log.2024-03-12-09.gz -F instance=prod-writer -F format=json http://localhost:8080/analyze

# Optional install
python -m pip install .
aurora-oom-finder analyze ...
```

Options: `--lookback-minutes` (default 10), `--incident-gap-seconds` (default 120), `--format text|json|html`.

If the browser says "connection refused", the `serve` command is not running: start it in a terminal and leave that window open. On corporate laptops use `http://localhost:8080` rather than `http://127.0.0.1:8080`; proxy bypass lists frequently cover one spelling and not the other.

## Reading the result

A typical bind-phase kill looks like this in the text report:

```
Incident #1  [CRITICAL / confidence high]  Linux OOM killer (SIGKILL) -> full engine restart
  09:10:41: OOM killer SIGKILLed client backend PID 23145 (app_user@orders) while in bind; engine restarted; 3 sessions terminated, back after 31.0s.
    Phase at death : bind (confidence high), 43.0s after last logged activity
      The last completed step for PID 23145 was 'parse' (0.455 ms) and no 'bind' completion was logged before it died.
  Probable causes (ranked)
    1. [high] Planning-time memory blow-up at Bind (statement never reached execution)
```

Two cautions that the report repeats on purpose:

* The OOM killer picks the process with the largest RSS, and RSS counts the
  shared buffers a process has touched. A checkpointer or an old backend is
  often the victim while the pressure came from everything else. Confirm with
  Enhanced Monitoring (per-PID RSS) and CloudWatch FreeableMemory/SwapUsage
  for the same minute before blaming the victim's statement.
* `out of memory` errors on current Aurora minors are usually Aurora memory
  management cancelling the allocating transaction (rds.enable_memory_management,
  default on from 12.17 / 13.13 / 14.10 / 15.5). That is the feature working;
  the fix is still the memory consumer named in the dump.

## Tests

```powershell
python -m unittest discover -s tests -v
```
