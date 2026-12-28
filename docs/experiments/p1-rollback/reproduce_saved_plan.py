#!/usr/bin/env python3
"""Reproduce stale saved-plan behavior with the real CLI; no AWS provider or remote state access."""
import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / ".github" / "scripts"))
import terraform_rollback_guard as rollback_guard
import terraform_apply as apply_wrapper

HCL = """
terraform {
  required_version = ">= 1.10.0"
  required_providers {
    local = {
      source = "hashicorp/local"
      version = "2.5.3"
    }
  }
}
variable "desired_green" {
  type = number
}
variable "simulate_partial" {
  type = bool
  default = false
}
data "local_file" "latch" {
  filename = "${path.module}/latch.json"
}
locals {
  latch = jsondecode(data.local_file.latch.content)
  effective_green = local.latch.value == "tripped" ? 0 : var.desired_green
}
output "latch_snapshot" {
  value = local.latch
}
resource "terraform_data" "route" {
  input = local.effective_green
  triggers_replace = local.effective_green
  provisioner "local-exec" {
    command = var.simulate_partial ? "python3 partial_failure.py ${self.input}" : "printf '%s' '${self.input}' > routing.txt"
  }
}
"""

def main():
    # Do not inherit cloud credentials or Terraform CLI environment flags.
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("AWS_", "TF_", "ARM_", "GOOGLE_", "AZURE_"))}
    env["TF_IN_AUTOMATION"] = "true"
    with tempfile.TemporaryDirectory(prefix="p1-local-plan-") as directory:
        root = Path(directory)
        (root / "main.tf").write_text(HCL)
        (root / "latch.json").write_text(json.dumps({"value": "armed", "version": 1}))

        def tf(*args, capture=False):
            result = subprocess.run(
                ["terraform", *args], cwd=root, env=env, text=True,
                capture_output=capture, check=False)
            if result.returncode:
                print(result.stdout or "", result.stderr or "", flush=True)
                result.check_returncode()
            return result.stdout

        def route():
            return int((root / "routing.txt").read_text())

        tf("init", "-backend=false", "-input=false", "-no-color", capture=True)
        tf("apply", "-auto-approve", "-input=false", "-no-color", "-var=desired_green=20", capture=True)
        assert route() == 20
        tf("plan", "-input=false", "-no-color", "-var=desired_green=50", "-out=stale.tfplan", capture=True)
        saved = json.loads(tf("show", "-json", "stale.tfplan", capture=True))
        change = next(x for x in saved["resource_changes"] if x["address"] == "terraform_data.route")
        assert change["change"]["after"]["input"] == 50
        # External rollback writes no Terraform state, just as Lambda updates
        # SSM and ALB without touching Terraform remote state.
        (root / "latch.json").write_text(json.dumps({"value": "tripped", "version": 2}))
        (root / "routing.txt").write_text("0")
        assert route() == 0
        # Bridge the actual CLI's saved local data-source fields to a synthetic
        # SSM resource snapshot. No AWS provider or credentials are involved.
        planned_latch = saved["planned_values"]["outputs"]["latch_snapshot"]["value"]
        assert planned_latch == {"value": "armed", "version": 1}
        arn = "arn:aws:ssm:ap-northeast-2:123456789012:parameter" + rollback_guard.LATCH_NAME
        before = {**planned_latch, "name": rollback_guard.LATCH_NAME,
                  "type": "String", "arn": arn}
        synthetic_plan = {"resource_changes": [{
            "address": rollback_guard.LATCH_ADDRESS,
            "type": "aws_ssm_parameter", "mode": "managed",
            "change": {"actions": ["no-op"], "before": before, "after": before},
        }]}
        guard = rollback_guard.guard_for_plan("ecs", synthetic_plan)
        live = json.loads((root / "latch.json").read_text())
        with patch.object(rollback_guard, "read_live_latch",
                          return_value=rollback_guard.Snapshot(live["value"], live["version"], arn)):
            try:
                guard.check_before()
            except rollback_guard.RollbackGuardError:
                assert route() == 0
                print("GUARDED_PLAN: stale plan rejected before apply; Green remains 0")
            else:
                raise AssertionError("Stale plan guard unexpectedly allowed apply")
        # Deliberately bypass the guard only in this local baseline experiment.
        tf("apply", "-input=false", "-no-color", "stale.tfplan", capture=True)
        assert route() == 50, "Expected stale plan to reintroduce Green routing"
        print("STALE_PLAN: rollback 0 -> saved apply 50 (actual Terraform CLI, simulated ALB/SSM)")
        tf("plan", "-input=false", "-no-color", "-var=desired_green=50", "-out=fresh.tfplan", capture=True)
        fresh = json.loads(tf("show", "-json", "fresh.tfplan", capture=True))
        change = next(x for x in fresh["resource_changes"] if x["address"] == "terraform_data.route")
        assert change["change"]["after"]["input"] == 0
        tf("apply", "-input=false", "-no-color", "fresh.tfplan", capture=True)
        assert route() == 0
        print("FRESH_PLAN: tripped latch -> Green 0")

        # An actual nonzero Terraform Apply after a simulated external rollback
        # and listener side effect. No AWS APIs; all effects are temporary files.
        (root / "latch.json").write_text(json.dumps({"value": "armed", "version": 3}))
        (root / "partial_failure.py").write_text(
            "import json,sys\n"
            "from pathlib import Path\n"
            "Path('latch.json').write_text(json.dumps({'value':'tripped','version':4}))\n"
            "Path('routing.txt').write_text('0')\n"
            "Path('routing.txt').write_text(sys.argv[1])\n"
            "sys.exit(1)\n"
        )
        tf("plan", "-input=false", "-no-color", "-var=desired_green=50",
           "-var=simulate_partial=true", "-out=partial.tfplan", capture=True)
        partial_saved = json.loads(tf("show", "-json", "partial.tfplan", capture=True))
        partial_latch = partial_saved["planned_values"]["outputs"]["latch_snapshot"]["value"]
        assert partial_latch == {"value": "armed", "version": 3}
        partial_before = {**before, **partial_latch}
        partial_plan = {"resource_changes": [{
            "address": rollback_guard.LATCH_ADDRESS,
            "type": "aws_ssm_parameter", "mode": "managed",
            "change": {"actions": ["no-op"], "before": partial_before, "after": partial_before},
        }]}
        def prepare_partial(_root, path):
            path.write_bytes((root / "partial.tfplan").read_bytes())
            return partial_plan
        def read_fixture():
            data = json.loads((root / "latch.json").read_text())
            return rollback_guard.Snapshot(data["value"], data["version"], arn)
        with contextlib.chdir(root), patch.dict(os.environ, {
            **env, "GITHUB_STEP_SUMMARY": str(root / "step-summary.md")
        }, clear=True), patch.object(sys, "argv", ["terraform_apply.py", '["ecs"]']), \
                patch.object(apply_wrapper, "prepare"), \
                patch.object(apply_wrapper, "create_plan", side_effect=prepare_partial), \
                patch.object(apply_wrapper, "render_summary", return_value="local fixture\n"), \
                patch.object(apply_wrapper, "root_dir", return_value=str(root)), \
                patch.object(rollback_guard, "read_live_latch", side_effect=read_fixture):
            try:
                apply_wrapper.main()
            except rollback_guard.RollbackGuardError as error:
                assert "exited with code" in str(error) and "inspect ALB routing immediately" in str(error)
                assert "Apply completed" not in (root / "step-summary.md").read_text()
                assert route() == 50 and read_fixture().value == "tripped"
                print("PARTIAL_APPLY: nonzero exit, Green=50/latch=tripped detected; deployment failed")
            else:
                raise AssertionError("Partial Apply was not detected")


if __name__ == "__main__":
    main()
