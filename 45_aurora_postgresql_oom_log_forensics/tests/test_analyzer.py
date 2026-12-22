import json
import threading
import unittest
import urllib.request
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path

from aurora_oom_finder.analyzer import analyze
from aurora_oom_finder.parser import sources_from_bytes, sources_from_paths
from aurora_oom_finder.report import render_html, render_json, render_text
from aurora_oom_finder.server import Handler

SAMPLE = Path(__file__).resolve().parents[1] / "samples" / "aurora_postgresql_oom_sample.log"


def analyze_text(text: str, **kwargs) -> dict:
    return analyze(sources_from_bytes("inline.log", text.encode()), **kwargs)


class SampleLogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = analyze(sources_from_paths([SAMPLE]), instance="prod-aurora-writer")

    def test_two_incidents_of_different_kinds(self):
        self.assertEqual(self.result["summary"]["incident_count"], 2)
        self.assertEqual([i["kind"] for i in self.result["incidents"]], ["process_sigkill", "backend_oom"])
        self.assertEqual(self.result["summary"]["worst_severity"], "critical")

    def test_parse_completion_does_not_prove_death_in_bind(self):
        incident = self.result["incidents"][0]
        victim = incident["victim"]
        self.assertEqual((victim["pid"], victim["user"], victim["database"], victim["process_type"]), (23145, "app_user", "orders", "client backend"))
        self.assertEqual(victim["phase_at_death"]["phase"], "bind or later (unconfirmed)")
        self.assertEqual(victim["phase_at_death"]["confidence"], "low")
        self.assertEqual(victim["phase_at_death"]["seconds_from_last_activity"], 43.0)
        self.assertTrue(victim["statement"].startswith("SELECT o.order_id, o.status, l.sku"))
        self.assertFalse(any("never reached execution" in c["label"] for c in incident["causes"]))
        self.assertFalse(any(r["title"].startswith("Treat this as a planning problem") for r in incident["recommendations"]))
        self.assertTrue(any(r["title"].startswith("Capture protocol phases") for r in incident["recommendations"]))

    def test_blast_radius_and_recovery_timeline(self):
        blast = self.result["incidents"][0]["blast_radius"]
        self.assertEqual(blast["collateral_terminations"], 3)
        self.assertTrue(blast["postmaster_reinitialized"])
        self.assertEqual(blast["connection_attempts_rejected_in_recovery"], 2)
        self.assertEqual(blast["crash_recovery_seconds"], 25.0)
        self.assertEqual(blast["seconds_until_ready"], 31.0)

    def test_pressure_window_counts(self):
        pressure = self.result["incidents"][0]["pressure"]
        self.assertEqual(pressure["temp_files"], 1)
        self.assertEqual(pressure["temp_bytes"], 734003200)
        self.assertEqual(pressure["top_temp_files"][0]["pid"], 23161)
        self.assertEqual(pressure["slowest_steps"][0]["ms"], 48211.552)
        self.assertEqual(pressure["slowest_bind_steps"][0]["pid"], 23145)
        self.assertIsNone(pressure["full_phase_logging"])
        self.assertEqual(pressure["autovacuum_runs"], 1)

    def test_backend_oom_gets_stderr_dump_and_planner_classification(self):
        incident = self.result["incidents"][1]
        self.assertEqual(incident["victim"]["request_size_bytes"], 16777216)
        self.assertEqual(incident["victim"]["allocation_context"], "MessageContext")
        memory = incident["memory"]
        self.assertEqual(memory["grand_total_bytes"], 4031964856)
        self.assertEqual(memory["hidden_children"], 87)
        self.assertEqual(memory["top_contexts"][0]["name"], "MessageContext")
        self.assertEqual(memory["dominant_category"], "protocol")
        self.assertEqual(memory["index_info_contexts"], 3)
        self.assertEqual(incident["victim"]["phase_at_death"]["phase"], "bind or later (unconfirmed)")

    def test_renderers_cover_both_incidents(self):
        text = render_text(self.result)
        self.assertIn("Phase at death : bind", text)
        self.assertIn("redo=25.0s", text)
        html = render_html(self.result)
        self.assertIn("Incident #2", html)
        self.assertIn("MessageContext", html)
        self.assertEqual(json.loads(render_json(self.result))["summary"]["incident_count"], 2)


