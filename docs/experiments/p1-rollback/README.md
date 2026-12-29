# P1: 자동 롤백 경계 조건 재현

대상: 기존 `ecs/lambda/backend_rollback.py` (blob 52955aa3c69cc17346f3317c8ea9479aca5bde1a).

기존 단위 테스트 16개와 별도로 로컬에서 컨트롤러의 경계 조건 7개를 특성화했다. 이 커밋부터 07번은 개선된 동작의 회귀 테스트다.
이 테스트는 기존 동작을 관측하는 용도이며, 정상 동작에 대한 회귀 테스트와 구분한다.
기존 위험 동작을 재현하는 테스트가 통과해도 개선이 완료된 것은 아니다.

```bash
python -m unittest discover -s ecs/tests -p 'test_backend_rollback.py' -v
python docs/experiments/p1-rollback/test_characterization.py
```

Python 표준 라이브러리만 사용하며 AWS API, 인증 정보, Terraform 원격 상태에는 접근하지 않는다.

## 관측 결과

| 조건 | 기존 동작 |
|---|---|
| 롤백 이후 새 Plan 계산 | Green 가중치 0 |
| 이전 저장 Plan 적용 모의 | Green 가중치가 다시 증가할 수 있으며 다음 reconcile로 복귀 |
| 롤백 처리 중 disarm | 이전 armed 읽기 결과를 사용해 tripped로 덮어쓸 수 있음 |
| Blue 100% 및 활성 알람 | already_v1 반환, latch는 armed |
| tripped 및 알람 목록 누락 | 예외 발생, ALB 가중치 변경 없음 |
| 저트래픽 | 최소 요청·오류 건수 기준 미충족 시 5xx 비율이 0으로 계산됨 |
| Green 타깃 없음 및 ALARM 미발생 | healthy 반환, 타깃 상태 조회 생략 |

Terraform Plan과 CloudWatch 수치를 모의한 결과이므로 실제 AWS의 장애 감지 및 복구 시간은 별도 실험에서 측정한다.
우선 Green 대상 0개 상태에서 실제 ALB 요청, CloudWatch 지표, 가중치 변경 여부를 확인하고, 미탐이 재현되는 경우에만 개선안을 적용한다.

운영 원격 state 및 기존 프로젝트와 연결된 Terraform Apply는 실행하지 않는다.

## 실제 AWS 재현 — 2026-12-28

격리된 테스트 스택의 재현 결과다. 기존 운영 리소스나 원격 Terraform state에는 접근하지 않았다. 인증 API가 아닌 ALB의 `/actuator/health`를 Python 부하 생성기로 초당 3건씩 호출했다. Blue 1개, Green 2개 정상 확인 후 80:20으로 전환하고 Green ECS desired count를 0으로 변경했다. 테스트에 한해 Green deregistration delay를 300초에서 10초로 변경하고 종료 후 원복했다.

| 단계 (KST) | 요청 | 200 | 503 |
|---|---:|---:|---:|
| 정상, 17:27:25~17:28:31 | 199 | 199 | 0 |
| 장애 주입 후 수동 복구 전, 17:28:31~17:31:50 | 597 | 478 | 119 |
| 수동 복구 후 전파 구간, 17:31:50~17:32:05 | 44 | 39 | 5 |
| 안정화 후, 17:32:05~17:32:44 | 120 | 120 | 0 |
| 합계 | 960 | 836 | 124 |

17:29:20 Green 타깃 0개 확인. 17:31:24에도 가중치 80:20 및 알람 OK 유지. CloudWatch `HTTPCode_ELB_5XX_Count`는 17:28에 4, 17:29에 35였지만 Green `HTTPCode_Target_5XX_Count`는 데이터가 없고, `HealthyHostCount`도 17:27(2) 이후 조회 시점까지 데이터가 없었다. 두 알람은 결측을 정상으로 간주했다. 17:30:03 Lambda 실행 및 종료 로그가 있었으나 가중치가 바뀌지 않았다. 17:31:50 수동 복구했으며 마지막 HTTP 503은 17:31:57에 발생했다. 장애 구간 실패율은 19.93%(119/597)다.

## 개선 및 검증 범위

