# 최초 bootstrap CD — #29

## 범위·현재 상태

선행 bucket/보호설정과 임시 역할을 소유자가 승인 후 준비하고, main 수동 CD가 remote state로 import 및 나머지 기반을 생성한다. **현재는 코드/offline 검증만 수행했다. AWS·GitHub 환경·변수·역할 설정·실제 import/plan/apply는 수행하지 않았다.** source만으로 배포 가능하다고 보지 않는다. 선행 #27의20create plan은 이 경로에 사용할 수 없다.

## 1. 소유자가 검토할 최소 선행 설정

`seed.py`는 설정을 출력할 뿐 AWS API/생성 명령을 실행하지 않는다. 선택한 실제 account/zone을 private0600 파일에 넣어 검토한다. 전체 ID/정책/원장은 공개 artifact에 올리지 않는다.

```bash
umask 077
python3 labs/kubeadm-bootstrap/seed.py --account "$LAB_ACCOUNT" --zone "$LAB_ZONE" \
  --key-arn "$LAB_JOIN_KEY_ARN" --certificate-arn "$LAB_TLS_CERTIFICATE_ARN" > "$TASK_PRIVATE_DIR/seed-review.json"
```

승인된 계정 소유자가 다음 항목을 별도 관리 경로로 준비한다. 지금 실행하라는 명령이 아니다.

- 서울 `stockspoon-lab25-state-<account>` bucket, versioning Enabled, SSE-S3 AES256, public access block4개 true, 정확한 TLSOnly policy와4개 tags. IAM 역할은 bucket을 생성/삭제하거나 이 보호설정을 수정할 수 없다.
- 별도 승인된 전용 KMS 대칭 키1개와 `stockspoon-lab.pattie.cloud` public/DNS ACM 인증서1개. 키의 설명·origin/spec/usage·단일리전·rotation·기본 policy와 양쪽 tags는 renderer의 owner_assets와 일치해야 한다. ACM은 RSA2048·단일 승인 domain/SAN·DNS·export disabled 상태로 준비한다. 실제 생성/초기 tagging은 계정 소유자 권한으로 수행하고 반환된 정확한 두 ARN을 private 원장에 고정한다. 임시 CD 역할에 CreateKey/RequestCertificate를 부여하지 않는다.
- `stockspoon-lab25-bootstrap-once` 임시 역할. renderer의 정확한 OIDC trust와 inline permission policy를 검토 후 적용한다. 기존 GitHub OIDC issuer를 사용하고 운영 역할을 수정하지 않는다.

  생성 전 `GET /repos/workspace-v2/KTB4-11th-Cloud/actions/oidc/customization/sub`의 실제 subject prefix를 대조한다. #31 실제 조회에서 immutable owner/repository IDs가 포함된 prefix를 확인했다. seed 및 CD3개 역할은 해당 prefix와 정확한 environment/main suffix만 신뢰한다. GitHub immutable 모드를 legacy로 낮추거나 이름 기반 subject를 추가로 허용하지 않는다. 저장소 이전/설정 변경 시 prefix를 다시 검토한다.
- `stockspoon-kubeadm-bootstrap` 보호환경: required human reviewer, main branch only, admin bypass=false. solo owner self-review 허용안이며 AI가 승인을 수행하지 않는다. GitHub 요금제/권한에 따라 해당 보호 기능이 실제 가능한지 확인한다.
- Repository Secrets에 `AWS_KUBEADM_LAB_ACCOUNT_ID`, `LAB_BOOTSTRAP_ZONE_ID`, `LAB_BOOTSTRAP_ROLE_ARN`, `LAB_JOIN_KEY_ARN`, `LAB_TLS_CERTIFICATE_ARN`을 저장한다. metadata는 AWS 자격증명은 아니지만 공개 CI 로그에 실제 ID를 남기지 않으려는 프로젝트 규칙에 따라 자동 마스킹한다. 활성화 flag만 일반 variable로 두며 `LAB_BOOTSTRAP_CD_ENABLED`는 초기 false다. 활성화는 코드·정책·비용·선행 설정 검토 뒤 별도 승인한다. workload의 기존 활성화 flag는 계속 false로 유지한다.

