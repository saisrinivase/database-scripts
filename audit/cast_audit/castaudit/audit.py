from collections import defaultdict

from .engine import Analyzer
from .fixes import fix_suggestions
from .routines import analyze_routine, arguments
from .types import Catalog

WEIGHT = {"high": 5, "medium": 2, "low": 1, "informational": 0}


def hotspots(findings):
    cols, routines = defaultdict(list), defaultdict(list)
    for finding in findings:
        if finding["confidence"] == "unresolved":
            continue
        keys = {(o["schema"], o["object"], o["column"]) for o in finding["operands"] if o and o["column"]}
        for key in keys:
            cols[key].append(finding)
        if finding["kind"] in ("function", "procedure"):
            routines[finding["schema"], finding["object"], finding["signature"]].append(finding)

    def counts(items):
        objs = {(r["kind"], r["oid"]) for r in items}
        return dict(priority=sum(WEIGHT[r["severity"]] for r in items),
                    mismatches=sum(r["category"] not in ("cast", "converted predicate") for r in items),
                    casts=sum(r["category"] == "cast" for r in items),
                    affected_objects=len(objs),
                    affected_routines=sum(k in ("function", "procedure") for k, _ in objs),
                    affected_views=sum(k == "view" for k, _ in objs),
                    affected_materialized_views=sum(k == "materialized view" for k, _ in objs),
                    available_indexes=sorted({i["index"] for r in items for i in r["indexes"]}),
                    statements=sorted({r["statement_id"] for r in items}),
                    affected_columns=sorted({".".join((o["schema"], o["object"], o["column"]))
                                             for r in items for o in r["operands"] if o and o["column"]}))

    def ordered(groups, third):
        rows = [dict(schema=s, object=o, **{third: name}, **counts(items))
                for (s, o, name), items in groups.items()]
        return sorted(rows, key=lambda r: (-r["priority"], r["schema"], r["object"], r[third]))
    return ordered(cols, "column"), ordered(routines, "signature")


