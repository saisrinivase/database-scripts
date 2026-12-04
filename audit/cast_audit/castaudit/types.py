from collections import defaultdict
from dataclasses import dataclass


@dataclass(frozen=True)
class Operand:
    oid: int
    label: str
    kind: str
    column: tuple | None = None
    wrapped: bool = False
    original_oid: int | None = None
    derived: bool = False
    name: str | None = None


class Catalog:
    def __init__(self, data):
        self.data = data
        self.types = {r["oid"]: r for r in data["types"]}
        self.type_names = {(r["schema"], r["name"]): r["oid"] for r in data["types"]}
        self.columns = {}
        self.relations = defaultdict(dict)
        self.indexes = defaultdict(list)
        self.operators = defaultdict(list)
        self.functions = defaultdict(dict)
        for row in data["inventory"]:
            key = (row["relation"], row["number"])
            self.columns[key] = row
            self.relations[row["schema"], row["object"]][row["column"]] = Operand(
                row["type_oid"], row["declared"], "column", key)
        for row in data["indexes"]:
            self.indexes[row["relation"], row["number"]].append(row)
        for row in data["operators"]:
            self.operators[row["name"]].append(row)
        for row in data["functions"]:
            self.functions[row["schema"], row["name"]][tuple(row["args"])] = row
        self.casts = {(r["castsource"], r["casttarget"]): (r["castcontext"], r["castmethod"]) for r in data["casts"]}
        self.amops = {(r["amopfamily"], r["amopopr"]) for r in data["amops"]}

    def label(self, oid):
        return self.types.get(oid, {}).get("label", "unknown")

    def named_type(self, names, path, array=False):
        scopes = [(names[-2], names[-1])] if len(names) == 2 else [(s, names[0]) for s in path] if len(names) == 1 else []
        oid = next((self.type_names[p] for p in scopes if p in self.type_names), None)
        return self.types[oid]["array"] or None if oid and array else oid

    def base(self, oid):
        while self.types.get(oid, {}).get("base"):
            oid = self.types[oid]["base"]
        return oid

    def conversion(self, source, target):
        if source == target:
            return "none"
        source = self.base(source)
        if source == target:
            return "domain unwrap"
        cast = self.casts.get((source, target))
        if cast and cast[0] == "i":
            return {"b": "binary relabel", "f": "cast function", "i": "I/O cast"}[cast[1]]
        return None

    def operator(self, names, left, right, path):
        """Resolve exact and conservatively supported direct implicit candidates."""
        candidates = {}
        scopes = names[:-1] or path
        order = {s: i for i, s in enumerate(scopes)}
        for row in sorted(self.operators[names[-1]], key=lambda r: order.get(r["schema"], len(order))):
            if row["schema"] in order:
                candidates.setdefault((row["lhs"], row["rhs"]), row)
        if (left, right) in candidates:
            return candidates[left, right], ("none", "none")
        if any(self.types[self.base(oid)]["category"] in ("A", "C", "E", "P", "R", "U") for oid in (left, right)):
            return None, (None, None)
        bets = []
        for pair, op in candidates.items():
            methods = tuple(self.conversion(a, b) for a, b in zip((left, right), pair))
            if None in methods:
                continue
            exact = sum(self.base(a) == b for a, b in zip((left, right), pair))
            preferred = sum(
                self.base(a) != b and self.types[b]["preferred"]
                and self.types[self.base(a)]["category"] == self.types[b]["category"]
                for a, b in zip((left, right), pair))
            bets.append(((exact, preferred), op, methods))
        bets.sort(key=lambda result: result[0], reverse=True)
        if bets and (len(bets) == 1 or bets[0][0] != bets[1][0]):
            return bets[0][1], bets[0][2]
        return None, (None, None)
