"""Real local HTTP responses and controller; metric math/alarm periods are a local model."""
import unittest
from unittest.mock import Mock

from verify_migration_http import ROOT, State, get, origin, rollback, serve


BASE = "IF(requests>=5,IF(FILL(errors,0)>=3,100*FILL(errors,0)/requests,0),0)"
CANDIDATE = "IF(requests>=5,IF(FILL(errors,0)>=3,100*FILL(errors,0)/requests,0),IF(requests>=3,IF(FILL(errors,0)==requests,100,0),0))"


def modeled_rate(requests, errors, opt_in):
    errors = errors or 0
    if requests >= 5:
        return 100 * errors / requests if errors >= 3 else 0
    return 100 if opt_in and requests >= 3 and errors == requests else 0


class LowTrafficTests(unittest.TestCase):
    def test_policy_matches_terraform(self):
        text = (ROOT / "ecs/backend_rollback.tf").read_text()
        self.assertIn(f'expression  = var.backend_rollback_low_volume_full_failure_enabled ? "{CANDIDATE}" : "{BASE}"', text)
        flag = text.split('variable "backend_rollback_low_volume_full_failure_enabled" {')[1].split("}")[0]
        self.assertIn("default     = false", flag)
        alarm = text.split('resource "aws_cloudwatch_metric_alarm" "backend_rollback_errors" {')[1]
        for config in ('threshold           = 5', 'evaluation_periods  = 2',
                       'datapoints_to_alarm = 2', 'treat_missing_data  = "notBreaching"'):
            self.assertIn(config, alarm)

    def test_policy_boundaries(self):
        for requests, errors, expected in [
            (0, None, 0), (1, 1, 0), (2, 2, 0), (3, 2, 0),
            (3, 3, 100), (4, 3, 0), (4, 4, 100), (5, 3, 60),
            (5, 2, 0), (60, 3, 5), (61, 3, 300/61)
        ]:
            with self.subTest(requests=requests, errors=errors):
                self.assertAlmostEqual(modeled_rate(requests, errors, True), expected)
                if requests >= 5 or requests < 3:
                    self.assertEqual(modeled_rate(requests, errors, False), expected)
        self.assertFalse(all(modeled_rate(n, e, True) > 5 for n, e in [(3, 3), (3, 0)]))

    def test_low_volume_blind_spot_and_opt_in_rollback(self):
        state = State()
        state.green_fail = True
        # Direct Green requests represent three requests that reached Green at 10% weight.
        # Health probe not included in the business RequestCount model.
        with serve(origin(state, "green")) as port:
            windows = []
            for _ in range(2):
                self.assertEqual(get(port, "/api/health"), (200, "green"))
                statuses = [get(port, "/api/business")[0] for _ in range(3)]
                self.assertEqual(statuses, [503, 503, 503])
                windows.append((len(statuses), sum(code >= 500 for code in statuses)))
        for enabled in (False, True):
            with self.subTest(opt_in=enabled):
                rates = [modeled_rate(n, e, enabled) for n, e in windows]
                alarm = all(rate > 5 for rate in rates)
                weights = {"blue": 90, "green": 10}
                elb, ssm, cw = Mock(), Mock(), Mock()
                config = dict(account="123", region="ap-northeast-2", parameter="/latch",
                              rule_arn="rule", v1="blue", v2="green",
                              alarms=["errors", "unhealthy"], schedule_arn="schedule")
                elb.describe_rules.side_effect = lambda **_: {"Rules": [{"Actions": [
                    {"Type": "forward", "ForwardConfig": {"TargetGroups": [
                        {"TargetGroupArn": key, "Weight": value} for key, value in weights.items()
                    ]}}]}]}
                def modify(**kwargs):
                    weights.update({g["TargetGroupArn"]: g["Weight"]
                                    for g in kwargs["Actions"][0]["ForwardConfig"]["TargetGroups"]})
                elb.modify_rule.side_effect = modify
                elb.describe_target_health.return_value = {"TargetHealthDescriptions": [
                    {"TargetHealth": {"State": "healthy"}}]}
                ssm.get_parameter.return_value = {"Parameter": {"Value": "armed"}}
                cw.describe_alarms.return_value = {"MetricAlarms": [
                    {"AlarmName": "errors", "StateValue": "ALARM" if alarm else "OK"},
                    {"AlarmName": "unhealthy", "StateValue": "OK"}]}
                event = {"source": "aws.events", "detail-type": "Scheduled Event",
                         "account": "123", "region": "ap-northeast-2", "resources": ["schedule"]}
                result = rollback.reconcile(event, config, elb, ssm, cw)
                self.assertEqual(result["status"], "rolled_back" if enabled else "healthy")
                self.assertEqual(weights, {"blue": 100, "green": 0} if enabled else {"blue": 90, "green": 10})
                if enabled:
                    ssm.put_parameter.assert_called_once_with(Name="/latch", Value="tripped", Type="String", Overwrite=True)
                else:
                    ssm.put_parameter.assert_not_called()
                    elb.modify_rule.assert_not_called()
                print(f"CANARY_LOW_VOLUME: opt_in={enabled} windows={windows} rates={rates} alarm={alarm} result={result['status']} weights={weights}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
