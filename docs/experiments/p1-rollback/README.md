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
