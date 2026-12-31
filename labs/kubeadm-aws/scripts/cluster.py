#!/usr/bin/env python3
"""Run inside an approved new lab guest. Never executes remote AWS calls or reset."""
import argparse
from datetime import datetime, timezone, timedelta
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import urllib.request

VERSION = 'v1.37.4'
FLANNEL_URL = 'https://raw.githubusercontent.com/flannel-io/flannel/v0.28.4/Documentation/kube-flannel.yml'
FLANNEL_SHA = '0bd380eb4954227c903bdea96dc9254650badd2d45ebe31978a47c3ffe2e9727'


def execute(command, data=None):
    result = subprocess.run(command, input=data, capture_output=True, timeout=900)
    if result.returncode:
        # Raw output may contain join credentials; never put it into public exception text.
        raise RuntimeError(f'{command[0]} failed ({result.returncode}); inspect guest system logs privately')
    return result.stdout.decode()


def registration(name, ip):
    ipaddress.IPv4Address(ip)
    if not re.fullmatch(r'stockspoon-lab[a-z0-9-]+-(cp-[123]|worker-[123])', name):
        raise ValueError('Unexpected node name')
    return {'name': name, 'criSocket': 'unix:///run/containerd/containerd.sock', 'kubeletExtraArgs': [{'name': 'node-ip', 'value': ip}]}


def endpoint(value):
    if not re.fullmatch(r'[a-zA-Z0-9.-]+\.elb\.ap-northeast-2\.amazonaws\.com:6443', value):
        raise ValueError('Use the explicit internal NLB DNS:6443')
    return value


def join_configuration(bundle, name, ip, role):
    endpoint(bundle['endpoint'])
    if not re.fullmatch(r'[a-z0-9]{6}\.[a-z0-9]{16}', bundle['token']):
        raise ValueError('Invalid bootstrap token')
    if not re.fullmatch(r'sha256:[a-f0-9]{64}', bundle['ca_hash']):
        raise ValueError('CA pin required; unsafe discovery is never used')
    config = {'apiVersion': 'kubeadm.k8s.io/v1beta4', 'kind': 'JoinConfiguration', 'nodeRegistration': registration(name, ip), 'discovery': {'bootstrapToken': {'apiServerEndpoint': bundle['endpoint'], 'token': bundle['token'], 'caCertHashes': [bundle['ca_hash']]}}}
    if role == 'control':
        if not re.fullmatch(r'[a-f0-9]{64}', bundle.get('certificate_key', '')):
            raise ValueError('Control-plane certificate key required')
        config['controlPlane'] = {'localAPIEndpoint': {'advertiseAddress': ip, 'bindPort': 6443}, 'certificateKey': bundle['certificate_key']}
    elif role != 'worker':
        raise ValueError('Data host cannot join the cluster')
    elif 'certificate_key' in bundle:
        raise ValueError('Use a worker-only bundle without the control-plane key')
    return config


