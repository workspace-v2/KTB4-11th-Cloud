import copy
from datetime import datetime, timezone, timedelta
import importlib.util
from pathlib import Path
import unittest

p=Path(__file__).resolve().parents[1]/'scripts/review_plan.py'
s=importlib.util.spec_from_file_location('review',p);m=importlib.util.module_from_spec(s);s.loader.exec_module(m)


class PlanReview(unittest.TestCase):
    def setUp(self):
        self.now=datetime(2030,1,1,tzinfo=timezone.utc)
        changes=[]
        for name in ['cp-1','cp-2','cp-3','worker-1','worker-2','worker-3','data']:
            changes.append({'mode':'managed','type':'aws_instance','name':'node','index':name,'change':{'actions':['create'],'after':{'instance_type':'t4g.medium' if name.startswith('cp-') else 't4g.large','metadata_options':[{'http_tokens':'required'}],'root_block_device':[{'encrypted':True}]}}})
        changes += [{'mode':'managed','type':t,'name':n,'change':{'actions':['create'],'after':a}} for t,n,a in [('aws_vpc','lab',{}),*[( 'aws_subnet',str(i),{}) for i in range(3)]]]
        changes += [{'mode':'managed','type':t,'name':n,'change':{'actions':['create'],'after':a}} for t,n,a in [('aws_lb','api',{'internal':True}),('aws_lb','app',{'internal':False}),('aws_lb_target_group','api',{'preserve_client_ip':'false'}),('aws_lb_target_group','app',{})]]
        self.plan={'resource_changes':changes,'variables':{k:{'value':v} for k,v in {'expires_at':(self.now+timedelta(hours=23)).isoformat(),'expected_account_id':'123456789012','availability_zones':['a','b','c'],'certificate_arn':None,'client_cidrs':[]}.items()}}

    def test_masks_account_and_accepts_initial_create(self):
        result=m.review(self.plan,self.now)
        self.assertEqual(result['account_suffix'],'9012');self.assertNotIn('123456789012',str(result));self.assertFalse(result['apply_authorized'])

    def test_rejects_replacement(self):
        self.plan['resource_changes'][0]['change']['actions']=['delete','create']
        with self.assertRaises(ValueError):m.review(self.plan,self.now)

    def test_rejects_open_ingress(self):
        self.plan['resource_changes'].append({'mode':'managed','type':'aws_vpc_security_group_ingress_rule','name':'bad','change':{'actions':['create'],'after':{'cidr_ipv4':'0.0.0.0/0','from_port':22,'to_port':22}}})
        with self.assertRaises(ValueError):m.review(self.plan,self.now)

    def test_rejects_expired_plan(self):
        with self.assertRaises(ValueError):m.review(self.plan,self.now+timedelta(days=2))

    def test_rejects_extra_instance(self):
        r=copy.deepcopy(self.plan['resource_changes'][0]);r['index']='unexpected';self.plan['resource_changes'].append(r)
        with self.assertRaises(ValueError):m.review(self.plan,self.now)


class PlanReviewRejectsUnsupported(unittest.TestCase):
    setUp = PlanReview.setUp
    def test_rejects_api_ip_preservation(self):
        next(r for r in self.plan['resource_changes'] if r['type']=='aws_lb_target_group' and r['name']=='api')['change']['after']['preserve_client_ip']='true'
        with self.assertRaises(ValueError):m.review(self.plan,self.now)

    def test_rejects_unreviewed_identity_resource(self):
        self.plan['resource_changes'].append({'mode':'managed','type':'aws_iam_user','name':'unreviewed','change':{'actions':['create'],'after':{}}})
        with self.assertRaises(ValueError):m.review(self.plan,self.now)


class PinnedResume(unittest.TestCase):
    setUp = PlanReview.setUp
    def partial(self):
        row = next(r for r in self.plan['resource_changes'] if r['type']=='aws_vpc')
        row['address']='aws_vpc.lab'
        attrs={'id':'vpc-synthetic','tags_all':{'Project':'stockspoon-lab25'}}
        row['change']={'actions':['no-op'],'before':copy.deepcopy(attrs),'after':copy.deepcopy(attrs)}
        return row, {'aws_vpc.lab':'vpc-synthetic'}
    def test_requires_exact_retained_resource_and_identity(self):
        row, retained=self.partial()
        self.assertEqual(m.review(self.plan,self.now,retained)['retained_noops'],1)
        for expected in ({},{'aws_vpc.lab':'different-id'},{**retained,'aws_subnet.extra':'subnet-synthetic'}):
            with self.assertRaises(ValueError):m.review(self.plan,self.now,expected)
    def test_resume_never_allows_updates_or_changed_noop(self):
        row, retained=self.partial()
        row['change']['after']['id']='changed'
        with self.assertRaises(ValueError):m.review(self.plan,self.now,retained)
        row['change']['actions']=['update']
        with self.assertRaises(ValueError):m.review(self.plan,self.now,retained)
    def test_snapshot_hash_and_ownership_must_match(self):
        import json,hashlib
        state={'resources':[{'mode':'managed','type':'aws_vpc','name':'lab','instances':[{'attributes':{'id':'vpc-synthetic','tags_all':{'Project':'stockspoon-lab25'}}}]}]}
        raw=json.dumps(state).encode();digest=hashlib.sha256(raw).hexdigest()
        self.assertEqual(m.pinned_state(raw,digest,'123456789012'),{'aws_vpc.lab':'vpc-synthetic'})
        with self.assertRaises(ValueError):m.pinned_state(raw,'0'*64,'123456789012')
        state['resources'][0]['instances'][0]['attributes']['tags_all']['Project']='production'
        raw=json.dumps(state).encode()
        with self.assertRaises(ValueError):m.pinned_state(raw,hashlib.sha256(raw).hexdigest(),'123456789012')


class BootstrapRecovery(unittest.TestCase):
    def test_only_pinned_original_payload_is_retained(self):
        import base64,gzip,hashlib,json
        value=base64.b64encode(gzip.compress(b'#!/bin/bash\necho synthetic\n')).decode()
        state={'resources':[{'mode':'managed','type':'aws_instance','name':'node','instances':[{'index_key':'cp-1','attributes':{'id':'i-synthetic','tags_all':{'Project':'stockspoon-lab25'},'user_data_base64':value}}]}]}
        raw=json.dumps(state).encode();digest=hashlib.sha256(raw).hexdigest()
        self.assertEqual(m.pinned_bootstrap(raw,digest,'123456789012'),{'cp-1':value})
        with self.assertRaises(ValueError):m.pinned_bootstrap(raw,'0'*64,'123456789012')
        state['resources'][0]['instances'][0]['attributes']['user_data_base64']='not-gzip'
        raw=json.dumps(state).encode()
        with self.assertRaises(ValueError):m.pinned_bootstrap(raw,hashlib.sha256(raw).hexdigest(),'123456789012')
