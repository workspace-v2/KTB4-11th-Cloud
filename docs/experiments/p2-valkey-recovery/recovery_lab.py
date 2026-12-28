"""Real market-http SSE + disposable Valkey; fault injected by a loopback TCP proxy."""
import argparse
import asyncio
from collections import Counter
from contextlib import suppress
from datetime import UTC, datetime
import json
import logging
import os
from pathlib import Path
import socket
import sys
import time

import httpx
import redis
from redis.asyncio import Redis
from prometheus_client.parser import text_string_to_metric_families

CODE = "005930"
CHANNELS = ("market:prices", "market:orderbooks")


def price(seq):
    return dict(code=CODE, price=100000 + seq, change=seq, rate=0.1,
                volume=seq, timestamp=datetime.now(UTC).isoformat())


def serve(args):
    import uvicorn
    from market_http.app import create_app
    from market_http.controllers import prices
    from market_http.observability.prometheus import MarketMetrics
    from market_http.repositories.prices import Price
    from market_http.settings import Settings
    from market_http.valkey import connect_valkey

    # Only the initial snapshot's external DB dependency is replaced. The
    # actual SSE controller, Pub/Sub, fan-out, Redis subclass and middleware run.
    async def snapshot(*_):
        return [Price(**price(0), upper_limit_price=130000, lower_limit_price=70000)]

    prices.current_prices = snapshot
    settings = Settings(questdb_conf="unused", postgres_dsn="unused",
                        valkey_host="127.0.0.1", valkey_port=args.proxy_port,
                        valkey_auth_mode="none", valkey_tls=False)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    metrics = MarketMetrics()
    valkey = connect_valkey(settings, metrics)
    app = create_app(valkey, "unused", docs_enabled=False, prometheus=metrics,
                     trace_spans_per_second=0)
    with metrics.serve("127.0.0.1", args.metrics_port):
        uvicorn.run(app, host="127.0.0.1", port=args.http_port, backlog=2048,
                    access_log=False, log_level="warning", timeout_graceful_shutdown=5)


class Proxy:
    """Terminate existing TCP sessions and refuse or silently hold new ones."""
    def __init__(self, upstream, reply_delay=0):
        self.upstream = upstream
        self.reply_delay = reply_delay
        self.mode = "open"
        self.writers = set()
        self.handlers = set()
        self.generation = 0
        self.accepted = Counter()
        self.released = asyncio.Event()

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.handlers.add(task)
        self.writers.add(writer)
        self.accepted[self.mode] += 1
        upstream = None
        generation = self.generation
        try:
            if self.mode == "blackhole":
                await self.released.wait()
                return
            if self.mode != "open":
                return
            upstream_reader, upstream = await asyncio.open_connection("127.0.0.1", self.upstream)
            self.writers.add(upstream)
            if self.mode != "open" or self.generation != generation:
                return
            async def pump(src, dst, delay=0):
                while data := await src.read(65536):
                    if delay:
                        await asyncio.sleep(delay)
                    dst.write(data)
                    await dst.drain()
            tasks = [asyncio.create_task(pump(reader, upstream)),
                     asyncio.create_task(pump(upstream_reader, writer, self.reply_delay))]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        except (OSError, asyncio.CancelledError):
            pass
        finally:
            for w in (upstream, writer):
                if w is not None:
                    self.writers.discard(w)
                    w.close()
                    with suppress(OSError):
                        await w.wait_closed()
            self.handlers.discard(task)

    def block(self, mode):
        self.mode = mode
        self.generation += 1
        self.released.clear()
        for writer in tuple(self.writers):
            writer.close()

    def restore(self):
        self.mode = "open"
        self.released.set()

    async def close(self):
        self.restore()
        for task in list(self.handlers):
            task.cancel()
        await asyncio.gather(*list(self.handlers), return_exceptions=True)


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def until(check, seconds, label):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if await check():
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"Timed out: {label}")


def memory(pid):
    lines = Path(f"/proc/{pid}/status").read_text().splitlines()
    return {line.split(":")[0]: int(line.split()[1]) / 1024
            for line in lines if line.startswith(("VmRSS:", "RssAnon:"))}


