"""Find and explain out-of-memory incidents in Aurora PostgreSQL logs.

Pass 1 collects structural events (SIGKILLs, out-of-memory errors, postmaster
reinitialisation, crash recovery, memory-context dumps). Those are grouped
into incidents. Pass 2 re-reads only the incident windows and gathers the
pressure context: per-PID protocol phases (parse/bind/execute), temp spills,
connection churn, autovacuum, cancelled statements.
"""

from __future__ import annotations

import heapq
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .sql_text import captured_sql
from .bind import investigate_bind
from . import advice
from .evidence import query_attribution
from .memctx import CATEGORY_MEANING, DumpAssembler, MemoryDump
from .parser import LogRecord, LogSource, iter_records

TOOL_VERSION = "0.2.0"

KILL = re.compile(r"^(?P<ptype>.+?) \(PID (?P<pid>\d+)\) was terminated by signal (?P<sig>\d+)(?:: (?P<signame>.+))?$")
FAILED_RUNNING = re.compile(r"Failed process was running: (?P<query>.*)", re.S)
OOM = re.compile(r"^(?:out of memory\b|(?:could not|cannot) allocate memory\b|memory allocation failed\b)", re.I)
OOM_DETAIL = re.compile(r"Failed on request of size (?P<size>\d+)(?: in memory context \"(?P<ctx>[^\"]+)\")?")
SHARED = re.compile(r"^out of shared memory")
FORK = re.compile(r"^could not fork .*?: Cannot allocate memory")
DSM = re.compile(r"^could not (?:resize|create|map|attach to|open|duplicate handle for) (?:dynamic )?shared memory segment.*?: (?P<reason>No space left on device|Cannot allocate memory|Not enough space)")
INVALID_ALLOC = re.compile(r"^invalid memory alloc request size")
COLLATERAL = re.compile(r"^terminating connection because of crash of another server process")
REINIT = re.compile(r"^all server processes terminated; reinitializing")
INTERRUPTED = re.compile(r"^database system was interrupted; last known up at (?P<when>.*)")
NOT_SHUTDOWN = re.compile(r"^database system was not properly shut down; automatic recovery in progress")
REDO_START = re.compile(r"^redo starts at")
REDO_DONE = re.compile(r"^redo done at")
READY = re.compile(r"^database system is ready to accept (?:read-only )?connections")
STARTING = re.compile(r"^starting PostgreSQL (?P<version>\S+)")
IN_RECOVERY = re.compile(r"^the database system is in recovery mode")
RDS_EVENT = re.compile(r"killed by the OS due to excessive memory consumption", re.I)
TEMP_FILE = re.compile(r"^temporary file: path \"(?P<path>[^\"]+)\", size (?P<size>\d+)")
DURATION = re.compile(r"^duration: (?P<ms>\d+(?:\.\d+)?) ms(?:\s+(?P<phase>statement|parse|bind|execute|plan|fastpath function call)(?: (?P<name>\S+?))?:\s*(?P<query>.*))?$", re.S)
STATEMENT_LOG = re.compile(r"^(?P<phase>statement|parse|bind|execute)(?: (?P<name>\S+?))?:\s*(?P<query>.*)$", re.S)
PARAMETERS = re.compile(r"^(?:Parameters|parameters): (?P<params>.*)$", re.S)
CONN_AUTH = re.compile(r"^connection authorized: user=(?P<user>\S+) database=(?P<db>\S+)")
CONN_RECV = re.compile(r"^connection received")
DISCONNECT = re.compile(r"^disconnection: session time: (?P<time>\S+)")
AUTOVAC = re.compile(r"^automatic (?P<aggressive>aggressive )?(?P<op>vacuum|analyze) of table \"(?P<table>[^\"]+)\"")
TOO_MANY = re.compile(r"^(?:remaining connection slots are reserved|too many connections for|sorry, too many clients already)")
CANCEL = re.compile(r"^canceling statement due to (?P<reason>.*)")
LOCK_WAIT = re.compile(r"^process \d+ still waiting for")
PARALLEL_LEADER = re.compile(r"parallel worker for PID (?P<leader>\d+)")
CHECKPOINT = re.compile(r"^checkpoint (?:starting|complete)")

PRIMARY_KINDS = ("process_sigkill", "backend_oom", "shared_memory_exhausted", "dynamic_shared_memory", "fork_failure", "rds_event", "crash_signal")
KIND_LABEL = {
    "process_sigkill": "SIGKILL observed; OOM cause unconfirmed",
    "backend_oom": "Backend allocation failure (out of memory error)",
    "shared_memory_exhausted": "Shared memory allocation failure",
    "dynamic_shared_memory": "Dynamic shared memory allocation failure",
    "fork_failure": "Could not fork new backend (host memory exhausted)",
    "rds_event": "RDS event: process killed by OS for excessive memory",
    "crash_signal": "Backend crash by non-OOM signal",
}
SEVERITY_RANK = {"critical": 4, "high": 3, "medium": 2, "low": 1}


@dataclass
class PrimaryEvent:
    kind: str
    record: LogRecord
    victim_pid: int | None = None
    process_type: str = ""
    signal: int | None = None
    signal_name: str = ""
    leader_pid: int | None = None
    request_size: int | None = None
    context_name: str = ""
    dump: MemoryDump | None = None

    @property
    def ts(self) -> datetime | None:
        return self.record.ts

    @property
    def failed_query(self) -> str:
        if self.kind not in ("process_sigkill", "crash_signal"):
            return ""
        match = FAILED_RUNNING.match(self.record.detail or "")
        return match.group("query").strip() if match else ""


