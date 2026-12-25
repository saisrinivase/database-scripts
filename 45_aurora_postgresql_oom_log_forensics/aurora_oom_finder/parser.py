"""Turn Aurora PostgreSQL log files into LogRecord objects.

Accepted inputs:
  * plain postgresql.log text with the RDS/Aurora prefix  %t:%r:%u@%d:[%p]:
  * community prefixes such as  %m [%p]  or  %m [%p] %u@%d
  * csvlog files (log_destination = csvlog)
  * CloudWatch Logs exports: get-log-events / filter-log-events JSON,
    Logs Insights CSV/JSON, S3 export text lines
  * .gz members and .zip bundles of any of the above

Memory-context dumps written to stderr before an "out of memory" error
carry no prefix; they are surfaced as pseudo-records with level MEMCTX so
the analyzer can glue them to the error that follows.
"""

from __future__ import annotations

import csv
import gzip
import io
import json
import re
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterator

PRIMARY_LEVELS = frozenset({"LOG", "ERROR", "FATAL", "PANIC", "WARNING", "NOTICE", "INFO"})
ATTACHMENT_LEVELS = frozenset({"DETAIL", "HINT", "STATEMENT", "CONTEXT", "QUERY", "LOCATION"})
LEVEL_ALTERNATION = (
    r"(?P<level>LOG|ERROR|FATAL|PANIC|WARNING|NOTICE|INFO|DEBUG[1-5]?|"
    r"DETAIL|HINT|STATEMENT|CONTEXT|QUERY|LOCATION)"
)
TS_PATTERN = (
    r"(?P<ts>\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d{1,6})?)"
    r"(?:Z|(?: ?(?P<tz>[A-Z][A-Z0-9]{1,4}|[+-]\d{2}(?::?\d{2})?)))?"
)

# %t:%r:%u@%d:[%p]:  (Aurora/RDS default), optionally with %e before the level.
RDS_LINE = re.compile(
    rf"^{TS_PATTERN}:(?P<host>.*?):(?P<user>[^:@]*)@(?P<db>[^:]*):\[(?P<pid>\d+)\]:"
    rf"(?:(?P<sqlstate>[0-9A-Z]{{5}}):)?{LEVEL_ALTERNATION}:\s{{0,2}}(?P<msg>.*)$"
)
# %m [%p]  and  %m [%p] %u@%d
COMMUNITY_LINE = re.compile(
    rf"^{TS_PATTERN} \[(?P<pid>\d+)\](?:[ :-]+(?P<user>[^@\s]*)@(?P<db>\S*))?[ :]*"
    rf"{LEVEL_ALTERNATION}:\s{{0,2}}(?P<msg>.*)$"
)
GENERIC_PID_LINE = re.compile(
    rf"^(?:{TS_PATTERN})?[^\[]*\[(?P<pid>\d+)\][^A-Z]*{LEVEL_ALTERNATION}:\s{{0,2}}(?P<msg>.*)$"
)
BARE_LEVEL_LINE = re.compile(rf"^(?:{TS_PATTERN}[ :]+)?{LEVEL_ALTERNATION}:\s{{0,2}}(?P<msg>.*)$")
CLOUDWATCH_EXPORT_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s+(?=\d{4}-\d{2}-\d{2}[ T])")

# Memory context statistics (both the <=13 indented form and the 14+ "level: N;" form).
MEMCTX_LINE = re.compile(
    r"^(?P<indent>\s*)(?:level:\s*(?P<level>\d+);\s*)?(?P<name>.+?): (?P<total>\d+) total in "
    r"(?P<blocks>\d+) blocks; (?P<free>\d+) free \((?P<chunks>\d+) chunks\); (?P<used>\d+) used"
    r"(?:: (?P<ident>.*))?$",
    re.S,
)
MEMCTX_MORE_LINE = re.compile(
    r"^\s*(?:level:\s*(?P<level>\d+);\s*)?(?P<count>\d+) more child contexts containing "
    r"(?P<total>\d+) total in (?P<blocks>\d+) blocks; (?P<free>\d+) free \((?P<chunks>\d+) chunks\); "
    r"(?P<used>\d+) used$"
)
MEMCTX_GRAND_LINE = re.compile(
    r"^Grand total: (?P<total>\d+) bytes in (?P<blocks>\d+) blocks; (?P<free>\d+) free "
    r"\((?P<chunks>\d+) chunks\); (?P<used>\d+) used$"
)

