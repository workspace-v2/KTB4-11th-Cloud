"""Prepare the explicitly selected NEW lab EBS volume and isolated fixture services."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import time

ROOT=Path('/etc/stockspoon-lab/runtime')
MOUNT=Path('/srv/stockspoon-lab')


def run(args, data=None):
    p=subprocess.run(args,input=data,capture_output=True,timeout=600)
    if p.returncode:
        raise RuntimeError(f'{args[0]} failed with exit {p.returncode}; private guest inspection required')
    return p.stdout.decode()


def select_new_disk(devices, volume):
    if not re.fullmatch(r'vol-[a-f0-9]+',volume):raise ValueError('Explicit EBS volume ID required')
    matches=[x for x in devices if x.get('serial')==volume.replace('-','')]
    if len(matches)!=1:raise ValueError('Unique selected EBS disk required')
    x=matches[0]
    if x.get('type')!='disk' or x.get('fstype') or x.get('children') or any(x.get('mountpoints') or []) or x.get('size')!=40*1024**3:
        raise ValueError('Only an empty unmounted 40GiB disk can be initialized')
    if not re.fullmatch('/dev/nvme[0-9]+n1',x['path']):raise ValueError('Expected EBS NVMe disk')
    return x['path']


def private_env(name, values):
    p=ROOT/(name+'.env')
    if any('\n' in v for v in values.values()):raise ValueError('Invalid env input')
    p.write_text(''.join(k+'='+v+'\n' for k,v in values.items()));p.chmod(0o600)
    return str(p)


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--config',type=Path,required=True);parser.add_argument('--secrets',type=Path,required=True);a=parser.parse_args()
    os.umask(0o077)
    identity=json.loads(Path('/etc/stockspoon-lab/identity.json').read_text())
    if os.geteuid()!=0 or identity['role']!='data' or not identity['name'].endswith('-data'):
        raise RuntimeError('Dedicated lab data host only')
    cfg=json.loads(a.config.read_text());secret=json.loads(a.secrets.read_text())
    if a.secrets.stat().st_mode&0o077:raise RuntimeError('Private credentials required')
    if (ROOT/'data-prepared').exists():raise RuntimeError('Already prepared; inspect instead of resetting data')
    if run(['findmnt','-rn','-o','TARGET']).splitlines().count(str(MOUNT)):
        raise RuntimeError('Existing mount must be inspected')
    devices=json.loads(run(['lsblk','-bJ','-o','PATH,SERIAL,SIZE,FSTYPE,MOUNTPOINTS,TYPE']))['blockdevices']
    disk=select_new_disk(devices,cfg['data_volume'])
    signatures=json.loads(run(['wipefs','--json',disk]))['signatures']
    if signatures:raise RuntimeError('Never erase an existing filesystem')
    run(['mkfs.ext4','-F',disk]);MOUNT.mkdir(exist_ok=True)
    uuid=run(['blkid','-s','UUID','-o','value',disk]).strip()
    if not re.fullmatch('[a-f0-9-]{36}',uuid):raise RuntimeError('Invalid filesystem UUID')
    with Path('/etc/fstab').open('a') as f:f.write(f'UUID={uuid} {MOUNT} ext4 defaults,nofail 0 2\n')
    run(['mount',str(MOUNT)])
    refs=cfg['data_images']
    for key in ['mysql','postgres','questdb','valkey']:
        if not re.fullmatch(r'[a-zA-Z0-9./:_-]+@sha256:[a-f0-9]{64}',refs[key]):raise ValueError('Pinned images only')
        run(['nerdctl','pull','--platform','linux/arm64',refs[key]])
    for key in ['mysql','postgres','questdb']:(MOUNT/key).mkdir(mode=0o755, exist_ok=False)
    # PostgreSQL 18 drops to its DB user after creating PGDATA below this mount.
    # The parent must remain traversable; PGDATA itself is private (0700).
    (MOUNT/'postgres').chmod(0o755)
    mysql=private_env('mysql',{'MYSQL_ROOT_PASSWORD':secret['root'],'MYSQL_DATABASE':'stockspoon_lab','MYSQL_USER':'lab','MYSQL_PASSWORD':secret['database']})
    postgres=private_env('postgres',{'POSTGRES_USER':'lab','POSTGRES_PASSWORD':secret['database'],'POSTGRES_DB':'market_lab'})
    commands=[('mysql','1g',['--env-file',mysql,'-v',str(MOUNT/'mysql')+':/var/lib/mysql'],['--innodb-buffer-pool-size=128M']),
              ('postgres','512m',['--env-file',postgres,'-v',str(MOUNT/'postgres')+':/var/lib/postgresql'],['postgres','-c','shared_buffers=64MB','-c','max_connections=40']),
              ('questdb','1g',['-v',str(MOUNT/'questdb')+':/var/lib/questdb'],[]),
              ('valkey','128m',[],['valkey-server','--protected-mode','no','--save','','--appendonly','no'])]
    for name,memory,flags,args in commands:
        run(['nerdctl','run','-d','--name','stockspoon-lab-'+name,'--net','host','--restart','unless-stopped','--memory',memory,*flags,refs[name],*args])
    for _ in range(120):
        r=subprocess.run(['nerdctl','exec','stockspoon-lab-mysql','sh','-c','MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot -Nse "SELECT 1"'],capture_output=True)
        if r.returncode==0:break
        time.sleep(2)
    else:raise RuntimeError('MySQL startup timed out; do not reformat')
    tables=run(['nerdctl','exec','stockspoon-lab-mysql','sh','-c','MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot -Nse "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=\'stockspoon_lab\'"']).strip()
    if tables!='0':raise RuntimeError('Fixture DB must start empty')
    (ROOT/'data-prepared').write_text('new volume and empty fixture DB prepared\n')
    print(json.dumps({'services_started':4,'fixture_tables':0,'new_volume_initialized':True}))

if __name__=='__main__':main()