- 알람이 정상이고 latch가 armed인 경우에도 Green에 양의 가중치가 배정되었다면 `DescribeTargetHealth`로 정상 타깃이 있는지 확인한다.
- 정상 Green 타깃이 없으면 기존 Blue 검증, latch 기록과 가중치 복귀 절차를 수행한다. Green 0% 상태에는 해당 검사를 적용하지 않는다.
- Green 조회 실패와 Blue 정상 타깃 부재 시 변경하지 않는다. 로그에 롤백 원인(trigger)을 남긴다.
- 기존 IAM에 DescribeTargetHealth가 허용되어 있어 권한 추가는 하지 않았다.
- 신규 단위 테스트 5개가 수정 전 실패했으며 수정 후 기존 포함 21개 통과. 기존 특성화 6개 및 07번 수정 후 회귀 테스트 통과.
- 개선 후 실제 AWS 동일 조건 재실험은 아직 미수행. 감지 시간은 스케줄 주기와 AWS API 지연에 영향을 받으며, 순간적인 정상 타깃 0개 상태에서도 롤백을 수행하는 정책이다.
- 저장된 Terraform Plan 및 latch 경쟁 조건은 별도 작업이며 이번 변경의 범위가 아니다.

## 개선 후 실제 AWS 재실험 — 2026-12-28

수정 커밋 `c6755957f4a5ac15dae26feb55d25dbd41884333`의 Lambda 코드 원문을 격리 테스트 스택에 반영했다. CloudFormation 인라인 코드를 포크 소스와 대조했다. 이전과 동일한 Blue 1개, Green 2개, 가중치 80:20, 3 RPS, 960건의 `/actuator/health` 요청, Green deregistration delay 10초 조건에서 ECS Backend desired count를 0으로 변경했다. 기존 실험과 재실험의 정상 구간 길이는 각각 199건, 255건으로 달랐으므로 장애 주입 직후 198초 공통 구간도 비교했다.

| 비교 지표 | 개선 전 | 개선 후 |
|---|---:|---:|
| 장애 주입 후 가중치 복귀 | 자동 복귀 미발생, 198.84초에 수동 복구 | 55.00초에 자동 복귀 |
| 장애 주입부터 마지막 503까지 | 205.74초 | 67.13초 |
| 장애 주입 후 198초, HTTP 503 | 119 / 594 (20.03%) | 36 / 594 (6.06%) |
| 전체 요청 HTTP 503 | 124 / 960 (12.92%) | 36 / 960 (3.75%) |

공통 구간 실패 건수는 69.75% 감소했다. 전체 960건 기준 실패 건수는 70.97% 감소했지만 정상 구간 길이가 달라 공통 구간 비교를 우선한다.

- 17:57:55 KST: 장애 주입 API 응답 확인.
- 17:58:50: Lambda 로그에 `rollback_started`, `rollback_completed` 및 `green_no_healthy_targets`, 활성 알람 빈 배열 기록.
- 17:58:52: Green 등록 타깃 0개, Blue 100%/Green 0%, latch `tripped`, CloudWatch 두 알람 OK 확인.
- 17:59:02: 마지막 HTTP 503 요청. 롤백 완료 로그 이후에도 10건의 503이 있어 ALB 가중치 반영과 실제 요청 회복을 별도로 평가했다.
- 이후 503건 연속 HTTP 200. CloudWatch ALB 자체 5xx는 36건이며 Green 타깃 5xx 지표는 데이터 없음.

상세 시간 및 구간별 HTTP 상태 집계: [retest-results.json](retest-results.json). 집계는 시험용 runner에 저장된 두 실험 JSONL로 계산했다. 실제 인증 API 또는 SSE 요청, 다회 반복 검증은 수행하지 않았다. 수동 복구 실험과 자동 복구 실험의 주입 시각 및 스케줄 위상이 달라 감지 시간 55초를 일반적인 보장값으로 취급하지 않는다. 두 실험의 deregistration delay는 종료 후 300초로 복원했다.

P1-1의 직접 타깃 확인 경로를 실제 AWS에서 검증했다. 저장 Plan 경합(P1-2)과 OOM(P2)은 별도 검증 대상으로 남긴다.

## P1-2: 저장 Plan과 외부 롤백의 경합

Terraform은 Plan에 계산한 작업을 저장하지만 Lambda의 SSM/ALB 변경은 Terraform state를 갱신하지 않는다. 따라서 Plan 생성과 Apply 사이에 Lambda가 롤백하면, 기존 Plan으로 이전 Green 가중치를 다시 적용할 수 있다.

### 격리 재현

Terraform 1.16.2와 로컬 provider 2.5.3을 사용한다. `local_file` 데이터 소스는 SSM, `terraform_data` 리소스가 쓰는 파일은 ALB 가중치를 모의한다. 임시 로컬 state만 사용하며 AWS API와 원격 backend는 사용하지 않는다.

1. 초기 Green 가중치 20, latch armed/version 1.
2. Green 가중치 50의 저장 Plan 생성.
3. Terraform 외부에서 가중치 0 및 latch tripped/version 2로 변경.
4. 이전 Plan 적용 시 Green 50으로 복귀, 새 Plan 적용 시 Green 0으로 복귀.