async def run(args):
    results_dir = Path(args.results).resolve()
    results_dir.mkdir(parents=True, exist_ok=True)
    proxy = Proxy(args.valkey_port)
    proxy_server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
    proxy_port = proxy_server.sockets[0].getsockname()[1]
    http_port, metrics_port = port(), port()
    log = (results_dir / "server.log").open("w")
    env = {k: v for k, v in os.environ.items() if not k.startswith(
        ("AWS_", "MARKET_HTTP_", "KTB_", "OTEL_"))}
    process = await asyncio.create_subprocess_exec(
        sys.executable, str(Path(__file__).resolve()), "--server", "--proxy-port",
        str(proxy_port), "--http-port", str(http_port), "--metrics-port", str(metrics_port),
        stdout=log, stderr=asyncio.subprocess.STDOUT, env=env)
    publisher = Redis(host="127.0.0.1", port=args.valkey_port, decode_responses=True)
    readings = []
    phases = []
    clients = []
    received = [Counter() for _ in range(args.clients)]
    disconnected = {}
    active = set()
    started = time.monotonic()
    result = {"redis_py": redis.__version__, "clients": args.clients,
              "faults": args.outages, "phases": phases, "memory_samples": readings,
              "status": "failed", "fault_model": "TCP disconnect; reject or blackhole new connections"}
    http = httpx.AsyncClient(timeout=httpx.Timeout(60, read=None),
                            limits=httpx.Limits(max_connections=args.clients,
                                                max_keepalive_connections=0))
    probe = httpx.AsyncClient(timeout=3)

    async def sample():
        while process.returncode is None:
            try:
                readings.append({"elapsed_s": round(time.monotonic() - started, 3),
                                 **memory(process.pid), "active_clients": len(active),
                                 "fault_mode": proxy.mode})
            except FileNotFoundError:
                return
            await asyncio.sleep(.25)

    sampler = asyncio.create_task(sample())

    async def read_client(index):
        try:
            async with http.stream("GET", f"http://127.0.0.1:{http_port}/prices/stream",
                                   params={"codes": CODE}) as response:
                response.raise_for_status()
                active.add(index)
                async for line in response.aiter_lines():
                    if line.startswith("data:"):
                        event = json.loads(line[5:].strip())
                        received[index][event["volume"]] += 1
                disconnected[index] = "EOF"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            disconnected[index] = type(exc).__name__
        finally:
            active.discard(index)

    async def pool():
        response = await probe.get(f"http://127.0.0.1:{metrics_port}/metrics")
        response.raise_for_status()
        states = {sample.labels["state"]: int(sample.value)
                  for family in text_string_to_metric_families(response.text)
                  for sample in family.samples
                  if sample.name == "market_http_valkey_pool_connections"}
        assert set(states) == {"in_use", "available", "acquiring"}, states
        return states

    async def healthy():
        if process.returncode is not None:
            raise RuntimeError(f"market-http exited: {process.returncode}")
        try:
            return (await probe.get(f"http://127.0.0.1:{http_port}/health")).status_code == 200
        except httpx.HTTPError:
            return False

    async def counts():
        return dict(await publisher.pubsub_numsub(*CHANNELS))

    async def subscribed():
        return await counts() == dict.fromkeys(CHANNELS, 1)

    async def gone():
        return await counts() == dict.fromkeys(CHANNELS, 0)

    async def all_received(seq):
        if disconnected:
            raise AssertionError(f"Unexpected disconnects: {Counter(disconnected.values())}")
        return all(c[seq] >= 1 for c in received)

    async def marker(seq):
        subscribers = await publisher.publish(CHANNELS[0], json.dumps(price(seq)))
        assert subscribers == 1, f"Expected one subscription, got {subscribers}"
        await until(lambda: all_received(seq), 20, f"all clients marker {seq}")
        assert all(c[seq] == 1 for c in received), f"duplicate marker {seq}"

    try:
        result["valkey_version"] = (await publisher.info("server")).get("valkey_version")
        await until(healthy, 60, "market-http startup")
        await until(subscribed, 10, "both initial subscriptions")
        clients = [asyncio.create_task(read_client(i)) for i in range(args.clients)]
        await until(lambda: all_received(0), 120, "all initial SSE snapshots")
        await marker(1)
        result["baseline"] = memory(process.pid)
        result["pool_baseline"] = await pool()
        assert result["pool_baseline"]["in_use"] == 1 and result["pool_baseline"]["acquiring"] == 0
        print(f"BASELINE clients={len(active)} memory={result['baseline']} pool={result['pool_baseline']}", flush=True)
        seq = 2
        for duration, mode in args.outages:
            begin = time.monotonic()
            proxy.block(mode)
            await until(gone, 10, "both subscriptions absent")
            lost_marker = seq
            assert await publisher.publish(CHANNELS[0], json.dumps(price(lost_marker))) == 0
            await asyncio.sleep(max(0, duration - (time.monotonic() - begin)))
            assert len(active) == args.clients and not disconnected, "SSE clients dropped during outage"
            assert not any(c[lost_marker] for c in received)
            restored = time.monotonic()
            proxy.restore()
            await until(subscribed, 150, "both subscriptions restored")
            subscribed_at = time.monotonic()
            await marker(seq + 1)
            delivered_at = time.monotonic()
            await asyncio.sleep(1)
            await marker(seq + 2)
            assert all(c[seq + 1] == c[seq + 2] == 1 for c in received)
            assert await subscribed(), "subscription count not exactly one for each channel"
            phase = {"outage_s": duration, "mode": mode, "clients_retained": len(active),
                     "resubscribe_s": round(subscribed_at - restored, 3),
                     "all_clients_first_live_s": round(delivered_at - restored, 3),
                     "memory_after": memory(process.pid), "pool": await pool(),
                     "lost_marker": lost_marker,
                     "subscription_counts": await counts(),
                     "first_live_received": sum(c[seq + 1] == 1 for c in received),
                     "second_live_received": sum(c[seq + 2] == 1 for c in received)}
            assert phase["pool"]["in_use"] == 1 and phase["pool"]["acquiring"] == 0, phase
            phases.append(phase)
            print("RECOVERY", json.dumps(phase), flush=True)
            seq += 3
        await asyncio.sleep(2)
        result["final"] = memory(process.pid)
        result["pool_final"] = await pool()
        assert result["pool_final"]["in_use"] == 1 and result["pool_final"]["acquiring"] == 0
        result["pool_available_delta"] = (result["pool_final"]["available"]
                                          - result["pool_baseline"]["available"])
        result["unexpected_disconnects"] = len(disconnected)
        result["duplicate_events"] = sum(max(0, count - 1) for c in received for count in c.values())
        assert result["duplicate_events"] == 0
        assert len(active) == args.clients and not disconnected
        result["proxy_accepts"] = dict(proxy.accepted)
        result["status"] = "passed"
    finally:
        result["peak"] = {key: max((s.get(key, 0) for s in readings), default=0)
                          for key in ("VmRSS", "RssAnon")}
        result["unexpected_disconnect_details"] = dict(Counter(disconnected.values()))
        (results_dir / "results.json").write_text(json.dumps(result, indent=2))
        print("SUMMARY", json.dumps({k:v for k,v in result.items() if k != "memory_samples"}), flush=True)
        for task in clients:
            task.cancel()
        await asyncio.gather(*clients, return_exceptions=True)
        await http.aclose()
        await probe.aclose()
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 10)
            except TimeoutError:
                process.kill()
                await process.wait()
        sampler.cancel()
        await asyncio.gather(sampler, return_exceptions=True)
        await publisher.aclose()
        proxy_server.close()
        await proxy_server.wait_closed()
        await proxy.close()
        log.close()



