# P1: 자동 롤백 경계 조건 재현

대상: 기존 `ecs/lambda/backend_rollback.py` (blob 52955aa3c69cc17346f3317c8ea9479aca5bde1a).

기존 단위 테스트 16개와 별도로 로컬에서 컨트롤러의 경계 조건 7개를 특성화한다.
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
