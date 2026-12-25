import io
import json
import unittest
from aurora_oom_finder.analyzer import analyze
from aurora_oom_finder.parser import LogSource, parse_text_lines
from aurora_oom_finder.correlation import correlate
from aurora_oom_finder.report import render_html,render_text

def sources(text, name="sample.log"):
    return [LogSource(name,lambda:io.StringIO(text),"text")]
def record(t,pid,level,body):
    return f"2026-01-01 14:00:{t} UTC:demo:demo@demo:[{pid}]:{level}: {body}"
def base():
    return analyze(sources("\n".join([record("10",123,"ERROR","53200: out of memory"),
        record("10",123,"STATEMENT","SELECT 1"),record("12",100,"LOG","all server processes terminated; reinitializing")])))
def em(reader="demo-reader",resource="db-123",at="2026-01-01T14:00:00Z",stream="db-123"):
    return {"logStreamName":stream,"message":json.dumps({"instanceID":reader,"instanceResourceID":resource,"timestamp":at,
        "memory":{"free":512},"processList":[{"id":123,"rss":1048576},{"id":456,"rss":2097152},{"id":789,"tgid":123,"rss":9999999}]})}
def evidence(events=None,**kwargs):
    return correlate(base(),reader="demo-reader",resource_id="db-123",em={"events":events or [em()]},**kwargs)
def snapshot(time="2026-01-01T13:59:50Z",reader=True):
    identity={"server_address":"demo","server_port":5432,"postmaster_start":"2025-12-31T00:00:00Z","database_oid":11,"database":"demo","version_num":170009,"reader":reader}
    return {"mode":"LIVE","instance":"demo-reader","metadata":{**identity,"time":time},
        "sections":{"aurora_statements":{**identity,"status":"OK","time":time,"rows":[{"queryid":655,"dbid":11,"userid":8,"max_exec_peakmem":1048576,"calls":22}]}}}

class TestReaderCorrelation(unittest.TestCase):
    def test_sqlstate_even_without_english_signature(self):
        r=analyze(sources(record("10",123,"ERROR","53200: memory request rejected")))
        self.assertEqual(r["incidents"][0]["kind"],"backend_oom")
        self.assertEqual(r["incidents"][0]["primaries"][0]["sqlstate"],"53200")
    def test_sql_literal_not_oom(self):
        self.assertFalse(analyze(sources(record("10",123,"LOG","statement: SELECT 'out of memory'")))["incidents"])
    def test_distant_attachment_is_not_direct(self):
        r=analyze(sources("\n".join([record("01",123,"ERROR","out of memory"),record("10",123,"STATEMENT","SELECT unrelated")])))
        self.assertEqual(r["incidents"][0]["victim"]["statement_status"],"not_captured")
    def test_postmaster_identity_not_victim(self):
        src=[LogSource("sample.json",lambda:io.StringIO(json.dumps([{"timestamp":"2026-01-01 14:00:10 UTC","pid":100,
             "session_id":"postmaster","query_id":999,"error_severity":"LOG","message":"server process (PID 123) was terminated by signal 9: Killed",
             "detail":"Failed process was running: SELECT 1"}])),"cloudwatch_json")]
        r=analyze(src);q=r["incidents"][0]["query_attribution"]["queries"][0]
        self.assertEqual(q["pid"],123);self.assertEqual(q["session_id"],"");self.assertEqual(q["query_id"],"")
    def test_stale_dump_prevented(self):
        context="level: 0; TopMemoryContext: 100 total in 1 blocks; 0 free (0 chunks); 100 used"
        rows=[record("01",123,"LOG",context), record("30",123,"ERROR","out of memory")]
        r=analyze(sources("\n".join(rows)))
        self.assertIsNone(r["incidents"][0]["memory"])
    def test_orphan_dump_no_fabricated_pid(self):
        rows=["TopMemoryContext: 100 total in 1 blocks; 0 free (0 chunks); 100 used",record("10",123,"ERROR","out of memory")]
        r=analyze(sources("\n".join(rows)));m=r["incidents"][0]["memory"]
        self.assertEqual(m["attribution"],"proximity_only");self.assertIsNone(m["dump_pid"])
    def test_wrong_reader_and_later_samples_excluded(self):
        r=evidence([em(),em(reader="writer"),em(resource="wrong"),em(at="2026-01-01T14:00:20Z")])
        c=r["incidents"][0]["correlation"]
        self.assertEqual(c["preincident_samples"],1);self.assertEqual(r["correlation"]["em_samples_rejected"],2)
        self.assertEqual(c["resident_memory_candidates"][0]["pid"],123)
        self.assertEqual(len(c["resident_memory_candidates"]),2);self.assertEqual(c["root_cause"],"not_established")
    def test_support_window_not_cause(self):
        r=evidence(support_start="2026-01-01T13:59:00Z",support_end="2026-01-01T14:01:00Z")
        self.assertTrue(r["incidents"][0]["correlation"]["support_window_match"])
        self.assertEqual(r["incidents"][0]["correlation"]["root_cause"],"not_established")
        r=evidence(support_start="2026-01-01T13:00:00Z",support_end="2026-01-01T13:30:00Z")
        self.assertFalse(r["incidents"][0]["correlation"]["support_window_match"])
    def test_wrong_stream_disables_join(self):
        r=base();r["incidents"][0]["stream"]="reader-stream";r["input"]["log_streams"]=["reader-stream"]
        correlate(r,reader="demo-reader",log_stream="wrong",resource_id="db-123",em={"events":[em()]})
        self.assertEqual(r["incidents"][0]["correlation"]["preincident_samples"],0)
    def test_postincident_and_writer_native_snapshot_rejected(self):
        for peaks in [snapshot("2026-01-01T14:00:20Z"),snapshot(reader=False)]:
            r=evidence(peaks=peaks)
            self.assertFalse(r["incidents"][0]["correlation"]["native_peak_candidates"])
    def test_preincident_native_snapshot_retained_historical_only(self):
        r=evidence(peaks=snapshot());c=r["incidents"][0]["correlation"]
        self.assertEqual(c["native_peak_candidates"][0]["max_exec_peak_bytes"],1048576)
        self.assertFalse(c["native_peak_candidates"][0]["query_id_overlap"])
        self.assertIn("high-water",c["native_note"]);self.assertIn("Reader incident evidence",render_html(r))
        self.assertIn("root cause not established",render_text(r))
    def test_pagination_and_invalid_window_rejected(self):
        with self.assertRaises(ValueError):
            correlate(base(),reader="demo-reader",resource_id="db-123",em={"events":[],"nextToken":"more"})
        with self.assertRaises(ValueError):
            evidence(support_start="2026-01-01T13:59:00")
    def test_recovery_only_not_healthy(self):
        r=analyze(sources(record("10",100,"LOG","database system is ready to accept read-only connections")))
        self.assertEqual(r["summary"]["worst_severity"],"review");self.assertEqual(len(r["unassociated_recovery_markers"]),1)
        self.assertIn("Unassociated recovery markers",render_html(r))
    def test_unknown_timezone_not_assumed_utc(self):
        r=list(parse_text_lines(["2026-01-01 14:00:10 EST [123] ERROR: out of memory"],"test"))
        self.assertIsNone(r[0].ts)

if __name__=="__main__":
    unittest.main()