선행 bucket 및4개 보호설정과 전용 KMS/ACM을 합쳐 기존 Terraform 주소7개로 import한다. 소유자 준비 항목이2개 늘었지만 전체 기반20개 안에서 생성 주체만 분리했으며 추가 키/인증서를 도입하지 않는다. bucket tags는 provider의 기존 Issue27 태그와 같아야 한다. 임시 역할은20개 기반 자원 밖에서 사람이 관리하며 소유자·ARN·생성/만료·회수 여부를 private 원장에 기록한다.

KMS import ID는 고정한 ARN에서 추출한 key UUID이며 ACM import ID는 certificate ARN이다. IAM Resource에는 key UUID/alias가 아니라 정확한 key ARN을 사용한다. 실제 자원은 아직 없으므로 현재 검증의 ARN/UUID는 합성 fixture다.

임시 역할 권한은 bootstrap state/lock·manifest/review prefix, 정확한 CD 역할3개·boundary3개, 정확한 KMS key ARN과 ACM certificate ARN, 지정 zone의 전용 검증 CNAME으로 제한한다. workload 실행·PassRole·bucket/state 삭제·임시 역할의 자기 trust 변경 권한은 없다. KMS 생성·ACM 요청은 이 역할에서 제외했다. PutKeyPolicy는 지정 key ARN/default policy 및 lockout bypass=false에만 허용한다. 키/인증서 tagging은 지정 ARN과 Project/Component request tag로 한정한다. KMS tagging과 PutKeyPolicy는 기존 lab ResourceTag도 필수다. ACM tagging만 기존 ResourceTag 없이 승인된 ARN의 초기 tagging을 허용한다. 다른 ARN은 lab tag가 있어도 거절한다. KMS policy 관리와 IAM 정책 부여는 여전히 민감한 권한이다. 최초 정책/API context는 offline 검증으로 입증되지 않으므로 실제 실행 전 별도 정책 검토가 필요하다. 권한 오류를 해결하려고 관리자 권한을 부여하지 않는다.

## 2. 검토·승인·실행

workflow `.github/workflows/kubeadm-bootstrap.yml`은 main의 workflow_dispatch 전용, 기본 비활성, 동시 실행1개다. 변경 코드가 main에 승인 반영되기 전 실행하지 않는다. 원본 main 자동 apply에 bootstrap root를 등록하지 않는다.

1. 수동 operation=plan, lab 확인 문자열로 시작한다. plan job도 보호환경의 사람 승인을 요구한다. AWS 자격증명을 받기 전에 flag·repo/ref/event/SHA/run/attempt·정확한 role ARN과 실제 reviewer/main branch/admin bypass 설정을 확인한다.
2. 실제 STS account, expected bucket owner/서울 location, versioning/encryption/public block/TLS policy/tags와 지정 KMS/ACM의 ARN·속성·policy/domain/tags를 대조한다. 불일치 시 변경으로 보정하지 않고 중단한다.
3. 임시 실행 복제본에만 backend/import JSON을 생성한다. `bootstrap/terraform.tfstate`와 native S3 lock, allowed account를 사용한다. 소스 root의 기본 backend는 바꾸지 않는다.
4. `plan -lock-timeout=60s` 후7개 import가 전부 no-op이고, 정확한 나머지13개가 create일 때만 통과한다. 수정/삭제/교체·추가 리소스·부분 재실행은 거절한다. 7/13는 허용 계약이며 실제 새 계정 plan으로 확인한 결과가 아니다.
5. raw saved plan과 metadata는 private S3 `reviews/bootstrap/<SHA>/<run>/<attempt>`에만 저장한다. 공개 summary에는 개수와 plan hash만 쓴다. state/plan/credentials/전체 계정·zone 원문을 stdout 또는 GitHub artifact로 내보내지 않는다.
6. 생성 승인을 받은 실행은 operation=apply로 새 run을 시작한다. 그 run의 새 plan을 다시 확인한 후 execute job의 보호환경을 사람이 승인한다. 이전 plan-only run의 파일을 재사용하지 않는다.
7. execute는 보호환경/seed를 다시 확인하고 SHA/run/attempt·config/hash·1시간 만료·plan job output digest와 대조한다. 정확한 saved plan만 적용하며 Terraform stale-state/lock 검사를 유지한다. manifest는 private `bootstrap/outputs.json`에 저장한다.

7/13 계약의 plan review는 가져올 기존 bucket 보호설정을 바꾸지 못하게 한다. 생성 이후 재실행/드리프트 보정이나 부분 실패 복구를 위한 일반 관리 workflow는 아니다.

## 3. 실패·검증·임시 권한 회수

