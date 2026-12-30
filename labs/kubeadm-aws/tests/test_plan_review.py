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
