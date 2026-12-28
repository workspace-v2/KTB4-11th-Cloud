"""No AWS calls: exercise plan snapshot checks and the actual CI Apply entrypoint."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[2] / ".github/scripts"
sys.path.insert(0, str(SCRIPTS))
try:
    import terraform_apply as apply
    import terraform_rollback_guard as guard
finally:
    sys.path.pop(0)

ARN = f"arn:aws:ssm:{guard.REGION}:123456789012:parameter{guard.LATCH_NAME}"


def latch(value="armed", version=7):
    return {"name": guard.LATCH_NAME, "type": "String", "value": value,
            "version": version, "arn": ARN}


def plan(before=None, after=None, actions=("no-op",)):
    return {"resource_changes": [{
        "address": guard.LATCH_ADDRESS, "mode": "managed", "type": "aws_ssm_parameter",
        "change": {"actions": list(actions), "before": before, "after": after},
    }]}


class GuardTest(unittest.TestCase):
    def setUp(self):
        self.saved = plan(latch(), latch())
        self.armed = guard.Snapshot("armed", 7, ARN)
        self.tripped = guard.Snapshot("tripped", 8, ARN)

    def test_unchanged_allows_apply(self):
        with patch.object(guard, "read_live_latch", return_value=self.armed) as read:
            g = guard.guard_for_plan("ecs", self.saved)
            g.check_before()
            g.check_after()
            self.assertEqual(read.call_count, 2)

    def test_rollback_after_plan_blocks_before_apply(self):
        with patch.object(guard, "read_live_latch", return_value=self.tripped):
            with self.assertRaisesRegex(guard.RollbackGuardError, "discard saved plan"):
                guard.guard_for_plan("ecs", self.saved).check_before()

    def test_aba_same_value_different_version_blocks(self):
        with patch.object(guard, "read_live_latch", return_value=guard.Snapshot("armed", 9, ARN)):
            with self.assertRaisesRegex(guard.RollbackGuardError, "discard saved plan"):
                guard.guard_for_plan("ecs", self.saved).check_before()

    def test_rollback_during_apply_fails_postcheck(self):
        g = guard.guard_for_plan("ecs", self.saved)
        with patch.object(guard, "read_live_latch", side_effect=[self.armed, self.tripped]):
            g.check_before()
            with self.assertRaisesRegex(guard.RollbackGuardError, "Apply ran while"):
                g.check_after()

    def test_missing_existing_parameter_blocks(self):
        with patch.object(guard, "read_live_latch", return_value=None):
            with self.assertRaises(guard.RollbackGuardError):
                guard.guard_for_plan("ecs", self.saved).check_before()

    def test_wrong_account_blocks(self):
        other = guard.Snapshot("armed", 7, ARN.replace("123456789012", "999999999999"))
        with patch.object(guard, "read_live_latch", return_value=other):
            with self.assertRaises(guard.RollbackGuardError):
                guard.guard_for_plan("ecs", self.saved).check_before()

    def test_fresh_tripped_plan_allowed_when_latch_unchanged(self):
        with patch.object(guard, "read_live_latch", return_value=self.tripped):
            g = guard.guard_for_plan("ecs", plan(latch("tripped", 8), latch("tripped", 8)))
            g.check_before()
            g.check_after()

    def test_other_roots_and_disabled_controller_skip(self):
        self.assertIsNone(guard.guard_for_plan("monitoring", self.saved))
        self.assertIsNone(guard.guard_for_plan("ecs", {"resource_changes": []}))

    def test_missing_change_entry_if_latch_in_planned_values_fails(self):
        p = {"resource_changes": [], "planned_values": {"root_module": {
            "resources": [{"address": guard.LATCH_ADDRESS}]}}}
        with self.assertRaises(guard.RollbackGuardError):
            guard.guard_for_plan("ecs", p)

    def test_unknown_version_or_bad_value_fails_closed(self):
        for before in [latch(version=None), latch("invalid"), latch(version=True)]:
            with self.subTest(before=before), self.assertRaises(guard.RollbackGuardError):
                guard.guard_for_plan("ecs", plan(before, before))

    def test_create_requires_missing_then_fresh_disarmed(self):
        g = guard.guard_for_plan("ecs", plan(None, latch("disarmed", 1), ("create",)))
        with patch.object(guard, "read_live_latch", side_effect=[None, guard.Snapshot("disarmed", 1, ARN)]):
            g.check_before()
            g.check_after()
        with patch.object(guard, "read_live_latch", return_value=self.armed):
            with self.assertRaises(guard.RollbackGuardError):
                g.check_before()

    def test_latch_replacement_delete_while_armed_and_value_change_blocked(self):
        for p in [plan(latch(), latch(), ("delete", "create")),
                  plan(latch(), None, ("delete",)),
                  plan(latch(), latch("disarmed"), ("update",))]:
            with self.subTest(p=p), self.assertRaises(guard.RollbackGuardError):
                guard.guard_for_plan("ecs", p)

    def test_disarmed_delete_checked(self):
        s = guard.Snapshot("disarmed", 7, ARN)
        g = guard.guard_for_plan("ecs", plan(latch("disarmed"), None, ("delete",)))
        with patch.object(guard, "read_live_latch", side_effect=[s, None]):
            g.check_before()
            g.check_after()

    def test_cli_reads_only_expected_parameter(self):
        result = subprocess.CompletedProcess([], 0, json.dumps({
            "Name": guard.LATCH_NAME, "Type": "String", "Value": "armed", "Version": 7, "ARN": ARN}), "")
        with patch.object(guard.subprocess, "run", return_value=result) as call:
            self.assertEqual(guard.read_live_latch(), self.armed)
            self.assertIn(guard.LATCH_NAME, call.call_args.args[0])
            self.assertEqual(call.call_args.kwargs["timeout"], 20)
            self.assertTrue(call.call_args.kwargs["capture_output"])

    def test_cli_missing_and_failed_or_malformed_read(self):
        with patch.object(guard.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 254, "", "An error occurred (ParameterNotFound)")):
            self.assertIsNone(guard.read_live_latch())
        for result in [subprocess.CompletedProcess([], 254, "", "AccessDenied"),
                       subprocess.CompletedProcess([], 0, "not-json", "")]:
            with patch.object(guard.subprocess, "run", return_value=result):
                with self.assertRaises(guard.RollbackGuardError):
                    guard.read_live_latch()

    def test_cli_timeout_blocks(self):
        with patch.object(guard.subprocess, "run", side_effect=subprocess.TimeoutExpired("aws", 20)):
            with self.assertRaises(guard.RollbackGuardError):
                guard.read_live_latch()

    def run_apply(self, states, apply_error=None):
        with tempfile.TemporaryDirectory() as d, contextlib.chdir(d):
            with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(Path(d) / "summary.md")}):
                with patch.object(sys, "argv", ["terraform_apply.py", '["ecs"]']):
                    with patch.object(apply, "prepare"), patch.object(apply, "create_plan", return_value=self.saved):
                        with patch.object(apply, "render_summary", return_value="summary\n"):
                            with patch.object(guard, "read_live_latch", side_effect=states):
                                with patch.object(apply.subprocess, "run", side_effect=apply_error) as command:
                                    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                                        with self.assertRaises(guard.RollbackGuardError):
                                            apply.main()
                                    self.assertNotIn("Apply completed", Path("summary.md").read_text())
                                    return command.call_count, Path("summary.md").read_text()

    def test_actual_apply_entrypoint_does_not_run_terraform_on_stale_plan(self):
        calls, summary = self.run_apply([self.tripped])
        self.assertEqual(calls, 0)
        self.assertIn("discard saved plan", summary)

    def test_actual_apply_entrypoint_reports_race_after_apply(self):
        calls, summary = self.run_apply([self.armed, self.tripped])
        self.assertEqual(calls, 1)
        self.assertIn("inspect ALB routing immediately", summary)

    def test_partial_apply_failure_still_detects_latch_change(self):
        error = subprocess.CalledProcessError(1, ["terraform", "apply"])
        calls, summary = self.run_apply([self.armed, self.tripped], error)
        self.assertEqual(calls, 1)
        self.assertIn("exited with code 1", summary)
        self.assertIn("inspect ALB routing immediately", summary)

    def test_partial_apply_failure_unchanged_latch_still_requires_inspection(self):
        error = subprocess.CalledProcessError(1, ["terraform", "apply"])
        calls, summary = self.run_apply([self.armed, self.armed], error)
        self.assertEqual(calls, 1)
        self.assertIn("post-check matched", summary)
        self.assertIn("inspect ALB routing immediately", summary)

    def test_partial_apply_failure_postcheck_unavailable(self):
        error = subprocess.CalledProcessError(1, ["terraform", "apply"])
        calls, summary = self.run_apply(
            [self.armed, guard.RollbackGuardError("read failed")], error)
        self.assertEqual(calls, 1)
        self.assertIn("latch could not be verified", summary)
        self.assertIn("inspect ALB routing immediately", summary)


if __name__ == "__main__":
    unittest.main()
