"""Memory-context dump parsing and classification.

PostgreSQL dumps MemoryContextStats to stderr right before raising
"out of memory". The names of the biggest contexts tell you which stage of
the backend owned the memory: planning (MessageContext, CachedPlan),
execution (ExecutorState, HashBatchContext, TupleSort), relcache/plan cache
(CacheMemoryContext, index info), and so on.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

from .parser import MEMCTX_GRAND_LINE, MEMCTX_LINE, MEMCTX_MORE_LINE, LogRecord


@dataclass(slots=True)
class ContextLine:
    name: str
    level: int
    total: int
    used: int
    ident: str = ""


@dataclass
class MemoryDump:
    contexts: list[ContextLine] = field(default_factory=list)
    hidden_children: int = 0
    hidden_used: int = 0
    grand_total: int = 0
    grand_used: int = 0
    first_where: str = ""
    pid: int | None = None
    attribution: str = "proximity_only"
    last_seq: int = 0
    last_ts: datetime | None = None
    source: str = ""
    session_id: str = ""

    @property
    def complete(self) -> bool:
        return self.grand_total > 0

    def top_by_name(self, limit: int = 8) -> list[dict]:
        """Aggregate used bytes by context name (a dump can hold hundreds of 'index info')."""
        totals: dict[str, dict] = {}
        for ctx in self.contexts:
            entry = totals.setdefault(ctx.name, {"name": ctx.name, "used": 0, "total": 0, "count": 0, "idents": []})
            entry["used"] += ctx.used
            entry["total"] += ctx.total
            entry["count"] += 1
            if ctx.ident and len(entry["idents"]) < 3 and ctx.ident not in entry["idents"]:
                entry["idents"].append(ctx.ident[:160])
        ranked = sorted(totals.values(), key=lambda item: item["total"], reverse=True)
        denominator = self.grand_total or sum(item["total"] for item in ranked) or 1
        for item in ranked:
            item["share_pct"] = round(100.0 * item["total"] / denominator, 1)
            item["category"] = classify_context(item["name"])
        return ranked[:limit]

    def category_shares(self) -> dict[str, float]:
        totals: dict[str, int] = {}
        for ctx in self.contexts:
            totals[classify_context(ctx.name)] = totals.get(classify_context(ctx.name), 0) + ctx.total
        denominator = self.grand_total or sum(totals.values()) or 1
        return {key: round(100.0 * value / denominator, 1) for key, value in sorted(totals.items(), key=lambda kv: kv[1], reverse=True)}


def parse_context_line(message: str) -> tuple[str, dict] | None:
    """Return ('context'|'more'|'grand', fields) if the message is a dump line."""
    text = message.rstrip()
    grand = MEMCTX_GRAND_LINE.match(text)
    if grand:
        return "grand", {key: int(value) for key, value in grand.groupdict().items()}
    more = MEMCTX_MORE_LINE.match(text)
    if more:
        return "more", {key: int(value) if value is not None else 0 for key, value in more.groupdict().items()}
    ctx = MEMCTX_LINE.match(text)
    if ctx:
        level = int(ctx.group("level")) if ctx.group("level") else len(ctx.group("indent")) // 2
        return "context", {
            "name": ctx.group("name").strip(), "level": level, "total": int(ctx.group("total")),
            "used": int(ctx.group("used")), "ident": (ctx.group("ident") or "").strip(),
        }
    return None


class DumpAssembler:
    """Collects consecutive dump lines into MemoryDump objects.

    Unprefixed stderr dumps (the out-of-memory path) have no PID, so they are
    kept as the 'orphan' dump and handed to the next out-of-memory error.
    Prefixed dumps (pg_log_backend_memory_contexts) are kept per PID.
    """

    MAX_LINES = 20000

    def __init__(self) -> None:
        self.orphan: MemoryDump | None = None
        self.by_pid: dict[int, MemoryDump] = {}

    def feed(self, record: LogRecord) -> bool:
        parsed = parse_context_line(record.message)
        if parsed is None:
            return False
        kind, fields = parsed
        target = self._target(record, kind, fields)
        target.last_seq, target.last_ts, target.source = record.seq, record.ts, record.source
        if record.session_id:
            target.session_id = record.session_id
        if kind == "context":
            if len(target.contexts) < self.MAX_LINES:
                target.contexts.append(ContextLine(fields["name"], fields["level"], fields["total"], fields["used"], fields["ident"]))
        elif kind == "more":
            target.hidden_children += fields["count"]
            target.hidden_used += fields["used"]
        else:
            target.grand_total = fields["total"]
            target.grand_used = fields["used"]
        return True

    def _target(self, record: LogRecord, kind: str, fields: dict) -> MemoryDump:
        starts_new = kind == "context" and fields["level"] == 0
        if record.pid is None:
            if self.orphan is None or starts_new or self.orphan.complete or self.orphan.source != record.source:
                self.orphan = MemoryDump(first_where=record.where)
            return self.orphan
        current = self.by_pid.get(record.pid)
        if current is None or starts_new or current.complete or current.source != record.source or (record.session_id and current.session_id and current.session_id != record.session_id):
            current = MemoryDump(first_where=record.where, pid=record.pid, attribution="pid_matched")
            self.by_pid[record.pid] = current
        return current

    def claim(self, record: LogRecord) -> MemoryDump | None:
        """Require a recent dump from the same source; orphan proximity is weak evidence."""
        pid = record.pid
        dump = self.by_pid.pop(pid, None) if pid is not None else None
        if dump is None:
            dump, self.orphan = self.orphan, None
        if dump is None or dump.source != record.source:
            return None
        gap = record.seq - dump.last_seq
        if not 0 <= gap <= (5 if dump.attribution == "proximity_only" else 100):
            return None
        if dump.last_ts is not None and record.ts is not None:
            if not 0 <= (record.ts-dump.last_ts).total_seconds() <= 5:
                return None
        if dump.session_id and record.session_id and dump.session_id != record.session_id:
            return None
        if dump.attribution != "proximity_only" and dump.session_id and dump.session_id == record.session_id and record.ts and dump.last_ts:
            dump.attribution = "session_matched"
        # Do not assign an unprefixed dump a fabricated PID.
        return dump


CONTEXT_CATEGORIES: list[tuple[re.Pattern, str]] = [
    (re.compile(r"^(MessageContext|ParamListInfo)$", re.I), "protocol"),
    (re.compile(r"^(Planner.*|PlannerInfo|GEQO.*|join_search.*|RelOptInfo.*|EquivalenceClass.*|ParamListInfo|Unnamed prepared statement|unnamed_stmt.*)$", re.I), "planning"),
    (re.compile(r"^(CacheMemoryContext|index info|relation rules|Relcache by OID|smgr relation table|TypCacheContext|Operator class cache|Record information cache|PrivateRefCount|Sequence values|RI (compare|query|constraint) cache|CachedPlanSource|CachedPlanQuery|CachedPlan|SPI Plan|PLpgSQL function|Prepared Queries|partition directory|PartitionDirectory.*|Partition.*)$", re.I), "relcache_plancache"),
    (re.compile(r"^(HashBatchContext|HashTableContext|HashBatchFiles|HashSpillContext|HashAgg.*|Hash Agg.*|hash .*)$", re.I), "hash_join_aggregate"),
    (re.compile(r"^(TupleSort.*|Tuplesort.*|Sort.*|btree.*|GIN.*|GiST.*|BRIN.*|SP-GiST.*)$", re.I), "sort_index_build"),
    (re.compile(r"^(ExecutorState|ExprContext|Materialize.*|Tuplestore.*|tuplestore.*|CTE.*|WindowAgg.*|Agg.*|GroupAgg.*|Subplan.*|Caller tuples|TIDBitmap|tbm.*|Bitmap.*|Memoize.*|RecursiveUnion.*|Unique.*|SetOp.*|Limit.*|Append.*|Merge.*|Nested Loop.*|array_agg.*|string_agg.*|accumArrayResult.*|json.*)$", re.I), "execution"),
    (re.compile(r"^(PortalContext|PortalHeapMemory|Portal hash|PortalMemory|TopPortalContext|Portal.*)$", re.I), "portal_cursor"),
    (re.compile(r"^(TopTransactionContext|CurTransactionContext|AfterTriggerEvents|AfterTriggerSession|Combo CIDs|Snapshot.*|Transaction state|Dirty tuple.*|Triggers?.*|Trigger .*)$", re.I), "transaction_triggers"),
    (re.compile(r"^(ReorderBuffer.*|Logical decoding context|Change|TXN|snapshot builder context|Replication.*|Walsender.*|logical replication.*|LogicalRep.*|Logical Replication.*|ApplyContext|ApplyMessageContext|pgoutput.*|wal2json.*|test_decoding.*)$", re.I), "logical_replication"),
    (re.compile(r"^(Autovacuum.*|AutovacMemCxt|Vacuum.*|Analyze.*|dead tuple.*|Cluster.*|REINDEX.*)$", re.I), "maintenance"),
    (re.compile(r"^(JIT.*|LLVM.*)$", re.I), "jit"),
    (re.compile(r"^(pg_stat_statements.*|pgss.*)$", re.I), "pg_stat_statements"),
    (re.compile(r"^(apg_.*|aurora.*)$", re.I), "aurora_extension"),
    (re.compile(r"^(TopMemoryContext|Postmaster|Timezones|ErrorContext|TransactionAbortContext|LOCALLOCK hash|dynahash|Relcache by Name.*|TableSpace cache|Type information cache|Attopt cache|Operator lookup cache|MdSmgr|PgStat Shared Ref.*|Pending Ops.*|Btree proof lookup cache|Local Buffer Lookup Table|guc.*|GUC.*|Session memory.*|RowDescriptionContext|WAL record construction|Operator class cache)$", re.I), "backend_baseline"),
]

CATEGORY_MEANING = {
    "protocol": "Protocol/message memory; may contain SQL parse/bind inputs and parameter values. This context alone does not prove planning failure or exclude execution.",
    "planning": "Planner-associated working memory. For unnamed/server-side prepared statements this is spent in the Bind step, before any row is read: huge plans (many partitions without pruning on the bound parameter, generic plans, giant IN/ANY lists, many joins) and oversized bind parameter values live here.",
    "relcache_plancache": "Per-connection catalog and plan caches. Grows with the number of distinct tables/indexes/partitions a session touches and with cached generic plans; it never shrinks while the connection lives, so long-lived pooled connections multiply it.",
    "hash_join_aggregate": "Hash join / hash aggregate build side. Bounded by work_mem x hash_mem_multiplier per node per parallel worker, but a bad row estimate on the build side blows through it (HashAgg spills only from PG13+).",
    "sort_index_build": "Sort or index build memory (work_mem for sorts, maintenance_work_mem for CREATE INDEX / REINDEX / autovacuum index cleanup).",
    "execution": "Executor working set: materialisations, CTEs, window functions, array_agg/string_agg accumulation, large tuples (jsonb/bytea/text) and bitmap heap scans.",
    "portal_cursor": "Portals and cursors, including WITH HOLD cursors and large result sets held server-side.",
    "transaction_triggers": "Transaction-scoped memory: deferred trigger / FK check queue (AfterTriggerEvents) from bulk DML in one transaction, combo CIDs from repeated updates of the same rows.",
    "logical_replication": "Logical decoding / replication (DMS, pglogical, native subscriptions). Large or long transactions are reassembled in memory up to logical_decoding_work_mem per walsender.",
    "maintenance": "VACUUM / ANALYZE / CLUSTER working memory (maintenance_work_mem, autovacuum_work_mem).",
    "jit": "LLVM JIT compilation state; expensive for plans with many expressions and leaks across executions in some versions.",
    "pg_stat_statements": "pg_stat_statements query text and hash memory.",
    "aurora_extension": "Aurora extension memory (apg_plan_mgmt plan capture, Aurora internals).",
    "backend_baseline": "Fixed per-backend baseline; rarely the culprit on its own.",
    "other": "Uncategorised context; inspect the name and ident in the dump.",
}


def classify_context(name: str) -> str:
    for pattern, category in CONTEXT_CATEGORIES:
        if pattern.match(name):
            return category
    return "other"
