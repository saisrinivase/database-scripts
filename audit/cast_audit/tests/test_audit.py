import json
import os
import tempfile
import unittest
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from castaudit.audit import inspect
from castaudit.baseline import apply_baseline, fingerprint, load_baseline, write_baseline
from castaudit.cli import load_config
from castaudit.metadata import read_catalog
from castaudit.report import cell, html_report, write_reports
from castaudit.routines import path_for

DSN = os.environ.get("CAST_AUDIT_TEST_DSN")


class BaselineTests(unittest.TestCase):
    FINDING = dict(kind="view", schema="app", object="numeric_join", category="join mismatch",
                   statement_id="abc123", byte_offset=10, routine_line=None,
                   operands=[dict(schema="app", object="customers", column="id", declared_type="bigint"),
                             dict(schema="app", object="orders", column="id", declared_type="numeric(16,2)")])

    def test_fingerprint_is_stable_and_ignores_volatile_fields(self):
        finding = dict(self.FINDING)
        volatile = finding | {"workload": [{"calls": 99}], "estimated_table_rows": 123456, "severity": "high"}
        self.assertEqual(fingerprint(finding), fingerprint(volatile))
        self.assertNotEqual(fingerprint(finding), fingerprint(finding | {"category": "cast"}))

    def test_baseline_cycle_marks_new_and_known(self):
        report = {"findings": [dict(self.FINDING)], "summary": {}}
        self.assertEqual(apply_baseline(report, set()), 1)
        self.assertEqual(report["findings"][0]["baseline_status"], "new")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "baseline.json"
            write_baseline(report, path)
            known = load_baseline(path)
            second = {"findings": [dict(self.FINDING), dict(self.FINDING, category="cast")], "summary": {}}
            self.assertEqual(apply_baseline(second, known), 1)
            statuses = {f["category"]: f["baseline_status"] for f in second["findings"]}
            self.assertEqual(statuses, {"join mismatch": "known", "cast": "new"})
            self.assertEqual(second["summary"]["new_findings"], 1)
            (Path(tmp) / "bad.json").write_text('{"fingerprints": [1]}')
            with self.assertRaises(ValueError):
                load_baseline(Path(tmp) / "bad.json")


class SafetyTests(unittest.TestCase):
    def test_export_escapes_sql_html_and_spreadsheet_formulas(self):
        attack = "</script><script>alert(1)</script>"
        html = html_report({"source": attack})
        self.assertNotIn(attack, html)
        self.assertIn(r"\u003c/script\u003e", html)
        self.assertIn("script-src 'sha256-", html)
        for pattern in ('=1+1', '  @formula', '\tvalue', '\ufeff-1'):
            self.assertTrue(cell(pattern).startswith("'"))

    def test_config_rejects_secrets_and_nonboolean(self):
        for value in ({"password": "secret"}, {"workload": "false"}, {"statement_timeout_ms": True}):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "config.json"
                path.write_text(json.dumps(value))
                with self.assertRaises(ValueError):
                    load_config(path)

    def test_search_path(self):
        self.assertEqual(path_for({"settings": ['search_path="With Space", public']}, [])[0],
                         ("pg_catalog", "With Space", "public"))
        self.assertEqual(path_for({"settings": ['search_path="$user", public']}, [])[0], ())


