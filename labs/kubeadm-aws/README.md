# StockSpoon 격리 kubeadm workload

선행 #25의 설치/IaC에 #27의 원격 state/CD/TLS/비밀 전달을 연결했다. [기반 준비와 전체 실행·정리 절차](../kubeadm-bootstrap/README.md)가 최신 기준이다. **코드/plan/모의검증만 수행했으며 실제 AWS 생성·가입·배포는 실행하지 않았다.**

이 root는 전용 VPC/3AZ·CP3/worker3/data1·API NLB/앱 ALB·registry·data EBS·전용 app alias를 소유한다. bootstrap의 S3/KMS/CD 역할·TLS 인증서·검증 CNAME은 이 state에 넣지 않는다. 기존 Cloud main apply/root mapping을 변경하지 않는다.

- 계정/Canonical ARM64 AMI·3AZ·전용prefix·/32·IMDSv2/hop1·암호화·Standardcredit를 확인한다. CP/worker/data 역할은 각각 별도 boundary/정책을 요구한다.
- raw 코드 bootstrap은gzip+base64 user-data로 전달하고 압축된16KiB 상한을 검사한다. token/certkey 값은 user-data/state에 없다. data 볼륨은 자동 format하지 않는다.
- `cluster.py`는 init/CPjoin/workerjoin CA pin·기존 상태 덮어쓰기 거절·private 파일/폐기를 제공한다. `join_secrets.py`는 역할별 단기 SecureString을 제한된 KMS로 전송한다. 실제 쓰기는 `--execute`가 있어야 한다.
- `execution_gate.py`와`release.py`는 required reviewer/main branch·private savedplan 출처/hash/기한·승인/백업 확인과 workload-only 정리를 제공한다. 현재 GitHub 환경/역할/변수는 아직 미설정이므로 실제 release는 준비 완료 상태가 아니다.
- 인증서/zone/허용IP가 없는 기존 로컬 승인 전 plan과, 발급 후 TLS/alias를 추가하는 remote plan을 구분한다. 존재하지 않는 certificate ARN으로 성공을 꾸미지 않는다.

```bash
terraform -chdir=labs/kubeadm-aws init -backend=false -input=false -lockfile=readonly
terraform -chdir=labs/kubeadm-aws fmt -check -recursive
terraform -chdir=labs/kubeadm-aws validate
terraform -chdir=labs/kubeadm-aws test -no-color
bash -n labs/kubeadm-aws/scripts/prepare-node.sh
python3 -m unittest discover -s labs/kubeadm-aws/tests -p 'test_*.py' -v
```

이 검증은 mock/단위검사다. 실제 ASG/EC2·네트워크/SSM·etcd/서비스 HA·SecureString 발행/회복 검증을 대신하지 않는다. 새 로컬 state의 실제 plan도 기존 자원/운영 state나 IAM apply 권한을 보장하지 않는다. source state에 비밀/계정 raw 자료를 남기지 않는다. 실제 plan/TF state는0700 경로/0600 파일로 제한한다.

bootstrap 후 CD는 private manifest를 읽고 임시 실행 디렉터리에만 `backend.tf`를 생성해 S3 `use_lockfile=true`로 초기화한다. source 디렉터리의 local 초기 검토 state를 운영에 사용하지 않는다. CD는 manual/main/기본 비활성으로 준비했고 실제 source YAML 존재와 환경 보호 설정은 별개로 검사한다.

다음은 구체 bootstrap 생성·GitHub 보호 설정·비용/정리 승인을 받은 뒤에만 진행한다. 설치/배포와 증거를 다시 확인하기 전 클러스터 구축/전환 완료로 기록하지 않는다.

## 초기 노드 설치 복구

Ubuntu 24.04의 apt 저장소에는 awscli 설치 후보가 없어 최초 설치가 중단될 수 있다. 공식 ARM64 CLI 2.36.14 ZIP을 SHA256으로 고정해 설치한다. 기존 aws 실행 파일이 다른 버전이면 덮어쓰지 않고 중단한다.

