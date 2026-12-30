#!/usr/bin/env python3
"""Fail closed on an initial lab creation plan; publish only a redacted summary."""
import argparse
from collections import Counter
from datetime import datetime, timezone, timedelta
import json
from pathlib import Path


def review(plan, now=None):
    changes = [r for r in plan.get('resource_changes', []) if r.get('mode') == 'managed']
    if not changes or any(r['change']['actions'] != ['create'] for r in changes):
        raise ValueError('Only a fresh create-only lab plan is accepted; no update/delete/replace')
    expected = {f'cp-{i}' for i in range(1,4)}|{f'worker-{i}' for i in range(1,4)}|{'data'}
    nodes = [r for r in changes if r['type']=='aws_instance']
    if {r['index'] for r in nodes} != expected:
        raise ValueError('Unexpected instance set')
    for r in nodes:
        a=r['change']['after'];typ='t4g.medium' if r['index'].startswith('cp-') else 't4g.large'
        if a['instance_type']!=typ or a['metadata_options'][0]['http_tokens']!='required' or not a['root_block_device'][0]['encrypted']:
            raise ValueError('Unsafe node settings')
    vpcs=[r for r in changes if r['type']=='aws_vpc']
    if len(vpcs)!=1 or len([r for r in changes if r['type']=='aws_subnet'])!=3:
        raise ValueError('Expected dedicated VPC and three subnets')
    for r in changes:
        a=r['change']['after']
        if r['type']=='aws_vpc_security_group_ingress_rule' and a.get('cidr_ipv4'):
            if not a['cidr_ipv4'].endswith('/32') or a['from_port']!=443 or a['to_port']!=443:
                raise ValueError('Public ingress may only target approved /32 HTTPS clients')
        if r['type']=='aws_lb' and r['name']=='api' and not a['internal']:
            raise ValueError('Kubernetes API LB must remain internal')
        if r['type']=='aws_lb_listener' and a['port'] not in [443,6443]:
            raise ValueError('No plaintext authenticated routing')
        if r['type']=='aws_lb_target_group' and r['name']=='api' and a['preserve_client_ip'] not in (False, 'false'):
            raise ValueError('NLB self-connect protection missing')
    allowed_types={'aws_ebs_volume','aws_ecr_repository','aws_iam_instance_profile','aws_iam_role','aws_iam_role_policy','aws_iam_role_policy_attachment','aws_instance','aws_internet_gateway','aws_lb','aws_lb_listener','aws_lb_target_group','aws_lb_target_group_attachment','aws_route','aws_route_table','aws_route_table_association','aws_security_group','aws_subnet','aws_volume_attachment','aws_vpc','aws_vpc_security_group_egress_rule','aws_vpc_security_group_ingress_rule','aws_route53_record'}
    if any(r['type'] not in allowed_types for r in changes):
        raise ValueError('Unreviewed resource type')
    lbs={r['name']:r['change']['after'] for r in changes if r['type']=='aws_lb'}
    if set(lbs)!={'api','app'} or not lbs['api']['internal'] or lbs['app']['internal']:
        raise ValueError('Require the reviewed private API/public app load balancers')
    if {r['name'] for r in changes if r['type']=='aws_lb_target_group'}!={'api','app'}:
        raise ValueError('Required target groups missing')
    for r in changes:
        if r['type']=='aws_iam_role':
            a=r['change']['after']; role=r.get('index'); expected=f"arn:aws:iam::{plan['variables']['expected_account_id']['value']}:policy/stockspoon-lab25-{role}-boundary"
            if role not in ('control','worker','data') or a.get('permissions_boundary')!=expected:raise ValueError('Mandatory per-role node boundary missing')
    variables={k:v['value'] for k,v in plan['variables'].items()}
    expires=datetime.fromisoformat(variables['expires_at'].replace('Z','+00:00'))
    current=now or datetime.now(timezone.utc)
    if not current < expires <= current+timedelta(hours=24,minutes=1):
        raise ValueError('Refresh the reviewed expiry; limit initial runtime to 24h')
    unknown=plan.get('errored',False)
    if unknown:raise ValueError('Terraform plan contains errors')
    counts=Counter(r['type'] for r in changes)
    return {'review_only':True,'apply_authorized':False,'managed_creates':len(changes),'updates':0,'deletes':0,'replacements':0,
            'types':dict(sorted(counts.items())),'EC2_count':len(nodes),'account_suffix':variables['expected_account_id'][-4:],
            'availability_zones':variables['availability_zones'],'expires_at':variables['expires_at'],
            'https_inputs_present':variables.get('certificate_arn') is not None and bool(variables.get('client_cidrs')),
            'not_proven':['IAM apply permissions','remote state/CD apply readiness','runtime health/HA','datastore mount/data','TLS route when certificate not specified']}


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('plan_json',type=Path);a=p.parse_args()
    print(json.dumps(review(json.loads(a.plan_json.read_text())),indent=2))
