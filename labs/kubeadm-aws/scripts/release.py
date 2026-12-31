#!/usr/bin/env python3
"""Called only by disabled-by-default manual CD; raw plans stay in private S3."""
import argparse
from datetime import datetime, timezone, timedelta
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import tempfile
from execution_gate import validate_metadata, cleanup_review, approved_digest
from review_plan import review, pinned_state, pinned_bootstrap


class CommandFailure(RuntimeError):
    """Keep useful stage/error codes, never argv values or captured output."""
    def __init__(self, args, exit_code, stderr):
        program = Path(args[0]).name
        stage = program if program in ('terraform', 'aws', 'gh') else 'command'
        if program == 'terraform':
            operation = next((a for a in args[1:] if a in ('init', 'plan', 'show', 'apply', 'output')), '')
            stage += ' ' + operation if operation else ''
        elif program == 'aws':
            safe_operations = {
                'sts': {'get-caller-identity'},
                'ec2': {'describe-images', 'run-instances', 'authorize-security-group-ingress', 'authorize-security-group-egress'},
                'kms': {'describe-key', 'get-key-policy', 'get-key-rotation-status', 'list-resource-tags'},
                'acm': {'describe-certificate', 'list-tags-for-certificate'},
                's3api': {'get-bucket-location', 'get-bucket-versioning', 'get-bucket-encryption', 'get-public-access-block', 'get-bucket-policy', 'get-bucket-tagging'},
                's3': {'cp'}, 'ecr': {'list-images', 'batch-delete-image'}, 'ssm': {'delete-parameters'},
            }
            for i, token in enumerate(args[:-1]):
                if token in safe_operations and args[i+1] in safe_operations[token]:
                    stage += ' ' + token + ' ' + args[i+1]
                    break
        codes = {'DryRunOperation', 'AccessDenied', 'AccessDeniedException', 'UnauthorizedOperation', 'NoSuchEntity',
                 'NoSuchBucket', 'NotFound', 'ValidationError', 'InvalidParameterValue',
                 'InvalidParameterException', 'InvalidIdentityToken', 'ExpiredToken', 'Throttling',
                 'ResourceNotFoundException', 'InvalidClientTokenId'}
        found = re.findall(r'(?:error occurred \(|api error )([A-Za-z0-9]+)', stderr.decode(errors='replace'))
        error_code = next((c for c in found if c in codes), None)
        self.stage, self.exit_code, self.aws_error_code = stage, exit_code, error_code
        super().__init__(f'{stage} failed (exit {exit_code}' + (f'; AWS {error_code}' if error_code else '') + '); raw output suppressed')


def command(args, data=None):
    p=subprocess.run(args,input=data,capture_output=True,timeout=1200)
    if p.returncode:raise CommandFailure(args, p.returncode, p.stderr)
    return p.stdout


def aws(service, operation, request):
    with tempfile.TemporaryDirectory(prefix='stockspoon-request-') as directory:
        request_path=Path(directory)/'request.json'
        fd=os.open(request_path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'w') as stream:json.dump(request,stream)
        return json.loads(command(['aws','--region','ap-northeast-2',service,operation,'--cli-input-json','file://'+str(request_path),'--output','json']))


def verify_launch_permissions(plan):
    checked=0
    for row in plan.get('resource_changes',[]):
        if row.get('type')!='aws_instance' or row['change']['actions']!=['create']:
            continue
        a=row['change']['after']
        if not a.get('subnet_id') or not a.get('vpc_security_group_ids') or not a.get('iam_instance_profile'):
            raise ValueError('Recovery DryRun needs the reviewed network and instance profile to exist')
        image=aws('ec2','describe-images',{'ImageIds':[a['ami']]})['Images']
        if len(image)!=1 or image[0]['OwnerId']!='099720109477' or image[0]['Architecture']!='arm64' or image[0]['State']!='available':
            raise ValueError('DryRun image differs from the verified Canonical ARM64 contract')
        block=a['root_block_device'][0]
        tags=lambda values:[{'Key':k,'Value':v} for k,v in values.items()]
        request={'DryRun':True,'ImageId':a['ami'],'InstanceType':a['instance_type'],'MinCount':1,'MaxCount':1,
            'IamInstanceProfile':{'Name':a['iam_instance_profile']},
            'NetworkInterfaces':[{'DeviceIndex':0,'SubnetId':a['subnet_id'],'Groups':a['vpc_security_group_ids'],'AssociatePublicIpAddress':True,'DeleteOnTermination':True}],
            'MetadataOptions':{'HttpTokens':'required','HttpPutResponseHopLimit':1},
            'BlockDeviceMappings':[{'DeviceName':image[0]['RootDeviceName'],'Ebs':{'Encrypted':True,'DeleteOnTermination':True,'VolumeSize':block['volume_size'],'VolumeType':'gp3'}}],
            'TagSpecifications':[{'ResourceType':'instance','Tags':tags(a['tags_all'])},{'ResourceType':'volume','Tags':tags(block.get('tags') or a['tags_all'])}]}
        try:aws('ec2','run-instances',request)
        except CommandFailure as error:
            if error.aws_error_code!='DryRunOperation':raise
        else:raise ValueError('AWS did not return the required non-mutating DryRun confirmation')
        checked+=1
    return checked


