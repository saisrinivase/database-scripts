import base64
import csv
import hashlib
import json
from importlib.resources import files

from .fixes import fix_script


def json_text(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False)


def cell(value):
    result = value if isinstance(value, str) else json_text(value)
    # Neutralize formula prefixes even when preceded by whitespace or control characters.
    if result.lstrip(" \t\r\n\v\f\ufeff").startswith(("=", "+", "-", "@")) or result.startswith(("\t", "\r", "\n")):
        return "'" + result
    return result


def html_report(report):
    template = files(__package__).joinpath("dashboard.html").read_text(encoding="utf-8")
    for tag in ("script", "style"):
        content = template.split(f"<{tag}>", 1)[1].split(f"</{tag}>", 1)[0]
        digest = base64.b64encode(hashlib.sha256(content.encode()).digest()).decode()
        template = template.replace(f"__{tag.upper()}_HASH__", f"'sha256-{digest}'")
    payload = json_text(report).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return template.replace("__AUDIT_DATA__", payload)


def write_reports(report, output):
    artifacts = {"findings": report["findings"], "columns": report["column_hotspots"],
                 "routines": report["routines"], "routine_hotspots": report["routine_hotspots"],
                 "indexes": report["indexes"], "inventory": report["inventory"], "types": report["types"],
                 "views": report["views"], "fixes": report.get("fixes", [])}
    html = html_report(report)
    payload = json_text(report)
    output.mkdir(mode=0o700)
    (output / "report.json").write_text(payload + "\n", encoding="utf-8")
    (output / "report.html").write_text(html, encoding="utf-8")
    (output / "fixes.sql").write_text(fix_script(report.get("fixes", [])), encoding="utf-8")
    for name, rows in artifacts.items():
        fields = list(dict.fromkeys(key for row in rows for key in row))
        with (output / f"{name}.csv").open("x", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(fields or ["no_rows"])
            writer.writerows([cell(r.get(k)) for k in fields] for r in rows)
