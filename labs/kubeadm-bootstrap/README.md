# 생성 전 기반 준비 — Issue #27

이 root는 **원격 state·CD 권한·TLS·가입 비밀의 기반**만 소유한다. 실제 생성/권한 부여/DNS 변경은 아직 하지 않았다. workload root와 state를 분리하고 일반 실습 정리에서는 bucket·KMS·CD 역할·TLS를 제거하지 않는다.

## 준비된 내용과 검증 수준

- S3: public block·TLS-only·SSE-S3·versioning·force_destroy=false·prevent_destroy. workload key는 `kubeadm/terraform.tfstate`, native S3 lock은 `.tflock`이다. plan 역할은 state 읽기+lock 쓰기/삭제만, apply/cleanup은 해당 state 쓰기도 허용한다. state 본문 DeleteObject/DeleteBucket 권한은 주지 않는다.
- CD: 기존 GitHub OIDC를 조회해 사용하며 issuer를 새로 만들거나 수정하지 않는다. plan은 정확한 repo/main subject, apply/cleanup은 각각 전용 environment subject다. 각 단계의 실제 AWS 허용 범위는 `permissions.tf`에 있다. 인프라 plan의 lock/review artifact S3 쓰기를 엄밀한 AWS 전체 read-only라고 부르지 않는다.
- 노드: control/worker/data 별 managed policy를 권한 부여와 boundary에 같이 사용한다. worker는 worker parameter만, control은 control parameter/발행·폐기, data는 join/KMS 권한이 없다. CD는 node 역할 생성 시 해당 역할의 boundary를 필수로 지정한다.
- TLS: 사용자가 고른 `stockspoon-lab.pattie.cloud` 인증서와 새 검증 CNAME만 이 root에서 선언한다. 기존 발급 인증서·운영 레코드를 가져와 덮어쓰지 않는다. app A alias는 workload root가 소유하며 overwrite=false다.
- KMS: 전용 join alias, 회전, 삭제보호. node의 Encrypt/Decrypt는 해당 alias와 SSM ViaService/role별 PARAMETER_ARN으로 제한한다. Terraform은 SecureString 값을 생성/보관하지 않는다.

mock3개, workload mock6개, Python23개를 검증한다. 실제 계정에서 bootstrap 생성 plan20개·workload 생성 plan69개(인증서 발급 전 닫힌 상태)를 확인했다. 이 두 plan은 별도 단계이며 새 인증서 ARN이 발급된 뒤 TLS 포함 workload plan을 다시 작성해야 한다. 실제 API 호출/agent/lock 경합/remote apply/인증서 발급·Secret 전달은 미검증이다.

## 1. 최초 bootstrap 승인 전 검토

사용자가 지정한 personal-project/서울 계정만 사용한다. account ID·OIDC ARN·public pattie.cloud zone ID는 private0600 입력 파일에 고정한다. 원시 plan/상태/전체 계정 ID/현재 IP는 공개하지 않는다.

```bash
terraform -chdir=labs/kubeadm-bootstrap init -backend=false -lockfile=readonly
terraform -chdir=labs/kubeadm-bootstrap fmt -check -recursive
terraform -chdir=labs/kubeadm-bootstrap validate
terraform -chdir=labs/kubeadm-bootstrap test
# TASK_PRIVATE_DIR는0700경로이며 inputs는조회한실제값만담는다.
AWS_PROFILE=personal-project terraform -chdir=labs/kubeadm-bootstrap plan \
  -var-file="$TASK_PRIVATE_DIR/bootstrap-inputs.json" -out="$TASK_PRIVATE_DIR/bootstrap.tfplan"
```

S3/IAM/KMS/ACM/DNS가 실제 생성되므로 plan20개, 비용·만료/보관·기존 자원 영향0을 사람이 확인하고 별도 승인한다. 이 root를 기존 Cloud main 자동 apply에 등록하지 않았다. 최초 승인된 bootstrap 실행은 기존 권한을 가진 담당자가 수행하고, local state를 잃지 않도록 private 백업/remote migration까지 같은 승인 범위에 포함한다. 임의로 로컬 운영 apply를 실행하지 않는다. 최초 bootstrap용 승인 실행 경로는 생성 승인 때 확정해야 한다.

bootstrap 완료 후 본 root의 state는 같은 private bucket의 `bootstrap/terraform.tfstate`로 별도 이관하고 native lock을 사용한다. GitHub CD 역할에는 이 bootstrap state 접근 권한을 주지 않는다. `terraform init -migrate-state`는 실제 state 쓰기이므로 승인된 담당자가 원본/목적 key·lock/백업을 확인하고 실행한다. state key를 workload와 공유하지 않는다. 자동 force-unlock은 하지 않으며 잠금 소유자/중단 실행을 확인한다.

