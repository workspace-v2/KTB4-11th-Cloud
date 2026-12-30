import argparse
import collections
import hashlib
import json
import math
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCES = {"ecs": "ecs/alloy/config.alloy", "ai": "monitoring/ai-agent/config.alloy"}
TAGS = {"alloy": "grafana/alloy:v1.20.1", "loki": "grafana/loki:3.7.8",
        "python": "python:3.14-alpine"}
LOKI_CONFIG = """auth_enabled: false
server:
  http_listen_port: 3100
common:
  instance_addr: 127.0.0.1
  path_prefix: /loki
  storage:
    filesystem:
      chunks_directory: /loki/chunks
      rules_directory: /loki/rules
  replication_factor: 1
  ring:
    kvstore:
      store: inmemory
schema_config:
  configs:
    - from: '2024-04-01'
      store: tsdb
      object_store: filesystem
      schema: v13
      index:
        prefix: index_
        period: 24h
ingester:
  wal:
    enabled: true
    dir: /loki/wal
limits_config:
  ingestion_rate_mb: 4
  ingestion_burst_size_mb: 8
analytics:
  reporting_enabled: false
"""


def docker(*args, check=True):
    result = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=60)
    if check and result.returncode:
        raise RuntimeError(f"docker {args}: {result.stderr}")
    return result


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def wal_evidence(directory, expected):
    """Read-only evidence. Literal absence in Snappy WAL does NOT prove absence."""
    result = {"markers": [], "segments": [], "queue_files": []}
    for path in sorted(directory.rglob("segment_marker")):
        raw = path.read_bytes()
        valid = (len(raw) == 14 and raw[:2] == b"01" and
                 zlib.crc32(raw[:10]) == int.from_bytes(raw[10:], "big"))
        result["markers"].append({"path": str(path.relative_to(directory)),
                                  "hex": raw.hex(), "valid": valid,
                                  "segment": int.from_bytes(raw[2:10], "big") if valid else None})
    for path in sorted(directory.rglob("*")):
        if path.is_file() and (re.fullmatch(r"\d{8}", path.name) or
                               "log-queue" in path.parts):
            raw = path.read_bytes()
            kind = "segments" if path.name.isdigit() else "queue_files"
            result[kind].append({"path": str(path.relative_to(directory)),
                                       "segment": int(path.name) if kind == "segments" else None,
                                       "bytes": len(raw),
                                       "sha256": hashlib.sha256(raw).hexdigest(),
                                       "literal_ids_present": [x["event_id"] for x in expected
                                                               if x["event_id"].encode() in raw]})
    return result