def verify_rule_permissions(plan):
    checked=0
    operations={'aws_vpc_security_group_ingress_rule':'authorize-security-group-ingress','aws_vpc_security_group_egress_rule':'authorize-security-group-egress'}
    for row in plan.get('resource_changes',[]):
        if row.get('type') not in operations or row['change']['actions']!=['create']:
            continue
        a=row['change']['after']
        if not a.get('security_group_id'):
            raise ValueError('Recovery rule DryRun requires the reviewed existing SG')
        permission={'IpProtocol':a['ip_protocol']}
        for field,target in [('from_port','FromPort'),('to_port','ToPort')]:
            if a.get(field) is not None:permission[target]=a[field]
        if a.get('referenced_security_group_id'):
            permission['UserIdGroupPairs']=[{'GroupId':a['referenced_security_group_id']}]
        elif a.get('cidr_ipv4'):
            permission['IpRanges']=[{'CidrIp':a['cidr_ipv4']}]
        else:raise ValueError('Unreviewed rule target; no default permission is inferred')
        request={'DryRun':True,'GroupId':a['security_group_id'],'IpPermissions':[permission],
            'TagSpecifications':[{'ResourceType':'security-group-rule','Tags':[{'Key':k,'Value':v} for k,v in a['tags_all'].items()]}]}
        try:aws('ec2',operations[row['type']],request)
        except CommandFailure as error:
            if error.aws_error_code!='DryRunOperation':raise
        else:raise ValueError('AWS did not confirm a non-mutating rule DryRun')
        checked+=1
    return checked


