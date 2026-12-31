#!/usr/bin/env python3
"""Render review-only owner prerequisites; never invokes AWS."""
import argparse
import json
import re

PREFIX = 'stockspoon-lab25'
REGION = 'ap-northeast-2'
ENVIRONMENT = 'stockspoon-kubeadm-bootstrap'
REPOSITORY = 'workspace-v2/KTB4-11th-Cloud'
SEEDS = ('aws_s3_bucket.state', 'aws_s3_bucket_versioning.state',
         'aws_s3_bucket_server_side_encryption_configuration.state',
         'aws_s3_bucket_public_access_block.state', 'aws_s3_bucket_policy.state')


def settings(account, zone):
    if not re.fullmatch(r'\d{12}', account) or not re.fullmatch(r'Z[A-Z0-9]+', zone):
        raise ValueError('Explicit account and hosted zone ID required')
    bucket = f'{PREFIX}-state-{account}'
    return {'account': account, 'zone': zone, 'bucket': bucket,
            'role': f'arn:aws:iam::{account}:role/{PREFIX}-bootstrap-once'}


def configuration(account, zone):
    c = settings(account, zone)
    return {
        'backend': {'bucket': c['bucket'], 'key': 'bootstrap/terraform.tfstate',
                    'region': REGION, 'encrypt': True, 'use_lockfile': True,
                    'allowed_account_ids': [account]},
        'imports': {'import': [{'to': address, 'id': c['bucket']} for address in SEEDS]},
        'variables': {'expected_account_id': account, 'hosted_zone_id': zone,
                      'oidc_provider_arn': f'arn:aws:iam::{account}:oidc-provider/token.actions.githubusercontent.com'},
    }