@dataclass
class PhaseEvent:
    ts: datetime | None
    seq: int
    pid: int
    phase: str
    logged_at: str  # "end" for duration lines, "start" for log_statement lines
    ms: float | None
    query: str
    where: str
    name: str = ""
    param_bytes: int = 0
    session_id: str = ""
    query_id: str = ""


@dataclass
class Incident:
    index: int
    primaries: list[PrimaryEvent]
    window_start: datetime | None = None
    window_end: datetime | None = None
    seq_start: int = 0
    seq_end: int = 0
    collateral: int = 0
    reinit: bool = False
    in_recovery_rejections: int = 0
    interrupted_at: datetime | None = None
    redo_start: datetime | None = None
    redo_done: datetime | None = None
    ready_at: datetime | None = None
    phases: dict[int, list[PhaseEvent]] = field(default_factory=lambda: defaultdict(list))
    pid_identity: dict[int, dict] = field(default_factory=dict)
    pid_last_seen: dict[int, tuple[datetime | None, int, str]] = field(default_factory=dict)
    distinct_pids: set[int] = field(default_factory=set)
    connections_authorized: int = 0
    connections_received: int = 0
    disconnections: int = 0
    too_many_connections: int = 0
    temp_files: int = 0
    temp_bytes: int = 0
    top_temp: list = field(default_factory=list)
    slow_top: list = field(default_factory=list)
    bind_top: list = field(default_factory=list)
    parse_top: list = field(default_factory=list)
    phase_counts: Counter = field(default_factory=Counter)
    min_duration_ms: float | None = None
    large_params: list = field(default_factory=list)
    autovacuum: Counter = field(default_factory=Counter)
    cancels: Counter = field(default_factory=Counter)
    lock_waits: int = 0
    checkpoints: int = 0
    errors_in_window: Counter = field(default_factory=Counter)
    prior_oom_errors: int = 0

    @property
    def first_ts(self) -> datetime | None:
        return self.primaries[0].ts

    @property
    def last_primary_ts(self) -> datetime | None:
        return self.primaries[-1].ts

    @property
    def stream(self) -> str:
        return self.primaries[0].record.stream

    def contains(self, record: LogRecord) -> bool:
        if record.stream != self.stream:
            return False
        if record.ts is not None and self.window_start is not None and self.window_end is not None:
            return self.window_start <= record.ts <= self.window_end
        return self.seq_start <= record.seq <= self.seq_end


@dataclass
class ScanResult:
    primaries: list[PrimaryEvent] = field(default_factory=list)
    lifecycle: list[tuple[str, LogRecord]] = field(default_factory=list)
    collateral: list[LogRecord] = field(default_factory=list)
    in_recovery: list[LogRecord] = field(default_factory=list)
    records: int = 0
    first_ts: datetime | None = None
    last_ts: datetime | None = None
    last_seq: int = 0
    level_counts: Counter = field(default_factory=Counter)
    versions: list[str] = field(default_factory=list)
    streams: set[str] = field(default_factory=set)
    aurora_markers: int = 0
    invalid_alloc: int = 0
    phase_logging_seen: bool = False
    records_without_timestamp: int = 0
    pending_detail: dict[int, PrimaryEvent] = field(default_factory=dict)


def is_backend_oom(record: LogRecord) -> bool:
    """Use structured SQLSTATE or primary error message, not SQL text or DETAIL."""
    if record.level not in ("ERROR", "FATAL", "PANIC"):
        return False
    if any(pattern.match(record.message) for pattern in (SHARED, DSM, FORK, INVALID_ALLOC)):
        return False
    return record.sqlstate == "53200" or bool(OOM.match(record.message))


def _ptype_label(ptype: str) -> str:
    return {
        "server process": "client backend", "checkpointer process": "checkpointer",
        "background writer process": "background writer", "WAL writer process": "WAL writer",
        "autovacuum launcher process": "autovacuum launcher", "archiver process": "archiver",
        "statistics collector process": "stats collector", "system logger process": "logger",
        "startup process": "startup", "WAL receiver process": "WAL receiver",
    }.get(ptype, ptype.replace("worker process: ", "worker: "))


