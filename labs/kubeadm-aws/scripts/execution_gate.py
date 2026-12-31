#!/usr/bin/env python3
"""Check protected-environment evidence and immutable private plan metadata."""
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path


def protected(environment, branches):
    required=[r for r in environment.get('protection_rules',[]) if r.get('type')=='required_reviewers' and r.get('reviewers')]
    if environment.get('can_admins_bypass', True):
        raise ValueError('Administrator bypass must be disabled')
    policy=environment.get('deployment_branch_policy') or {}
    allowed=branches.get('branch_policies',[])
    if not required or not policy.get('custom_branch_policies') or not allowed:
        raise ValueError('Required reviewer and explicit main-only branch policy are mandatory')
    if any(p.get('name')!='main' or p.get('type','branch')!='branch' for p in allowed):
        raise ValueError('No wildcard/tag deployment branches')
    return True


def validate_metadata(metadata, plan_bytes, sha, run_id, operation, now=None):
    if metadata.get('source_sha')!=sha or str(metadata.get('run_id'))!=str(run_id) or metadata.get('operation')!=operation:
        raise ValueError('Plan provenance mismatch')
    if metadata.get('sha256')!=hashlib.sha256(plan_bytes).hexdigest():
        raise ValueError('Plan bytes changed after review')
    if datetime.fromisoformat(metadata['expires_at']) <= (now or datetime.now(timezone.utc)):
        raise ValueError('Expired review; create a fresh plan')
    return True


def approved_digest(metadata, expected):
    if not re.fullmatch(r'[0-9a-f]{64}', expected or '') or metadata.get('sha256') != expected:
        raise ValueError('Plan digest differs from the completed plan job output')
    return True


def cleanup_review(plan):
    resources=[r for r in plan.get('resource_changes',[]) if r.get('mode')=='managed']
    if not resources:return {'deletes':0,'empty':True}
    forbidden={'aws_s3_bucket','aws_kms_key','aws_kms_alias','aws_acm_certificate','aws_iam_policy','aws_iam_openid_connect_provider'}
    if any(r['type'] in forbidden or r['address'].startswith('module.') for r in resources):
        raise ValueError('Bootstrap/control resources are never in workload cleanup')
    ids={r['change']['before'].get('id') for r in resources if r['change']['before'].get('id')}
    allowed={'aws_ebs_volume','aws_ecr_repository','aws_iam_instance_profile','aws_iam_role','aws_iam_role_policy_attachment','aws_instance','aws_internet_gateway','aws_lb','aws_lb_listener','aws_lb_target_group','aws_lb_target_group_attachment','aws_route','aws_route_table','aws_route_table_association','aws_security_group','aws_subnet','aws_volume_attachment','aws_vpc','aws_vpc_security_group_egress_rule','aws_vpc_security_group_ingress_rule','aws_route53_record'}
    for r in resources:
        if r['change']['actions']!=['delete']:raise ValueError('Cleanup accepts delete-only workload plan')
        b=r['change']['before']
        if r['type'] not in allowed:raise ValueError('Unreviewed cleanup resource type')
        if r['type'] in ('aws_iam_role','aws_iam_instance_profile') and not b.get('name','').startswith('stockspoon-lab25-node-'):raise ValueError('CD/bootstrap identity is never a workload target')
        tags=b.get('tags_all') or b.get('tags') or {}
        if tags.get('Project')=='stockspoon-lab25':continue
        t=r['type']
        if t=='aws_iam_role_policy_attachment' and b.get('role','').startswith('stockspoon-lab25-node-'):continue
        if t=='aws_lb_target_group_attachment' and b.get('target_id') in ids and '/stockspoon-lab25-' in b.get('target_group_arn',''):continue
        if t=='aws_volume_attachment' and b.get('instance_id') in ids and b.get('volume_id') in ids:continue
        if t in ('aws_route','aws_route_table_association') and b.get('route_table_id') in ids:continue
        if t=='aws_route53_record' and b.get('name','').rstrip('.')=='stockspoon-lab.pattie.cloud' and b.get('type')=='A':continue
        raise ValueError('Unowned or unreviewed resource in cleanup plan')
    return {'deletes':len(resources),'empty':False,'bootstrap_deleted':False}
