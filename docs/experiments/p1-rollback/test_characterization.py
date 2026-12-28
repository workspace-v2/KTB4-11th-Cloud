"""Read-only characterization of upstream reconcile() using stateful fakes.

Tests 01–06 record observed behavior; test 07 is a regression test after the live experiment.
No AWS API, credentials, Terraform executable or remote state is used.
"""
import importlib.util
import io
from contextlib import redirect_stdout
from pathlib import Path
import unittest
from unittest.mock import Mock

source = Path(__file__).resolve().parents[3] / "ecs/lambda/backend_rollback.py"
spec = importlib.util.spec_from_file_location("upstream_rollback", source)
rollback = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rollback)


class Lab:
    def __init__(self):
        self.latch = "armed"
        self.green = 20
        self.alarm = "ALARM"
        self.config = dict(account="123", region="ap-northeast-2", parameter="/lab/latch",
                           rule_arn="rule", v1="blue", v2="green",
                           alarms=["errors", "unhealthy"], schedule_arn="schedule")
        self.event = dict(source="aws.events", account="123", region="ap-northeast-2",
                          resources=["schedule"], id="test")
        self.event["detail-type"] = "Scheduled Event"
        self.elb, self.ssm, self.cw = Mock(), Mock(), Mock()
        self.ssm.get_parameter.side_effect = lambda **_: {"Parameter": {"Value": self.latch}}
        self.ssm.put_parameter.side_effect = lambda **p: setattr(self, "latch", p["Value"])
        self.cw.describe_alarms.side_effect = lambda **_: {"MetricAlarms": [
            {"AlarmName": "errors", "StateValue": self.alarm},
            {"AlarmName": "unhealthy", "StateValue": "OK"}]}
        self.elb.describe_rules.side_effect = self.rule
        self.elb.modify_rule.side_effect = self.modify
        self.elb.describe_target_health.return_value = {"TargetHealthDescriptions": [
            {"TargetHealth": {"State": "healthy"}}]}

    def rule(self, **_):
        return {"Rules": [{"Actions": [{"Type": "forward", "ForwardConfig": {"TargetGroups": [
            {"TargetGroupArn": "blue", "Weight": 100 - self.green},
            {"TargetGroupArn": "green", "Weight": self.green}]}}]}]}

    def modify(self, **p):
        groups = p["Actions"][0]["ForwardConfig"]["TargetGroups"]
        self.green = next(g["Weight"] for g in groups if g["TargetGroupArn"] == "green")

    def run(self):
        with redirect_stdout(io.StringIO()):
            return rollback.reconcile(self.event, self.config, self.elb, self.ssm, self.cw)

    def model_plan(self, desired_green):
        # Mirrors backend_effective_green_weight; not an actual Terraform plan.
        return 0 if self.latch == "tripped" else desired_green


class Characterization(unittest.TestCase):
    def test_01_fresh_plan_after_rollback_respects_latch(self):
        lab = Lab()
        self.assertEqual(lab.run()["status"], "rolled_back")
        self.assertEqual((lab.latch, lab.green), ("tripped", 0))
        self.assertEqual(lab.model_plan(50), 0)

    def test_02_saved_plan_can_reopen_green_until_next_reconcile(self):
        lab = Lab()
        saved = lab.model_plan(50)
        lab.run()
        lab.alarm = "OK"
        lab.green = saved  # Model external application of previously calculated weights.
        self.assertEqual((lab.latch, lab.green), ("tripped", 50))
        self.assertEqual(lab.run()["status"], "rolled_back")
        self.assertEqual((lab.latch, lab.green), ("tripped", 0))

    def test_03_operator_disarm_after_read_can_be_overwritten(self):
        lab = Lab()
        original = lab.rule

        def disarm_during_read(**kwargs):
            lab.latch = "disarmed"  # Simulate independent operator write after controller read.
            lab.elb.describe_rules.side_effect = original
            return original(**kwargs)

        lab.elb.describe_rules.side_effect = disarm_during_read
        self.assertEqual(lab.run()["status"], "rolled_back")
        self.assertEqual((lab.latch, lab.green), ("tripped", 0))

    def test_04_existing_blue_only_with_alarm_does_not_trip(self):
        lab = Lab()
        lab.green = 0
        self.assertEqual(lab.run()["status"], "already_v1")
        self.assertEqual(lab.latch, "armed")
        self.assertEqual(lab.model_plan(10), 10)
        lab.ssm.put_parameter.assert_not_called()

    def test_05_missing_alarms_while_tripped_blocks_reconciliation(self):
        lab = Lab()
        lab.latch = "tripped"
        lab.cw.describe_alarms.side_effect = None
        lab.cw.describe_alarms.return_value = {"MetricAlarms": []}
        with self.assertRaisesRegex(RuntimeError, "alarms missing"):
            lab.run()
        self.assertEqual(lab.green, 20)
        lab.elb.modify_rule.assert_not_called()

    def test_06_minimum_request_and_error_threshold_model(self):
        # Models the numeric expression only; no CloudWatch evaluation/timing.
        def percent(requests, errors):
            return 100 * errors / requests if requests >= 5 and errors >= 3 else 0

        rows = [(2, 2, False), (5, 2, False), (5, 3, True), (60, 3, False),
                (59, 3, True), (600, 31, True)]
        for req, err, expected in rows:
            with self.subTest(requests=req, errors=err):
                self.assertEqual(percent(req, err) > 5, expected)

    def test_07_empty_green_with_insufficient_alarm_data_rolls_back(self):
        lab = Lab()
        lab.cw.describe_alarms.side_effect = None
        lab.cw.describe_alarms.return_value = {"MetricAlarms": [
            {"AlarmName": "errors", "StateValue": "INSUFFICIENT_DATA"},
            {"AlarmName": "unhealthy", "StateValue": "INSUFFICIENT_DATA"}]}
        # Blue healthy, Green empty; verify the direct check detects missing metrics.
        def health(TargetGroupArn):
            return {"TargetHealthDescriptions": [] if TargetGroupArn == "green" else [
                {"TargetHealth": {"State": "healthy"}}]}
        lab.elb.describe_target_health.side_effect = health
        self.assertEqual(lab.run()["status"], "rolled_back")
        self.assertEqual((lab.latch, lab.green), ("tripped", 0))
        self.assertEqual([c.kwargs["TargetGroupArn"] for c in lab.elb.describe_target_health.call_args_list], ["green", "blue"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
