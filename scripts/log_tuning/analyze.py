"""Independent recount plus quota comparison; reuse the issue #13 evidence exporter."""
import argparse
import hashlib
import importlib.util
import json
import shutil
import statistics
from pathlib import Path

PARENT=Path(__file__).resolve().parents[1]/'log_capacity/analyze.py'
spec=importlib.util.spec_from_file_location('accounting',PARENT)
a=importlib.util.module_from_spec(spec);spec.loader.exec_module(a)


def select_eligible(runs, replacement=None):
    by_id = {r['run_id']: r for r in runs}
    if len(by_id) != len(runs):
        raise ValueError('duplicate run IDs')
    if replacement is None:
        if len(runs) != 6:
            raise ValueError('six runs required without a replacement')
        eligible = list(runs)
    else:
        if len(runs) != 7 or replacement.get('selected_before_execution') is not True:
            raise ValueError('seven runs and preregistered replacement required')
        old = by_id[replacement['excluded_run']]
        new = by_id[replacement['replacement_run']]
        if old is new or old['variant'] != new['variant']:
            raise ValueError('replacement must have the same variant')
        if abs(old['wall_load_end_to_pause_seconds'] - old['full_verify_seconds']) < 1:
            raise ValueError('cannot exclude a clock-consistent run')
        eligible = [r for r in runs if r is not old]
    if any(sum(r['variant'] == variant for r in eligible) != 3 for variant in ('baseline', 'tuned')):
        raise ValueError('three runs per variant required')
    if any(abs(r['wall_load_end_to_pause_seconds'] - r['full_verify_seconds']) >= 1 for r in eligible):
        raise ValueError('clock discrepancy; do not certify comparison')
    return eligible


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--artifacts',type=Path,required=True)
    parser.add_argument('--out',type=Path,required=True);args=parser.parse_args()
    args.out.mkdir(parents=True,exist_ok=False)
    manifest=json.loads((args.artifacts/'manifest.json').read_text())
    replacement=(json.loads((args.artifacts/'replacement.json').read_text())
                 if (args.artifacts/'replacement.json').exists() else None)
    runs=[]
    for path in sorted(args.artifacts.glob('ss-log14-*')):
        dest=args.out/path.name
        r=a.recount(path,dest)
        if not r['completed']:raise RuntimeError('incomplete run: '+path.name)
        variant=json.loads((path/'variant.json').read_text())['variant']
        for p in path.glob('*.json'):shutil.copyfile(p,dest/p.name)
        config=(path/'loki.yaml').read_text()
        assert config==manifest['configs'][variant]
        r['variant']=variant
        events={e['event']:e['at_ns'] for e in json.loads((path/'timeline.json').read_text())}
        r['performance_eligible']=replacement is None or path.name!=replacement['excluded_run']
        r['wall_load_end_to_pause_seconds']=(events['receiver_pause']-events['load-8000_emit_end'])/1e9
        r['pause_seconds']=(events['receiver_resume']-events['receiver_pause'])/1e9
        phase=next(x for x in r['phase_results'] if x['phase']=='load-8000')
        r['load_rate_actual']=sum(x['achieved_rate'] for x in phase['generated'])
        r['full_verify_seconds']=phase['recovery']['observed_seconds']
        observations=json.loads((path/'recovery-load-8000.json').read_text())
        first=next((x for x in observations if x['count']>=96000),None)
        r['first_count_seconds']=None if first is None else (first['at_ns']-events['load-8000_emit_end'])/1e9
        r['http429_total_sample_max']=sum(x['http429_max'] for x in r['collector_metrics'].values())
        r['retry_total_sample_max']=sum(x['retries_max'] for x in r['collector_metrics'].values())
        samples=json.loads((path/'samples.json').read_text())
        before_pause=[s for s in samples if s['at_ns']<events['receiver_pause']]
        # Samples start before they are collected; this is a sampled stage bound, not exact event time.
        r['load429_sample_max']=sum(max([float(line.rsplit(' ',1)[-1])
            for s in before_pause for n,lines in s['collectors'].items() if n.endswith('-'+source)
            for line in lines if line.startswith('loki_write_request_duration_seconds_count{') and 'status_code="429"' in line] or [0])
            for source in ('ecs','ai'))
        r['loki_mem_percent_sample_max']=max(float(row['MemPerc'].rstrip('%')) for s in samples
            for row in s['docker_stats'] if row['Name'].endswith('-loki'))
        runs.append(r)
    eligible=select_eligible(runs,replacement)
    summaries={}
    for variant in ('baseline','tuned'):
        rows=[r for r in eligible if r['variant']==variant]
        summaries[variant]={key:dict(values=[r[key] for r in rows],median=statistics.median(r[key] for r in rows))
            for key in ('full_verify_seconds','first_count_seconds','http429_total_sample_max','load429_sample_max','retry_total_sample_max','loki_mem_percent_sample_max')}
    totals=dict(expected=sum(r['expected_unique'] for r in runs),received=sum(r['received_unique'] for r in runs),
                duplicate_rows=sum(r['duplicate_rows'] for r in runs),excluded=sum(r['excluded_generated'] for r in runs))
    a.write_json(args.out/'aggregate.json',dict(runs=runs,variants=summaries,totals=totals,
        eligible_totals=dict(expected=sum(r['expected_unique'] for r in eligible),received=sum(r['received_unique'] for r in eligible),duplicate_rows=sum(r['duplicate_rows'] for r in eligible)),replacement=replacement,
        analyzer_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        parent_analyzer_sha256=hashlib.sha256(PARENT.read_bytes()).hexdigest()))
    shutil.copyfile(args.artifacts/'manifest.json',args.out/'manifest.json')
    if replacement is not None:
        shutil.copyfile(args.artifacts/'replacement.json',args.out/'replacement.json')
    a.write_json(args.out/'checksums.json',{str(p.relative_to(args.out)):hashlib.sha256(p.read_bytes()).hexdigest()
        for p in args.out.rglob('*') if p.is_file()})
    print(json.dumps(dict(totals=totals,variants=summaries)))


if __name__=='__main__':main()
