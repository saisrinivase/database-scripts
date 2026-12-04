from collections import Counter

from pglast import Error, parse_plpgsql

from .engine import statements
from .types import Operand


def arguments(row, catalog):
    types = row["all_types"] or row["input_types"]
    modes = row["modes"] or ["i"] * len(types)
    names = row["names"] or []
    out = {}
    positional = {}
    for i, (oid, mode) in enumerate(zip(types, modes)):
        if mode not in {"i", "b", "v"}:
            continue
        operand = Operand(oid, catalog.label(oid), "routine parameter",
                          name=names[i] if i < len(names) and names[i] else f"${len(positional) + 1}")
        positional[len(positional) + 1] = operand
        if i < len(names) and names[i]:
            out[names[i]] = operand
    return out, positional


def path_for(row, fallback):
    setting = next((v.split("=", 1)[1] for v in row["settings"] or [] if v.startswith("search_path=")), None)
    assumed = setting is None
    if not assumed:
        try:
            parsed = statements("SET search_path TO " + setting)
            args = parsed[0]["VariableSetStmt"]["args"]
            fallback = [a["A_Const"]["sval"]["sval"] for a in args]
            if len(parsed) != 1 or "$user" in fallback or "pg_temp" in fallback:
                return (), "runtime search_path unresolved"
        except (Error, KeyError, IndexError):
            return (), "runtime search_path unresolved"
    path = tuple(dict.fromkeys(fallback))
    if "pg_catalog" not in path:
        path = ("pg_catalog",) + path
    return path, "assumed routine search_path" if assumed else "routine SET search_path"


def analyze_routine(analyzer, row, fallback):
    label = "procedure" if row["kind"] == "p" else "function"
    obj = {k: row[k] for k in ("oid", "schema", "object", "signature")} | {"kind": label}
    catalog = analyzer.catalog
    path, provenance = path_for(row, fallback)
    variables, positional = arguments(row, catalog)

    def run(source, *, named=None, pos=None, line=None, trees=None, origin=None, correlate=True):
        analyzer.run(obj, source, path, variables if named is None else named, positional if pos is None else pos,
                     origin or provenance, line, trees, correlate)

    def unresolved(message, source=None, line=None):
        run(source or row["source"] or row["definition"], line=line, trees=[], correlate=False)
        analyzer.emit("unresolved", {}, message, context="routine")

    if row["language"] == "sql":
        source = row["definition"] if row["stored_body"] else row["source"]
        run(source, origin="deparsed stored SQL body" if row["stored_body"] else provenance,
            correlate=not row["stored_body"])
        return
    if row["language"] != "plpgsql":
        unresolved("Routine language is outside SQL and PL/pgSQL coverage.")
        return
    try:
        functions = parse_plpgsql(row["definition"])
    except (Error, ValueError, RecursionError):
        unresolved("Embedded PL/pgSQL parser could not analyze this definition (e.g. catalog-dependent declarations).")
        return

    def datum_variable(datum, kind):
        try:
            typ = datum["datatype"]["PLpgSQL_type"]["typname"]
            ast = statements("SELECT NULL::" + typ)[0]["SelectStmt"]
            typename = ast["targetList"][0]["ResTarget"]["val"]["TypeCast"]["typeName"]
            oid = catalog.named_type(
                tuple(n["String"]["sval"] for n in typename["names"]), path, bool(typename.get("arrayBounds")))
            return Operand(oid, catalog.label(oid), kind, name=datum.get("refname")) if oid else None
        except (KeyError, IndexError, Error, ValueError):
            return None

    def block_count(node):
        if isinstance(node, dict):
            return int("PLpgSQL_stmt_block" in node) + sum(map(block_count, node.values()))
        if isinstance(node, list):
            return sum(map(block_count, node))
        return 0

    for block in functions:
        function = block["PLpgSQL_function"]
        action = function.get("action", {})
        nested_blocks = block_count(action) > 1
        datums = function.get("datums", [])
        definitions = [d.get("PLpgSQL_var", {}) for d in datums]
        names = Counter(d.get("refname") for d in definitions if d)
        # Do not guess a binding for declarations in nested blocks, or cursor-scoped names.
        cursor_args = set()
        for d in definitions:
            argrow = d.get("cursor_explicit_argrow", -1)
            if 0 <= argrow < len(datums):
                cursor_args.update(f["varno"] for f in datums[argrow].get("PLpgSQL_row", {}).get("fields", []))
        for i, d in enumerate(definitions):
            name = d.get("refname")
            if name and (names[name] != 1 or i in cursor_args):
                variables[name] = None
            elif name and name not in variables and nested_blocks:
                variables[name] = None
            elif name and name not in variables:
                variables[name] = datum_variable(d, "local variable")
        for d in definitions:
            query = d.get("cursor_explicit_expr", {}).get("PLpgSQL_expr")
            if not query:
                continue
            named = dict(variables)
            argrow = d.get("cursor_explicit_argrow", -1)
            if 0 <= argrow < len(datums):
                for f in datums[argrow].get("PLpgSQL_row", {}).get("fields", []):
                    named[f["name"]] = datum_variable(definitions[f["varno"]], "cursor parameter")
            run(query["query"], named=named, line=d.get("lineno"), origin="explicit cursor; " + provenance)

        def walk(node, line=None, nested=False):
            if isinstance(node, list):
                for child in node:
                    walk(child, line, nested)
                return
            if not isinstance(node, dict):
                return
            for key, value in node.items():
                if not isinstance(value, dict):
                    walk(value, line, nested)
                    continue
                at = value.get("lineno", line)
                if key in {"PLpgSQL_stmt_dynexecute", "PLpgSQL_stmt_dynfors", "PLpgSQL_stmt_return_query", "PLpgSQL_stmt_open"}:
                    dynamic = value.get("dynquery") or (value.get("query") if key in {
                        "PLpgSQL_stmt_dynexecute", "PLpgSQL_stmt_dynfors"} else None)
                    if dynamic:
                        expr = dynamic["PLpgSQL_expr"]["query"]
                        try:
                            tree = statements("SELECT " + expr)[0]["SelectStmt"]
                            literal = tree["targetList"][0]["ResTarget"]["val"]["A_Const"]["sval"]["sval"]
                            if len(tree["targetList"]) != 1:
                                raise ValueError()
                            bindings = {}
                            for i, param in enumerate(value.get("params", []), 1):
                                p = param["PLpgSQL_expr"]["query"]
                                operand = variables.get(p) if not nested else None
                                if operand:
                                    bindings[i] = operand
                            run(literal, line=at, named={}, pos=bindings, origin="constant dynamic SQL; " + provenance)
                        except (Error, KeyError, IndexError, ValueError):
                            unresolved("Dynamic SQL could not be resolved as a constant at audit time.", expr, at)
                        continue
                if key == "PLpgSQL_expr":
                    query = value["query"]
                    named = {k: None for k in variables} if nested else variables
                    if value.get("parseMode", 0) == 0:
                        run(query, named=named, line=line)
                    elif value.get("parseMode") == 2:
                        run("SELECT " + query, named=named, line=line, correlate=False)
                    else:
                        unresolved("Procedural expression is not a standalone SQL statement.", query, line)
                else:
                    walk(value, at, nested or key == "exceptions")
        walk(action)