async def pool_burst_lab(args):
    """Real repository snapshot queries, not a full HTTP SSE benchmark."""
    from uuid import uuid4
    from redis.exceptions import MaxConnectionsError
    from market_http.market_subscription import MarketSubscription
    from market_http.repositories.orderbooks import current_orderbooks, orderbook_key
    from market_http.settings import Settings
    from market_http.valkey import connect_valkey

    # Both cases use identical synthetic data and the same added reply delay.
    # Each uses a fresh pool with the app's original default configuration.
    code = f"pool-lab-{uuid4().hex}"
    key = orderbook_key(code)
    payload = {"code": code, "asks": [{"price": 100, "qty": 1}],
               "bids": [{"price": 99, "qty": 1}],
               "timestamp": datetime.now(UTC).isoformat()}
    publisher = Redis(host="127.0.0.1", port=args.valkey_port, decode_responses=True)
    proxy = Proxy(args.valkey_port, reply_delay=.05)
    server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
    result = {"redis_py": redis.__version__, "requests_per_case": 900,
              "reply_delay_s": .05, "cases": [], "status": "failed"}

    async def case(limit):
        settings = Settings(questdb_conf="unused", postgres_dsn="unused",
                            valkey_host="127.0.0.1",
                            valkey_port=server.sockets[0].getsockname()[1],
                            valkey_auth_mode="none", valkey_tls=False,
                            valkey_max_connections=None)
        client = connect_valkey(settings)
        pool = client.connection_pool
        subscription = MarketSubscription(client)
        sem = asyncio.Semaphore(limit) if limit else None
        peak = 0

        async def sample():
            nonlocal peak
            while True:
                peak = max(peak, len(pool._in_use_connections))
                await asyncio.sleep(.005)

        async def snapshot():
            try:
                rows = await current_orderbooks(client, [code])
                assert len(rows) == 1 and rows[0].code == code
                assert rows[0].asks[0].price == 100 and rows[0].bids[0].price == 99
                return "ok"
            except MaxConnectionsError:
                return "MaxConnectionsError"

        async def request():
            if sem is None:
                return await snapshot()
            async with sem:
                return await snapshot()

        try:
            assert pool.max_connections == 100, pool.max_connections
            async with subscription.run():
                assert len(pool._in_use_connections) == 1
                sampler = asyncio.create_task(sample())
                start = time.monotonic()
                try:
                    outcomes = Counter(await asyncio.wait_for(
                        asyncio.gather(*(request() for _ in range(900))), timeout=90))
                finally:
                    sampler.cancel()
                    await asyncio.gather(sampler, return_exceptions=True)
                row = {"concurrency_limit": limit, "max_connections": pool.max_connections,
                       "ok": outcomes["ok"], "max_connections_errors": outcomes["MaxConnectionsError"],
                       "sampled_peak_in_use": peak, "in_use_after": len(pool._in_use_connections),
                       "available_after": len(pool._available_connections),
                       "elapsed_s": round(time.monotonic() - start, 3)}
                result["cases"].append(row)
                print("POOL_BURST", json.dumps(row), flush=True)
                assert sum(outcomes.values()) == 900
                assert row["in_use_after"] == 1, row
        finally:
            await client.aclose()

    try:
        await publisher.set(key, json.dumps(payload), ex=300)
        await case(None)
        assert result["cases"][0]["max_connections_errors"] > 0, result
        await case(32)
        assert result["cases"][1]["ok"] == 900, result
        assert result["cases"][1]["sampled_peak_in_use"] <= 33, result
        result["status"] = "passed"
    finally:
        out = Path(args.results).resolve()
        out.mkdir(parents=True, exist_ok=True)
        (out / "pool-burst.json").write_text(json.dumps(result, indent=2))
        print("POOL_BURST_SUMMARY", json.dumps(result), flush=True)
        await publisher.delete(key)
        await publisher.aclose()
        server.close()
        await server.wait_closed()
        await proxy.close()


async def run_suite(args):
    if args.smoke:
        await pool_burst_lab(args)
    await run(args)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--server", action="store_true")
    parser.add_argument("--valkey-port", type=int, default=6379)
    parser.add_argument("--proxy-port", type=int)
    parser.add_argument("--http-port", type=int)
    parser.add_argument("--metrics-port", type=int)
    parser.add_argument("--clients", type=int, default=900)
    parser.add_argument("--results", default="p2-results")
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    args.outages = [(2, "reject")] if args.smoke else [(10, "reject"), (60, "blackhole"), (10, "reject")]
    if args.server:
        serve(args)
    else:
        asyncio.run(run_suite(args))
