"""Bounded, paced synthetic stdout with an independently persisted input ledger."""
import gzip
import hashlib
import json
import os
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path


def make_line(run_id, source, phase, sequence, created_ns, format_, size):
    key = f'{run_id}-{source}-{phase}-{sequence:07d}'
    fields = dict(timestamp=datetime.fromtimestamp(created_ns / 1e9, UTC).isoformat(timespec='milliseconds'),
                  level='INFO', service_name=source, event_id=key, phase=phase,
                  sequence=sequence, created_ns=created_ns)
    if format_ == 'json':
        fields['payload'] = ''
        line = json.dumps(fields, separators=(',', ':'))
        fields['payload'] = hashlib.shake_256(key.encode()).hexdigest(size)[:max(0, size - len(line.encode()))]
        line = json.dumps(fields, separators=(',', ':'))
    else:
        line = (f'{fields["timestamp"]} INFO requestId={key} synthetic.capacity - '
                f'event_id={key} phase={phase} sequence={sequence} created_ns={created_ns} payload=')
        line += hashlib.shake_256(key.encode()).hexdigest(size)[:max(0, size - len(line.encode()))]
    return key, line


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(str(time.time_ns()).encode())

    def do_POST(self):
        spec = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        source, format_ = os.environ['SOURCE'], os.environ['FORMAT']
        count, rate, size = spec['count'], spec['rate'], spec.get('size', 1024)
        if not (0 < count <= 100000 and 0 < rate <= 10000 and 256 <= size <= 2048):
            self.send_error(400)
            return
        ledger = Path('/ledger') / f'{source}-{spec["phase"]}.jsonl.gz'
        start_mono, start_ns = time.monotonic(), time.time_ns()
        nbytes, first_ns, last_ns, max_lateness, emitted = 0, None, None, 0, 0
        with gzip.open(ledger, 'wt', compresslevel=1) as output:
            for i in range(count):
                target = start_mono + i / rate
                delay = target - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                if time.monotonic() - start_mono > 60:
                    break
                max_lateness = max(max_lateness, time.monotonic() - target)
                now = time.time_ns()
                key, line = make_line(spec['run_id'], source, spec['phase'], i, now, format_, size)
                print(line, flush=True)
                output.write(json.dumps(dict(event_id=key, source=source, phase=spec['phase'],
                                             created_ns=now, line=line), separators=(',', ':')) + '\n')
                first_ns = first_ns or now
                last_ns = now
                nbytes += len(line.encode())
                emitted += 1
            else:
                i = count - 1
        end_ns = time.time_ns()
        payload = json.dumps(dict(source=source, phase=spec['phase'], count=emitted,
                                  expected_count=count, target_rate=rate, bytes=nbytes,
                                  first_ns=first_ns, last_ns=last_ns, start_ns=start_ns, end_ns=end_ns,
                                  monotonic_elapsed=time.monotonic()-start_mono,
                                  max_schedule_lateness_seconds=max_lateness,
                                  ledger=ledger.name)).encode()
        self.send_response(200)
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


if __name__ == '__main__':
    HTTPServer(('0.0.0.0', 8080), Handler).serve_forever()
