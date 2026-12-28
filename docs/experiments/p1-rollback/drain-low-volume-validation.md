# P1/P2 추가 검증 — 종료 유예 시간과 저부하 Canary 장애 미탐지

2026-12-29 KST. AWS 재가동 없이 로컬 및 포크 전용 CI에서 시험했다. 원본 저장소 및 운영 인프라는 수정하지 않았다.

## 1. 전환 이후 기존 Backend 종료 시 장시간 HTTP 요청 중단

- V1 Compose의 Backend는 stop_grace_period 미설정(Compose 기본 10초). V2 ECS Backend stopTimeout은 30초다. 이는 각각 프로세스 종료 유예 시간이며 ALB target deregistration delay와 동일한 값이 아니다.
- 기존 서버 가중치를 0으로 만드는 것만으로 실행 중 요청의 완료 또는 안전한 서버 종료를 보장하지 않는다. V1은 롤백 대상으로 유지해야 하며 즉시 종료하지 않는다.
- [BE main 고정 커밋 d4dc50f](https://github.com/100-hours-a-week/KTB4-11th-BE/commit/d4dc50f1ad90f7da603bd7701a9e03e3dc0fc8cc)의 Gradle 의존성으로 실제 Spring Boot 4.1.1/Tomcat JVM을 실행했다. 해당 소스가 과거 V1 배포 이미지라는 것은 확인하지 못했다. 테스트 전용 HTTP endpoint가 15초 처리 중이라는 marker를 기록한 뒤 Linux SIGTERM을 보내고, 종료 유예 시간이 지나면 SIGKILL을 보냈다.

| 종료 유예 | 강제 종료 | HTTP 결과 | SIGTERM 이후 측정 시간 |
|---|---|---|---|
| 10초 | 발생 | 응답 미수신, ConnectException | 10,024ms |
| 30초 | 미발생 | HTTP 200, body=done | 15,191ms |

CI JUnit 2개 통과(재현 테스트 포함). 개선: V1 Backend에 `stop_grace_period: 30s`를 명시한다. 30초는 ECS 설정과 같은 값이며 이번 15초 요청을 완료하는 데 충분했지만 모든 요청이 끝난다는 보장은 없다.

실험은 Docker daemon, nginx, 실제 ALB, 실제 업무 API, 시장 SSE를 거치지 않는다. 시장 SSE는 별도 라우팅이므로 Backend 종료 실험 결과를 SSE 무중단으로 확대 해석하지 않는다. 실제 종료 절차에서는 신규 요청 차단 및 기존 요청 drain 확인, 롤백 기간 종료 확인 후에만 V1을 단계적으로 정리한다.

참고: [Compose stop_grace_period](https://docs.docker.com/reference/compose-file/services/#stop_grace_period), [ECS load balancer draining](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/load-balancer-connection-draining.html).

## 2. 신규 서버의 저부하 5xx 미탐지

기존 metric math: `IF(requests>=5,IF(FILL(errors,0)>=3,100*FILL(errors,0)/requests,0),0)`. 5xx 비율 5% 초과가 두 평가 구간 연속이어야 한다.

- Green health 200, Green business 503. Green에 도달했다고 가정한 요청을 로컬 HTTP 서버에 직접 보내 세 건씩 두 synthetic window를 구성했다. 실제 1분 구간이나 ALB 10% 확률분배는 아니다.
- 이전 수식은 두 구간 모두 3/3 실패인데 값 0. 모의 CloudWatch OK와 실제 Lambda reconcile 결과 healthy, 모의 가중치 Blue/Green 90/10 유지.
- 수정 후보: 기존 5건 이상 조건은 유지하고, 3~4건 중 모두 5xx인 경우 계산값 100으로 처리한다. 2개 평가 구간 조건은 유지한다.
- 수정 후보 활성화 시 모형 100/100, ALARM, 실제 Lambda 코드의 모의 SSM latch tripped 및 Blue/Green 100/0 동작을 확인했다.
- 0~2건, 부분 실패(3/4), 단일 실패 구간, 기존 5건 이상 조건 및 정확히 5% 경계도 검사했다. 총 3개 테스트 통과.

`backend_rollback_low_volume_full_failure_enabled` 기본값 false. 실제 CloudWatch의 RequestCount/Target 5xx 집계 및 FILL/누락 datapoint 평가를 검증하지 않았으므로 기본 정책을 바꾸지 않는다. 두 구간 3/3 실패가 단기 일시 장애더라도 롤백될 수 있고, 1~2건 미탐지 또한 잔존한다. 실제 AWS 실험 이후 적용 여부를 결정한다.

## 검증 근거

[포크 CI 실행 52337867816](https://github.com/workspace-v2/KTB4-11th-Cloud/actions/runs/52337867816): local-plan, backend-drain, backend-concurrency 모두 성공. Python 기존 46개 + HTTP/SSE 모형 2개 + 저부하 정책 3개, JUnit 종료 유예 2개 + 주문 테스트 7개 통과. 실제 Terraform CLI saved-plan fixture도 성공했다. 실행 중 원자성 및 실제 AWS 연동은 보장하지 않는다.

검증 코드 커밋: [15951dc](https://github.com/workspace-v2/KTB4-11th-Cloud/commit/15951dc4c6f930193b15de8dbbd1cd56c722bba7).
