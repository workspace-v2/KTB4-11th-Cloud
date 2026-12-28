"""Loopback HTTP/SSE + real rollback controller with simulated listener and alarms.

This is not an ALB, ECS, CloudWatch, or application integration test.
"""
import contextlib
import http.client
import importlib.util
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location("backend_rollback", ROOT / "ecs/lambda/backend_rollback.py")
rollback = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rollback)


class State:
    def __init__(self):
        self.weights = {"blue": 100, "green": 0}
        self.latch = "armed"
        self.green_fail = False
        self.release = threading.Event()
        self.slow_started = threading.Event()


def origin(state, identity):
    class Origin(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            if self.path.endswith("/stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(f"data: {identity}-first\n\n".encode())
                self.wfile.flush()
                if not state.release.wait(10):
                    return
                self.wfile.write(f"data: {identity}-second\n\n".encode())
                self.wfile.flush()
                return
            if self.path == "/api/slow":
                state.slow_started.set()
                if not state.release.wait(10):
                    self.send_error(504)
                    return
            # Health stays 200 even when the business endpoint fails.
            status = 503 if identity == "green" and state.green_fail and self.path == "/api/business" else 200
            body = identity.encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    return Origin


def proxy(state, ports):
    class Proxy(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            # The mock selects per request and pins only the current response.
            # For intermediate weights use a deterministic counter, not ALB's algorithm.
            if self.path.startswith("/market/"):
                name = "market"
            elif self.path.startswith("/api/"):
                with self.server.selection_lock:
                    slot = self.server.selection_counter % 100
                    self.server.selection_counter += 1
                    name = "green" if slot < state.weights["green"] else "blue"
            else:
                self.send_error(404)
                return
            upstream = http.client.HTTPConnection("127.0.0.1", ports[name], timeout=12)
            try:
                upstream.request("GET", self.path)
                response = upstream.getresponse()
                self.send_response(response.status)
                if response.getheader("Content-Type"):
                    self.send_header("Content-Type", response.getheader("Content-Type"))
                if response.getheader("Content-Length"):
                    self.send_header("Content-Length", response.getheader("Content-Length"))
                self.end_headers()
                # Stream incrementally instead of buffering until upstream EOF.
                while line := response.readline():
                    self.wfile.write(line)
                    self.wfile.flush()
            finally:
                upstream.close()
    return Proxy


@contextlib.contextmanager
def serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.selection_lock = threading.Lock()
    server.selection_counter = 0
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(3)


def open_request(port, path):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=12)
    connection.request("GET", path)
    return connection


def get(port, path):
    connection = open_request(port, path)
    try:
        response = connection.getresponse()
        return response.status, response.read().decode()
    finally:
        connection.close()


class MigrationHTTPTests(unittest.TestCase):
    def setUp(self):
        self.state = State()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        ports = {name: stack.enter_context(serve(origin(self.state, name)))
                 for name in ("blue", "green", "market")}
        self.port = stack.enter_context(serve(proxy(self.state, ports)))
        self.addCleanup(self.state.release.set)

    def test_long_http_and_market_sse_survive_simulated_weight_switch(self):
        slow = open_request(self.port, "/api/slow")
        stream = open_request(self.port, "/market/stream")
        try:
            self.assertTrue(self.state.slow_started.wait(5))
            response = stream.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.readline(), b"data: market-first\n")
            self.assertEqual(response.readline(), b"\n")
            self.state.weights = {"blue": 80, "green": 20}
            # Deterministic 100 requests to verify routing fixture semantics only.
            counts = {"blue": 0, "green": 0}
            for _ in range(100):
                status, target = get(self.port, "/api/business")
                self.assertEqual(status, 200)
                counts[target] += 1
            self.assertEqual(counts, {"blue": 80, "green": 20})
            self.state.weights = {"blue": 0, "green": 100}
            self.assertEqual(get(self.port, "/api/business"), (200, "green"))
            self.assertEqual(get(self.port, "/market/health"), (200, "market"))
            self.state.release.set()
            old_response = slow.getresponse()
            self.assertEqual((old_response.status, old_response.read()), (200, b"blue"))
            self.assertEqual(response.readline(), b"data: market-second\n")
            self.assertEqual(response.readline(), b"\n")
            self.assertEqual(response.read(), b"")
            print("HTTP_SWITCH: 80/20 fixture=80/20; old HTTP blue completed; market SSE 2 events; new API green")
        finally:
            self.state.release.set()
            slow.close()
            stream.close()

    def test_healthy_green_business_5xx_rolls_back_on_simulated_alarm(self):
        self.state.weights = {"blue": 0, "green": 100}
        self.state.green_fail = True
        config = dict(account="123", region="ap-northeast-2", parameter="/latch",
                      rule_arn="rule", v1="blue", v2="green",
                      alarms=["errors", "unhealthy"], schedule_arn="schedule")
        elb, ssm, cw = Mock(), Mock(), Mock()

        def describe_rules(**_):
            return {"Rules": [{"Actions": [{"Type": "forward", "ForwardConfig": {"TargetGroups": [
                {"TargetGroupArn": k, "Weight": v} for k, v in self.state.weights.items()
            ]}}]}]}

        def modify_rule(**kwargs):
            groups = kwargs["Actions"][0]["ForwardConfig"]["TargetGroups"]
            self.state.weights = {g["TargetGroupArn"]: g["Weight"] for g in groups}

        def put_parameter(**kwargs):
            self.state.latch = kwargs["Value"]

        elb.describe_rules.side_effect = describe_rules
        elb.modify_rule.side_effect = modify_rule
        elb.describe_target_health.return_value = {"TargetHealthDescriptions": [{"TargetHealth": {"State": "healthy"}}]}
        ssm.get_parameter.side_effect = lambda **_: {"Parameter": {"Value": self.state.latch}}
        ssm.put_parameter.side_effect = put_parameter

        # Mock two synthetic windows (no real minute elapses).
        # Thresholds mirror the current Terraform expression, not CloudWatch's evaluation engine.
        breaches = []
        for _ in range(2):
            self.assertEqual(get(self.port, "/api/health"), (200, "green"))
            statuses = [get(self.port, "/api/business")[0] for _ in range(5)]
            errors = sum(500 <= code < 600 for code in statuses)
            breaches.append(len(statuses) >= 5 and errors >= 3 and 100 * errors / len(statuses) > 5)
        self.assertEqual(breaches, [True, True])
        cw.describe_alarms.return_value = {"MetricAlarms": [
            {"AlarmName": "errors", "StateValue": "ALARM" if all(breaches) else "OK"},
            {"AlarmName": "unhealthy", "StateValue": "OK"}]}
        event = {"source": "aws.cloudwatch", "detail-type": "CloudWatch Alarm State Change",
                 "account": "123", "region": "ap-northeast-2",
                 "resources": ["arn:aws:cloudwatch:ap-northeast-2:123:alarm:errors"],
                 "detail": {"alarmName": "errors", "state": {"value": "ALARM"}}}
        self.assertEqual(rollback.reconcile(event, config, elb, ssm, cw)["status"], "rolled_back")
        self.assertEqual(self.state.weights, {"blue": 100, "green": 0})
        self.assertEqual(self.state.latch, "tripped")
        self.assertEqual([get(self.port, "/api/business") for _ in range(10)], [(200, "blue")] * 10)
        print("HTTP_5XX: synthetic windows 5/5 + 5/5 errors, health 200; actual controller rollback; 10/10 Blue 200")


if __name__ == "__main__":
    unittest.main(verbosity=2)
