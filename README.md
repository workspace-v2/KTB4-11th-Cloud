# StockSpoon Cloud

## 1. 프로젝트 소개

StockSpoon은 실시간 주식 시세를 기반으로 모의투자를 진행하고, AI 투자 전략과 성과를 비교할 수 있는 서비스입니다.

이 저장소는 **StockSpoon의 AWS 인프라를 Terraform으로 관리**하며, 네트워크·서비스 실행 환경·데이터 저장소·메시지 큐·모니터링 리소스의 구성을 담고 있습니다.

## 2. 인프라 아키텍처

사용자가 StockSpoon에 접속하면 **CloudFront가 요청을 수신**합니다.

- **정적 자산**: JavaScript, CSS 등의 파일을 S3에서 제공
- **페이지·API·시세 요청**: ALB를 거쳐 프라이빗 서브넷의 프론트엔드, 백엔드 API 또는 시세 서비스로 전달
- **데이터베이스 연결**: 백엔드에서 ProxySQL을 통해 MySQL에 접근

아키텍처 다이어그램에서 파란색은 **페이지·API**, 초록색은 **실시간 시세**, 분홍색은 **SQS 기반 비동기 요청**을 나타냅니다.

<img width="3020" height="1900" alt="image" src="https://github.com/user-attachments/assets/fae4f228-868e-4aa7-bcd1-2a5b721fe2ba" />


### 백엔드 재배포와 자동 롤백

EC2에서 ECS로 전환하며 신규 환경의 장애가 전체 서비스에 영향을 미치지 않도록 **스테이징 환경에서 카나리 배포와 자동 롤백을 검증한 뒤 운영에 적용**했습니다.

> [EC2 → ECS 트래픽 전환과 자동 롤백 상세 기록](https://velog.io/@xezixx/ec2-to-ecs-weighted-migration-rollback)

#### 1. ALB 기반 카나리 배포

스테이징 환경에서 ALB의 `/api/*` 전체에 카나리 배포를 적용하고, **80 RPS 부하 테스트**를 통해 신규 백엔드의 트래픽 가중치를 단계적으로 높이며 오류율과 응답 지연을 검증했습니다.

- **트래픽 전환**: `0% → 10% → 25% → 50% → 100%`
- **데이터 호환성**: 동일한 스테이징 DB에서 기존·신규 백엔드 간 계좌 생성·수정·조회 결과 일치 확인
- **운영 적용**: 주문·체결 관련 변경은 거래 영향을 줄이기 위해 장 마감 후 반영

#### 2. CloudWatch 기반 장애 감지

신규 대상 그룹의 요청 수와 5xx 오류 수를 기반으로 자동 롤백 알람을 구성했습니다.

| 항목 | 조건 |
|---|---|
| 집계 주기 | 1분 |
| 최소 요청·오류 수 | 요청 5건 이상, 5xx 3건 이상 |
| 롤백 임계값 | 오류율 5% 초과 |

**카나리 초기에는 요청량이 적어 오류율이 쉽게 왜곡될 수 있으므로**, 최소 요청·오류 건수를 함께 설정해 불필요한 롤백을 방지했습니다.
스테이징 검증에서 신규 백엔드의 5xx 오류율이 **18.18%(8/44건), 12.90%(4/31건)**으로 집계되었고, 설정한 조건에 따라 롤백 알람이 발생했습니다.

#### 3. 자동 롤백 실행 및 검증

CloudWatch 알람 발생 시 EventBridge와 Lambda를 통해 ALB 가중치를 자동 변경하도록 구성했습니다.

**롤백 흐름**: `CloudWatch → EventBridge → Lambda → ALB 가중치 변경`

**스테이징 검증 결과**

- **롤백 소요 시간**: 알람 전환부터 가중치 변경·재조회까지 약 1.2초
- **트래픽 복구**: 기존 100% / 신규 0% 전환, 이후 5개 1분 구간 신규 요청 0건 확인
- **롤백 상태 유지**: SSM Parameter Store에 상태를 저장해 알람 정상 복귀 후에도 롤백 가중치 유지

Lambda 로그와 CloudTrail로 가중치 변경을 검증했으며, **검증한 카나리 배포 및 자동 롤백 구성을 운영 환경에 적용**했습니다.

## 3. 저장소 구조

| 경로 | 역할 |
|---|---|
| [`shared-infra/`](shared-infra/) | VPC, 퍼블릭·프라이빗 서브넷, NAT Gateway 등 공통 네트워크 |
| [`app-server/`](app-server/) | 애플리케이션용 EC2, ALB, DNS 등 서비스 진입점과 서버 인프라 |
| [`ecs/`](ecs/) | ECS 클러스터, EC2 Auto Scaling 그룹, 백엔드·시세 서비스의 태스크 정의 |
| [`ai-server/`](ai-server/) | AI 서버의 개발·운영 인프라와 대시보드 설정 |
| [`redis/`](redis/), [`messaging/`](messaging/) | ElastiCache for Valkey, SQS 큐와 DLQ |
| [`ecr/`](ecr/), [`storage/`](storage/) | 컨테이너 이미지 저장소와 서비스에서 사용하는 S3 버킷 |
| [`monitoring/`](monitoring/) | Grafana 등 관측 도구를 실행하는 인프라와 관련 설정 |
| [`.github/workflows/`](.github/workflows/) | `main` 대상 PR의 Terraform Plan과 `main` 반영 후 변경된 인프라의 Apply |
