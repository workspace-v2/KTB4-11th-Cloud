# StockSpoon 전용 AWS kubeadm 실습 root

Issue #25, 선행 [계획 PR#24](https://github.com/workspace-v2/KTB4-11th-Cloud/pull/24). **구현·모의 검증·승인 전 생성 plan용**이다. 이 코드를 실행한 사실을 AWS 클러스터 구축/HA 검증으로 표현하지 않는다. 운영/참조/원본 저장소를 변경하지 않는다.

## 변경 경계

- 서울의 전용VPC/subnet3·CP3/worker3/data1·internal API NLB·앱 ALB·SSM용 role·ECR2개와 data EBS만 선언한다. 기존 remote state 참조·기존VPC/DB 수정·bastion/NAT/EIP 생성은 없다.
- AWS provider6.65.0은 기존 Cloud의 고정 lock과 맞췄다. 새 의존성 버전 업데이트가 아니다. Context7은 해당 요청에6.66.0 문서를 반환했으므로 실제6.65.0 validate/test/plan 결과와 참고 문서를 구분한다.
- 새로운 `.github/workflows/kubeadm-lab.yml`은 PR에서 자격증명 없이 모의검증, 수동 실행에서 **읽기 전용 plan만** 수행한다. 기존 main 자동apply/root 매핑은 변경하지 않는다. apply/destroy 명령은 workflow에 없다.
- 현재 root는 초기 검토용 로컬 state다. 기존 state파일이 있으면 무조건 새 환경으로 간주하지 않는다. 원시 plan/state는 공개하지 않는다. 실제 apply 전 전용 원격 state·locking·제한된 CD apply 역할/승인/정리 경로를 별도 구현·확인한다. local state 검토 plan을 바로 운영 CD에 전달하지 않는다.
- 계정 allowlist, 고정 ARM64 AMI·Canonical owner,3AZ·전용prefix·허용 /32·IMDSv2·encrypted gp3·Standard credits를 사용한다. 만료 태그는 자동정리가 아니다. TTL/정리job과 비용 감시는 apply 전 준비해야 한다.

## 로컬/CI 검증

```bash
terraform -chdir=labs/kubeadm-aws init -backend=false -input=false -lockfile=readonly
terraform -chdir=labs/kubeadm-aws fmt -check -recursive
terraform -chdir=labs/kubeadm-aws validate
terraform -chdir=labs/kubeadm-aws test -no-color
bash -n labs/kubeadm-aws/scripts/prepare-node.sh
python3 -m unittest discover -s labs/kubeadm-aws/tests -p 'test_*.py' -v
```

Terraform test의 provider는mock이며command=plan만 사용한다. 노드/격리·닫힌 기본 접근·IMDS/암호화/credit·불변태그와 광범위허용/중복AZ/Service CIDR중첩/다른계정인증서 거절을 검증한다. Python은CApin/CP키분리/0600덮어쓰기금지와create-only review의거절조건을검증한다. 이 테스트는EC2 실제boot/SSM/etcd/네트워크 검증이 아니다.

## 승인 전 실제 plan

대상은 사용자가 지정한 `personal-project`, region서울이다. 계정의 전체ID·인벤토리·tfvars·rawplan은0700경로/0600파일에만 둔다. 공개파일에는 합성 account ID만 사용한다.

1. STS로계정확인,3AZ와t4g.medium/large제공·CanonicalUbuntu24.04ARM64AMI·기존VPC/Pod/Service범위충돌·동일prefix자원·현재실행vCPU+요청14/quota를조회한다. AMI를latest별칭그대로저장하지않고확인된ID를입력에고정한다. 제공목록은실제런칭용량확보보장이아니다.
2. private `inputs.json`에 expected_account_id/ami_id/availability_zones/owner/expires_at을쓴다. 계획만료는최대24시간이며검토/실행지연시다시조회/plan한다. profile을묵시적default로선택하지않는다.
3. 작업root에기존state가없는지확인하고아래명령을실행한다. 실제수정권한이있더라도plan만실행한다.

```bash
umask 077
# TASK_PRIVATE_DIR는 사전에 만든0700전용경로, inputs.json은실제조회로준비한0600파일이다.
AWS_PROFILE=personal-project terraform -chdir=labs/kubeadm-aws plan -input=false -no-color \
  -var-file="$TASK_PRIVATE_DIR/inputs.json" -out="$TASK_PRIVATE_DIR/create.tfplan" > "$TASK_PRIVATE_DIR/plan.log" 2>&1
terraform -chdir=labs/kubeadm-aws show -json "$TASK_PRIVATE_DIR/create.tfplan" > "$TASK_PRIVATE_DIR/plan.json"
python3 labs/kubeadm-aws/scripts/review_plan.py "$TASK_PRIVATE_DIR/plan.json"
```

