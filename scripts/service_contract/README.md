# Kubernetes 선행 실행·이미지 계약 (#18)

상태는 **고정 소스 조사 및 in-process 검증 완료**다. 이미지 빌드·기동·Kubernetes 배포 완료가 아니다. `contract.json`의 image_ref는 아직 null이며 서비스 배포 gate는 blocked다. #10의 전체 구조 조사 이후, 실제 첫 배포에 필요한 계약만 좁혀 정리했다.

## 소스 기준과 재검증

- Cloud main `e0490faf8b2e3799f5c849085b1e1d6c9c9d0124`
- AI main `120fc1cab000903ec1bb41edf7d963767e7fa76a`
- BE 후보 `60e0e56130ae39460dc1dd8bbe7956e4077e8695` (PR#5, dev 미병합). 원격 dev는 `337615893f3ee660186c3a8d455e6257106c1d5e`다. 계좌 정합성 수정이 포함된 후보와 기존 dev를 구분한다.

`contract.json`에 출처 파일의 SHA256을 기록했다. 각 저장소를 지정해 아래 명령으로 고정 Git object를 재검증한다. 앱·외부 API를 실행하거나 Git을 변경하지 않는다.

```bash
python3 scripts/service_contract/verify_sources.py --cloud <Cloud저장소> --ai <AI저장소> --be <BE저장소>
```

종료 코드0은 소스 근거 일치만 뜻한다. 출력의 image_or_runtime_verified는 false다. 최신 HEAD와 고정 근거가 다르면 먼저 diff를 읽고 계약·근거를 갱신한다. 소스 SHA나 Dockerfile hash를 실행 이미지 digest로 사용하지 않는다.

## 첫 전환 범위

| 실행 단위 | 현재 코드 계약 | 첫 격리 환경의 선택 |
|---|---|---|
| BE | Java21, 8080, Docker ENTRYPOINT는 java/OTel agent/application.jar | Deployment 후보. 계좌 읽기 API·권한·DB 정합성을 합성 사용자와 격리 MySQL로 확인 |
| market-http | Python3.14, market-http 명령,8000, 기본 metrics9100은127.0.0.1 | Deployment 후보. 호가 snapshot/PubSub/SSE를 합성 marker로 검증 |
| market-streamer | market-streamer 명령, PostgreSQL 종목 조회·Valkey·Kiwoom, 기본 mode=real | 실제 외부 feed는 첫 단계 제외. 합성 publisher가 데이터 생성. 실제 streamer 검증으로 기재하지 않음 |
| 상태 저장소 | MySQL/ProxySQL, Valkey, PostgreSQL/QuestDB | 앱 이전과 분리. 격리 fixture/마이그레이션을 준비하고 공유 데이터·운영 계정에 연결하지 않음 |
| 로그 | #17의 file-backed queue 후보는 별도 PR#16에 있음 | Kubernetes에서 Docker socket 수집 설정을 그대로 쓰지 않음. containerd/CRI 로그 경로와 노드별 영속 queue는 해당 단계에서 별도 검증 |

BE 대표 요청은 `GET /api/v1/users/me/accounts`이며 실제 합성 JWT·user/account fixture를 사용한다. 인증 없는 health 성공을 업무 API 성공으로 세지 않는다. MySQL 직접 연결로 시작하면 기존 ProxySQL 경로를 검증한 것은 아니다.

시세는 `/orderbooks/stream`에서 초기 snapshot과 이후 증가하는 marker 수신을 구분한다. 가격/봉·종목 조회는 QuestDB/PostgreSQL 의존성이 있으므로 호가 성공으로 해당 경로까지 성공했다고 쓰지 않는다. 앱 설정상 `MARKET_HTTP_QUESTDB_CONF`, `MARKET_HTTP_POSTGRES_DSN`, `MARKET_HTTP_VALKEY_HOST`는 필수다.

## 기동·설정 경계

- BE DB 필수값은 SPRING_DATASOURCE_URL/MYSQL_USER/MYSQL_PASSWORD/JPA_DDL_AUTO다. 카카오/JWT 등 필수 placeholder도 계약에 맞는 실험값을 별도 Secret으로 공급한다. 실제 비밀값을 계약이나 명령행에 쓰지 않는다.
- 공유 DB 자동 schema 변경을 금지한다. fixture schema 준비와 앱 기동을 분리한다. BE JPA_DDL_AUTO=none 및 환경별 우선순위를 확인한다. AI는 시작 시 마이그레이션하지 않는 기존 책임을 유지한다.
- 격리 첫 단계에서 ORDER_QUEUE_ENABLED/AI_REQUEST_QUEUE_ENABLED/REPORT_QUEUE_ENABLED=false, AI_SETUP_DISPATCH_ENABLED/REPORT_DISPATCH_ENABLED=false 및 legacy Kiwoom 비활성화를 명시한다. 보고 queue의 기본 true를 그대로 사용하지 않는다. 다른 스케줄/bean까지 모두 비활성화됐다는 보장은 아니므로 실제 기동에서 외부 연결 시도·종료 조건을 관측해야 한다.
- MARKET_HTTP_BASE_URL을 격리 market-http 서비스 주소로 반드시 바꾼다. 코드의 기본 운영 도메인으로 나가지 않게 한다.
- market-http는 시작 시 Pub/Sub subscribe ACK를 기다린다. health 요청 자체는 Valkey/PostgreSQL/QuestDB를 검사하지 않는다. startup 성공과 이후 구독 건강을 분리한다.
- `MARKET_HTTP_DOCS_PATH_PREFIX=/market`는 문서 root_path다. 실제 API 경로에 /market을 추가하지 않는다. 외부 /market/*는 prefix를 제거해 전달하고 SSE buffering/cache/idle timeout을 별도로 검증한다.
- metrics9100의 기본 loopback bind는 Pod 외부 scrape 가능성을 보장하지 않는다. 필요한 경우 전용 내부 포트·bind·접근 정책을 함께 정하며 public ingress로 노출하지 않는다.

## probe·종료 계약과 확인된 빈틈

| 대상 | 관측 | 필요한 후속 검증 |
|---|---|---|
| BE | SecurityConfig가 정확한 GET /actuator/health만 permitAll. probes 그룹·별도 경로 설정은 없음 | /actuator/health/liveness/readiness의 실제 활성화·비인증 접근·보안 범위 확인. 종합 health를 그대로 liveness로 재사용하지 않음 |
| market-http | /health는 status ok 고정 응답. 초기 구독은 lifespan에서 시작 | 프로세스 생존과 구독/필수 의존성 준비를 분리. 재연결 중 readiness 실패·복구 후 성공을 검증 |
| SSE 종료 | MetricsServer.handle_exit는 shutting_down을 표시. 메모리 테스트에 server_shutdown 지표 해제 검증 존재 | 실제 SIGTERM·Pod 삭제·신규 라우팅 제외·TCP 종료·재연결·신규 marker를 별도로 측정 |
| streamer | 평일08:50 KST systemd timer, flock·on-failure 재시도,15:40 KST timeout 종료 | 상시 Deployment로 옮기지 않음. 나중에 Job/CronJob 중복 방지·시간대·장 종료·지연 실행 의미를 결정 |

Kubernetes의 readiness 실패는 트래픽 제외, liveness 실패는 재시작 책임이다. DB/Valkey 공통 장애를 일괄 liveness 재시작으로 연결하지 않는다. startup budget, 앱 shutdown budget, 라우팅 제외 대기와 Pod grace를 명시한다. preStop도 Pod 종료 유예에 포함되므로 시간을 별도로 더 얻는 것으로 계산하지 않는다.

Spring graceful shutdown의 설정 부재를 기능 부재라고 단정하지 않는다. 프레임워크 기본값과 실제 SIGTERM 결과를 구분하고 검증 환경에서는 server.shutdown 및 shutdown-phase timeout을 명시한다. market-http main의 Uvicorn.Config에는 graceful timeout을 명시하지 않아 실제 종료 한도 확인이 필요하다. 임의30초 값을 검증 결과로 기록하지 않는다.

## 이미지 생성·수용 계약

1. source SHA와 dirty 여부, dependency lock/export hash, Dockerfile hash를 기록한다. AI는 uv.lock만 아니라 실제 Docker가 설치하는 docker/requirements/*.txt도 고정한다.
2. BE는 CI에서 검사한 application.jar를 그대로 패키징한다. AI production은 통합 docker/app.Dockerfile을 사용하고 dev는 digest 전달 경로가 있다. 이미 있는 JAR 재사용/digest를 새 성과로 중복 기재하지 않는다.
3. **AI 통합 이미지 기본 CMD는 portfolio-rebalancer다.** market-http/streamer 배포에서는 각각 command=[market-http]/[market-streamer]를 명시한다. 같은 이미지를 쓴다는 이유로 기본 실행을 허용하지 않는다. 첫 전환 후보는 작은 서비스별 Dockerfile을 우선 비교하되 아직 빌드·배포 선택을 확정하지 않았다.
4. 기존 BE/AI 발행 CI의 platforms는 linux/amd64다. 로컬 ARM64 Linux VM에는 ARM64 실행 검증 이미지가 필요하다. 태그 존재나 base image의 multi-arch 지원만으로 앱 이미지 호환성을 인정하지 않는다.
5. 검증 artifact → registry manifest/index digest → 선택 platform의 manifest → 배포 선언 → 런타임 실제 imageID를 연결한다. Docker config image ID, OCI archive hash, registry digest를 같은 값으로 혼용하지 않는다. latest/SHA 태그만으로 수용하지 않는다.
6. 후보 이미지의 사용자·실행 명령·포트·설정·비밀 제외·기동·probe·정상 API/SSE·SIGTERM 결과를 기록한다. 아직 이 계약의 image_ref는 null이며 빌드/기동 증거가 없다.

BE CD는 SHA 태그 입력 경로, AI dev는 digest 경로, AI main은 latest 배포 경로로 다르다. Kubernetes 전환에서는 검증된 digest를 한 배포 선언 주체가 변경하도록 설계한다. 이 단계에서 기존 CD를 수정하거나 배포하지 않았다.

## 실행한 검증과 다음 작업

고정 의존성 준비:

```bash
uv sync --locked --package market-http --group dev
uv run --no-sync pytest services/market-http/tests/test_app.py services/market-http/tests/test_settings.py services/market-http/tests/test_prometheus.py
# 위 AI 환경의 Python으로 실행한다.
<AI저장소>/.venv/bin/python scripts/service_contract/observe_health.py --ai <AI저장소>
```

기존 테스트43개를 실행해 실패/오류/건너뜀0을 확인했다. 별도 관측은 기존 FakePubSub에서 정상 구독 후 오류를 넣고 다음 구독의 ACK를 막았을 때 /health가200인 것을 확인했다. 메모리 대역 기반이며 실제 Redis 네트워크 장애·이미지 기동·실제 SIGTERM 검증이 아니다. Starlette/httpx deprecation 경고1개는 기록하고 관련 없는 의존성 변경은 하지 않았다.

다음 우선 작업은 **격리 ARM64 후보 이미지 빌드·기동과 probe 계약 보완**이다. 완료 기준은 manifest/platform/소스 식별, BE API와 market-http SSE 정상 경로, 의존성 장애 시 readiness와 liveness의 분리, 실제 SIGTERM 종료 결과다. 아직 BE/AI 앱 코드를 수정하지 않았다. BE 수정은 해당 AGENTS의 별도 승인 절차를 따르며 이번 조사로 변경 승인을 간주하지 않는다.

그다음 kubeadm CP1·워커3의 Linux VM/클러스터 구축으로 진행한다. 호스트는24GiB RAM·10CPU, 가용 디스크 약48GiB를 관측했다. PATH에서 limactl/multipass/qemu/colima를 찾지 못했으며 설치 여부를 단정하지 않는다. VM 도구·디스크·CPU/RAM/Pod request 예산과 버전을 먼저 고정한다. 기존 ECS Task의4GiB 한도를 작은 워커에 그대로 request로 옮기지 않는다. VM/앱 배포·AWS·실 금융 API·DB schema 변경·merge/close는 미실행이다.

문서 근거: [Kubernetes probes](https://kubernetes.io/docs/concepts/workloads/pods/probes/), [종료 유예](https://kubernetes.io/docs/concepts/containers/container-lifecycle-hooks/), [Spring probes](https://docs.spring.io/spring-boot/reference/actuator/endpoints.html#actuator.endpoints.kubernetes-probes). Context7의 Spring 문서는 요청4.1.1보다 이전4.1.0을 반환했으므로 해당 내용은 설계 참고로 사용하며4.1.1 실제 실행 검증으로 표현하지 않는다.
