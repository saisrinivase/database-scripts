import argparse
import json
import os
import sys
from pathlib import Path

from .analyzer import analyze
from .correlation import correlate
from .parser import sources_from_paths
from .report import render_html, render_json, render_text


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="aurora-oom-finder", description="Find and explain out-of-memory incidents in Aurora PostgreSQL logs.")
    commands = parser.add_subparsers(dest="command")

    run = commands.add_parser("analyze", help="Analyse log files, directories, .gz or .zip bundles")
    run.add_argument("logs", nargs="+", type=Path, help="postgresql.log files, csvlog, CloudWatch JSON/CSV exports, .gz, .zip or directories")
    run.add_argument("--format", choices=("text", "json", "html"), default="text")
    run.add_argument("--output", type=Path, help="Write the report here instead of stdout")
    run.add_argument("--instance", default="", help="Instance/cluster label for the report header (Aurora logs do not carry it)")
    run.add_argument("--lookback-minutes", type=int, default=10, help="Pressure window examined before each incident (default 10)")
    run.add_argument("--incident-gap-seconds", type=int, default=120, help="Primary events closer than this are one incident (default 120)")
    run.add_argument("--support-start", default="", help="AWS Support window start, ISO-8601 with timezone")
    run.add_argument("--support-end", default="", help="AWS Support window end, ISO-8601 with timezone")
    run.add_argument("--log-stream", default="", help="Exact PostgreSQL CloudWatch stream for the reader")
    run.add_argument("--resource-id", default="", help="Reader immutable DbiResourceId for RDSOSMetrics")
    run.add_argument("--enhanced-monitoring", type=Path, help="Optional reader RDSOSMetrics filter-log-events JSON export")
    run.add_argument("--native-peaks", type=Path, help="Optional pre-incident pgHealth history.py snapshot JSON")
    run.add_argument("--fail-on-incident", action="store_true", help="Exit 2 when at least one incident is found (for pipelines)")

    web = commands.add_parser("serve", help="Start the local upload UI")
    web.add_argument("--host", default="127.0.0.1")
    web.add_argument("--port", type=int, default=8080)
    web.add_argument("--max-upload-mb", type=int, default=512)

    args = parser.parse_args(argv)
    if args.command == "serve":
        from .server import serve
        serve(args.host, args.port, args.max_upload_mb)
        return 0
    if args.command != "analyze":
        parser.print_help()
        return 1

    missing = [str(path) for path in args.logs if not path.exists()]
    if missing:
        print("not found: " + ", ".join(missing), file=sys.stderr)
        return 1
    sources = sources_from_paths(args.logs)
    if not sources:
        print("no readable log content in the given paths", file=sys.stderr)
        return 1
    result = analyze(sources, lookback_minutes=args.lookback_minutes, gap_seconds=args.incident_gap_seconds, instance=args.instance)
    try:
        result = correlate(result, reader=args.instance, log_stream=args.log_stream, resource_id=args.resource_id,
                           support_start=args.support_start, support_end=args.support_end,
                           em=json.loads(args.enhanced_monitoring.read_text()) if args.enhanced_monitoring else None,
                           peaks=json.loads(args.native_peaks.read_text()) if args.native_peaks else None)
    except (ValueError, OSError, TypeError) as exc:
        print(f"Evidence input rejected: {exc}", file=sys.stderr)
        return 1
    rendered = {"text": render_text, "json": render_json, "html": render_html}[args.format](result)
    if args.output:
        try:
            with os.fdopen(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as handle:
                handle.write(rendered)
        except OSError as exc:
            print(f"Report not written: {exc}", file=sys.stderr)
            return 1
        print(f"{result['summary']['headline']} Report: {args.output}")
    else:
        sys.stdout.write(rendered)
    if args.fail_on_incident and result["summary"]["incident_count"]:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
