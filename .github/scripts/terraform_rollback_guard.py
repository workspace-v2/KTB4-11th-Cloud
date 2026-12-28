"""Reject stale ECS routing plans using the rollback latch's SSM version.

This is an optimistic guard, not a lock shared with Lambda. A change during
Terraform apply is surfaced as a failed deployment; callers must verify ALB
routing immediately. Never log plan values or raw AWS CLI responses.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import subprocess


LATCH_ADDRESS = "aws_ssm_parameter.backend_rollback[0]"
LATCH_NAME = "/stockspoon/operations/prod/backend-routing/rollback-latch"
REGION = "ap-northeast-2"
STATES = {"disarmed", "armed", "tripped"}


class RollbackGuardError(RuntimeError):
    """Safety check failed; do not report deployment success."""


@dataclass(frozen=True)
class Snapshot:
    value: str
    version: int
    arn: str


def _snapshot(value, version, arn) -> Snapshot:
    if (not isinstance(value, str) or value not in STATES
            or type(version) is not int or version < 1
            or not isinstance(arn, str)
            or not arn.startswith(f"arn:aws:ssm:{REGION}:")
            or not arn.endswith(f":parameter{LATCH_NAME}")):
        raise RollbackGuardError("Invalid rollback latch snapshot; inspect SSM before deployment.")
    return Snapshot(value, version, arn)


def read_live_latch() -> Snapshot | None:
    """Read only the expected production latch with the existing apply role."""
    try:
        result = subprocess.run(
            ["aws", "ssm", "get-parameter", "--region", REGION,
             "--name", LATCH_NAME, "--query",
             "Parameter.{Name:Name,Type:Type,Value:Value,Version:Version,ARN:ARN}",
             "--output", "json", "--no-cli-pager"],
            text=True, capture_output=True, check=False, timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RollbackGuardError("Rollback latch read failed; aborting deployment.") from exc
    if result.returncode:
        if "(ParameterNotFound)" in result.stderr:
            return None
        raise RollbackGuardError("Rollback latch read failed; aborting deployment.")
    try:
        data = json.loads(result.stdout)
        if data["Name"] != LATCH_NAME or data["Type"] != "String":
            raise RollbackGuardError("Unexpected rollback parameter identity.")
        return _snapshot(data["Value"], data["Version"], data["ARN"])
    except (ValueError, KeyError, TypeError) as exc:
        raise RollbackGuardError("Malformed rollback latch response; aborting deployment.") from exc


@dataclass(frozen=True)
class Guard:
    before: Snapshot | None
    operation: str

    def check_before(self) -> None:
        # Compare even if value returned to the same state (ABA): version must match.
        if read_live_latch() != self.before:
            raise RollbackGuardError(
                "Rollback latch changed since Terraform plan; discard saved plan and re-plan."
            )

    def check_after(self) -> None:
        try:
            current = read_live_latch()
        except RollbackGuardError as exc:
            raise RollbackGuardError(
                "Apply ran but latch could not be verified; inspect ALB routing immediately."
            ) from exc
        if self.operation == "create":
            valid = current is not None and current.value == "disarmed" and current.version == 1
        elif self.operation == "delete":
            valid = current is None
        else:
            valid = current == self.before
        if not valid:
            raise RollbackGuardError(
                "Apply ran while rollback latch changed; inspect ALB routing immediately "
                "and reconcile to the safe state before re-planning."
            )


def _root_has_latch(section: object) -> bool:
    if not isinstance(section, dict):
        return False
    root = section.get("root_module", {})
    return any(r.get("address") == LATCH_ADDRESS for r in root.get("resources", [])
               if isinstance(r, dict)) if isinstance(root, dict) else False


def guard_for_plan(root: str, plan: dict) -> Guard | None:
    if root != "ecs":
        return None

    changes = plan.get("resource_changes", [])
    if not isinstance(changes, list):
        raise RollbackGuardError("Malformed ECS plan; cannot verify rollback latch.")
    entries = [c for c in changes if isinstance(c, dict) and c.get("address") == LATCH_ADDRESS]
    if not entries:
        # An explicitly disabled controller has no latch. If Terraform lists
        # it in planned/prior values but not resource_changes, fail closed.
        if (_root_has_latch(plan.get("planned_values"))
                or _root_has_latch((plan.get("prior_state") or {}).get("values"))):
            raise RollbackGuardError("Rollback latch is missing from ECS plan changes.")
        return None
    if len(entries) != 1:
        raise RollbackGuardError("Unexpected rollback latch entries in ECS plan.")
    entry = entries[0]
    if entry.get("type") != "aws_ssm_parameter" or entry.get("mode") != "managed":
        raise RollbackGuardError("Unexpected rollback latch resource identity.")
    change = entry.get("change") or {}
    actions = change.get("actions")
    before, after = change.get("before"), change.get("after")
    if actions == ["create"]:
        if (before is not None or not isinstance(after, dict)
                or after.get("name") != LATCH_NAME or after.get("type") != "String"
                or after.get("value") != "disarmed"):
            raise RollbackGuardError("Unsafe initial rollback latch plan.")
        return Guard(None, "create")
    if actions not in (["no-op"], ["update"], ["delete"]) or not isinstance(before, dict):
        raise RollbackGuardError("Rollback latch replacement or unknown state requires operator review.")
    if before.get("name") != LATCH_NAME or before.get("type") != "String":
        raise RollbackGuardError("Unexpected rollback latch identity in ECS plan.")
    expected = _snapshot(before.get("value"), before.get("version"), before.get("arn"))
    if actions == ["delete"]:
        if expected.value != "disarmed":
            raise RollbackGuardError("Disarm rollback explicitly before deleting its latch.")
        return Guard(expected, "delete")
    if (not isinstance(after, dict) or after.get("name") != LATCH_NAME
            or after.get("type") != "String" or after.get("value") != expected.value):
        raise RollbackGuardError("Terraform must not overwrite the externally managed rollback latch.")
    return Guard(expected, "existing")
