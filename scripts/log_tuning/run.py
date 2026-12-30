"""Issue #14: crossed repeats of Loki quota only; reuse immutable issue #13."""
import argparse
import hashlib
import importlib.util
import json
import subprocess
import time
from pathlib import Path

PARENT=Path(__file__).resolve().parents[1]/'log_capacity/run.py'
spec=importlib.util.spec_from_file_location('capacity',PARENT)
c=importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)
BASE_CONFIG=c.b.LOKI_CONFIG


def config(rate,burst):
    assert BASE_CONFIG.count('ingestion_rate_mb: 4')==1
    assert BASE_CONFIG.count('ingestion_burst_size_mb: 8')==1
    return BASE_CONFIG.replace('ingestion_rate_mb: 4',f'ingestion_rate_mb: {rate}').replace(
        'ingestion_burst_size_mb: 8',f'ingestion_burst_size_mb: {burst}')


class Comparison(c.Capacity):
    def __init__(self,out,index,images,variant):
        super().__init__(out,index,images)
        self.variant=variant
        new_name=self.name.replace('ss-log13-','ss-log14-')
        new_path=out/new_name
        self.out.rename(new_path)
        self.name,self.out=new_name,new_path
        self.ledger=self.out/'ledger'

    def setup(self):
        rate,burst=(4,8) if self.variant=='baseline' else (8,16)
        c.b.LOKI_CONFIG=config(rate,burst)
        c.b.write_json(self.out/'variant.json',dict(variant=self.variant,rate_mib=rate,burst_mib=burst,
                      effective_config_sha256=hashlib.sha256(c.b.LOKI_CONFIG.encode()).hexdigest()))
        super().setup()


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--out',type=Path,required=True)
    args=parser.parse_args()
    out=args.out.resolve();out.mkdir(parents=True,exist_ok=False)
    variants=['baseline','tuned','tuned','baseline','baseline','tuned']
    images,details={},{}
    for name,tag in c.b.TAGS.items():
        d=json.loads(c.b.docker('image','inspect',tag).stdout)[0]
        images[name]=d['RepoDigests'][0]
        details[name]=dict(tag=tag,digest=images[name],id=d['Id'],architecture=d['Architecture'])
    scripts=[c.BASE,c.BASE.with_name('emitter.py'),PARENT,PARENT.with_name('emitter.py'),Path(__file__)]
    snapshots=out/'source-snapshot';snapshots.mkdir()
    for p in scripts:(snapshots/(p.parent.name+'-'+p.name)).write_bytes(p.read_bytes())
    c.b.write_json(out/'manifest.json',dict(source_sha=subprocess.check_output(['git','rev-parse','HEAD'],cwd=c.b.ROOT,text=True).strip(),
        scripts={str(p.relative_to(c.b.ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in scripts},
        source_hashes={v:hashlib.sha256((c.b.ROOT/v).read_bytes()).hexdigest() for v in [*c.b.SOURCES.values(),'monitoring/config/loki.yaml']},
        images=details,variants=variants,configs={v:config(*( (4,8) if v=='baseline' else (8,16))) for v in set(variants)},
        limits=dict(collector_memory_mib=512,collector_cpu=.5,loki_memory_mib=512,loki_cpu=1,
            emitter_memory_mib=128,emitter_cpu=.5),workload=dict(rate=8000,duration=12,outage_rate=2000,outage_duration=15,live_rate=1000,live_duration=20)))
    results=[]
    for index,variant in enumerate(variants):
        exp=Comparison(out,index,images,variant)
        try:
            summary=exp.execute_load([8000],12,True)
            summary['variant']=variant
            c.b.write_json(exp.out/'summary.json',summary)
            results.append(dict(run_id=exp.name,variant=variant,passed=summary['pass'],expected=summary['expected_unique'],received=summary['received_unique']))
            print(json.dumps(results[-1]),flush=True)
            if not summary['pass']:break
        except Exception as error:
            failure=dict(run_id=exp.name,variant=variant,error=repr(error),safety_abort=exp.abort_reason)
            c.b.write_json(exp.out/'failure.json',failure);results.append(failure)
            print(json.dumps(failure),flush=True)
            break
        finally:
            exp.cleanup()
            c.b.write_json(out/'results.json',results)
            c.b.LOKI_CONFIG=BASE_CONFIG
    raise SystemExit(0 if len(results)==6 and all(r.get('passed') for r in results) else 1)


if __name__=='__main__':main()
