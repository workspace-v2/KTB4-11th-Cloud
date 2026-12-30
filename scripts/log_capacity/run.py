"""Issue #13: measure the unchanged Docker/Alloy/Loki path under bounded load."""
import argparse
import collections
import gzip
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BASE = Path(__file__).resolve().parents[1] / 'log_baseline/run.py'
SPEC = importlib.util.spec_from_file_location('baseline', BASE)
b = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(b)
MiB = 1024**2
MONITOR_CODE = '''import json,os
from pathlib import Path
r={}
for p in Path('/observe').iterdir():
 fs=[f for f in p.rglob('*') if f.is_file()]
 r[p.name]={'logical':sum(f.stat().st_size for f in fs),'allocated':sum(f.stat().st_blocks*512 for f in fs)}
s=os.statvfs('/observe/loki');r['vm_free']=s.f_bavail*s.f_frsize
print(json.dumps(r))'''


def write_gzip(path, rows):
    with gzip.open(path, 'wt', compresslevel=1) as output:
        for row in rows:
            output.write(json.dumps(row, separators=(',', ':')) + '\n')


def read_gzip(path):
    with gzip.open(path, 'rt') as source:
        yield from (json.loads(line) for line in source)


def split_query(fetch, start, end, limit=1000):
    """Half-open intervals; filter inclusive-end API responses without losing ties."""
    rows = fetch(start, end, limit)
    if len(rows) >= limit:
        if end - start <= 1:
            raise ValueError('query limit at one timestamp; cannot certify completeness')
        mid = (start + end) // 2
        return split_query(fetch, start, mid, limit) + split_query(fetch, mid, end, limit)
    return [row for row in rows if start <= int(row['timestamp']) < end]


def account(expected, rows):
    result = b.compare(expected, [], rows)
    result['pass'] = result['pass'] and result['duplicate_rows'] == 0
    return result


