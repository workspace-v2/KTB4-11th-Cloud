import importlib.util
from pathlib import Path
import unittest
p=Path(__file__).resolve().parents[1]/'scripts/workloads.py'
s=importlib.util.spec_from_file_location('workloads',p);m=importlib.util.module_from_spec(s);s.loader.exec_module(m)
class WorkloadContracts(unittest.TestCase):
 def setUp(self):
  self.c={'data_ip':'10.240.1.10',**{k:'example.invalid/'+k+'@sha256:'+'a'*64 for k in ['backend','market','gateway']}}
  self.secret={'database':'a'*32,'jwt':'b'*64}
 def test_normal_apps_cannot_recreate_schema(self):
  docs=m.resources(self.c,self.secret);deploy=[x for x in docs if x['kind']=='Deployment']
  self.assertEqual(len(deploy),3)
  for x in deploy:
   p=x['spec']['template']['spec'];self.assertEqual(x['spec']['replicas'],2)
   self.assertFalse(p['automountServiceAccountToken']);self.assertNotIn('env',p['containers'][0])
  be=next(x for x in docs if x['kind']=='Secret' and x['metadata']['name']=='backend-env')
  self.assertEqual(be['stringData']['JPA_DDL_AUTO'],'none')
 def test_bootstrap_is_explicit_and_single_replica(self):
  d=m.resources(self.c,self.secret,schema=True)[-1]
  self.assertEqual(d['metadata']['name'],'backend-schema');self.assertEqual(d['spec']['replicas'],1)
  self.assertEqual(d['spec']['template']['spec']['containers'][0]['env'][0]['value'],'create')
 def test_rejects_mutable_images_and_public_data_host(self):
  with self.assertRaises(ValueError):m.resources(dict(self.c,backend='example:latest'),self.secret)
  with self.assertRaises(ValueError):m.resources(dict(self.c,data_ip='8.8.8.8'),self.secret)
 def test_gateway_sse_and_node_port(self):
  docs=m.resources(self.c,self.secret)
  gateway=next(x for x in docs if x['kind']=='ConfigMap')
  self.assertIn('proxy_buffering off',gateway['data']['nginx.conf'])
  self.assertEqual(next(x for x in docs if x['kind']=='Service' and x['metadata']['name']=='gateway')['spec']['ports'][0]['nodePort'],32080)
if __name__=='__main__':unittest.main()
