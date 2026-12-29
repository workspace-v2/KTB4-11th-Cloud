# P1-3: 결측 대응 및 Canary 판단 기준 고도화

## 근거와 목표

원본 운영 트래픽의 시계열은 확보하지 못했다. 저장소 README에는 스테이징 80 RPS, 0→10→25→50→100% 전환 및 5xx 8/44, 4/31 관측이 기록되어 있으나 원본 로그는 대조하지 못했다. P1의 3 RPS /actuator/health 실험은 별개의 통제 실험이다. 2026-12-28 P1 정상 구간 HTTP 200은 199/199, 255/255였다(전체 ALB 요청, Green만의 표본 아님). CloudWatch 재조회에서 장애 주입 전 부분 분 집계 Green 20건, 18건과 장애 후 Green RequestCount/HealthyHostCount/Target 5xx 결측, ELB 자체 5xx 합계 124/36건을 확인했다. 기존 5%는 운영 SLO에서 산정한 값이 아니라 초기 조건으로 유지한다.

기존 수식은 Green 오류율 >5%, 분당 요청 >=5, 오류 >=3, 2회 연속이다. 기대 분당 Green 요청이 18건이면 3/18=16.67%, 36건이면 3/36=8.33%가 실질 최소 오류율이다. 정상 상태의 5xx가 보고되지 않는 것과 모니터링 장애는 다르다.

## 개선 1: CloudWatch 조회 실패와 직접 타깃 확인 분리

이전 컨트롤러는 DescribeAlarms API 오류 또는 알람 누락 시 DescribeTargetHealth에 도달하지 못했다. tripped 상태에서도 같은 의존성이 있었다.

- armed 상태에서 알람 조회 실패/누락을 기록한 뒤, Green에 양의 가중치가 있을 경우 타깃 상태를 직접 조회한다.
- Green 정상 타깃 0 및 Blue 정상 타깃 존재가 확인된 경우만 기존 롤백 경로를 실행한다. Green이 정상이어도 CloudWatch 조회 실패는 성공으로 반환하지 않고 기존 Lambda Errors 알람 경로로 전달한다.
- 이미 tripped이면 CloudWatch 없이 Blue 확인 및 가중치 복구가 가능하다. disarmed 및 이미 Blue 100%는 변경하지 않는다.
- INSUFFICIENT_DATA + Green 정상은 observation_pending으로 반환한다. OK 역시 다음 전환을 허용한다는 뜻은 아니다.
- ELB/SSM API 실패나 Blue 타깃 부재 시 임의로 가중치를 변경하지 않는다. Lambda를 원자적 분산 락으로 바꾼 것은 아니다.

신규 실패 회귀 테스트 6개는 변경 전 3 failure/3 error, 변경 후 기존 포함 27개 통과. AWS API는 모의 응답이다.

## 개선 2: 저부하 감지의 선택 근거

기존 opt-in 옵션(3~4건 전부 실패) 자체는 이전 P1에서 구현했다. 이번에는 옵션을 중복 구현하지 않고, 독립 이항분포로 두 연속 1분 구간의 조건 충족 확률을 비교했다. 72개 조합(0.5/1/3 RPS, 10/20/50/100% 가중치, Green 실제 오류율 0/1/5/10/20/100%)의 원시 계산은 [CSV](canary-policy-results.csv)에 저장했다.

| 고정 전체 부하 / 가중치 | Green 오류율 | 기존 | opt-in |
|---|---:|---:|---:|
| 0.5 RPS / 10% | 100% | 3.08% | 34.65% |
| 1 RPS / 10% | 100% | 53.15% | 89.67% |
| 3 RPS / 10% | 10% | 7.24% | 7.24% |
| 3 RPS / 20% | 10% | 49.02% | 49.02% |

전체 분당 요청 고정, 독립적인 ALB 확률 분배/오류 및 연속 두 구간을 가정한다. CloudWatch의 실제 결측/FILL/지표 지연/상태 전환이나 제품의 실제 장애 감지율이 아니다. 정상 오류율을 0으로 가정한 모형에서는 오탐이 0이지만 실서비스 오탐이 0임을 증명하지 않는다. 1% 가정 결과는 CSV에 포함했다.