class Capacity(b.Experiment):
    def __init__(self, out, index, images):
        super().__init__(out, index, images)
        old = self.out
        self.name = self.name.replace('ss-log12-', 'ss-log13-')
        self.out = out / self.name
        old.rename(self.out)
        self.ledger = self.out / 'ledger'
        self.ledger.mkdir()
        self.stop_event = threading.Event()
        self.abort_reason = None
        self.lock = threading.Lock()
        self.high_memory = collections.Counter()
        self.phase_results = []
        self.started_ns -= int(5e9)  # Includes the observed host/VM clock bound.
        self.query_calls = []

    def run_container(self, suffix, image, args, command=()):
        name = f'{self.name}-{suffix}'
        self.containers.append(name)
        args = list(args)
        if suffix in ('backend','market-streamer','excluded-ecs','excluded-ai'):
            mount = f'{BASE.with_name("emitter.py")}:/lab/emitter.py:ro'
            args[args.index(mount)] = f'{Path(__file__).with_name("emitter.py")}:/lab/emitter.py:ro'
            args += ['--memory', '128m', '--memory-swap', '128m', '--cpus', '0.5',
                     '-v', f'{self.ledger}:/ledger']
        elif suffix == 'loki':
            args += ['--cpus', '1', '--memory-swap', '512m']
        elif suffix in ('ecs','ai'):
            args += ['--memory-swap', '512m']
        b.docker('run','-d','--name',name,'--network',self.name,
                 '--label',f'stockspoon.log-capacity={self.name}',
                 '--log-driver','json-file','--log-opt','max-size=64m','--log-opt','max-file=4',
                 *args,image,*command)
        return name

    def setup(self):
        super().setup()
        # Keep all monitoring mounts limited to this run's named volumes/log directories.
        args = ['--memory','128m','--memory-swap','128m','--cpus','0.2',
                '-v',f'{self.out}:/observe/artifacts:ro']
        for source in ('ecs','ai','loki'):
            args += ['-v',f'{self.name}-{source}:/observe/{source}:ro']
        for name in self.containers:
            detail = json.loads(b.docker('inspect',name).stdout)[0]
            suffix = name[len(self.name)+1:]
            args += ['-v',f'{Path(detail["LogPath"]).parent}:/observe/log-{suffix}:ro']
        self.monitor_container = self.run_container('observer',self.images['python'],args,
                                                   ['python','-c','import time;time.sleep(3600)'])
        self.sample_thread = threading.Thread(target=self.monitor,daemon=True)
        self.sample_thread.start()

    def log_query(self, start, end, limit=1000, sample=False, phases=None):
        selector = f'{{cluster="{self.name}"}} |= "{self.name}"'
        if sample:
            selector += ' |~ "-[0-9]{5}00"'
        if phases:
            selector += ' |~ "('+'|'.join(phases)+')"'
        params = urllib.parse.urlencode(dict(query=selector,start=start,end=end,
                                              limit=limit,direction='forward'))
        before = time.time_ns()
        payload = json.loads(b.request(self.loki_url+'/loki/api/v1/query_range?'+params,timeout=8))
        if payload.get('status') != 'success' or payload['data']['resultType'] != 'streams':
            raise ValueError('invalid Loki stream response')
        rows = [dict(timestamp=ts,line=line,labels=stream['stream'])
                for stream in payload['data']['result'] for ts,line in stream['values']]
        self.query_calls.append(dict(start=start,end=end,limit=limit,rows=len(rows),sample=sample,
                                     elapsed_seconds=(time.time_ns()-before)/1e9))
        return rows

    def phase_count(self, phase=None):
        selector = f'{{cluster="{self.name}"}} |= "{self.name}"'
        if phase:
            selector += f' |= "{phase}"'
        params = urllib.parse.urlencode(dict(query=f'sum(count_over_time({selector}[1h]))'))
        payload = json.loads(b.request(self.loki_url+'/loki/api/v1/query?'+params,timeout=8))
        if payload.get('status') != 'success' or payload['data']['resultType'] != 'vector':
            raise ValueError('invalid Loki count response')
        return sum(int(float(x['value'][1])) for x in payload['data']['result'])

    def monitor(self):
        while not self.stop_event.is_set():
            try:
                self.sample_load()
            except Exception as error:
                self.abort_reason = f'monitor failure: {error!r}'
            self.stop_event.wait(3)

    def sample_load(self):
        sample = dict(at_ns=time.time_ns(),paused=self.paused,collectors={})
        stats = b.docker('stats','--no-stream','--format','{{json .}}',*self.containers)
        sample['docker_stats'] = [json.loads(line) for line in stats.stdout.splitlines()]
        for row in sample['docker_stats']:
            name = row['Name']
            self.high_memory[name] = self.high_memory[name]+1 if float(row['MemPerc'].rstrip('%'))>=90 else 0
            if self.high_memory[name]>=2:
                self.abort_reason = f'memory >=90% for two samples: {name}'
        states = json.loads(b.docker('inspect',*self.containers).stdout)
        sample['states'] = {x['Name']: {k:x['State'][k] for k in ('Running','Paused','OOMKilled','ExitCode')}
                            for x in states}
        for name,state in sample['states'].items():
            if state['OOMKilled'] or not state['Running']:
                self.abort_reason = f'container exited/OOM: {name}'
        disk = json.loads(b.docker('exec',self.monitor_container,'python','-c',MONITOR_CODE).stdout)
        sample['disk'] = disk
        if disk['vm_free']<15*1024**3 or shutil.disk_usage(self.out).free<15*1024**3:
            self.abort_reason = 'host/VM free disk <15GiB'
        if any(disk[s]['logical']>256*MiB for s in ('ecs','ai')):
            self.abort_reason = 'collector storage >256MiB'
        if any(v['logical']>400*MiB for k,v in disk.items() if k.startswith('log-')):
            self.abort_reason = 'container log >400MiB'
        if sum(v['logical'] for v in disk.values() if isinstance(v,dict))>1024*MiB:
            self.abort_reason = 'run artifacts/volumes/logs >1GiB'
        for name,url in self.collector_urls.items():
            metrics = b.request(url+'/metrics',timeout=3).decode()
            sample['collectors'][name] = [line for line in metrics.splitlines()
                 if not line.startswith('#') and re.match(
                     r'(?:loki_write_|loki_source_docker_|process_resident_memory_bytes|process_cpu_seconds_total|go_memstats_heap_alloc_bytes)',line)]
        if not self.paused:
            try:
                sample['received_rows'] = self.phase_count()
                rows = split_query(lambda s,e,l:self.log_query(s,e,l,sample=True),
                                   self.started_ns,time.time_ns())
                now = time.time_ns()
                for row in rows:
                    self.first_seen.setdefault(b.event_id(row['line']),now)
            except OSError as error:
                sample['query_error'] = repr(error)
        self.samples.append(sample)
        b.write_json(self.out/'samples.json',self.samples)
        b.write_json(self.out/'first-seen-sampled.json',self.first_seen)
        if self.abort_reason:
            self.mark('safety_abort:'+self.abort_reason)

    def check_abort(self):
        if self.abort_reason:
            for source,spec in self.emitters.items():
                if spec['include']:
                    b.docker('kill',self.name+'-'+source,check=False)
            raise RuntimeError(self.abort_reason)

    def emit_load(self, phase, total_rate, duration, included=True):
        self.mark(phase+'_emit_start')
        specs = [(source,spec) for source,spec in self.emitters.items() if spec['include']==included]
        each = total_rate/len(specs)
        def one(item):
            source,spec=item
            host_before=time.time_ns()
            result=json.loads(b.request(spec['url']+'/emit',dict(run_id=self.name,phase=phase,
                       rate=each,count=int(each*duration),size=1024),timeout=65))
            result['host_before_ns']=host_before
            result['host_after_ns']=time.time_ns()
            result['achieved_rate']=result['count']/result['monotonic_elapsed']
            return result
        with ThreadPoolExecutor(max_workers=len(specs)) as pool:
            futures=[pool.submit(one,item) for item in specs]
            results=[]
            for future in futures:
                while not future.done():
                    self.check_abort()
                    time.sleep(.25)
                results.append(future.result())
        b.write_json(self.out/f'{phase}-generated.json',results)
        self.mark(phase+'_emit_end')
        self.check_abort()
        return results

    def recover(self, phases, expected, max_wait=90):
        start=time.monotonic()
        observations=[]
        while time.monotonic()-start<max_wait:
            self.check_abort()
            count=sum(self.phase_count(phase) for phase in phases)
            observations.append(dict(at_ns=time.time_ns(),count=count))
            b.write_json(self.out/('recovery-'+phases[0]+'.json'),observations)
            if count>=expected:
                inputs=[]
                for path in self.ledger.glob('*.jsonl.gz'):
                    if any(path.name.endswith('-'+phase+'.jsonl.gz') for phase in phases) and not path.name.startswith('excluded-'):
                        inputs.extend(read_gzip(path))
                rows=split_query(lambda s,e,l:self.log_query(s,e,l,phases=phases),
                                 self.started_ns,time.time_ns())
                exact=account(inputs,rows)
                b.write_json(self.out/('recovery-'+phases[0]+'-exact.json'),exact)
                if exact['received_unique']==expected and not exact['changed_ids'] and not exact['unexpected_ids']:
                    return dict(count=count,received_unique=exact['received_unique'],
                                duplicates=exact['duplicate_rows'],
                                observed_seconds=time.monotonic()-start,complete=True)
            time.sleep(2)
        return dict(count=observations[-1]['count'],observed_seconds=time.monotonic()-start,complete=False)

    def run_phase(self, rate, duration):
        phase=f'load-{rate}'
        generated=self.emit_load(phase,rate,duration)
        recovery=self.recover([phase],sum(x['count'] for x in generated))
        result=dict(phase=phase,generated=generated,recovery=recovery)
        self.phase_results.append(result)
        b.write_json(self.out/'phases.json',self.phase_results)
        print(json.dumps(dict(run=self.name,phase=phase,actual_rate=sum(x['achieved_rate'] for x in generated),
                              recovery=recovery)),flush=True)
        if not recovery['complete']:
            raise RuntimeError(f'{phase} recovery deadline reached')

    def execute_load(self, rates, duration, outage):
        self.setup()
        self.emit_load('excluded',20,1,included=False)
        for rate in rates:
            self.run_phase(rate,duration)
        if outage:
            b.docker('pause',self.loki)
            self.paused=True
            self.mark('receiver_pause')
            generated=self.emit_load('outage',2000,15)
            b.docker('unpause',self.loki)
            self.paused=False
            self.mark('receiver_resume')
            # Recovery of old records is observed while new logs continue to arrive.
            recovery_result={}
            def recover_old():
                try:
                    recovery_result.update(self.recover(['outage'],sum(x['count'] for x in generated)))
                except Exception as error:
                    recovery_result.update(complete=False,error=repr(error))
            thread=threading.Thread(target=recover_old)
            thread.start()
            live=self.emit_load('live',1000,20)
            thread.join(timeout=95)
            if thread.is_alive():
                raise RuntimeError('recovery observer did not finish')
            total_recovery=self.recover(['outage','live'],sum(x['count'] for x in generated+live))
            self.phase_results.append(dict(phase='outage-with-live',generated=generated+live,
                                           old_backlog_recovery=recovery_result,recovery=total_recovery))
            b.write_json(self.out/'phases.json',self.phase_results)
        self.stop_monitor()
        self.check_abort()
        return self.finalize()

    def stop_monitor(self):
        self.stop_event.set()
        if hasattr(self,'sample_thread'):
            self.sample_thread.join(timeout=30)
            if self.sample_thread.is_alive():
                raise RuntimeError('monitor did not stop')

    def finalize(self):
        expected,excluded=[],[]
        for path in sorted(self.ledger.glob('*.jsonl.gz')):
            (excluded if path.name.startswith('excluded-') else expected).extend(read_gzip(path))
        rows=split_query(lambda s,e,l:self.log_query(s,e,l),self.started_ns,time.time_ns())
        write_gzip(self.out/'final-query.jsonl.gz',rows)
        result=account(expected,rows)
        rejected={x['event_id'] for x in excluded}
        result['excluded_generated']=len(excluded)
        result['excluded_leaks']=sorted(rejected & {b.event_id(x['line']) for x in rows})
        inputs_by_phase=collections.defaultdict(list)
        rows_by_phase=collections.defaultdict(list)
        phase_by_id={x['event_id']:x['phase'] for x in expected}
        for x in expected:
            inputs_by_phase[x['phase']].append(x)
        for row in rows:
            rows_by_phase[phase_by_id.get(b.event_id(row['line']),'unexpected')].append(row)
        result['by_phase']={phase:account(inputs,rows_by_phase[phase])
                            for phase,inputs in inputs_by_phase.items()}
        # Avoid treating unobserved sampled records as zero latency.
        result['sampled_observation_delay_seconds']={}
        for phase in result['by_phase']:
            subset=[x for x in expected if x['phase']==phase and int(x['event_id'].rsplit('-',1)[-1])%100==0]
            delays=[(self.first_seen[x['event_id']]-x['created_ns'])/1e9 for x in subset if x['event_id'] in self.first_seen]
            result['sampled_observation_delay_seconds'][phase]=dict(expected_samples=len(subset),observed_samples=len(delays),
                p50=b.percentile(delays,.5),p95=b.percentile(delays,.95),p99=b.percentile(delays,.99),
                includes_polling_query_and_clock_offset=True)
        result['pass'] = result['pass'] and not result['excluded_leaks'] and all(
            p['recovery']['complete'] and p.get('old_backlog_recovery',{'complete':True}).get('complete',False)
            for p in self.phase_results)
        result['run_id']=self.name
        result['phases']=self.phase_results
        result['safety_abort']=self.abort_reason
        b.write_json(self.out/'summary.json',result)
        b.write_json(self.out/'query-calls.json',self.query_calls)
        self.mark('complete')
        return result

    def cleanup(self):
        self.stop_monitor()
        # Preserve real component diagnostics before deleting only this run's resources.
        for name in self.collectors if hasattr(self,'collectors') else []:
            result=b.docker('logs',name,check=False)
            b.write_json(self.out/f'{name.rsplit("-",1)[-1]}-logs.json',dict(stdout=result.stdout,stderr=result.stderr))
        if hasattr(self,'loki'):
            result=b.docker('logs',self.loki,check=False)
            b.write_json(self.out/'loki-logs.json',dict(stdout=result.stdout,stderr=result.stderr))
        super().cleanup()


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--out',type=Path,required=True)
    parser.add_argument('--rates',default='200,1000,4000,8000')
    parser.add_argument('--duration',type=int,default=12)
    parser.add_argument('--outage',action='store_true')
    parser.add_argument('--runs',type=int,default=1)
    args=parser.parse_args()
    rates=[int(x) for x in args.rates.split(',')]
    if not all(1<=x<=8000 for x in rates) or not 1<=args.duration<=12 or not 1<=args.runs<=3:
        parser.error('bounded rates<=8000, duration<=12, runs<=3 required')
    out=args.out.resolve()
    out.mkdir(parents=True,exist_ok=False)
    images,details={},{}
    for name,tag in b.TAGS.items():
        detail=json.loads(b.docker('image','inspect',tag).stdout)[0]
        images[name]=detail['RepoDigests'][0]
        details[name]=dict(tag=tag,digest=images[name],image_id=detail['Id'],architecture=detail['Architecture'])
    scripts=[BASE,BASE.with_name('emitter.py'),Path(__file__),Path(__file__).with_name('emitter.py')]
    snapshots=out/'source-snapshot'
    snapshots.mkdir()
    for path in scripts:
        (snapshots/(path.parent.name+'-'+path.name)).write_bytes(path.read_bytes())
    b.write_json(out/'manifest.json',dict(source_sha=subprocess.check_output(['git','rev-parse','HEAD'],cwd=b.ROOT,text=True).strip(),
        source_hashes={k:hashlib.sha256((b.ROOT/v).read_bytes()).hexdigest() for k,v in b.SOURCES.items()},
        scripts={str(p.relative_to(b.ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in scripts},images=details,
        requested=dict(rates=rates,duration=args.duration,outage=args.outage,runs=args.runs),
        loki_config=b.LOKI_CONFIG,engine=b.docker('version','--format','{{.Server.Version}}').stdout.strip(),
        limits=dict(collector_memory_mib=512,collector_cpus=.5,loki_memory_mib=512,loki_cpus=1,
                    generator_memory_mib=128,generator_cpus=.5,disk_run_mib=1024,free_disk_gib=15,
                    collector_storage_mib=256,container_logs_mib=400,memory_abort_percent=90),
        network=dict(driver='bridge',published_bind='127.0.0.1',external_egress_firewall=False,usage_reporting=False)))
    results=[]
    for i in range(args.runs):
        exp=Capacity(out,i,images)
        try:
            summary=exp.execute_load(rates,args.duration,args.outage)
            results.append(summary)
            print(json.dumps(dict(run=exp.name,pass_=summary['pass'],expected=summary['expected_unique'],
                                  received=summary['received_unique'],duplicates=summary['duplicate_rows'])),flush=True)
        except Exception as error:
            failure=dict(run_id=exp.name,error=repr(error),safety_abort=exp.abort_reason)
            b.write_json(exp.out/'failure.json',failure)
            # Keep partial evidence without claiming a successful or complete run.
            try:
                exp.stop_monitor()
                exp.finalize()
            except Exception as final_error:
                failure['finalize_error']=repr(final_error)
                b.write_json(exp.out/'failure.json',failure)
            results.append(failure)
            print(json.dumps(failure),flush=True)
            break
        finally:
            exp.cleanup()
            b.write_json(out/'results.json',results)
    raise SystemExit(0 if all(r.get('pass') for r in results) else 1)


if __name__=='__main__':
    main()
