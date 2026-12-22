"""Explicit Bind failures; completion records never prove a failure stage."""
import re

from .parser import iter_records
from .sql_text import captured_sql

PARAM_COUNT = re.compile(r'bind message supplies \d+ parameters, but prepared statement "(?P<name>[^"]*)" requires \d+', re.I)
FORMAT = re.compile(r'^(?:bind message has \d+ (?:parameter|result) formats? but \d+ parameters|incorrect binary data format in bind parameter \d+)\b', re.I)
PARAM_CONTEXT = re.compile(r'\b(?:unnamed|named) portal parameter \$\d+\b', re.I)
STEP = re.compile(r'^(?:duration: [\d.]+ ms\s+)?(?P<phase>parse|bind|execute) (?P<name>[^:]+):\s*(?P<sql>.*)$', re.S)


def investigate_bind(sources):
    records = list(iter_records(sources))
    records.sort(key=lambda r: (r.ts is None, r.ts.isoformat() if r.ts else '', r.seq))
    prepared = {}
    timelines = {}
    failures = []
    for record in records:
        # Session identity is mandatory for recovering SQL from a different record.
        key = (record.stream, record.pid, record.session_id)
        step = STEP.match(record.message)
        if step:
            timeline = timelines.setdefault(key, [])
            timeline.append({'phase': step['phase'], 'at': str(record.ts or ''),
                             'where': record.where, 'name': step['name'],
                             'status': 'completed' if record.message.startswith('duration:') else 'logged'})
            del timeline[:-12]
            if record.session_id and step['phase'] == 'parse' and step['sql']:
                prepared[(key, step['name'])] = (step['sql'], record.where)
        if record.level not in ('ERROR', 'FATAL', 'PANIC'):
            continue
        count = PARAM_COUNT.search(record.message)
        explicit = bool(count or FORMAT.search(record.message) or PARAM_CONTEXT.search(record.context))
        if not explicit:
            continue
        sql, sql_where = record.statement, record.where
        association = 'attached_to_error' if sql else 'not_captured'
        if not sql and count and record.session_id:
            saved = prepared.get((key, count['name'] or '<unnamed>'))
            if saved:
                sql, sql_where = saved
                association = 'same_session_named_parse'
        failures.append({
            'pid': record.pid, 'session_id': record.session_id, 'stream': record.stream,
            'at': str(record.ts or ''), 'where': record.where,
            'stage': 'bind', 'stage_evidence': 'explicit_error_or_parameter_context',
            'message': record.message, 'sqlstate': record.sqlstate,
            **captured_sql(sql), 'statement_source': sql_where if sql else '',
            'statement_association': association, 'timeline': list(timelines.get(key, [])),
            'oom_observed': record.message.startswith('out of memory'),
            'restart_cause_proven': False,
            'conclusion': 'Bind processing failed; database-restart causality is not established.',
            'next_action': ('Inspect the captured parameter count/format and application binding types.'
                            if not record.message.startswith('out of memory') else
                            'Correlate the allocation failure with a session-matched memory dump and AWS memory telemetry.'),
        })
    return failures
