"""Offline cross-source incident evidence. No database or AWS calls."""
from datetime import datetime, timedelta, timezone
from math import isfinite
import json

UTC = timezone.utc

def timestamp(value):
    if not isinstance(value, str):
        raise ValueError("Expected ISO-8601 timestamp with explicit timezone")
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("Invalid ISO-8601 timestamp") from exc
    if dt.tzinfo is None:
        raise ValueError("Timestamp requires explicit timezone")
    return dt.astimezone(UTC)

def numeric(v):
    return isinstance(v, (int,float)) and not isinstance(v,bool) and isfinite(v) and v >= 0

def em_samples(document, reader, resource):
    if not isinstance(document, dict) or not isinstance(document.get("events"), list) or document.get("nextToken"):
        raise ValueError("Enhanced Monitoring must be a complete AWS filter-log-events JSON export")
    valid, rejected = [], 0
    for e in document["events"]:
        try:
            if e.get("logStreamName") != resource:
                raise ValueError()
            data = json.loads(e["message"])
            if data.get("instanceID") != reader or data.get("instanceResourceID") != resource:
                raise ValueError()
            at = timestamp(data["timestamp"])
            # Event envelope timestamp and payload may differ slightly; do not use ingestion time as sample time.
            procs = []
            for p in data.get("processList") or []:
                if isinstance(p.get("id"), int) and not isinstance(p["id"], bool) and numeric(p.get("rss")):
                    # Avoid duplicate thread rows; record only process IDs where tgid is provided.
                    if p.get("tgid") and p.get("tgid") != p["id"]:
                        continue
                    procs.append({"pid":p["id"],"rss_kib":p["rss"]})
            free=(data.get("memory") or {}).get("free")
            valid.append({"time":at,"processes":procs,"os_free_kib":free if numeric(free) else None})
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            rejected += 1
    return sorted(valid,key=lambda e:e["time"]), rejected

def native_entries(document, reader, anchor):
    """Accept pgHealth history.py snapshot format; no claim of incident-time peak."""
    if not isinstance(document,dict) or document.get("instance") != reader or document.get("mode") != "LIVE":
        return [], "Rejected: snapshot does not match reader label or live mode."
    meta=document.get("metadata") or {}
    if meta.get("reader") is not True:
        return [], "Rejected: snapshot is not explicitly from a reader."
    try:
        start=timestamp(meta["postmaster_start"])
        at=timestamp(meta["time"])
    except (ValueError, KeyError):
        return [], "Rejected: snapshot identity or timestamp missing."
    if not start <= at <= anchor:
        return [], "Rejected: snapshot follows the incident or has invalid engine startup time."
    rows=[]
    identity=("server_address","server_port","postmaster_start","database_oid","database","version_num","reader")
    if any(meta.get(k) is None for k in identity):
        return [],"Rejected: snapshot lacks full identity fields."
    for kind in ("aurora_statements","aurora_plans"):
        section=(document.get("sections") or {}).get(kind) or {}
        if section.get("status") != "OK" or any(section.get(k)!=meta.get(k) for k in identity):
            continue
        try:
            captured=timestamp(section["time"])
        except (ValueError,KeyError):
            continue
        if not at <= captured <= anchor:
            continue
        for row in section.get("rows") or []:
            qid=str(row.get("queryid") or "")
            if not qid.lstrip("-").isdigit() or int(qid)==0 or str(row.get("dbid"))!=str(meta["database_oid"]):
                continue
            peak=row.get("max_exec_peakmem")
            if not numeric(peak):
                continue
            rows.append({"query_id":qid,"database":meta["database"],"database_oid":row.get("dbid"),
                "user_oid":row.get("userid"),"plan_id":str(row["planid"]) if row.get("planid") is not None else None,
                "scope":kind,"snapshot_time":captured.isoformat(),"max_exec_peak_bytes":peak,
                "max_plan_peak_bytes":row.get("max_plan_peakmem") if numeric(row.get("max_plan_peakmem")) else None,
                "calls":row.get("calls"),"truncated":bool(section.get("truncated"))})
    return rows,"Historical high-water marks only; time of the maximum and memory at the crash are unknown."