def write_private(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as stream:
        stream.write(text)


def init_configuration(name, ip, ep, token, key):
    endpoint(ep)
    return [
        {'apiVersion': 'kubeadm.k8s.io/v1beta4', 'kind': 'InitConfiguration', 'nodeRegistration': registration(name, ip), 'localAPIEndpoint': {'advertiseAddress': ip, 'bindPort': 6443}, 'certificateKey': key, 'bootstrapTokens': [{'token': token, 'ttl': '25m'}]},
        {'apiVersion': 'kubeadm.k8s.io/v1beta4', 'kind': 'ClusterConfiguration', 'kubernetesVersion': VERSION, 'clusterName': 'stockspoon-lab', 'controlPlaneEndpoint': ep, 'apiServer': {'certSANs': [ep.rsplit(':', 1)[0]]}, 'networking': {'podSubnet': '10.244.0.0/16', 'serviceSubnet': '10.96.0.0/12'}},
        {'apiVersion': 'kubelet.config.k8s.io/v1beta1', 'kind': 'KubeletConfiguration', 'cgroupDriver': 'systemd'}]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['init', 'join', 'revoke'])
    parser.add_argument('--endpoint')
    parser.add_argument('--bundle', type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    if os.geteuid() != 0 or os.uname().machine != 'aarch64':
        raise RuntimeError('Run as root in the dedicated ARM64 lab guest')
    identity = json.loads(Path('/etc/stockspoon-lab/identity.json').read_text())
    if not Path('/etc/stockspoon-lab/prepared').is_file():
        raise RuntimeError('Guest preparation incomplete')
    route = json.loads(execute(['ip', '-j', 'route', 'get', '1.1.1.1']))[0]
    ip, iface = route['prefsrc'], route['dev']
    role, name = identity['role'], identity['name']
    registration(name, ip)
    config_path = Path('/run/stockspoon-kubeadm-config.json')
    if args.action == 'init':
        if role != 'control' or not name.endswith('-cp-1') or Path('/etc/kubernetes/admin.conf').exists() or args.bundle.exists() or Path(str(args.bundle)+'.worker').exists():
            raise RuntimeError('Only a new first CP can init; existing state is never reset')
        ep = endpoint(args.endpoint or '')
        key = execute(['kubeadm', 'certs', 'certificate-key']).strip()
        token = secrets.token_hex(3)+'.'+secrets.token_hex(8)
        config = init_configuration(name, ip, ep, token, key)
        write_private(config_path, '\n---\n'.join(json.dumps(x) for x in config))
        try:
            execute(['kubeadm', 'init', '--config='+str(config_path), '--upload-certs', '--skip-token-print', '--skip-certificate-key-print'])
        finally:
            config_path.unlink()
        # OpenSSL extracts only the public CA key to derive the discovery pin.
        pub = execute(['openssl', 'x509', '-pubkey', '-in', '/etc/kubernetes/pki/ca.crt'])
        der = subprocess.run(['openssl', 'pkey', '-pubin', '-outform', 'DER'], input=pub.encode(), capture_output=True, check=True).stdout
        bundle = {'expires_at': (datetime.now(timezone.utc)+timedelta(minutes=25)).isoformat(), 'endpoint': ep, 'token': token, 'ca_hash': 'sha256:'+hashlib.sha256(der).hexdigest(), 'certificate_key': key}
        write_private(args.bundle, json.dumps(bundle))
        write_private(Path(str(args.bundle)+'.worker'), json.dumps({k:v for k,v in bundle.items() if k != 'certificate_key'}))
        with urllib.request.urlopen(FLANNEL_URL, timeout=60) as response:
            manifest = response.read()
        if hashlib.sha256(manifest).hexdigest() != FLANNEL_SHA:
            raise RuntimeError('CNI checksum mismatch; inspect partial init before resuming')
        needle = '        - --kube-subnet-mgr'
        if manifest.decode().count(needle) != 1:
            raise RuntimeError('Unexpected CNI manifest')
        manifest = manifest.decode().replace(needle, needle+'\n        - --iface='+iface).encode()
        execute(['kubectl', '--kubeconfig=/etc/kubernetes/admin.conf', 'apply', '-f', '-'], manifest)
    elif args.action == 'join':
        if Path('/etc/kubernetes/kubelet.conf').exists():
            raise RuntimeError('Already joined; no automatic reset')
        if args.bundle.stat().st_mode & 0o077:
            raise RuntimeError('Join bundle must be private (0600)')
        config = join_configuration(json.loads(args.bundle.read_text()), name, ip, role)
        write_private(config_path, json.dumps(config))
        try:
            execute(['kubeadm', 'join', '--config='+str(config_path)])
        finally:
            config_path.unlink()
            args.bundle.unlink()
    else:
        if role != 'control' or not Path('/etc/kubernetes/admin.conf').exists():
            raise RuntimeError('Revoke must run on the initialized CP')
        bundle = json.loads(args.bundle.read_text())
        execute(['kubeadm', 'token', 'delete', bundle['token'].split('.')[0]])
        execute(['kubectl', '--kubeconfig=/etc/kubernetes/admin.conf', '-n', 'kube-system', 'delete', 'secret', 'kubeadm-certs', '--ignore-not-found=true'])
        args.bundle.unlink()
        Path(str(args.bundle)+'.worker').unlink(missing_ok=True)
    print('Completed', args.action, 'without printing credentials')


if __name__ == '__main__':
    main()
