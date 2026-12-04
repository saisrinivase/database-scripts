"""Baseline support: stable fingerprints so repeat runs can report only new findings."""

import hashlib
import json


def fingerprint(finding):
    operands = [[o.get(k) for k in ("schema", "object", "column", "declared_type")] if o else None
                for o in finding["operands"]]
    key = [finding["kind"], finding["schema"], finding["object"], finding.get("signature"),
           finding["category"], finding["statement_id"], finding.get("byte_offset"),
           finding.get("routine_line"), operands]
    return hashlib.sha256(json.dumps(key, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def apply_baseline(report, known):
    new = 0
    for finding in report["findings"]:
        finding["fingerprint"] = fingerprint(finding)
        finding["baseline_status"] = "known" if finding["fingerprint"] in known else "new"
        new += finding["baseline_status"] == "new"
    report["summary"]["new_findings"] = new
    return new


def load_baseline(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(data, dict) or not isinstance(data.get("fingerprints"), list)
            or any(not isinstance(item, str) for item in data["fingerprints"])):
        raise ValueError("baseline must be a JSON object with a fingerprints string array")
    return set(data["fingerprints"])


def write_baseline(report, path):
    fingerprints = sorted({finding.get("fingerprint") or fingerprint(finding)
                           for finding in report["findings"]})
    path.write_text(json.dumps({"version": 1, "fingerprints": fingerprints}, indent=1) + "\n",
                    encoding="utf-8")