검토 도구는fresh create-only·노드종류·IMDS/암호화·VPC/subnet수·공개/32HTTPS·privateAPI·NLB self-connect·24h만료를검사한다. 변경/삭제/교체를거절하고account전체ID나user-data를출력하지않는다. IAM apply권한·snapshot/데이터복구·bootstrap성공·예산상한을증명하는도구가아니다. 미등록자원까지태그확인/현재quota를검토해야한다.

## 신규 게스트 설치와 kubeadm 절차

`user_data`는계정/리전/ARM64를IMDSv2로확인하고hostname/전용identity를기록한다. checksum고정 nerdctl-full2.3.5(containerd2.3.3)·systemd cgroup, kubeadm/kubelet/kubectl1.37.4-1.1을설치/hold한다. data호스트는kubelet을설치하지않는다. 검토한cluster.py가 `/usr/local/lib/stockspoon-lab/cluster.py`에같이배치된다. raw user-data16KiB초과는plan검증에서거절한다. join비밀값은Terraform/user-data에없다. SSMagent는고정AMI에이미있어야하며없으면bootstrap실패로남긴다.

실제생성승인/CD반영후관리자는SSM으로각노드의cloud-init/identity/버전/IMDS/SSM와NLB healthy대상을먼저확인한다. 다음명령은아직실행하지않았다.

```bash
# 첫CP에서실행. API_ENDPOINT는전용internal NLB의DNS:6443이다.
sudo python3 /usr/local/lib/stockspoon-lab/cluster.py init --endpoint "$API_ENDPOINT" --bundle /run/lab-join.json
# 나머지CP2개에0600 CP bundle을승인된보안관리채널로전달한후각각실행
sudo python3 /usr/local/lib/stockspoon-lab/cluster.py join --bundle /run/lab-join.json
# 워커3개에는 CP key가없는 .worker bundle만전달한다.
sudo python3 /usr/local/lib/stockspoon-lab/cluster.py join --bundle /run/lab-worker-join.json
# 전체가입후첫CP에서token/certificate-upload Secret과남은로컬bundle을폐기
sudo python3 /usr/local/lib/stockspoon-lab/cluster.py revoke --bundle /run/lab-join.json
```

init은새첫CP만허용하고기존admin.conf/kubelet.conf를덮어쓰거나reset하지않는다. CP용bundle과`.worker`용파일은0600으로분리한다. 워커에CPkey가있는bundle을주면거절한다. Join은CAhash를고정하고입력/config파일을정리한다. 전체가입전토큰을폐기하면후속가입이실패하며새증명발행절차를별도로검토해야한다. 기본token TTL30분/upload된cert는kubeadm의시간제한을따른다.

**비밀bundle의노드간전달은자동화하지않았다.** 일반SSM RunCommand Parameters·CI로그·Git·공개artifact·공유NFS에token/certkey를넣지않는다. 세션로그정책까지확인한승인된보안관리채널이준비되기전init/join을진행하지않는다. 이단계를원격완전자동구축완료로표현하지않는다.

초기CNI는고정Flannel0.28.4SHA를검증한후실제primary NIC를명시한다. CP taint는제거하지않는다. NLB target TCP6443연결과Kubernetes readiness는구분한다. CP3/워커3 Ready·etcd3 healthy·교차노드통신을따로검증한다. data EBS는**자동format/mount하지않는다**. 실제볼륨ID·빈볼륨·root와의구분/정리승인을확인한후명시적으로준비한다. DB/업무앱/관측/GitOps Helm배포는후속작업이다.

## 앱 접근·CI와 남은 선행 조건

인증서와client/32가없으면ALB에HTTPS listener/허용규칙이없고업무접근은닫혀있다. HTTP로JWT나업무API를노출하는fallback은없다. 승인된ACM인증서/실습도메인과clientCIDR을확정해야한다. Traefik NodePort32080의 `/ping`은ingress프로세스health용이며업무readiness를대신하지않는다. controller배포/포트/path가맞는지후속검증한다.

GitHub수동plan은 `AWS_KUBEADM_LAB_PLAN_ROLE_ARN`, `AWS_KUBEADM_LAB_ACCOUNT_ID`, `AWS_KUBEADM_LAB_AMI_ID`, `AWS_KUBEADM_LAB_AZS`(JSON배열), `AWS_KUBEADM_LAB_OWNER`가필요하다. 변수가없으면자격증명을가정하기전실패한다. role은읽기전용및선택계정/OIDC대상으로제한해야한다. **조회시repo변수목록은비어있어원격실제plan경로는아직준비되지않았다.** 이번PR의CI성공은offline검증이다. role생성/변수설정/수동실제plan은실행하지않는다.

실제apply전에는전용S3 state/lock·보호된CD승인/역할·정리계약·24h비용승인·TLS/클라이언트·이미지발행/스캔/ARM64검증·비밀전달경로를완료해야한다. 일회용DB서버/로그PV의단일장애지점을명시하고기존환경은그대로보존한다. apply/destroy/노드장애주입·FIS는이번작업에포함하지않는다.
