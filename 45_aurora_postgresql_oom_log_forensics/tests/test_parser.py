import gzip
import io
import json
import unittest
import zipfile
from pathlib import Path

from aurora_oom_finder.parser import (LogRecord, iter_records, parse_csvlog, parse_text_lines, sources_from_bytes,
                                      sources_from_paths)

SAMPLE = Path(__file__).resolve().parents[1] / "samples" / "aurora_postgresql_oom_sample.log"


class TextPrefixTests(unittest.TestCase):
    def test_rds_prefix_with_detail_and_multiline_statement(self):
        lines = [
            "2024-03-12 09:10:41 UTC::@:[411]:LOG:  server process (PID 23145) was terminated by signal 9: Killed",
            "2024-03-12 09:10:41 UTC::@:[411]:DETAIL:  Failed process was running: SELECT 1",
            "\tFROM big_table",
            "2024-03-12 09:10:42 UTC:10.1.2.3(5000):app@db:[23150]:WARNING:  terminating connection because of crash of another server process",
        ]
        records = list(parse_text_lines(lines, "t.log"))
        self.assertEqual(len(records), 2)
        kill = records[0]
        self.assertEqual((kill.pid, kill.level, kill.line_no), (411, "LOG", 1))
        self.assertEqual(kill.detail, "Failed process was running: SELECT 1\n\tFROM big_table")
        self.assertEqual(kill.ts.isoformat(), "2024-03-12T09:10:41+00:00")
        self.assertEqual((records[1].user, records[1].db, records[1].host), ("app", "db", "10.1.2.3(5000)"))

    def test_community_prefix_and_cloudwatch_export_prefix(self):
        lines = [
            "2024-03-12T09:10:41.000Z 2024-03-12 09:10:41.123 UTC [99] app@db ERROR:  out of memory",
            "2024-03-12 09:10:41.123 UTC [99] app@db DETAIL:  Failed on request of size 8192 in memory context \"ExecutorState\".",
        ]
        records = list(parse_text_lines(lines, "cw.log"))
        self.assertEqual(len(records), 1)
        self.assertEqual((records[0].pid, records[0].user, records[0].level), (99, "app", "ERROR"))
        self.assertIn("ExecutorState", records[0].detail)

    def test_stderr_memory_dump_lines_become_memctx_records(self):
        lines = [
            "2024-03-12 11:41:02 UTC:h:u@d:[1]:LOG:  duration: 0.6 ms  parse <unnamed>: SELECT 1",
            "TopMemoryContext: 100 total in 1 blocks; 10 free (1 chunks); 90 used",
            "  MessageContext: 50 total in 1 blocks; 5 free (0 chunks); 45 used",
            "Grand total: 150 bytes in 2 blocks; 15 free (1 chunks); 135 used",
            "2024-03-12 11:41:09 UTC:h:u@d:[1]:ERROR:  out of memory",
        ]
        records = list(parse_text_lines(lines, "t.log"))
        self.assertEqual([r.level for r in records], ["LOG", "MEMCTX", "MEMCTX", "MEMCTX", "ERROR"])
        self.assertEqual(records[0].message, "duration: 0.6 ms  parse <unnamed>: SELECT 1")


class OtherFormatTests(unittest.TestCase):
    def test_csvlog(self):
        row = ['2024-03-12 09:10:41.001 UTC', 'app', 'orders', '515', '10.0.0.1:5000', '65f0', '7', 'SELECT', '2024-03-12 09:00:00 UTC',
               '3/12', '0', 'ERROR', '53200', 'out of memory', 'Failed on request of size 4096 in memory context "HashBatchContext".', '', '',
               '', '', 'SELECT * FROM t', '', '', 'psql', 'client backend', '', '0']
        buffer = io.StringIO()
        import csv
        csv.writer(buffer).writerow(row)
        records = list(parse_csvlog(io.StringIO(buffer.getvalue()), "x.csv"))
        self.assertEqual(len(records), 1)
        self.assertEqual((records[0].pid, records[0].level, records[0].statement, records[0].backend_type), (515, "ERROR", "SELECT * FROM t", "client backend"))
        self.assertIn("HashBatchContext", records[0].detail)

    def test_cloudwatch_json_and_log_stream_name(self):
        payload = {"events": [
            {"logStreamName": "prod-aurora-writer", "timestamp": 1710234641000,
             "message": "2024-03-12 09:10:41 UTC::@:[411]:LOG:  server process (PID 7) was terminated by signal 9: Killed\n2024-03-12 09:10:41 UTC::@:[411]:DETAIL:  Failed process was running: SELECT 2"},
            {"logStreamName": "prod-aurora-writer", "timestamp": 1710234642000, "message": "LOG:  all server processes terminated; reinitializing"},
        ]}
        sources = sources_from_bytes("events.json", json.dumps(payload).encode())
        self.assertEqual(sources[0].kind, "cloudwatch_json")
        records = list(iter_records(sources))
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0].stream, "prod-aurora-writer")
        self.assertEqual(records[0].detail, "Failed process was running: SELECT 2")
        self.assertEqual(records[1].ts.isoformat(), "2024-03-12T09:10:42+00:00")  # fallback to the event timestamp

    def test_gzip_and_zip_bundles_expand(self):
        raw = SAMPLE.read_bytes()
        gz = gzip.compress(raw)
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("logs/postgresql.log.2024-03-12-09.gz", gz)
            archive.writestr("logs/empty.log", "")
            archive.writestr("logs/postgresql.log.2024-03-12-11", raw)
        sources = sources_from_bytes("bundle.zip", buffer.getvalue())
        self.assertEqual([s.name for s in sources], ["bundle.zip!logs/postgresql.log.2024-03-12-09", "bundle.zip!logs/postgresql.log.2024-03-12-11"])
        self.assertEqual(sum(1 for _ in iter_records(sources)), 2 * sum(1 for _ in iter_records(sources_from_paths([SAMPLE]))))


if __name__ == "__main__":
    unittest.main()
