# WAL 재시작 누락의 원인 격리와 영속 큐 대안 (#17)

Alloy v1.20.1의 `loki.write` WAL은 아직 쓰기 중인 segment를 소비 완료로 표시할 수 있다. 성공한 warm-up 뒤 같은 segment에 미전송 로그가 추가되고 SIGKILL이 발생하면 다음 segment부터 시작해 미전송 로그를 건너뛴다. [upstream #7112](https://github.com/grafana/alloy/issues/7112)와 일치하는 경로이며 수정 제안 #7724는 미병합이다. 최신 버전으로 해결됐다고 가정하지 않는다.

## 격리 재현

```bash
python3 scripts/log_wal/reproduce.py --out /tmp/ss-wal-proof --transport wal
python3 scripts/log_wal/reproduce.py --out /tmp/ss-queue-proof --transport otlp
python3 scripts/log_baseline/run.py --out /tmp/ss-docker-proof --runs 1 --transport otlp
```

기존 baseline 안내의 고정 Alloy/Loki/Python 이미지가 필요하다. 출력은 새 경로를 사용한다. 일회용 컨테이너·볼륨·network와 localhost 동적 포트만 사용하며 종료 후 해당 실험 자원을 정리한다. 운영 대상으로 실행하지 않는다.

첫 두 명령은 Docker 로그 재수집의 영향을 제거하기 위해 `loki.source.api`로 직접 합성 로그를 넣는다. 같은 50건 warm-up → 수신처 정지 → 50건 pending → 수집기 SIGKILL → 같은 볼륨 재시작 → 수신처 재개 조건을 사용한다. pause는 수신처 커널 소켓에 요청을 보관할 수 있으므로 이 최소 재현은 수신처를 stop한다. 마지막 명령은 기존 400건 Docker/pause/SIGKILL 시나리오를 그대로 유지한다.

- `wal`: 100건 중 50건 미조회, 누락 50개 ID가 segment 0 파일에 존재, 유효 CRC marker=0, 재시작 watcher segment=1일 때 **알려진 결함 재현**으로 종료 코드 0을 반환한다. 전달 성공을 뜻하지 않는다.
- `otlp`: 100건 전량 수신·조회상 중복 0 및 종료 전 큐 파일 내 pending ID 50개를 요구한다. 누락을 허용하지 않는다.
- Docker 후보 경로: 400/400·본문·기존 service/cluster/environment/host/task 라벨·이전 조회와 이벤트 시각 일치·조회상 중복 0을 요구한다. 원본 validate 4개와 후보 validate 2개를 구분한다.

marker는 공식 v1 포맷(14바이트, `01`, big-endian segment, IEEE CRC32)으로 검증한다. `*-wal-proof.json`의 ID 탐색은 파일 내 동일 바이트열이 있다는 양성 증거다. Snappy 압축 레코드를 완전히 디코딩하지 않으므로 미발견을 WAL 부재로 해석하지 않는다. 원시 WAL/queue DB는 artifact에 올리지 않는다.

## 선택한 후보 경로

Docker discovery/filter → `loki.source.docker` → Loki/OTLP bridge → 라벨/메타데이터 변환 → resource grouping → `otelcol.exporter.otlphttp`의 file-backed sending_queue → Loki native OTLP 수신이다. [공통 export 템플릿](../../monitoring/log-pipeline/persistent-export.alloy)을 실제 ECS/AI 앱 블록 뒤에 조합해 시험한다. 원본 운영 설정과 이미지 버전은 바꾸지 않았다.

- `otelcol.storage.file`: 같은 영속 볼륨의 `LOG_QUEUE_DIRECTORY`, `fsync=true`
- `LOKI_OTLP_URL`: `/otlp`로 끝나는 Loki OTLP base URL. exporter가 `/v1/logs`를 추가한다.
- file storage는 이 버전에서 public-preview다. 실행/validate에 `--stability.level=public-preview`를 명시한다. 기존 WAL의 자체 패치·이미지 빌드·향후 포크 유지 부담을 피하려고 공식 컴포넌트를 택했으며 preview 위험은 남는다.
- 메모리 batch processor는 큐 앞에 두지 않는다. 큐는 10,000 requests, consumer 1, overflow 대기, 재시도 시간 만료 없음이다. 현재 bridge의 요청당 크기와 별개로 운영 용량/디스크 상한을 보장하는 설정이 아니다.
- `service_name`을 OTLP 표준 `service.name`으로 옮긴 뒤 Loki에서 다시 `service_name` 라벨로 매핑한다. Loki의 resource index label 설정도 함께 필요하다. 라벨·본문의 계약 검사를 생략하지 않는다.
- bridge가 붙인 변환용 `loki.attribute.labels`와 매 재수집 때 달라지는 observed receipt time을 제거한다. 원본 이벤트 시각은 보존한다. 변경되는 observed metadata가 Loki 중복 판정에 영향을 주는 현상을 중간 실험에서 확인했다.

## 결과 해석과 한계

공식 지원 경로를 사용하되 public-preview 상태와 운영 검증 한계를 공개한다. 단순 버전 변경, WAL 끄기, 체크포인트 삭제, 종료 완화, 대기 시간 연장으로 성공을 만들지 않는다. Kafka는 이 체크포인트 결함의 해결책으로 추가하지 않는다.

이 경로는 at-least-once다. Loki 조회상 중복 0은 네트워크 재전송 0이나 exactly-once가 아니다. SIGKILL·짧은 수신처 장애·같은 볼륨 조건만 검증한다. source/bridge의 디스크 기록 전 구간, 호스트·볼륨 상실, 디스크 full/손상·장기 정지·과부하·큐 포화·운영 롤백은 미검증이다. fsync 설정만으로 전원 장애 복구가 검증됐다고 주장하지 않는다.

운영 적용·기존 WAL 데이터 이관은 수행하지 않았다. 기존 전송을 중단하기 전에 pending을 확인/배출해야 하며 기존 WAL·볼륨을 삭제하거나 새 큐가 기존 WAL을 자동 복구한다고 가정하지 않는다. 같은 storage/queue component ID·경로를 유지해야 한다. AWS 배포와 호스트 시스템 로그 전환은 별도 작업이다.

PR CI는 알려진 WAL 결함 재현과 새 큐의 같은 조건 회복, 기존 Docker 400건 전달을 각각 실행한다. Linux amd64 CI와 로컬 arm64 결과를 구분한다. 임시/실패 시행을 포함한 실제 결과는 #17과 포트폴리오 검증자료에 기록한다. 사용자 승인 아래 AI가 후속 조사·구현·검증을 지원한 작업이다.
