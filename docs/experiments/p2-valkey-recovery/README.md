# P2: Valkey 반복 장애 이후 SSE 복구 검증

## 범위

StockSpoon market-http 원본 AI 저장소의 커밋
`120fc1cab000903ec1bb41edf7d963767e7fa76a`을 읽기 전용으로 체크아웃한다.
기존 코드에는 OS-level timeout 오류 변환, Pub/Sub 재연결 및 재구독,
두 채널의 ACK 확인, 재연결 실패 시 1~30초 백오프와 연결 정리가 구현되어 있다.
기존 구현을 재작성하지 않고 실제 소켓과 HTTP 응답 수준에서 확인하는 것이 목표다.

Cloud 포크의 `feat/p2-valkey-recovery-lab` 전용 GitHub Actions workflow에서
Valkey 8.1.4 서비스 컨테이너와 AI 레포의 잠금 파일을 사용한다.
AWS 인증, 실제 Kiwoom API, 운영 DB, 기존 리소스는 사용하지 않는다.
AI 레포의 코드 및 배포 설정은 수정하지 않는다.

## 실험 조건

- 실제 market-http FastAPI 앱, redis-py async connection subclass, Pub/Sub listener,
  fan-out queue, SSE controller 및 middleware 실행.
- 초기 시세 스냅샷의 DB 조회만 합성 데이터로 대체한다.
  실제 종목 시세 또는 DB 연동 검증은 아니다.
- 실제 Valkey 인스턴스에 두 채널을 구독한다. 가격 SSE 연결 900개는 모두 최초
  응답을 받고 재접속 없이 동일한 HTTP 스트림을 계속 읽는다.
- TCP proxy가 연결을 닫고 신규 연결을 거절하거나 받아 두되 데이터를 전달하지
  않는 장애를 주입한다. 기존 FIS 네트워크 차단 및 OS ETIMEDOUT와 동일하지 않다.
- 매 장애 전후 실제 Valkey의 채널별 구독 수를 조회한다. 복구 후 두 개의 고유
  시세 이벤트를 각 SSE 클라이언트가 수신하는지 확인한다.
- 서버 프로세스만 분리해 /proc/PID/status의 VmRSS와 RssAnon을 250ms 간격으로
  샘플링한다. 프로세스 RSS는 ECS cgroup 메모리와 다른 지표다.
- 서비스 최대 메모리 제한, TLS/IAM 인증, 실제 장중 발행률 및 브라우저 렌더링은
  이 실험의 범위가 아니다.

## 실행

