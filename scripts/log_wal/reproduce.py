"""Isolate the legacy WAL checkpoint bug without Docker source replay."""
import argparse
import hashlib
import importlib.util
import json
import re
import time
from pathlib import Path

SPEC = importlib.util.spec_from_file_location("baseline", Path(__file__).parents[1] / "log_baseline/run.py")
B = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(B)


class Proof(B.Experiment):
    def setup(self):
        B.docker("network", "create", "--label", f"stockspoon.log-baseline={self.name}", self.name)
        self.network_created = True
        (self.out / "loki.yaml").write_text(B.loki_config(self.transport))
        for suffix in ("loki", "ai"):
            volume = f"{self.name}-{suffix}"
            B.docker("volume", "create", "--label", f"stockspoon.log-baseline={self.name}", volume)
            self.volumes.append(volume)
        self.loki = self.run_container("loki", self.images["loki"], [
            "--network-alias", "loki", "--memory", "512m", "--user", "0:0",
            "-p", "127.0.0.1::3100", "-v", f"{self.out / 'loki.yaml'}:/etc/loki/lab.yaml:ro",
            "-v", f"{self.name}-loki:/loki"], ["-config.file=/etc/loki/lab.yaml"])
        self.loki_url = f"http://127.0.0.1:{B.port(self.loki, 3100)}"
        B.ready(self.loki_url + "/ready")
        config = self.out / "proof.alloy"
        text = '''logging { level = "debug" }
loki.source.api "proof" {
  http {
    listen_address = "0.0.0.0"
    listen_port = 3500
  }
  forward_to = [loki.write.server.receiver]
}
loki.write "server" {
  endpoint {
    url = "http://loki:3100/loki/api/v1/push"
    max_backoff_retries = 0
  }
  wal {
    enabled = true
    max_segment_age = "1h"
  }
}
'''
        if self.transport == "otlp":
            text = (text.split('loki.write "server" {')[0].replace(
                "loki.write.server.receiver", "otelcol.receiver.loki.durable.receiver") +
                (B.ROOT / "monitoring/log-pipeline/persistent-export.alloy").read_text())
        config.write_text(text)
        name = self.run_container("ai", self.images["alloy"], [
            "--memory", "512m", "--cpus", "0.5", "--user", "0:0",
            "-e", "LOKI_OTLP_URL=http://loki:3100/otlp",
            "-e", "LOG_QUEUE_DIRECTORY=/var/lib/alloy/log-queue",
            "-p", "127.0.0.1::12345", "-p", "127.0.0.1::3500",
            "-v", f"{config}:/etc/alloy/proof.alloy:ro", "-v", f"{self.name}-ai:/var/lib/alloy"],
            ["run", "--disable-reporting", "--storage.path=/var/lib/alloy",
             *(["--stability.level=public-preview"] if self.transport == "otlp" else []),
             "--server.http.listen-addr=0.0.0.0:12345", "/etc/alloy/proof.alloy"])
        self.collectors = [name]
        self.collector_urls[name] = f"http://127.0.0.1:{B.port(name, 12345)}"
        self.push_url = f"http://127.0.0.1:{B.port(name, 3500)}/loki/api/v1/push"
        B.ready(self.collector_urls[name] + "/-/ready")

    def emit_api(self, phase):
        rows = []
        for i in range(50):
            event_id = f"{self.name}-{phase}-{i:04}"
            rows.append({"event_id": event_id, "line": f"event_id={event_id} synthetic-proof", "created_ns": time.time_ns() + i})
        self.expected.extend(rows)
        B.request(self.push_url, {"streams": [{"stream": {"cluster": self.name, "service_name": "proof"},
                   "values": [[str(x["created_ns"]), x["line"]] for x in rows]}]})
        B.write_json(self.out / "input.json", {"expected": self.expected})

    def execute(self):
        self.setup()
        self.emit_api("warm")
        self.wait_received("warm")
        deadline = time.monotonic() + 15
        while self.transport == "wal":
            self.snapshot("warm")
            proof = json.loads((self.out / "warm-ai-wal-proof.json").read_text())
            if any(x["valid"] and x["segment"] == 0 for x in proof["markers"]):
                break
            if time.monotonic() > deadline:
                raise RuntimeError("warm segment 0 marker not observed")
            time.sleep(.5)
        self.snapshot("warm")
        # Stop instead of pause: a paused receiver's kernel can still buffer an
        # in-flight HTTP push, later delivering it without any WAL replay.
        B.docker("stop", "--time", "1", self.loki)
        self.mark("receiver_stopped")
        self.emit_api("pending")
        time.sleep(2)
        self.snapshot("before_kill")
        B.docker("kill", "--signal", "KILL", self.collectors[0])
        self.mark("collector_killed")
        B.docker("start", self.collectors[0])
        name = self.collectors[0]
        self.collector_urls[name] = f"http://127.0.0.1:{B.port(name, 12345)}"
        B.ready(self.collector_urls[name] + "/-/ready")
        self.snapshot("after_restart")
        B.docker("start", self.loki)
        self.loki_url = f"http://127.0.0.1:{B.port(self.loki, 3100)}"
        B.ready(self.loki_url + "/ready")
        self.mark("receiver_resumed")
        time.sleep(15)
        rows = self.query()
        B.write_json(self.out / "final-query.json", rows)
        result = B.compare(self.expected, [], rows)
        proof = json.loads((self.out / "before_kill-ai-wal-proof.json").read_text())
        in_zero = {i for x in proof["segments"] if x["segment"] == 0 for i in x["literal_ids_present"]}
        result["missing_present_in_segment_zero"] = sorted(set(result["missing_ids"]) & in_zero)
        result["marker_zero_before_kill"] = any(x["valid"] and x["segment"] == 0 for x in proof["markers"])
        result["restart_current_segments"] = [int(float(line.rsplit(" ", 1)[1]))
            for sample in self.samples if sample["stage"] == "after_restart"
            for values in sample["collectors"].values() for line in values
            if re.match(r"loki_write_wal_watcher_current_segment\{", line)]
        result["known_bug_reproduced"] = (len(result["missing_ids"]) == 50 and
            len(result["missing_present_in_segment_zero"]) == 50 and result["marker_zero_before_kill"] and
            result["restart_current_segments"] == [1])
        result["transport"] = self.transport
        queued = {i for x in proof["queue_files"] for i in x["literal_ids_present"]}
        pending = {x["event_id"] for x in self.expected if "-pending-" in x["event_id"]}
        result["pending_ids_in_queue_before_kill"] = sorted(pending & queued)
        self.snapshot("final")
        B.write_json(self.out / "summary.json", result)
        return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--transport", choices=("wal", "otlp"), default="wal")
    args = parser.parse_args()
    images = {name: json.loads(B.docker("image", "inspect", tag).stdout)[0]["RepoDigests"][0]
              for name, tag in B.TAGS.items()}
    experiment = Proof(args.out.resolve(), 0, images, args.transport)
    B.write_json(experiment.out / "manifest.json", {
        "source_sha": B.subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=B.ROOT, text=True).strip(),
        "script_hashes": {str(p.relative_to(B.ROOT)): hashlib.sha256(p.read_bytes()).hexdigest()
                          for p in [Path(__file__).resolve(), B.ROOT / "scripts/log_baseline/run.py",
                                    B.ROOT / "monitoring/log-pipeline/persistent-export.alloy"]},
        "images": {name: {"digest": image, "architecture": json.loads(B.docker("image", "inspect", image).stdout)[0]["Architecture"]}
                   for name, image in images.items()},
        "transport": args.transport, "fault": "receiver stopped; collector SIGKILL; same storage",
        "expected": 100, "warm": 50, "pending": 50})
    try:
        result = experiment.execute()
        print(json.dumps({k: result[k] for k in ["transport", "expected_unique", "received_unique",
                         "duplicate_rows", "known_bug_reproduced"]}), flush=True)
        passed = result["known_bug_reproduced"] if args.transport == "wal" else (
            result["pass"] and result["duplicate_rows"] == 0 and
            len(result["pending_ids_in_queue_before_kill"]) == 50)
        raise SystemExit(0 if passed else 1)
    except Exception as error:
        B.write_json(experiment.out / "failure.json", {"error": repr(error)})
        raise
    finally:
        experiment.cleanup()


if __name__ == "__main__":
    main()