CSVLOG_COLUMNS = (
    "log_time", "user_name", "database_name", "process_id", "connection_from", "session_id",
    "session_line_num", "command_tag", "session_start_time", "virtual_transaction_id",
    "transaction_id", "error_severity", "sql_state_code", "message", "detail", "hint",
    "internal_query", "internal_query_pos", "context", "query", "query_pos", "location",
    "application_name", "backend_type", "leader_pid", "query_id",
)

_KNOWN_TZ = {"UTC": timezone.utc, "GMT": timezone.utc, "Z": timezone.utc}


@dataclass(slots=True)
class LogRecord:
    ts: datetime | None
    pid: int | None
    level: str
    message: str
    source: str
    line_no: int
    seq: int = 0
    user: str = ""
    db: str = ""
    host: str = ""
    sqlstate: str = ""
    detail: str = ""
    hint: str = ""
    statement: str = ""
    context: str = ""
    backend_type: str = ""
    application: str = ""
    stream: str = ""
    session_id: str = ""
    query_id: str = ""
    leader_pid: int | None = None

    @property
    def where(self) -> str:
        return f"{self.source}:{self.line_no}"


@dataclass
class LogSource:
    """A re-openable text log. Analysis is two-pass, so sources must be re-iterable."""

    name: str
    opener: Callable[[], io.TextIOBase]
    kind: str  # text | csvlog | cloudwatch_json | cloudwatch_csv
    stream: str = ""

    def open(self) -> io.TextIOBase:
        return self.opener()


def parse_timestamp(text: str | None, tz: str | None) -> datetime | None:
    if not text:
        return None
    text = text.replace("T", " ").replace(",", ".")
    try:
        value = datetime.strptime(text, "%Y-%m-%d %H:%M:%S.%f") if "." in text else datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    zone = timezone.utc
    if tz and tz not in _KNOWN_TZ:
        offset = re.fullmatch(r"([+-])(\d{2}):?(\d{2})?", tz)
        if not offset:
            return None  # Never assume an unfamiliar timezone is UTC.
        if offset:
            sign = 1 if offset.group(1) == "+" else -1
            try:
                zone = timezone(sign * timedelta(hours=int(offset.group(2)), minutes=int(offset.group(3) or 0)))
            except ValueError:
                return None
    return value.replace(tzinfo=zone)


def _memctx_record(line: str, source: str, line_no: int, ts: datetime | None) -> LogRecord | None:
    stripped = line.rstrip("\r\n")
    if MEMCTX_GRAND_LINE.match(stripped) or MEMCTX_MORE_LINE.match(stripped) or MEMCTX_LINE.match(stripped):
        return LogRecord(ts=ts, pid=None, level="MEMCTX", message=stripped, source=source, line_no=line_no)
    return None


