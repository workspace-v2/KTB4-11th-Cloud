# P1 추가 검증 — Apply 부분 실패, 전환 및 데이터 정합성

2026-12-29 KST. 기존 AWS 검증 후 추가 검증을 로컬 및 포크 전용 CI로 한정한다. 운영/시험 AWS 리소스 재가동, Terraform 원격 Apply, 원본 레포 수정은 수행하지 않는다.

## Apply 실패 경로

기존 Apply 진입점은 Terraform이 nonzero로 종료하면 Guard 사후 확인을 건너뛰었다. 실제 Apply 내부 변경 성공 후 다른 단계가 실패하는 경우도 배포 실패로만 기록되어 ALB 확인 필요성이 누락될 수 있다.

- 신규 회귀 테스트 3개로 증상 재현: 변경된 latch, 동일한 latch, 사후 조회 실패. 수정 전 세 테스트 모두 실패.
- Terraform nonzero 종료에서도 Guard 사후 확인을 수행하고, 최초 종료 코드와 ALB 즉시 확인 필요성을 CI summary에 기록한다. latch가 같아도 부분 변경 가능성을 명시하고 성공 처리하지 않는다. 기존 unguarded root의 실패 처리는 유지한다.
- 로컬 대상 테스트: Apply 4개, Guard 21개, Lambda 21개 통과. 복제본에 전체 root가 없어 전체 helper 테스트는 검증하지 못했다.
- Terraform CLI 통합 fixture는 Apply 중 latch를 tripped로 변경한 외부 롤백과 가중치 덮어쓰기 및 nonzero 종료를 임시 파일로 모델링한다. CI에서 실제 Terraform 명령으로 실행한다. 이 실험은 AWS API의 실행 중 원자성을 보장하지 않는다. 사후 검출은 안전 상태 복귀 자체와 다르며, 운영자의 즉시 ALB 확인 및 reconcile 실행이 필요하다.

## V1/V2 동시 운영 — 읽기 전용 소스 검토