def scan(sources: list[LogSource]) -> ScanResult:
    result = ScanResult()
    dump_streams: dict[str, DumpAssembler] = {}
    for record in iter_records(sources):
        result.records += 1
        result.last_seq = record.seq
        result.level_counts[record.level] += 1
        if record.stream:
            result.streams.add(record.stream)
        if record.ts is None:
            result.records_without_timestamp += 1
        if record.ts is not None:
            result.first_ts = record.ts if result.first_ts is None or record.ts < result.first_ts else result.first_ts
            result.last_ts = record.ts if result.last_ts is None or record.ts > result.last_ts else result.last_ts
        dumps = dump_streams.setdefault(record.stream, DumpAssembler())
        if record.level in ("MEMCTX", "LOG") and dumps.feed(record):
            continue
        message = record.message
        if "aurora" in message.lower() or "aurora" in record.application.lower():
            result.aurora_markers += 1
        kill = KILL.match(message) if record.level in ("LOG", "ERROR", "FATAL", "PANIC") else None
        if kill:
            signal = int(kill.group("sig"))
            leader = PARALLEL_LEADER.search(kill.group("ptype"))
            event = PrimaryEvent(
                kind="process_sigkill" if signal == 9 else "crash_signal", record=record,
                victim_pid=int(kill.group("pid")), process_type=_ptype_label(kill.group("ptype")),
                signal=signal, signal_name=(kill.group("signame") or "").strip(),
                leader_pid=int(leader.group("leader")) if leader else None,
            )
            result.primaries.append(event)
            continue
        if is_backend_oom(record):
            detail = OOM_DETAIL.search(record.detail or "")
            result.primaries.append(PrimaryEvent(
                kind="backend_oom", record=record, victim_pid=record.pid,
                request_size=int(detail.group("size")) if detail else None,
                context_name=(detail.group("ctx") or "") if detail else "", dump=dumps.claim(record),
            ))
            continue
        if record.level in ("ERROR", "FATAL", "PANIC") and SHARED.match(message):
            result.primaries.append(PrimaryEvent(kind="shared_memory_exhausted", record=record, victim_pid=record.pid))
            continue
        if record.level in ("ERROR", "FATAL", "PANIC") and DSM.match(message):
            result.primaries.append(PrimaryEvent(kind="dynamic_shared_memory", record=record, victim_pid=record.pid))
            continue
        if FORK.match(message):
            result.primaries.append(PrimaryEvent(kind="fork_failure", record=record))
            continue
        if record.level in ("LOG", "ERROR", "FATAL", "PANIC", "WARNING") and not (STATEMENT_LOG.match(message) or DURATION.match(message)) and RDS_EVENT.search(message):
            result.primaries.append(PrimaryEvent(kind="rds_event", record=record))
            continue
        if INVALID_ALLOC.match(message):
            result.invalid_alloc += 1
            continue
        if COLLATERAL.match(message):
            result.collateral.append(record)
            continue
        if IN_RECOVERY.match(message):
            result.in_recovery.append(record)
            continue
        for name, pattern in (("reinit", REINIT), ("interrupted", INTERRUPTED), ("not_shutdown", NOT_SHUTDOWN),
                              ("redo_start", REDO_START), ("redo_done", REDO_DONE), ("ready", READY), ("starting", STARTING)):
            if pattern.match(message):
                result.lifecycle.append((name, record))
                if name == "starting":
                    version = STARTING.match(message).group("version")
                    if version not in result.versions:
                        result.versions.append(version)
                break
        else:
            if not result.phase_logging_seen:
                duration = DURATION.match(message)
                if duration and duration.group("phase") in ("parse", "bind", "execute"):
                    result.phase_logging_seen = True
    return result


def group_incidents(scan_result: ScanResult, gap_seconds: int, lookback_minutes: int, lookahead_minutes: int) -> list[Incident]:
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    ordered = sorted(scan_result.primaries, key=lambda event: (event.ts is None, event.ts or epoch, event.record.seq))
    incidents: list[Incident] = []
    for event in ordered:
        current = next((item for item in reversed(incidents) if item.stream == event.record.stream), None)
        if current is not None:
            previous = current.primaries[-1]
            if event.ts is not None and previous.ts is not None:
                close = (event.ts - previous.ts) <= timedelta(seconds=gap_seconds)
            else:
                close = (event.record.seq - previous.record.seq) <= 500
            if close:
                current.primaries.append(event)
                continue
        incidents.append(Incident(index=len(incidents) + 1, primaries=[event]))

    lookback, lookahead = timedelta(minutes=lookback_minutes), timedelta(minutes=lookahead_minutes)
    for incident in incidents:
        first, last = incident.first_ts, incident.last_primary_ts
        if first is not None and last is not None:
            incident.window_start, incident.window_end = first - lookback, last + lookahead
        incident.seq_start = max(1, incident.primaries[0].record.seq - 5000)
        incident.seq_end = incident.primaries[-1].record.seq + 2000
        for record in scan_result.collateral:
            if incident.contains(record):
                incident.collateral += 1
        for record in scan_result.in_recovery:
            if incident.contains(record):
                incident.in_recovery_rejections += 1
        for name, record in scan_result.lifecycle:
            if not incident.contains(record) or (record.ts is not None and last is not None and record.ts < last - timedelta(seconds=5)):
                continue
            if name == "reinit":
                incident.reinit = True
            elif name == "interrupted" and incident.interrupted_at is None:
                incident.interrupted_at = record.ts
            elif name == "redo_start" and incident.redo_start is None:
                incident.redo_start = record.ts
            elif name == "redo_done" and incident.redo_done is None:
                incident.redo_done = record.ts
            elif name == "ready" and incident.ready_at is None:
                incident.ready_at = record.ts
    return incidents