def parse_text_lines(lines, source: str, fallback_ts: datetime | None = None,
                     line_offset: int = 0) -> Iterator[LogRecord]:
    """State machine over text lines. Attachments (DETAIL/HINT/STATEMENT/...) always
    follow their primary line because PostgreSQL writes an ereport as one chunk."""
    current: LogRecord | None = None
    current_field = "message"
    for index, raw in enumerate(lines, start=1 + line_offset):
        stream = ""
        if isinstance(raw, tuple):
            raw, fallback_ts, stream = raw
        line = CLOUDWATCH_EXPORT_PREFIX.sub("", raw.rstrip("\r\n"))
        if not line.strip():
            continue
        match = RDS_LINE.match(line) or COMMUNITY_LINE.match(line) or GENERIC_PID_LINE.match(line) or BARE_LEVEL_LINE.match(line)
        if match:
            groups = match.groupdict()
            level = groups["level"]
            # VERBOSE log output can put SQLSTATE immediately after severity.
            msg = groups["msg"]
            code = groups.get("sqlstate") or ""
            verbose = re.match(r"^([0-9A-Z]{5}):\s+(.*)$", msg) if level in ("ERROR","FATAL","PANIC") else None
            if verbose:
                code, msg = verbose.groups()
            ts = parse_timestamp(groups.get("ts"), groups.get("tz")) or fallback_ts
            if (level in ATTACHMENT_LEVELS and current is not None and current.stream == stream
                    and current.level in PRIMARY_LEVELS
                    and (current.pid == _int(groups.get("pid")) or groups.get("pid") is None)
                    and (ts is None or current.ts is None or 0 <= (ts-current.ts).total_seconds() <= 5)):
                current_field = {"DETAIL": "detail", "HINT": "hint", "STATEMENT": "statement",
                                 "CONTEXT": "context", "QUERY": "statement", "LOCATION": "context"}[level]
                existing = getattr(current, current_field)
                setattr(current, current_field, (existing + "\n" if existing else "") + groups["msg"])
                continue
            if current is not None:
                yield current
            current = LogRecord(
                ts=ts, pid=_int(groups.get("pid")), level=level, message=msg, source=source,
                line_no=index, user=groups.get("user") or "", db=groups.get("db") or "",
                host=groups.get("host") or "", sqlstate=code, stream=stream,
            )
            current_field = "message"
            continue
        memctx = _memctx_record(line, source, index, fallback_ts)
        if memctx is not None:
            if current is not None:
                yield current
                current = None
            memctx.stream = stream
            yield memctx
            continue
        if current is not None:
            setattr(current, current_field, getattr(current, current_field) + "\n" + line)
    if current is not None:
        yield current


def parse_csvlog(handle, source: str) -> Iterator[LogRecord]:
    reader = csv.reader(handle)
    for index, row in enumerate(reader, start=1):
        if len(row) < 14:
            continue
        row = dict(zip(CSVLOG_COLUMNS, row))
        ts_match = re.match(TS_PATTERN, row["log_time"])
        ts = parse_timestamp(ts_match.group("ts"), ts_match.group("tz")) if ts_match else None
        yield LogRecord(
            ts=ts, pid=_int(row["process_id"]), level=row["error_severity"] or "LOG", message=row["message"],
            source=source, line_no=index, user=row["user_name"], db=row["database_name"],
            host=row["connection_from"], sqlstate=row["sql_state_code"], detail=row.get("detail", ""),
            hint=row.get("hint", ""), statement=row.get("query", ""), context=row.get("context", ""),
            backend_type=row.get("backend_type", ""), application=row.get("application_name", ""),
            session_id=row.get("session_id", ""), query_id=row.get("query_id", ""),
            leader_pid=_int(row.get("leader_pid")),
        )


def _jsonlog_record(row: dict, source: str, line_no: int, stream: str = "",
                    fallback_ts: datetime | None = None) -> LogRecord:
    match = re.match(TS_PATTERN, str(row.get("timestamp", "")))
    ts = parse_timestamp(match.group("ts"), match.group("tz")) if match else fallback_ts
    def value(key):
        return str(row.get(key) or "")
    return LogRecord(ts=ts, pid=_int(row.get("pid")), level=value("error_severity") or "LOG",
                     message=value("message"), source=source, line_no=line_no,
                     user=value("user"), db=value("dbname"), host=value("remote_host"),
                     sqlstate=value("state_code"), detail=value("detail"), hint=value("hint"),
                     statement=value("statement"), context=value("context"),
                     backend_type=value("backend_type"), application=value("application_name"),
                     session_id=value("session_id"), query_id=value("query_id"),
                     leader_pid=_int(row.get("leader_pid")), stream=stream)


