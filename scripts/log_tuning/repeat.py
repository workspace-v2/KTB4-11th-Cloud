"""Replace one explicitly identified clock anomaly; never silently discard a run."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path

spec = importlib.util.spec_from_file_location('tuning', Path(__file__).with_name('run.py'))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def anomaly(out, run_id):
    if Path(run_id).name != run_id or not run_id.startswith('ss-log14-'):
        raise ValueError('exclude-run must be one run directory name')
    folder = out / run_id
    summary = json.loads((folder / 'summary.json').read_text())
    events = {x['event']: x['at_ns'] for x in json.loads((folder / 'timeline.json').read_text())}
    wall = (events['receiver_pause'] - events['load-8000_emit_end']) / 1e9
    mono = next(p for p in summary['phases'] if p['phase'] == 'load-8000')['recovery']['observed_seconds']
    if abs(wall - mono) < 1:
        raise ValueError('selected run has no >=1 second clock discrepancy')
    return summary['variant'], wall, mono


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--artifacts', type=Path, required=True)
    parser.add_argument('--exclude-run', required=True)
    args = parser.parse_args()
    out = args.artifacts.resolve()
    if (out / 'replacement.json').exists():
        raise ValueError('replacement already registered; preserve the existing study')
    runs = [p for p in out.glob('ss-log14-*') if p.is_dir()]
    if len(runs) != 6:
        raise ValueError('exactly six original runs are required')
    variant, wall, mono = anomaly(out, args.exclude_run)
    manifest = json.loads((out / 'manifest.json').read_text())
    for name, digest in manifest['scripts'].items():
        if hashlib.sha256((m.c.b.ROOT / name).read_bytes()).hexdigest() != digest:
            raise ValueError('core script changed since original runs: ' + name)
    images = {k: v['digest'] for k, v in manifest['images'].items()}
    exp = m.Comparison(out, 6, images, variant)
    plan = dict(excluded_run=args.exclude_run, replacement_run=exp.name,
                reason=f'wall elapsed {wall:.6f}s versus monotonic {mono:.6f}s; cause unverified',
                selected_before_execution=True,
                wrapper_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    m.c.b.write_json(out / 'replacement.json', plan)
    try:
        summary = exp.execute_load([8000], 12, True)
        summary['variant'] = variant
        m.c.b.write_json(exp.out / 'summary.json', summary)
        print(json.dumps(dict(run_id=exp.name, variant=variant, passed=summary['pass'],
                              expected=summary['expected_unique'], received=summary['received_unique'])), flush=True)
    except Exception as error:
        m.c.b.write_json(exp.out / 'failure.json', dict(error=repr(error), safety_abort=exp.abort_reason))
        raise
    finally:
        exp.cleanup()
        m.c.b.LOKI_CONFIG = m.BASE_CONFIG


if __name__ == '__main__':
    main()
