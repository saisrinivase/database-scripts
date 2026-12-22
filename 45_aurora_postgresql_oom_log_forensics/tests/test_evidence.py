"""Synthetic log regressions; these tests never connect to PostgreSQL or AWS."""
import csv
import io
import json
import unittest

from aurora_oom_finder.analyzer import analyze
from aurora_oom_finder.parser import sources_from_bytes, iter_records
from aurora_oom_finder.report import render_html, render_text, render_json


def line(second, pid, text):
    return f"2024-05-01 10:00:{second:02d} UTC:h:app@db:[{pid}]:{text}"


def run_text(text):
    return analyze(sources_from_bytes("generated.log", text.encode()))


class QueryEvidenceTests(unittest.TestCase):
    SQL = "SELECT '" + "x" * 7000 + "' AS payload\nFROM generated_table; -- SQL_END"

    def test_split_cloudwatch_error_detail_and_statement(self):
        events = [{"timestamp": 1714557600000, "message": msg} for msg in [
            line(0, 7, "ERROR: out of memory"),
            line(0, 7, 'DETAIL: Failed on request of size 4096 in memory context "ExecutorState".'),
            line(0, 7, "STATEMENT: " + self.SQL),
        ]]
        result = analyze(sources_from_bytes("export.json", json.dumps({"logStreamName": "writer", "events": events}).encode()))
        victim = result["incidents"][0]["victim"]
        self.assertEqual(victim["statement"], self.SQL)
        self.assertEqual(victim["statement_status"], "captured")
        self.assertEqual(victim["request_size_bytes"], 4096)
        self.assertEqual(result["incidents"][0]["stream"], "writer")
        for renderer in (render_html, render_text, render_json):
            self.assertIn("SQL_END", renderer(result))
        self.assertIn(self.SQL, render_text(result))

    def test_split_cloudwatch_postmaster_failed_query(self):
        messages = [line(0, 1, "LOG: server process (PID 7) was terminated by signal 9: Killed"),
                    line(0, 1, "DETAIL: Failed process was running: " + self.SQL)]
        payload = {"events": [{"message": msg} for msg in messages]}
        victim = analyze(sources_from_bytes("export.json", json.dumps(payload).encode()))["incidents"][0]["victim"]
        self.assertEqual(victim["statement"], self.SQL)

    def test_insights_field_value_rows(self):
        payload = {"results": [[{"field": "@message", "value": line(0, 7, "ERROR: out of memory")},
                                 {"field": "@logStream", "value": "writer"}],
                                [{"field": "@message", "value": line(0, 7, "STATEMENT: SELECT 42")},
                                 {"field": "@logStream", "value": "writer"}]]}
        result = analyze(sources_from_bytes("insights.json", json.dumps(payload).encode()))
        self.assertEqual(result["incidents"][0]["victim"]["statement"], "SELECT 42")

    def test_cloudwatch_csv_split_events(self):
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["@timestamp", "@message", "@logStream"])
        writer.writerow(["2024-05-01 10:00:00", line(0, 7, "ERROR: out of memory"), "writer"])
        writer.writerow(["2024-05-01 10:00:00", line(0, 7, "STATEMENT: " + self.SQL), "writer"])
        result = analyze(sources_from_bytes("insights.csv", buf.getvalue().encode()))
        self.assertEqual(result["incidents"][0]["victim"]["statement"], self.SQL)

    def test_prior_statement_is_full_but_only_a_candidate(self):
        result = run_text("\n".join([
            line(0, 7, "LOG: duration: 0.1 ms parse <unnamed>: " + self.SQL),
            line(5, 1, "LOG: server process (PID 7) was terminated by signal 9: Killed"),
        ]))
        victim = result["incidents"][0]["victim"]
        self.assertEqual(victim["statement"], self.SQL)
        self.assertEqual(victim["statement_status"], "candidate")
        self.assertEqual(victim["phase_at_death"]["confidence"], "low")

    def test_absent_query_is_visible_and_not_invented(self):
        result = run_text(line(0, 7, "ERROR: out of memory"))
        self.assertEqual(result["incidents"][0]["victim"]["statement_status"], "not_captured")
        self.assertIn("SQL query text", render_html(result))
        self.assertIn("No query text was available", render_html(result))

    def test_query_html_is_escaped_and_not_truncated(self):
        sql = "SELECT '<script>alert(1)</script>' AS value; " + "-" * 5000 + "END_MARKER"
        result = run_text(line(0, 7, "ERROR: out of memory") + "\n" + line(0, 7, "STATEMENT: " + sql))
        html = render_html(result)
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("END_MARKER", html)
        self.assertIn("minmax(0,1fr)", html)
        self.assertIn("name='viewport'", html)


