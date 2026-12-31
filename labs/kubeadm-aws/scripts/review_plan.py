#!/usr/bin/env python3
"""Fail closed on an initial lab creation plan; publish only a redacted summary."""
import argparse
import base64
import gzip
from collections import Counter
from datetime import datetime, timezone, timedelta
import json
import hashlib
import re
from pathlib import Path


def review(plan, now=None, retained=None):
    changes = [r for r in plan.get('resource_changes', []) if r.get('mode') == 'managed']
    retained = retained or {}
    if not changes or any(r['change']['actions'] not in (['create'], ['no-op']) for r in changes):
        raise ValueError('Only create or pinned unchanged lab resources; no update/delete/replace')
    unchanged = [r for r in changes if r['change']['actions'] == ['no-op']]
    if {r.get('address') for r in unchanged} != set(retained):
        raise ValueError('Retained resource set differs from the pinned state')
    for r in unchanged:
        change = r['change']
        if change.get('before') != change.get('after') or change.get('before', {}).get('id') != retained.get(r['address']):
            raise ValueError('Retained resource identity or attributes changed')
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
    return {'review_only':True,'apply_authorized':False,'managed_creates':sum(r['change']['actions'] == ['create'] for r in changes),'retained_noops':len(unchanged),'updates':0,'deletes':0,'replacements':0,
            'types':dict(sorted(counts.items())),'EC2_count':len(nodes),'account_suffix':variables['expected_account_id'][-4:],
            'availability_zones':variables['availability_zones'],'expires_at':variables['expires_at'],
            'https_inputs_present':variables.get('certificate_arn') is not None and bool(variables.get('client_cidrs')),
            'not_proven':['IAM apply permissions','remote state/CD apply readiness','runtime health/HA','datastore mount/data','TLS route when certificate not specified']}


def pinned_state(raw, expected_digest, account):
    if not re.fullmatch(r'[0-9a-f]{64}', expected_digest or '') or hashlib.sha256(raw).hexdigest() != expected_digest:
        raise ValueError('Recovery state differs from the independently reviewed snapshot')
    state = json.loads(raw)
    rows = []
    for resource in state.get('resources', []):
        if resource.get('mode') != 'managed':
            continue
        if resource.get('module'):
            raise ValueError('Unexpected module in recovery state')
        for instance in resource.get('instances', []):
            attrs = instance['attributes']
            address = resource['type'] + '.' + resource['name']
            if 'index_key' in instance:
                address += '[' + json.dumps(instance['index_key']) + ']'
            rows.append((resource['type'], address, attrs))
    ids = {attrs.get('id') for _, _, attrs in rows}
    forbidden = {'aws_s3_bucket', 'aws_kms_key', 'aws_kms_alias', 'aws_acm_certificate', 'aws_iam_policy', 'aws_iam_openid_connect_provider'}
    result = {}
    for kind, address, attrs in rows:
        if kind in forbidden or not attrs.get('id'):
            raise ValueError('Bootstrap or unknown identity in recovery state')
        tags = attrs.get('tags_all') or attrs.get('tags') or {}
        owned = tags.get('Project') == 'stockspoon-lab25'
        if kind == 'aws_iam_role_policy_attachment':
            owned = attrs.get('role') in {'stockspoon-lab25-node-' + r for r in ('control', 'worker', 'data')} and attrs.get('policy_arn') in {f'arn:aws:iam::{account}:policy/stockspoon-lab25-{r}-boundary' for r in ('control', 'worker', 'data')}
        elif kind in ('aws_route', 'aws_route_table_association'):
            owned = attrs.get('route_table_id') in ids
        elif kind == 'aws_volume_attachment':
            owned = attrs.get('volume_id') in ids and attrs.get('instance_id') in ids
        elif kind == 'aws_lb_target_group_attachment':
            owned = attrs.get('target_id') in ids and '/stockspoon-lab25-' in attrs.get('target_group_arn', '')
        elif kind == 'aws_route53_record':
            owned = attrs.get('name', '').rstrip('.') == 'stockspoon-lab.pattie.cloud' and attrs.get('type') == 'A'
        if not owned:
            raise ValueError('Unowned resource in recovery state')
        result[address] = attrs['id']
    if not result:
        raise ValueError('Recovery snapshot contains no retained resources')
    return result


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('plan_json',type=Path);a=p.parse_args()
    print(json.dumps(review(json.loads(a.plan_json.read_text())),indent=2))


def pinned_bootstrap(raw, expected_digest, account):
    # The same state identity/hash/ownership gate applies before reading its payloads.
    pinned_state(raw, expected_digest, account)
    result = {}
    expected = {f'cp-{i}' for i in range(1,4)}|{f'worker-{i}' for i in range(1,4)}|{'data'}
    for resource in json.loads(raw).get('resources', []):
        if resource.get('mode') != 'managed' or resource.get('type') != 'aws_instance':
            continue
        for row in resource['instances']:
            key, value = row.get('index_key'), row['attributes'].get('user_data_base64')
            if key not in expected or key in result or not isinstance(value, str) or len(value) > 21844:
                raise ValueError('Invalid retained node bootstrap')
            try:
                script = gzip.decompress(base64.b64decode(value, validate=True))
            except Exception as error:
                raise ValueError('Invalid retained bootstrap encoding') from error
            if not script.startswith(b'#!/bin/bash\n'):
                raise ValueError('Unexpected original bootstrap')
            result[key] = value
    return result
