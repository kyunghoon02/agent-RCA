<h1 align="center">Agent RCA</h1>

<p align="center">
  <strong>오류율과 응답 시간으로 장애 범위를 좁히고, 원인을 뒷받침하는 근거를 보여줍니다.</strong>
</p>

<p align="center">
  <a href="https://github.com/kyunghoon02/agent-RCA/actions/workflows/ci.yml"><img src="https://github.com/kyunghoon02/agent-RCA/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="platform/standalone/README.md"><img src="https://img.shields.io/badge/runtime-Docker%20Compose-2463eb" alt="Docker Compose"></a>
  <a href="discovery/README.md"><img src="https://img.shields.io/badge/traces-OpenTelemetry-805400" alt="OpenTelemetry"></a>
  <a href="mcp/SCOPED_HTTP.md"><img src="https://img.shields.io/badge/MCP-read--only-126c54" alt="Read-only MCP"></a>
</p>

[English](README.md) · **한국어**　 |　 [빠른 시작](#빠른-시작) · [분석 과정](#분석-과정) · [검증 결과](#검증-결과) · [운영 가이드](platform/standalone/README.md)

Agent RCA는 Prometheus 알림을 받으면 장애가 발생한 시점의 호출 경로를 따라가며 서비스별 지표를 평소와 비교합니다. 원인을 확인한 경우 보고서에서 근거를 바로 열어 볼 수 있습니다. 원인이 불분명할 때는 먼저 살펴볼 서비스와 추가로 필요한 정보를 보여줍니다.

![누락된 ConfigMap과 복구 확인 기준을 보여주는 주문 서비스 장애 보고서](assets/viewer-rca-conclusive.png)

**배포 후 주문 요청이 왜 실패했을까요?** 로컬 Viewer 데모에서 주문 서비스(`checkoutservice`)의 8번째 배포 버전은 존재하지 않는 `checkout-settings` ConfigMap을 참조했습니다. 컨테이너가 시작되지 않아 요청을 처리할 수 있는 파드가 하나도 남지 않았습니다.

<details>
<summary>보고서에 인용된 근거와 원인 판단을 보류한 사례 보기</summary>

**Evidence** 탭에서 **Cited by Report**를 선택하면 보고서가 인용한 근거 5개만 볼 수 있습니다. 배포 설정에서 무엇이 바뀌었는지, 파드에 왜 `CreateContainerConfigError`가 발생했는지, 어떤 ConfigMap이 누락됐는지 차례로 확인할 수 있습니다.

![Deployment, 파드, ConfigMap별로 묶은 근거 5개](assets/viewer-evidence-traceability.png)

두 번째 데모에서는 `POST /cart/checkout`의 오류율이 0.2%에서 11%로 올랐습니다. 다른 서비스 호출이 실패했는지 확인하려면 장애 당시의 트레이스와 프런트엔드 로그가 더 필요합니다. 보고서는 원인 판단을 보류하고(`ABSTAIN`) 다음에 확인할 항목을 보여줍니다.

![주문 요청의 오류율과 원인 판단에 필요한 트레이스 및 로그](assets/viewer-abstain.png)

</details>

## 빠른 시작

[실행 환경](platform/standalone/README.md#cli로-연결-준비하기)을 준비한 뒤 터미널에서 `./agent-rca init`을 실행합니다. Windows에서는 `.\agent-rca.cmd init`을 사용합니다. 분석할 서비스를 선택하고 Git이나 OpenTelemetry 연결은 나중으로 미룰 수 있습니다. `./agent-rca status`로 설정을 확인한 뒤 `./agent-rca doctor`로 연결을 점검하세요.

| 하고 싶은 일 | 시작할 곳 |
| --- | --- |
| Docker나 VM에서 실행 중인 서비스 연결 | [Docker Compose로 시작하기](platform/standalone/README.md) |
| 내 서비스의 오류율·p95 응답 시간 측정 | [어댑터 설정](config/examples/README.md) · [설정 예시](config/examples/standalone-adapter.yaml) |
| 실제 요청에서 서비스 호출 관계 수집 | [OpenTelemetry 연결](platform/standalone/README.md#opentelemetry-호출-경로-수집) |
| AI 클라이언트에서 장애 기록과 복구 결과 조회 | [로컬 MCP](platform/standalone/README.md#로컬-mcp-연결) · [팀별 접근 권한](mcp/SCOPED_HTTP.md) |
| Kubernetes 실험 환경 재현 | [인프라 구성](infra/terraform/README.md) · [클러스터 배포](automation/ansible/README.md) |

기존 Prometheus와 Alertmanager가 있다면 Kubernetes 없이도 연결할 수 있습니다. 보고서 작성에 Anthropic을 선택하면 CLI를 실행할 환경에 `ANTHROPIC_API_KEY`를 설정하세요. 기본 키워드 검색에는 모델이 필요 없습니다. [의미 검색](platform/standalone/README.md#임베딩-선택)은 로컬 Ollama 또는 OpenAI로 설정할 수 있습니다. Viewer는 내부망에서만 사용하세요.

<details>
<summary>Linux·WSL에서 개발 환경 준비와 테스트 실행하기</summary>

## Quick Start

로컬 contract, 문서 링크와 core test:

```bash
make bootstrap-dev
make validate-docs
make validate-core
```

CI는 임시 PostgreSQL 17.6에서 repository 통합 테스트와 Viewer 검색·pagination도 검증한다.
로컬 통합 테스트는 별도 테스트 DB를 `POSTGRES_TEST_DSN`으로 지정할 때 실행한다.
CI는 pgvector가 설치된 별도 DB에서 `make test-incident-memory`를 실행한다.
로컬에서는 빈 테스트 DB를 `PGVECTOR_TEST_DSN`으로 지정한다. 실제 Ollama 모델까지
검사하려면 [두 모델을 준비](knowledge/README.md#로컬-하이브리드-검색)하고
`RUN_LOCAL_OLLAMA_TESTS=1`을 설정한다. CI에서는 이 검사만 생략한다.
Go MCP 서버는 `mcp/`에서 `go vet ./...`, `go test -race ./...`와
`CGO_ENABLED=0 go build .`로 검증한다.

다른 서비스의 오류율·latency Alert를 연결하려면
[Service Adapter Onboarding](config/examples/README.md)을 따른다. 어댑터 YAML 하나로 metric,
호출 경로와 Alert를 지정하며, Report는 사용자 영향과 연관된 hop을 보여주되 이를 확정 원인으로
표시하지 않는다. 대상이 Kubernetes에 없으면 [Standalone Runtime](platform/standalone/README.md)의
Docker Compose 구성으로 실행한다.

호출 관계를 수동으로 관리하기 어려우면 [OpenTelemetry 호출 경로 수집](platform/standalone/README.md#opentelemetry-호출-경로-수집)을
추가한다. API 명세는 어떤 작업을 제공하는지 알려 주고, trace는 실제로 어떤 작업을 호출했는지
보여준다. 요청이 한동안 없거나 trace가 누락돼도 그 사실만으로 API를 삭제하지 않는다.
오류율과 지연 시간을 판단할 지표, 조사 범위, Alert 설정은 여전히 필요하다.

GCP foundation 생성은 [GCP Infrastructure](infra/terraform/README.md), kubeadm/Cilium과
세 failure domain 배포·검증은
[Kubernetes Bootstrap and Deployment](automation/ansible/README.md)를 따른다. workload와
telemetry 설정은 각각 [Online Boutique target](platform/online-boutique/README.md)과
[Observability stack](platform/observability/README.md)에 기록한다.

Controlled evaluation은 development runtime과 명시적 승인에서만 실행한다. Ground Truth
격리, fault cleanup, 반복·holdout 절차와 재현 명령은
[Evaluation and Reliability Record](evaluation/REPORT.md)가 담당한다. Viewer는 public
Ingress 없이 RCA control cluster의 `ClusterIP`로만 배포하며, private access와 API 경계는
[Viewer Contract](contracts/viewer.md)에서 확인한다.

</details>

## 분석 과정

예를 들어 주문 API의 p95 응답 시간이 급증하면 다음 순서로 조사합니다.

1. **어디서 느려졌는지 찾습니다.** 주문 API가 호출한 서비스별로 응답 시간과 오류율이 언제부터 얼마나 달라졌는지 비교합니다. [요청 경로](discovery/README.md)가 수집된 경우 각 구간이 전체 지연에 얼마나 기여했는지도 확인합니다.
2. **원인 후보를 검토합니다.** [교차 조사](platform/standalone/README.md#서비스-순위와-조사-순서)를 켜면 주문과 결제 중 어디서 먼저 오류가 늘었는지 비교합니다. 최근 배포에서 [관련 함수가 바뀌었는지](platform/standalone/README.md#배포와-함수-변경-대조) 확인하고 [Incident Memory](knowledge/README.md)에서 비슷한 장애와 당시 조치를 찾습니다.
3. **결론을 검증합니다.** 모델이 인용한 관측 기록이 이번 장애에 속하는지, 원인별로 필요한 조건을 충족하는지 검사합니다. 지연만 관측됐다면 해당 서비스를 조사 후보로 남깁니다.
4. **조치 후 다시 확인합니다.** [기능별 SLO](config/examples/slo-checkout.md)로 요청에 미친 영향을 살펴보고 [복구 검사](platform/standalone/README.md#복구-조치-후-sli-확인)로 정상화 여부를 확인합니다. 요청이 끊겨 오류가 사라진 경우에는 복구 판정을 보류합니다.

<details>
<summary>판단 기준과 근거 검증 방식</summary>

## Problem

Cloud-native 장애의 원인은 metric 하나나 log 한 줄에만 있지 않다. 배포 변경,
workload, metric, log, trace, Kubernetes Event와 network flow를 같은 Incident time
window 안에서 함께 확인해야 한다. 일반적인 LLM 요약은 시간상 가까운 변경이나 운영
문서를 실제 원인 Evidence로 오인할 수도 있다.

Agent RCA는 Incident scope를 먼저 고정하고, 여러 관측 소스의 데이터를 검증된
`EvidenceItem`으로 정규화한다. 이후 [KRCA-style drilldown](contracts/krca-drilldown.md),
즉 KRCA 논문에서 차용한 API-level failure/latency propagation 분석과 Temporal
StateGraph가 조사 범위를 줄이고, bounded read-only Agent가 그 범위 안에서 Evidence를
검사한다. 이 프로젝트는 KRCA 논문의 전체 시스템이 아니라 이 drilldown 범위만 구현한다.
모든 원인 주장은 실제 `evidence_id`로 추적하며, 근거 없는 원인 확정은 허용하지 않는다.
유효한 판단 유보인 `ABSTAIN`과 검증을 통과하지 못한 Gate rejection을 구분한다.

## How It Decides

`Frozen Context`는 분석 시작 시점에 선택한 Entity, Graph 경로, Evidence와 근거 누락·수집
실패·완전성 정보를 고정한 변경 불가능한 Incident snapshot이다. 따라서 live cluster
상태가 나중에 바뀌어도 Agent가 무엇을 보고 판단했는지 추적할 수 있다.

`Evidence Gate`는 Agent가 고른 원인과 인용한 `evidence_id`가 이 snapshot 안에 있고,
원인별 필수 증명 조건을 만족하는지 다시 검사한다. 유효한 초안은 Report로 저장하고
Incident를 `REPORTED`로 전환한다. 근거 부족을 명시한 `INCONCLUSIVE` 초안에 root cause가
없으면, 수락된 Report는 `inconclusive`로 저장되고 Viewer에서 `ABSTAIN`으로 표시된다.
반대로 근거 없는 확정 결론이나 허용되지 않은 인용은 자동 보정하지 않고 거절한다.
이 경우 Gate rejection 감사 기록을 남기고 Incident를 `FAILED`로 처리한다.

Report는 "왜"와 "어디"를 따로 기록한다. `root_cause`는 위 Gate를 통과한 등록 원인만
담는다. `fault_localization`은 Frozen Context의 KRCA feature Evidence로 API 전파 순위를
모델 없이 다시 계산한 결과로, 증상이 시작됐을 가능성이 큰 서비스를 점수·경로·근거
Evidence와 함께 최대 3개 제시한다. 서비스 어댑터로 연결한 Incident에서는 이 순위 대신
장애 전 기준값과 비교한 SLI 연관 순위를 담고 `method`로 구분한다. 한 Report에 순위는
하나만 있다. 순위에 오른 서비스는 조사할 위치이며 원인 증명이
아니다. 그래서 원인을 증명하지 못해 `ABSTAIN`한 Report에도 위반된 지표(`symptom`),
진원지 후보, 그리고 Agent가 검사한 Evidence로 뒷받침한 순위 가설과 부족한 근거가 남는다.
feature Evidence가 없거나 알림이 발생한 API를 하나로 특정할 수 없으면 순위를 만들지 않고
`null`로 기록한다. 이 두 필드는 RCA Report v1.3에만 있으며 v1.1·v1.2 Report는 그대로
읽는다.

Agent 초안 v1.3은 분석 문장(원인·가설 요약, 부족한 근거, 조치 제안, 복구 확인 조건,
한계)을 영어와 한글로 함께 쓴다. 한글은 `*_ko` 필드에 담기는 영어 문장의 번역이며,
Evidence Gate가 판정하는 것은 영어 필드와 ID·상태뿐이다. 항목 수가 영어와 맞지 않는
한글 목록은 분석을 실패시키지 않고 Report에서 뺀다. 번역이 원문과 같은 뜻인지는 계약이
확인하지 못한다. 두 언어를 쓰는 만큼 Agent 출력 한도 기본값은 8,000 token, 시간 한도는 120초다.
Viewer API는 영어 Markdown과 함께 한글 Markdown(`markdown_ko`)을 반환하고, Viewer Report
탭은 한글 문장이 있는 Report에서 한국어/English를 고를 수 있다. 한글 문장이 없는
항목과 v1.2 이하 Report는 원문 그대로 보여 준다.

Agent 모델은 Claude Fable 5.2(`claude-fable-5-2`)이며 worker가 Claude Messages API를 직접
호출한다. tool은 `inspect_evidence`, `inspect_reference` 둘뿐이고 tool 호출 루프와 turn·
token·시간 한도는 worker 안에서 실행한다. 최종 답은 초안 schema로 제한하고, API가 표현하지
못하는 길이·개수 제한은 Evidence Gate의 초안 계약이 검사한다. 모델 호출부는
`AgentModelRunner` 인터페이스 뒤에 있어 Gate·계약·Report를 바꾸지 않고 교체할 수 있다.
실행에는 `ANTHROPIC_API_KEY`가 필요하고, effort 기본값은 `low`이며 `AGENT_RCA_EFFORT`로
바꾼다. 이 모델은 항상 thinking을 수행하고 그 token도 출력 한도에 포함된다. 모델이 요청을
거절하면 다른 모델로 넘기지 않고 해당 분석을 실패로 기록한다. `OPENAI_API_KEY`는 운영 지식
vector 동기화 도구에만 쓰인다.

실제 모델 실행은 `make smoke-agent-rca`로 한 번 확인했다(2026-12-15, effort `low`). Evidence
2개를 가진 fixture Incident 하나에서 모델 호출 2회·tool 호출 2회, 입력 17,038 token·출력
1,928 token, 21.9초가 걸렸고 한글 문장을 포함한 v1.3 Report가 Evidence Gate를 통과했다.
측정 당시 한도(출력 4,000 token, 60초) 안이지만 1회·1건의 측정이며, Evidence가 많은 Incident나 더
높은 effort에서의 여유는 확인하지 않았다. 아래의 과거 runtime 평가 수치는 이전 모델
(`gpt-5.6-luna`)로 얻은 것이고 Claude로 재평가하지 않았다.

</details>

<details>
<summary>네트워크 장애 사례와 재현 절차</summary>

### Network Fault Evidence: Hubble UI

#### 1. 전체 서비스 지도에서 실제 정책 차단 확인하기

![Hubble full service map showing the native red dashed drop marker at productcatalogservice port 3550 and Policy denied Flow Details](assets/hubble-policy-denied-full-map.png)

**오른쪽 `productcatalogservice`의 `3550/TCP` 앞 빨간 점선**이 Hubble 자체의 drop 표시다.
같은 화면의 `Flow Details`에서 **05:25:50.893Z · dropped · Policy denied · egress**를
대조한다. Pod·verdict 필터를 적용하지 않아 다른 서비스, Redis와 telemetry
연결도 함께 보인다. 모든 선을 애플리케이션 간 API 의존성으로 해석하지 않는다.

위 OOM 사례와 별도로, 2026-09-08 **05:25:32–05:26:14 UTC**에 `CiliumNetworkPolicy`로
`frontend → productcatalogservice:3550/TCP` 한 경로만 차단했다. 위 화면은 그 시간창의
실제 drop Flow를 선택한 것으로 **캡처는 복구 후** 진행했다. 전체 지도는 UI 세션의 누적
관측이며, 그 시각의 Frozen Context 자체나 현재 장애가 지속된다는 증거는 아니다.

#### 2. 같은 재현의 요청 실패와 복구 대조하기

| 단계 | 상품 조회 `/product/0PUK6V6EV0` 실측 | 함께 확인한 상태 |
|---|---|---|
| 차단 전 | 3/3 HTTP 200, 40–44 ms | 정상 baseline과 metric 수신 확인 |
| 차단 중 | 3/3 client timeout, 약 5.03초 | 같은 시간창에 정책 차단 관측 18건, `/_healthz`는 HTTP 200 |
| 정책 제거 후 | 3/3 HTTP 200, 39–47 ms | 정책·lock 제거, Pod 재시작·Deployment 변경 없음 |

즉, **프로세스 health check는 통과해도 특정 의존 서비스로 가는 통신이 차단되어 상품
요청은 실패할 수 있다.** timeout은 클라이언트에서 측정한 결과이며 HTTP 5xx가 아니다.
18건은 수집된 210개 Flow 중 정책 차단 관측 수이지, 실패 요청 수가 아니다.

#### 3. 관측을 RCA가 사용할 Evidence로 연결하기

05:25 UTC 재현에서는 화면 확인에 그치지 않고, 같은 근거가 저장·고정·조회되는지 검증했다.

| 경계 | 확인한 결과 |
|---|---|
| Hubble Provider → Evidence | 210개 Flow 중 정책 차단 관측 18건을 `POLICY_DENIAL_OBSERVED`로 정규화 |
| Evidence → StateGraph | 해당 Service의 Event에 같은 `evidence_id`와 facts가 투영됨 |
| StateGraph → Frozen Context | 해당 Evidence가 포함되고 복구 후 재검사에도 Context hash가 동일함 |
| Frozen Context → Agent 조회 도구 | 조사 후보에 포함되고 실제 `inspect_candidate` 호출이 `SUCCEEDED`, facts 일치 |

Agent가 참조하는 것은 이 이미지가 아니라 수집·정규화된 Evidence다. 이는 **평가용 Alert
기반 Evidence 경로 검증**이며 LLM 호출이나 네트워크 원인 확정은 포함하지 않는다.
수집 품질의 `PARTIAL`과 retention `UNKNOWN`도 그대로 유지했다.
[검증 범위와 안전장치](platform/observability/README.md#controlled-network-evidence-verification)를 참고한다.

### Five-minute Demo

아래는 위 캡처와 평가 기록으로 설명하는 순서다. Viewer를 직접 시연하려면 실행 환경을
재배포하고 보존한 데이터를 복원해야 한다. 당시 대표 사례는 2026-09-05 생성된
`OnlineBoutiqueRecentOOMRestart`의 `REPORTED` Incident다. 공개 캡처의 별칭 ID는
검색용 실제 ID가 아니며, 시연 시간은 실제 장애 감지·분석 소요 시간이 아니다.

| Time | Viewer에서 확인할 내용 | 설명할 핵심 |
|---|---|---|
| 0–1분 | OOM Incident의 `Overview`와 `Timeline` | Alert 수신 후 collection, localization, analysis가 별도 work 단계로 진행됨 |
| 1–2분 | `RCA Report`의 인용을 눌러 `Evidence` 확인 | Kubernetes·Prometheus·Loki 세 근거의 Pod UID·관측 시각·provenance를 대조함 |
| 2–3분 | `Frozen Context`와 Report의 가설·analysis budget | 분석에 사용한 scope와 Evidence를 고정하고, Agent의 결론을 독립 Evidence Gate가 검증함 |
| 3–4분 | `AgentRCAControlledNoFault`의 `RCA Report` | 정상 traffic의 대조군에서는 원인을 만들어내지 않고 `ABSTAIN`함 |
| 4–5분 | [평가 기록](evaluation/REPORT.md) | native 감지 1회와 평가용 Alert 기반 matrix를 구분하고, 개선과 실패를 함께 설명함 |

코드는 [Alert 정규화](src/incident_platform/incidents.py) →
[수집 조율](src/incident_platform/collectors.py)·[EvidenceBuilder](src/incident_platform/evidence.py) →
[Context 고정](src/incident_platform/localization.py) →
[AgentRCAService와 EvidenceGate](src/incident_platform/agent_rca.py) 순으로 따라간다.

대표 OOM 사례는 resource limit 변경과 Chaos Mesh `StressChaos`로 실제 장애를 유발하고,
PrometheusRule → Alertmanager → Receiver로 Incident를 생성했다. 평가용 Alert를 직접
제출하지 않았다. 반면 과거 반복 matrix의
[OOM 평가 실행기](automation/ansible/roles/checkout_oom_fault_harness/tasks/main.yml)는 장애를
확인한 뒤 평가용 Alert를 제출하므로, 그 matrix 점수는 자동 감지 성능을 포함하지 않는다.
[no-fault 대조군](evaluation/scenarios/frontend-no-fault-normal.yaml)은 Chaos를 주입하지 않고
정상 traffic과 평가용 Alert만 사용한다. `REPORTED`는 보고서 저장이지 서비스 복구 완료가
아니며, 실험 resource 복구는 평가 실행기가 담당한다. Agent는 write 작업을 하지 않는다.

</details>

<details>
<summary>시스템 구성도와 데이터 수집 범위</summary>

## Architecture

> 논리 아키텍처는 cloud-neutral이며, 검증에는 GCP Compute Engine의
> 독립된 single-node kubeadm Kubernetes 세 개를 사용했다.

```mermaid
flowchart LR
    subgraph T[Fault target domain]
        APP[Online Boutique and Chaos Mesh]
        K[Kubernetes API and Events]
        H[Cilium and Hubble Relay]
        FW[Prometheus, Alloy and OTel forwarders]
        APP --> FW
    end

    subgraph O[Observability domain]
        P[Prometheus]
        L[Loki]
        TP[Tempo]
        AM[Alertmanager]
    end

    subgraph C[RCA control domain]
        RX[Authenticated Receiver]
        Q[(PostgreSQL Incident and Work Queue)]
        CW[Collection Worker]
        EB[EvidenceBuilder]
        PJ[Domain Projectors]
        SG[(Temporal StateGraph)]
        AO[Agent RCA and Evidence Gate]
        R[Accepted RCA Report including ABSTAIN]
        F[FAILED and rejection audit]
    end

    FW -->|remote write| P
    FW -->|logs| L
    FW -->|OTLP traces| TP
    P -->|alert rules| AM
    AM -->|private authenticated webhook| RX
    RX --> Q --> CW --> EB --> PJ --> SG --> AO
    AO -->|accepted| R
    AO -->|rejected| F
    P --> CW
    L --> CW
    K --> CW
    H -->|private bounded flow query| CW
```

Online Boutique의 애플리케이션 계측(OpenTelemetry)이 HTTP·gRPC 요청의 처리 기록(span)을
생성한다. Collector는 이를 요청 수·실패 수·응답 시간 metric으로 변환하고, Prometheus가
수집해 오류율을 계산하고 Alert 조건을 평가한다. 현재 오류율은 오류 상태로 기록된 span을
기준으로 하므로, 계측에서 실패로 표시하지 않은 업무 오류까지 자동으로 감지하지는 않는다.
Alert는 이상 증상을 알리는 시작 신호이며, 실제 원인은 RCA가 수집된 Evidence를 통해 조사한다.

Alert 수신과 LLM 실행은 분리돼 있다. `rca_enabled=true`는 Alertmanager가 RCA 대상
Incident만 webhook으로 전달하게 하고, `agent_rca_enabled=true`는 연속 Agent Worker가
해당 Incident의 analysis work를 자동 claim할 수 있게 한다. Receiver는 Provider를 직접
호출하지 않고 PostgreSQL에 durable work를 먼저 저장하므로, Alertmanager 응답과 Evidence
수집 실패가 서로 영향을 주지 않는다.

서비스 오류율 Alert는 기존 `5% 초과 + 2분 유지` 조건을 사용한다. 같은 6개 경로에
지연 Alert `OnlineBoutique<Route>HighLatency`가 있다. 2분 p95가 100ms를 넘고, 10분 전
시점의 15분 baseline p95의 2배를 넘고, traffic이 있는 상태가 2분 유지되면 `warning`으로
발생한다. baseline을 10분 전 값으로 읽는 이유는 지금 판정 중인 느린 요청이 비교 기준을
끌어올리지 못하게 하기 위해서이며, baseline이 없으면 발생하지 않는다. 100ms와 2배는
promtool 시나리오로만 검증한 초기값이고 실제 runtime traffic으로 보정하지 않았다. 별도
`OnlineBoutiqueRecentOOMRestart`는 최근 5분 OOM 종료 시각과 restart count를 확인하고
Pod → ReplicaSet → Deployment 소유 관계로 Service를 결정한다. 이는 조사 시작 신호이며
OOM root cause 확정은 여전히 수집된 Evidence와 Gate가 담당한다.

Alert 이름을 원인에 대응시키는 분기는 없으며, 원본 Alert 이름은 현재 모델 입력에도 직접
포함하지 않는다. Service·namespace와 선택적 `krca_profile` label은 수집·조사 범위를
결정한다. `sli` label(`latency`, `error-rate`)은 위반된 지표만 알려 주는 값으로 Report의
`symptom`과 모델 입력에 전달되며, 원인 선택에는 쓰이지 않는다. 과거 runtime 평가는 Kubernetes 원인 세 종류로 제한했다. 현재 코드는
`network.policy-denied-dependency`를 추가했으며, 이 경로는 로컬 fixture 검증만 완료했다.
미지의 원인을 자유롭게 확정하는 시스템은 아니다.

## Core Components

| Component | Input | Responsibility | Output |
|---|---|---|---|
| Alert Receiver | Alertmanager webhook | 인증, payload 검증, 정규화, 중복 제거 | `RECEIVED` Incident와 collection work |
| Incident Workers | PostgreSQL work row | lease/fencing 기반 claim과 lifecycle 진행. enqueue 시 `NOTIFY`로 즉시 깨어나고, lease 만료 복구는 30초 fallback polling이 담당 | collection/localization result |
| Providers | Incident scope와 time window | bounded read-only telemetry 조회 | `EvidenceDraft` batch |
| EvidenceBuilder | Provider draft | scope, provenance, redaction, hash, schema 검증 | immutable `EvidenceItem` |
| Projectors | validated Evidence | domain Evidence를 temporal Entity와 relation으로 변환 | versioned Graph records |
| StateGraph and Resolver | Graph records와 Incident source | exact Entity resolution과 bounded localization | `Frozen Context` |
| Agent RCA Orchestrator | Frozen Context | Evidence 후보 선택과 bounded read-only tool investigation | structured RCA draft |
| Evidence Gate | Agent draft와 inspected Evidence | citation, scope와 원인별 등록 Evidence 조건 재검증 | 초안 수락 또는 fail-closed rejection |
| Viewer | 저장된 Incident artifacts | Incident, Evidence, Context, work와 Report 조회 | read-only UI/API |

Provider가 Graph record를 직접 만들지는 않는다. 모든 Provider output은
`EvidenceBuilder`를 통과한 후에만 저장되고, domain Projector만 검증된 Evidence를
StateGraph record로 변환한다. Persistent graph는 Incident와 같은 PostgreSQL에 저장하며,
상위 service와 Agent는 SQL을 직접 실행하지 않는다.

## Evidence Sources

| Source | 검증 당시 Incident 경로 | 역할 |
|---|---|---|
| Prometheus | 연결됨 | service 오류율·latency, Pod memory ratio와 restart delta, KRCA API dependency feature |
| Kubernetes API | 연결됨 | Service, Deployment, ReplicaSet, Pod와 EndpointSlice 상태 |
| Kubernetes Event | 연결됨 | OOM, scheduling, mount, image pull 등 resource Event |
| Loki/Alloy | 부분 연결 | Pod UID에 귀속된 kernel memcg OOM Evidence |
| Deployment history | 연결됨 | retained ReplicaSet 기반 image/resource 변경과 변경 부재 |
| Tempo | telemetry 검증 연결 | trace 저장과 service graph 생성, Incident trace Provider는 미연결 |
| Cilium/Hubble | 정책 차단 Evidence 경로 runtime 검증; 신규 dependency 진단은 로컬 검증 | 기존 서비스 집계와 별도로 opt-in path Provider가 caller/destination/등록 port/TCP를 대조하고 Prometheus CLIENT RPC error와 연결함. retention UNKNOWN으로 신규 Report는 PARTIAL만 허용 |
| Application log | 서비스 어댑터에서 선택 | 선언한 pattern의 횟수를 장애 전과 비교. log 원문은 수집하지 않음 |

새 Provider도 동일한 `EvidenceDraft → EvidenceBuilder → EvidenceItem` 경계를 사용한다.
새 오류 유형을 지원하려면 Provider뿐 아니라 schema, Projector, localization policy와
평가 scenario를 함께 추가해야 한다.

Hubble의 `정책 차단 관측`은 곧바로 application root cause 확정을 뜻하지 않는다.
`drop 미관측`도 전체 네트워크 정상의 증거는 아니다. 수집 품질과 v1/v2 호환 경계는
[Provider contract](contracts/providers.md)에 정의한다. GCP의 단일 통신 경로 차단에서
정책 차단 관측 18건이 Evidence → StateGraph(당시 Neo4j) → Frozen Context → Agent 조회 도구까지
동일하게 전달됨을 확인했다. 이는 평가용 Alert를 사용한 연결성 검증이며 LLM 호출이나
네트워크 원인 정답률 평가는 아니다. [검증 범위와 안전장치](platform/observability/README.md#controlled-network-evidence-verification)를 참고한다.
재배포 시 운영 지표는 중앙 Grafana의 `Agent RCA · Cilium & Hubble`에서 조회한다.
[접속·재배포 안내](platform/observability/README.md#cilium-and-hubble-dashboard)를 참고한다.
서비스 통신 지도와 개별 flow는 fault target의 별도 [비공개 Hubble UI](platform/observability/README.md#hubble-ui)에서 확인한다.

## Evidence and Safety Boundaries

| Layer | Role | Can prove root cause? |
|---|---|---|
| Runtime Evidence | metric, log, resource state, Event, flow와 change history | 가능, `evidence_id` 필수 |
| Graph Context | Evidence에서 파생된 Entity, relation과 time interval | 조사 범위 결정 |
| Operational Knowledge | versioned architecture, catalog, runbook과 SLO | 불가능, 조사 reference 전용 |
| Incident Memory | 검증된 과거 Incident와 일반화된 진단 경험 | 후속 단계, 현재 Evidence로 재검증 필요 |
| Ground Truth | fault fixture 정답과 평가 label | runtime 접근 금지 |

모든 Provider와 Agent tool은 다음 조건을 따른다.

- namespace, resource와 Incident time window를 벗어난 query를 거부한다.
- write/admin tool, 자동 복구와 LLM 생성 shell 또는 `kubectl` 실행을 허용하지 않는다.
- 원본 telemetry는 source retention에 두고 Evidence에는 필요한 요약과 provenance만 저장한다.
- no data, timeout, 권한 거부와 Provider failure를 구분한다. source retention을 입증할 수
  없는 no-data 결과는 완전한 성공으로 취급하지 않는다.
- 일부 Provider가 실패해도 성공한 Evidence를 보존하고 불완전성을 Report에 표시한다.
- root cause는 등록된 원인별 증명 조건을 만족하는 runtime Evidence 인용 없이는 확정할 수 없다.

## Reference Runtime

검증용 GCP 실행 환경은 **2026-09-08 비용 관리를 위해 철거**했다. 아래는 검증 당시의
구성이며, 화면·평가 기록과 재배포 코드는 보존한다. 상시 제공되는 데모 서비스는 아니다.

| Layer | Implementation |
|---|---|
| Cloud | Google Cloud Compute Engine |
| Kubernetes | upstream Kubernetes, failure domain별 kubeadm single-node bootstrap |
| Container and network | containerd, Cilium CNI와 Hubble |
| Observability | Prometheus, Alertmanager, Grafana, Loki/Alloy, Tempo와 OTel Collector |
| Persistence | PostgreSQL 17.6과 local-path PVC |
| Reference workload | [Google Online Boutique](platform/online-boutique/README.md) `v0.10.6` |
| Provisioning | Terraform이 GCP foundation, Ansible이 host/cluster와 pinned workload 배포 담당 |

검증 환경은 독립된 single-node Kubernetes 세 개로 나누었다.

| Failure domain | Responsibility |
|---|---|
| RCA control | Receiver, PostgreSQL queue, Evidence/Agent workers, StateGraph, Viewer |
| Fault target | Online Boutique, Chaos Mesh, Kubernetes/Cilium Evidence source, telemetry forwarders |
| Observability | authoritative Prometheus, Alertmanager, Grafana, Loki와 Tempo |

도메인 간 endpoint는 public ingress가 아니라 GCP VPC의 tag 기반 firewall과 고정 private
NodePort만 사용한다. RCA worker의 Kubernetes credential은 fault target에서 발급한 read-only
ServiceAccount이며 Secret 읽기는 거부된다.

Chaos evaluation은 기존 v1.36 runtime을 제자리에서 내리지 않는다. Terraform의 기본값이
꺼진 병렬 VM을 명시적으로 생성해 Kubernetes v1.35.8을 부트스트랩했고, Chaos Mesh 2.8.4는
`online-boutique`만 대상으로 하는 namespace-scoped mode로 설치했다. checkoutservice
OOM과 missing ConfigMap, paymentservice ImagePullBackOff를 통제 실행으로 end-to-end
재현했다. 각 평가 종료 시 실행기의 resource 복구와 활성 fault 0개를 확인했으며, 상세 결과는
[평가 기록](evaluation/REPORT.md)에 남겼다. fault 실행은 별도 scenario 검토와
`CONFIRM_CONTROLLED_FAULT=yes` 승인을 요구한다.

이 runtime은 application/Kubernetes/Cilium fault 실험용이다. 각 failure domain이 여전히
single-node이므로 production HA, zone 장애와 managed control-plane 장애를 증명하지 않는다.
PostgreSQL과 telemetry PVC는 각 VM disk에 묶여 있으며 `Retain`은 backup이 아니다.

</details>

## 검증 결과

Kubernetes에서 장애 세 종류와 정상 대조군을 포함한 20건을 반복 평가했습니다. 수정 후 20건 모두 기대한 결과와 일치했고, 같은 조건의 규칙 기반 분석도 20건을 맞혔습니다. 별도 변형 사례에서는 첫 평가에서 12건 중 12건, 재평가에서 12건 중 11건이 일치했습니다. 한 건은 보고서 형식 검사에서 실패했습니다.

이 수치는 당시 실험 환경과 모델에서 얻은 결과입니다. 현재 모델이나 실제 운영 환경의 정확도로 일반화할 수 없습니다. [평가 기록 보기](evaluation/REPORT.md)

<details>
<summary>실험 조건과 측정 기록</summary>

## Evaluation

평가는 실제 Kubernetes runtime에서 재현한 `Change × Workload` Incident를 사용한다.
Ground Truth는 Agent runtime과 격리하고, 완료된 Prediction에만 결합해 accuracy,
Evidence precision/recall, `ABSTAIN` correctness, latency와 LLM/tool cost를 계산한다.

| Evaluation boundary | Result | Interpretation |
|---|---|---|
| 수정 전 / 수정 후 frozen matrix, 각 20회 | 기대 결과 9/20 → 20/20; fault Top-1 4/15 → 15/15; no-fault `ABSTAIN` 각각 5/5 | 같은 등록 scenario의 regression 비교 |
| Holdout v1 / temporal replication, 각 12회 | 기대 결과 12/12 → 11/12; 재실행 1건은 schema 위반으로 fail-closed | 같은 원인 taxonomy의 미사용 surface variant |
| Strict structured output, 8회 | `REPORT_ACCEPTED` 8/8; contract rejection 0 | 알려진 scenario 재사용, 작은 표본의 출력 계약 검증 |
| Native Prometheus OOM 감지, 1회 | 평가용 Alert 제출 없이 Report 수락; Incident 수신 → Report 27초 | 자동 감지부터 보고까지 단일 연결성 검증 |

평가용 Alert 기반 matrix의 unsupported citation은 모두 0건이다. 그러나 이 결과는 등록된
단일 원인 fault 세 종류와 no-fault 한 종류에 한정되며 production 정확도가 아니다.
수정 전 평가에서 deterministic baseline도 같은 등록 scenario의 기대 결과를 20/20
만족했다. 따라서 현재 점수만으로 LLM Agent가 규칙 기반 진단보다 정확하거나 효율적이라고
주장하지 않는다. Agent의 추가 이점을 입증하는 비교 평가는 아직 남아 있다.

native 검증의 첫 OOM 실행에서는 기존 오류율 규칙의 `for: 2m`을 유지하지 못해 Incident가
생성되지 않았다. 이 실패는 보존했다. 이후 별도 OOM/restart 규칙을 검증·배포하고
2026-09-05 후속 1회에서 Report와 resource 복구, 자연 resolved webhook을 확인했다.
27초는 **Incident 수신 이후** 시간이며 장애 발생부터의 감지 지연이나 운영 SLO가 아니다.
이 실행은 OOM 신호를 감지하는 전용 Alert의 처리 경로를 검증한 것이며, 원인에 대한
사전 단서가 없는 장애 식별 평가가 아니다.

수치, 실패 분석, 수정 경계, cleanup과 재현 명령은
[Evaluation and Reliability Record](evaluation/REPORT.md)에 둔다. 실패를 성공으로
재분류하거나 재실행해 덮지 않는다. 평가 조건은
[Regression Preregistration](evaluation/preregistration.yaml)과
[Holdout v1 Preregistration](evaluation/holdout-v1-preregistration.yaml)이 담당한다.

</details>

<details>
<summary>운영 환경에 적용하기 전 확인할 제약 사항</summary>

## Known Limitations

- 세 failure domain은 분리됐지만 각 도메인은 single-node이며 observability domain 자체는 HA가 아니다.
- PostgreSQL과 local PV의 정기 backup/restore 운영 및 HA는 구현하지 않았다.
- fault-target 원격 조회 credential은 제한된 RBAC의 장기 ServiceAccount token이며,
  production workload identity와 자동 rotation은 아직 구현되지 않았다.
- application log는 서비스 어댑터가 선언한 pattern의 횟수만 비교한다. trace를 수집하는 Provider는 없다.
- Hubble Relay의 bounded buffer가 Incident 전체 window를 보존했는지는 현재 입증할 수 없다.
  따라서 matching flow가 없으면 `PARTIAL`과 retention `UNKNOWN`으로 남긴다.
- fault-target Hubble Relay는 public endpoint가 아닌 VPC 내부 제한 NodePort지만, Relay
  구간의 mTLS는 아직 구성하지 않았다.
- Prometheus alert rule은 있지만 실제 운영 notification channel은 아직 연결하지 않았다.
- public Viewer ingress, session authentication과 role authorization이 없다.
- 현재 taxonomy는 Kubernetes 세 원인군과 `network.policy-denied-dependency`를 포함한다.
  신규 네트워크 경로는 로컬 fixture로만 검증했고 runtime에서 활성화하지 않았다.
  특정 정책 객체나 개별 HTTP 요청에 대한 인과관계는 입증하지 않는다.
- 평가는 한 reference environment의 작은 표본이다. 알려지지 않은 장애, multi-factor 원인,
  다른 cluster topology와 production 정확도는 검증하지 않았다.
- 과거 schema 위반 1건은 당시 validation 좌표가 없어 실패 field를 사후 구분할 수 없다.
  현재 새 실패는 원본 draft나 값을 저장하지 않고 JSON/schema Pointer와 keyword만 audit와
  Viewer에 남긴다. 후속 8회 통과도 장기 production reliability를 입증하지 않는다.
- 자동 remediation은 의도적으로 지원하지 않는다.

### Network dependency diagnosis extension

신규 코드는 trusted dependency config의 `frontend → productcatalogservice:3550/TCP`
경로에서 Hubble `DROPPED` + `POLICY_DENIED/POLICY_DENY` 관측과 동일 caller RPC의
Prometheus CLIENT error increase를 대조한다. 같은 Incident·cluster·namespace·directed
path·operation과 실제 denial 시각이 RPC의 2분 집계 구간 안에서 일치해야 한다.
관련 Evidence는 StateGraph → Frozen Context → Agent inspection → Evidence Gate → Report로
연결된다. aggregate 관측의 한계와 retention UNKNOWN 때문에 `PARTIAL`로만 보고한다.
이 변경을 과거 20/20·12/12·11/12·8/8 또는 native OOM 결과에 합산하지 않는다.

```bash
make test-network-policy-rca
```

worker의 `INCIDENT_WORKER_NETWORK_PATHS_CONFIG`를 설정해야 신규 Provider가 활성화된다.
기본값은 비활성이고, 새 image에는 `/app/config/network-dependency-paths.json`이 포함된다.
실제 CLIENT span name·status label·수집 주기를 확인한 후 새 runtime을 검증해야 한다.
기존 네트워크 Evidence harness는 계속 LLM을 호출하지 않으며 native 감지 성능도 포함하지 않는다.
[설계와 runtime 검증 조건](contracts/network-policy-rca.md)을 참고한다.

</details>

<details>
<summary>저장소 구조와 관련 문서</summary>

## Repository Structure

```text
automation/          kubeadm과 platform 배포 Ansible
config/              project scope, readiness와 RCA routing policy
contracts/           Incident, Evidence, Graph, RCA와 Provider contract
db/                  PostgreSQL와 opt-in pgvector migration
evaluation/          preregistration, scenario와 Ground Truth isolation policy
frontend/viewer/     read-only Incident/RCA Viewer
infra/terraform/     GCP VPC, IAM과 Compute Engine provisioning
knowledge/           versioned operational reference와 retrieval index
mcp/                 Go 기반 읽기 전용 MCP 서버 (로컬 stdio 또는 팀용 HTTP)
platform/            Kubernetes manifest와 Kustomize base, standalone Compose
src/                 Incident, Evidence, StateGraph와 Agent RCA core
tests/               deterministic fixture와 contract test
tools/               validation, smoke와 evaluation tool
```

## Documentation

`README.md`는 현재 아키텍처와 구현 상태를 설명하고, `evaluation/REPORT.md`는 측정 결과와
claim boundary를 기록한다. `contracts/`와 `config/`는 machine-validated 규칙의 source of
truth이고, 하위 README는 해당 컴포넌트의 설치·실행 명령만 담당한다. 진행 기록과 roadmap은
별도 Markdown으로 복제하지 않으며, 변경 시 코드와 영향받는 contract를 같은 변경 단위에서
갱신한다. `make validate-docs`는 Git이 추적하는 Markdown의 로컬 경로와 외부 링크를 검사한다.

- [Provider Contract](contracts/providers.md)
- [Evidence Contract](contracts/schemas/evidence-item.schema.json)
- [KRCA-style API Drilldown](contracts/krca-drilldown.md)
- [Service Adapter Onboarding](config/examples/README.md)
- [Standalone Runtime](platform/standalone/README.md)
- [로컬 MCP 연결](platform/standalone/README.md#로컬-mcp-연결)
- [MCP로 과거 장애와 호출 경로, 복구 결과 조회](platform/standalone/README.md#mcp로-장애-조사하기)
- [Temporal StateGraph Model](contracts/graph/stategraph-model.yaml)
- [Viewer Contract](contracts/viewer.md)
- [Agent RCA Runtime Scope](config/project-scope.yaml)
- [Evaluation and Reliability Record](evaluation/REPORT.md)
- [Evaluation Preregistration](evaluation/preregistration.yaml)
- [Holdout v1 Preregistration](evaluation/holdout-v1-preregistration.yaml)
- [GCP Infrastructure](infra/terraform/README.md)
- [Kubernetes Bootstrap and Deployment](automation/ansible/README.md)

</details>
