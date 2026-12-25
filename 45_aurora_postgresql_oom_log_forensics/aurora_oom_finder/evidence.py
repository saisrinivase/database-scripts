"""Traceable query associations, deliberately separate from restart causality."""

from .sql_text import captured_sql

def query_attribution(incident) -> dict:
    rows: dict[tuple, dict] = {}

    def add(pid, sql, association, at, where, detail, session_id="", query_id=""):
        if not sql:
            return
        key = (pid, session_id, sql, association if not session_id else "", query_id)
        row = rows.setdefault(key, {
            "pid": pid, "session_id": session_id, "query_id": query_id,
            **captured_sql(sql), "association": association, "observations": [],
            "restart_causality": "not_proven",
        })
        if association == "direct_failure":
            row["association"] = association
        observation = {"at": at, "where": where, "detail": detail}
        if observation not in row["observations"]:
            row["observations"].append(observation)

    for event in incident.primaries:
        record = event.record
        sql = event.failed_query or (record.statement if record.pid == event.victim_pid else "")
        at = record.ts.isoformat(sep=" ") if record.ts else None
        detail = ("Postmaster named this PID and SQL as the failed process."
                  if event.failed_query else "SQL attached to this process's error record.")
        if event.request_size is not None:
            detail += f" Failed allocation request: {event.request_size} bytes; this is not total process memory."
        add(event.victim_pid or record.pid, sql, "direct_failure", at,
            record.where, detail, record.session_id if record.pid == event.victim_pid else "",
            record.query_id if record.pid == event.victim_pid else "")

    for history in incident.phases.values():
        for event in history:
            detail = (f"Completed {event.phase}: {event.ms} ms elapsed. Elapsed time is not CPU time or a memory measurement."
                      if event.logged_at == "end" else f"Logged {event.phase} start. No continuous activity at the failure is established.")
            add(event.pid, event.query, "earlier_logged_query",
                event.ts.isoformat(sep=" ") if event.ts else None, event.where, detail, event.session_id, event.query_id)
    for _, _, item in incident.top_temp:
        add(item["pid"], item["query"], "earlier_logged_query", item["at"], item["where"],
            f"Temporary file: {item['size']} bytes on disk. This is not backend RSS or proof of OOM causality.")

    ordered = sorted(rows.values(), key=lambda row: row["association"] != "direct_failure")
    direct = sum(row["association"] == "direct_failure" for row in ordered)
    # Keep every directly associated failure; cap historical query context only.
    visible = [row for row in ordered if row["association"] == "direct_failure"]
    visible += [row for row in ordered if row["association"] != "direct_failure"][-20:]
    return {
        "verdict": "failure_sql_captured_cause_unproven" if direct else "insufficient_query_evidence",
        "summary": (f"{direct} query/process association(s) are directly recorded in failure logs. "
                    "This proves which SQL failed or was reported for a killed process; it does not prove which query exhausted host memory."
                    if direct else "No SQL is directly linked to the failure in the supplied logs. Earlier queries below must not be treated as culprits."),
        "restart_cause_proven": False,
        "queries": visible, "query_count": len(ordered), "historical_queries_omitted": len(ordered) - len(visible),
        "missing_evidence": [
            "Time-aligned OS/AWS memory telemetry and an explicit memory-related kill event are needed to establish host OOM.",
            "Per-PID memory evidence linked to the same session/query is needed to attribute a memory consumer; duration and temp-file bytes are not RSS.",
            "Unlogged/truncated SQL and bind values cannot be reconstructed. Prefer complete logs with session IDs and instance/stream identity.",
        ],
    }