10% 가중치에서 모든 Green 요청이 실패하는 경우 이 모형에서 95% 조건 충족을 위해 필요한 전체 요청은 기존 100건/분(약 1.67 RPS), opt-in 70건/분(약 1.17 RPS)이다. 부분 실패에는 여전히 취약하며 1~2건만 들어오면 전부 실패해도 감지하지 못한다. 따라서 초기 단계에는 대표 업무 API에 제한된 합성 요청(쓰기/주문은 제외)을 사용하여 검증 표본을 확보하는 것이 낫다. 단, 합성 요청 기반 실제 ALB/CloudWatch 검증은 미실행. 옵션 기본값 false 유지.

## 개선 3: 전환 판단 후보 — 수동 검토 도구

[검사기](../../../.github/scripts/canary_promotion_check.py)는 로컬 JSON 증거를 대상으로 READY 또는 HOLD를 반환한다(exit 0/2). 운영 적용이나 Terraform Apply 연동은 하지 않았다. 기존 Apply Guard는 변경하지 않았다. 새 검증기는 실제 ALB 가중치, 지표 출처와 latch를 자동 확인하지 못하므로 READY는 배포 승인 자체가 아니다.

기본 후보: 허용 오류율 5%, 단측 신뢰수준 95%, 오류 0건이면 최소 59개 Green 요청(독립 요청 가정, 1%라면 299개). 양의 가중치에서 다음 가중치로 올리는 경우에만 사용한다. 최소 2개 완결된 연속 1분 구간, 정상 타깃 존재, 두 알람 OK, armed latch, Target/ELB 5xx 0을 요구한다. 오류 및 결측은 HOLD(자동 롤백 아님). 타깃 미사용 초기 0→10%, 100→0 긴급 롤백은 별도 절차다.

- 현재 단계 진입 시각을 기록하고 그 이후 최초 완결 분부터 연속 구간을 조회한다. 단계 초과 30분/최신 구간 종료 후 3분 초과는 HOLD(초기 후보 운영값).
- 실제 Green TargetGroup RequestCount를 사용한다. 전체 ALB 건수나 헬스체크만으로 검증하지 않는다. 대표 읽기 API의 확인, HTTP 4xx/timeout 등 업무 응답 성공 여부는 별도 검토한다.
- ELB 5xx는 ALB 전체 지표라 다른 경로 오류 때문에 보수적으로 HOLD할 수 있다. Target 5xx의 정상적인 미보고를 0으로 정규화하려면 요청 및 동일 구간 지표 수집 정상 여부를 독립 확인해야 한다. 확인 불가면 null 또는 누락으로 남겨 HOLD한다.
- JSON의 complete 필드는 수집 완료를 운영자가 확인한 결과를 의미하며 실제 출처를 인증하지 않는다. 분 단위 CloudWatch 수치 및 stage 시작시각, live latch와 rule을 직접 대조하고 Apply 직전에 재검토해야 한다.

예시(실제 증거의 형식이며 숫자는 예시):

```json
{
  "target_group": "targetgroup/example/abc",
  "current_weight": 10,
  "stage_started_at": "2026-12-29T08:00:30Z",
  "latch": "armed",
  "alarm_states": {"health": "OK", "errors": "OK"},
  "windows": [
    {"start": "2026-12-29T08:01:00Z", "complete": true, "requests": 30, "target_5xx": 0, "elb_5xx": 0, "healthy_targets": 2},
    {"start": "2026-12-29T08:02:00Z", "complete": true, "requests": 30, "target_5xx": 0, "elb_5xx": 0, "healthy_targets": 2}
  ]
}
```

```bash
python3 .github/scripts/canary_promotion_check.py evidence.json --target-group targetgroup/example/abc --current-weight 10 --next-weight 20
python3 -m unittest discover -s scripts/tests -p 'test_canary_promotion_check.py' -v
python3 docs/experiments/p1-rollback/analyze_canary_policy.py --test
```

## 인수인계 및 남은 작업

- 코드 및 테스트는 포크 작업 브랜치만 대상으로 한다. 운영/default branch 및 AWS 자원 변경 없음.
- 실제 CloudWatch 저부하 후보 검증, 대표 업무 API 합성 요청 실행, 데이터 출처 및 stage 지속성 확인을 포함하는 강제 Apply 진입점 연동은 별도 승인/검증 대상으로 남긴다.
- 수동 검토 도구와 existing guard는 상호 대체할 수 없다. Apply 도중 외부 변경에 대한 원자성도 보장하지 않는다.
