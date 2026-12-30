# 로그 수집 기준선 검증 — #12

관련 이슈: [Epic #11](https://github.com/workspace-v2/KTB4-11th-Cloud/issues/11), [Test #12](https://github.com/workspace-v2/KTB4-11th-Cloud/issues/12). 선행 조사는 [#10](https://github.com/workspace-v2/KTB4-11th-Cloud/issues/10)이다.

## 목적과 판정 기준

기존 Cloud 소스 `e0490faf8b2e3799f5c849085b1e1d6c9c9d0124`의 ECS/AI Alloy 설정을 먼저 검증한다. 기존 WAL·재시도를 유지한 상태에서 Docker API 로그 수집과 Loki 전달의 정상·짧은 차단·강제 재시작 기준선을 확인한다.

실험 전 정한 기준은 각 실행에서 입력한 고유 ID 400개가 최종 조회에 모두 존재하고, 잘못 수집한 제외 대상·손상된 본문·해석 불가 레코드가 없는 것이다. 중복 행은 별도로 보고한다. 입력 0건 또는 중복된 입력 ID로 성공을 판정하지 않는다.

## 실행

Docker 엔진과 다음 이미지가 필요하다. 실행 스크립트는 로컬 이미지의 RepoDigest를 확인한 뒤 digest로 컨테이너를 실행한다. `python:3.14-alpine`의 정확한 digest도 manifest에 기록한다.

```bash
docker pull grafana/alloy:v1.20.1
docker pull grafana/loki:3.7.8
docker pull python:3.14-alpine
python3 -m unittest discover -s scripts/tests -p 'test_log_baseline.py' -v
python3 scripts/log_baseline/run.py --out docs/experiments/log-baseline/artifacts/repeated --runs 3
```

원본 두 설정을 기동하지 않고 validate만 실행하려면 다음 명령을 사용한다.

```bash
python3 scripts/log_baseline/run.py --out docs/experiments/log-baseline/artifacts/validate-only --validate-only
```

원본 전체 설정을 네트워크 없는 컨테이너에서 기본/experimental 수준으로 각각 validate한다. 실제 전달 실험은 원본의 Docker discovery·relabel·source·write 블록만 추출한다. 추출·입력 집계는 테스트에서 검증한다.

## 실제 실행 경로와 대조 조건

```text
BE 형식 합성 텍스트 / AI 형식 합성 JSON
  → json-file Docker 로그
  → 기존 ECS 라벨 또는 Compose 라벨 필터
  → 원본 앱 로그용 Alloy 구성과 WAL
  → Loki 3.7.8 로컬 filesystem
  → query_range 최종 원문 대조
```

- ECS와 AI 수집기는 별도 컨테이너이며 원본 WAL·무기한 재시도·필터를 유지한다.
- 로그 생성기는 실제 Docker stdout으로 출력하고, HTTP 응답으로 생성 시각·고유 ID·원문을 원장에 반환한다. 기존 BE/AI 앱이나 금융 API는 실행하지 않는다.
- 포함 대상은 ECS backend, Compose market-streamer다. 제외 대상은 ECS database와 Compose postgres로 매 단계 10건씩 발생시킨다.
- 각 포함 대상은 정상·수신 차단·재시작 전 대기·수집기 오프라인의 네 구간마다 50건을 발생시킨다. 따라서 실행당 포함 400건, 제외 80건이다.
- Loki pause 중 새 로그를 발생시키고 수집기 WAL/지표를 관측한다. 별도 재시작 구간에서는 미전송 로그가 있는 상태에서 수집기 두 개에 SIGKILL을 보내고, 정지 중에도 로그를 발생시킨 뒤 같은 볼륨으로 재시작한다.
- 조회는 고정 시작 시각·고유 run_id·limit 5000으로 수행한다. 상한에 닿으면 성공으로 처리하지 않는다. 현재 입력량은 상한보다 작다.
- 재시작 시 Docker의 임의 호스트 포트가 바뀔 수 있어 매번 포트를 재조회한다.
- 각 실험의 컨테이너·네트워크·볼륨만 이름과 라벨로 추적하고 finally에서 정리한다. 기존 컨테이너는 변경하지 않는다.

## 운영과 다른 부분

- Docker Desktop Linux arm64에서 수동으로 ECS/Compose 메타데이터 라벨을 부여한다. 실제 ECS 태스크/스케줄러 검증이 아니다.
- 앱 로그 블록만 실행하며 호스트 journal·시스템 로그·cAdvisor·Prometheus/AWS discovery는 실행하지 않는다. 전체 원본은 validate 범위다.
- 로그 드라이버는 json-file이다. 운영 awslogs·Docker dual logging cache·CloudWatch 경로의 동작을 검증하지 않는다.
- Loki는 S3 대신 로컬 filesystem을 사용한다. S3·권한·TLS·실제 운영 고가용성 검증이 아니다.
- 실험 전용 bridge와 localhost 임의 포트를 사용한다. 외부 egress 방화벽은 아니며 사용량 보고를 끄고 외부 목적지를 구성하지 않는다. Docker internal 네트워크에서는 이 환경의 publish 포트가 비어 있어 초기 준비가 실패했다.
- Alloy는 수집기당 512MiB/0.5 CPU 제한이다. 프로세스 RSS와 WAL 논리 파일 크기의 표본을 기록하며 연속 관측 peak 또는 ECS Task 메모리와 동일하지 않다.
- 지연은 생성 시각에서 최초 조회 관측 시각까지다. 폴링 지연·컨테이너/호스트 시계 차이·시나리오 대기 시간이 포함되며 정확한 저장 지연이 아니다.
- Loki 최종 조회에서 보이는 중복을 센다. 서버의 중복 제거로 보이지 않는 재전송까지 0회라고 주장하지 않는다.
- 원본 WAL의 1h segment 정책을 넘는 장애, 호스트/볼륨 상실, 장기 누수·로테이션·과부하 한계는 이 실험의 결론이 아니다.

## 결과 자료

- `manifest.json`: 원본 SHA·설정 hash·스크립트 hash·이미지 digest/아키텍처·실험 입력
- `validation/`: 원본 두 설정 × stability 두 수준의 명령·진단·종료 코드
- 실행별 `input.json`, `final-query.json`, `summary.json`, `timeline.json`: 원장·최종 레코드·판정·사건 시각
- `samples.json`, `*-storage.json`: 수집기 지표와 시점별 저장 파일 크기
- `cleanup.json`, 컨테이너 로그: 정리 결과와 실패 원인
- `source-snapshot/`: 해당 반복 실행의 실제 스크립트 사본. 다른 수정본을 섞어 비교하지 않는다.

초기 준비 실패와 본 실행을 구분해 보관한다. `artifacts/`의 원시 WAL/입력·로그는 자동 Git 등록하지 않는다. 결과 요약과 제출용 스냅샷은 포트폴리오 검증자료에 보관한다. 실행 결과 수치는 실제 산출물과 이슈에 기록하며 운영 수치로 표현하지 않는다.

## PR CI (#15)

#17 후속에서 원본 WAL의 SIGKILL 복구 누락을 격리 재현했다. `--transport wal`은 원본 비교 경로로 보존하며, 신규 `--transport otlp`은 공식 file-backed OTLP queue 후보를 사용한다. [원인·대안·한계](../log_wal/README.md)를 함께 참조한다. 운영 설정은 자동 교체하지 않는다.

Log Pipeline Validation workflow는 고정된 multi-platform 이미지 digest로 알려진 WAL 결함 재현(50/100), 같은 장애 조건의 영속 큐 회복(100/100), 원본 validate 4개·후보 validate 2개와 후보 경로의 Docker 전달 실험 1회를 실행한다. 집계·비교군 선정·marker/identity 회귀도 함께 수행하며 고유 수신 400/400·조회상 중복 0·제외 누출 0·본문/라벨/이벤트 시각 보존·정리 종료 코드 0을 별도 gate로 확인한다. 대량 raw/WAL 대신 제한된 합성 JSON/진단만 7일 artifact로 남긴다.

CI Linux amd64의 짧은 전달 결과와 로컬 arm64의 과부하/한도 비교 수치를 구분한다. 워크플로에는 AWS 자격증명·Terraform apply·배포 단계가 없다.
