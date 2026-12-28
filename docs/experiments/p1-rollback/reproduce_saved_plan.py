#!/usr/bin/env python3
"""Reproduce stale saved-plan behavior with the real CLI; no AWS provider or remote state access."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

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