def inspect(data, config):
    catalog = Catalog(data)
    source_enabled = config.get("include_source", False)
    engine = Analyzer(catalog, source_enabled)
    schemas = set(data["schemas"])
    analyzed = set()
    dependencies = defaultdict(list)
    for item in data["dependencies"]:
        dependencies[item["dependent"]].append({k: item[k] for k in ("schema", "object", "referenced")})
    view_inventory = []
    for view in data["views"]:
        obj = {k: view[k] for k in ("schema", "object", "oid")}
        obj["kind"] = "view" if view["kind"] == "v" else "materialized view"
        analyzed.add((obj["kind"], obj["oid"]))
        view_inventory.append(obj | {"dependencies": dependencies[obj["oid"]]})
        engine.run(obj, view["source"], ("pg_catalog",), origin="deparsed view; cast authorship unknown")
    routine_inventory = []
    for routine in data["routines"]:
        analyze_routine(engine, routine, config.get("assumed_routine_search_path", []))
        kind = "procedure" if routine["kind"] == "p" else "function"
        analyzed.add((kind, routine["oid"]))
        named, positional = arguments(routine, catalog)
        routine_inventory.append(dict(
            schema=routine["schema"], object=routine["object"], oid=routine["oid"], kind=kind,
            signature=routine["signature"], language=routine["language"], returns_set=routine["returns_set"],
            return_type=catalog.label(routine["return_type"]),
            positions={i: a.label for i, a in positional.items()},
            named_parameters={n: a.label for n, a in named.items()},
        ))
    index_inventory = []
    done = set()
    for idx in data["indexes"]:
        if idx["schema"] not in schemas:
            continue
        public_idx = {k: v for k, v in idx.items() if k != "definition" or source_enabled}
        index_inventory.append(public_idx)
        if idx["oid"] in done:
            continue
        done.add(idx["oid"])
        obj = dict(schema=idx["schema"], object=idx["name"], oid=idx["oid"], kind="index")
        analyzed.add(("index", idx["oid"]))
        engine.run(obj, idx["definition"], ("pg_catalog",), origin="deparsed index; cast authorship unknown",
                   match_workload=False)
    by_oid = {o["oid"]: o for o in data["operators"]}
    for fk in data["fks"]:
        obj = {k: fk[k] for k in ("oid", "schema", "object")} | {"kind": "foreign key"}
        analyzed.add(("foreign key", fk["oid"]))
        engine.run(obj, "", ("pg_catalog",), origin="constraint catalog equality operator", trees=[])
        for pos, (p, f, opid) in enumerate(zip(fk["confkey"], fk["conkey"], fk["conpfeqop"]), 1):
            keys = [(fk["confrelid"], p), (fk["conrelid"], f)]
            cols = [catalog.columns.get(k) for k in keys]
            if not all(cols) or cols[0]["type_oid"] == cols[1]["type_oid"]:
                continue
            operands = [catalog.relations[r["schema"], r["object"]][r["column"]] for r in cols]
            op = by_oid.get(opid)
            methods = tuple(catalog.conversion(a.oid, op[k]) if op else None
                            for a, k in zip(operands, ("lhs", "rhs")))
            engine.emit("foreign key mismatch", {"location": pos}, "Referenced and referencing columns have different types.",
                        operands, op, methods, "constraint key position", op is not None and None not in methods,
                        op["name"] if op else None)
    workload_statements = 0
    if config.get("workload"):
        # Application statements are first-class audit targets: joins and casts resolve exactly;
        # normalized $n placeholders become explicit bind-parameter verification findings.
        workload_path = tuple(dict.fromkeys(["pg_catalog"] + list(data["schemas"])))
        for stats in data["usage"]:
            query = stats.get("query")
            if not query:
                continue
            workload_statements += 1
            obj = dict(schema="(workload)", object=str(stats["queryid"]), oid=stats["queryid"],
                       kind="workload statement")
            engine.run(obj, query, workload_path,
                       origin="pg_stat_statements normalized statement; constants and bind types are not recorded",
                       match_workload=False, bind_params=True,
                       stats=[{k: str(v) if k == "queryid" and v is not None else v
                               for k, v in stats.items() if k != "query"}])
    inventory = []
    param_types = defaultdict(set)
    for finding in engine.findings:
        if finding["kind"] not in ("function", "procedure") or finding["confidence"] == "unresolved":
            continue
        if any(o and o["kind"] in ("routine parameter", "cursor parameter", "local variable") for o in finding["operands"]):
            for o in finding["operands"]:
                if o and o["column"]:
                    param_types[o["schema"], o["object"], o["column"]].add(
                        f'{finding["schema"]}.{finding["object"]}({finding["signature"]})')
    for col in data["inventory"]:
        if col["schema"] not in schemas:
            continue
        kind = {"r": "table", "p": "partitioned table", "v": "view", "m": "materialized view",
                "f": "foreign table", "c": "composite type"}[col["kind"]]
        analyzed.add((kind, col["relation"]))
        inventory.append(col | dict(
            kind=kind, underlying=catalog.label(catalog.base(col["type_oid"])),
            array_element=catalog.label(col["element_type"]) if col["element_type"] else None,
            indexes=[r["name"] for r in catalog.indexes[col["relation"], col["number"]]],
            related_routines=sorted(param_types[col["schema"], col["object"], col["column"]]),
        ))

    def sort_key(row):
        # Workload time and table size are tie breakers, not evidence of causation.
        # estimated_table_rows is the planner estimate from pg_class.reltuples.
        elapsed = max((m["total_exec_time"] for m in row["workload"]), default=0)
        return (-WEIGHT[row["severity"]], -(row["estimated_table_rows"] or 0), -row["table_scans"],
                -elapsed, row["schema"], row["object"], row["statement_id"])
    stats_by_relation = {r["relation"]: r for r in data.get("tablestats", [])}
    relation_by_name = {(c["schema"], c["object"]): c["relation"] for c in data["inventory"]}
    for row in engine.findings:
        estimated_rows, scans = None, 0
        for operand in row["operands"]:
            if not operand or not operand.get("schema") or not operand.get("object"):
                continue
            stats = stats_by_relation.get(relation_by_name.get((operand["schema"], operand["object"])))
            if stats:
                if stats["estimated_rows"] is not None:
                    estimated_rows = max(estimated_rows or 0, stats["estimated_rows"])
                scans = max(scans, stats["seq_scan"] + stats["idx_scan"])
        row["estimated_table_rows"] = estimated_rows
        row["table_scans"] = scans
    findings = sorted(engine.findings, key=sort_key)
    for i, row in enumerate(findings, 1):
        row["finding"] = i
    columns, routines = hotspots(findings)
    return dict(
        database=data["state"], workload_status=data["workload_status"], schemas=data["schemas"],
        summary=dict(schemas_scanned=len(schemas), catalog_objects_examined=len(analyzed),
                     join_type_mismatches=sum(r["category"] == "join mismatch" for r in findings),
                     observed_casts=sum(r["category"] == "cast" for r in findings),
                     routine_parameter_mismatches=sum(r["category"] == "routine parameter or variable" for r in findings),
                     cursor_parameter_mismatches=sum(r["category"] == "cursor parameter" for r in findings),
                     workload_statements_analyzed=workload_statements,
                     bind_parameter_checks=sum(r["category"] == "bind parameter" for r in findings),
                     column_hotspots=len(columns), routine_hotspots=len(routines),
                     high_risk_findings=sum(r["severity"] == "high" for r in findings),
                     unresolved_findings=sum(r["confidence"] == "unresolved" for r in findings)),
        findings=findings, column_hotspots=columns, routine_hotspots=routines, fixes=fix_suggestions(findings),
        inventory=inventory, routines=routine_inventory, indexes=index_inventory, views=view_inventory,
        types=[t for t in data["types"] if t["schema"] in schemas],
    )
