"""Generate reviewable fix suggestions for resolved cast findings.

Every statement is advice, not a migration: ALTER TABLE ... TYPE takes an
ACCESS EXCLUSIVE lock and usually rewrites the table, and choosing which side
of a mismatch changes type is a business decision. The generated fixes.sql
restates those warnings inline.
"""

CONVERTING = {"cast function", "I/O cast", "existing column cast",
              "typmod conversion", "explicit conversion (method not inferred)"}

COLUMN_CATEGORIES = ("join mismatch", "foreign key mismatch", "comparison", "converted predicate")


def quoted(name):
    return '"' + name.replace('"', '""') + '"'


def fix_suggestions(findings):
    suggestions = []
    for finding in findings:
        actionable = finding["confidence"] == "resolved_types" and finding["severity"] in ("high", "medium")
        if not actionable and finding["category"] != "bind parameter":
            continue
        operands = finding["operands"]
        if len(operands) != 2 or not all(operands):
            continue
        statements, notes = [], []
        if finding["category"] in COLUMN_CATEGORIES:
            methods = finding.get("conversions") or (None, None)
            for operand, method, other in ((operands[0], methods[0], operands[1]),
                                           (operands[1], methods[1], operands[0])):
                if not operand["column"] or not other["declared_type"] or method not in CONVERTING:
                    continue
                table = f'{quoted(operand["schema"])}.{quoted(operand["object"])}'
                column = quoted(operand["column"])
                target = other["declared_type"]
                statements.append(f"ALTER TABLE {table} ALTER COLUMN {column} TYPE {target} USING {column}::{target};")
                notes.append(f'Option: align {operand["schema"]}.{operand["object"]}.{operand["column"]} '
                             f'({operand["declared_type"]}) with {target}. ALTER ... TYPE takes ACCESS EXCLUSIVE '
                             "and usually rewrites the table; validate value range/scale, defaults, and all "
                             "dependent views, routines, and callers first. Altering the other side instead "
                             "may be the better business decision.")
                index_name = f'{operand["object"]}_{operand["column"]}_cast_idx'[:63]
                statements.append(f"CREATE INDEX CONCURRENTLY {quoted(index_name)} ON {table} (({column}::{target}));")
                notes.append("Stopgap: the expression index keeps the converted comparison indexable without a "
                             "column change; drop it after the type is fixed.")
        elif finding["category"] in ("routine parameter or variable", "cursor parameter"):
            column = next((o for o in operands if o["column"]), None)
            parameter = next((o for o in operands if not o["column"]), None)
            if column and parameter:
                notes.append(f'Declare {parameter["kind"]} {parameter.get("name") or "(unnamed)"} as '
                             f'{column["declared_type"]} in {finding["schema"]}.{finding["object"]}'
                             f'({finding.get("signature") or ""}) to match '
                             f'{column["schema"]}.{column["object"]}.{column["column"]}.')
        elif finding["category"] == "bind parameter":
            column = next((o for o in operands if o["column"]), None)
            if column:
                notes.append(f'Bind this parameter as {column["declared_type"]} in the application or ORM mapping '
                             f'for {column["schema"]}.{column["object"]}.{column["column"]} '
                             "(for example JDBC setLong for bigint instead of setBigDecimal).")
        if statements or notes:
            suggestions.append(dict(
                finding=finding["finding"], severity=finding["severity"], category=finding["category"],
                object=f'{finding["schema"]}.{finding["object"]}', kind=finding["kind"],
                statements=statements, notes=notes,
            ))
    return suggestions


def fix_script(suggestions):
    lines = [
        "-- Cast-audit fix suggestions. REVIEW EVERY STATEMENT BEFORE RUNNING.",
        "-- ALTER ... TYPE takes an ACCESS EXCLUSIVE lock and usually rewrites the table.",
        "-- Validate value ranges, scale, defaults, dependent objects, and application callers first.",
        "",
    ]
    for fix in suggestions:
        lines.append(f'-- Finding {fix["finding"]} ({fix["severity"]}, {fix["category"]}) on {fix["kind"]} {fix["object"]}')
        for note in fix["notes"]:
            lines.append(f"-- NOTE: {note}")
        lines.extend(fix["statements"])
        lines.append("")
    if not suggestions:
        lines.append("-- No actionable fix suggestions for this run.")
    return "\n".join(lines) + "\n"