def iter_cloudwatch_events(payload, inherited_stream: str = "") -> Iterator[tuple[datetime | None, str, str]]:
    """Yield (timestamp, message, log_stream) from any CloudWatch-shaped JSON."""
    if isinstance(payload, list):
        if payload and all(isinstance(item, dict) and "field" in item and "value" in item for item in payload):
            yield from iter_cloudwatch_events({item["field"]: item["value"] for item in payload}, inherited_stream)
            return
        for item in payload:
            yield from iter_cloudwatch_events(item, inherited_stream)
        return
    if not isinstance(payload, dict):
        return
    stream = str(payload.get("logStreamName", payload.get("@logStream", inherited_stream)))
    message = payload.get("message", payload.get("@message"))
    if isinstance(message, str):
        raw_ts = payload.get("timestamp", payload.get("@timestamp"))
        ts = None
        if isinstance(raw_ts, (int, float)):
            ts = datetime.fromtimestamp(raw_ts / 1000.0, tz=timezone.utc)
        elif isinstance(raw_ts, str):
            match = re.match(TS_PATTERN, raw_ts)
            ts = parse_timestamp(match.group("ts"), match.group("tz")) if match else None
        yield ts, message, stream
        return
    containers = ("events", "results", "logEvents", "Records")
    for key in containers:
        if key in payload:
            yield from iter_cloudwatch_events(payload[key], stream)
    if not any(key in payload for key in containers):
        for value in payload.values():
            if isinstance(value, (list, dict)):
                yield from iter_cloudwatch_events(value, stream)


def parse_cloudwatch_json(handle, source: str) -> Iterator[LogRecord]:
    text = handle.read()
    stripped = text.lstrip()
    documents: list = []
    try:
        documents.append(json.loads(stripped))
    except json.JSONDecodeError:
        for line in stripped.splitlines():
            line = line.strip()
            if line:
                try:
                    documents.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    events = []
    for index, document in enumerate(documents, 1):
        rows = document if isinstance(document, list) else [document]
        for row in rows:
            if isinstance(row, dict) and "error_severity" in row:
                yield _jsonlog_record(row, source, index)
            else:
                events.extend(iter_cloudwatch_events(row))
    yield from _records_from_events(events, source)


def parse_cloudwatch_csv(handle, source: str) -> Iterator[LogRecord]:
    reader = csv.DictReader(handle)
    message_key = next((key for key in reader.fieldnames or () if key.strip("@").lower() == "message"), None)
    ts_key = next((key for key in reader.fieldnames or () if key.strip("@").lower() == "timestamp"), None)
    stream_key = next((key for key in reader.fieldnames or () if key.strip("@").lower() in ("logstream", "logstreamname")), None)

    def events():
        for row in reader:
            raw_ts = row.get(ts_key, "") if ts_key else ""
            match = re.match(TS_PATTERN, raw_ts or "")
            ts = parse_timestamp(match.group("ts"), match.group("tz")) if match else None
            if ts is None and raw_ts and raw_ts.isdigit():
                ts = datetime.fromtimestamp(int(raw_ts) / 1000.0, tz=timezone.utc)
            yield ts, row.get(message_key, ""), row.get(stream_key, "") if stream_key else ""

    yield from _records_from_events(events(), source)


def _records_from_events(events, source: str) -> Iterator[LogRecord]:
    # A single PostgreSQL error can be split into several CloudWatch events.
    # Keep one parser state per stream so DETAIL/STATEMENT and multiline SQL survive,
    # without joining identical PIDs from different database instances.
    streams: dict[str, list] = {}
    for ts, message, stream in events:
        streams.setdefault(stream, []).append((ts, message))
    for stream, entries in streams.items():
        # CloudWatch exports can be reverse chronological; attachment order matters.
        entries.sort(key=lambda item: (item[0] is None, item[0] or datetime.max.replace(tzinfo=timezone.utc)))
        lines = []
        for index, (ts, message) in enumerate(entries, 1):
            try:
                row = json.loads(message)
            except (ValueError, TypeError):
                row = None
            if isinstance(row, dict) and "error_severity" in row:
                # Structured jsonlog carries its own error/statement association.
                yield _jsonlog_record(row, source, index, stream, ts)
            else:
                lines.extend((line, ts, stream) for line in (message.splitlines() or [message]))
        yield from parse_text_lines(lines, source)


