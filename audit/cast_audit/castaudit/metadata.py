from importlib.resources import files

import psycopg
from psycopg import sql
from psycopg.rows import dict_row


def collect(config):
    schemas = config.get("schemas", [])
    with psycopg.connect(
        **{k: config[k] for k in ("service",) if k in config},
        sslmode=config.get("sslmode", "verify-full"),
        connect_timeout=5, row_factory=dict_row, options="-c default_transaction_read_only=on",
    ) as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        conn.execute("SET LOCAL search_path = pg_catalog")
        conn.execute("SELECT set_config('statement_timeout', %s, true)", (str(config.get("statement_timeout_ms", 10000)),))
        conn.execute("SET LOCAL lock_timeout = '2s'")
        conn.execute("SET LOCAL idle_in_transaction_session_timeout = '60s'")
        return read_catalog(conn, schemas, config.get("workload", False))


def read_catalog(conn, schemas, workload=False):
    def fetch(query, args=()):
        return conn.execute(query, args).fetchall()

    state = fetch("""SELECT current_database() AS database, current_setting('server_version_num')::int AS version,
                    current_setting('transaction_read_only') AS read_only, pg_is_in_recovery() AS standby""")[0]
    if state["read_only"] != "on":
        raise ValueError("catalog collection requires a read-only transaction")
    installed = fetch("SELECT nspname FROM pg_namespace WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'")
    available = {r["nspname"] for r in installed}
    if set(schemas) - available:
        raise ValueError("one or more selected schemas do not exist or are system schemas")
    selected = sorted(schemas or available)
    inventory = fetch(files(__package__).joinpath("inventory.sql").read_text())
    indexes = fetch("""
        SELECT i.indrelid AS relation, i.indexrelid AS oid, ic.relname AS name, n.nspname AS schema,
               c.relname AS object, k.attnum AS number, k.position, opc.opcfamily AS family,
               k.attnum=0 AS expression, i.indpred IS NOT NULL AS partial,
               i.indisvalid AND i.indisready AND i.indislive AS usable,
               pg_get_indexdef(i.indexrelid) AS definition
        FROM pg_index i JOIN pg_class ic ON ic.oid=i.indexrelid JOIN pg_class c ON c.oid=i.indrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY k(attnum,position)
        JOIN pg_opclass opc ON opc.oid=i.indclass[(k.position-1)::int]
        WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
          AND k.position <= i.indnkeyatts ORDER BY i.indexrelid,k.position
    """)
    views = fetch("""
        SELECT n.nspname AS schema,c.relname AS object,c.oid,c.relkind AS kind,pg_get_viewdef(c.oid) AS source
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname=ANY(%s) AND c.relkind IN ('v','m') ORDER BY n.nspname,c.relname
    """, (selected,))
    routines = fetch("""
        SELECT n.nspname AS schema,p.proname AS object,p.oid,p.prokind AS kind,l.lanname AS language,
               pg_get_function_identity_arguments(p.oid) AS signature,p.prosrc AS source,
               pg_get_functiondef(p.oid) AS definition,p.prosqlbody IS NOT NULL AS stored_body,
               p.proargtypes::oid[] AS input_types,p.proallargtypes AS all_types,p.proargmodes AS modes,
               p.proargnames AS names,p.prorettype AS return_type,p.proretset AS returns_set,p.proconfig AS settings
        FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace JOIN pg_language l ON l.oid=p.prolang
        WHERE n.nspname=ANY(%s) AND p.prokind IN ('f','p') ORDER BY n.nspname,p.proname,p.oid
    """, (selected,))
    types = fetch("""
        SELECT t.oid,n.nspname AS schema,t.typname AS name,format_type(t.oid,NULL) AS label,
               t.typbasetype AS base,t.typelem AS element,t.typarray AS array,t.typtype AS kind,
               t.typcategory AS category,t.typispreferred AS preferred,t.typrelid AS relation
        FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace
    """)
    operators = fetch("""
        SELECT o.oid,n.nspname AS schema,o.oprname AS name,o.oprleft AS lhs,o.oprright AS rhs,
               o.oprcom AS commutator FROM pg_operator o JOIN pg_namespace n ON n.oid=o.oprnamespace
        WHERE o.oprkind='b' AND o.oprresult='pg_catalog.bool'::regtype
    """)
    functions = fetch("""
        SELECT n.nspname AS schema,p.proname AS name,p.proargtypes::oid[] AS args,
               p.prorettype AS result,p.proretset AS returns_set,p.provariadic AS variadic,p.proargmodes AS modes
        FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE p.prokind IN ('f','a','w')
    """)
    dependencies = fetch("""
        SELECT DISTINCT r.ev_class AS dependent,c.oid AS referenced,n.nspname AS schema,c.relname AS object
        FROM pg_rewrite r JOIN pg_depend d ON d.classid='pg_rewrite'::regclass AND d.objid=r.oid
        JOIN pg_class c ON d.refclassid='pg_class'::regclass AND d.refobjid=c.oid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        JOIN pg_class v ON v.oid=r.ev_class
        JOIN pg_namespace vn ON vn.oid=v.relnamespace
        WHERE r.rulename='_RETURN' AND c.oid<>r.ev_class AND vn.nspname=ANY(%s)
        ORDER BY r.ev_class,n.nspname,c.relname,c.oid
    """, (selected,))
    casts = fetch("SELECT castsource,casttarget,castcontext,castmethod FROM pg_cast")
    amops = fetch("SELECT amopfamily,amopopr FROM pg_amop WHERE amoppurpose='s'")
    fks = fetch("""
        SELECT n.nspname AS schema,c.conname AS object,c.oid,c.conrelid,c.confrelid,
               c.conkey,c.confkey,c.conpfeqop FROM pg_constraint c
        JOIN pg_namespace n ON n.oid=c.connamespace
        WHERE c.contype='f' AND c.conparentid=0 AND n.nspname=ANY(%s)
    """, (selected,))
    tablestats = fetch("""
        SELECT c.oid AS relation, nullif(c.reltuples, -1)::bigint AS estimated_rows,
               coalesce(s.seq_scan, 0)::bigint AS seq_scan, coalesce(s.idx_scan, 0)::bigint AS idx_scan
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        LEFT JOIN pg_stat_all_tables s ON s.relid=c.oid
        WHERE c.relkind IN ('r','p','m','f') AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
    """)
    usage, status = [], "disabled"
    if workload:
        extension = fetch("""
            SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pg_stat_statements'
        """)
        status = "extension unavailable"
        if extension:
            try:
                with conn.transaction():
                    usage = conn.execute(sql.SQL("""
                        SELECT query,queryid,calls,total_exec_time,mean_exec_time,
                               shared_blks_read,temp_blks_read,temp_blks_written
                        FROM {}.pg_stat_statements
                        WHERE dbid=(SELECT oid FROM pg_database WHERE datname=current_database())
                          AND query IS NOT NULL AND query <> '<insufficient privilege>'
                        ORDER BY total_exec_time DESC LIMIT 2000
                    """).format(sql.Identifier(extension[0]["nspname"]))).fetchall()
                status = "optional top 2000 visible statements; exact normalized SQL matches only"
            except psycopg.Error:
                status = "not accessible or timed out"
    return dict(state=state, schemas=selected, inventory=inventory, indexes=indexes, views=views,
                routines=routines, types=types, operators=operators, functions=functions,
                casts=casts, amops=amops, fks=fks, dependencies=dependencies, usage=usage,
                workload_status=status, tablestats=tablestats)
