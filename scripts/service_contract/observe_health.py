"""In-process contract observation using the AI repo's existing fake PubSub."""
import argparse
import asyncio
import json
import runpy
from pathlib import Path

from fastapi.testclient import TestClient
from market_http.app import create_app
from redis.exceptions import ConnectionError as RedisConnectionError


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--ai", type=Path, required=True)
    args = parser.parse_args()
    fixtures = runpy.run_path(str(args.ai / "services/market-http/tests/test_market_subscription.py"))
    valkey = fixtures["FakeValkey"]()

    async def wait_for_unacknowledged_reconnect():
        async with asyncio.timeout(5):
            while len(valkey.pubsubs) < 2:
                await asyncio.sleep(.02)
            await valkey.pubsubs[1].subscribed.wait()
        assert not valkey.pubsubs[1].acknowledge

    with TestClient(create_app(valkey, "unused")) as client:
        before = client.get("/health")
        valkey.acknowledge = False
        client.portal.call(valkey.pubsubs[0].messages.put, RedisConnectionError("synthetic contract observation"))
        client.portal.call(wait_for_unacknowledged_reconnect)
        during = client.get("/health")
        assert before.status_code == during.status_code == 200
        assert during.json() == {"status": "ok"}
    assert all(pubsub.closed for pubsub in valkey.pubsubs)
    print(json.dumps({"kind": "in_process_fake_pubsub", "before_status": before.status_code,
                      "reconnect_without_ack_status": during.status_code,
                      "health_body": during.json(), "cleanup_closed": True,
                      "actual_redis_network_test": False}))


if __name__ == "__main__":
    main()
