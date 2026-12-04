import hashlib
import json
from dataclasses import replace

from pglast import Error
from pglast.parser import normalize, parse_sql_json

from .risk import RECOMMENDATION, classify, index_evidence
from .types import Operand


def strings(items):
    return tuple(item["String"]["sval"] for item in items if "String" in item)


def statements(source):
    return [row["stmt"] for row in json.loads(parse_sql_json(source))["stmts"]]


def match_key(source):
    return normalize(source).strip().rstrip(";").strip()


class Analyzer:
    def __init__(self, catalog, include_source=False):
        self.catalog = catalog
        self.include_source = include_source
        self.findings = []
        self.seen = set()
        self.workload = {}
        self.bind_params = False
        for stats in catalog.data["usage"]:
            try:
                key = match_key(stats["query"])
            except (Error, ValueError):
                continue
            self.workload.setdefault(key, []).append({
                k: str(v) if k == "queryid" and v is not None else v
                for k, v in stats.items() if k != "query"
            })

    def run(self, obj, source, path, variables=None, positional=None, origin="source", line=None,
            trees=None, match_workload=True, stats=None, bind_params=False):
        self.obj, self.source, self.path = obj, source, path
        self.variables, self.positional = variables or {}, positional or {}
        self.origin, self.line = origin, line
        self.bind_params = bind_params
        self.workload_matches = list(stats) if stats else []
        if self.workload and match_workload and not stats:
            try:
                self.workload_matches = self.workload.get(match_key(source), [])
            except (Error, ValueError):
                pass
        try:
            for tree in statements(source) if trees is None else trees:
                self.walk(tree, [], {}, "expression")
        except (Error, RecursionError, ValueError):
            self.emit("unresolved", {}, "SQL could not be analyzed by the parser.")

    def type_oid(self, typename):
        return self.catalog.named_type(strings(typename.get("names", [])), self.path, bool(typename.get("arrayBounds")))

    def operand(self, node, scopes):
        if "TypeCast" in node:
            t = node["TypeCast"]
            oid = self.type_oid(t["typeName"])
            if not oid:
                return None
            arg = self.operand(t["arg"], scopes)
            method = self.catalog.conversion(arg.oid, oid) if arg else None
            wrapped = bool(arg and (arg.wrapped or t["typeName"].get("typmods")
                          or method not in ("none", "binary relabel", "domain unwrap")))
            if arg:
                return replace(arg, oid=oid, label=self.catalog.label(oid), wrapped=wrapped,
                               original_oid=arg.original_oid or arg.oid)
            return Operand(oid, self.catalog.label(oid), "expression")
        if "ParamRef" in node:
            number = node["ParamRef"]["number"]
            operand = self.positional.get(number)
            if operand is None and self.bind_params:
                # pg_stat_statements normalization erases constants and bind types; surface the
                # placeholder as an explicit verification target instead of guessing a type.
                oid = self.catalog.named_type(("unknown",), ("pg_catalog",))
                if oid:
                    return Operand(oid, "unknown (bind parameter)", "bind parameter", name=f"${number}")
            return operand
        if "FuncCall" in node:
            call = node["FuncCall"]
            names = strings(call.get("funcname", []))
            args = [self.operand(a, scopes) for a in call.get("args", [])]
            if len(names) not in (1, 2) or not all(args) or call.get("func_variadic") or call.get("agg_star"):
                return None
            scopes_to_check = (names[0],) if len(names) == 2 else self.path
            for schema in scopes_to_check:
                exact = self.catalog.functions[schema, names[-1]].get(tuple(a.oid for a in args))
                if not exact:
                    continue
                result = exact["result"]
                if not exact["variadic"] and not exact["returns_set"] and self.catalog.types[result]["kind"] != "p":
                    return Operand(result, self.catalog.label(result), "function result")
                return None
        if "A_ArrayExpr" in node:
            elements = [self.operand(a, scopes) for a in node["A_ArrayExpr"].get("elements", [])]
            if elements and all(elements) and len({a.oid for a in elements}) == 1:
                array = self.catalog.types[elements[0].oid]["array"]
                if array:
                    return Operand(array, self.catalog.label(array), "array expression")
        if "A_Const" in node:
            const = node["A_Const"]
            name = "int4" if "ival" in const else "bool" if "boolval" in const else None
            if name:
                oid = self.catalog.named_type((name,), ("pg_catalog",))
                return Operand(oid, self.catalog.label(oid), "literal")
        if "ColumnRef" not in node:
            return None
        fields = node["ColumnRef"]["fields"]
        names = strings(fields)
        if not names or len(names) != len(fields) or len(names) > 3:
            return None
        prefix, column = names[:-1], names[-1]
        variable = self.variables.get(column) if not prefix else None
        for bindings in scopes:
            if prefix:
                matching = [cols for keys, cols in bindings if prefix in keys]
            else:
                matching = [cols for _, cols in bindings if cols is None or column in cols]
            if matching:
                if len(matching) != 1 or matching[0] is None or column in self.variables and not prefix:
                    return None
                return matching[0].get(column)
        if prefix == (self.obj["object"],) and self.obj["kind"] in ("function", "procedure"):
            return self.variables.get(column)
        return variable

    def emit(self, category, node, reason, operands=(), op=None, methods=(), context="expression",
             resolved=False, operator_name=None, extra=None):
        # Workload statements include monitoring/tool queries over catalogs this audit does not
        # model; unresolved rows there would be noise rather than schema findings.
        if category == "unresolved" and self.obj.get("kind") == "workload statement":
            return
        indexes = index_evidence(self.catalog, operands, op, methods) if methods and category != "cast" else []
        severity, explanation = classify(category, methods, indexes, resolved)
        source_id = hashlib.sha256(self.source.encode()).hexdigest()[:16]
        key = (self.obj["kind"], self.obj["oid"], self.line, source_id, node.get("location"), node.get("using"), category, reason)
        if key in self.seen:
            return
        self.seen.add(key)
        details = []
        for operand in operands:
            if operand is None:
                details.append(None)
                continue
            col = self.catalog.columns.get(operand.column, {})
            details.append(dict(kind=operand.kind, type=operand.label, type_oid=operand.oid, name=operand.name,
                                declared_type=col.get("declared", self.catalog.label(operand.original_oid or operand.oid)),
                                column=col.get("column"), schema=col.get("schema"), object=col.get("object")))
        raw = self.source if self.include_source else None
        if category == "bind parameter":
            recommendation = ("Capture one representative bind type from the application, driver log, or ORM "
                              "mapping and compare it with the column's declared type; confirm with EXPLAIN "
                              "using a typed literal or the 11_BIND_CHECK section of pgadmin_dbeaver_cast_audit.sql.")
        elif not resolved:
            recommendation = "Review source and runtime bindings manually; this audit does not establish a conversion."
        elif severity == "low":
            recommendation = "Keep the existing types unless semantics or a representative plan shows a problem."
        elif severity == "high":
            recommendation = ("Look for Filter versus Index Cond on the listed key. Check whether the bind value "
                              "can use the column type without changing semantics. " + RECOMMENDATION)
        elif category == "cast":
            recommendation = ("Check whether the cast affects a search predicate or only formats output. "
                              "For an expression index, match the expression and compare plans.")
        else:
            recommendation = RECOMMENDATION
        row = dict(
            **self.obj, category=category, severity=severity, confidence="resolved_types" if resolved else "unresolved",
            reason=reason, severity_reason=explanation, operands=details, operator=operator_name,
            operator_oid=op["oid"] if op else None, conversions=methods, indexes=indexes,
            context=context, origin=self.origin, routine_line=self.line, byte_offset=node.get("location"),
            statement_id=source_id, source=raw, recommendation=recommendation,
            workload=self.workload_matches,
        )
        if extra:
            row.update(extra)
        self.findings.append(row)

    def compare(self, node, left, right, names, context):
        if left is None or right is None:
            self.emit("unresolved", node, "One or both comparison operands could not be bound.", context=context)
            return
        declared = [o.original_oid or o.oid for o in (left, right)]
        if declared[0] == declared[1] and not left.wrapped and not right.wrapped:
            return
        op, methods = self.catalog.operator(names, left.oid, right.oid, self.path)
        category = "comparison"
        kinds = {left.kind, right.kind}
        if "bind parameter" in kinds:
            category = "bind parameter"
        elif "cursor parameter" in kinds:
            category = "cursor parameter"
        elif kinds & {"routine parameter", "local variable"}:
            category = "routine parameter or variable"
        elif context == "join":
            category = "join mismatch"
        if declared[0] == declared[1]:
            category = "converted predicate"
        severity_methods = tuple(
            "existing column cast" if o.wrapped and m in ("none", "binary relabel", "domain unwrap") else m
            for o, m in zip((left, right), methods))
        reason = ("Both operand types bound; operator choice is catalog-based, not plan evidence."
                  if op else "Both operand types bound; operator choice is not supported or ambiguous.")
        if category == "bind parameter":
            reason = ("pg_stat_statements does not record constant or bind parameter types; "
                      "verify the application bind type against the column type.")
        self.emit(category, node, reason,
                  (left, right), op, severity_methods, context, bool(op), ".".join(names),
                  {"resolved_argument_types": [self.catalog.label(op[k]) for k in ("lhs", "rhs")] if op else [],
                   "existing_cast_expression": [o.original_oid is not None for o in (left, right)]})

    def source_binding(self, node, outer, ctes):
        if "RangeVar" in node:
            t = node["RangeVar"]
            name, schema = t["relname"], t.get("schemaname")
            alias = t.get("alias", {})
            keys = [(alias["aliasname"],)] if alias else [(name,)]
            if not alias:
                qualified = schema or next((s for s in self.path if (s, name) in self.catalog.relations), None)
                if qualified:
                    keys.append((qualified, name))
            if t.get("catalogname") and t["catalogname"] != self.catalog.data["state"]["database"]:
                return [(keys, None)]
            cols = ctes[name] if not schema and name in ctes else next((
                self.catalog.relations[s, name] for s in ([schema] if schema else self.path)
                if (s, name) in self.catalog.relations), None)
            return [(keys, self.alias_columns(cols, alias.get("colnames", [])))]
        if "RangeSubselect" in node:
            sub = node["RangeSubselect"]
            cols = self.walk(sub["subquery"], outer, ctes, "expression")
            alias = sub.get("alias", {})
            return [([(alias["aliasname"],)] if alias else [], self.alias_columns(cols, alias.get("colnames", [])))]
        if "JoinExpr" in node:
            j = node["JoinExpr"]
            left = self.source_binding(j["larg"], outer, ctes)
            right = self.source_binding(j["rarg"], ([left] if j["rarg"].get("RangeSubselect", {}).get("lateral") else []) + outer, ctes)
            bindings = left + right
            self.walk(j.get("quals"), [bindings] + outer, ctes, "join")
            using = strings(j.get("usingClause", []))
            if j.get("isNatural"):
                using = sorted({k for _, x in left for k in (x or {})} & {k for _, x in right for k in (x or {})})
            for name in using:
                operands = [self.operand({"ColumnRef": {"fields": [{"String": {"sval": name}}]}}, [side])
                            for side in (left, right)]
                self.compare({"location": self.location(j["rarg"]), "using": name}, *operands, ("=",), "join")
            if j.get("alias"):
                self.emit("unresolved", {}, "Aliased join output binding is not supported.", context="join")
                return [([(j["alias"]["aliasname"],)], None)]
            return bindings
        self.walk(node, outer, ctes, "expression")
        self.emit("unresolved", {}, "FROM source shape is not supported.")
        alias = next(iter(node.values())).get("alias", {})
        return [([(alias["aliasname"],)] if alias else [], None)]

    @staticmethod
    def location(node):
        inner = next(iter(node.values()))
        return inner.get("location") if isinstance(inner, dict) else None

    @staticmethod
    def alias_columns(cols, aliases):
        if not aliases or cols is None:
            return cols
        names = strings(aliases)
        old = list(cols)
        keys = names + tuple(old[len(names):])
        return dict(zip(keys, cols.values())) if len(set(keys)) == len(keys) else None

    def select(self, query, outer, ctes):
        ctes = dict(ctes)
        clause = query.get("withClause", {})
        entries = [part["CommonTableExpr"] for part in clause.get("ctes", [])]
        if clause.get("recursive"):
            ctes.update({cte["ctename"]: None for cte in entries})
        for cte in entries:
            cols = self.walk(cte["ctequery"], outer, ctes, "expression")
            ctes[cte["ctename"]] = self.alias_columns(cols, cte.get("aliascolnames", []))
        bindings = []
        for item in query.get("fromClause", []):
            lateral = item.get("RangeSubselect", {}).get("lateral")
            bindings.extend(self.source_binding(item, ([bindings] if lateral else []) + outer, ctes))
        scopes = [bindings] + outer
        for key, value in query.items():
            if key not in ("fromClause", "withClause"):
                self.walk(value, scopes, ctes, key)
        if query.get("op") not in (None, "SETOP_NONE") or "valuesLists" in query:
            return None
        output = {}
        for item in query.get("targetList", []):
            target = item["ResTarget"]
            val = target["val"]
            refs = strings(val.get("ColumnRef", {}).get("fields", []))
            if any("A_Star" in field for field in val.get("ColumnRef", {}).get("fields", [])):
                return None
            name = target.get("name") or (refs[-1] if refs else None)
            if not name or name in output:
                return None
            value = self.operand(val, scopes)
            # Preserve types across derived relations, not index lineage through a planner boundary.
            if value and value.original_oid:
                output[name] = replace(value, original_oid=None, column=None, derived=True, wrapped=False)
            else:
                output[name] = replace(value, derived=True) if value else None
        return output

    def walk(self, node, scopes, ctes, context):
        if isinstance(node, list):
            for child in node:
                self.walk(child, scopes, ctes, context)
            return None
        if not isinstance(node, dict):
            return None
        if "SelectStmt" in node:
            return self.select(node["SelectStmt"], scopes, ctes)
        if "IndexStmt" in node:
            idx = node["IndexStmt"]
            scope = self.source_binding({"RangeVar": idx["relation"]}, scopes, ctes)
            for key in ("indexParams", "whereClause"):
                self.walk(idx.get(key), [scope], ctes, "index " + key)
            return None
        if "CreateFunctionStmt" in node:
            self.walk(node["CreateFunctionStmt"].get("sql_body"), scopes, ctes, context)
            return None
        kind = next(iter(node), None)
        if kind in {"InsertStmt", "UpdateStmt", "DeleteStmt", "MergeStmt"}:
            stmt = node[kind]
            scope = self.source_binding({"RangeVar": stmt["relation"]}, scopes, ctes)
            for key in ("fromClause", "usingClause", "sourceRelation"):
                sources = stmt.get(key) or []
                for item in sources if isinstance(sources, list) else [sources]:
                    scope.extend(self.source_binding(item, scopes, ctes))
            for key, child in stmt.items():
                if key not in ("relation", "fromClause", "usingClause", "sourceRelation"):
                    self.walk(child, [scope] + scopes, ctes, key)
            return None
        if "TypeCast" in node:
            t = node["TypeCast"]
            src = self.operand(t["arg"], scopes)
            dst = self.operand(node, scopes)
            if src and dst:
                method = self.catalog.conversion(src.oid, dst.oid)
                if t["typeName"].get("typmods"):
                    method = "typmod conversion"
                if method is None:
                    method = "explicit conversion (method not inferred)"
                self.emit("cast", t, "Cast present in expression; stored/deparsed source does not prove who added it.",
                          (src, dst), methods=("none", method), context=context, resolved=True)
            else:
                self.emit("unresolved", t, "Cast source or target type could not be bound.", context=context)
        if "A_Expr" in node:
            e = node["A_Expr"]
            names = strings(e.get("name", []))
            if e.get("kind") in ("AEXPR_OP", "AEXPR_DISTINCT", "AEXPR_NOT_DISTINCT", "AEXPR_NULLIF") and names and names[-1] in {
                "=", "<>", "!=", "<", ">", "<=", ">="
            } and e.get("lexpr") and e.get("rexpr"):
                self.compare(e, self.operand(e["lexpr"], scopes), self.operand(e["rexpr"], scopes), names, context)
            elif e.get("kind") not in ("AEXPR_OP",):
                self.emit("unresolved", e, "This predicate shape requires separate type resolution.", context=context)
        for child in node.values():
            self.walk(child, scopes, ctes, context)
        return None
