import argparse
import json
import sys
from pathlib import Path

import psycopg

from .audit import inspect
from .baseline import apply_baseline, load_baseline, write_baseline
from .metadata import collect
from .report import write_reports


def load_config(path):
    config = json.loads(path.read_text(encoding="utf-8")) if path else {}
    if not isinstance(config, dict):
        raise ValueError("configuration must be a JSON object")
    if set(config) - {"service", "sslmode", "schemas", "assumed_routine_search_path",
                      "statement_timeout_ms", "workload", "include_source"}:
        raise ValueError("unsupported configuration key (put libpq credentials outside the config)")
    for key in ("schemas", "assumed_routine_search_path"):
        if key in config and (not isinstance(config[key], list) or
                              any(not isinstance(s, str) or not s or "\0" in s for s in config[key])):
            raise ValueError(f"{key} must be an array of nonempty strings")
    if "service" in config and (not isinstance(config["service"], str) or not config["service"]):
        raise ValueError("service must be a nonempty libpq service name")
    if config.get("sslmode", "verify-full") not in ("disable", "allow", "prefer", "require", "verify-ca", "verify-full"):
        raise ValueError("invalid sslmode")
    for key in ("include_source", "workload"):
        if key in config and type(config[key]) is not bool:
            raise ValueError(f"{key} must be a boolean")
    timeout = config.get("statement_timeout_ms", 10000)
    if type(timeout) is not int or not 100 <= timeout <= 300000:
        raise ValueError("statement_timeout_ms must be an integer from 100 to 300000")
    return config


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only PostgreSQL data type and cast audit.")
    parser.add_argument("--config", type=Path, help="JSON settings; credentials use libpq")
    parser.add_argument("--schema", action="append", help="Audit this schema (repeatable); overrides config schemas")
    parser.add_argument("--output", required=True, type=Path, help="New directory for HTML, JSON and CSV reports")
    parser.add_argument("--baseline", type=Path, help="Known-findings JSON; findings are marked new or known against it")
    parser.add_argument("--update-baseline", action="store_true",
                        help="Write all current finding fingerprints to --baseline after reporting")
    parser.add_argument("--fail-on-new", action="store_true",
                        help="Exit with status 2 when findings are not in the baseline")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        if args.schema:
            config["schemas"] = args.schema
        if args.output.exists() or not args.output.parent.is_dir():
            raise ValueError("output must be a new directory with an existing parent")
        if args.update_baseline and not args.baseline:
            raise ValueError("--update-baseline requires --baseline")
        known = load_baseline(args.baseline) if args.baseline and args.baseline.exists() else set()
        data = collect(config)
        report = inspect(data, config)
        new = apply_baseline(report, known)
        write_reports(report, args.output)
        if args.update_baseline:
            write_baseline(report, args.baseline)
    except psycopg.Error as error:
        status = f" SQLSTATE {error.sqlstate}." if error.sqlstate else ""
        print(f"Database audit failed.{status} Check libpq settings, permissions and timeouts.", file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(f"Audit not completed: {error}", file=sys.stderr)
        return 1
    total = len(report["findings"])
    print(f"Reported {total} findings ({new} new) across {len(report['schemas'])} schemas. "
          f"Open {args.output / 'report.html'}")
    if args.fail_on_new and new:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