def correlate(result, *, reader="", log_stream="", resource_id="", support_start="", support_end="", em=None, peaks=None):
    """Add independent evidence to each grouped incident. Preserve all log-only results."""
    if bool(support_start)!=bool(support_end):
        raise ValueError("Provide both AWS Support window timestamps or neither")
    start=end=None
    if support_start:
        start,end=timestamp(support_start),timestamp(support_end)
        if not start < end or end-start>timedelta(days=1):
            raise ValueError("AWS Support window must be positive and no longer than 24 hours")
    if em is not None and (not reader or not resource_id):
        raise ValueError("Enhanced Monitoring requires reader instance label and immutable resource ID")
    if peaks is not None and not reader:
        raise ValueError("Native snapshot requires reader instance label")
    samples,rejected=em_samples(em,reader,resource_id) if em is not None else ([],0)
    result["correlation"]={
        "reader":reader,"log_stream":log_stream,
        "support_window":{"start":start.isoformat(),"end":end.isoformat()} if start else None,
        "em_samples_accepted":len(samples),"em_samples_rejected":rejected,
        "native_snapshot_supplied":peaks is not None,
        "notes":["A reader label and selected log stream are operator-supplied, not independently AWS-verified.",
                 "60-second samples can miss brief memory spikes; RSS includes shared pages and must not be summed.",
                 "Victims, failed statements and potential consumers are separate facts. No automatic root-cause assertion."]}
    for i in result["incidents"]:
        try: anchor=timestamp(i["started_at"])
        except (KeyError,ValueError): anchor=None
        stream=i.get("stream") or ""
        # Plain logs have no stream identity: same-instance assertion is required (reader label).
        scoped=bool(reader and ((stream and log_stream==stream) or (not stream and not log_stream and not result["input"].get("log_streams"))))
        matching_pids={p["pid"] for p in i.get("primaries",[]) if isinstance(p.get("pid"),int)}
        if isinstance(i["victim"].get("leader_pid"),int): matching_pids.add(i["victim"]["leader_pid"])
        before=[s for s in samples if anchor and scoped and anchor-timedelta(minutes=5)<=s["time"]<=anchor]
        # Keep peak per PID, never sum, never claim same session solely from PID.
        candidates={}
        for s in before:
            for p in s["processes"]:
                prev=candidates.get(p["pid"])
                if prev is None or p["rss_kib"]>prev["rss_kib"]:
                    candidates[p["pid"]]={**p,"at":s["time"].isoformat(),"seconds_before_first_marker":(anchor-s["time"]).total_seconds(),
                        "log_pid_overlap":p["pid"] in matching_pids,"association":"PID-only; session/query not verified"}
        ranked=sorted(candidates.values(),key=lambda p:(not p["log_pid_overlap"],-p["rss_kib"]))[:20]
        qids={str(q.get("query_id")) for q in i.get("query_attribution",{}).get("queries",[]) if q.get("association")=="direct_failure" and q.get("query_id")}
        qids.update(str(p["query_id"]) for p in i.get("primaries",[]) if p.get("query_id"))
        native,note=native_entries(peaks,reader,anchor) if peaks is not None and anchor and scoped else ([], "Not supplied or instance/time scope unavailable.")
        for n in native:
            n["query_id_overlap"]=n["query_id"] in qids
            n["association"]="Query ID only; database/user/session and execution causality not established"
        native=sorted(native,key=lambda n:(not n["query_id_overlap"],-n["max_exec_peak_bytes"]))[:20]
        i["correlation"]={"support_window_match":(start<=anchor<=end) if start and anchor else None,
            "scope":"operator_asserted_same_reader" if scoped else "unverified_no_cross_source_join",
            "first_marker":anchor.isoformat() if anchor else None,
            "preincident_samples":len(before),
            "nearest_sample_seconds":(anchor-before[-1]["time"]).total_seconds() if before else None,
            "os_free_min_kib":min((s["os_free_kib"] for s in before if s["os_free_kib"] is not None),default=None),
            "resident_memory_candidates":ranked,"native_peak_candidates":native,"native_note":note,
            "root_cause":"not_established",
            "evidence_gaps":(["No matching pre-incident OS samples."] if not before else [])+
              (["No PID overlap in the sampled process list."] if before and not any(p["log_pid_overlap"] for p in ranked) else [])+
              (["No same-incident query ID from logs."] if not qids else [])+
              (["No historical native query/plan snapshot accepted."] if not native else [])}
    return result
