import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import bootstrap as b
import seed


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        self.c = seed.settings('123456789012', 'ZTESTONLY')
        self.env = {'LAB_ACCOUNT': self.c['account'], 'LAB_ZONE': self.c['zone'],
                    'LAB_BOOTSTRAP_ROLE': self.c['role'], 'LAB_BOOTSTRAP_CD_ENABLED': 'true',
                    'LAB_CONFIRM': seed.PREFIX, 'GITHUB_REPOSITORY': seed.REPOSITORY,
                    'GITHUB_REF': 'refs/heads/main', 'GITHUB_EVENT_NAME': 'workflow_dispatch',
                    'GITHUB_SHA': 'a' * 40, 'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '1'}

    def plan(self):
        return {'variables': {k: {'value': v} for k, v in seed.configuration(self.c['account'], self.c['zone'])['variables'].items()},
                'resource_changes': [{'address': a, 'mode': 'managed', 'change':
                    {'actions': ['no-op'], 'importing': {'id': self.c['bucket']}} if a in seed.SEEDS else {'actions': ['create']}}
                    for a in sorted(b.addresses())]}

    def evidence(self):
        s = seed.prerequisites(self.c['account'], self.c['zone'])['bucket']
        return {'location': seed.REGION, 'versioning': {'Status': 'Enabled'},
                'encryption': {'ServerSideEncryptionConfiguration': {'Rules': [{'ApplyServerSideEncryptionByDefault': {'SSEAlgorithm': 'AES256'}}]}},
                'public': {'PublicAccessBlockConfiguration': s['public_access_block']},
                'policy': s['policy'], 'tags': s['tags']}

    def test_initial_import_and_create_only(self):
        self.assertEqual(b.review(self.plan(), self.c)['imports'], 5)

    def test_scope_rejects_disabled_wrong_role_account_or_pr(self):
        for key, value in [('LAB_BOOTSTRAP_CD_ENABLED', ''), ('LAB_BOOTSTRAP_ROLE', 'admin'),
                           ('LAB_ACCOUNT', 'bad'), ('GITHUB_EVENT_NAME', 'pull_request'),
                           ('GITHUB_REF', 'refs/heads/other'), ('GITHUB_SHA', 'main'),
                           ('GITHUB_REPOSITORY', 'other/repo'), ('GITHUB_RUN_ATTEMPT', '0')]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                b.context(dict(self.env, **{key: value}))

    def test_gate_never_obtains_aws_credentials(self):
        protected = {'can_admins_bypass': False, 'protection_rules': [{'type': 'required_reviewers', 'reviewers': [{'id': 1}]}], 'deployment_branch_policy': {'custom_branch_policies': True}}
        branches = {'branch_policies': [{'name': 'main', 'type': 'branch'}]}
        with patch.object(b, 'command', side_effect=[json.dumps(protected), json.dumps(branches)]), patch.object(b, 'aws') as aws:
            b.gate(self.env)
            aws.assert_not_called()
        protected['can_admins_bypass'] = True
        with patch.object(b, 'command', side_effect=[json.dumps(protected), json.dumps(branches)]), self.assertRaises(ValueError):
            b.gate(self.env)

    def test_seed_requires_exact_protections(self):
        b.check_seed(self.c, self.evidence())
        for field in ('location', 'versioning', 'public', 'policy', 'tags'):
            e = self.evidence()
            e[field] = 'wrong' if field == 'location' else {}
            with self.subTest(field=field), self.assertRaises(ValueError):
                b.check_seed(self.c, e)

    def test_wrong_caller_account_stops_before_s3(self):
        with patch.object(b, 'aws', return_value={'Account': '999999999999'}) as aws:
            with self.assertRaises(ValueError):
                b.seed_evidence(self.c)
            self.assertEqual(aws.call_count, 1)

    def test_plan_rejects_update_delete_replacement_and_incomplete_recovery(self):
        for actions in (['update'], ['delete'], ['delete', 'create'], ['no-op']):
            p = self.plan()
            r = next(r for r in p['resource_changes'] if r['address'] not in seed.SEEDS)
            r['change']['actions'] = actions
            with self.subTest(actions=actions), self.assertRaises(ValueError):
                b.review(p, self.c)

    def test_plan_rejects_seed_mutation_or_wrong_import_id(self):
        for change in ({'actions': ['update'], 'importing': {'id': self.c['bucket']}},
                       {'actions': ['no-op'], 'importing': {'id': 'other'}}, {'actions': ['no-op']}):
            p = self.plan()
            next(r for r in p['resource_changes'] if r['address'] in seed.SEEDS)['change'] = change
            with self.assertRaises(ValueError):
                b.review(p, self.c)

    def test_plan_rejects_extra_resources_and_foreign_inputs(self):
        p = self.plan()
        p['resource_changes'].append({'mode': 'managed', 'address': 'aws_instance.bad'})
        with self.assertRaises(ValueError):
            b.review(p, self.c)
        p = self.plan()
        p['variables']['expected_account_id']['value'] = '999999999999'
        with self.assertRaises(ValueError):
            b.review(p, self.c)

    def test_role_does_not_grant_seed_delete_state_delete_or_workload(self):
        p = seed.prerequisites(self.c['account'], self.c['zone'])
        actions = {a for s in p['temporary_role_policy']['Statement'] for a in s['Action']}
        for forbidden in ('s3:DeleteBucket', 'iam:PassRole', 'ec2:RunInstances', 'iam:UpdateAssumeRolePolicy', 'kms:ScheduleKeyDeletion'):
            self.assertNotIn(forbidden, actions)
        deletes = [s['Resource'] for s in p['temporary_role_policy']['Statement'] if 's3:DeleteObject' in s['Action']]
        self.assertEqual(deletes, ['arn:aws:s3:::' + self.c['bucket'] + '/bootstrap/terraform.tfstate.tflock'])

    def test_execution_refuses_mutated_or_expired_plan_before_apply(self):
        from datetime import datetime, timedelta, timezone
        for mutation in ('digest', 'expired', 'config', 'attempt'):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / 'output'
                env = dict(self.env, GITHUB_OUTPUT=str(output))
                files = {}
                calls = []

                def command(args, **kwargs):
                    calls.append(args)
                    if args[0] == 'terraform':
                        if 'plan' in args:
                            Path(next(a[5:] for a in args if a.startswith('-out='))).write_bytes(b'plan')
                        if 'show' in args:
                            return json.dumps(self.plan()).encode()
                    if args[:3] == ['aws', 's3', 'cp']:
                        if args[3].startswith('s3://'):
                            Path(args[4]).write_bytes(files[args[3]])
                        else:
                            files[args[4]] = Path(args[3]).read_bytes()
                    return b''

                with patch.object(b, 'command', side_effect=command), patch.object(b, 'seed_evidence', return_value=self.evidence()):
                    b.run('plan', env)
                    env['LAB_APPROVED_DIGEST'] = output.read_text().strip().split('=')[1]
                    key = next(k for k in files if k.endswith('.json'))
                    meta = json.loads(files[key])
                    if mutation == 'digest':
                        env['LAB_APPROVED_DIGEST'] = 'changed'
                    elif mutation == 'expired':
                        meta['expires_at'] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
                    elif mutation == 'config':
                        meta['configuration_sha256'] = 'changed'
                    else:
                        meta['run_id'] = '123/2'
                    files[key] = json.dumps(meta).encode()
                    with self.assertRaises(ValueError):
                        b.run('execute', env)
                    self.assertFalse(any('apply' in args for args in calls))

    def test_lock_conflict_stops_before_private_plan_upload(self):
        calls = []

        def command(args):
            calls.append(args)
            if 'plan' in args:
                self.assertIn('-lock-timeout=60s', args)
                raise RuntimeError('Synthetic lock timeout')
            return b''

        with patch.object(b, 'command', side_effect=command), patch.object(b, 'seed_evidence', return_value=self.evidence()):
            with self.assertRaises(RuntimeError):
                b.run('plan', self.env)
        self.assertFalse(any(args[0] == 'aws' or 'apply' in args or 'force-unlock' in args for args in calls))

    def test_successful_execute_uses_same_saved_bytes_and_publishes_manifest_privately(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'output'
            env = dict(self.env, GITHUB_OUTPUT=str(output))
            files, calls = {}, []

            def command(args):
                calls.append(args)
                if args[0] == 'terraform':
                    if 'init' in args:
                        root = Path(next(a[len('-chdir='):] for a in args if a.startswith('-chdir=')))
                        imports = json.loads((root / 'imports.tf.json').read_text())['import']
                        self.assertEqual({i['to'] for i in imports}, set(seed.SEEDS))
                        backend = json.loads(Path(next(a[len('-backend-config='):] for a in args if a.startswith('-backend-config='))).read_text())
                        self.assertEqual(backend['key'], 'bootstrap/terraform.tfstate')
                        self.assertTrue(backend['use_lockfile'])
                    if 'plan' in args:
                        Path(next(a[5:] for a in args if a.startswith('-out='))).write_bytes(b'exact-plan')
                    if 'show' in args:
                        return json.dumps(self.plan()).encode()
                    if 'apply' in args:
                        self.assertEqual(Path(args[-1]).read_bytes(), b'exact-plan')
                    if 'output' in args:
                        return b'{"domain":"stockspoon-lab.pattie.cloud"}'
                if args[:3] == ['aws', 's3', 'cp']:
                    if args[3].startswith('s3://'):
                        Path(args[4]).write_bytes(files[args[3]])
                    else:
                        files[args[4]] = Path(args[3]).read_bytes()
                return b''

            with patch.object(b, 'command', side_effect=command), patch.object(b, 'seed_evidence', return_value=self.evidence()):
                b.run('plan', env)
                env['LAB_APPROVED_DIGEST'] = output.read_text().strip().split('=')[1]
                b.run('execute', env)
            self.assertEqual(sum('apply' in args for args in calls), 1)
            self.assertIn('s3://' + self.c['bucket'] + '/bootstrap/outputs.json', files)

    def test_gate_rejects_missing_reviewer_and_nonmain_deployment_policy(self):
        for rules, policies in (([], [{'name': 'main', 'type': 'branch'}]),
                                ([{'type': 'required_reviewers', 'reviewers': [{'id': 1}]}], [{'name': '*', 'type': 'branch'}])):
            e = {'can_admins_bypass': False, 'protection_rules': rules, 'deployment_branch_policy': {'custom_branch_policies': True}}
            with patch.object(b, 'command', side_effect=[json.dumps(e), json.dumps({'branch_policies': policies})]), self.assertRaises(ValueError):
                b.gate(self.env)


if __name__ == '__main__':
    unittest.main()
