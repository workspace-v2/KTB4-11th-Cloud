"""Run on lab CP1 with explicit kubeconfig and private root-only inputs."""
import argparse
import base64
import json
import os
from pathlib import Path
import subprocess
import workloads

K=['kubectl','--kubeconfig=/etc/kubernetes/admin.conf']
ROOT=Path('/etc/stockspoon-lab/runtime')

def run(args,data=None,optional=False):
 p=subprocess.run(args,input=data,capture_output=True,timeout=600)
 if p.returncode and not optional:raise RuntimeError(f'{args[0]} failed ({p.returncode}); inspect private guest evidence')
 return p

def apply(items,dry=False):
 cmd=K+['apply']+(['--dry-run=server'] if dry else [])+['-f','-']
 run(cmd,json.dumps({'apiVersion':'v1','kind':'List','items':items}).encode())

def main():
 p=argparse.ArgumentParser();p.add_argument('action',choices=['schema','deploy']);a=p.parse_args();os.umask(0o077)
 identity=json.loads(Path('/etc/stockspoon-lab/identity.json').read_text())
 if os.geteuid()!=0 or identity['role']!='control' or not identity['name'].endswith('-cp-1'):raise RuntimeError('Lab CP1 only')
 for path in [ROOT/'config.json',ROOT/'secrets.json']:
  if path.stat().st_mode&0o077:raise RuntimeError('Private runtime inputs required')
 cfg=json.loads((ROOT/'config.json').read_text());credentials=json.loads((ROOT/'secrets.json').read_text())
 nodes=json.loads(run(K+['get','nodes','-o','json']).stdout)['items']
 if len(nodes)!=6 or not all(any(c['type']=='Ready' and c['status']=='True' for c in n['status']['conditions']) for n in nodes):raise RuntimeError('Require six Ready lab nodes')
 if a.action=='schema' and (ROOT/'schema-complete').exists():raise RuntimeError('Schema already initialized; never recreate')
 if a.action=='deploy' and not (ROOT/'schema-complete').exists():raise RuntimeError('Explicit new-DB schema stage required')
 ns=run(K+['get','namespace',workloads.NAMESPACE,'-o','json'],optional=True)
 label={'app.kubernetes.io/part-of':'stockspoon-lab'}
 if ns.returncode==0:
  if json.loads(ns.stdout)['metadata'].get('labels',{}).get('app.kubernetes.io/part-of')!='stockspoon-lab':raise RuntimeError('Existing unrelated namespace')
 else:apply([{'apiVersion':'v1','kind':'Namespace','metadata':{'name':workloads.NAMESPACE,'labels':label}}])
 registry=cfg['backend'].split('/')[0]
 account=json.loads(run(['aws','sts','get-caller-identity','--output','json']).stdout)['Account']
 if registry!=account+'.dkr.ecr.ap-northeast-2.amazonaws.com' or cfg['market'].split('/')[0]!=registry:raise RuntimeError('Lab registry account mismatch')
 password=run(['aws','ecr','get-login-password','--region','ap-northeast-2']).stdout.decode().strip()
 auth=base64.b64encode(('AWS:'+password).encode()).decode()
 dockercfg=json.dumps({'auths':{registry:{'auth':auth}}})
 apply([{'apiVersion':'v1','kind':'Secret','metadata':workloads.metadata('ecr-pull'),'type':'kubernetes.io/dockerconfigjson','stringData':{'.dockerconfigjson':dockercfg}}])
 docs=workloads.resources(cfg,credentials,schema=a.action=='schema')
 docs[0]['metadata']['labels']=label
 apply(docs,dry=True);apply(docs)
 names=['backend-schema'] if a.action=='schema' else ['backend','market','gateway']
 for name in names:run(K+['rollout','status','deployment/'+name,'-n',workloads.NAMESPACE,'--timeout=300s'])
 if a.action=='schema':
  run(K+['delete','deployment','backend-schema','-n',workloads.NAMESPACE,'--wait=true','--timeout=120s'])
  (ROOT/'schema-complete').write_text('Schema initialized once on disposable lab DB\n')
 print(json.dumps({'action':a.action,'ready_deployments':names,'server_dry_run':True,'namespace':workloads.NAMESPACE,'ecr_token_lifetime_hours':12}))
if __name__=='__main__':main()