실험 GitHub Actions: [P2 Valkey Recovery Lab](https://github.com/workspace-v2/KTB4-11th-Cloud/actions/workflows/p2-valkey-recovery-lab.yml).

일회용 Valkey가 로컬 6379 포트로 제공되고, AI 원본의 해당 커밋에서
`uv sync --locked --package market-http --group dev`를 실행한 환경에서만 아래를 실행한다.
기존 AI 테스트 fixture에는 FLUSHDB가 있으므로 기존 데이터를 가진 Valkey를 지정하지 않는다.

```bash
uv run --no-sync python ../docs/experiments/p2-valkey-recovery/recovery_lab.py --clients 12 --smoke
uv run --no-sync python ../docs/experiments/p2-valkey-recovery/recovery_lab.py --clients 900
```

Valkey Pub/Sub는 at-most-once 전달을 사용하므로 장애 중 발행된 이벤트의 유실은
예상된 동작이다. 이 실험이 목표로 하는 복구는 이전 SSE 연결에서 새로운 시세를
다시 받을 수 있는 상태이며, 이력 재생이나 무유실을 의미하지 않는다.
공식 문서: https://valkey.io/topics/pubsub/

## 1차 실험 결과 (2026-12-28)

[CI run 52265895578](https://github.com/workspace-v2/KTB4-11th-Cloud/actions/runs/52265895578)
에서 Python 3.14.11, redis-py 8.1.0, Valkey 8.1.4를 확인했다.
기존 test_valkey, test_market_subscription, test_market_streams 총 70개가 통과했다.
12개 SSE 예비 실험과 900개 SSE 실험도 통과했다.

| 단계 | SSE 유지 | 장애 해제 → 두 채널 구독 | 장애 해제 → 900개 첫 live 수신 | RSS (MiB) |
|---|---:|---:|---:|---:|
| 장애 전 | 900 | - | - | 225.47 |
| 10초 거절 | 900 | 1.007초 | 1.208초 | 225.81 |
| 60초 신규 연결 응답 중단 | 900 | 0.203초 | 0.505초 | 226.39 |
| 10초 거절 | 900 | 0.504초 | 0.706초 | 226.39 |

최대 서버 프로세스 RSS 226.39MiB, 익명 RSS 177.85MiB.
복구 후 두 live 이벤트씩 총 5,400건의 클라이언트 수신을 검증했다.
중복 이벤트 및 비정상 SSE 종료는 0건이었다. 각 복구 후 Valkey의 두 채널
구독자는 각각 1개였다. 장애 동안 직접 발행한 세 개의 이벤트는 구독자 0으로
전달되지 않았다. 초기·최종 RSS 차이는 0.93MiB(약 0.41%)이며, 3회의 짧은
반복 실험에서 급격한 메모리 증가를 관측하지 않았다는 의미다. 장기 누수 부재
또는 ECS OOM 미발생을 보장하는 결과는 아니다.

[1차 로그 기반 집계](first-run-summary.json). 250ms 원시 시계열과 서버 로그는
해당 CI artifact에 보존(14일). 후속 실험에서는 실제 Prometheus의 Valkey
커넥션 풀 in_use, available, acquiring 지표도 확인한다.

## 평가 및 다음 작업

기존 OOM 해결 코드를 대상으로 새 장애 실험을 수행했다. 아직 변경이 필요한
애플리케이션 복구 로직 결함은 재현되지 않았으므로 AI 소스는 수정하지 않았다.
실제 네트워크 패킷 차단에서 OS-level ETIMEDOUT가 발생하는 상황은 기존 mock
회귀 테스트와 구분한다. AWS 격리 스택을 재가동할 때 동일 FIS 조건, ECS
메모리 제한, 실제 운영 발행률에서 별도 검증할 수 있다.

## 2차 실험: 커넥션 풀 객체 수 확인

[CI run 52266401323](https://github.com/workspace-v2/KTB4-11th-Cloud/actions/runs/52266401323)
에서도 기존 70개 테스트, 예비 실험, 900개 SSE 실험을 모두 통과했다.
market-http의 실제 Prometheus endpoint에서 풀 객체 수를 조회했다.
가용 객체 수는 재구독으로 연결이 다시 사용되는지를 확인하는 보조 지표다.

| 단계 | in_use | available | acquiring | RSS (MiB) | 장애 해제 → 900개 첫 live 수신 |
|---|---:|---:|---:|---:|---:|
| 장애 전 | 1 | 0 | 0 | 225.22 | - |
| 10초 거절 | 1 | 0 | 0 | 225.91 | 1.608초 |
| 60초 신규 연결 응답 중단 | 1 | 0 | 0 | 226.78 | 0.203초 |
| 10초 거절 | 1 | 0 | 0 | 227.03 | 0.303초 |
| 종료 직전 | 1 | 0 | 0 | 227.26 | - |

최대 RSS 227.26MiB(장애 전 대비 약 2.04MiB, 0.91% 증가),
최대 익명 RSS 178.93MiB. 세 차례의 장애 후 900개 연결 모두 유지,
각 복구 후 두 채널 구독자 각각 1개, 두 live 이벤트 전원 수신, 비정상 종료 0건,
중복 이벤트 0건. 2차에서 추가로 확인한 풀 지표는 측정 시점의 값이며
장애 도중의 모든 순간에 동일함을 보장하지 않는다.
두 실험에서 총 여섯 차례 장애를 재현(독립 실행당 세 차례).
[2차 로그 기반 집계](second-run-summary.json).

초기 DB 스냅샷은 모의했고 장애 중 세 개 이벤트가 매 실행에서 유실되었다.
실제 AWS FIS, TLS/IAM, 고빈도 시세 이벤트, 장기 누수 및 ECS 한도는 미검증이다.
별도 애플리케이션 변경 없이 기존 복구 경로의 회귀 검증을 추가했다.


## 3차 실험: 실제 AWS FIS (2026-12-28 KST)

서울 리전의 격리 테스트 ECS 태스크 한 개에서 기존 애플리케이션 이미지와 Valkey Serverless TLS/IAM 인증을 유지했다. 테스트용 FIS/SSM 사이드카를 추가했고 애플리케이션 컨테이너 hard limit 2048MiB, 태스크 전체 4096MiB 조건이었다. AWS FIS `aws:ecs:task-network-blackhole-port`로 TCP 6379 egress를 60초 차단했다. 실험 completed (23:52:34~23:53:34 KST).

가격 SSE 초기 QuestDB 스냅샷이 QWP/WebSocket HTTP 404로 실패하여, 동일한 MarketSubscription을 사용하는 호가 SSE(`/orderbooks/stream`)로 전환했다. 태스크에 직접 연결했고 합성 종목 코드와 약 2초 간격 marker를 사용했다. 초기 900개 동시 연결은 MaxConnectionsError를 발생시켰으므로 10개/250ms씩 점진 연결한 뒤 900개 모두 수신하는 상태에서 장애를 주입했다.

| 지표 | 관측 결과 |
|---|---:|
| 장애 전 / 중 최소 / 종료 SSE 연결 | 900 / 900 / 900 |
| 장애 중 수신 0개 표본 | 28 / 30 |
| 장애 종료 후 첫 900개 전체 수신 표본 | 25.46805초 |
| 비정상 종료 / 중복 | 0 / 0 |
| 총 marker 표본 | 116 |
| 장애 직전 cgroup current (20개 표본) | 308.94–309.19MiB |
| 장애 중 / 종료 후 cgroup current 최대 | 309.36 / 309.97MiB |
| 장애 중 anon 최대 | 301.63MiB |
| 관측 풀 상태 (in_use / available / acquiring) | 1 / 99 / 0 |

CloudWatch에서 `market_subscription_reconnect_started` (connection_lost, ConnectionError)를 확인했다. 태스크 RUNNING 및 OOM 미발생. 25.46805초는 약 2초 간격으로 관측한 전체 수신 표본 시각이며 정확한 최초 메시지 수신 시각은 아니다. available 99는 초기 접속에서 형성됐으며 장애 중 증가를 관측하지 않았다. 이전 CI의 프로세스 RSS와 이번 cgroup 수치는 다른 지표다.

장애 중 Pub/Sub 이벤트 유실은 예상된 동작이며 신규 이벤트 수신 복구만 검증했다. 가격 SSE, ALB 경유 통합 검증(ALB /market/health 404, direct /health 200), 동시 접속 폭주 내성, 장기 누수 부재는 확인되지 않았다. 운영 서비스와 원격 state에 변경을 가하지 않았다. 임시 FIS 역할, 정책, 템플릿, SSM 등록 및 실험용 태스크 정의를 정리하고 기존 태스크 정의와 deregistration delay를 복원했다. ECS 서비스 2개 desired/running/pending 0, 테스트 EC2 5대 stopped 확인. 원시 표본은 테스트용 EBS에 보존했다.


## 4차 실험: 호가 초기 스냅샷 동시 조회 풀 고갈 (2026-12-29 KST)

실제 FIS 실험의 초기 900개 동시 접속에서 관측한 MaxConnectionsError의 발생 경로를 능동적으로 검증했다. 원본 AI의 `connect_valkey`, `MarketSubscription.run`, `current_orderbooks`를 변경하지 않고 호출했다. 호가 스냅샷은 pipeline GET으로 실제 일회용 Valkey의 합성 데이터를 읽는다. Pub/Sub 구독은 같은 풀에서 연결 하나를 점유한다. redis-py 8.1.0의 [async ConnectionPool 소스](https://github.com/redis/redis-py/blob/v8.1.0/redis/asyncio/connection.py)는 `max_connections = max_connections or 100`, 한도 도달 시 `MaxConnectionsError`를 발생시키는 경로를 포함한다. 앱의 기본 설정은 None이고 새 테스트 풀에서 실제 한도 100을 확인했다.

[CI run 52323753979](https://github.com/workspace-v2/KTB4-11th-Cloud/actions/runs/52323753979) 성공. 실험 코드 커밋 `b8965a1212a8354a6beefdcd2533572839c2ca0d`. 같은 Valkey 8.1.4, TCP reply chunk 50ms 인위 지연, 동일 합성 데이터, fresh pool, 900개 동시 코루틴 요청을 사용했다. 대조군에만 스냅샷 호출 앞 테스트용 Semaphore(32)를 적용했다.

| 지표 | 제한 없음 | Semaphore 32 |
|---|---:|---:|
| 성공 / MaxConnectionsError | 99 / 801 | 900 / 0 |
| 샘플 최대 in_use | 100 | 33 |
| 종료 in_use / available | 1 / 99 | 1 / 32 |
| 전체 요청 종료까지 | 0.252초 | 1.696초 |

실패가 즉시 반환되는 기준군의 종료 시간은 성공 처리량 또는 응답 지연 개선 비교에 사용할 수 없다. 기존 실패를 모두 성공으로 바꾸는 제한의 효과는 확인했으나 이는 저장소 함수 단위 비교다. AWS 실측 실패율이나 900개 동시 HTTP SSE 성공률이 아니다. 운영 적용 전 HTTP 스트림 초기 조회, 취소·타임아웃, 대기열 상한, 다른 풀 사용자 및 다중 프로세스를 검증해야 한다. 단순히 32를 운영 기본값으로 정하지 않는다. AI 레포는 읽기 전용으로 유지했다.

같은 CI에서 기존 70개 테스트, 12개 예비 SSE, 900개 가격 HTTP SSE(초기 DB 스냅샷 모의) 3회 반복 연결 장애도 통과했다. 900개 유지, 비정상 종료/중복 0, 최대 프로세스 RSS 227.56MiB, 복구 표본 0.409/0.414/1.414초. 각각의 복구 이후 풀 in_use/available/acquiring은 1/0/0이었다. 이 CI는 실제 FIS 실험과 다른 장애·메모리 지표이며 장애 중 메시지 유실은 여전히 존재한다. CI artifact 내 `smoke/pool-burst.json` 및 SSE 결과에 상세 측정값을 보존했다(14일). 이번 추가 검증에서 AWS를 재가동하지 않았다.
