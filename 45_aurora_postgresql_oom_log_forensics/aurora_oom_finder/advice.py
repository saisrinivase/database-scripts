"""Aurora PostgreSQL specific remediation guidance for a diagnosed incident."""

from __future__ import annotations


def _rec(priority: str, title: str, detail: str) -> dict:
    return {"priority": priority, "title": title, "detail": detail}


def recommend(incident: dict, engine_hint: str) -> list[dict]:
    kind = incident["kind"]
    victim = incident["victim"]
    memory = incident.get("memory") or {}
    pressure = incident["pressure"]
    phase = victim.get("phase_at_death", {}).get("phase", "unknown")
    bind_phase = False  # Protocol completion logs alone do not prove a planning failure.
    dominant = memory.get("dominant_category")
    recs: list[dict] = []

    recs.append(_rec(
        "P1", "Pin the minute on the AWS side before changing anything",
        f"Pull CloudWatch FreeableMemory and SwapUsage for the writer/reader at {incident['started_at']} (1-minute granularity), "
        "Enhanced Monitoring OS process list for per-PID RSS, and Performance Insights top SQL for the same minute. "
        f"The log names PID {victim.get('pid')} as the victim; Enhanced Monitoring shows whether it was also the largest consumer."))

    if bind_phase or dominant == "planning":
        recs.append(_rec(
            "P1", "Test the planner-memory hypothesis in an isolated environment",
            "The dump suggests planner-associated memory, but does not establish the exact failure phase. Reproduce only on a disposable system with representative values and a memory budget: "
            "EXPLAIN (SUMMARY ON) <statement> and compare Planning Time under SET plan_cache_mode = force_custom_plan vs force_generic_plan. "
            "Count partitions the statement can touch (SELECT count(*) FROM pg_inherits WHERE inhparent = '<table>'::regclass); a generic plan carries "
            "every partition and planning memory grows with partitions x joins. Watch it live with SELECT * FROM aurora_stat_memctx_usage() WHERE pid = <pid> "
            "and look for MessageContext / CachedPlan growth."))
        recs.append(_rec(
            "P1", "Compare custom and generic plans before changing prepared-statement settings",
            "pgJDBC promotes to a server-side prepared statement after prepareThreshold=5 executions and PostgreSQL may then choose a generic plan "
            "depending on plan cost and parameter sensitivity. In an isolated session compare plan_cache_mode=force_custom_plan with force_generic_plan; measure memory, planning time and result equivalence. Do not apply role-wide changes from this log alone; restore the baseline after the test."))
        recs.append(_rec(
            "P2", "Shrink the planner search space for the offending statement",
            "Lower the number of joined relations the planner enumerates (from_collapse_limit / join_collapse_limit at session level), replace giant IN (...) "
            "lists with = ANY($1::type[]) or a VALUES/temp-table join, make sure the partition key predicate uses the bound parameter directly (no casts/functions), "
            "and archive partitions that are never queried. If the plan is stable, capture and approve it with apg_plan_mgmt so each session stops re-planning."))
        if pressure.get("large_bind_parameter_sets"):
            recs.append(_rec(
                "P2", "Cut the size of bind parameter payloads",
                "Parameter text is copied into MessageContext at Bind. Stream large jsonb/bytea/text values through smaller batches or COPY instead of multi-megabyte parameters."))

    if kind == "rds_event" or (kind == "process_sigkill" and incident.get("oom_corroborated")):
        recs.append(_rec(
            "P1", "Make sure Aurora memory management is active so the next spike fails one statement instead of the whole writer",
            "On Aurora PostgreSQL 12.17 / 13.13 / 14.10 / 15.5 and later rds.enable_memory_management defaults to on and cancels the allocating transaction "
            "with 'out of memory' under critical pressure; older minors use rds.memory_allocation_guard (default off). It is not supported on db.t3.medium. "
            "If the OOM killer still fired, confirm the parameter is on in the cluster parameter group and that the engine minor is current."))
        recs.append(_rec(
            "P2", "Review the shared_buffers / connection memory split",
            "Aurora defaults shared_buffers to 75% of instance memory ({DBInstanceClassMemory*3/4}); everything else (backends, work_mem, planner, relcache) "
            f"shares the remaining 25%. With {pressure.get('distinct_backend_pids_before_incident')} backends active before the kill, estimate per-backend RSS from "
            "Enhanced Monitoring and either reduce shared_buffers (e.g. towards 50-60%, then watch BufferCacheHitRatio) or move to a larger class / higher Serverless v2 max ACU."))

    if dominant == "relcache_plancache" or (memory.get("index_info_contexts", 0) > 500):
        recs.append(_rec(
            "P1", "Recycle long-lived connections and reduce catalog footprint per session",
            f"One backend cached {memory.get('index_info_contexts')} index entries and {memory.get('cached_plans')} plans. Relcache never shrinks, so pooled sessions "
            "that touch thousands of partitions keep growing. Set a server connection lifetime in RDS Proxy / PgBouncer (server_lifetime), set idle_session_timeout, "
            "and reduce the number of distinct relations a session touches (fewer partitions, avoid per-tenant table sets)."))

    if dominant == "hash_join_aggregate" or (pressure.get("temp_bytes", 0) >= 1 << 30):
        recs.append(_rec(
            "P1", "Fix the row estimates behind the hash/sort nodes, then right-size work_mem",
            "The dump or spill volume suggests reviewing hash/sort memory, but does not prove bad estimates. On an isolated system inspect an actual plan before testing statistics changes on the "
            "join/aggregate columns, add extended statistics for correlated predicates, and cap per-query memory with work_mem x hash_mem_multiplier x "
            "(max_parallel_workers_per_gather + 1) per node. Set work_mem per role or per statement rather than cluster-wide."))

    if victim.get("leader_pid") or kind == "dynamic_shared_memory":
        recs.append(_rec(
            "P2", "Limit parallel workers for memory-heavy statements",
            "Parallel workers can increase per-node memory while sharing some dynamic shared-memory structures. Lower max_parallel_workers_per_gather for the role or add "
            "ALTER TABLE ... SET (parallel_workers = 0) on the hot table, then re-check planning cost."))

    if dominant == "transaction_triggers":
        recs.append(_rec(
            "P1", "Break up bulk DML with deferred FK/trigger checks",
            "AfterTriggerEvents queues one entry per row until commit. Commit in batches, use NOT DEFERRABLE constraints where possible, or load with COPY into a staging table."))

    if dominant == "logical_replication":
        recs.append(_rec(
            "P1", "Bound logical decoding memory",
            "Set logical_decoding_work_mem so large transactions spill to disk, avoid multi-million-row transactions on replicated tables, and check for inactive "
            "DMS/pglogical slots holding reorder buffers."))

    if dominant == "maintenance":
        recs.append(_rec(
            "P2", "Right-size maintenance memory",
            "autovacuum_work_mem x autovacuum_max_workers and maintenance_work_mem for manual index builds are allocated per worker; lower them or stagger large index builds."))

    if dominant == "jit":
        recs.append(_rec("P2", "Disable JIT for this workload", "SET jit = off for the role; JIT state is per execution and expensive for wide plans."))

    if kind == "shared_memory_exhausted":
        recs.append(_rec(
            "P1", "Raise the lock table or touch fewer relations per transaction",
            "max_locks_per_transaction x (max_connections + max_prepared_transactions) sizes the lock table. Partition-heavy statements lock every partition; "
            "raise max_locks_per_transaction (restart) and reduce partitions per statement."))

    if pressure.get("connections_authorized", 0) >= 100 or pressure.get("too_many_connections_rejections"):
        recs.append(_rec(
            "P1", "Put a pooler in front of the cluster and cap application pools",
            f"{pressure.get('connections_authorized')} new connections in the window. Each backend costs several MB before it runs anything. Use RDS Proxy or PgBouncer "
            "in transaction mode, size application pools to CPU count x 2-4, and lower max_connections so the host cannot be over-subscribed."))

    if dominant == "protocol":
        recs.append(_rec("P2", "Investigate protocol memory without assuming a planner failure",
            "MessageContext can hold protocol messages and parse/bind inputs. Inspect captured SQL and parameter sizes, then compare planning and execution memory on an isolated system. A context name alone cannot identify the root cause."))

    if kind == "backend_oom" and not bind_phase:
        recs.append(_rec(
            "P2", "Catch the next occurrence with a memory dump",
            "If the dump is missing, log_min_error_statement=error can capture the failing SQL but does not guarantee a memory dump. Keep appropriate error verbosity and collect the original stderr stream so any "
            "stderr dump lands in postgresql.log. Use aurora_stat_memctx_usage() during a re-run to see which context grows."))

    if not pressure.get("full_phase_logging"):
        recs.append(_rec(
            "P3", "Capture protocol phases for the next incident",
            "Temporarily set log_min_duration_statement = 0 (or log_statement = 'all' with log_duration) on a test cluster or for the suspect role. The tool then "
            "shows observed completed steps and candidate phases; missing completion records cannot prove which step was active at failure. Error logs and query text may contain sensitive values."))

    order = {"P1": 0, "P2": 1, "P3": 2}
    seen: set[str] = set()
    unique = []
    for rec in sorted(recs, key=lambda item: order[item["priority"]]):
        if rec["title"] not in seen:
            seen.add(rec["title"])
            unique.append(rec)
    return unique
