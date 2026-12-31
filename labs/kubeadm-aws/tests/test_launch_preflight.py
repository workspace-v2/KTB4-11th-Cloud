import copy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import release

class LaunchPreflight(unittest.TestCase):
    def setUp(self):
        self.plan={'resource_changes':[{'type':'aws_instance','change':{'actions':['create'],'after':{'ami':'ami-synthetic','instance_type':'t4g.medium','subnet_id':'subnet-synthetic','vpc_security_group_ids':['sg-synthetic'],'iam_instance_profile':'stockspoon-lab25-node-control','root_block_device':[{'volume_size':20,'tags':{'Project':'stockspoon-lab25'}}],'tags_all':{'Project':'stockspoon-lab25'}}}}]}
        self.image={'Images':[{'OwnerId':'099720109477','Architecture':'arm64','State':'available','RootDeviceName':'/dev/sda1'}]}
    def error(self,code):
        return release.CommandFailure(['aws','ec2','run-instances'],255,('An error occurred ('+code+'): raw-private-never-log').encode())
    def test_only_accepts_aws_dryrun_confirmation_and_never_real_launch(self):
        with patch.object(release,'aws',side_effect=[self.image,self.error('DryRunOperation')]) as call:
            self.assertEqual(release.verify_launch_permissions(self.plan),1)
            self.assertTrue(call.call_args.args[2]['DryRun'])
            self.assertEqual(call.call_args.args[2]['NetworkInterfaces'][0]['SubnetId'],'subnet-synthetic')
    def test_unauthorized_operation_stops_before_terraform_apply(self):
        with patch.object(release,'aws',side_effect=[self.image,self.error('UnauthorizedOperation')]),self.assertRaises(release.CommandFailure) as error:
            release.verify_launch_permissions(self.plan)
        self.assertNotIn('raw-private',str(error.exception))
    def test_unresolved_network_or_changed_image_is_rejected(self):
        self.plan['resource_changes'][0]['change']['after']['subnet_id']=None
        with patch.object(release,'aws') as call,self.assertRaises(ValueError):release.verify_launch_permissions(self.plan)
        call.assert_not_called()
        self.plan['resource_changes'][0]['change']['after']['subnet_id']='subnet-synthetic'
        self.image['Images'][0]['OwnerId']='unreviewed'
        with patch.object(release,'aws',return_value=self.image),self.assertRaises(ValueError):release.verify_launch_permissions(self.plan)


class RulePreflight(unittest.TestCase):
    def row(self):
        return {'type':'aws_vpc_security_group_ingress_rule','change':{'actions':['create'],'after':{'security_group_id':'sg-synthetic','ip_protocol':'tcp','from_port':6443,'to_port':6443,'referenced_security_group_id':'sg-source','tags_all':{'Project':'stockspoon-lab25'}}}}
    def error(self,code):return release.CommandFailure(['aws','ec2','authorize-security-group-ingress'],255,('An error occurred ('+code+'): private').encode())
    def test_rule_dryrun_preserves_target_and_tags_without_creating(self):
        with patch.object(release,'aws',side_effect=self.error('DryRunOperation')) as call:
            self.assertEqual(release.verify_rule_permissions({'resource_changes':[self.row()]}),1)
            request=call.call_args.args[2]
            self.assertTrue(request['DryRun'])
            self.assertEqual(request['IpPermissions'][0]['UserIdGroupPairs'],[{'GroupId':'sg-source'}])
            self.assertEqual(request['TagSpecifications'][0]['ResourceType'],'security-group-rule')
    def test_rule_denial_is_not_ignored(self):
        with patch.object(release,'aws',side_effect=self.error('UnauthorizedOperation')),self.assertRaises(release.CommandFailure):release.verify_rule_permissions({'resource_changes':[self.row()]})
    def test_rule_without_reviewed_target_is_rejected(self):
        row=self.row();del row['change']['after']['referenced_security_group_id']
        with patch.object(release,'aws') as call,self.assertRaises(ValueError):release.verify_rule_permissions({'resource_changes':[row]})
        call.assert_not_called()