def collect_context(sources: list[LogSource], incidents: list[Incident], scan_result: ScanResult) -> None:
    if not incidents:
        return
    primary_seqs = {event.record.seq for incident in incidents for event in incident.primaries}
    own_seqs = {incident.index: {event.record.seq for event in incident.primaries} for incident in incidents}
    for record in iter_records(sources):
        if record.level == "MEMCTX":
            continue
        for incident in (item for item in incidents if item.contains(record)):
            anchor = incident.first_ts
            before_anchor = anchor is None or record.ts is None or record.ts <= anchor
            if not before_anchor:
                continue
            if record.pid is not None:
                if record.user or record.db:
                    incident.pid_identity.setdefault(record.pid, {"user": record.user, "db": record.db, "host": record.host, "application": record.application})
                if before_anchor:
                    incident.distinct_pids.add(record.pid)
                    if record.seq not in primary_seqs:
                        incident.pid_last_seen[record.pid] = (record.ts, record.seq, record.where)
            if record.level in ("ERROR", "FATAL", "PANIC"):
                incident.errors_in_window[record.level] += 1
                # Out-of-memory errors from an earlier incident that fall inside this lookback window.
                if is_backend_oom(record) and before_anchor and record.seq not in own_seqs[incident.index]:
                    incident.prior_oom_errors += 1
            message = record.message
            duration = DURATION.match(message)
            if duration:
                ms = float(duration.group("ms"))
                incident.min_duration_ms = ms if incident.min_duration_ms is None else min(incident.min_duration_ms, ms)
                phase = duration.group("phase") or "statement"
                query = (duration.group("query") or "").strip()
                event = PhaseEvent(record.ts, record.seq, record.pid or 0, phase, "end", ms, query, record.where, duration.group("name") or "", _param_bytes(record.detail))
                _register_phase(incident, event, record)
                continue
            statement = STATEMENT_LOG.match(message)
            if statement:
                event = PhaseEvent(record.ts, record.seq, record.pid or 0, statement.group("phase"), "start", None,
                                   statement.group("query").strip(), record.where, statement.group("name") or "", _param_bytes(record.detail))
                _register_phase(incident, event, record)
                continue
            temp = TEMP_FILE.match(message)
            if temp:
                size = int(temp.group("size"))
                incident.temp_files += 1
                incident.temp_bytes += size
                _push_top(incident.top_temp, size, {"at": _iso(record.ts), "pid": record.pid, "size": size, "query": record.statement, "where": record.where}, 5)
                continue
            if CONN_AUTH.match(message):
                incident.connections_authorized += 1
            elif CONN_RECV.match(message):
                incident.connections_received += 1
            elif DISCONNECT.match(message):
                incident.disconnections += 1
            elif TOO_MANY.match(message):
                incident.too_many_connections += 1
            elif AUTOVAC.match(message):
                match = AUTOVAC.match(message)
                incident.autovacuum[f"{match.group('op')} {match.group('table')}"] += 1
            elif CANCEL.match(message):
                incident.cancels[CANCEL.match(message).group("reason").strip()] += 1
            elif LOCK_WAIT.match(message):
                incident.lock_waits += 1
            elif CHECKPOINT.match(message):
                incident.checkpoints += 1


def _register_phase(incident: Incident, event: PhaseEvent, record: LogRecord) -> None:
    event.session_id, event.query_id = record.session_id, record.query_id
    incident.phase_counts[event.phase] += 1
    if event.pid:
        bucket = incident.phases[event.pid]
        bucket.append(event)
        if len(bucket) > 400:
            del bucket[0]
    if event.ms is not None:
        summary = {"at": _iso(event.ts), "pid": event.pid, "ms": event.ms, "phase": event.phase, "query": event.query, "where": event.where}
        _push_top(incident.slow_top, event.ms, summary, 8)
        if event.phase == "bind":
            _push_top(incident.bind_top, event.ms, summary, 5)
        elif event.phase == "parse":
            _push_top(incident.parse_top, event.ms, summary, 3)
    if event.param_bytes >= 64 * 1024:
        _push_top(incident.large_params, event.param_bytes, {"at": _iso(event.ts), "pid": event.pid, "param_bytes": event.param_bytes, "phase": event.phase, "query": event.query, "where": event.where}, 5)


def _param_bytes(detail: str) -> int:
    match = PARAMETERS.match(detail or "")
    return len(match.group("params")) if match else 0


_push_counter = 0


def _push_top(bucket: list, key: float, item: dict, limit: int) -> None:
    global _push_counter
    _push_counter += 1
    heapq.heappush(bucket, (key, _push_counter, item))
    if len(bucket) > limit:
        heapq.heappop(bucket)


def _top(bucket: list) -> list[dict]:
    return [item for _, _, item in sorted(bucket, key=lambda entry: entry[0], reverse=True)]


# ---------------------------------------------------------------------------
# Diagnosis
# ---------------------------------------------------------------------------

def _normalise(sql: str) -> str:
    return (sql or "").strip()


def infer_phase(incident: Incident, pid: int | None, at: datetime | None, at_seq: int, failed_query: str, session_id: str = "") -> dict:
    """Work out which protocol step the victim was in when it died.

    duration: lines are written when a step finishes, log_statement lines when
    execute starts. The last line we have for the PID therefore tells us the
    last step that *completed*; the kill happened in the step after it.
    """
    history = [event for event in incident.phases.get(pid or -1, [])
               if (event.ts <= at if event.ts is not None and at is not None else event.seq < at_seq)
               and (not session_id or event.session_id == session_id)]
    history.sort(key=lambda e: (e.ts is None, e.ts or datetime.min.replace(tzinfo=timezone.utc), e.seq))
    tail = [{"at": _iso(e.ts), "phase": e.phase, "logged_at": e.logged_at, "ms": e.ms,
             "query": e.query, "where": e.where} for e in history[-6:]]
    last = history[-1] if history else None
    gap = round((at - last.ts).total_seconds(), 1) if last and last.ts and at else None
    same = bool(failed_query and last and last.query) and _normalise(failed_query) == _normalise(last.query)
    phase, confidence = "unknown", "low"
    reason = "No protocol-phase evidence was captured for this PID. Missing log lines do not establish a phase."
    if last:
        if last.logged_at == "start" and last.phase in ("execute", "statement") and same:
            phase, confidence = "execute", "medium"
            reason = "Execution was logged for the same captured statement. Completion was not captured; repeated executions or missing logs remain possible."
        elif last.phase == "parse":
            phase, confidence = "bind or later (unconfirmed)", "low"
            reason = "Parse completion was observed. No matching later phase was captured; this does not prove Bind, planning memory exhaustion, or that execution never began."
        elif last.phase == "bind":
            phase, confidence = "execute or idle (unconfirmed)", "low"
            reason = "Bind completion was observed. An Execute start or failure-phase marker was not captured; the backend may have been executing or waiting."
        else:
            reason = "A completed or different statement was logged earlier. It does not establish the phase of this failure."
    return {"phase": phase, "confidence": confidence, "seconds_from_last_activity": gap,
            "reasoning": reason, "recent_phases": tail,
            "last_logged_statement": next((e.query for e in reversed(history) if e.query), "")}


