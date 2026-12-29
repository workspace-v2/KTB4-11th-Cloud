import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / ".github/scripts"))
from canary_promotion_check import evaluate, minimum_zero_failure_samples

NOW = datetime(2026, 12, 29, 8, 4, tzinfo=timezone.utc)
GROUP = "targetgroup/green/abc"


def evidence():
    return dict(target_group=GROUP, current_weight=10, stage_started_at="2026-12-29T08:00:30Z",
                latch="armed", alarm_states={"health": "OK", "errors": "OK"},
                windows=[
                    dict(start=f"2026-12-29T08:0{i}:00Z", complete=True, requests=30,
                         target_5xx=0, elb_5xx=0, healthy_targets=2)
                    for i in (1, 2)
                ])


class PromotionTests(unittest.TestCase):
    def evaluate(self, e):
        return evaluate(e, target_group=GROUP, current_weight=10, next_weight=20, now=NOW)

    def test_sample_math(self):
        self.assertEqual(minimum_zero_failure_samples(.05, .95), 59)
        self.assertEqual(minimum_zero_failure_samples(.01, .95), 299)

    def test_60_observed_requests_pass(self):
        self.assertEqual(self.evaluate(evidence()).status, "READY")

    def test_58_requests_hold(self):
        e = evidence()
        e["windows"][0]["requests"] = 28
        self.assertEqual(self.evaluate(e).status, "HOLD")

    def test_single_window_holds_even_with_60_requests(self):
        e = evidence()
        e["windows"] = [e["windows"][1]]
        e["windows"][0]["requests"] = 60
        self.assertEqual(self.evaluate(e).status, "HOLD")

    def test_missing_or_invalid_metric_is_not_zero(self):
        for key in ("requests", "target_5xx", "elb_5xx", "healthy_targets", "complete"):
            with self.subTest(key=key):
                e = evidence()
                e["windows"][0].pop(key)
                self.assertEqual(self.evaluate(e).status, "HOLD")

    def test_bool_and_negative_counts_are_invalid(self):
        for value in (True, -1, 1.5, "30"):
            e = evidence()
            e["windows"][0]["requests"] = value
            self.assertEqual(self.evaluate(e).status, "HOLD")

    def test_errors_or_no_healthy_targets_hold(self):
        for key, value in (("target_5xx", 1), ("elb_5xx", 1), ("healthy_targets", 0)):
            e = evidence()
            e["windows"][0][key] = value
            self.assertEqual(self.evaluate(e).status, "HOLD")

    def test_missing_alarm_or_latch_not_armed_hold(self):
        for field, value in (("latch", "tripped"), ("alarm_states", {"health": "OK"}),
                             ("alarm_states", {"health": "OK", "errors": "INSUFFICIENT_DATA"})):
            e = evidence()
            e[field] = value
            self.assertEqual(self.evaluate(e).status, "HOLD")

    def test_stale_or_wrong_stage_holds(self):
        for key, value in (("target_group", "other"), ("current_weight", 20),
                           ("stage_started_at", "2026-12-29T08:02:00Z"),
                           ("stage_started_at", "2026-12-29T07:00:00Z")):
            e = evidence()
            e[key] = value
            self.assertEqual(self.evaluate(e).status, "HOLD")

    def test_gaps_or_duplicate_windows_hold(self):
        for time in ("2026-12-29T08:03:00Z", "2026-12-29T08:01:00Z"):
            e = evidence()
            e["windows"][1]["start"] = time
            self.assertEqual(self.evaluate(e).status, "HOLD")

    def test_old_window_holds(self):
        e = evidence()
        e["stage_started_at"] = "2026-12-29T07:50:00Z"
        e["windows"][0]["start"] = "2026-12-29T07:55:00Z"
        e["windows"][1]["start"] = "2026-12-29T07:56:00Z"
        self.assertEqual(self.evaluate(e).status, "HOLD")

    def test_zero_weight_is_bootstrap_not_promotion(self):
        e = evidence()
        e["current_weight"] = 0
        self.assertEqual(evaluate(e, target_group=GROUP, current_weight=0,
                                  next_weight=10, now=NOW).status, "HOLD")


if __name__ == "__main__":
    unittest.main()
