"""Independently recount raw JSONL; export compact body-hash evidence, never source/WAL."""
import argparse
import collections
import gzip
import hashlib
import json
import re
import shutil
from pathlib import Path


def read_rows(path):
    with gzip.open(path,'rt') as f:
        for line in f:
            yield json.loads(line)


def event_id(line):
    if line.startswith('{'):
        return json.loads(line)['event_id']
    return re.search(r'(?:^| )event_id=([^ ]+)',line).group(1)


def hash_body(line):
    return hashlib.sha256(line.encode()).hexdigest()


def write_json(path,value):
    path.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n')


def metric_value(line):
    return float(line.rsplit(' ',1)[-1])


def recount(run,out):
    out.mkdir()
    wanted,rejected={},{}
    with gzip.open(out/'input-index.jsonl.gz','wt',compresslevel=6) as target:
        for path in sorted((run/'ledger').glob('*.jsonl.gz')):
            for row in read_rows(path):
                index={key:row[key] for key in ('event_id','source','phase','created_ns')}
                index.update(body_sha256=hash_body(row['line']),body_bytes=len(row['line'].encode()),
                             included=not row['source'].startswith('excluded-'))
                collection=wanted if index['included'] else rejected
                if index['event_id'] in collection:
                    raise ValueError('duplicate input ID')
                collection[index['event_id']]=index
                target.write(json.dumps(index,separators=(',',':'))+'\n')
    counts=collections.Counter()
    changed,unexpected,wrong_service=[],[],[]
    if not wanted:
        raise ValueError('empty input')
    query=run/'final-query.jsonl.gz'
    if not query.exists():
        return dict(run_id=run.name,completed=False,expected_unique=len(wanted),reason='no complete final query')
    with gzip.open(out/'query-index.jsonl.gz','wt',compresslevel=6) as target:
        for row in read_rows(query):
            key=event_id(row['line'])
            body_hash=hash_body(row['line'])
            counts[key]+=1
            index=dict(event_id=key,timestamp=row['timestamp'],labels=row['labels'],
                       body_sha256=body_hash,body_bytes=len(row['line'].encode()))
            target.write(json.dumps(index,separators=(',',':'))+'\n')
            if key not in wanted:
                unexpected.append(key)
            elif body_hash!=wanted[key]['body_sha256']:
                changed.append(key)
            elif row['labels'].get('service_name')!=wanted[key]['source']:
                wrong_service.append(key)
    phases={}
    for phase in {r['phase'] for r in wanted.values()}:
        keys={k for k,v in wanted.items() if v['phase']==phase}
        phases[phase]=dict(expected_unique=len(keys),received_unique=sum(k in counts for k in keys),
                          duplicate_rows=sum(max(0,counts[k]-1) for k in keys))
    samples=json.loads((run/'samples.json').read_text())
    metrics={}
    for sample in samples:
        for name,lines in sample['collectors'].items():
            suffix=name[len(run.name)+1:]
            m=metrics.setdefault(suffix,dict(rss_max_bytes=0,retries_max=0,http429_max=0,dropped_entries_max=0,
                                             storage_logical_max=0,storage_allocated_max=0))
            for line in lines:
                value=metric_value(line)
                if line.startswith('process_resident_memory_bytes '):m['rss_max_bytes']=max(m['rss_max_bytes'],value)
                if line.startswith('loki_write_batch_retries_total{'):m['retries_max']=max(m['retries_max'],value)
                if line.startswith('loki_write_request_duration_seconds_count{') and 'status_code="429"' in line:
                    m['http429_max']=max(m['http429_max'],value)
            drops=sum(metric_value(line) for line in lines if line.startswith('loki_write_dropped_entries_total{'))
            m['dropped_entries_max']=max(m['dropped_entries_max'],drops)
            storage=sample['disk'][suffix]
            m['storage_logical_max']=max(m['storage_logical_max'],storage['logical'])
            m['storage_allocated_max']=max(m['storage_allocated_max'],storage['allocated'])
    result=dict(run_id=run.name,completed=True,expected_unique=len(wanted),received_unique=len(set(wanted)&set(counts)),
                missing_ids=sorted(set(wanted)-set(counts)),unexpected_ids=sorted(set(unexpected)),
                changed_ids=sorted(set(changed)),wrong_service_ids=sorted(set(wrong_service)),
                excluded_generated=len(rejected),excluded_leaks=sorted(set(rejected)&set(counts)),
                duplicate_rows=sum(n-1 for n in counts.values()),duplicate_ids=sum(n>1 for n in counts.values()),
                by_phase=phases,collector_metrics=metrics,observed_samples=len(samples))
    source=json.loads((run/'summary.json').read_text())
    for key in ('expected_unique','received_unique','missing_ids','duplicate_rows','excluded_generated','excluded_leaks','changed_ids'):
        if result[key]!=source[key]:
            raise ValueError(f'independent recount differs: {key}')
    result['phase_results']=source['phases']
    result['all_generated_received_unchanged']=not(result['missing_ids'] or result['changed_ids'] or result['unexpected_ids'] or result['wrong_service_ids'])
    result['zero_duplicates']=result['duplicate_rows']==0
    write_json(out/'independent-recount.json',result)
    return result


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--artifacts',type=Path,required=True)
    parser.add_argument('--out',type=Path,required=True)
    parser.add_argument('--groups',default='final-measurement,recheck')
    args=parser.parse_args()
    args.out.mkdir(parents=True,exist_ok=False)
    results=[]
    manifests=[]
    for group in args.groups.split(','):
        folder=args.artifacts/group
        manifest=json.loads((folder/'manifest.json').read_text())
        manifests.append(dict(group=group,manifest=manifest))
        for run in sorted(folder.glob('ss-log13-*')):
            destination=args.out/run.name
            result=recount(run,destination)
            for f in run.glob('*.json'):
                shutil.copyfile(f,destination/f.name)
            result['group']=group
            results.append(result)
    write_json(args.out/'manifests.json',manifests)
    # Preparation failures remain explicit and excluded from final repetitions.
    preparation=[]
    for group in ('pilot','measurement'):
        folder=args.artifacts/group
        for run in sorted(folder.glob('ss-log13-*')):
            item=dict(group=group,run_id=run.name)
            for name in ('failure.json','summary.json','cleanup.json'):
                if (run/name).exists():item[name]=json.loads((run/name).read_text())
            if (run/'loki-logs.json').exists():
                logs=json.loads((run/'loki-logs.json').read_text())
                lines=(logs['stdout']+logs['stderr']).splitlines()
                item['diagnostics']=[l for l in lines if 'ResourceExhausted' in l or 'ingestion rate limit exceeded' in l][:20]
            preparation.append(item)
    write_json(args.out/'preparation.json',preparation)
    write_json(args.out/'aggregate.json',dict(runs=results,totals=dict(
        expected=sum(r['expected_unique'] for r in results),received=sum(r.get('received_unique',0) for r in results),
        duplicate_rows=sum(r.get('duplicate_rows',0) for r in results)),
        evidence='input/query gzip JSONL indices retain event ID, timestamps, labels, body length and SHA256; raw payloads stay in local artifacts',
        analyzer_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()))
    checksums={str(p.relative_to(args.out)):hashlib.sha256(p.read_bytes()).hexdigest()
               for p in args.out.rglob('*') if p.is_file()}
    write_json(args.out/'checksums.json',checksums)
    print(json.dumps(dict(run_count=len(results),expected=sum(r['expected_unique'] for r in results),
                          received=sum(r.get('received_unique',0) for r in results),
                          duplicate_rows=sum(r.get('duplicate_rows',0) for r in results),files=len(checksums))))


if __name__=='__main__':
    main()
