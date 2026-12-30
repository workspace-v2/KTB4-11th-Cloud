import json
import os
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ready")

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        records = []
        source = os.environ["SOURCE"]
        for sequence in range(request["count"]):
            created_ns = time.time_ns()
            event_id = f'{request["run_id"]}-{source}-{request["phase"]}-{sequence:04d}'
            timestamp = datetime.now(UTC).isoformat(timespec="milliseconds")
            fields = {
                "timestamp": timestamp,
                "level": "INFO",
                "service_name": source,
                "logger": "synthetic.baseline",
                "message": "log_baseline",
                "run_id": request["run_id"],
                "event_id": event_id,
                "phase": request["phase"],
                "sequence": sequence,
                "created_ns": created_ns,
            }
            if os.environ["FORMAT"] == "json":
                line = json.dumps(fields, separators=(",", ":"))
            else:
                line = (
                    f"{timestamp} INFO requestId={event_id} synthetic.baseline - "
                    f'event=log_baseline run_id={request["run_id"]} '
                    f'event_id={event_id} phase={request["phase"]} '
                    f"sequence={sequence} created_ns={created_ns}"
                )
            print(line, flush=True)
            records.append({"event_id": event_id, "source": source,
                            "phase": request["phase"], "created_ns": created_ns,
                            "line": line})
            time.sleep(request.get("interval", 0.01))
        payload = json.dumps({"records": records}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


HTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