실제 Terraform CLI로 4단계를 확인했다. [기존 동작 재현 CI](https://github.com/workspace-v2/KTB4-11th-Cloud/actions/runs/52264402033).

### 개선

- 기존 ECS Apply 진입점에서 저장 Plan의 SSM latch 값, 버전, ARN을 Apply 직전 실제 Parameter Store 조회 결과와 대조한다.
- 변경 또는 조회 실패 시 저장 Plan을 적용하지 않고 작업을 실패시킨다. 값이 원래대로 돌아왔더라도 버전이 증가하면 차단한다.
- Apply 성공 반환 직후 다시 조회해 실행 중 경합을 검출한다. 불일치 시 배포 성공으로 기록하지 않고 ALB 가중치 확인을 요구한다.
- 기존 롤백을 비활성화한 환경이나 다른 Terraform root에는 AWS 조회를 추가하지 않는다. 기존 SSM 조회 권한을 재사용한다.

### 검증

```bash
python3 -m unittest discover -s scripts/tests -p 'test_terraform_apply.py' -v
python3 -m unittest discover -s scripts/tests -p 'test_terraform_rollback_guard.py' -v
python3 docs/experiments/p1-rollback/reproduce_saved_plan.py
```

최종 [격리 CI 실행](https://github.com/workspace-v2/KTB4-11th-Cloud/actions/runs/52264969643): 기존 Apply 테스트 4개, 신규 Guard 테스트 18개 통과. 실제 CLI 통합 실험에서도 아래 로그를 확인했다.

```text
GUARDED_PLAN: stale plan rejected before apply; Green remains 0
STALE_PLAN: rollback 0 -> saved apply 50 (actual Terraform CLI, simulated ALB/SSM)
FRESH_PLAN: tripped latch -> Green 0
```

### 한계 및 운영 적용 전 조건

- 버전 검증은 낙관적 검증이지 Lambda와 Terraform이 공유하는 락이 아니다. 검증 직후부터 Apply 종료까지의 경쟁 자체를 막지 못한다. Apply 후 검출은 실제 ALB 변경을 원자적으로 취소하지 않으므로 운영자가 가중치를 확인하고 안전 상태로 복귀한 뒤 재계획해야 한다.
- 스케줄 reconcile이 활성화되어 있어야 기존 컨트롤러의 주기적 복구를 기대할 수 있다. 직접 Terraform CLI를 호출하면 CI 보호를 우회한다.
- 통합 실험은 실제 CLI로 생성한 출력값을 SSM 리소스 스냅샷 형태로 변환하고 AWS 조회는 모의한다. 실제 AWS provider의 Plan JSON과 ALB/SSM 통합은 미검증이다.
- 운영 환경에 적용하지 않았고 작업 브랜치에서만 검증했다. 다음 단계에서 필요하면 분리된 테스트용 AWS state로 검증한다.


## P1-2: 실제 AWS Provider 추가 검증 (2026-12-28 KST)

서울 리전의 격리 테스트 스택에서 Terraform 1.16.2 / AWS Provider 6.0.0으로 별도 ALB 규칙과 SSM String 파라미터를 로컬 state에 import했다. 기존 Guard의 latch 경로만 격리 테스트 경로로 변경했다. 운영 root, 원격 state 및 운영 서비스에는 접근하지 않았다.

| 단계 | 실제 AWS 결과 |
|---|---|
| 저장 Plan 생성 | latch armed/version 1, Green 50 예정 |
| 외부 롤백 모의 (AWS API) | Green 0, latch tripped/version 2 |
| Guard 적용 | 이전 Plan 차단, Green 0 유지 |
| Guard 우회 대조 실험 | 이전 Plan 적용 후 Green 50 |
| 최신 Plan + Guard | Green 0, latch version 2 유지 |

격리 runner에서 `terraform init -backend=false`, import, plan, show -json, apply를 수행했다. 실행 결과 Success. 원시 JSONL 로그는 테스트 runner의 EBS에 보존했다. 실험 전용 ALB 규칙, SSM 파라미터 및 임시 IAM 인라인 정책은 정리했다.

실제 provider의 Plan JSON과 실제 ALB/SSM 연동에서 stale plan 차단을 확인했다. 단, 외부 롤백은 별도 규칙에서 API로 모의했으며 Guard는 Apply 중 경합을 원자적으로 차단하지 못한다. 운영 배포 성공을 의미하지 않는다.

## P1-3 후속 고도화

[결측 대응 및 Canary 판단 기준 고도화](p1-3-canary-policy.md): CloudWatch 조회 실패와 타깃 상태 확인의 분리, 저부하 후보의 정량 분석, 수동 전환 증거 검사기. 기존 저부하 옵션의 기본값과 운영 Apply 경로는 유지한다.
