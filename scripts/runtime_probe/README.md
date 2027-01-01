# ARM64 실행·probe 검증 (#20)

격리 internal Docker network와 일회용 MySQL8.0.46/Valkey8.1.4/PostgreSQL18/QuestDB10.2.0, 합성 사용자·쿠키 JWT·호가 이벤트를 사용한다. 외부 포트를 공개하지 않고 실제 금융 API·AWS·공유 DB에 연결하지 않는다. 기존 QA 컨테이너는 대상이 아니다.

먼저 BE의 검증 JAR를 기존 Dockerfile로 패키징하고 AI는 docker/market-http.Dockerfile을 사용해 linux/arm64로 빌드한다. org.opencontainers.image.revision 라벨은 실제 소스 SHA로 지정한다. 하네스는 이미 준비한7개 이미지의 아키텍처와 로컬 RepoDigest를 검사하고 실제 컨테이너 imageID를 별도로 기록한다. 로컬 digest 검증은 registry 게시나 Kubernetes 노드 배포 검증이 아니다.

```bash
python3 scripts/runtime_probe/run.py --out /tmp/runtime-new \
  --be-image <BE의ARM64후보> --market-image <market-http의ARM64후보>
```

기준선 관측에는 --baseline, AI만 보완한 단계에는 --market-only를 명시한다. **baseline/market-only의 pass는 그 범위만의 성공이다.** BE 보완이 끝나지 않은 상태를 전체 전환 성공으로 세지 않는다. full mode는 양쪽 probe 모두200이어야 진행한다.

실행 순서는 다음과 같다.

1. 태그를 로컬 digest로 고정하고 image/source/platform/user를 기록한다.
2. 격리 데이터 저장소를 시작한다. BE bootstrap에서 JPA create를 일회용 DB에만 한 번 적용하고 종료한다. 실제 후보는 ddl-auto=none으로 다시 기동한다. 공유 DB에는 적용하지 않는다.
3. 합성 사용자/계좌를 seed하고 기존 access_token 쿠키 인증으로 계좌 읽기200·현금1000000을 확인한다. 초기 하네스의 Bearer 인증 시도401은 기존 사용자 인증 계약과 맞지 않아 쿠키로 보완했다. 앱 인증 코드는 바꾸지 않는다.
4. 호가 snapshot 다음 증가하는 marker의 SSE 수신을 확인한다.
5. 계좌 읽기를 격리 MySQL 테이블 잠금으로 지연시키고 실제 요청의 DB 대기를 확인한 다음 SIGTERM을 보낸다. 기존 요청200·graceful 완료 로그·정상 종료·재기동 후 API200을 확인한다. Java의 SIGTERM 코드는0 또는143을 허용하며 SIGKILL/OOM이나 요청 실패를 성공으로 세지 않는다.
6. 대상 datastore를 각각 stop해 readiness503/liveness200, start 후 readiness200을 확인한다. market-only는 AI의 Valkey/PostgreSQL/QuestDB만 검사한다. full mode는 BE의 MySQL/Valkey도 검사한다.
7. 활성 SSE 연결 중 SIGTERM 후 연결 종료·프로세스 exit0·OOM 없음·기동 후 신규 marker 수신을 확인한다. 로컬 AI 실험은 graceful budget을3초로 override해 장기 SSE 종료를 관측한다. 기본 설정20초와 구분한다.
8. 실제 실행 imageID·runtime user·mount/포트 정보를 보존하고 실험 컨테이너/볼륨/network·임시 비밀 파일을 정리한다.

JWT와 DB 비밀번호는 무작위로 생성한0600 환경파일로만 전달하며 로그에서 해당 값을 치환한다. 비밀값이나 JWT를 artifact/CLI에 출력하지 않는다. datastore의 SQL/메타데이터 연결과 합성 API/SSE만 검사하며 실제 가격/봉·종목 API 및 금융 feed를 검증한 것은 아니다.

초기 시행의 Valkey image는 /data 익명 볼륨을 선언하므로 최종 하네스는 tmpfs로 덮고 docker rm -v를 사용한다. 이전 시행의 자동 이름 볼륨은 소유를 확정할 이벤트가 남아 있지 않아 무관한 dangling volume을 일괄 삭제하지 않았다. 명시적으로 만든 실험 자원 정리 결과와 이 한계를 구분한다. prune·기존 QA/캐시 삭제는 하지 않는다.

실제 결과는 Cloud#20과 포트폴리오 증거를 기준으로 기록한다. AI probe는 AI#2/PR#3에서 구현·검증했고 BE#6은 사용자 별도 확인 후 workspace-v2 포크에서만 보완했다. 원본100-hours-a-week 작업 디렉터리는 수정하지 않는다. VM·Kubernetes·운영 라우팅·전원 장애·exactly-once·장기 부하 검증이 아니다. 사용자 승인 아래 AI가 후속 구현·실험을 지원했다.