class AttributionTests(unittest.TestCase):
    def test_same_pid_on_different_streams_is_not_joined(self):
        events = [
            {"logStreamName": "reader", "message": line(0, 7, "LOG: execute <unnamed>: SELECT secret_reader")},
            {"logStreamName": "writer", "message": line(5, 7, "ERROR: out of memory")},
            {"logStreamName": "reader", "message": line(5, 7, "ERROR: out of memory")},
            {"logStreamName": "reader", "message": line(5, 7, "STATEMENT: SELECT secret_reader")},
        ]
        result = analyze(sources_from_bytes("mixed.json", json.dumps(events).encode()))
        self.assertEqual(result["summary"]["incident_count"], 2)
        writer = next(i for i in result["incidents"] if i["stream"] == "writer")
        self.assertEqual(writer["victim"]["statement"], "")

    def test_sigkill_does_not_prove_oom_or_restart(self):
        incident = run_text(line(0, 1, "LOG: server process (PID 7) was terminated by signal 9: Killed"))["incidents"][0]
        self.assertEqual(incident["kind"], "process_sigkill")
        self.assertFalse(incident["blast_radius"]["postmaster_reinitialized"])
        self.assertIn("OOM cause unconfirmed", incident["headline"])
        self.assertEqual(incident["victim"]["statement"], "")

    def test_fast_duration_does_not_prove_complete_logging(self):
        result = run_text(line(0, 7, "LOG: duration: 0.01 ms parse <unnamed>: SELECT 1") + "\n" + line(5, 7, "ERROR: out of memory"))
        self.assertIsNone(result["incidents"][0]["pressure"]["full_phase_logging"])
        self.assertEqual(result["incidents"][0]["victim"]["phase_at_death"]["confidence"], "low")

    def test_overlapping_lookback_windows_keep_their_own_context(self):
        text = "\n".join([line(0, 7, "LOG: duration: 1 ms parse <unnamed>: SELECT 1"),
                            line(5, 7, "ERROR: out of memory"),
                            "2024-05-01 10:03:00 UTC:h:app@db:[7]:ERROR: out of memory"])
        result = run_text(text)
        self.assertEqual(len(result["incidents"]), 2)
        self.assertTrue(all(i["victim"]["statement"] == "SELECT 1" for i in result["incidents"]))
        self.assertEqual(result["incidents"][1]["pressure"]["prior_out_of_memory_errors"], 1)

    def test_recovery_events_do_not_cross_streams(self):
        payload = [
            {"logStreamName": "writer", "message": line(0, 7, "ERROR: out of memory")},
            {"logStreamName": "reader", "message": line(5, 1, "LOG: all server processes terminated; reinitializing")},
        ]
        result = analyze(sources_from_bytes("mixed.json", json.dumps(payload).encode()))
        self.assertFalse(result["incidents"][0]["blast_radius"]["postmaster_reinitialized"])

    def test_records_wrapper_does_not_duplicate_events(self):
        payload = {"Records": [{"message": line(0, 7, "ERROR: out of memory")} ]}
        self.assertEqual(len(list(iter_records(sources_from_bytes("export.json", json.dumps(payload).encode())))), 1)


class SqlLimitTests(unittest.TestCase):
    def test_million_character_boundary_and_explicit_truncation(self):
        from aurora_oom_finder.sql_text import captured_sql
        for size in (999999, 1000000, 1000001):
            with self.subTest(size=size):
                sql = "é" * size
                value = captured_sql(sql)
                self.assertEqual(len(value["statement"]), min(size, 1000000))
                self.assertEqual(value["statement_original_characters"], size)
                self.assertEqual(value["statement_truncated"], size > 1000000)

    def test_report_preserves_million_and_marks_overflow(self):
        sql = "SELECT '" + "x" * 1000000 + "'"
        result = run_text(line(0, 7, "ERROR: out of memory") + "\n" + line(0, 7, "STATEMENT: " + sql))
        victim = result["incidents"][0]["victim"]
        self.assertEqual(len(victim["statement"]), 1000000)
        self.assertTrue(victim["statement_truncated"])
        self.assertIn("SQL truncated explicitly", render_html(result))
        self.assertEqual(result["incidents"][0]["conclusion"]["finding"], "Backend memory allocation failed")
