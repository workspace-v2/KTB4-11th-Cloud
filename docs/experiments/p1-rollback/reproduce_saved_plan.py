#!/usr/bin/env python3
"""Reproduce stale saved-plan behavior with the real CLI; no AWS provider or remote state access."""
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / ".github" / "scripts"))
import terraform_rollback_guard as rollback_guard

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
data "local_file" "latch" {
  filename = "${path.module}/latch.json"
}
locals {
  latch = jsondecode(data.local_file.latch.content)
  effective_green = local.latch.value == "tripped" ? 0 : var.desired_green
}
resource "terraform_data" "route" {
  input = local.effective_green
  triggers_replace = local.effective_green
  provisioner "local-exec" {
    command = "printf '%s' '${self.input}' > routing.txt"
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
        resource = next(r for r in saved["planned_values"]["root_module"]["resources"]
                        if r["address"] == "data.local_file.latch")
        planned_latch = json.loads(resource["values"]["content"])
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

if __name__ == "__main__":
    main()