def diagnose(incident: Incident, lookback_minutes: int, engine_hint: str) -> dict:
    kinds = Counter(event.kind for event in incident.primaries)
    kind = next(k for k in PRIMARY_KINDS if kinds.get(k))
    kills = [event for event in incident.primaries if event.kind in ("process_sigkill", "crash_signal")]
    ooms = [event for event in incident.primaries if event.kind == "backend_oom"]
    first = incident.primaries[0]
    full_logging = None  # Coverage is unknown without the logging configuration.

    # Victim: the first SIGKILLed client backend, else the parallel leader, else the first OOM backend.
    victim_event = next((e for e in kills if e.process_type == "client backend"), None) or (kills[0] if kills else (ooms[0] if ooms else first))
    victim_pid = victim_event.leader_pid or victim_event.victim_pid
    identity = incident.pid_identity.get(victim_pid or -1, {})
    statement, statement_source = "", ""
    if victim_event.failed_query:
        statement, statement_source = victim_event.failed_query, "DETAIL: Failed process was running"
    elif victim_event.record.statement and victim_event.record.pid == victim_event.victim_pid:
        statement, statement_source = victim_event.record.statement, "STATEMENT attached to the error"
    victim_session = victim_event.record.session_id if victim_event.record.pid == victim_pid else ""
    phase = infer_phase(incident, victim_pid, victim_event.ts, victim_event.record.seq, statement, victim_session)
    if not statement and phase.get("last_logged_statement"):
        statement, statement_source = phase["last_logged_statement"], "last statement logged for the PID (not necessarily the fatal one)"

    dump_event = next((e for e in ooms if e.dump and e.dump.contexts and e.victim_pid == victim_event.victim_pid), None)
    if dump_event is None:
        dump_event = next((e for e in ooms if e.dump and e.dump.contexts), None)
    dump = dump_event.dump if dump_event else None
    memory = None
    if dump is not None:
        top = dump.top_by_name()
        shares = dump.category_shares()
        dominant = next(iter(shares), "other")
        memory = {"grand_total_bytes": dump.grand_total, "grand_used_bytes": dump.grand_used, "context_lines": len(dump.contexts),
                  "attribution": dump.attribution, "dump_pid": dump.pid, "same_as_selected_victim": dump_event.victim_pid == victim_event.victim_pid, "hidden_children": dump.hidden_children, "top_contexts": top, "category_shares_pct": shares,
                  "dominant_category": dominant, "dominant_meaning": CATEGORY_MEANING.get(dominant, ""), "dump_where": dump.first_where,
                  "index_info_contexts": sum(1 for ctx in dump.contexts if ctx.name == "index info"),
                  "cached_plans": sum(1 for ctx in dump.contexts if ctx.name in ("CachedPlan", "CachedPlanSource", "SPI Plan"))}

    recovery_seconds = None
    anchor = victim_event.ts or incident.first_ts
    if incident.ready_at is not None and anchor is not None and incident.ready_at >= anchor:
        recovery_seconds = round((incident.ready_at - anchor).total_seconds(), 1)
    redo_seconds = None
    if incident.redo_start and incident.redo_done and incident.redo_done >= incident.redo_start:
        redo_seconds = round((incident.redo_done - incident.redo_start).total_seconds(), 1)

    severity = _severity(kind, incident, ooms)
    pressure = {
        "lookback_minutes": lookback_minutes,
        "distinct_backend_pids_before_incident": len(incident.distinct_pids),
        "connections_authorized": incident.connections_authorized,
        "connections_received": incident.connections_received,
        "disconnections": incident.disconnections,
        "too_many_connections_rejections": incident.too_many_connections,
        "temp_files": incident.temp_files, "temp_bytes": incident.temp_bytes, "top_temp_files": _top(incident.top_temp),
        "slowest_steps": _top(incident.slow_top), "slowest_bind_steps": _top(incident.bind_top), "slowest_parse_steps": _top(incident.parse_top),
        "phase_line_counts": dict(incident.phase_counts), "full_phase_logging": full_logging,
        "large_bind_parameter_sets": _top(incident.large_params),
        "autovacuum_runs": sum(incident.autovacuum.values()), "autovacuum_tables": incident.autovacuum.most_common(5),
        "statement_cancellations": dict(incident.cancels), "lock_waits": incident.lock_waits, "checkpoints": incident.checkpoints,
        "errors_in_window": dict(incident.errors_in_window), "prior_out_of_memory_errors": incident.prior_oom_errors,
    }
    victim = {
        "pid": victim_event.victim_pid, "leader_pid": victim_event.leader_pid, "process_type": victim_event.process_type or ("client backend" if victim_event.kind == "backend_oom" else ""),
        "signal": victim_event.signal, "signal_name": victim_event.signal_name, "session_id": victim_session, "user": identity.get("user", victim_event.record.user),
        "database": identity.get("db", victim_event.record.db), "client": identity.get("host", victim_event.record.host),
        "application": identity.get("application", ""), **captured_sql(statement), "statement_source": statement_source,
        "statement_status": "captured" if statement and not statement_source.startswith("last statement") else ("candidate" if statement else "not_captured"),
        "statement_note": "SQL is preserved exactly as supplied; upstream log truncation cannot be repaired." if statement else "No SQL was captured for this process. Check log_min_error_statement, log_error_verbosity, and the original untruncated export; a background-process victim may have no SQL.",
        "phase_at_death": phase, "request_size_bytes": victim_event.request_size, "allocation_context": victim_event.context_name,
    }
    causes = _rank_causes(kind, victim, memory, pressure, incident, phase)
    # A dump without verified session/time attribution is a clue, not high-confidence culprit evidence.
    if memory and (memory["attribution"] != "session_matched" or not memory["same_as_selected_victim"]):
        for cause in causes:
            if "dump" in cause["label"].lower() or "cache growth" in cause["label"].lower():
                cause["confidence"] = "low"
                cause["evidence"] += " Dump attribution is limited; do not treat this as the selected victim’s memory."
    blast = {"collateral_terminations": incident.collateral, "postmaster_reinitialized": incident.reinit,
             "connection_attempts_rejected_in_recovery": incident.in_recovery_rejections, "crash_recovery_seconds": redo_seconds,
             "seconds_until_ready": recovery_seconds, "ready_at": _iso(incident.ready_at), "last_known_up": _iso(incident.interrupted_at)}
    headline = _headline(kind, victim, phase, memory, blast, incident)
    confidence = causes[0]["confidence"] if causes else "low"
    result = {
        "id": incident.index, "kind": kind, "kind_label": KIND_LABEL[kind], "severity": severity, "confidence": confidence, "oom_corroborated": bool(kinds.get("rds_event")),
        "stream": incident.stream, "started_at": _iso(incident.first_ts), "ended_at": _iso(incident.ready_at or incident.last_primary_ts), "headline": headline,
        "primaries": [_primary_dict(event) for event in incident.primaries[:50]], "primary_count": len(incident.primaries),
        "victim": victim, "memory": memory, "blast_radius": blast, "pressure": pressure, "causes": causes,
    }
    result["query_attribution"] = query_attribution(incident)
    if kind == "backend_oom":
        finding = "Backend memory allocation failed"
        evidence = f"The log records out of memory for PID {victim.get('pid')}."
        if victim.get("allocation_context"):
            evidence += f" Allocation context: {victim['allocation_context']}."
        action = "Inspect this process's captured SQL and a PID-matched memory dump; host-wide exhaustion is not established."
    elif kind == "process_sigkill":
        finding = "Process killed; OOM cause not established"
        evidence = "SIGKILL is recorded; the uploaded log does not identify the signal sender."
        action = "Add the matching AWS memory-kill event or OS OOM record."
    else:
        finding = KIND_LABEL[kind]
        evidence = first.record.message
        action = "Check the captured error detail and HINT before changing configuration."
    result["conclusion"] = {"finding": finding, "evidence": evidence, "next_action": action,
                            "query_link": victim["statement_status"], "host_oom_proven": False}

    result["recommendations"] = advice.recommend(result, engine_hint)
    return result