- 승인 누락/flag false는 실행하지 않는다. scope/보호설정/plan 불일치는 실패하며 raw AWS/Terraform 출력은 억제한다. lock 충돌은60초 후 실패하고 force-unlock하지 않는다.
- apply 중 실패해도 state는 remote에 남는다. private state 버전·lock 소유자·생성 원장부터 확인한다. 자동 destroy·state rm·반복 재생성하지 않는다. 일부 생성/이미 import된 상태는 초기7/13 계약에서 거절하므로 별도 복구 plan/승인을 받는다.
- 실행 성공 후 remote state 버전/주소20개와 seed 보호, ACM ISSUED·CNAME, 역할 trust·manifest를 실제 확인해야 한다. 이 확인과 임시 역할 신뢰·권한 회수는 아직 자동 실행하지 않는다.
- 소유자가 `LAB_BOOTSTRAP_CD_ENABLED=false`, 임시 역할 OIDC 신뢰/권한 제거 및 원장 회수 완료를 확인한다. 활성 STS 세션은 단순 role 삭제/flag 변경만으로 즉시 모두 무효화된다고 가정하지 않고 필요한 session revoke를 별도 검토한다. 일반 workload CD 역할은 bootstrap state를 읽지 못해야 한다.
- workload CD는 발급 ARN·새 /32와 새 plan/별도 승인 뒤 사용한다. bootstrap 버킷/KMS/ACM/CD는 workload cleanup에서 보존되고 비용이 남는다.

## 4. offline 검증과 한계

```bash
python3 -m unittest discover -s labs/kubeadm-bootstrap -p 'test_*.py' -v
python3 labs/kubeadm-bootstrap/validate_generated.py
```

두 번째 명령은 synthetic account/zone으로 실행 복제본의 backend/import 설정을 만들고 `init -backend=false`/validate한다. AWS credentials/remote backend/API를 사용하지 않으며 고정 provider 다운로드만 필요할 수 있다. 전용 PR CI에 이 검증과 기존 bootstrap3/workload6 mock 및 Python23 회귀를 연결한다.

AWS provider6.65로 구성 문법을 검증하지만 실제 import 응답/remote lock·동시 변경·OIDC/API 권한·인증서 발급·정리 성공을 증명하지 않는다. Context7은6.65 요청에6.66 문서를 반환해 이 차이를 구분했다. GitHub YAML 파싱·PR CI 성공도 보호환경의 실제 설정 증명이 아니다.

## 권한 검토에서 변경한 이유

요청 태그만 검사한 key/* TagResource는 기존 키 재태깅을 허용했고, 기존 ResourceTag만 검사한 ACM tagging은 초기 태그 없는 경우를 허용하지 못했다. 생성 중에는 새 ARN을 고정할 수 없어 광범위 tagging이나 key policy 권한을 추가하는 대신, 소유자가 전용 자원을 준비한 뒤 정확한 ARN을 CD에 넘기도록 분리했다. 신규 ARN/다른 계정/리전/alias/wildcard 입력은 거절하며 두 ARN은 plan import ID와 config digest에도 묶인다. owner 초기 생성 권한은 CD policy의 일부가 아니며 별도 검토/승인이 필요하다.

실제 KMS/ACM import가 무변경인지, provider가 원격에서 읽을 수 없는 속성의 기본값 차이가 있는지는 새 실제 plan으로 확인해야 한다. update가 나오면 gate를 완화하지 않고 config/seed를 재검토한다. 키 policy lockout safety를 우회하거나 기존 운영 인증서를 전용 자원으로 임의 지정하지 않는다.

#31의 실제 읽기 전용 진단 plan에서 KMS의 `bypass_policy_lockout_safety_check`/`deletion_window_in_days`만 null→false/7로 초기화되는 update를 관측했다. 고정 provider6.65.0은 이 두 request-only 속성을 Read에서 복원하지 않으며 자체 import 테스트도 두 속성을 제외한다. 두 필드에만 lifecycle ignore_changes를 적용하고 실제 policy/rotation/tags/metadata 검사와7개 no-op import gate는 유지한다. prevent_destroy와 IAM의 bypass=false 조건도 유지한다. 실제 삭제는 별도 승인 시 이 속성들의 관리 전환 또는 명시적 PendingWindowInDays=7을 검토하며, import된 state가 삭제 대기값을 보존한다고 가정하지 않는다.