@unittest.skipUnless(DSN, "Set CAST_AUDIT_TEST_DSN to a dedicated disposable database.")
class DatabaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Guard production endpoints against accidental fixture installation.
        with psycopg.connect(DSN, row_factory=dict_row) as conn:
            database = conn.execute("SELECT current_database() AS name").fetchone()["name"]
            if not database.startswith("cast_audit_test"):
                raise ValueError("fixture requires a new disposable database named cast_audit_test*")
            conn.execute(Path(__file__).with_name("fixture.sql").read_text())
        with psycopg.connect(DSN, row_factory=dict_row, options="-c search_path=pg_catalog") as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cls.data = read_catalog(conn, ["cast_fixture"])
        cls.report = inspect(cls.data, {})

    def findings(self, obj):
        return [r for r in self.report["findings"] if r["object"] == obj]

    def test_cross_type_operators_and_index_evidence(self):
        numeric = next(r for r in self.findings("numeric_join") if r["category"] == "join mismatch")
        self.assertEqual(numeric["severity"], "high")
        self.assertEqual(numeric["operands"][0]["declared_type"], "bigint")
        self.assertEqual(numeric["operands"][1]["declared_type"], "numeric(16,2)")
        for name in ("compatible_join", "text_join", "temporal_join"):
            row = next(r for r in self.findings(name) if r["category"] == "join mismatch")
            self.assertEqual(row["severity"], "low")
        compatible = self.findings("compatible_join")[0]
        self.assertTrue(any("search operator in key family" in i["outcome"] for i in compatible["indexes"]))
        with psycopg.connect(DSN) as conn:
            conn.execute("SET LOCAL enable_seqscan=off")
            conn.execute("SET LOCAL enable_bitmapscan=off")
            def conditions(predicate):
                plan = conn.execute("EXPLAIN (FORMAT JSON) SELECT code FROM cast_fixture.customers WHERE " + predicate).fetchone()[0]
                return plan[0]["Plan"]
            self.assertIn("Index Cond", conditions("id=42::integer"))
            # The fixture also has an expression index, which can make the converted comparison indexable.
            converted = conditions("id=42::numeric")
            self.assertEqual(converted.get("Index Name"), "customers_cast_expr")
            self.assertIn("(id)::numeric", converted["Index Cond"])

    def test_routine_cursor_dynamic_and_stored_body(self):
        for name in ("find_numeric", "find_local", "inline_body"):
            self.assertTrue(any(r["category"] == "routine parameter or variable" for r in self.findings(name)), name)
        self.assertTrue(any(r["category"] == "cursor parameter" for r in self.findings("find_cursor")))
        dynamic = self.findings("dynamic_case")
        self.assertTrue(any(r["origin"].startswith("constant dynamic SQL") for r in dynamic))
        self.assertTrue(any(r["confidence"] == "unresolved" and "Dynamic SQL" in r["reason"] for r in dynamic))
        self.assertTrue(any(r["category"] == "cast" for r in self.findings("customers_cast_expr")))
        self.assertTrue(any(r["category"] == "cast" for r in self.findings("cast_view")))

    def test_nested_domain_partition_inventory_and_exports(self):
        self.assertTrue(any(r["category"] == "join mismatch" for r in self.findings("nested_join")))
        self.assertTrue(any(r["category"] == "foreign key mismatch" for r in self.findings("events_customer_id_fkey")))
        self.assertTrue(any(r["category"] == "join mismatch" for r in self.findings("domain_join")))
        rows = self.report["inventory"]
        self.assertTrue(any(r["kind"] == "partitioned table" for r in rows))
        self.assertTrue(any(r["array_element"] == "integer" for r in rows))
        self.assertTrue(any(r["domain_base"] and r["underlying"] == "bigint" for r in rows))
        self.assertTrue(any(r["numeric_scale"] == 2 for r in rows))
        self.assertTrue(any(r["dependencies"] for r in self.report["views"]))
        self.assertTrue(all(r["source"] is None for r in self.report["findings"]))
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output"
            write_reports(self.report, output)
            self.assertTrue((output / "report.html").is_file())
            self.assertEqual(len(json.loads((output / "report.json").read_text())["schemas"]), 1)
            self.assertTrue((output / "inventory.csv").is_file())
        if os.environ.get("CAST_AUDIT_SAMPLE_OUTPUT"):
            write_reports(inspect(self.data, {"include_source": True}), Path(os.environ["CAST_AUDIT_SAMPLE_OUTPUT"]))

    def test_catalog_requires_read_only(self):
        with psycopg.connect(DSN, row_factory=dict_row) as conn, self.assertRaises(ValueError):
            read_catalog(conn, ["cast_fixture"])

    def test_workload_statement_analysis_impact_and_fixes(self):
        usage = [
            dict(query="SELECT c.id FROM cast_fixture.customers c JOIN cast_fixture.orders o ON c.id = o.id",
                 queryid=101, calls=50, total_exec_time=5000.0, mean_exec_time=100.0,
                 shared_blks_read=10, temp_blks_read=0, temp_blks_written=0),
            dict(query="SELECT code FROM cast_fixture.customers WHERE id = $1",
                 queryid=102, calls=9, total_exec_time=90.0, mean_exec_time=10.0,
                 shared_blks_read=1, temp_blks_read=0, temp_blks_written=0),
            dict(query="SELECT count(*) FROM pg_stat_activity WHERE state = $1",
                 queryid=103, calls=3, total_exec_time=3.0, mean_exec_time=1.0,
                 shared_blks_read=0, temp_blks_read=0, temp_blks_written=0),
        ]
        report = inspect(dict(self.data, usage=usage), {"workload": True})
        self.assertEqual(report["summary"]["workload_statements_analyzed"], 3)
        statements = [f for f in report["findings"] if f["kind"] == "workload statement"]
        join = next(f for f in statements if f["category"] == "join mismatch")
        self.assertEqual(join["severity"], "high")
        self.assertEqual(join["workload"][0]["calls"], 50)
        self.assertEqual({o["declared_type"] for o in join["operands"]}, {"bigint", "numeric(16,2)"})
        bind = next(f for f in statements if f["category"] == "bind parameter")
        self.assertEqual(bind["severity"], "informational")
        self.assertEqual(bind["confidence"], "unresolved")
        operand_kinds = {o["kind"] for o in bind["operands"]}
        self.assertEqual(operand_kinds, {"column", "bind parameter"})
        # Monitoring queries over unmodeled catalogs must not produce unresolved noise.
        self.assertFalse(any(f["category"] == "unresolved" for f in statements))
        self.assertIn("estimated_table_rows", join)
        self.assertIn("table_scans", join)
        fixes = {fix["finding"]: fix for fix in report["fixes"]}
        join_fix = fixes[join["finding"]]
        self.assertTrue(any(s.startswith("ALTER TABLE") for s in join_fix["statements"]))
        self.assertTrue(any("CREATE INDEX CONCURRENTLY" in s for s in join_fix["statements"]))
        bind_fix = fixes[bind["finding"]]
        self.assertTrue(any("bigint" in note for note in bind_fix["notes"]))
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "out"
            write_reports(report, output)
            script = (output / "fixes.sql").read_text()
            self.assertIn("REVIEW EVERY STATEMENT", script)
            self.assertIn("ALTER TABLE", script)
            self.assertTrue((output / "fixes.csv").is_file())

    def test_sql_client_report(self):
        script = Path(__file__).resolve().parents[1] / "pgadmin_dbeaver_cast_audit.sql"
        default_query = script.read_text()
        query = default_query.replace("ARRAY[]::text[]", "ARRAY['cast_fixture','missing_fixture']::text[]")
        query = query.replace("false AS include_inventory", "true AS include_inventory", 1)
        query = query.replace(
            "-- ,('order join','app','customers','id','app','orders','customer_id')",
            """,('numeric join','cast_fixture','customers','id','cast_fixture','orders','id')
               ,('integer join','cast_fixture','customers','id','cast_fixture','orders','customer_small')
               ,('text join','cast_fixture','customers','code','cast_fixture','orders','code')
               ,('array join','cast_fixture','customers','tag_ids','cast_fixture','orders','id')
               ,('bad column','cast_fixture','customers','absent','cast_fixture','orders','id')""")
        query = query.replace(
            "-- ,('customer lookup $1','app','customers','id','pg_catalog.numeric')",
            """,('actual bind','cast_fixture','customers','id','pg_catalog.numeric')
               ,('compatible bind','cast_fixture','customers','id','pg_catalog.int4')
               ,('unknown bind','cast_fixture','customers','id','not_a_type')""")
        with psycopg.connect(DSN, row_factory=dict_row) as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SET LOCAL ROLE pg_read_all_settings")
            rows = conn.execute(query).fetchall()
            default_rows = conn.execute(default_query).fetchall()
            source_rows = conn.execute(query.replace(
                "false AS include_source", "true AS include_source", 1)).fetchall()
        self.assertEqual(rows[0]["section"], "00_SUMMARY")
        self.assertEqual(rows[1]["priority"], "P1")
        self.assertFalse(any(r["section"] == "40_COLUMN_INVENTORY" for r in default_rows))
        self.assertTrue(any(r["section"] == "01_SCOPE" and r["schema_name"] == "missing_fixture" for r in rows))
        checks = {r["evidence"].get("pair"): r for r in rows if r["section"] == "10_COLUMN_PAIR"}
        self.assertEqual(checks["numeric join"]["severity"], "HIGH")
        self.assertEqual(checks["numeric join"]["evidence"]["left_conversion"], "cast function")
        self.assertEqual(checks["integer join"]["severity"], "LOW")
        self.assertEqual(checks["text join"]["evidence"]["left_conversion"], "binary relabel")
        self.assertEqual(checks["array join"]["severity"], "UNRESOLVED")
        self.assertIsNone(checks["array join"]["evidence"]["operator"])
        self.assertTrue(any(r["finding"] == "Requested column could not be bound" for r in rows))
        self.assertTrue(any(r["section"] == "20_FOREIGN_KEY" and r["severity"] == "LOW" for r in rows))
        self.assertTrue(any(r["section"] == "30_TYPE_HOTSPOT" for r in rows))
        self.assertTrue(any(r["section"] == "60_INDEX_EXPRESSIONS" for r in rows))
        self.assertTrue(all("source" not in r["evidence"] for r in rows))
        self.assertTrue(any(r["section"] == "70_VIEW_SOURCE" and r["evidence"]["definition"] for r in source_rows))
        bind_checks = {r["evidence"].get("right"): r for r in rows if r["section"] == "11_BIND_CHECK"}
        actual = bind_checks["actual bind"]
        self.assertEqual(actual["priority"], "P1")
        self.assertEqual(actual["affected_indexes"], "customers_pkey")
        self.assertTrue(any(r["section"] == "11_BIND_CHECK" and r["severity"] == "UNRESOLVED" for r in rows))
        self.assertEqual(bind_checks["compatible bind"]["severity"], "LOW")
        with psycopg.connect(DSN) as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SET LOCAL enable_seqscan=off")
            conn.execute("SET LOCAL enable_bitmapscan=off")
            bad = "\n".join(r[0] for r in conn.execute(actual["plan_check"]))
            better = "\n".join(r[0] for r in conn.execute(actual["alternative_plan_check"]))
        self.assertIn("customers_cast_expr", bad)
        self.assertIn("customers_pkey", better)
        self.assertIn("Index Cond", better)

    def test_unprivileged_catalog_inventory(self):
        with psycopg.connect(DSN, row_factory=dict_row) as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SET LOCAL search_path = pg_catalog")
            conn.execute("SET LOCAL ROLE pg_read_all_settings")
            orders = next(r["relation"] for r in self.data["inventory"] if r["object"] == "orders")
            self.assertFalse(conn.execute(
                "SELECT has_table_privilege(%s::oid, 'SELECT') AS allowed", (orders,)
            ).fetchone()["allowed"])
            inventory = read_catalog(conn, ["cast_fixture"])["inventory"]
            column = next(r for r in inventory if r["relation"] == orders and r["column"] == "id")
            self.assertEqual((column["numeric_precision"], column["numeric_scale"]), (16, 2))

    def test_pasted_plan_evidence(self):
        from psycopg import sql

        query = (Path(__file__).resolve().parents[1] / "pgadmin_dbeaver_cast_audit.sql").read_text()
        query = query.replace("10000::numeric AS min_rows_removed_for_p1", "100::numeric AS min_rows_removed_for_p1")
        with psycopg.connect(DSN, row_factory=dict_row) as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SET LOCAL enable_indexscan=off")
            conn.execute("SET LOCAL enable_indexonlyscan=off")
            conn.execute("SET LOCAL enable_bitmapscan=off")
            filtered = conn.execute(
                "EXPLAIN (ANALYZE, VERBOSE, FORMAT JSON, TIMING OFF) "
                "SELECT * FROM cast_fixture.customers c WHERE c.id = 42::numeric LIMIT 2"
            ).fetchone()["QUERY PLAN"]
            conn.execute("SET LOCAL enable_indexscan=on")
            conn.execute("SET LOCAL enable_seqscan=off")
            indexed = conn.execute(
                "EXPLAIN (VERBOSE, FORMAT JSON) SELECT * FROM cast_fixture.customers c WHERE c.id = 42::numeric"
            ).fetchone()["QUERY PLAN"]
            literal = [{"Plan": {"Node Type": "Seq Scan", "Schema": "cast_fixture",
                                 "Relation Name": "customers", "Alias": "c",
                                 "Filter": "(c.code = '(c.id)::numeric'::text)",
                                 "Actual Loops": 1, "Rows Removed by Filter": 999}}]
            payloads = [("filtered", filtered), ("indexed", indexed), ("literal only", literal),
                        ("malformed", {"not": "a plan"})]
            values = ", ".join(sql.SQL("({}, {}::jsonb)").format(
                sql.Literal(label), sql.Literal(json.dumps(plan))).as_string(conn) for label, plan in payloads)
            conn.execute("SET LOCAL ROLE pg_read_all_settings")
            rows = conn.execute(query.replace("VALUES (NULL::text, NULL::jsonb)", "VALUES " + values)).fetchall()
        self.assertEqual(rows[0]["evidence"]["supplied_plans"], 4)
        self.assertTrue(any(r["object_name"] == "malformed" and r["severity"] == "UNRESOLVED" for r in rows))
        findings = {r["evidence"]["plan_label"]: r for r in rows if r["section"] == "13_PLAN_CAST"}
        self.assertEqual(findings["filtered"]["priority"], "P1")
        self.assertEqual(findings["filtered"]["plan_predicate_kind"], "Filter")
        self.assertEqual(findings["filtered"]["evidence"]["approx_rows_removed"], 999)
        self.assertEqual(findings["filtered"]["evidence"]["column_cast_candidates"], ["id"])
        self.assertGreater(len(findings["filtered"]["evidence"]["node_path"]), 1)
        self.assertEqual(findings["indexed"]["severity"], "LOW")
        self.assertEqual(findings["indexed"]["index_in_plan"], "customers_cast_expr")
        self.assertIsNone(findings["indexed"]["evidence"]["approx_rows_removed"])
        self.assertEqual(findings["literal only"]["severity"], "INFO")