def _primary_dict(event: PrimaryEvent) -> dict:
    return {"kind": event.kind, "at": _iso(event.ts), "level": event.record.level, "pid": event.victim_pid or event.record.pid,
            "process_type": event.process_type, "signal": event.signal, "leader_pid": event.leader_pid,
            "user": event.record.user, "database": event.record.db, "client": event.record.host,
            "message": _trim(event.record.message, 300), "detail": _trim(event.record.detail, 600), "where": event.record.where,
            "request_size_bytes": event.request_size, "allocation_context": event.context_name,
            "sqlstate": event.record.sqlstate, "session_id": event.record.session_id if event.victim_pid == event.record.pid else "",
            "query_id": event.record.query_id if event.victim_pid == event.record.pid else ""}


def _severity(kind: str, incident: Incident, ooms: list[PrimaryEvent]) -> str:
    if kind == "rds_event" or incident.reinit or any(e.record.level == "PANIC" for e in ooms):
        return "critical"
    if kind in ("fork_failure", "process_sigkill") or any(e.record.level == "FATAL" for e in ooms) or incident.too_many_connections:
        return "high"
    if kind in ("backend_oom", "shared_memory_exhausted", "dynamic_shared_memory", "crash_signal"):
        return "medium"
    return "low"


def _rank_causes(kind: str, victim: dict, memory: dict | None, pressure: dict, incident: Incident, phase: dict) -> list[dict]:
    causes: list[dict] = []

    def add(label: str, evidence: str, confidence: str, weight: int) -> None:
        causes.append({"label": label, "evidence": evidence, "confidence": confidence, "classification": "hypothesis", "_w": weight})

    dominant = memory["dominant_category"] if memory else None
    bind_phase = False
    if dominant == "protocol":
        add("Protocol / message memory dominated the captured dump", memory["dominant_meaning"] + " Unprefixed dumps are associated by proximity only." if memory["attribution"] == "proximity_only" else memory["dominant_meaning"], "medium", 88)
    if dominant == "planning":
        add("Parser / protocol / planner-associated memory dominated the dump",
            f"{memory['category_shares_pct'].get('planning')}% of {_human(memory['grand_total_bytes'])} sat in planner contexts; top: " + ", ".join(f"{c['name']} {_human(c['total'])}" for c in memory["top_contexts"][:3]),
            "high", 90)
    if dominant == "relcache_plancache":
        add("Per-connection relcache / plan cache growth (many relations or cached generic plans)",
            f"{memory['category_shares_pct'].get('relcache_plancache')}% of the dump; {memory['index_info_contexts']} 'index info' contexts and {memory['cached_plans']} cached plans in one backend. The window contains {pressure['distinct_backend_pids_before_incident']} logged PIDs; this is not a concurrent-session count or evidence that other backends hold the same memory.",
            "high", 85)
    if dominant == "hash_join_aggregate":
        add("Hash-associated memory dominated the captured dump",
            f"{memory['category_shares_pct'].get('hash_join_aggregate')}% of the dump in hash contexts; check row estimates on the build side and work_mem x hash_mem_multiplier x parallel workers.",
            "high", 85)
    if dominant in ("execution", "sort_index_build", "portal_cursor", "transaction_triggers", "logical_replication", "maintenance", "jit") and memory:
        add(f"{dominant.replace('_', ' ').title()} memory dominated the dump", memory["dominant_meaning"], "high", 80)
    if victim.get("statement") and victim.get("process_type") == "client backend":
        add("SQL captured for the failed process" if victim.get("statement_status") == "captured" else "Earlier SQL candidate for this PID (not proven active at failure)",
            f"{victim['statement_source']}: {_trim(victim['statement'], 200)}", "medium" if victim.get("statement_status") == "captured" else "low", 70)
    if victim.get("leader_pid"):
        add("Parallel query: the worker died but the leader's plan drove the memory",
            f"Victim was a parallel worker for PID {victim['leader_pid']}; each worker gets its own work_mem per node.", "high", 75)
    if kind == "process_sigkill" and victim.get("process_type") not in ("client backend", ""):
        add("Background process received SIGKILL; memory cause needs corroboration",
            "SIGKILL does not identify its sender or establish host OOM. Correlate AWS memory events and OS telemetry; the victim is not necessarily the largest consumer.",
            "medium", 65)
    if pressure["temp_bytes"] >= 1 << 30 or pressure["temp_files"] >= 50:
        add("Heavy work_mem spilling before the incident",
            f"{pressure['temp_files']} temp files / {_human(pressure['temp_bytes'])} written in the window. Spills do not establish host memory exhaustion or identify its cause.", "medium", 60)
    if pressure["slowest_bind_steps"]:
        slowest = pressure["slowest_bind_steps"][0]
        if slowest["ms"] >= 500:
            add("Long Bind (planning) durations in the window",
                f"Slowest bind took {slowest['ms']} ms on PID {slowest['pid']}: {slowest['query']}", "medium", 60)
    if pressure["large_bind_parameter_sets"]:
        biggest = pressure["large_bind_parameter_sets"][0]
        add("Very large bind parameter payloads",
            f"{_human(biggest['param_bytes'])} of parameters in one {biggest['phase']} on PID {biggest['pid']}; parameter text is copied into MessageContext during Bind.", "medium", 58)
    if pressure["connections_authorized"] >= 100 or pressure["too_many_connections_rejections"]:
        add("Connection storm",
            f"{pressure['connections_authorized']} connections authorised and {pressure['too_many_connections_rejections']} rejected in the window; each new backend costs several MB before it runs anything.", "medium", 55)
    if pressure["prior_out_of_memory_errors"]:
        add("Earlier out-of-memory errors in the lookback window",
            f"{pressure['prior_out_of_memory_errors']} earlier errors were logged; this may indicate broader pressure but does not prove host exhaustion or distinct affected backends.", "medium", 50)
    if pressure["autovacuum_runs"] >= 5:
        add("Autovacuum / analyze activity overlapping the incident",
            f"{pressure['autovacuum_runs']} automatic vacuum/analyze runs; each worker holds up to autovacuum_work_mem.", "low", 30)
    if kind == "shared_memory_exhausted":
        add("Shared memory allocation failed", "Review the captured HINT before attributing this to lock-table capacity; the generic error alone does not identify the shared-memory consumer.", "medium", 90)
    if kind == "dynamic_shared_memory":
        add("Parallel query DSM segment could not be created", "Dynamic shared memory for parallel workers (hash tables, bitmap scans) ran out of space on the host.", "high", 90)
    if kind == "fork_failure":
        add("Host memory exhausted when forking new backends", "The postmaster reported Cannot allocate memory when forking. Host memory, process limits, and overcommit policy require external verification.", "high", 90)
    if not causes:
        add("Insufficient log evidence to attribute the memory", "Correlate with Enhanced Monitoring (per-process RSS), Performance Insights and CloudWatch FreeableMemory/SwapUsage at the timestamp.", "low", 10)
    causes.sort(key=lambda item: item["_w"], reverse=True)
    for rank, cause in enumerate(causes, start=1):
        cause["rank"] = rank
        cause.pop("_w")
    return causes