대상: [BE commit 337615893f3ee660186c3a8d455e6257106c1d5e](https://github.com/100-hours-a-week/KTB4-11th-BE/commit/337615893f3ee660186c3a8d455e6257106c1d5e). 이 dev 커밋과 실제 V1/V2 배포 이미지의 대응은 확인하지 않았다.

| 항목 | 코드 근거 | 평가 |
|---|---|---|
| 동일 지정가 중복 체결 | AccountRepository.findLockedById PESSIMISTIC_WRITE, OrderExecutionService.executeLimit의 트랜잭션, 계좌 잠금 후 주문 PENDING 재확인 | 동일 DB/구현을 사용하는 경우 중복 체결 방어 경로 확인. 별도 두 트랜잭션 CI 테스트 추가. |
| 주문 메시지 중복 | OrderRequestTransactions의 계좌 잠금, READ_COMMITTED, eventId 기록/재조회, payload hash 비교 | 중복 처리 방어 설계 존재. 실제 SQS 재전달·상이한 버전 간 계약은 미검증. |
| 대결 스케줄러 | CompetitionRepository.findWaitingToStart PESSIMISTIC_WRITE; CompetitionStartScheduler 트랜잭션 및 READY 상태 검사 | 동시 시작 방어 경로 확인; 실제 두 서비스 장시간 동시 운영은 미검증. |
| 외부 발행 Outbox | CompetitionAiSetupDispatchService 및 CompetitionReportDispatchService의 잠금, PENDING 확인, 발행 후 SENT | 동시 발행 방어 경로 확인. 외부 발행 성공 이후 DB commit 실패 시 재발행 가능성 및 수신 측 멱등성은 별도 검증 필요. |
| JWT | JwtConfig의 HMAC-SHA256, issuer/type 검증. V2 ECS의 JWT_SECRET 참조 | 실제 V1·V2 secret/issuer 일치 및 교차 인증 미확인. 비밀값 조회하지 않음. |
| 키움 / 스키마 | Cloud svc_backend.tf의 별도 키 설정 주석, DDL_AUTO none, Valkey/IAM 설정 | 현행 설정 의도 확인. 실제 양쪽 키의 분리와 이미지별 스키마 호환성은 확인하지 않음. |

CI는 원본 BE의 고정 커밋을 credential 없이 checkout하고 기존 주문 체결 테스트와 Cloud 포크에 보관한 별도 테스트를 일회성 H2 테스트 DB에서 실행한다. 원본 저장소에는 커밋하지 않는다. 동일한 BE 소스의 두 독립 트랜잭션 검증이지 실제 역사적 V1/V2 이미지 또는 MySQL/ProxySQL 통합 검증이 아니다.

## 전환 및 5xx 로컬 검증

Python 표준 라이브러리의 loopback HTTP 서버 및 모의 weighted proxy, 실제 rollback Lambda reconcile 로직을 사용했다.

- 100개 요청을 결정적 라우팅 fixture에서 80:20으로 분배. 기존 Blue 장시간 HTTP 요청을 유지한 채 API를 Green 100%로 전환하고, 기존 요청이 Blue에서 200으로 완료하며 신규 API 요청이 Green으로 전달되는 것을 확인.
- 시장 SSE는 별도 /market/* 경로로 유지되므로 API 가중치 전환 전후 같은 스트림에서 두 이벤트를 확인. 실제 /market/*의 서비스 전환이나 ALB connection draining을 검증한 것은 아니다.
- Green health 200, business 503을 유지하고 실제 HTTP 요청으로 두 synthetic window 각각 5/5 오류를 발생시킴. 현행 Terraform 5xx 조건을 모의해 ALARM 이벤트 전달, 실제 Lambda reconcile이 Blue=100/Green=0 및 latch=tripped로 변경한 뒤 신규 10/10 요청 Blue 200 확인.
- 두 로컬 HTTP 테스트 모두 통과. CloudWatch 지표 집계·실제 2분 경과·ALB 가중치 분포·실제 백엔드의 인증/HTTP/SSE graceful shutdown은 미검증.

## 다음 단계

실제 AWS는 사용자 요청에 따라 재가동하지 않았다. 실제 V1/V2 버전 조합, ALB draining과 SSE 서비스 라우팅, CloudWatch target 5xx 알람의 AWS 통합 실험은 별도 허용 시 수행한다. V1 최대 처리량 검증은 요청 범위에서 제외한다.

## 최종 CI 결과 (2026-12-29 KST)

[CI run 52334658406](https://github.com/workspace-v2/KTB4-11th-Cloud/actions/runs/52334658406), 구현 커밋 `dca2997a9d695f4f129c74adbc66626f33084432`. 두 job 모두 success.

- local-plan: Lambda 21, Apply 4, Guard 21 (46개 모두 통과). 실제 Terraform 1.16.2 CLI에서 stale plan 사전 차단, guard 우회 시 모의 Green=50, fresh plan Green=0 복구, nonzero 부분 Apply 중 모의 Green=50/latch=tripped 사후 검출 및 배포 실패 확인. 사후 검출 후 ALB 즉시 확인 메시지 기록. HTTP fixture 2개 통과. Green 80:20 분배, 기존 Blue 장시간 HTTP 정상 완료, 별도 market SSE 2 이벤트 및 신규 Green API, synthetic 5xx 2개 표본(각 5/5)에서 실제 Lambda reconcile 및 Blue 10/10 정상 HTTP 응답 확인.
- backend-concurrency: 고정 BE dev 커밋을 checkout하고 Java 21 및 일회용 H2(MySQL compatibility mode), 기존 OrderExecutionServiceTests 6개와 Cloud 포크의 MigrationOrderConcurrencyTests 1개 모두 통과(실패/오류/스킵 0). 두 독립 트랜잭션이 같은 지정가 주문을 시작했을 때 체결 성공 1건, 중복 체결 방지 1건, 체결 레코드 증가 1건, 잔액 1,000,000→862,000, 보유 수량 2. 모의 데이터이며 실제 V1/V2 및 MySQL/ProxySQL 조합은 미검증이다.

이번 CI는 실제 AWS 호출이나 재가동 없이 실행했으며 BE 원본 및 main 브랜치 수정, 운영 배포를 하지 않았다. V1 최대 처리량 실험은 범위에서 제외했다.
