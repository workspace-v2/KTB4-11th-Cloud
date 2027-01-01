import argparse
import hashlib
import json
import secrets
import subprocess
import time
from pathlib import Path


def docker(*args, data=None, check=True, timeout=120):
    result = subprocess.run(["docker", *args], input=data, capture_output=True, text=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(f"docker {args[0]} failed: {result.stderr[:600]}")
    return result


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


class Lab:
    def __init__(self, out, be_image, market_image, baseline, market_only=False):
        self.out, self.be_image, self.market_image, self.baseline = out, be_image, market_image, baseline
        self.name = "ss-runtime20-" + str(int(time.time()))
        self.containers, self.volumes, self.results, self.passwords = [], [], [], []
        self.network = False
        self.market_only = market_only
        out.mkdir(parents=True)
        save(out / "manifest.json", {"run_id": self.name, "baseline": baseline, "market_only": market_only,
            "scripts": {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                        for p in Path(__file__).parent.glob("*.py")},
            "network_internal": True, "published_ports": False, "operational_access": False})

    def env(self, name, values):
        path = self.out / (name + ".secret")
        path.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
        path.chmod(0o600)
        return path

    def container(self, suffix, image, args=(), command=()):
        name = self.name + "-" + suffix
        self.containers.append(name)
        docker("run", "-d", "--name", name, "--network", self.name, "--network-alias", suffix,
               "--label", "stockspoon.runtime-probe=" + self.name, *args, image, *command)
        return name

    def client(self, operation):
        result = docker("exec", "-i", self.control, "python", "/lab/client.py", data=json.dumps(operation))
        return json.loads(result.stdout.splitlines()[-1])

    def http(self, path, service="market", auth=False):
        return self.client({"op": "http", "url": f"http://{service}:{8000 if service == 'market' else 8080}{path}",
                            "authenticated": auth})

    def wait(self, call, accept, timeout=90):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = call()
            if accept(value):
                return value
            time.sleep(.5)
        raise RuntimeError("condition deadline exceeded")

    def setup(self):
        images = {"mysql": "mysql:8.0.46", "postgres": "pgvector/pgvector:0.8.6-pg18-trixie",
                  "questdb": "questdb/questdb:10.2.0", "valkey": "valkey/valkey:8.1.4",
                  "control": "python:3.14-alpine", "backend": self.be_image, "market": self.market_image}
        inspected = {k: json.loads(docker("image", "inspect", v).stdout)[0] for k, v in images.items()}
        assert all(x["Architecture"] == "arm64" for x in inspected.values())
        self.images = {k: x["RepoDigests"][0] for k, x in inspected.items()}
        save(self.out / "images.json", {k: {"ref": self.images[k], "id": x["Id"],
             "architecture": x["Architecture"], "user": x["Config"].get("User"),
             "source_sha": (x["Config"].get("Labels") or {}).get("org.opencontainers.image.revision")}
             for k, x in inspected.items()})
        docker("network", "create", "--internal", "--label", "stockspoon.runtime-probe=" + self.name, self.name)
        self.network = True
        self.password, self.jwt = secrets.token_urlsafe(30), secrets.token_urlsafe(40)
        self.passwords = [self.password, self.jwt]
        mysql_env = self.env("mysql", {"MYSQL_ROOT_PASSWORD": self.password, "MYSQL_ROOT_HOST": "%", "MYSQL_DATABASE": "stockspoon_lab"})
        postgres_env = self.env("postgres", {"POSTGRES_USER": "lab", "POSTGRES_PASSWORD": self.password, "POSTGRES_DB": "market_lab"})
        self.client_env = self.env("client", {"JWT_SECRET": self.jwt})
        for service in ("mysql", "postgres", "questdb"):
            volume = self.name + "-" + service
            docker("volume", "create", "--label", "stockspoon.runtime-probe=" + self.name, volume)
            self.volumes.append(volume)
        self.mysql = self.container("mysql", self.images["mysql"], ["--memory", "768m", "--cpus", "1",
            "--env-file", str(mysql_env), "-v", self.name + "-mysql:/var/lib/mysql"],
            ["--innodb-buffer-pool-size=64M"])
        self.postgres = self.container("postgres", self.images["postgres"], ["--memory", "384m",
            "--env-file", str(postgres_env), "-v", self.name + "-postgres:/var/lib/postgresql"],
            ["postgres", "-c", "shared_buffers=32MB", "-c", "max_connections=30"])
        self.questdb = self.container("questdb", self.images["questdb"], ["--memory", "768m",
            "-v", self.name + "-questdb:/var/lib/questdb"])
        self.valkey = self.container("valkey", self.images["valkey"], ["--memory", "96m", "--tmpfs", "/data:rw,size=8m"],
            ["valkey-server", "--protected-mode", "no", "--save", "", "--appendonly", "no"])
        self.control = self.container("control", self.images["control"], ["--memory", "96m",
            "--env-file", str(self.client_env), "-v", str(Path(__file__).parent.resolve()) + ":/lab:ro"],
            ["python", "-c", "import time; time.sleep(3600)"])
        self.wait(lambda: docker("exec", self.mysql, "sh", "-c",
            'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql --protocol=tcp -h127.0.0.1 -uroot -Nse "SELECT 1"', check=False).returncode,
            lambda x: x == 0)
        self.wait(lambda: docker("exec", self.postgres, "sh", "-c",
            'PGPASSWORD="$POSTGRES_PASSWORD" psql -h127.0.0.1 -Ulab -dmarket_lab -tc "SELECT 1"', check=False).returncode,
            lambda x: x == 0)
        self.wait(lambda: self.client({"op": "http", "url": "http://questdb:9000/exec?query=SELECT%201"}),
                  lambda x: x["status"] == 200)
        self.be_env = self.env("backend", {
            "SPRING_DATASOURCE_URL": "jdbc:mysql://mysql:3306/stockspoon_lab?useSSL=false&allowPublicKeyRetrieval=true&connectTimeout=1500&socketTimeout=1500",
            "MYSQL_USER": "root", "MYSQL_PASSWORD": self.password, "JPA_DDL_AUTO": "none",
            "REDIS_HOST": "valkey", "REDIS_PORT": "6379", "REDIS_CLUSTER_MODE": "false", "REDIS_SSL": "false",
            "JWT_SECRET": self.jwt, "KAKAO_CLIENT_ID": "lab", "KAKAO_CLIENT_SECRET": "lab",
            "KAKAO_REDIRECT_URI": "http://localhost/callback", "FRONTEND_ORIGIN": "http://localhost",
            "MARKET_HTTP_BASE_URL": "http://market:8000", "REPORT_QUEUE_ENABLED": "false",
            "REPORT_DISPATCH_ENABLED": "false", "AI_REQUEST_QUEUE_ENABLED": "false",
            "AI_SETUP_DISPATCH_ENABLED": "false", "ORDER_QUEUE_ENABLED": "false",
            "KIWOOM_LEGACY_ENABLED": "false", "KIWOOM_COLLECTOR_ENABLED": "false", "KIWOOM_STREAM_ENABLED": "false",
            "AWS_EC2_METADATA_DISABLED": "true", "JAVA_TOOL_OPTIONS": "-Xmx384m",
            "SPRING_DATASOURCE_HIKARI_MAXIMUM_POOL_SIZE": "4", "SPRING_DATASOURCE_HIKARI_MINIMUM_IDLE": "0",
            "SPRING_DATASOURCE_HIKARI_CONNECTION_TIMEOUT": "1000", "SPRING_DATASOURCE_HIKARI_VALIDATION_TIMEOUT": "500"})
        market_env = self.env("market", {"MARKET_HTTP_VALKEY_HOST": "valkey", "MARKET_HTTP_VALKEY_AUTH_MODE": "none",
            "MARKET_HTTP_POSTGRES_DSN": f"postgresql+psycopg://lab:{self.password}@postgres:5432/market_lab",
            "MARKET_HTTP_POSTGRES_TIMEOUT_SECONDS": "1", "MARKET_HTTP_QUESTDB_CONF": "ws::addr=questdb:9000;",
            "MARKET_HTTP_GRACEFUL_SHUTDOWN_SECONDS": "3", "AWS_EC2_METADATA_DISABLED": "true",
            "OTEL_TRACES_EXPORTER": "none", "OTEL_METRICS_EXPORTER": "none", "OTEL_LOGS_EXPORTER": "none"})
        self.market = self.container("market", self.images["market"], ["--memory", "768m", "--cpus", "1",
            "--env-file", str(market_env)], ["market-http"])
        self.wait(lambda: self.http("/health"), lambda x: x["status"] == 200)
        bootstrap = self.container("bootstrap", self.images["backend"], ["--memory", "768m", "--cpus", "1",
            "--env-file", str(self.be_env), "--network-alias", "backend", "-e", "SPRING_JPA_HIBERNATE_DDL_AUTO=create"])
        self.wait(lambda: self.http("/actuator/health", "backend"), lambda x: x["status"] == 200, 120)
        docker("stop", "--time", "20", bootstrap)
        detail = json.loads(docker("inspect", bootstrap).stdout)[0]
        save(self.out / "fixture-bootstrap.json", {"exit_code": detail["State"]["ExitCode"],
             "image": detail["Image"], "schema_mode": "create on disposable DB only"})
        docker("rm", bootstrap)
        self.containers.remove(bootstrap)
        self.sql("INSERT INTO users(user_id,nickname,onboarding_completed) VALUES(1,'runtime-lab',true);"
                 "INSERT INTO accounts(account_id,user_id,name,initial_capital,cash_balance,is_ai_managed,is_active,created_at,updated_at) "
                 "VALUES(1,1,'runtime-lab',1000000,1000000,false,true,NOW(6),NOW(6));")
        self.backend = self.container("backend", self.images["backend"], ["--memory", "768m", "--cpus", "1",
            "--env-file", str(self.be_env)])
        self.wait(lambda: self.http("/actuator/health", "backend"), lambda x: x["status"] == 200, 120)

    def sql(self, query):
        return docker("exec", "-i", self.mysql, "sh", "-c",
            'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot stockspoon_lab', data=query)

    def execute(self):
        self.setup()
        api = self.http("/api/v1/users/me/accounts", "backend", True)
        save(self.out / "business-api.json", api)
        assert api["status"] == 200 and '"cash_balance":1000000' in api["body"].replace(" ", "")
        save(self.out / "business-api.json", api)
        baseline = {"be_live": self.http("/actuator/health/liveness", "backend"),
                    "be_ready": self.http("/actuator/health/readiness", "backend"),
                    "market_live": self.http("/livez"), "market_ready": self.http("/readyz")}
        save(self.out / "initial-probes.json", baseline)
        self.results.append({"normal": baseline, "sse": self.client({"op": "sse", "start": 1})})
        self.results.append({"backend_sigterm": self.backend_shutdown()})
        if not self.baseline:
            required = ["market_live", "market_ready"] if self.market_only else list(baseline)
            assert all(baseline[key]["status"] == 200 for key in required)
            for datastore, readers in [(self.valkey, ["market", "backend"]), (self.mysql, ["backend"]),
                                       (self.postgres, ["market"]), (self.questdb, ["market"])]:
                if self.market_only:
                    readers = [x for x in readers if x == "market"]
                if not readers:
                    continue
                docker("stop", "--time", "2", datastore)
                checks = {}
                for service in readers:
                    ready = "/readyz" if service == "market" else "/actuator/health/readiness"
                    live = "/livez" if service == "market" else "/actuator/health/liveness"
                    checks[service] = {"ready": self.wait(lambda: self.http(ready, service), lambda x: x["status"] == 503),
                                       "live": self.http(live, service)}
                    assert checks[service]["live"]["status"] == 200
                docker("start", datastore)
                for service in readers:
                    path = "/readyz" if service == "market" else "/actuator/health/readiness"
                    self.wait(lambda: self.http(path, service), lambda x: x["status"] == 200)
                self.results.append({"stopped": datastore.rsplit("-", 1)[-1], "checks": checks,
                                     "recovered": True})
                save(self.out / "results.json", self.results)
            self.results.append({"sse_after_recovery": self.client({"op": "sse", "start": 100})})
            self.results.append({"market_sigterm": self.market_shutdown()})
        save(self.out / "results.json", self.results)
        return {"pass": True, "baseline_only": self.baseline, "market_only": self.market_only,
                "scenarios": len(self.results)}

    def market_shutdown(self):
        process = subprocess.Popen(["docker", "exec", "-i", self.control, "python", "/lab/client.py"],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        process.stdin.write(json.dumps({"op": "hold_sse", "start": 200}))
        process.stdin.close()
        process.stdin = None
        opened = json.loads(process.stdout.readline())
        assert opened["stream_open"]
        started = time.monotonic()
        docker("kill", "--signal", "TERM", self.market)
        exited = docker("wait", self.market, timeout=15)
        elapsed = time.monotonic() - started
        assert exited.stdout.strip() == "0" and elapsed < 12
        output, error = process.communicate(timeout=15)
        assert process.returncode == 0, error
        end = json.loads(output.splitlines()[-1])
        assert end["stream_ended"] and end["events_before_end"] >= 1
        state = json.loads(docker("inspect", self.market).stdout)[0]["State"]
        assert not state["OOMKilled"]
        docker("start", self.market)
        self.wait(lambda: self.http("/readyz"), lambda x: x["status"] == 200)
        resumed = self.client({"op": "sse", "start": 300})
        return {"signal": "SIGTERM", "seconds_to_exit": elapsed, "exit_code": 0,
                "oom_killed": False, "stream_end": end, "reconnected_sse": resumed}

    def backend_shutdown(self):
        lock = subprocess.Popen(["docker", "exec", "-i", self.mysql, "sh", "-c",
            'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot stockspoon_lab'], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        lock.stdin.write("LOCK TABLES accounts WRITE; DO SLEEP(5); UNLOCK TABLES;")
        lock.stdin.close()
        lock.stdin = None
        self.wait(lambda: self.sql("SELECT COUNT(*) FROM information_schema.PROCESSLIST "
            "WHERE INFO='DO SLEEP(5)' AND ID<>CONNECTION_ID();").stdout.strip().endswith("1"), bool, 5)
        request = subprocess.Popen(["docker", "exec", "-i", self.control, "python", "/lab/client.py"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        request.stdin.write(json.dumps({"op": "long_http"}))
        request.stdin.close()
        request.stdin = None
        assert json.loads(request.stdout.readline())["request_started"]
        self.wait(lambda: self.sql("SELECT COUNT(*) FROM information_schema.PROCESSLIST "
            "WHERE STATE LIKE '%table%lock%' AND INFO LIKE '%accounts%' AND ID<>CONNECTION_ID();").stdout.strip().endswith("1"), bool, 4)
        started = time.monotonic()
        docker("kill", "--signal", "TERM", self.backend)
        exited = docker("wait", self.backend, timeout=15)
        elapsed = time.monotonic() - started
        output, error = request.communicate(timeout=10)
        lock.communicate(timeout=10)
        assert request.returncode == 0, error
        response = json.loads(output.splitlines()[-1])
        exit_code = int(exited.stdout.strip())
        logs = docker("logs", self.backend).stdout
        graceful_complete = "Graceful shutdown complete" in logs
        save(self.out / "backend-drain-observation.json", {"request_status": response["status"],
             "exit_code": exit_code, "seconds_to_exit": elapsed, "graceful_complete": graceful_complete})
        assert response["status"] == 200 and exit_code in (0, 143) and elapsed < 12 and graceful_complete
        state = json.loads(docker("inspect", self.backend).stdout)[0]["State"]
        assert not state["OOMKilled"]
        docker("start", self.backend)
        self.wait(lambda: self.http("/actuator/health", "backend"), lambda x: x["status"] == 200)
        assert self.http("/api/v1/users/me/accounts", "backend", True)["status"] == 200
        return {"signal": "SIGTERM", "database_wait_observed": True, "inflight_request_status": 200,
                "seconds_to_exit": elapsed, "exit_code": exit_code, "oom_killed": False,
                "api_after_restart": 200}

    def cleanup(self):
        results = []
        runtime = []
        for name in self.containers:
            inspection = docker("inspect", name, check=False)
            if inspection.returncode == 0:
                detail = json.loads(inspection.stdout)[0]
                assert not detail["HostConfig"].get("PortBindings")
                runtime.append({"name": name, "id": detail["Id"], "runtime_image_id": detail["Image"],
                                "image_reference": detail["Config"]["Image"], "user": detail["Config"].get("User"),
                                "named_volumes": [x["Name"] for x in detail["Mounts"] if x["Type"] == "volume"]})
            logs = docker("logs", name, check=False).stdout + docker("logs", name, check=False).stderr
            for secret in self.passwords:
                logs = logs.replace(secret, "[REDACTED]")
            (self.out / (name + ".log")).write_text(logs)
        save(self.out / "runtime-images.json", runtime)
        for name in reversed(self.containers):
            result = docker("rm", "-f", "-v", name, check=False)
            results.append({"container": name, "returncode": result.returncode})
        for volume in self.volumes:
            result = docker("volume", "rm", volume, check=False)
            results.append({"volume": volume, "returncode": result.returncode})
        if self.network:
            result = docker("network", "rm", self.name, check=False)
            results.append({"network": self.name, "returncode": result.returncode})
        for path in self.out.glob("*.secret"):
            path.unlink()
        save(self.out / "cleanup.json", results)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--be-image", required=True)
    parser.add_argument("--market-image", required=True)
    parser.add_argument("--baseline", action="store_true")
    parser.add_argument("--market-only", action="store_true")
    args = parser.parse_args()
    lab = Lab(args.out.resolve(), args.be_image, args.market_image, args.baseline, args.market_only)
    try:
        result = lab.execute()
        save(lab.out / "summary.json", result)
        print(json.dumps(result), flush=True)
    except Exception as error:
        save(lab.out / "failure.json", {"error": repr(error)})
        raise
    finally:
        lab.cleanup()


if __name__ == "__main__":
    main()
