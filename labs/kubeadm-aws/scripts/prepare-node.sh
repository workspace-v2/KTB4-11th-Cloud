# Invoked by cloud-init on newly created, dedicated lab instances only.
set -euo pipefail
[ "$(uname -s)" = Linux ] && [ "$(uname -m)" = aarch64 ]
case "${LAB_ROLE:?}" in control|worker|data) ;; *) exit 2;; esac
[[ "${LAB_NODE_NAME:?}" =~ ^stockspoon-lab[a-z0-9-]+-(cp-[123]|worker-[123]|data)$ ]]
# Verify identity without exporting credentials or logging IMDS tokens.
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
imds_token=$(curl -fsS --connect-timeout 3 -X PUT -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' http://169.254.169.254/latest/api/token)
curl -fsS --connect-timeout 3 -H "X-aws-ec2-metadata-token: $imds_token" http://169.254.169.254/latest/dynamic/instance-identity/document > "$work/identity.json"
unset imds_token
python3 - "$work/identity.json" "$LAB_ACCOUNT_ID" <<'PY'
import json,sys
x=json.load(open(sys.argv[1]));assert x['accountId']==sys.argv[2] and x['region']=='ap-northeast-2'
PY
hostnamectl set-hostname "$LAB_NODE_NAME"
install -d -m 0700 /etc/stockspoon-lab
printf '{"role":"%s","name":"%s"}\n' "$LAB_ROLE" "$LAB_NODE_NAME" > /etc/stockspoon-lab/identity.json
chmod 0600 /etc/stockspoon-lab/identity.json
export DEBIAN_FRONTEND=noninteractive
apt-get -o Acquire::Retries=3 update
apt-get -o DPkg::Lock::Timeout=180 install -y ca-certificates curl gpg conntrack socat
# Ubuntu 24.04 does not provide an awscli apt candidate. Pin the official ARM64 v2 bundle.
if command -v aws >/dev/null 2>&1; then
  aws --version 2>&1 | grep -q '^aws-cli/2.36.14 '
else
  curl -fsSL --retry 3 https://awscli.amazonaws.com/awscli-exe-linux-aarch64-2.36.14.zip -o "$work/awscli.zip"
  printf '61e2fb72b36dc0ad98912b3a7b7469c886b90ea703f1096428a152ab09babd8a  %s\n' "$work/awscli.zip" | sha256sum -c -
  python3 - "$work/awscli.zip" "$work" <<'AWSZIP'
import sys,zipfile
with zipfile.ZipFile(sys.argv[1]) as archive:
    archive.extractall(sys.argv[2])
AWSZIP
  chmod -R u+rx "$work/aws"
  "$work/aws/install" --install-dir /usr/local/aws-cli --bin-dir /usr/local/bin
  aws --version 2>&1 | grep -q '^aws-cli/2.36.14 '
fi
# The pinned Ubuntu AMI must already include its SSM agent.
if systemctl list-unit-files snap.amazon-ssm-agent.amazon-ssm-agent.service --no-legend | grep -q snap.amazon; then
  systemctl enable --now snap.amazon-ssm-agent.amazon-ssm-agent.service
else
  systemctl enable --now amazon-ssm-agent.service
fi
curl -fsSL --retry 3 https://github.com/containerd/nerdctl/releases/download/v2.3.5/nerdctl-full-2.3.5-linux-arm64.tar.gz -o "$work/runtime.tgz"
printf '6e4b687f1d138e750a3c8372abc0f81d3d7490b6359c48c0562fc7dfe98859b2  %s\n' "$work/runtime.tgz" | sha256sum -c -
tar -C /usr/local -xzf "$work/runtime.tgz"
modprobe overlay
install -d /etc/containerd
containerd config default > /etc/containerd/config.toml
sed -i 's/SystemdCgroup = false/SystemdCgroup = true/' /etc/containerd/config.toml
systemctl daemon-reload
systemctl enable --now containerd
if [ "$LAB_ROLE" != data ]; then
  swapoff -a
  sed -i.bak '/[[:space:]]swap[[:space:]]/s/^/#/' /etc/fstab
  printf 'overlay\nbr_netfilter\n' > /etc/modules-load.d/stockspoon-lab.conf
  modprobe br_netfilter
  printf 'net.ipv4.ip_forward=1\nnet.bridge.bridge-nf-call-iptables=1\nnet.bridge.bridge-nf-call-ip6tables=1\n' > /etc/sysctl.d/99-stockspoon-lab.conf
  sysctl --system
  install -d -m 0755 /etc/apt/keyrings
  curl -fsSL --retry 3 https://pkgs.k8s.io/core:/stable:/v1.37/deb/Release.key | gpg --batch --yes --dearmor -o /etc/apt/keyrings/stockspoon-kubernetes.gpg
  printf 'deb [signed-by=/etc/apt/keyrings/stockspoon-kubernetes.gpg] https://pkgs.k8s.io/core:/stable:/v1.37/deb/ /\n' > /etc/apt/sources.list.d/stockspoon-kubernetes.list
  apt-get -o Acquire::Retries=3 update
  apt-get -o DPkg::Lock::Timeout=180 install -y kubelet=1.37.4-1.1 kubeadm=1.37.4-1.1 kubectl=1.37.4-1.1
  apt-mark hold kubelet kubeadm kubectl
  systemctl enable kubelet
fi
containerd config dump | grep 'SystemdCgroup = true'
printf 'prepared\n' > /etc/stockspoon-lab/prepared
