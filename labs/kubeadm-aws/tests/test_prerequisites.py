from datetime import datetime,timezone,timedelta
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

scripts=Path(__file__).resolve().parents[1]/'scripts'
def load(name):
    s=importlib.util.spec_from_file_location(name,scripts/(name+'.py'));m=importlib.util.module_from_spec(s);s.loader.exec_module(m);return m
secret=load('join_secrets');gate=load('execution_gate')


class SecretTransfer(unittest.TestCase):
    def setUp(self):
        self.now=datetime(2030,1,1,tzinfo=timezone.utc);self.endpoint='lab.elb.ap-northeast-2.amazonaws.com:6443'
        self.envelope={'role':'worker','expires_at':(self.now+timedelta(minutes=20)).isoformat(),'bundle':{'endpoint':self.endpoint,'token':'abcdef.0123456789abcdef','ca_hash':'sha256:'+'a'*64}}
    def test_worker_can_consume_own_short_lived_envelope(self):
        self.assertNotIn('certificate_key',secret.validate_envelope(self.envelope,'worker',self.endpoint,self.now))
    def test_rejects_expired_or_other_endpoint(self):
        for now,ep in [(self.now+timedelta(hours=1),self.endpoint),(self.now,'unreviewed')]:
            with self.assertRaises(ValueError):secret.validate_envelope(self.envelope,'worker',ep,now)
    def test_worker_rejects_cp_key_and_role_confusion(self):
        self.envelope['bundle']['certificate_key']='b'*64
        with self.assertRaises(ValueError):secret.validate_envelope(self.envelope,'worker',self.endpoint,self.now)
        with self.assertRaises(ValueError):secret.validate_envelope(self.envelope,'control',self.endpoint,self.now)
    def test_secret_body_uses_private_file_not_argv(self):
        value='synthetic-sensitive-body';seen=[]
        def inspect(args,**kwargs):
            self.assertNotIn(value,str(args));path=Path(args[args.index('--cli-input-json')+1].removeprefix('file://'))
            self.assertEqual(path.stat().st_mode&0o777,0o600)
            self.assertEqual(json.loads(path.read_text())['Value'],value);seen.append(path)
            return subprocess.CompletedProcess(args,0,b'{}',b'')
        with patch.object(secret.subprocess,'run',side_effect=inspect):secret.aws('ssm','put-parameter',{'Value':value})
        self.assertFalse(seen[0].exists())
    def test_namespace_rejection(self):
        with self.assertRaises(ValueError):secret.parameter('production','control')


class ReleaseGate(unittest.TestCase):
    def test_unprotected_environment_fails(self):
        with self.assertRaises(ValueError):gate.protected({}, {})
    def test_main_only_reviewer(self):
        env={'can_admins_bypass':False,'protection_rules':[{'type':'required_reviewers','reviewers':[{'type':'User'}]}],'deployment_branch_policy':{'custom_branch_policies':True}}
        self.assertTrue(gate.protected(env,{'branch_policies':[{'name':'main','type':'branch'}]}))
        with self.assertRaises(ValueError):gate.protected(env,{'branch_policies':[{'name':'*','type':'branch'}]})
    def test_admin_bypass_rejected(self):
        env={'can_admins_bypass':True,'protection_rules':[{'type':'required_reviewers','reviewers':[{'type':'User'}]}],'deployment_branch_policy':{'custom_branch_policies':True}}
        with self.assertRaises(ValueError):gate.protected(env,{'branch_policies':[{'name':'main','type':'branch'}]})
    def test_digest_cannot_be_replaced_with_both_plan_and_metadata(self):
        reviewed=hashlib.sha256(b'reviewed').hexdigest()
        self.assertTrue(gate.approved_digest({'sha256':reviewed},reviewed))
        for supplied in [None,'',hashlib.sha256(b'replaced').hexdigest()]:
            with self.assertRaises(ValueError):gate.approved_digest({'sha256':reviewed},supplied)
    def test_mutated_plan_or_run_id_rejected(self):
        now=datetime(2030,1,1,tzinfo=timezone.utc);body=b'fake-plan'
        meta={'source_sha':'abc','run_id':'12','operation':'apply','sha256':hashlib.sha256(body).hexdigest(),'expires_at':(now+timedelta(minutes=20)).isoformat()}
        self.assertTrue(gate.validate_metadata(meta,body,'abc','12','apply',now))
        with self.assertRaises(ValueError):gate.validate_metadata(meta,b'changed','abc','12','apply',now)
        with self.assertRaises(ValueError):gate.validate_metadata(meta,body,'abc','other','apply',now)
    def test_cleanup_rejects_bootstrap_or_untagged_resource(self):
        for typ,before in [('aws_kms_key',{'tags_all':{'Project':'stockspoon-lab25'}}),('aws_instance',{'id':'i-test','tags_all':{'Project':'production'}})]:
            p={'resource_changes':[{'mode':'managed','type':typ,'address':typ+'.test','change':{'actions':['delete'],'before':before}}]}
            with self.assertRaises(ValueError):gate.cleanup_review(p)
    def test_cleanup_owned_workload_only(self):
        p={'resource_changes':[{'mode':'managed','type':'aws_instance','address':'aws_instance.node','change':{'actions':['delete'],'before':{'id':'i-test','tags_all':{'Project':'stockspoon-lab25'}}}}]}
        self.assertEqual(gate.cleanup_review(p)['deletes'],1)
