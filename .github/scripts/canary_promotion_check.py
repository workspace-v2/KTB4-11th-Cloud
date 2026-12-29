#!/usr/bin/env python3
"""Offline, fail-closed candidate for manual Canary promotion review.

An evidence file is NOT a trusted source by itself. The operator must verify
the live listener, latch, alarm states, time range and metric provenance.
This command never calls AWS or changes traffic and is not wired to Apply.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path


@dataclass(frozen=True)
class Decision:
    status: str
    reason: str
    requests: int = 0
    required_requests: int = 0


def minimum_zero_failure_samples(max_error_rate: float, confidence: float) -> int:
    if not (0 < max_error_rate < 1 and 0 < confidence < 1):
        raise ValueError("error rate and confidence must be in (0, 1)")
    return math.ceil(math.log1p(-confidence) / math.log1p(-max_error_rate))


def timestamp(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("UTC offset required")
    return parsed.astimezone(timezone.utc)


def evaluate(evidence, *, target_group, current_weight, next_weight, now,
             max_error_rate=.05, confidence=.95, min_windows=2, max_stage_minutes=30,
             max_data_age_minutes=3):
    required = minimum_zero_failure_samples(max_error_rate, confidence)

    def hold(reason, requests=0):
        return Decision("HOLD", reason, requests, required)

    # Zero-weight bootstrap and emergency rollback have a different procedure.
    if (type(current_weight) is not int or type(next_weight) is not int
            or not 0 < current_weight < next_weight <= 100):
        return hold("Not an existing positive-weight promotion")
    if not isinstance(evidence, dict) or evidence.get("target_group") != target_group or (
            type(evidence.get("current_weight")) is not int or evidence["current_weight"] != current_weight):
        return hold("Wrong target group or current weight")
    if evidence.get("latch") != "armed" or evidence.get("alarm_states") != {"health": "OK", "errors": "OK"}:
        return hold("Rollback latch or alarm state not verified")
    try:
        stage = timestamp(evidence["stage_started_at"])
        windows = evidence["windows"]
        if not isinstance(windows, list):
            return hold("Invalid observation windows")
        if now.tzinfo is None or not timedelta(0) <= now - stage <= timedelta(minutes=max_stage_minutes):
            return hold("Stage timestamp invalid or observation timed out")
        if len(windows) < min_windows:
            return hold("Insufficient complete one-minute windows")
        # Full observation windows only, from the first complete UTC minute
        # after the stage change; do not cherry-pick later healthy minutes.
        expected = stage.replace(second=0, microsecond=0)
        if expected < stage:
            expected += timedelta(minutes=1)
        total = 0
        for window in windows:
            start = timestamp(window["start"])
            if start != expected or start + timedelta(minutes=1) > now or window.get("complete") is not True:
                return hold("Incomplete, discontinuous, or out-of-stage observation")
            counts = [window.get(key) for key in ("requests", "target_5xx", "elb_5xx", "healthy_targets")]
            if any(type(x) is not int or x < 0 for x in counts):
                return hold("Unknown or invalid metric; missing is not zero")
            requests, target_errors, elb_errors, healthy = counts
            if target_errors > requests or target_errors or elb_errors or not healthy:
                return hold("Errors or no healthy target; do not promote", total + requests)
            total += requests
            expected += timedelta(minutes=1)
        if now - expected > timedelta(minutes=max_data_age_minutes):
            return hold("Latest observation is stale", total)
        if total < required:
            return hold("Insufficient verified Green requests", total)
        return Decision("READY", "Candidate review passed; confirm live state before Apply", total, required)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return hold("Malformed observation evidence")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    parser.add_argument("--target-group", required=True)
    parser.add_argument("--current-weight", type=int, required=True)
    parser.add_argument("--next-weight", type=int, required=True)
    parser.add_argument("--max-error-rate", type=float, default=.05)
    parser.add_argument("--confidence", type=float, default=.95)
    args = parser.parse_args()
    try:
        decision = evaluate(json.loads(args.evidence.read_text()), target_group=args.target_group,
                            current_weight=args.current_weight, next_weight=args.next_weight,
                            now=datetime.now(timezone.utc), max_error_rate=args.max_error_rate,
                            confidence=args.confidence)
    except (OSError, ValueError) as exc:
        print(json.dumps({"status": "HOLD", "reason": type(exc).__name__}))
        return 2
    print(json.dumps(decision.__dict__))
    return 0 if decision.status == "READY" else 2


if __name__ == "__main__":
    raise SystemExit(main())
