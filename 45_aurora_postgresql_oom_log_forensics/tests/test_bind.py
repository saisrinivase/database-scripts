import json
import unittest
from aurora_oom_finder.analyzer import analyze
from aurora_oom_finder.parser import sources_from_bytes
from aurora_oom_finder.report import render_html

def run(rows):
    return analyze(sources_from_bytes("generated.json", "\n".join(json.dumps(r) for r in rows).encode()))

def row(message, severity="ERROR", session="a", **extra):
    return dict(timestamp="2024-05-01 10:00:00 UTC", pid=7, session_id=session, error_severity=severity, message=message, **extra)

class BindTests(unittest.TestCase):
    def test_explicit_count_error_recovers_named_sql(self):
        result=run([row("duration: 1 ms parse S_1: SELECT $1", "LOG"), row('bind message supplies 0 parameters, but prepared statement "S_1" requires 1')])
        failure=result["bind_failures"][0]
        self.assertEqual(failure["statement"], "SELECT $1")
        self.assertEqual(failure["statement_association"], "same_session_named_parse")
        self.assertFalse(failure["restart_cause_proven"])
        self.assertIn("Explicit Bind failures", render_html(result))

    def test_different_session_cannot_supply_sql(self):
        result=run([row("duration: 1 ms parse S_1: SELECT $1", "LOG", session="old"), row('bind message supplies 0 parameters, but prepared statement "S_1" requires 1')])
        self.assertEqual(result["bind_failures"][0]["statement"], "")

    def test_completed_bind_is_not_failure(self):
        self.assertEqual(run([row("duration: 10 ms bind S_1: SELECT $1", "LOG")])["bind_failures"], [])

    def test_parse_then_generic_oom_is_not_proven_bind(self):
        self.assertEqual(run([row("duration: 1 ms parse S_1: SELECT $1", "LOG"), row("out of memory")])["bind_failures"], [])

    def test_parameter_context_identifies_bind_processing(self):
        failure=run([row("out of memory", context="unnamed portal parameter $1", statement="SELECT $1")])["bind_failures"][0]
        self.assertTrue(failure["oom_observed"])
        self.assertFalse(failure["restart_cause_proven"])

    def test_generic_protocol_error_is_not_bind_proof(self):
        self.assertEqual(run([row("insufficient data left in message")])["bind_failures"], [])