def _headline(kind: str, victim: dict, phase: dict, memory: dict | None, blast: dict, incident: Incident) -> str:
    when = _iso(incident.first_ts) or "unknown time"
    who = victim.get("process_type") or "backend"
    pid = victim.get("pid")
    ident = f"{victim.get('user') or '?'}@{victim.get('database') or '?'}"
    if kind == "process_sigkill":
        tail = f"; {blast['collateral_terminations']} sessions terminated" if blast["collateral_terminations"] else ""
        ready = f", back after {blast['seconds_until_ready']}s" if blast.get("seconds_until_ready") is not None else ""
        phase_txt = f" while in {phase['phase']}" if phase.get("phase") not in (None, "unknown") and who == "client backend" else ""
        restart = "; postmaster reinitialization observed" if blast["postmaster_reinitialized"] else "; restart not established in supplied logs"
        return f"{when}: SIGKILL observed for {who} PID {pid} ({ident}){phase_txt}; OOM cause unconfirmed{restart}{tail}{ready}."
    if kind == "backend_oom":
        ctx = f" in {victim['allocation_context']}" if victim.get("allocation_context") else ""
        dom = f"; dump dominated by {memory['dominant_category']}" if memory else ""
        return f"{when}: backend PID {pid} ({ident}) failed a {_human(victim.get('request_size_bytes'))} allocation{ctx}{dom}."
    return f"{when}: {KIND_LABEL[kind]} (PID {pid}, {ident})."


