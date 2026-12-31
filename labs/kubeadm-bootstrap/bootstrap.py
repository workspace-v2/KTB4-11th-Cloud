#!/usr/bin/env python3
"""Disabled-by-default bootstrap CD. No AWS access during import/unit tests."""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile

from seed import PREFIX, REGION, ENVIRONMENT, REPOSITORY, SEEDS, configuration, prerequisites, settings, import_ids
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'kubeadm-aws/scripts'))
from execution_gate import protected, validate_metadata
from release import aws, command, CommandFailure


def context(env):
    c = settings(env.get('LAB_ACCOUNT', ''), env.get('LAB_ZONE', ''), env.get('LAB_JOIN_KEY_ARN', ''),
                 env.get('LAB_TLS_CERTIFICATE_ARN', ''))
    if (env.get('LAB_BOOTSTRAP_CD_ENABLED') != 'true' or env.get('LAB_CONFIRM') != PREFIX
            or env.get('GITHUB_REPOSITORY') != REPOSITORY or env.get('GITHUB_REF') != 'refs/heads/main'
            or env.get('GITHUB_EVENT_NAME') != 'workflow_dispatch' or env.get('LAB_BOOTSTRAP_ROLE') != c['role']):
        raise ValueError('Bootstrap disabled or execution scope mismatch')
    if not re.fullmatch('[0-9a-f]{40}', env.get('GITHUB_SHA', '')):
        raise ValueError('Pinned source SHA required')
    if not all(re.fullmatch('[1-9][0-9]*', env.get(k, '')) for k in ('GITHUB_RUN_ID', 'GITHUB_RUN_ATTEMPT')):
        raise ValueError('Run and attempt required')
    return c


def gate(env):
    context(env)
    base = f'repos/{REPOSITORY}/environments/{ENVIRONMENT}'
    environment = json.loads(command(['gh', 'api', base]))
    branches = json.loads(command(['gh', 'api', base + '/deployment-branch-policies']))
    protected(environment, branches)
    if environment.get('can_admins_bypass') is not False:
        raise ValueError('Administrator bypass must be explicitly disabled')


def seed_evidence(c):
    if aws('sts', 'get-caller-identity', {})['Account'] != c['account']:
        raise ValueError('Wrong AWS account')
    request = {'Bucket': c['bucket'], 'ExpectedBucketOwner': c['account']}
    return {
        'location': aws('s3api', 'get-bucket-location', request).get('LocationConstraint'),
        'versioning': aws('s3api', 'get-bucket-versioning', request),
        'encryption': aws('s3api', 'get-bucket-encryption', request),
        'public': aws('s3api', 'get-public-access-block', request),
        'policy': json.loads(aws('s3api', 'get-bucket-policy', request)['Policy']),
        'tags': {t['Key']: t['Value'] for t in aws('s3api', 'get-bucket-tagging', request)['TagSet']},
        'key': aws('kms', 'describe-key', {'KeyId': c['key_arn']})['KeyMetadata'],
        'key_policy': json.loads(aws('kms', 'get-key-policy', {'KeyId': c['key_arn'], 'PolicyName': 'default'})['Policy']),
        'rotation': aws('kms', 'get-key-rotation-status', {'KeyId': c['key_arn']}),
        'key_tags': {t['TagKey']: t['TagValue'] for t in aws('kms', 'list-resource-tags', {'KeyId': c['key_arn']})['Tags']},
        'certificate': aws('acm', 'describe-certificate', {'CertificateArn': c['certificate_arn']})['Certificate'],
        'certificate_tags': {t['Key']: t['Value'] for t in aws('acm', 'list-tags-for-certificate', {'CertificateArn': c['certificate_arn']})['Tags']},
    }