def request(url, body=None, timeout=4):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data, {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return response.read()


def ready(url, timeout=45):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            request(url)
            return
        except (OSError, urllib.error.HTTPError):
            time.sleep(0.5)
    raise RuntimeError(f"not ready: {url}")


def port(name, internal):
    for _ in range(20):
        detail = json.loads(docker("inspect", name).stdout)[0]
        mapping = detail["NetworkSettings"]["Ports"].get(f"{internal}/tcp")
        if mapping:
            return int(mapping[0]["HostPort"])
        if not detail["State"]["Running"]:
            break
        time.sleep(.25)
    raise RuntimeError(f"no published port {internal}: {name}")


def app_config(source, transport="wal"):
    text = (ROOT / SOURCES[source]).read_text()
    if source == "ecs":
        config = text.split('prometheus.exporter.unix "host"')[0]
    else:
        prefix = text.split("// Host logs")[0]
        writer = text.split('loki.write "server" {', 1)[1]
        writer = writer.split('prometheus.exporter.unix "host"')[0]
        config = prefix + 'loki.write "server" {' + writer
    if transport == "wal":
        return config
    if transport != "otlp":
        raise ValueError("unknown log transport")
    return (config.split('loki.write "server" {')[0].replace(
        "loki.write.server.receiver", "otelcol.receiver.loki.durable.receiver") +
        (ROOT / "monitoring/log-pipeline/persistent-export.alloy").read_text())


def event_id(line):
    if line.startswith("{"):
        return json.loads(line)["event_id"]
    match = re.search(r"(?:^| )event_id=([^ ]+)", line)
    if match is None:
        raise ValueError("missing event_id")
    return match.group(1)


def compare(expected, excluded, rows):
    if not expected:
        raise ValueError("empty expected input is not a successful test")
    if len({x["event_id"] for x in expected}) != len(expected):
        raise ValueError("duplicate expected IDs")
    wanted = {x["event_id"]: x for x in expected}
    rejected = {x["event_id"] for x in excluded}
    counts = collections.Counter()
    invalid, changed = [], []
    for row in rows:
        try:
            key = event_id(row["line"])
        except (ValueError, KeyError, json.JSONDecodeError):
            invalid.append(row)
            continue
        counts[key] += 1
        if key in wanted and row["line"] != wanted[key]["line"]:
            changed.append(key)
    actual = set(counts)
    missing = sorted(set(wanted) - actual)
    unexpected = sorted(actual - set(wanted))
    return {"expected_unique": len(wanted), "received_unique": len(set(wanted) & actual),
            "missing_ids": missing, "unexpected_ids": unexpected,
            "excluded_leaks": sorted(rejected & actual), "malformed_count": len(invalid),
            "changed_ids": sorted(set(changed)),
            "duplicate_rows": sum(n - 1 for n in counts.values()),
            "pass": not (missing or unexpected or invalid or changed)}


def percentile(values, p):
    return sorted(values)[max(0, math.ceil(len(values) * p) - 1)] if values else None


def identity_errors(expected, rows, cluster, prior):
    wanted = {x["event_id"]: x for x in expected}
    earlier = {event_id(x["line"]): x["timestamp"] for x in prior}
    errors = []
    for row in rows:
        key = event_id(row["line"])
        if key not in wanted:
            continue
        source = wanted[key]["source"]
        labels = row["labels"]
        valid = (labels.get("cluster") == cluster and labels.get("service_name") == source and
                 labels.get("environment") == "lab" and bool(labels.get("host")))
        if source == "backend":
            valid &= labels.get("task_id") == f"{cluster}-backend"
        else:
            valid &= labels.get("host_role") == "ai"
        if not valid:
            errors.append({"event_id": key, "kind": "stream_labels"})
        if key in earlier and earlier[key] != row["timestamp"]:
            errors.append({"event_id": key, "kind": "event_timestamp"})
    return errors


def loki_config(transport):
    if transport == "wal":
        return LOKI_CONFIG
    if transport != "otlp":
        raise ValueError("unknown log transport")
    return LOKI_CONFIG.replace("  ingestion_rate_mb: 4", """  otlp_config:
    resource_attributes:
      ignore_defaults: true
      attributes_config:
        - action: index_label
          attributes: [cluster, service.name, environment, host, host_role, task_id, stream, job, filename]
  ingestion_rate_mb: 4""")


def validate_sources(out, image):
    folder = out / "validation"
    folder.mkdir(exist_ok=True)
    env = {"LOKI_PUSH_URL": "http://127.0.0.1:3100/loki/api/v1/push",
           "PROMETHEUS_WRITE_URL": "http://127.0.0.1:9090/api/v1/write",
           "SYSTEM_JOURNAL_PATH": "/tmp/journal", "TASK_FAMILY_REGEX": "lab-(backend|market-http|frontend)",
           "AI_SERVICE_REGEX": "market-streamer|market-http", "ECS_CLUSTER": "lab",
           "AWS_REGION": "ap-northeast-2", "ECS_CLUSTER_ARN": "arn:aws:ecs:ap-northeast-2:000000000000:cluster/lab",
           "BACKEND_SERVICE": "lab-backend", "BACKEND_PORT": "8080",
           "BACKEND_PROMETHEUS_ENABLED": "false", "MARKET_HTTP_SERVICE": "lab-market-http",
           "SSE_PROMETHEUS_ENABLED": "false", "TELEMETRY_CLUSTER": "lab",
           "TELEMETRY_HOST": "lab", "DEPLOYMENT_ENVIRONMENT": "lab"}
    results = []
    for source, path in SOURCES.items():
        for stability in ("generally-available", "experimental"):
            args = ["run", "--rm", "--network", "none", "-v", f"{ROOT}:/workspace:ro"]
            for key, value in env.items():
                args += ["-e", f"{key}={value}"]
            args += [image, "validate", f"--stability.level={stability}", f"/workspace/{path}"]
            result = docker(*args, check=False)
            filename = f"{source}-{stability}.log"
            (folder / filename).write_text(result.stdout + result.stderr)
            results.append({"source": path, "stability": stability, "returncode": result.returncode,
                            "log": filename, "command": ["docker", *args]})
    write_json(folder / "summary.json", results)
    return all(item["returncode"] == 0 for item in results)


def validate_export_profiles(out, image):
    folder = out / "candidate-validation"
    folder.mkdir(exist_ok=True)
    results = []
    for source in SOURCES:
        config = folder / f"{source}.alloy"
        config.write_text(app_config(source, "otlp"))
        result = docker("run", "--rm", "--network", "none",
                        "-e", "LOKI_OTLP_URL=http://loki:3100/otlp",
                        "-e", "LOG_QUEUE_DIRECTORY=/tmp/log-queue",
                        "-e", "TASK_FAMILY_REGEX=lab-(backend|market-http|frontend)",
                        "-e", "AI_SERVICE_REGEX=market-streamer|market-http",
                        "-v", f"{config}:/tmp/profile.alloy:ro", image,
                        "validate", "--stability.level=public-preview", "/tmp/profile.alloy", check=False)
        (folder / f"{source}.log").write_text(result.stdout + result.stderr)
        results.append({"source": source, "returncode": result.returncode,
                        "transport": "otlp", "stability": "public-preview"})
    write_json(folder / "summary.json", results)
    return all(x["returncode"] == 0 for x in results)


class Experiment:
    def __init__(self, out, index, images, transport="wal"):
        self.name = f"ss-log12-{int(time.time())}-{index}"
        self.out = out / self.name
        self.out.mkdir(parents=True)
        self.images = images
        self.transport = transport
        self.containers, self.volumes = [], []
        self.expected, self.excluded, self.first_seen = [], [], {}
        self.started_ns = time.time_ns()
        self.samples, self.timeline = [], []
        self.collector_urls, self.emitters = {}, {}
        self.paused = False
        self.network_created = False
        self.clock_bounds = []

    def mark(self, event):
        self.timeline.append({"event": event, "at_ns": time.time_ns()})
        write_json(self.out / "timeline.json", self.timeline)

    def run_container(self, suffix, image, args, command=()):
        name = f"{self.name}-{suffix}"
        self.containers.append(name)
        docker("run", "-d", "--name", name, "--network", self.name,
               "--label", f"stockspoon.log-baseline={self.name}",
               "--log-driver", "json-file", "--log-opt", "max-size=10m",
               "--log-opt", "max-file=2", *args, image, *command)
        return name

    def setup(self):
        self.mark("setup_start")
        docker("network", "create", "--label",
               f"stockspoon.log-baseline={self.name}", self.name)
        self.network_created = True
        (self.out / "loki.yaml").write_text(loki_config(self.transport))
        for suffix in ("loki", "ecs", "ai"):
            volume = f"{self.name}-{suffix}"
            docker("volume", "create", "--label", f"stockspoon.log-baseline={self.name}", volume)
            self.volumes.append(volume)
        self.loki = self.run_container("loki", self.images["loki"], [
            "--network-alias", "loki", "--memory", "512m", "--user", "0:0",
            "-p", "127.0.0.1::3100", "-v", f"{self.out / 'loki.yaml'}:/etc/loki/lab.yaml:ro",
            "-v", f"{self.name}-loki:/loki"], ["-config.file=/etc/loki/lab.yaml"])
        self.loki_url = f"http://127.0.0.1:{port(self.loki, 3100)}"
        ready(self.loki_url + "/ready")
        self.collectors = []
        for source in ("ecs", "ai"):
            config = self.out / f"{source}.alloy"
            config.write_text(app_config(source, self.transport))
            env = {"LOKI_PUSH_URL": "http://loki:3100/loki/api/v1/push",
                   "LOKI_OTLP_URL": "http://loki:3100/otlp",
                   "LOG_QUEUE_DIRECTORY": "/var/lib/alloy/log-queue",
                   "TASK_FAMILY_REGEX": f"{self.name}-(backend|market-http|frontend)",
                   "ECS_CLUSTER": self.name, "TELEMETRY_CLUSTER": self.name,
                   "TELEMETRY_HOST": "lab", "DEPLOYMENT_ENVIRONMENT": "lab",
                   "AI_SERVICE_REGEX": "market-streamer|market-http"}
            args = ["--memory", "512m", "--cpus", "0.5", "--user", "0:0",
                    "-p", "127.0.0.1::12345", "-v", f"{config}:/etc/alloy/lab.alloy:ro",
                    "-v", "/var/run/docker.sock:/var/run/docker.sock:ro",
                    "-v", f"{self.name}-{source}:/var/lib/alloy"]
            for key, value in env.items():
                args += ["-e", f"{key}={value}"]
            name = self.run_container(source, self.images["alloy"], args, [
                "run", "--disable-reporting", "--server.http.listen-addr=0.0.0.0:12345",
                *(["--stability.level=public-preview"] if self.transport == "otlp" else []),
                "--storage.path=/var/lib/alloy", "/etc/alloy/lab.alloy"])
            self.collectors.append(name)
            self.collector_urls[name] = f"http://127.0.0.1:{port(name, 12345)}"
            ready(self.collector_urls[name] + "/-/ready")
        for source, format_, include in (("backend", "text", True),
                                         ("market-streamer", "json", True),
                                         ("excluded-ecs", "text", False),
                                         ("excluded-ai", "json", False)):
            ecs = source in ("backend", "excluded-ecs")
            labels = {
                "com.amazonaws.ecs.task-definition-family": self.name + ("-backend" if include else "-database"),
                "com.amazonaws.ecs.container-name": "backend" if include else "database",
                "com.amazonaws.ecs.task-arn": f"arn:aws:ecs:local:000000000000:task/lab/{self.name}-{source}",
            } if ecs else {"com.docker.compose.project": "ktb4-ai",
                           "com.docker.compose.service": "market-streamer" if include else "postgres"}
            args = ["-p", "127.0.0.1::8080", "-e", f"SOURCE={source}", "-e", f"FORMAT={format_}",
                    "-v", f"{Path(__file__).with_name('emitter.py')}:/lab/emitter.py:ro"]
            for key, value in labels.items():
                args += ["--label", f"{key}={value}"]
            name = self.run_container(source, self.images["python"], args, ["python", "-u", "/lab/emitter.py"])
            url = f"http://127.0.0.1:{port(name, 8080)}"
            ready(url)
            self.emitters[source] = {"url": url, "include": include}
        time.sleep(11)
        self.mark("setup_ready")

    def emit(self, phase):
        def one(item):
            source, spec = item
            before = time.time_ns()
            response = json.loads(request(spec["url"] + "/emit", {
                "run_id": self.name, "phase": phase,
                "count": 50 if spec["include"] else 10, "interval": 0.01}, timeout=15))
            after = time.time_ns()
            rows = response["records"]
            self.clock_bounds.append({"source": source, "request_before_ns": before,
                                      "request_after_ns": after,
                                      "first_generated_ns": rows[0]["created_ns"],
                                      "last_generated_ns": rows[-1]["created_ns"]})
            return spec["include"], rows
        self.mark(phase + "_emit_start")
        with ThreadPoolExecutor(max_workers=4) as pool:
            for include, rows in pool.map(one, self.emitters.items()):
                (self.expected if include else self.excluded).extend(rows)
        write_json(self.out / "input.json", {"expected": self.expected, "excluded": self.excluded,
                                             "clock_bounds": self.clock_bounds})
        self.mark(phase + "_emit_end")

    def query(self):
        params = urllib.parse.urlencode({"query": f'{{cluster="{self.name}"}} |= "{self.name}"',
                                         "start": self.started_ns, "end": time.time_ns(),
                                         "limit": 5000, "direction": "forward"})
        payload = json.loads(request(self.loki_url + "/loki/api/v1/query_range?" + params))
        if payload.get("status") != "success" or payload["data"]["resultType"] != "streams":
            raise ValueError("invalid Loki response")
        rows = [{"timestamp": ts, "line": line, "labels": stream["stream"]}
                for stream in payload["data"]["result"] for ts, line in stream["values"]]
        if len(rows) >= 5000:
            raise ValueError("query reached limit; pagination required")
        seen_at = time.time_ns()
        for row in rows:
            try:
                self.first_seen.setdefault(event_id(row["line"]), seen_at)
            except (ValueError, KeyError, json.JSONDecodeError):
                pass
        return rows

    def sample(self, stage):
        sample = {"stage": stage, "at_ns": time.time_ns(), "collectors": {}}
        for name, url in self.collector_urls.items():
            try:
                metrics = request(url + "/metrics").decode()
                selected = [line for line in metrics.splitlines()
                            if not line.startswith("#") and re.match(
                                r"(?:loki_write_|otelcol_exporter_|process_resident_memory_bytes|go_memstats_heap_alloc_bytes)", line)]
                sample["collectors"][name] = selected
            except OSError as error:
                sample["collectors"][name] = {"error": type(error).__name__}
        self.samples.append(sample)
        write_json(self.out / "samples.json", self.samples)

    def snapshot(self, stage):
        self.sample(stage)
        for name in self.collectors:
            destination = self.out / f"{stage}-{name.rsplit('-', 1)[-1]}-storage"
            result = docker("cp", name + ":/var/lib/alloy", str(destination), check=False)
            files = ([{"path": str(p.relative_to(destination)), "bytes": p.stat().st_size}
                      for p in destination.rglob("*") if p.is_file()] if destination.exists() else [])
            write_json(self.out / f"{stage}-{name.rsplit('-', 1)[-1]}-storage.json",
                       {"returncode": result.returncode, "files": files,
                        "logical_bytes": sum(p["bytes"] for p in files)})
            write_json(self.out / f"{stage}-{name.rsplit('-', 1)[-1]}-wal-proof.json",
                       wal_evidence(destination, self.expected))

    def wait_received(self, stage):
        deadline = time.monotonic() + 45
        last = None
        while time.monotonic() < deadline:
            rows = self.query()
            last = compare(self.expected, self.excluded, rows)
            self.sample(stage)
            if last["pass"]:
                write_json(self.out / f"{stage}-query.json", rows)
                return rows
            time.sleep(1)
        write_json(self.out / f"{stage}-failure.json", last)
        self.snapshot(stage + "_failed")
        raise RuntimeError(f"{stage}: missing/unexpected data {last}")

    def execute(self):
        self.setup()
        self.emit("normal")
        self.wait_received("normal")
        self.snapshot("normal")
        docker("pause", self.loki)
        self.paused = True
        self.mark("receiver_pause")
        self.emit("outage")
        for _ in range(6):
            self.sample("outage")
            time.sleep(2)
        self.snapshot("outage")
        docker("unpause", self.loki)
        self.paused = False
        self.mark("receiver_resume")
        self.wait_received("outage_recovered")
        docker("pause", self.loki)
        self.paused = True
        self.mark("restart_receiver_pause")
        self.emit("restart_pending")
        time.sleep(2)
        self.snapshot("before_kill")
        for name in self.collectors:
            docker("kill", "--signal", "KILL", name)
        self.mark("collectors_killed")
        self.emit("collector_offline")
        for name in self.collectors:
            docker("start", name)
            self.collector_urls[name] = f"http://127.0.0.1:{port(name, 12345)}"
        self.mark("collectors_started")
        docker("unpause", self.loki)
        self.paused = False
        self.mark("restart_receiver_resume")
        for name in self.collectors:
            ready(self.collector_urls[name] + "/-/ready")
        self.snapshot("after_restart")
        self.wait_received("restart_recovered")
        time.sleep(5)
        rows = self.query()
        write_json(self.out / "final-query.json", rows)
        self.snapshot("final")
        summary = compare(self.expected, self.excluded, rows)
        summary["run_id"] = self.name
        summary["excluded_generated"] = len(self.excluded)
        summary["by_source"] = {
            source: compare([x for x in self.expected if x["source"] == source], [],
                            [r for r in rows if r["labels"].get("service_name") == source])
            for source in ("backend", "market-streamer")}
        prior = json.loads((self.out / "outage_recovered-query.json").read_text())
        summary["identity_errors"] = identity_errors(self.expected, rows, self.name, prior)
        summary["pass"] &= (not summary["identity_errors"] and summary["duplicate_rows"] == 0 and
                            all(x["pass"] for x in summary["by_source"].values()))
        delays = [(self.first_seen[x["event_id"]] - x["created_ns"]) / 1e9
                  for x in self.expected if x["event_id"] in self.first_seen]
        summary["observed_delay_seconds"] = {"p50": percentile(delays, .5),
                                               "p95": percentile(delays, .95),
                                               "p99": percentile(delays, .99),
                                               "includes_query_polling_and_clock_offset": True}
        self.mark("complete")
        write_json(self.out / "summary.json", summary)
        return summary

    def cleanup(self):
        if self.paused:
            docker("unpause", self.loki, check=False)
        for name in self.containers:
            result = docker("logs", "--timestamps", name, check=False)
            (self.out / f"{name}.log").write_text(result.stdout + result.stderr)
        results = []
        for name in reversed(self.containers):
            result = docker("rm", "-f", name, check=False)
            results.append({"kind": "container", "name": name, "returncode": result.returncode})
        for name in self.volumes:
            result = docker("volume", "rm", name, check=False)
            results.append({"kind": "volume", "name": name, "returncode": result.returncode})
        if self.network_created:
            result = docker("network", "rm", self.name, check=False)
            results.append({"kind": "network", "name": self.name, "returncode": result.returncode})
        write_json(self.out / "cleanup.json", results)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--validate-only", action="store_true")
    parser.add_argument("--transport", choices=("wal", "otlp"), default="wal")
    args = parser.parse_args()
    args.out = args.out.resolve()
    args.out.mkdir(parents=True, exist_ok=True)
    if not 1 <= args.runs <= 10:
        parser.error("runs must be between 1 and 10")
    images, image_details = {}, {}
    for name, tag in TAGS.items():
        detail = json.loads(docker("image", "inspect", tag).stdout)[0]
        images[name] = detail["RepoDigests"][0]
        image_details[name] = {"tag": tag, "digest": images[name], "id": detail["Id"],
                               "architecture": detail["Architecture"]}
    write_json(args.out / "manifest.json", {
        "source_sha": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "source_hashes": {k: hashlib.sha256((ROOT / v).read_bytes()).hexdigest() for k, v in SOURCES.items()},
        "script_hashes": {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                          for p in Path(__file__).parent.glob("*.py")},
        "images": image_details, "runs_requested": args.runs,
        "transport": args.transport,
        "export_template_sha256": hashlib.sha256((ROOT / "monitoring/log-pipeline/persistent-export.alloy").read_bytes()).hexdigest(),
        "network": {"driver": "bridge", "published_bind": "127.0.0.1",
                    "external_egress_firewall": False, "usage_reporting": False},
        "engine_version": docker("version", "--format", "{{.Server.Version}}").stdout.strip(),
        "workload": {"included_sources": 2, "per_phase_per_source": 50,
                     "phases": ["normal", "outage", "restart_pending", "collector_offline"],
                     "excluded_sources": 2, "excluded_per_phase": 10,
                     "interval_seconds": .01, "replica_count": 1}})
    snapshots = args.out / "source-snapshot"
    snapshots.mkdir(exist_ok=True)
    for script in Path(__file__).parent.glob("*.py"):
        (snapshots / script.name).write_bytes(script.read_bytes())
    valid = validate_sources(args.out, images["alloy"])
    if args.transport == "otlp":
        valid = validate_export_profiles(args.out, images["alloy"]) and valid
    if args.validate_only:
        print(json.dumps({"validation_pass": valid}), flush=True)
        raise SystemExit(0 if valid else 1)
    results = []
    failed = not valid
    for index in range(args.runs):
        experiment = Experiment(args.out, index, images, args.transport)
        try:
            summary = experiment.execute()
            results.append(summary)
            print(json.dumps(summary, ensure_ascii=False), flush=True)
            failed |= not summary["pass"]
        except Exception as error:
            failure = {"run_id": experiment.name, "pass": False, "error": repr(error)}
            results.append(failure)
            write_json(experiment.out / "failure.json", failure)
            print(json.dumps(failure), flush=True)
            failed = True
            break
        finally:
            experiment.cleanup()
            write_json(args.out / "results.json", results)
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