이미 생성된 실습 노드는 기존 cloud-init 스크립트의 SHA256·역할·이름과 미가입 상태를 확인하고, 이 한 가지 설치 블록만 패치한 임시 복구 스크립트로 재실행한다. 기존 cloud-init 실패 이력은 유지하며 reset/clean 또는 EC2 재생성을 하지 않는다. 이 소스 변경은 user_data의 향후 교체 plan을 유발할 수 있으므로 기존 노드에 Terraform apply로 전달하지 않는다. 현재 원격 설정과 state의 차이는 후속 정리 시 검토한다.

## 내부 Kubernetes API 경로와 기존 부팅 입력 보존

kubeadm 가입은 내부 NLB로 성공해도 in-cluster Kubernetes Service의 EndpointSlice는 CP 직접 주소를 사용한다. control·worker SG에서 control SG의 TCP6443을 허용해야 한다. NLB만 허용하면 노드 Ready 상태와 별개로 Flannel의 API 요청이 시간초과할 수 있다. 외부 API 공개나 data SG의 직접 접근은 허용하지 않는다.

복구 CD는 SHA256으로 고정한 실제 state의 소유권 검증 후, 기존 노드의 압축 user_data_base64를 `retained_node_bootstrap` 입력에 전달한다. 기존 부팅 기록을 유지하면서 새 노드는 수정된 설치 스크립트를 사용한다. ignore_changes나 target apply로 차이를 숨기지 않으며, 기존 자원은 ID와 속성 전체 no-op 검증을 통과해야 한다. 이 입력은 raw state와 함께 비공개로 취급한다. 노드의 실행 중 소프트웨어 업데이트는 SSM 검증 기록으로 별도 추적한다.

기존 user_data 속성에 sensitive 표시만 새로 붙어도 Terraform이 update로 분류한다. 이 부팅 입력은 실제 비밀값을 포함하지 않는 설치 코드·식별 metadata이므로 provider 속성의 기존 표시를 유지한다. 복구 입력 변수는 sensitive이고 raw plan/state/실제 식별자는 계속 비공개이며 속성 변경 gate를 완화하지 않는다.

## 최초 배포 실제 검증 순서

`verify_cni.py`는 전용 CP1에서6노드의 Flannel NetworkUnavailable=False와60초 이상 추가 재시작0을 확인한 뒤, 워커별 임시 Pod3개로 직접 Pod HTTP9건과 DNS/ClusterIP3건을 검증한다. 검증용 namespace는 정리하며 기존 같은 이름이 있으면 덮어쓰지 않는다.

격리 데이터 의존성4개와 빈 MySQL DB를 확인한 뒤 `deploy_workloads.py schema`를1회 실행한다. 스키마 전용 Deployment가 Ready가 되면 제거하고, 합성 user/account fixture를 넣은 뒤 `deploy_workloads.py deploy`로 일반 Deployment를 올린다. 일반 배포는 JPA create를 사용하지 않는다. PostgreSQL18의 bind 부모는0755로 탐색 가능하게 두며 실제 PGDATA의0700은 유지한다. 기존 데이터 삭제나 재귀 소유권 변경으로 복구하지 않는다.

`verify_runtime.py`는 worker의 일회성 Job에서 BE/market probe, 인증 없는 접근 거절과 합성 계좌 응답, market/gateway SSE snapshot→live를 검사한다. JWT는 Secret에서 전달하며 원문이나 계좌 본문을 출력하지 않는다. 이는 합성 최초 배포 검증이며 운영 전체 기능·실제 시세 feed·HA 장애 복구·배포 연속성 검증을 대신하지 않는다. ECR pull Secret은12시간 수명이므로 후속 서비스 CD에서 갱신 경로가 필요하다.
