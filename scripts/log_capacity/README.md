# 기존 로그 경로 부하·적체 회복 검증 (#13)

Cloud #11의 Sub-issue #13. `scripts/log_baseline`의 설정 추출·격리 환경·정리 코드를 재사용한다. 원본 Alloy 설정과 선행 #12 스크립트를 수정하지 않는다.

## 실행

```bash
python3 -m unittest discover -s scripts/tests -p 'test_log_*.py' -v
python3 scripts/log_capacity/run.py --out docs/experiments/log-capacity/artifacts/measurement --outage
```

준비 확인은 `--rates 200 --duration 3`, 경계/상한 재확인은 `--rates <측정값> --runs 2`처럼 별도 신규 출력 경로로 실행한다. 기존 출력 디렉토리는 덮어쓰지 않는다. Docker Desktop와 #12의 고정 이미지 캐시가 필요하다. 이미지 태그를 실행 시 RepoDigest로 해석해 manifest에 고정한다.

## 입력과 측정

- BE 텍스트/AI JSON 각 1개 생성기, 레코드 본문 1,024B. 메타데이터를 제외한 payload는 이벤트 ID별 의사난수 hex 문자열이다. stdout 개행·Docker JSON·전송 protobuf 비용은 본문 bytes/s와 다르다.
- 총 목표 200/1,000/4,000/8,000 events/s × 각 12초. 각 소스가 절반을 발생시킨다. 생성기는 절대 스케줄 기준으로 pacing하며 실제 발생량·단조 시계 경과시간·지각 최대값을 응답한다. 목표 달성 실패를 수집기 한계로 설명하지 않는다.
- 선택한 수신처 정지 시험은 Loki pause 동안 총 2,000 events/s ×15초, 재개 후 신규 1,000 events/s ×20초다. 옛 적체 회복과 전체 최종 수신을 별도로 관측한다.
- 입력 원장은 생성기 컨테이너가 stdout 출력 직후 호스트 실험 경로에 gzip JSONL로 기록한다. HTTP 응답은 요약만 반환해 대량 원장을 응답 메모리에 적재하지 않는다.
- 생성 구간의 host 요청 시작/응답 시각을 보존하지만 별도의 정밀 시계 보정은 하지 않는다. 지연은 컨테이너 생성 wall clock→호스트 최초 조회 관측이며 시계 오차·조회 비용·약 3초 대기와 측정 실행 비용을 포함한다.
- 관측기는 `count_over_time`의 조회 건수와 ID가 100의 배수인 표본의 최초 조회 시각을 보존한다. 건수는 고유 ID 수가 아니며 최종 정확성 판정은 전체 조회와 원장 대조로 수행한다. 표본 지연은 미관측 표본 수와 함께 기록하며 전체 로그 지연/SLO로 확대하지 않는다.
- 최종 query_range는 1,000건 limit 도달 시 시간을 이분할한다. 반열린 구간으로 필터링해 경계 중복을 제거하되 실제 동일 타임스탬프/중복 행은 보존한다. 단일 타임스탬프에서 limit에 도달하면 완전 수집을 보증하지 않고 실패한다.

## 안전 상한과 제한

수집기 각 512MiB/0.5CPU, Loki 512MiB/1CPU, 생성기 각 128MiB/0.5CPU, 관측기 128MiB/0.2CPU. swap 상한도 메모리와 동일하게 둔다. 관측기는 Docker 통계·종료/OOM·원본 컴포넌트 지표·논리/할당 저장량을 표본 수집한다. 메모리 90% 연속 2표본·OOM/비정상 종료·수집기 저장 256MiB·컨테이너별 로그 400MiB·실험 파일/볼륨/로그 합계 1GiB·host/VM free 15GiB 미만 시 중단한다. 생성 요청 자체도 소스당 100,000건·60초로 제한한다.

Docker log rotation은 64MB×4로 둬 이번 입력량보다 충분하게 유지한다. 운영의 awslogs/dual logging cache와 같지 않다. Loki 설정은 #12의 filesystem 대조군(수신 한도 4MiB/s, burst 8MiB)을 재사용한다. 입력 source rate와 실제 전송 batching에 따라 다른 한도도 먼저 도달할 수 있다. WAL·무기한 재시도를 끄거나 불리한 비교군을 만들지 않는다.

부하 발생·수집·저장·조회·관측 모두 같은 Docker Desktop 4CPU VM 자원을 공유한다. 측정 부하와 CPU throttling이 결과에 영향을 준다. 관측 주기는 3초 대기 + 측정 실행 시간이므로 정확히 3초가 아니다. CPU/메모리 최대는 표본이며 연속 peak가 아니다. 회복은 각 구간 입력 종료 또는 수신처 재개 후 count 조회 및 고유 ID/본문 대조 완료 시점의 상한 관측값이며 기본 90초로 제한한다.

원시 소스 snapshot·볼륨·코드 사본은 포트폴리오 디렉토리에 복제하지 않는다. 결과 원장·조회·지표·사건·manifest·정리 기록을 근거로 이슈와 포트폴리오 문서를 갱신한다. 기존 QA 컨테이너나 AWS는 변경하지 않는다. Kafka/Java 도입, 설정 개선, commit/push/PR은 이 시험 범위 밖이다.

## 준비 실패 기록

첫 전체 측정은 최종 5,000건 조회가 Loki 내부 gRPC 4MiB 응답 한도(약 5.3MB)에 걸려 timeout으로 미완료 처리했다. 조회 limit를 1,000건으로 줄이고 재귀 분할을 유지했다. count가 예상치를 넘는 경우에도 성공으로 단정하지 않고 원장 대비 고유 ID 수신을 대조하도록 회복 측정기를 보완했다. 기존 Loki/Alloy 설정은 바꾸지 않았다. 이 실행은 최종 반복과 섞지 않는다.

분석/포트폴리오 증거 내보내기는 `python3 scripts/log_capacity/analyze.py --artifacts docs/experiments/log-capacity/artifacts --out <새 증거 경로>`를 사용한다. 원장과 최종 응답을 독립 재집계하고, ID·시각·라벨·본문 길이/SHA256만 담은 gzip JSONL을 생성한다. 전체 본문·소스·WAL은 복제하지 않는다. 입력 원문과 조회 원문의 hash를 대조한 후 원래 스크립트 집계와도 일치하는지 확인한다.