class InferenceTests(unittest.TestCase):
    PREFIX = "2024-05-01 10:{m:02d}:{s:02d} UTC:10.0.0.1(1):app@db:[500]:"

    def test_execute_phase_when_bind_completed(self):
        log = "\n".join([
            self.PREFIX.format(m=0, s=0) + "LOG:  duration: 0.2 ms  parse <unnamed>: SELECT big()",
            self.PREFIX.format(m=0, s=1) + "LOG:  duration: 5.0 ms  bind <unnamed>: SELECT big()",
            "2024-05-01 10:03:00 UTC::@:[1]:LOG:  server process (PID 500) was terminated by signal 9: Killed",
            "2024-05-01 10:03:00 UTC::@:[1]:DETAIL:  Failed process was running: SELECT big()",
        ])
        victim = analyze_text(log)["incidents"][0]["victim"]
        self.assertEqual(victim["phase_at_death"]["phase"], "execute or idle (unconfirmed)")
        self.assertEqual(victim["phase_at_death"]["confidence"], "low")

    def test_log_statement_execute_line_means_execution_started(self):
        log = "\n".join([
            self.PREFIX.format(m=0, s=0) + "LOG:  execute <unnamed>: SELECT big()",
            "2024-05-01 10:00:30 UTC::@:[1]:LOG:  server process (PID 500) was terminated by signal 9: Killed",
            "2024-05-01 10:00:30 UTC::@:[1]:DETAIL:  Failed process was running: SELECT big()",
        ])
        self.assertEqual(analyze_text(log)["incidents"][0]["victim"]["phase_at_death"]["phase"], "execute")

    def test_unknown_phase_without_phase_logging(self):
        log = "\n".join([
            "2024-05-01 10:00:30 UTC::@:[1]:LOG:  checkpointer process (PID 77) was terminated by signal 9: Killed",
            "2024-05-01 10:00:31 UTC::@:[1]:LOG:  all server processes terminated; reinitializing",
        ])
        result = analyze_text(log)
        incident = result["incidents"][0]
        self.assertEqual(incident["victim"]["process_type"], "checkpointer")
        self.assertEqual(incident["victim"]["phase_at_death"]["phase"], "unknown")
        self.assertIn("Background process received SIGKILL", incident["causes"][0]["label"])
        self.assertTrue(any("parse/bind/execute" in note for note in result["notes"]))

    def test_parallel_worker_kill_points_at_leader(self):
        log = "\n".join([
            self.PREFIX.format(m=0, s=0) + "LOG:  duration: 0.2 ms  parse <unnamed>: SELECT count(*) FROM huge",
            self.PREFIX.format(m=0, s=1) + "LOG:  duration: 3.0 ms  bind <unnamed>: SELECT count(*) FROM huge",
            "2024-05-01 10:01:00 UTC::@:[1]:LOG:  worker process: parallel worker for PID 500 (PID 612) was terminated by signal 9: Killed",
        ])
        victim = analyze_text(log)["incidents"][0]["victim"]
        self.assertEqual((victim["pid"], victim["leader_pid"]), (612, 500))
        self.assertEqual(victim["phase_at_death"]["phase"], "execute or idle (unconfirmed)")

    def test_incident_grouping_respects_gap(self):
        log = "\n".join([
            "2024-05-01 10:00:00 UTC:h:u@d:[10]:ERROR:  out of memory",
            "2024-05-01 10:00:00 UTC:h:u@d:[10]:DETAIL:  Failed on request of size 1024.",
            "2024-05-01 10:00:30 UTC:h:u@d:[11]:ERROR:  out of memory",
            "2024-05-01 10:30:00 UTC:h:u@d:[12]:ERROR:  out of memory",
        ])
        result = analyze_text(log, gap_seconds=120)
        self.assertEqual(result["summary"]["incident_count"], 2)
        self.assertEqual(result["incidents"][0]["primary_count"], 2)
        self.assertEqual(result["incidents"][0]["victim"]["request_size_bytes"], 1024)

    def test_other_memory_kinds(self):
        log = "\n".join([
            "2024-05-01 10:00:00 UTC:h:u@d:[10]:ERROR:  out of shared memory",
            "2024-05-01 10:00:00 UTC:h:u@d:[10]:HINT:  You might need to increase max_locks_per_transaction.",
            "2024-05-01 11:00:00 UTC:h:u@d:[11]:ERROR:  could not resize shared memory segment \"/PostgreSQL.123\" to 8388608 bytes: No space left on device",
            "2024-05-01 12:00:00 UTC::@:[1]:LOG:  could not fork new process for connection: Cannot allocate memory",
        ])
        kinds = [i["kind"] for i in analyze_text(log)["incidents"]]
        self.assertEqual(kinds, ["shared_memory_exhausted", "dynamic_shared_memory", "fork_failure"])

    def test_clean_log_has_no_incidents(self):
        log = "\n".join([
            "2024-05-01 10:00:00 UTC::@:[1]:LOG:  database system is ready to accept connections",
            "2024-05-01 10:00:05 UTC:h:u@d:[10]:LOG:  duration: 1.0 ms  statement: SELECT 1",
        ])
        result = analyze_text(log)
        self.assertEqual(result["summary"]["incident_count"], 0)
        self.assertIn("No out-of-memory signatures", render_text(result))


class UploadServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def _multipart(self, fields: dict, files: list[tuple[str, bytes]]) -> tuple[bytes, str]:
        boundary = uuid.uuid4().hex
        body = bytearray()
        for name, value in fields.items():
            body += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode()
        for filename, data in files:
            body += f"--{boundary}\r\nContent-Disposition: form-data; name=\"logs\"; filename=\"{filename}\"\r\nContent-Type: application/octet-stream\r\n\r\n".encode()
            body += data + b"\r\n"
        body += f"--{boundary}--\r\n".encode()
        return bytes(body), f"multipart/form-data; boundary={boundary}"

    def test_form_and_json_upload(self):
        with urllib.request.urlopen(self.base + "/") as response:
            self.assertIn(b"enctype='multipart/form-data'", response.read())
        body, content_type = self._multipart({"format": "json", "instance": "cluster-a", "lookback": "15"}, [("postgresql.log", SAMPLE.read_bytes())])
        request = urllib.request.Request(self.base + "/analyze", data=body, headers={"Content-Type": content_type}, method="POST")
        with urllib.request.urlopen(request) as response:
            payload = json.loads(response.read())
        self.assertEqual(payload["summary"]["incident_count"], 2)
        self.assertEqual(payload["input"]["instance"], "cluster-a")
        self.assertEqual(payload["incidents"][0]["pressure"]["lookback_minutes"], 15)

    def test_html_default_and_bad_upload(self):
        body, content_type = self._multipart({}, [("postgresql.log", SAMPLE.read_bytes())])
        request = urllib.request.Request(self.base + "/analyze", data=body, headers={"Content-Type": content_type}, method="POST")
        with urllib.request.urlopen(request) as response:
            self.assertEqual(response.headers["Content-Type"], "text/html; charset=utf-8")
            self.assertIn(b"Incident #1", response.read())
        request = urllib.request.Request(self.base + "/analyze", data=b"plain", headers={"Content-Type": "text/plain"}, method="POST")
        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(request)
        self.assertEqual(raised.exception.code, 400)
        raised.exception.close()


if __name__ == "__main__":
    unittest.main()
