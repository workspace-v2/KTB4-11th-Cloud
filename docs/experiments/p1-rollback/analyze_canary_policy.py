"""Exact binomial model, not AWS timings or a CloudWatch emulator.

Assumes fixed total requests per minute, independent weighted routing and
independent failures of requests reaching Green, two independent minutes.
"""
import csv
import math
import sys
import unittest


def binomial(n, p):
    if p == 0:
        return [1.0] + [0.0] * n
    if p == 1:
        return [0.0] * n + [1.0]
    # Start at the mode instead of (1-p)**n; avoids underflow for large n.
    mode = min(n, int((n + 1) * p))
    weights = [0.0] * (n + 1)
    weights[mode] = 1.0
    for k in range(mode, 0, -1):
        weights[k - 1] = weights[k] * k / (n - k + 1) * (1 - p) / p
    for k in range(mode, n):
        weights[k + 1] = weights[k] * (n - k) / (k + 1) * p / (1 - p)
    total = math.fsum(weights)
    return [x / total for x in weights]


def qualifies(n, errors, candidate=False):
    return (n >= 5 and errors >= 3 and 20 * errors > n) or (
        candidate and 3 <= n <= 4 and errors == n)


def detection(total_per_minute, weight, error_rate, candidate=False):
    probability = 0.0
    for n, assignment in enumerate(binomial(total_per_minute, weight)):
        if n < (3 if candidate else 5) or assignment == 0:
            continue
        errors = binomial(n, error_rate)
        minimum = max(3, n // 20 + 1)
        if n >= 5:
            conditional = math.fsum(errors[minimum:])
        else:
            conditional = errors[-1]
        probability += assignment * conditional
    return min(1, probability) ** 2


def rows():
    for rps in (.5, 1, 3):
        for weight in (.1, .2, .5, 1):
            for error_rate in (0, .01, .05, .1, .2, 1):
                old = detection(round(rps * 60), weight, error_rate)
                candidate = detection(round(rps * 60), weight, error_rate, True)
                yield (rps, weight, error_rate, rps * 60 * weight, old, candidate)


class PolicyTests(unittest.TestCase):
    def test_formula_boundaries(self):
        for n, e, base, opt in ((0,0,False,False),(2,2,False,False),
                                (3,3,False,True),(4,3,False,False),(4,4,False,True),
                                (5,3,True,True),(60,3,False,False),(59,3,True,True)):
            self.assertEqual((qualifies(n,e), qualifies(n,e,True)), (base,opt))

    def test_low_traffic_comparison(self):
        self.assertAlmostEqual(detection(30,.1,1), .030798, places=5)
        self.assertAlmostEqual(detection(30,.1,1,True), .346507, places=5)

    def test_existing_candidate_is_not_a_complete_solution(self):
        self.assertEqual(detection(2,1,1,True), 0)
        self.assertLess(detection(30,.1,1,True), .95)

    def test_candidate_does_not_lose_old_alarm(self):
        for row in rows():
            self.assertGreaterEqual(row[-1] + 1e-12, row[-2])

    def test_normal_no_errors_no_false_trigger(self):
        self.assertEqual(detection(180,.1,0,True),0)


if __name__ == "__main__":
    if "--test" in sys.argv:
        unittest.main(argv=[sys.argv[0]])
    else:
        writer = csv.writer(sys.stdout, lineterminator="\n")
        writer.writerow(("total_rps","green_weight","true_green_error_rate",
                         "expected_green_per_minute","baseline_two_window_probability",
                         "candidate_two_window_probability"))
        writer.writerows(rows())
