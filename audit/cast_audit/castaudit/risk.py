def index_evidence(catalog, operands, operator, methods):
    evidence = []
    for side, (operand, method) in enumerate(zip(operands, methods)):
        if not operand or not operand.column or operand.derived:
            continue
        member = operator and operator["oid" if side == 0 else "commutator"]
        for idx in catalog.indexes[operand.column] + [
            r for r in catalog.indexes[operand.column[0], 0] if r["usable"]
        ]:
            if not idx["usable"]:
                outcome = "index not valid, live, and ready"
            elif idx["expression"]:
                outcome = "expression index; exact expression match not assessed"
            elif operand.wrapped or method in ("cast function", "I/O cast"):
                outcome = "column conversion may prevent this plain key from supplying the search condition"
            elif not member:
                outcome = "search operator not established"
            elif (idx["family"], member) in catalog.amops:
                outcome = "search operator in key family; planner choice, collation and predicate not verified"
            else:
                outcome = "search operator not in key family for this orientation"
            evidence.append(dict(side="left" if side == 0 else "right", index=idx["name"],
                                 position=idx["position"], partial=idx["partial"], outcome=outcome,
                                 conversion_risk=idx["usable"] and not idx["expression"]
                                 and (operand.wrapped or method in ("cast function", "I/O cast"))))
    return evidence


def classify(category, methods, indexes, resolved):
    if not resolved:
        return "informational", "Conversion or expression could not be resolved; no performance claim."
    if category != "cast" and any(i["conversion_risk"] for i in indexes):
        return "high", "A conversion expression is predicted on an indexed column; plan impact is not confirmed."
    if category == "cast" and all(m in ("none", "binary relabel", "domain unwrap") for m in methods):
        return "low", "No per-row cast function is indicated; typmods and collation still matter."
    if category != "cast" and all(m in ("none", "binary relabel", "domain unwrap") for m in methods):
        return "low", "Catalog resolution found an exact cross-type operator or a compatible relabel."
    return "medium", "Conversion is present or predicted; cost, frequency and semantics require validation."


RECOMMENDATION = (
    "Check representative plans and application bind types. Preserve comparison semantics; "
    "before narrowing NUMERIC, verify scale, range, constraints and all callers."
)