최종 `terraform output -json manifest`를 private 파일로 받아 state bucket의 `bootstrap/outputs.json`에 보관한다. 이 manifest에는 ARN·설정만 있으며 가입 token/certkey가 없어야 한다. CD는 manifest와 실제 계정을 대조하고 versioned bucket을 확인한다. manifest/plan/state 원문을 GitHub 공개 artifact에 올리지 않는다.

## 2. GitHub 환경과 CD 활성화

`github-environments.json`은 **실제 적용하지 않은** 구체 설정안이다. apply/cleanup마다 required reviewer와 main-only branch policy가 필요하다. 개인 프로젝트라 소유자가 직접 시작한 run을 승인할 수 있게 prevent_self_review=false를 제안했다. AI는 deployment approval을 자동 수행하지 않는다. 다른 리뷰어가 생기면 self-review 금지로 바꾸는 선택을 검토한다.

현재 실제 GitHub environment 목록과 repo 변수는 비어 있다. 환경 생성/권한·변수 설정도 자동 실행하지 않았다. 승인 후 설정을 적용하고 실제 GET 응답을 검사한다. source YAML이 environment를 참조한다는 사실만으로 보호가 설정됐다고 보지 않는다. unprotected/missing reviewer·wildcard/tag branch는 `execution_gate.py`가 AWS credentials 전에 거절한다.

필요 변수: AWS_KUBEADM_LAB_ACCOUNT_ID, PLAN/APPLY/CLEANUP_ROLE_ARN, AMI_ID, AZS(JSON), OWNER, LAB_STATE_BUCKET, LAB_CLIENT_CIDRS(JSON). 실제 현재 외부 IP를 확인해 private 입력에 /32로 준비했다. IP가 바뀌면 새 값을 확인해 재검토하며 /0로 넓히지 않는다. `LAB_BOOTSTRAP_READY`·`LAB_EXECUTION_ENABLED`는 초기 false이고, 기반 점검/생성 승인 뒤에만 true로 바꾼다.

`.github/workflows/kubeadm-release.yml`은 main 수동 전용이다. PR/push/cron에 실제 실행되지 않는다.

1. plan job이 전용 plan 역할로 remote state/lock을 사용한다. raw saved plan과 sourceSHA/runID/operation/hash/1시간기한 metadata를 private S3 `reviews/<SHA>/<run>/`에 저장하고 마스킹 요약만 공개한다.
2. apply/cleanup job은 execution flag·lab 확인문자열·required environment approval을 요구한다. cleanup은 evidence/backup 확인도 필수다.
3. environment 설정을 실제 조회해 reviewer/main-only를 검사한 뒤 해당 AWS 역할을 받는다. source/run/operation·plan bytes hash·기한을 검증하고 plan JSON을 재검토한 다음 정확한 saved plan만 apply한다. Terraform의 stale state 검사도 유지한다.
4. S3 review는 1일 만료·noncurrent1일 정리 대상으로 두지만 versioned object가 즉시 완전히 사라진다고 가정하지 않는다. state key에는 이 리뷰 만료 규칙을 적용하지 않는다.

아직 환경/역할/버킷이 없어 수동 release를 실행하지 않았다. 필요한 GitHub API 조회 권한과 각 AWS 서비스의 create/delete 실제 권한은 승인된 단계에서 확인한다. Access Analyzer/시뮬레이션은 실제 다중 리소스 API 호출이나 조직 SCP/할당량/서비스 동작을 증명하지 않는다. 실패 시 권한을 광범위하게 넓히지 않고 정확한 action/resource/context를 확인한다.

## 3. TLS와 접속 검증

승인된 bootstrap 생성 후 ACM ISSUED·검증 CNAME·public zone을 확인하고 manifest에 발급 ARN을 고정한다. 기존 인증서를 임의로 대신 쓰지 않는다. workload plan은 발급 ARN+zone+재확인 /32를 받아 HTTPS443 listener·전용 alias A만 추가한다. 인증서가 없으면 listener가 없어 접근은 닫힌 상태다.

생성 후 DNS alias·SNI/hostname/인증서체인·/32 외부 접근 거절을 먼저 시험한다. 그다음 합성 계좌/JWT/SSE 테스트를 한다. GitOps/Actuator/Grafana를 인터넷에 공개하지 않는다. HTTP fallback으로 token을 보내지 않는다. 새 certificate/alias·이미지 발행 및 registry 인증은 실제 생성 후 검증이며 현재 성공한 것으로 쓰지 않는다.