def main():
    p=argparse.ArgumentParser();p.add_argument('phase',choices=['plan','execute']);p.add_argument('--operation',choices=['apply','cleanup'],required=True);a=p.parse_args();os.umask(0o077)
    account=os.environ['LAB_ACCOUNT'];bucket=os.environ['LAB_STATE_BUCKET'];sha=os.environ['GITHUB_SHA'];run=os.environ['GITHUB_RUN_ID']+'/'+os.environ['GITHUB_RUN_ATTEMPT'];prefix='stockspoon-lab25'
    if os.environ.get('GITHUB_REPOSITORY')!='workspace-v2/KTB4-11th-Cloud' or os.environ.get('GITHUB_REF')!='refs/heads/main':raise ValueError('Only the reviewed main repository/ref')
    if bucket!=f'{prefix}-state-{account}':raise ValueError('Unreviewed backend bucket')
    if aws('sts','get-caller-identity',{})['Account']!=account:raise ValueError('Wrong account')
    with tempfile.TemporaryDirectory(prefix='kubeadm-release-') as d:
        work=Path(d);source=Path(__file__).resolve().parents[1];root=work/'root'
        shutil.copytree(source,root,ignore=shutil.ignore_patterns('.terraform','*.tfstate*','__pycache__'))
        raw_manifest=work/'manifest.json';command(['aws','s3','cp',f's3://{bucket}/bootstrap/outputs.json',str(raw_manifest),'--only-show-errors'])
        manifest=json.loads(raw_manifest.read_text())
        if manifest['account_id']!=account or manifest['bucket']!=bucket or manifest['domain']!='stockspoon-lab.pattie.cloud':raise ValueError('Bootstrap manifest mismatch')
        versioning=aws('s3api','get-bucket-versioning',{'Bucket':bucket})
        if versioning.get('Status')!='Enabled':raise ValueError('Versioned state required')
        block=aws('s3api','get-public-access-block',{'Bucket':bucket})['PublicAccessBlockConfiguration']
        if not all(block.get(k) for k in ('BlockPublicAcls','IgnorePublicAcls','BlockPublicPolicy','RestrictPublicBuckets')):raise ValueError('State public-access protection missing')
        encryption=aws('s3api','get-bucket-encryption',{'Bucket':bucket})['ServerSideEncryptionConfiguration']['Rules']
        if not any(r['ApplyServerSideEncryptionByDefault']['SSEAlgorithm']=='AES256' for r in encryption):raise ValueError('State encryption drifted')
        (root/'backend.tf').write_text('terraform {\n backend "s3" {}\n}\n')
        backend={'bucket':bucket,'key':'kubeadm/terraform.tfstate','region':'ap-northeast-2','encrypt':True,'use_lockfile':True,'allowed_account_ids':[account]}
        (work/'backend.json').write_text(json.dumps(backend))
        command(['terraform','-chdir='+str(root),'init','-input=false','-lockfile=readonly','-backend-config='+str(work/'backend.json')])
        key=f'reviews/{sha}/{run}/{a.operation}'
        planfile=work/'review.tfplan';metafile=work/'review.json'
        if a.phase=='plan':
            retained={}
            bootstrap={}
            recovery_digest=os.environ.get('LAB_RESUME_STATE_SHA256','')
            if a.operation=='apply' and recovery_digest:
                snapshot=work/'recovery-state.json'
                command(['aws','s3','cp',f's3://{bucket}/kubeadm/terraform.tfstate',str(snapshot),'--only-show-errors'])
                retained=pinned_state(snapshot.read_bytes(),recovery_digest,account)
                bootstrap=pinned_bootstrap(snapshot.read_bytes(),recovery_digest,account)
            inputs={'expected_account_id':account,'ami_id':os.environ['LAB_AMI'],'availability_zones':json.loads(os.environ['LAB_AZS']),'owner':os.environ['LAB_OWNER'],'expires_at':os.environ.get('LAB_EXPIRES_AT') or (datetime.now(timezone.utc)+timedelta(hours=24)).isoformat(),'certificate_arn':manifest['certificate_arn'],'hosted_zone_id':manifest['hosted_zone_id'],'client_cidrs':json.loads(os.environ['LAB_CLIENT_CIDRS'])}
            inputs['retained_node_bootstrap']=bootstrap
            (work/'inputs.json').write_text(json.dumps(inputs))
            cmd=['terraform','-chdir='+str(root),'plan','-input=false','-lock-timeout=60s','-var-file='+str(work/'inputs.json'),'-out='+str(planfile)]
            if a.operation=='cleanup':cmd.append('-destroy')
            command(cmd)
            plan=json.loads(command(['terraform','-chdir='+str(root),'show','-json',str(planfile)]))
            summary=review(plan,retained=retained) if a.operation=='apply' else cleanup_review(plan)
            metadata={'source_sha':sha,'run_id':run,'operation':a.operation,'sha256':hashlib.sha256(planfile.read_bytes()).hexdigest(),'expires_at':(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat(),'summary':summary,'retained':retained}
            metafile.write_text(json.dumps(metadata))
            command(['aws','s3','cp',str(planfile),f's3://{bucket}/{key}.tfplan','--sse','AES256','--only-show-errors'])
            command(['aws','s3','cp',str(metafile),f's3://{bucket}/{key}.json','--sse','AES256','--only-show-errors'])
            with open(os.environ['GITHUB_OUTPUT'],'a') as output:
                output.write('plan_sha256='+metadata['sha256']+'\n')
            print(json.dumps(summary))
        else:
            if os.environ.get('LAB_EXECUTION_ENABLED')!='true' or os.environ.get('LAB_CONFIRM')!=prefix:raise ValueError('Execution disabled or lab confirmation missing')
            if a.operation=='cleanup' and os.environ.get('LAB_BACKUP_ACK')!='true':raise ValueError('Backup/evidence acknowledgement required')
            command(['aws','s3','cp',f's3://{bucket}/{key}.tfplan',str(planfile),'--only-show-errors'])
            command(['aws','s3','cp',f's3://{bucket}/{key}.json',str(metafile),'--only-show-errors'])
            metadata=json.loads(metafile.read_text())
            approved_digest(metadata,os.environ.get('LAB_EXPECTED_PLAN_SHA256'))
            validate_metadata(metadata,planfile.read_bytes(),sha,run,a.operation)
            plan=json.loads(command(['terraform','-chdir='+str(root),'show','-json',str(planfile)]))
            if a.operation=='apply':review(plan,retained=metadata.get('retained',{}))
            else:
                cleanup_review(plan)
                # Explicit cleanup approval covers lab-only image/temporary-secret removal.
                for repo in ['backend','market-http']:
                    name=prefix+'/'+repo
                    images=aws('ecr','list-images',{'repositoryName':name})['imageIds']
                    for i in range(0,len(images),100):
                        result=aws('ecr','batch-delete-image',{'repositoryName':name,'imageIds':images[i:i+100]})
                        if result.get('failures'):raise RuntimeError('Lab registry cleanup incomplete')
                aws('ssm','delete-parameters',{'Names':['/'+prefix+'/join/control','/'+prefix+'/join/worker']})
            if a.operation=='apply' and metadata.get('retained'):
                print('Non-mutating launch permission checks:',verify_launch_permissions(plan))
                print('Non-mutating SG-rule permission checks:',verify_rule_permissions(plan))
            command(['terraform','-chdir='+str(root),'apply','-input=false',str(planfile)])
            print('Approved workload '+a.operation+' finished; bootstrap remains retained')


if __name__=='__main__':
    try:main()
    except CommandFailure as error:raise SystemExit(str(error))