def prerequisites(account, zone):
    c = settings(account, zone)
    bucket_arn = 'arn:aws:s3:::' + c['bucket']
    role_arns = [f'arn:aws:iam::{account}:role/{PREFIX}-cd-{r}' for r in ('plan', 'apply', 'cleanup')]
    policy_arns = [f'arn:aws:iam::{account}:policy/{PREFIX}-{r}-boundary' for r in ('control', 'worker', 'data')]
    statements = []

    def allow(actions, resources, condition=None):
        s = {'Effect': 'Allow', 'Action': actions, 'Resource': resources}
        if condition:
            s['Condition'] = condition
        statements.append(s)

    allow(['s3:GetBucket*', 's3:GetEncryptionConfiguration', 's3:GetLifecycleConfiguration',
           's3:GetAccelerateConfiguration', 's3:GetReplicationConfiguration',
           's3:ListBucket'], bucket_arn)
    allow(['s3:PutLifecycleConfiguration'], bucket_arn)
    allow(['s3:GetObject', 's3:PutObject'], [bucket_arn + '/bootstrap/terraform.tfstate',
          bucket_arn + '/bootstrap/outputs.json', bucket_arn + '/reviews/bootstrap/*'])
    allow(['s3:GetObject', 's3:PutObject', 's3:DeleteObject'], bucket_arn + '/bootstrap/terraform.tfstate.tflock')
    allow(['iam:GetOpenIDConnectProvider'], f'arn:aws:iam::{account}:oidc-provider/token.actions.githubusercontent.com')
    allow(['iam:GetRole', 'iam:ListRoleTags', 'iam:CreateRole', 'iam:TagRole',
           'iam:GetRolePolicy', 'iam:ListRolePolicies', 'iam:ListAttachedRolePolicies',
           'iam:PutRolePolicy'], role_arns)
    allow(['iam:CreatePolicy', 'iam:TagPolicy', 'iam:GetPolicy', 'iam:GetPolicyVersion',
           'iam:ListPolicyVersions', 'iam:ListPolicyTags'], policy_arns)
    allow(['kms:CreateKey'], '*', {'StringEquals': {'aws:RequestTag/Project': PREFIX,
          'aws:RequestTag/Component': 'bootstrap', 'kms:KeySpec': 'SYMMETRIC_DEFAULT', 'kms:KeyUsage': 'ENCRYPT_DECRYPT'}})
    allow(['kms:DescribeKey', 'kms:GetKeyPolicy', 'kms:GetKeyRotationStatus', 'kms:ListResourceTags',
           'kms:EnableKeyRotation'], f'arn:aws:kms:{REGION}:{account}:key/*',
          {'StringEquals': {'aws:ResourceTag/Project': PREFIX, 'aws:ResourceTag/Component': 'bootstrap'}})
    allow(['kms:TagResource'], f'arn:aws:kms:{REGION}:{account}:key/*',
          {'StringEquals': {'aws:RequestTag/Project': PREFIX, 'aws:RequestTag/Component': 'bootstrap'}})
    allow(['kms:CreateAlias'], f'arn:aws:kms:{REGION}:{account}:alias/{PREFIX}-join')
    allow(['kms:CreateAlias'], f'arn:aws:kms:{REGION}:{account}:key/*',
          {'StringEquals': {'aws:ResourceTag/Project': PREFIX, 'aws:ResourceTag/Component': 'bootstrap'}})
    allow(['kms:ListAliases'], '*')
    allow(['acm:RequestCertificate'], '*', {'ForAllValues:StringEquals': {'acm:DomainNames': ['stockspoon-lab.pattie.cloud']}})
    allow(['acm:DescribeCertificate', 'acm:ListTagsForCertificate', 'acm:AddTagsToCertificate'],
          f'arn:aws:acm:{REGION}:{account}:certificate/*',
          {'StringEquals': {'aws:ResourceTag/Project': PREFIX}})
    allow(['route53:GetHostedZone', 'route53:ListResourceRecordSets'], f'arn:aws:route53:::hostedzone/{zone}')
    allow(['route53:GetChange'], 'arn:aws:route53:::change/*')
    allow(['route53:ChangeResourceRecordSets'], f'arn:aws:route53:::hostedzone/{zone}',
          {'ForAllValues:StringEquals': {'route53:ChangeResourceRecordSetsRecordTypes': ['CNAME'],
           'route53:ChangeResourceRecordSetsActions': ['CREATE', 'UPSERT']},
           'ForAllValues:StringLike': {'route53:ChangeResourceRecordSetsNormalizedRecordNames': ['_*.stockspoon-lab.pattie.cloud']}})
    return {
        'review_only': True, 'selected': c,
        'maximum_session_duration_seconds': 3600,
        'bucket': {'region': REGION, 'versioning': 'Enabled', 'encryption': 'AES256',
                   'public_access_block': {k: True for k in ('BlockPublicAcls', 'IgnorePublicAcls', 'BlockPublicPolicy', 'RestrictPublicBuckets')},
                   'tags': {'Project': PREFIX, 'Component': 'bootstrap', 'Issue': '27', 'ManagedBy': 'Terraform'},
                   'policy': {'Version': '2012-10-17', 'Statement': [{'Sid': 'TLSOnly', 'Effect': 'Deny',
                     'Principal': '*', 'Action': 's3:*', 'Resource': [bucket_arn, bucket_arn + '/*'],
                     'Condition': {'Bool': {'aws:SecureTransport': 'false'}}}]}},
        'temporary_role_trust': {'Version': '2012-10-17', 'Statement': [{'Effect': 'Allow',
          'Principal': {'Federated': f'arn:aws:iam::{account}:oidc-provider/token.actions.githubusercontent.com'},
          'Action': 'sts:AssumeRoleWithWebIdentity', 'Condition': {'StringEquals': {
          'token.actions.githubusercontent.com:aud': 'sts.amazonaws.com',
          'token.actions.githubusercontent.com:sub': f'repo:{REPOSITORY}:environment:{ENVIRONMENT}'}}}]},
        'temporary_role_policy': {'Version': '2012-10-17', 'Statement': statements},
        'environment': {'name': ENVIRONMENT, 'required_reviewer': 'human owner',
                        'deployment_branch': 'main', 'initial_flag': {'LAB_BOOTSTRAP_CD_ENABLED': 'false'}},
        'configuration': configuration(account, zone),
    }


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--account', required=True)
    p.add_argument('--zone', required=True)
    a = p.parse_args()
    print(json.dumps(prerequisites(a.account, a.zone), indent=2))
