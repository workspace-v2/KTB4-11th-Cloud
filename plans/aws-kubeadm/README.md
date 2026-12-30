# StockSpoon AWS kubeadm 구성·비용·검증 계획

Cloud #23 / 상위 Epic #9. 2026-12-30 조회 기준의 **구축 전 제안**이다. 이번 작업은 공개 단가 조회·설계·계산이며 AWS 리소스 생성, IAM 변경, 배포, 장애 주입은 실행하지 않았다. 계정 내 현재 자원·할당량·인스턴스 제공 여부도 아직 조회하지 않았다.

## 목표와 기존 실습의 재사용 범위

사용자가 직접 실습한 Terraform·SSM → kubeadm·Flannel → Helm·Argo CD 절차를 활용한다. 기존 구조 전체를 복제하거나 새 도구 도입을 성과로 삼는 요구가 아니다. StockSpoon의 HTTP/SSE·업무 정합성·서비스 연속성·로그 전달을 검증할 환경을 만든다.

참조 [k8s-pilot lab](https://github.com/workspace-v2/k8s-pilot/blob/main/lab/README.md)은 CP1·워커2, CP의 MySQL/Redis/NFS 동거, amd64 이미지 수동 전달 방식이다. [Terraform](https://github.com/workspace-v2/terraform/blob/main/k8s-pilot/main.tf)은 단일 subnet·CP1이다. 기존 community-service의 GHCR/GitOps 갱신 workflow는 현재 job 조건으로 비활성화돼 있다. 파일이 존재한다고 실행 중인 파이프라인으로 간주하지 않는다.

| 기존 실습에서 활용 | StockSpoon에 맞게 바꿀 부분 |
|---|---|
| Terraform의 EC2·SG·SSM 준비 | 전용 state·VPC·3AZ·CP3/워커3·API LB, 기존 운영 state 참조/수정 제외 |
| kubeadm·containerd·systemd cgroup·Flannel | ARM64, 고정 버전, node-ip/API/CNI 주소 일치, 3-member stacked etcd |
| Helm·Argo CD·App of Apps | 처음에는 필요한 앱/플랫폼만 단계 배포, 승인·검증된 image digest 사용 |
| 합성 API 부하·워커 재부팅 | 실제 계좌 API/긴 요청·SSE·CP 장애·DB 정합성·로그 원장 검증 |
| 로컬 이미지 전달 경험 | 검증 ARM64 artifact→전용 registry digest→실제 imageID 추적. CP에서 앱을 새로 빌드하지 않음 |

## 권장 구성

서울 ap-northeast-2의 독립 실습 VPC에 서로 다른 가용영역3개를 선택한다. AZ 이름·CIDR·계정은 실제 조회 후 확정한다. 아래는 리소스 역할과 초기 사양이며 처리 용량 보장이 아니다.

| 역할 | 수량·초기 사양 | 저장소·배치 |
|---|---|---|
| CP + stacked etcd | 3 × t4g.medium (2vCPU/4GiB) | 각 AZ1대, encrypted gp3 20GiB/대. CP NoSchedule 유지, 앱/DB/NFS 미배치 |
| 앱·플랫폼 워커 | 3 × t4g.large (2vCPU/8GiB) | 각 AZ1대, encrypted gp3 40GiB/대. BE·market-http replica 분산, Traefik·관측·GitOps |
| 격리 저장소 서버 | 1 × t4g.large (2vCPU/8GiB) | 1AZ, root20GiB + data40GiB gp3. 일회용 MySQL/Valkey/PostgreSQL/QuestDB. 쿠버네티스 노드는 아님 |
| API 엔드포인트 | internal NLB 1개 | 3AZ, TCP6443→CP6443, cross-zone 활성 후보·TCP healthcheck. readiness는 별도 확인 |
| 앱 진입점 | internet-facing ALB 1개 | 3AZ, HTTPS→고정 NodePort의 Traefik→Service→Pod. 실험 클라이언트 IP만 허용 |

**클러스터 노드는6대, EC2 총7대**다. DB를 CP에 두어 CP 장애 실험이 DB 종료 실험으로 바뀌는 것을 피한다. 저장소 서버는 의도적으로 단일 인스턴스이며 해당 AZ·서버 장애의 업무 DB HA는 이 실험으로 입증하지 않는다. 기존 운영 DB/Valkey는 사용하지 않는다. 워커에 단일 DB Pod/PV를 둔 6대 안은 더 저렴하지만 워커 장애와 DB/PV 장애가 겹쳐 이번 원인 분리에는 채택하지 않는다. RDS·ElastiCache 등 관리형 DB 도입은 이번 최소 검증에 추가하지 않는다.

```mermaid
flowchart LR
  Client[실험 클라이언트] --> ALB[전용 HTTPS ALB]
  ALB --> Ingress[워커의 Traefik]
  Ingress --> Apps[BE / market-http replicas]
  Apps --> Data[별도 격리 저장소 EC2]
  Worker[워커 kubelet] --> NLB[전용 internal NLB 6443]
  NLB --> CP[3AZ CP + stacked etcd 3개]
  Apps --> CRI[CRI 로그]
  CRI --> Collector[노드 수집기 + 영속 큐]
  Collector --> Loki[Loki / 전용 실험 저장소]
```

### 네트워크·관리 경로

- 실험 초기에는 전용 퍼블릭 subnet3개에 EC2 public IPv4를 주어 패키지/이미지·SSM 아웃바운드를 제공한다. public IP가 있어도 inbound를 공개하지 않는다. SSH22·DB·API6443·NodePort를 인터넷에 개방하지 않는다. 운영 표준 사설망 구성과 동일하다고 설명하지 않는다.
- 관리 접속은 SSM, API 관리 요청은 SSM의 원격 호스트 포워딩 등을 통해 internal NLB로 접근한다. CP에 종속된 관리 터널 하나만 관측 클라이언트로 쓰면 CP 장애와 터널 장애를 혼동하므로 다른 워커/별도 경로도 동시에 확인한다. 계정 역할과 SSM 범위는 전용 리소스로 제한한다.
- CP/worker 역할 SG, NLB SG, ALB SG, data SG를 분리한다. API TCP6443은 NLB와 승인된 내부 경로, etcd TCP2379/2380은 CP 내부 필요 경로, kubelet TCP10250은 CP/승인된 관측, Flannel UDP8472는 노드 SG 간에만 허용한다. scheduler/controller의 로컬 포트를 전체 네트워크에 공개하지 않는다. 외부 DB는 Pod 트래픽의 실제 SNAT 원본과 SG를 대조한다.
- NLB의 CP 대상이 자신이 등록된 NLB로 연결할 수 있으므로 TCP target group에서 `preserve_client_ip.enabled=false`를 명시해 hairpin 문제를 피한다. cross-zone/NLB SG·실제 건강 대상/각 AZ 경로를 검사한다. [AWS 동작 근거](https://docs.aws.amazon.com/elasticloadbalancing/latest/network/edit-target-group-attributes.html)
- NAT Gateway·bastion·Nginx 중계는 초기 구성에 추가하지 않는다. 사설 노드+NAT/엔드포인트 구성은 보안 요구가 확정되면 별도 비교한다. NAT 비용을 빼고 사설 노드로 설계했다고 쓰지 않는다.
- TLS 인증서·사용할 실습 도메인은 구현 전 확보/권한 확인 항목이다. 기존 운영 DNS·리스너를 바꾸지 않는다. 인증 정보가 필요한 업무 테스트는 승인된 HTTPS 경로 준비 후 실행한다. Argo CD/Grafana/Actuator는 인터넷 공개에서 제외한다.

### OS·이미지·배포

- Ubuntu24.04 ARM64, kubeadm/kubelet/kubectl1.37.4, containerd2.3.3/systemd cgroup, Flannel0.28.4를 시작 후보로 삼는다. 로컬 설치 관측과 AWS AMI/커널·노드 간 네트워크 호환성은 별도 검증한다. AMI ID·패키지 checksum/hold·CNI manifest hash를 구현 단계에 고정한다.
- BE96c3bc3, market-http 앱8fa9c6a(후속cf54e71은CI만변경)를 후보로 사용한다. 로컬 OCI digest가 registry publish 후의 digest와 동일하다고 가정하지 않고 실제 업로드/실행 식별자로 다시 연결한다. 기존 amd64 이미지 태그를 그대로 재사용하지 않는다.
- 전용 ECR 등 registry를 한 곳으로 정해 CI가 검증한 이미지를 발행하고, Helm에는 플랫폼별 불변 digest를 반영한다. ARM64 미검증 Loki/수집기/플랫폼 이미지도 사전 기동한다. 비밀정보는 Git·user-data·plan artifact에 넣지 않는다.
- 기존 Cloud CD는 main push의 변경 root를 자동 apply하며 신규 실습 root는 등록되지 않았다. 따라서 **현재 CD가 새 클러스터를 배포할 준비가 됐다고 보지 않는다.** 신규 전용 state·root, 제한된 OIDC role/승인된 CD 실행 경로와 root 매핑을 후속 구현한다. 로컬에서 운영 apply를 실행하거나 기존 전체 root에 실험 코드를 섞지 않는다.
- Helm/Argo CD/Traefik chart·controller 버전과 SHA는 구현 직전 호환성을 확인해 고정한다. 기존 차트 버전을 확인 없이 계승하지 않는다. 처음엔 일반 Deployment로 종료/준비 상태를 검증하고, 점진 배포 제어는 그다음 독립 단계에서 선택한다.

### 워커·스토리지 자원 기준

BE2개·market-http2개와 Traefik3개를 초기 후보로 둔다. 같은 앱 replica는 hostname topology spread/anti-affinity로 분산하고, PDB는 정상 drain 때에만 어떤 Pod 제거를 제한하는지 검증한다. 강제 노드 상실을 PDB가 막는다고 가정하지 않는다.

워커 t4g.large는 초기 소규모 실험 후보다. OS/kubelet 여유, 실제 DaemonSet/컨트롤러 requests, 앱 기동·종료 peak를 수집한다. **노드1개를 제외한 남은 두 워커의 실제 allocatable 안에 필수 Pod requests가 들어가고 메모리 여유30%가 있어야 장애 실험을 시작한다.** CPU 포화/credit 고갈이나 메모리 여유 부족이면 동시 실행 범위를 줄이거나 비용을 재검토해 xlarge로 변경한다. 8,000로그/초 등 과거 부하를 기본 용량으로 보장하지 않는다. T4g credit은 Standard로 명시하고 credit 잔고/CPU throttling을 함께 기록한다.

Loki/Prometheus와 노드 영속 큐의 볼륨·보존 기간을 별도로 고정한다. 최초 최소 구성은 단일 Loki 및 노드 로컬 PV를 허용하되 자동 교차 AZ 재배치·디스크 HA를 주장하지 않는다. 첫 워커 연속성 시험은 상태 저장 Pod가 없는 워커를 대상으로 고정하고, 수집기/저장소가 있는 노드의 장애·버퍼/복구는 로그 프로젝트의 후속 시나리오로 분리한다. etcd 백업은 업무 DB/로그 PV 백업을 대체하지 않는다.

## 비용 — 공개 단가·계산 가정

[pricing.json](pricing.json)은 AWS Price List `GetProducts`9회의 성공 응답에서 필요한 OnDemand·SKU·effectiveDate를 보존한 자료다. 서울 Linux Shared 기준이며 할인·Free Tier는 적용하지 않았다. 조회는 읽기 전용이고 계정 청구 내역을 조회한 것은 아니다. [estimate.py](estimate.py)로 Decimal 계산을 재현한다. EBS의 시간 환산에는 계획용730시간/월을 사용하며 실제 월별 비례 청구와 소수 차이가 날 수 있다.

| 단가 | USD |
|---|---:|
| t4g.medium / 시간 | 0.0416 |
| t4g.large / 시간 | 0.0832 |
| t4g.xlarge / 시간 | 0.1664 |
| gp3 / GB·월 | 0.0912 |
| public IPv4 / 개·시간 | 0.005 |
| NLB / 시간, NLCU / 단위·시간 | 0.0225 / 0.006 |
| ALB / 시간, LCU / 단위·시간 | 0.0225 / 0.008 |

계산 입력: CP3medium+worker3large+data1large, gp3총240GB, 노드public IP7개와 ALB의3AZ 최소public IP3개, internal NLB1개·public ALB1개. 사용량 예시는 NLCU1·ALCU1씩이며 측정값이 아니다. LB 확장 IP와 실제 capacity units 증가분은 추가된다.

| 연속 생성·보존 시간 | 계산에 포함한 비용 USD | 30% 계획 여유 포함 USD |
|---|---:|---:|
| 1시간 | 0.60 | 0.78 |
| 8시간 | 4.77 | 6.20 |
| 24시간 | 14.32 | 18.61 |
| 40시간 | 23.86 | 31.02 |
| 80시간 | 47.73 | 62.04 |
| 730시간 | 435.51 | 566.16 |

위 금액은 청구 상한이 아니다. 세금/환율, AZ 간·인터넷 전송, S3/registry/snapshot 보관·요청, DNS/domain, CloudWatch/SSM/FIS 유료 기능, 추가 EBS IOPS/throughput은 별도다. 30%가 이 항목 모두를 충당한다고 보장하지 않는다. 공식 [EC2](https://aws.amazon.com/ec2/pricing/on-demand/), [EBS](https://aws.amazon.com/ebs/pricing/), [LB](https://aws.amazon.com/elasticloadbalancing/pricing/), [IPv4](https://aws.amazon.com/vpc/pricing/) 가격과 실제 생성 시 다시 대조한다.

대안: DB 서버를 뺀 클러스터6대만24시간은12.02달러지만 업무 검증의 완성 구성이 아니다. 워커3개를xlarge로 올린24시간은20.31달러다. 40시간만 실행하면서 LB/EBS를7일 보존하면35.38달러로, 연속40시간 생성/정리23.86달러와 다르다.

**EC2만 정지해도 LB·EBS는 남는다.** 같은 LB/EBS를730시간 유지하면 capacity units0을 가정해도65.69달러, 모든 LB/IP를 제거하고240GB EBS만 보존하면21.89달러가 남는다. snapshot/보관 비용은 별도다. AWS Budgets 알림은 실시간 강제 차단 장치로 보지 않는다.

첫 승인 요청의 제안 단위는 **연속 최대24시간, 예상18.61달러(30% 여유 포함), 지출 검토 기준30달러**다. 30달러는 자동 청구 차단 보장이 아니다. 승인 전 실제 계정/네트워크·최종 plan·부가비용과 정리 작업까지 제시하고, 연장/사양 변경/장애 실험은 범위를 재확인한다. 이번 문서 작성 승인을 리소스 생성 승인으로 사용하지 않는다.

## 작업 순서와 완료 기준

아래는 순서 계획이며 미래 이슈를 일괄 생성하지 않는다. 현재 #23만 설계 작업으로 진행한다.

| 순서 | 작업 | 다음 단계로 진행할 근거 |
|---|---|---|
| 1 | 격리 IaC·bootstrap·이미지 준비, 계정/리전/AZ/CIDR·quota·TLS·registry·remote state/CD 경로 확인 | fmt/validate·mock 검증·실제 전용 plan 검토, 기존 자원 delete/replace없음, 비용/만료/정리 대상 ID 확정. 아직 apply하지 않음 |
| 2 | 승인된 CD에서 VPC/7EC2/API NLB/앱 ALB와 관리 경로 생성 | 태그/명세/실제 AMI·architecture·버전 일치, SSM·SG·LB대상·예산 검증. 계획 밖이면 중단 |
| 3 | kubeadm 첫CP init→나머지CP join→worker join→CNI·DNS | CP3+worker3 Ready, etcd3 healthy, CP taint, 각 AZ API경로·Pod교차노드DNS/HTTP 성공, join token 폐기 |
| 4 | 격리DB/합성fixture·BE/시세앱·최소GitOps/관측 배포 | HTTPS계좌API·SSE 신규marker·probe 분리·digest/runtime imageID·노드분산·실제 자원 여유 확인 |
| 5 | 정상/결함 배포·종료·계획 drain·강제 노드/CP상실을 한 종류씩 검증 | 요청 원장/기존연결 종료/재연결·DB정합성·API쓰기/스케줄링·etcd quorum/회복을 각각 관측. 매번 기준선으로 복귀 |
| 6 | CRI수집·큐/수집기 재시작·저장소일시중단·재처리 검증 | 입력ID원장대조, 누락/중복/본문·라벨·시각/적체 회복과 노드별 queue 디스크 기록. 기존 Docker socket 설정을 그대로 적용하지 않음 |
| 7 | 필요한 운영·복구 실습을 독립적으로 진행 | etcd복구는 격리 클러스터/백업경계·인증서·업그레이드는 별도 조건/복구 절차·승인 범위. 미실행은 남김 |
| 8 | 결과·비용/잔존자원 대조 후 승인된 정리 | 원시근거 보존/비밀제거, 실습 자원별 삭제·의도적 보관 목록과 잔여비용 확인, 다음날 잔존 조회 |

### 실험용 판단 기준 후보

서비스 규모/SLO 근거가 없으므로 아래는 재현 가능한 작은 실험의 합격 기준 제안이다. 실제 장애 주입 전에 기준선·노드 자원과 함께 고정한다. 운영 SLA로 기재하지 않는다.

- 정상: 외부 HTTPS 합성 계좌 읽기3RPS/10분, 유효 요청 실패0. SSE20개/5분의 예정 marker 수신을 연결별 기록. 종료 전 기존20초 요청은 일반 timeout과 분리하고 정상 완료를 확인한다.
- 계획 drain/롤링: HTTP 요청 누락/중복 체결0, 서버에 도달한 진행 중 요청 정상 완료. SSE 연결 자체의 유지 대신 종료·클라이언트재연결·신규marker 수신을 구분하고, 종료 후 새 수신까지30초 이내를 실험 목표로 둔다. Pub/Sub 장애 구간 이벤트 replay를 보장하지 않는다.
- 비계획 워커 상실: 건강 replica의 HTTP 오류율1% 이하·연속 서비스 중단10초 이하, 기존실패 요청도 전량 분모에 포함. 영향받은 SSE의 신규marker 복구60초 이내, replacement Ready360초 이내를 후보로 둔다. kubelet/노드감지·Pod eviction·PDB/스케줄링 시간을 함께 기록하고 기본 eviction이 즉시가 아님을 고려한다. 조건에 못 미치면 조정 근거/재검증 후 결과를 남긴다.
- CP1개 상실: LB를 통한 API읽기뿐 아니라 쓰기/새Pod 스케줄링을 확인, etcd quorum2/3 유지와 복구 후3/3을 확인한다. 이것만으로 AZ 장애/DB HA까지 주장하지 않는다.
- 로그: 작은 고정 입력(서비스별200개)을 원장과 대조, 유효 입력 누락0·본문변경0. 중복은 계수하고 재시도 경로와 구분한다. 장애시간·입력률·회복조회 예산을 사전 고정하며 exactly-once로 포장하지 않는다.
- 공통 중단: etcd quorum 상실, 운영/승인 밖 대상 선택, 원장/관측 누락, 노드 memory/disk pressure·OOM, CPU credit고갈/심한throttling, 데이터 무결성 실패, 복구예산 초과, 만료/비용 기준 접근 때 다음 장애를 시작하지 않는다. 단회·재시도·수정 전후를 모두 보존한다.

## 실행 승인과 정리

계정은 기존 실습의 personal-project/StockSpoon 기존 profile 중 임의 선택하지 않는다. 소유자·전용 실습 계정/role을 확인하고 계정ID는 공개 문서 대신 제한된 실행 원장으로 관리한다. 리전은서울 제안, 3AZ실제제공여부·EC2 quota·AMI·SG·CIDR 충돌·TLS/registry·remote state/CD권한은 미확정이다. 이 정보를 구현·plan 단계에서 확정한 뒤 구체적인 생성/정리 승인을 요청한다.

1. `Project=stockspoon-kubeadm-lab`, `Issue=23`(실제 구현 이슈로 갱신), `ExpiresAt`, 승인된 소유자 태그와 생성ID원장을 준비한다. TTL태그만으로 자동 삭제된다고 가정하지 않는다. CD정리 job/예약·취소/실패시 수동 복구 담당을 실제 확인한다.
2. 만료 전 신규부하·장애를 중단하고 원장·지표·설정/버전·etcd/필요DB 백업을 내보낸다. Secret/JWT·kubeconfig·plan/state 원문은 공개 증거에서 제외한다. 백업이 없어도 자동으로 데이터가 보존됐다고 쓰지 않는다.
3. Argo CD의 재생성을 차단하고 Kubernetes가 생성한 LB/PV 등 외부 자원을 먼저 확인·정리한다. 그 후 정확한 전용 state의 destroy plan에서 기존/운영 자원이 없는지 확인하고 승인된 CD로 실행한다. delete 보호·finalizer·retain PV는 명시적으로 검토한다.
4. ALB/NLB/target group·노드EC2·데이터서버·ENI/EBS/snapshot·EIP/publicIP·전용DNS·registry/log bucket·SSM/로그·IAM·네트워크를 태그와 생성ID원장으로 교차 대조한다. AWS 서비스 관리 ENI는 소유 서비스를 통해 제거한다. 태그가 없는 하위 자원도 확인한다. 계정 전체 prune은 하지 않는다.
5. state lock/버킷은 의존 리소스보다 먼저 지우지 않는다. 삭제0과 의도적 보관0/유료목록을 구분하고 종료 직후·다음날 재조회한다. 과금 집계 지연 때문에 즉시 비용0으로 단정하지 않는다.

현재 로컬 #22의 VM4개는 실행 중으로 재조회했다. 이 문서 작업 중 VM을 더 구축하거나 정지/삭제하지 않았다. 로컬4노드 검증은 미완료 상태로 보존한다. AWS실험을 주경로로 진행할 때 로컬은 보조 사전검증 용도로 두며 전체 로컬클러스터 완성을 AWS 착수의 강제 선행조건으로 두지 않는 안을 제안한다.

사용자가 목표·참조 방법을 결정했고 AI가 후속 조사·단가 계산·설계를 지원했다. 설계는 성과가 아니며 실제 구축/검증 후 StockSpoon(서비스/업무/플랫폼)과 Log Pipeline(CRI전달/처리/회복)로 결과를 나눠 기록한다.
