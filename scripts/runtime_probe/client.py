import base64
import hashlib
import hmac
import http.client
import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime


def token():
    def encode(data):
        return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=")
    now = int(time.time())
    message = encode({"alg": "HS256", "typ": "JWT"}) + b"." + encode({
        "iss": "stockspoon", "sub": "1", "type": "access", "iat": now, "exp": now + 600})
    signature = hmac.new(os.environ["JWT_SECRET"].encode(), message, hashlib.sha256).digest()
    return (message + b"." + base64.urlsafe_b64encode(signature).rstrip(b"=")).decode()


def http(url, authenticated=False):
    headers = {"Cookie": "access_token=" + token()} if authenticated else {}
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=6) as response:
            return {"status": response.status, "body": response.read().decode()}
    except urllib.error.HTTPError as error:
        return {"status": error.code, "body": error.read().decode()}
    except OSError as error:
        return {"status": 0, "error": type(error).__name__}


def redis(*args):
    with socket.create_connection(("valkey", 6379), timeout=3) as connection:
        values = [str(x).encode() for x in args]
        wire = f"*{len(values)}\r\n".encode() + b"".join(
            f"${len(x)}\r\n".encode() + x + b"\r\n" for x in values)
        connection.sendall(wire)
        answer = connection.recv(4096)
        if answer.startswith(b"-"):
            raise RuntimeError("Valkey command failed")


def publish(marker):
    payload = json.dumps({"code": "005930", "asks": [{"price": 70000, "qty": marker}],
                          "bids": [{"price": 69900, "qty": marker}],
                          "timestamp": datetime.now(UTC).isoformat()})
    redis("SET", "orderbook:005930", payload)
    redis("PUBLISH", "market:orderbooks", payload)


def sse(start):
    publish(start)
    def advance():
        time.sleep(.4)
        publish(start + 1)
        time.sleep(.4)
        publish(start + 2)
    worker = threading.Thread(target=advance)
    worker.start()
    values = []
    with urllib.request.urlopen("http://market:8000/orderbooks/stream?codes=005930", timeout=5) as response:
        for line in response:
            if line.startswith(b"data:"):
                data = json.loads(line.split(b":", 1)[1])
                values.append(data["asks"][0]["qty"])
                if start in values and start + 2 in values:
                    break
    worker.join()
    assert values[0] == start and start + 2 in values
    return {"markers": values, "snapshot_then_live": True}


command = json.load(sys.stdin)
if command["op"] == "http":
    result = http(command["url"], command.get("authenticated", False))
elif command["op"] == "long_http":
    print(json.dumps({"request_started": True}), flush=True)
    result = http("http://backend:8080/api/v1/users/me/accounts", True)
elif command["op"] == "sse":
    result = sse(command["start"])
elif command["op"] == "hold_sse":
    publish(command["start"])
    count, ended = 0, False
    try:
        with urllib.request.urlopen("http://market:8000/orderbooks/stream?codes=005930", timeout=20) as response:
            for line in response:
                if line.startswith(b"data:"):
                    count += 1
                    print(json.dumps({"stream_open": True}), flush=True)
        ended = True
    except (OSError, ValueError, http.client.HTTPException):
        ended = True
    result = {"stream_ended": ended, "events_before_end": count}
else:
    raise ValueError("unknown operation")
print(json.dumps(result), flush=True)
