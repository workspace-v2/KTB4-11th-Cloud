import importlib.util
import json
from pathlib import Path
import unittest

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


if __name__ == "__main__":
    unittest.main()
