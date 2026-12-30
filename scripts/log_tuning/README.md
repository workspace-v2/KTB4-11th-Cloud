# #14 Loki 수신 한도만 조정한 교차 비교

원본 운영 설정과 #13 코드는 수정하지 않는다. 기존 실험을 상속하고 Loki 대조군 yaml의 ingestion_rate_mb/ingestion_burst_size_mb 두 값만 4/8→8/16으로 변경한다. CPU·메모리·이미지·부하·WAL·재시도·쿼리·안전 상한은 같다.

```bash
python3 -m unittest discover -s scripts/tests -p 'test_log_*.py' -v
python3 scripts/log_tuning/run.py --out docs/experiments/log-tuning/artifacts/paired
python3 scripts/log_tuning/analyze.py --artifacts docs/experiments/log-tuning/artifacts/paired --out <새 증거 경로>
```

순서는 baseline,tuned,tuned,baseline,baseline,tuned로 각 3회다. 매번 새 컨테이너/볼륨이며 포트·이름만 달라진다. 기존 QA 컨테이너 보존, 원격 CI/AWS/배포 없음. 실험 중 다른 DB/부하 테스트를 실행하지 않는다.

입력은 매회 1KiB × 총 8,000건/초 ×12초, 수신처 15초 정지 동안 2,000건/초, 재개 후 신규 1,000건/초 ×20초다. 로그 경로는 합성 BE 텍스트/AI JSON→Docker json-file→Alloy→filesystem Loki로 운영 awslogs/S3와 다르다.

첫 count 관측 시간과 전체 고유 ID/본문 대조 시간을 별도 기록한다. count는 중복/누락 판단 근거가 아니며 최종 원장 대조가 필수다. 적체 회복 지표는 쿼리 실행/검증 비용을 포함하고 표본 자원 최대는 연속 peak가 아니다. 429는 고부하 구간 표본과 실행 전체 누적 표본을 구분한다.

입력·조회 전체 원문은 임시 원시 자료에 보관하고 포트폴리오에는 ID/시각/라벨/본문 SHA256·길이 인덱스만 내보낸다. 복구/조회/안전 상한과 제약은 scripts/log_capacity/README.md를 따른다. 조정군이 성공해도 최대 지속 용량·운영 성능/Kafka 불필요를 일반화하지 않는다.


## 새 실행과 과거 결과의 구분

시계 이상이 없는 새 6회는 replacement.json 없이 분석한다. 분석기가 시계 차이를 검출한 경우에만 제외 대상을 명시하고 한 번 재측정한다.

```bash
python3 scripts/log_tuning/repeat.py --artifacts <새 실험 경로> --exclude-run <실제 이상 실행 디렉토리명>
```

제외 대상은 해당 자료에 존재하고 벽시계/단조 시계 차이가 1초 이상이어야 한다. 기존 replacement.json은 덮어쓰지 않는다. 제외/대체의 비교군이 같고 유효 각 3회가 유지돼야 분석이 성공한다. PR 게시 전 과거 실행 ID 고정을 제거했으며, 기존 측정 당시 실행기/분석기는 무시되는 원시 source-snapshot에 보존했다. 과거 성능 수치를 새 도구로 다시 측정한 것으로 표현하지 않는다.

PR CI는 전체 부하 비교 대신 집계/선정 회귀와 #12 Docker 전달 기준선 1회를 수행한다. CI 아키텍처와 기존 로컬 과부하 환경을 구분한다.