## 4. 가입 비밀 전달 — 값을 Terraform/RunCommand에 넣지 않음

게스트 준비에 awscli와 동일 revision helper가 포함된다. 첫 CP가 `cluster.py init`으로 생성한 private bundle을 `join_secrets.py publish`로 두 개의 KMS SecureString에 분리해 보낸다. `/<prefix>/join/control`에는 CP key, `.../worker`에는 CP key가 없다. 값은 0700 임시 경로의0600 요청 파일로 CLI에 전달하고 종료 시 제거한다. argv/CI/stdout/일반 SSM RunCommand Parameters에는 값이 없다. `/dev/stdin` JSON은 실제 CLI 검사에서 실패해 사용하지 않는다.

```bash
# 아래는 승인된 신규 게스트에서 나중에 실행할 절차이며 아직 실행하지 않았다.
sudo python3 /usr/local/lib/stockspoon-lab/cluster.py init --endpoint "$API_ENDPOINT" --bundle /run/lab-join.json
sudo python3 /usr/local/lib/stockspoon-lab/join_secrets.py publish --endpoint "$API_ENDPOINT" --bundle /run/lab-join.json --execute
# CP2/CP3 및 worker 각 노드에서는 non-secret endpoint와 action만 전달한다.
sudo python3 /usr/local/lib/stockspoon-lab/join_secrets.py consume --endpoint "$API_ENDPOINT" --execute
# 모두 가입/상태 확인 후 CP에서 서버 token/upload-cert 및 parameter를 폐기한다.
sudo python3 /usr/local/lib/stockspoon-lab/cluster.py revoke --bundle /run/lab-join.json
sudo python3 /usr/local/lib/stockspoon-lab/join_secrets.py purge --endpoint "$API_ENDPOINT" --execute
```

node IAM/permission boundary·KMS context와 소비자의 role/endpoint/기한 검사를 함께 사용한다. worker/data는 CP parameter를 읽을 수 없다. overwrite=false라 부분 발행 실패를 숨기지 않으며, purge 후 새 token/cert로 재발행한다. 실제 token TTL25분·envelope 최대25분, upload cert는 kubeadm 시간 제한을 따르므로 완료 시 즉시 revoke/purge한다. **Standard parameter는 기한에 자동 삭제되지 않는다.** 기한은 소비자가 거절하는 기준이고 별도 폐기/잔존 확인이 필요하다. cleanup 역할도 해당 두 이름만 삭제할 수 있다.

실제 SecureString 발행·decrypt·원격 join/로그 검사까지 성공한 것은 아니다. source 단위검증과 실제 IAM 시뮬레이터의 역할별 허용/거절만 확인했다. 실제 실행 전에 bootstrap/agent 등록·SSM/KMS 정책·session/command 로그의 비노출·실패/폐기 경로를 확인한다.

## 5. 정리와 보관

수동 cleanup은 백업/근거 반출 승인 뒤에만 실행한다. 부하/장애를 중단하고 Argo 재생성을 차단하며 Kubernetes 생성 외부 리소스를 먼저 확인한다. workload state의 destroy plan은 delete-only·전용 태그/ID/타입/namespace를 확인하고 bootstrap·CD identity·미검토 자원을 거절한다. 승인된 cleanup role은 lab registry 이미지와 join parameters만 먼저 정리하고 saved destroy plan을 실행한다. bucket/KMS/CD/TLS와 bootstrap state는 보존된다.

완료 후 state·생성ID 원장·태그를 대조해 EC2/EBS/LB/ENI/SG/registry·DNS app alias·parameter 잔존을 조회한다. destroy 성공만으로 비용0이라고 쓰지 않는다. 일시 생성 리소스와 의도적으로 보관한 기반 자원을 따로 기록하고 다음날 다시 조회한다. 별도 KMS 키·S3/registry 보관/요청·DNS 등 비용은 기존 compute 견적 외에 추가된다. 실제 생성 승인 전 현 단가와 보관 기간을 다시 산정한다.

bootstrap의 완전 삭제는 workload 정리와 별도다. state/백업/리뷰 객체·버전·인증서/DNS 의존성을 보존/반출한 뒤 prevent_destroy 해제·key 삭제 대기까지 별도 승인한다. 계정 전체 prune·운영 state 삭제·인증서 교체는 제공하지 않는다.
