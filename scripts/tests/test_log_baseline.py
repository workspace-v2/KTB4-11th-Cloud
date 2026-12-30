import importlib.util
import json
from pathlib import Path
import unittest
import tempfile
import zlib

PATH = Path(__file__).resolve().parents[1] / "log_baseline/run.py"
SPEC = importlib.util.spec_from_file_location("log_baseline", PATH)
BASELINE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BASELINE)


class LogAccountingTests(unittest.TestCase):
    def setUp(self):
        self.inputs = [{"event_id": "a", "line": "event_id=a body=x"},
                       {"event_id": "b", "line": json.dumps({"event_id": "b"})}]

    def test_mixed_formats_and_duplicates_remain_visible(self):
        rows = [{"line": x["line"]} for x in self.inputs]
        result = BASELINE.compare(self.inputs, [], rows + rows[:1])
        self.assertTrue(result["pass"])
        self.assertEqual(result["received_unique"], 2)
        self.assertEqual(result["duplicate_rows"], 1)

    def test_missing_and_excluded_leak_fail(self):
        result = BASELINE.compare(self.inputs, [{"event_id": "excluded"}],
                                  [{"line": "event_id=a body=x"}, {"line": "event_id=excluded"}])
        self.assertFalse(result["pass"])
        self.assertEqual(result["missing_ids"], ["b"])
        self.assertEqual(result["excluded_leaks"], ["excluded"])

    def test_changed_body_and_malformed_record_fail(self):
        result = BASELINE.compare(self.inputs, [], [{"line": "event_id=a body=changed"},
                                                  {"line": "not an event"}])
        self.assertFalse(result["pass"])
        self.assertEqual(result["changed_ids"], ["a"])
        self.assertEqual(result["malformed_count"], 1)

    def test_empty_or_duplicate_input_cannot_certify_success(self):
        for inputs in ([], self.inputs + self.inputs[:1]):
            with self.assertRaises(ValueError):
                BASELINE.compare(inputs, [], [])

    def test_extraction_preserves_original_log_components(self):
        for source in ("ecs", "ai"):
            text = BASELINE.app_config(source)
            self.assertIn('loki.source.docker "apps"', text)
            self.assertIn('max_backoff_retries = 0', text)
            self.assertIn('max_segment_age = "1h"', text)
            self.assertNotIn('prometheus.exporter.unix', text)
        self.assertNotIn('loki.source.journal', BASELINE.app_config("ai"))

    def test_wal_proof_requires_valid_marker_and_records_only_literal_presence(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            marker = b"01" + (0).to_bytes(8, "big")
            marker += zlib.crc32(marker).to_bytes(4, "big")
            (root / "segment_marker").write_bytes(marker)
            (root / "00000000").write_bytes(b"event_id=fixture-0000 body=x")
            expected = [{"event_id": "fixture-0000"}, {"event_id": "fixture-0001"}]
            result = BASELINE.wal_evidence(root, expected)
            self.assertTrue(result["markers"][0]["valid"])
            self.assertEqual(result["markers"][0]["segment"], 0)
            self.assertEqual(result["segments"][0]["literal_ids_present"], ["fixture-0000"])
            for raw in [b"", marker[:-1], b"XX" + marker[2:], marker[:-1] + bytes([marker[-1] ^ 1])]:
                (root / "segment_marker").write_bytes(raw)
                self.assertFalse(BASELINE.wal_evidence(root, self.inputs)["markers"][0]["valid"])

    def test_identity_rejects_changed_service_or_timestamp_even_with_complete_ids(self):
        expected = [{"event_id": "a", "source": "backend"}]
        row = {"line": "event_id=a body=x", "timestamp": "123", "labels": {
            "cluster": "lab", "service_name": "backend", "environment": "lab",
            "host": "collector", "task_id": "lab-backend"}}
        self.assertEqual(BASELINE.identity_errors(expected, [row], "lab", [row]), [])
        changed = {**row, "timestamp": "124", "labels": {**row["labels"], "service_name": "unknown_service"}}
        errors = BASELINE.identity_errors(expected, [changed], "lab", [row])
        self.assertEqual({x["kind"] for x in errors}, {"stream_labels", "event_timestamp"})


if __name__ == "__main__":
    unittest.main()