# ---------------------------------------------------------------------------
# Source discovery
# ---------------------------------------------------------------------------

def sniff_kind(name: str, head: bytes) -> str:
    text = head.lstrip()
    lowered = name.lower()
    if text[:1] in (b"{", b"["):
        return "cloudwatch_json"
    if lowered.endswith(".csv"):
        first_line = text.split(b"\n", 1)[0].decode("utf-8", "replace").lower()
        if "message" in first_line and ("timestamp" in first_line or first_line.startswith("@")):
            return "cloudwatch_csv"
        return "csvlog"
    return "text"


def _text_opener(data_factory: Callable[[], bytes]) -> Callable[[], io.TextIOBase]:
    def opener():
        return io.TextIOWrapper(io.BytesIO(data_factory()), encoding="utf-8", errors="replace", newline="")
    return opener


def _file_opener(path: Path, gz: bool) -> Callable[[], io.TextIOBase]:
    def opener():
        if gz:
            return io.TextIOWrapper(gzip.open(path, "rb"), encoding="utf-8", errors="replace", newline="")
        return open(path, "r", encoding="utf-8", errors="replace", newline="")
    return opener


def sources_from_bytes(name: str, data: bytes, max_members: int = 500) -> list[LogSource]:
    """Expand an uploaded blob (possibly .gz or .zip) into log sources."""
    if data[:4] == b"PK\x03\x04":
        sources: list[LogSource] = []
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for info in archive.infolist()[:max_members]:
                if info.is_dir() or info.file_size == 0:
                    continue
                member = archive.read(info)
                sources.extend(sources_from_bytes(f"{name}!{info.filename}", member, max_members))
        return sources
    if data[:2] == b"\x1f\x8b":
        try:
            data = gzip.decompress(data)
        except (OSError, EOFError):
            return []
        name = re.sub(r"\.gz$", "", name, flags=re.I)
    if not data.strip():
        return []
    kind = sniff_kind(name, data[:4096])
    return [LogSource(name=name, opener=_text_opener(lambda: data), kind=kind)]


def sources_from_paths(paths: list[Path]) -> list[LogSource]:
    sources: list[LogSource] = []
    for path in paths:
        if path.is_dir():
            sources.extend(sources_from_paths(sorted(p for p in path.iterdir() if p.is_file())))
            continue
        with open(path, "rb") as handle:
            head = handle.read(4096)
        if head[:4] == b"PK\x03\x04":
            sources.extend(sources_from_bytes(path.name, path.read_bytes()))
            continue
        gz = head[:2] == b"\x1f\x8b"
        if gz:
            with gzip.open(path, "rb") as handle:
                head = handle.read(4096)
        name = re.sub(r"\.gz$", "", path.name, flags=re.I) if gz else path.name
        sources.append(LogSource(name=name, opener=_file_opener(path, gz), kind=sniff_kind(name, head)))
    return sources


def iter_records(sources: list[LogSource]) -> Iterator[LogRecord]:
    """Single pass over all sources in the given order; seq is a global ordinal."""
    seq = 0
    for source in sources:
        with source.open() as handle:
            if source.kind == "csvlog":
                records = parse_csvlog(handle, source.name)
            elif source.kind == "cloudwatch_json":
                records = parse_cloudwatch_json(handle, source.name)
            elif source.kind == "cloudwatch_csv":
                records = parse_cloudwatch_csv(handle, source.name)
            else:
                records = parse_text_lines(handle, source.name)
            for record in records:
                seq += 1
                record.seq = seq
                yield record


def _int(value) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None