def analyze(sources: list[LogSource], lookback_minutes: int = 10, gap_seconds: int = 120, lookahead_minutes: int = 5,
            instance: str = "", engine_hint: str = "aurora-postgresql") -> dict:
    bind_failures = investigate_bind(sources)
    scan_result = scan(sources)
    incidents = group_incidents(scan_result, gap_seconds, lookback_minutes, lookahead_minutes)
    collect_context(sources, incidents, scan_result)
    diagnosed = [diagnose(incident, lookback_minutes, engine_hint) for incident in incidents]
    by_kind = Counter(item["kind"] for item in diagnosed)
    by_severity = Counter(item["severity"] for item in diagnosed)
    span = None
    if scan_result.first_ts and scan_result.last_ts:
        span = round((scan_result.last_ts - scan_result.first_ts).total_seconds() / 60.0, 1)
    notes = ["SIGKILL is an observed signal, not proof of an OOM-killer decision. Confirm with AWS events or OS telemetry.", "SQL is not reconstructed when absent from the uploaded logs. Review recovered text before sharing reports; it may contain sensitive values."]
    if not scan_result.first_ts:
        notes.append("No timestamps were recognised; incidents were grouped by line proximity instead of time.")
    if scan_result.invalid_alloc:
        notes.append(f"{scan_result.invalid_alloc} 'invalid memory alloc request size' errors seen: these report invalid allocation sizes, not proof of host memory exhaustion; inspect the exact request and surrounding error.")
    if not scan_result.phase_logging_seen:
        notes.append("No parse/bind/execute duration lines found. Capture phase and error-statement logs on a controlled test system; missing completions alone cannot prove the failure phase.")
    if scan_result.versions:
        notes.append("PostgreSQL versions seen at startup: " + ", ".join(scan_result.versions))
    standalone_recovery = [{"kind": name, "at": _iso(record.ts), "where": record.where, "stream": record.stream}
                           for name, record in scan_result.lifecycle
                           if name in ("reinit","interrupted","not_shutdown","starting","ready","redo_start","redo_done")
                           and not any(i.contains(record) for i in incidents)]
    if standalone_recovery:
        notes.append(f"{len(standalone_recovery)} startup/recovery markers outside recognized memory-incident windows. Cause not established.")
    if scan_result.records_without_timestamp:
        notes.append(f"{scan_result.records_without_timestamp} records lack recognized timestamps (including unprefixed dumps); time correlation may be incomplete.")
    headline = (f"{len(diagnosed)} memory incident(s): " + ", ".join(f"{count} x {KIND_LABEL[kind]}" for kind, count in by_kind.most_common())) if diagnosed else ("No out-of-memory signatures; startup/recovery evidence found, cause not established." if standalone_recovery else "No out-of-memory signatures recognized; evidence insufficient to establish health.")
    return {
        "tool": {"name": "aurora-oom-finder", "version": TOOL_VERSION},
        "input": {
            "instance": instance or ", ".join(sorted(scan_result.streams)) or "", "engine": engine_hint,
            "sources": [{"name": source.name, "kind": source.kind} for source in sources], "records": scan_result.records,
            "first_timestamp": _iso(scan_result.first_ts), "last_timestamp": _iso(scan_result.last_ts), "span_minutes": span,
            "level_counts": dict(scan_result.level_counts), "postgres_versions": scan_result.versions,
            "aurora_markers": scan_result.aurora_markers, "log_streams": sorted(scan_result.streams),
        },
        "summary": {"incident_count": len(diagnosed), "by_kind": dict(by_kind), "by_severity": dict(by_severity), "headline": headline,
                    "worst_severity": max((item["severity"] for item in diagnosed), key=lambda s: SEVERITY_RANK[s], default="review" if standalone_recovery else "unknown")},
        "incidents": diagnosed,
        "bind_failures": bind_failures,
        "unassociated_recovery_markers": standalone_recovery,
        "notes": notes,
    }


def _iso(value: datetime | None) -> str | None:
    return value.isoformat(sep=" ", timespec="seconds") if value else None


def _trim(text: str | None, limit: int = 500) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _human(size: int | None) -> str:
    if size is None:
        return "unknown size"
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"