def check_seed(c, e):
    spec = prerequisites(c['account'], c['zone'], c['key_arn'], c['certificate_arn'])
    expected = spec['bucket']
    rules = e['encryption']['ServerSideEncryptionConfiguration']['Rules']
    if (e['location'] != REGION or e['versioning'].get('Status') != 'Enabled'
            or e['public'].get('PublicAccessBlockConfiguration') != expected['public_access_block']
            or len(rules) != 1 or rules[0]['ApplyServerSideEncryptionByDefault'] != {'SSEAlgorithm': 'AES256'}
            or e['policy'] != expected['policy'] or e['tags'] != expected['tags']):
        raise ValueError('Seed bucket protection/tags/policy differ from reviewed prerequisites')
    key, cert = e['key'], e['certificate']
    if (key.get('Arn') != c['key_arn'] or key.get('KeyManager') != 'CUSTOMER'
            or key.get('KeySpec') != 'SYMMETRIC_DEFAULT' or key.get('KeyUsage') != 'ENCRYPT_DECRYPT'
            or key.get('Origin') != 'AWS_KMS' or key.get('MultiRegion') is not False
            or key.get('KeyState') != 'Enabled' or key.get('Description') != spec['owner_assets']['key']['description']
            or e['rotation'].get('KeyRotationEnabled') is not True
            or e['key_policy'] != spec['owner_assets']['key']['key_policy']
            or e['key_tags'] != expected['tags']):
        raise ValueError('Pinned KMS key metadata/policy/rotation/tags mismatch')
    if (cert.get('CertificateArn') != c['certificate_arn'] or cert.get('Type') != 'AMAZON_ISSUED'
            or cert.get('DomainName') != 'stockspoon-lab.pattie.cloud'
            or set(cert.get('SubjectAlternativeNames', [])) != {'stockspoon-lab.pattie.cloud'}
            or cert.get('Status') not in ('PENDING_VALIDATION', 'ISSUED')
            or str(cert.get('KeyAlgorithm', '')).replace('-', '_') != 'RSA_2048'
            or not cert.get('DomainValidationOptions')
            or any(v.get('ValidationMethod') != 'DNS' for v in cert['DomainValidationOptions'])
            or cert.get('Options', {}).get('Export', 'DISABLED') != 'DISABLED'
            or e['certificate_tags'] != expected['tags']):
        raise ValueError('Pinned ACM domain/type/validation/tags mismatch')


def addresses():
    result = set(SEEDS) | {'aws_kms_key.join', 'aws_kms_alias.join', 'aws_acm_certificate.lab',
              'aws_route53_record.validation', 'aws_acm_certificate_validation.lab',
              'aws_s3_bucket_lifecycle_configuration.reviews'}
    for role in ('plan', 'apply', 'cleanup'):
        result |= {f'aws_iam_role.cd["{role}"]', f'aws_iam_role_policy.cd["{role}"]'}
    result |= {f'aws_iam_policy.node_boundary["{r}"]' for r in ('control', 'worker', 'data')}
    return result


def review(plan, c):
    variables = plan.get('variables', {})
    config = configuration(c['account'], c['zone'], c['key_arn'], c['certificate_arn'])
    for name, value in config['variables'].items():
        if variables.get(name, {}).get('value') != value:
            raise ValueError('Plan account/zone/OIDC mismatch')
    resources = [r for r in plan.get('resource_changes', []) if r.get('mode') == 'managed']
    if {r['address'] for r in resources} != addresses() or len(resources) != 20:
        raise ValueError('Only reviewed initial bootstrap resource set is accepted')
    for r in resources:
        change = r['change']
        if r['address'] in SEEDS:
            if change.get('actions') != ['no-op'] or change.get('importing', {}).get('id') != import_ids(c)[r['address']]:
                raise ValueError('All seven pinned seed resources must import without changes')
        elif change.get('actions') != ['create'] or change.get('importing'):
            raise ValueError('Only initial creation after seed imports is accepted')
    return {'imports': 7, 'creates': 13, 'changes': 0, 'deletes': 0, 'replacements': 0}


def digest_config(c):
    return hashlib.sha256(json.dumps(configuration(c['account'], c['zone'], c['key_arn'], c['certificate_arn']), sort_keys=True).encode()).hexdigest()


