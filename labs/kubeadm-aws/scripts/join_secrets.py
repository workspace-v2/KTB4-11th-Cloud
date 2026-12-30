#!/usr/bin/env python3
"""Role-separated, short-lived SSM transfer. No secret in command argv or logs."""
import argparse
from datetime import datetime, timezone, timedelta
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


def parameter(prefix, role):
    if prefix != 'stockspoon-lab25' or role not in ('control','worker'):
        raise ValueError('Unreviewed namespace or role')
    return f'/{prefix}/join/{role}'


def validate_envelope(data, role, expected_endpoint, now=None):
    current=now or datetime.now(timezone.utc)
    expires=datetime.fromisoformat(data['expires_at'])
    if data['role']!=role or data['bundle']['endpoint']!=expected_endpoint:
        raise ValueError('Role or reviewed endpoint mismatch')
    if not current < expires <= current+timedelta(minutes=30):
        raise ValueError('Expired or excessive bootstrap lifetime')
    bundle=data['bundle']
    if role=='worker' and 'certificate_key' in bundle:
        raise ValueError('Worker envelope must never carry a CP key')
    if role=='control' and not re.fullmatch('[a-f0-9]{64}',bundle.get('certificate_key','')):
        raise ValueError('Control-plane key missing')
    return bundle


def aws(service, operation, request):
    with tempfile.TemporaryDirectory(prefix='stockspoon-request-') as directory:
        request_path=Path(directory)/'request.json'
        fd=os.open(request_path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'w') as stream:json.dump(request,stream)
        result=subprocess.run(['aws','--region','ap-northeast-2',service,operation,'--cli-input-json','file://'+str(request_path),'--output','json','--no-cli-pager'],capture_output=True,timeout=60)
    if result.returncode:
        raise RuntimeError('AWS operation failed; raw responses are not printed because they may contain credentials')
    return json.loads(result.stdout)


def main():
    parser=argparse.ArgumentParser();parser.add_argument('action',choices=['publish','consume','purge']);parser.add_argument('--endpoint',required=True);parser.add_argument('--bundle',type=Path,default=Path('/run/lab-join.json'));parser.add_argument('--execute',action='store_true');args=parser.parse_args()
    if not args.execute:raise SystemExit('No operations performed: explicit --execute is required after approval')
    if os.geteuid()!=0:raise SystemExit('Run only as root in the approved lab guest')
    os.umask(0o077)
    identity=json.loads(Path('/etc/stockspoon-lab/identity.json').read_text());role=identity['role'];name=identity['name'];prefix='stockspoon-lab25'
    if not name.startswith(prefix+'-') or role not in ('control','worker'):raise ValueError('Unreviewed guest')
    if args.action=='publish':
        if role!='control' or not name.endswith('-cp-1'):raise ValueError('Only the first initialized CP publishes')
        if args.bundle.stat().st_mode&0o077:raise ValueError('Bundle permissions must be private')
        bundle=json.loads(args.bundle.read_text());expires=bundle['expires_at']
        records={r:{'role':r,'expires_at':expires,'bundle':{k:v for k,v in bundle.items() if r=='control' or k!='certificate_key'}} for r in ('control','worker')}
        for r,envelope in records.items():validate_envelope(envelope,r,args.endpoint)
        # Overwrite is intentionally false. Partial publish must be purged before retry.
        for r,envelope in records.items():
            aws('ssm','put-parameter',{'Name':parameter(prefix,r),'Type':'SecureString','KeyId':f'alias/{prefix}-join','Value':json.dumps(envelope),'Tier':'Standard','Overwrite':False})
        print('Published two role-separated encrypted envelopes; values not logged')
    elif args.action=='consume':
        value=aws('ssm','get-parameter',{'Name':parameter(prefix,role),'WithDecryption':True})['Parameter']
        if value['Type']!='SecureString':raise ValueError('Expected encrypted parameter')
        bundle=validate_envelope(json.loads(value['Value']),role,args.endpoint)
        path=Path('/run/lab-consumer-join.json');fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'w') as stream:json.dump(bundle,stream)
        try:
            p=subprocess.run(['/usr/bin/python3','/usr/local/lib/stockspoon-lab/cluster.py','join','--bundle',str(path)],capture_output=True,timeout=900)
            if p.returncode:raise RuntimeError('Join failed; credential output suppressed')
        finally:path.unlink(missing_ok=True)
        print('Joined using only this role’s envelope')
    else:
        if role!='control':raise ValueError('Worker cannot delete bootstrap envelopes')
        names=[parameter(prefix,r) for r in ('control','worker')]
        response=aws('ssm','delete-parameters',{'Names':names})
        if response.get('InvalidParameters'):raise RuntimeError('Cleanup incomplete; inspect parameter names, not values')
        print('Removed encrypted envelopes; separately revoke kubeadm token/upload certificate Secret')


if __name__=='__main__':main()