def run(phase, env):
    c = context(env)
    check_seed(c, seed_evidence(c))
    sha = env['GITHUB_SHA']
    run_id = env['GITHUB_RUN_ID'] + '/' + env['GITHUB_RUN_ATTEMPT']
    key = f'reviews/bootstrap/{sha}/{run_id}'
    with tempfile.TemporaryDirectory(prefix='stockspoon-bootstrap-') as tmp:
        work = Path(tmp)
        root = work / 'root'
        shutil.copytree(Path(__file__).resolve().parent, root, ignore=shutil.ignore_patterns('.terraform', '*.tfstate*', '__pycache__'))
        config = configuration(c['account'], c['zone'], c['key_arn'], c['certificate_arn'])
        (root / 'backend.tf.json').write_text(json.dumps({'terraform': {'backend': {'s3': {}}}}))
        (root / 'imports.tf.json').write_text(json.dumps(config['imports']))
        (work / 'backend.json').write_text(json.dumps(config['backend']))
        (work / 'inputs.json').write_text(json.dumps(config['variables']))
        command(['terraform', '-chdir=' + str(root), 'init', '-input=false', '-lockfile=readonly', '-backend-config=' + str(work / 'backend.json')])
        planfile, metafile = work / 'review.tfplan', work / 'review.json'
        if phase == 'plan':
            command(['terraform', '-chdir=' + str(root), 'plan', '-input=false', '-lock-timeout=60s', '-var-file=' + str(work / 'inputs.json'), '-out=' + str(planfile)])
            summary = review(json.loads(command(['terraform', '-chdir=' + str(root), 'show', '-json', str(planfile)])), c)
            digest = hashlib.sha256(planfile.read_bytes()).hexdigest()
            metadata = {'source_sha': sha, 'run_id': run_id, 'operation': 'bootstrap', 'sha256': digest,
                        'configuration_sha256': digest_config(c), 'summary': summary,
                        'expires_at': (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}
            metafile.write_text(json.dumps(metadata))
            for path, suffix in ((planfile, '.tfplan'), (metafile, '.json')):
                command(['aws', 's3', 'cp', str(path), f's3://{c["bucket"]}/{key}{suffix}', '--sse', 'AES256', '--only-show-errors'])
            with open(env['GITHUB_OUTPUT'], 'a') as output:
                output.write('digest=' + digest + '\n')
            print(json.dumps({'review': summary, 'plan_sha256': digest}))
        else:
            for path, suffix in ((planfile, '.tfplan'), (metafile, '.json')):
                command(['aws', 's3', 'cp', f's3://{c["bucket"]}/{key}{suffix}', str(path), '--only-show-errors'])
            metadata = json.loads(metafile.read_text())
            validate_metadata(metadata, planfile.read_bytes(), sha, run_id, 'bootstrap')
            if metadata.get('configuration_sha256') != digest_config(c) or metadata['sha256'] != env.get('LAB_APPROVED_DIGEST'):
                raise ValueError('Inputs or approved plan digest changed')
            review(json.loads(command(['terraform', '-chdir=' + str(root), 'show', '-json', str(planfile)])), c)
            command(['terraform', '-chdir=' + str(root), 'apply', '-input=false', '-lock-timeout=60s', str(planfile)])
            manifest = work / 'outputs.json'
            manifest.write_bytes(command(['terraform', '-chdir=' + str(root), 'output', '-json', 'manifest']))
            command(['aws', 's3', 'cp', str(manifest), f's3://{c["bucket"]}/bootstrap/outputs.json', '--sse', 'AES256', '--only-show-errors'])
            print('Bootstrap finished; verify remote state and revoke temporary role manually')


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('phase', choices=('gate', 'plan', 'execute'))
    a = p.parse_args()
    os.umask(0o077)
    try:
        gate(os.environ) if a.phase == 'gate' else run(a.phase, os.environ)
    except CommandFailure as exc:
        print('Bootstrap stopped: ' + str(exc), file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        print('Bootstrap stopped (' + type(exc).__name__ + '); raw AWS/Terraform output suppressed', file=sys.stderr)
        sys.exit(1)
