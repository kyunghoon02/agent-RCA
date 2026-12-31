# Standalone Runtime

Kubernetes 없이 Docker Compose로 Agent-RCA를 한 PC에서 실행한다. 대상 서비스도 Kubernetes에
있을 필요가 없다. PC나 VM의 프로세스처럼 Prometheus에 지표를 보내는 서비스면 된다.

```text
대상 서비스 → Prometheus → Alertmanager → incident-webhook
                  ↑                            ↓
                  └── incident-worker → agent-worker → viewer
```

Prometheus와 Alertmanager는 이 구성에 들어 있지 않다. 대상 서비스 쪽에 이미 있는 것을 쓴다.

## CLI로 연결 준비하기

저장소 루트에서 Python 3.12 가상 환경을 활성화하고 `python -m pip install -r requirements.txt`로
의존성을 설치한다. 로컬 실행에는 Docker Compose v2가 필요하다. 아래는 Linux 예시다.
Windows PowerShell에서는 `./agent-rca` 대신 `.\agent-rca.cmd`를 쓴다.

처음이라면 터미널에서 `./agent-rca init`을 실행한다. Prometheus 주소와 네임스페이스를
확인하면 `app_operation_duration_seconds_count`의 `service`와 `operation` 라벨로
후보를 찾는다. 목록에 원하는 항목이 없으면 직접 입력한다. 인증이 필요한 서버나
다른 지표 이름을 쓰는 서비스에서는 후보가 비어 있을 수 있다.

Docker, Git, kubectl 표시는 로컬에 명령이 있다는 뜻이다. OTel 표시는 수집기 명령 또는
OTLP 환경 변수를 찾았다는 뜻이다. 실행 중인 서비스나 트레이스 수신 여부는 따로 확인한다.
초기 설정만으로 대상 앱을 재시작하거나 Alertmanager의 설정을 바꾸지 않는다.

보고서 작성과 과거 장애 검색은 별개다. 모델을 선택하지 않아도 규칙 기반 보고서를 만들 수 있다.
[과거 장애 검색](../../knowledge/README.md)을 켜면 기본적으로 키워드로 찾는다.
의미까지 비교하려면 하이브리드 검색을 따로 설정한다. 임베딩은 문장 간 유사도를 비교할 수 있게
텍스트를 숫자 배열로 변환하는 과정이다. 예를 들어 "결제가 느리다"라는 검색어로
"주문 처리 지연" 기록을 찾을 때 두 문장의 벡터가 얼마나 가까운지 비교한다.

### 임베딩 선택

CLI의 기본값은 `keyword`다. API 키가 있어도 임베딩을 켜지 않는다. 보고서 작성에
Anthropic을 쓰면서 검색에는 OpenAI를 쓰거나, 보고서 모델을 끈 채 검색만 사용할 수 있다.

| 워커 검색 방식 | 초기화 옵션 | 준비할 것 |
| --- | --- | --- |
| 키워드 | `--embedding keyword` | 별도 모델 없음 |
| OpenAI | `--embedding openai` | 실행 환경의 `OPENAI_API_KEY`와 API 사용 권한 |
| 로컬 Ollama | `--embedding ollama` | 호스트에서 `ollama pull qwen3-embedding:0.6b` 실행 |

OpenAI를 선택하면 `text-embedding-3-small`을 사용한다. 색인할 때는 지식 문서와 승인된
장애 기록이, 검색할 때는 검색어가 외부로 전송되고 API 비용이 발생할 수 있다.
키는 YAML에 넣지 않는다. 공용 서버에서는 운영자가 한 번 구성하면 된다.
이 설정은 분석 워커에만 적용된다. Viewer와 MCP의 장애 검색은 [별도 설정](#과거-장애-검색)을 따른다.

기존 프로젝트에서 OpenAI로 전환할 때는 먼저 DB를 백업한다. 하이브리드 검색에는
pgvector가 필요하므로 시작 시 PostgreSQL 컨테이너 이미지가 바뀔 수 있다.

```sh
./agent-rca connect embedding openai
./agent-rca start --dry-run
./agent-rca start
./agent-rca sync-vectors
```

문서나 장애 기록이 변경되거나 임베딩 모델을 바꾸면 `sync-vectors`를 다시 실행한다.
같은 모델로 이미 처리한 동일한 내용은 재사용한다. 키워드 검색으로 되돌리려면
`./agent-rca disconnect embedding` 후 `./agent-rca start`로 워커에 반영한다.

### 나중에 연결하거나 해제하기

기본 프로젝트 경로는 현재 디렉터리 아래의 `.agent-rca`다. 다른 경로를 쓰면 각 명령에
`--project-dir 경로`를 지정한다. 아래 예시는 필요한 명령만 골라 실행한다.

```sh
./agent-rca status
./agent-rca config
./agent-rca connect git --path ../checkout --service checkout
./agent-rca connect otel --language python --service checkout
./agent-rca connect prometheus --url http://localhost:9090
./agent-rca connect model anthropic
./agent-rca disconnect model
./agent-rca disconnect git
./agent-rca disconnect otel
```

`status`는 설정 상태를 보여준다. `config`는 인증 정보를 가린다. 실제 접근 가능 여부는
`doctor`로 점검한다. 연결을 바꾸면 `start --dry-run`으로 구성을 확인한 뒤 `start`로 반영한다.
Prometheus 연결을 해제하면 다시 연결할 때까지 분석 스택을 시작할 수 없다.
Anthropic을 선택한 경우 실행할 셸에서 `ANTHROPIC_API_KEY`를 제공해야 한다.
장애 근거가 외부로 전송되고 API 요금이 발생할 수 있다.

### 연결 전에 확인할 사항

- **Git**은 신뢰하는 로컬 저장소 한 곳을 선택한다. GitHub나 GitLab을 쓰면 먼저 평소 방식으로
  복제해 둔다. 워커 두 개에 `.git` 디렉터리가 읽기 전용으로 연결된다. 커밋 이력과 원격 주소도
  읽을 수 있으므로 인증 정보가 URL에 포함된 저장소는 사용하지 않는다. 커밋된 Python 파일이
  50개 이하이고 작업 이름과 정확히 일치하는 함수가 하나라면 자동으로 연결을 시도한다.
  `GET /health` 같은 경로만으로는 함수를 특정할 수 없다. `Mapping needed`가 표시되면
  [함수 매핑](#배포와-함수-변경-대조)을 확인한다. 실제 비교에는 배포 전후 커밋과 실행 근거도 필요하다.
- **OpenTelemetry**를 선택하면 로컬 수신기 설정과 `.agent-rca/otel/README.md`가 생성된다.
  호스트에서 실행하는 앱은 생성된 안내에 따라 Python, Java, Node.js 계측을 적용하거나
  기존 OTLP 내보내기를 연결한다. 포트 4318은 한 프로젝트만 사용할 수 있다.
  `otel/settings.json`에 인증 토큰이 있으므로 프로젝트 설정 디렉터리는 공유하지 않는다.
  연결을 해제해도 이미 실행 중인 앱과 수신기는 그대로 남는다. 앱을 원래 명령으로 다시 실행하고
  해당 프로젝트의 `discovery`와 `discovery-api` 컨테이너를 정리한다.

### 앱을 수정하지 않고 계측 준비하기

`init`을 마친 뒤 앱 디렉터리를 지정한다. 아래의 `../checkout`은 실제 앱 경로로 바꾼다.
Windows에서는 `./agent-rca` 대신 `.\agent-rca.cmd`를 쓴다.

```sh
./agent-rca instrument plan --app-dir ../checkout --otel --postgres
./agent-rca instrument apply --app-dir ../checkout --otel --postgres --approve
./agent-rca instrument status
```

필요한 항목만 선택한다. `plan`은 파일을 쓰지 않는다. `apply`는 전용 프로젝트 디렉터리 아래
`instrumentation/`에 실행 도우미와 설정 예시를 만든다. 원본 소스, 패키지 목록, 기존 배포 설정은
건드리지 않는다. 앱 실행과 재시작, Prometheus 설정 반영은 별도 작업이다.

- Java는 `--java-agent`로 검토한 로컬 JAR을 지정할 수 있다. Python과 Node는 안내에 따라
  계측 의존성을 준비한다. .NET은 프로파일러 환경을 준비하고 Go와 Rust는 SDK 안내를 따른다.
- 이미 `connect otel`로 만든 로컬 수신기를 사용하려면 실행 도우미에 `--use-project-otel`을
  지정한다. 예를 들어 Python 계측 환경을 준비한 뒤 기존 실행을 대체할 때만
  `python .agent-rca/instrumentation/launch.py --use-project-otel -- python app.py`를 실행한다.
  계측 토큰을 로그나 명령줄에 붙이지 않는다.
- `--postgres`는 로컬 exporter 실행 도우미와 스크레이프 예시를 만든다. 모니터링 전용 계정과
  exporter 실행 파일은 별도로 준비한다. DB 지표만으로 앱 내부 풀 대기를 측정할 수는 없다.
- 해제할 때는 실행 중인 도우미와 별도 exporter를 중지하고 앱을 기존 명령으로 실행한다.
  `./agent-rca instrument remove --approve`는 관리 파일을 검사하고 사용자 변경이 있으면 중단한다.

#### Python과 Node 계측 패키지를 오프라인으로 설치하기

검토한 ZIP과 신뢰할 수 있는 배포처에서 받은 SHA-256 값이 있으면 앱과 분리해 설치할 수 있다.
아래 예시의 `$SHA256`은 해당 값으로 바꾼다.

```sh
./agent-rca instrument plan --runtime python --otel --offline-bundle bundle.zip --bundle-sha256 "$SHA256"
./agent-rca instrument apply --runtime python --otel --offline-bundle bundle.zip --bundle-sha256 "$SHA256" --approve
./agent-rca instrument status
```

ZIP 최상위에 `bundle.json`을 둔다. Python은 순수 Python 패키지와 의존성을 설치한 디렉터리의
내용을 압축한다. 아래는 Python용 `bundle.json` 예시다.

```json
{"version":1,"runtime":"python","entry":"opentelemetry/instrumentation/auto_instrumentation/__init__.py"}
```

Node는 명령에 `--runtime node`를 쓰고 `runtime`을 `node`로 바꾼다. 의존성을 포함한
`node_modules`를 ZIP 최상위에 넣고 `entry`에 `node_modules/@opentelemetry/auto-instrumentations-node/`
아래 실제 등록 파일 경로를 지정한다.

설치 중에는 번들 코드를 실행하지 않는다. 실행 도우미로 앱을 시작하면
`.agent-rca/instrumentation/offline/`의 파일을 검사한 뒤 계측 코드를 앱 권한으로 실행한다.
해시 일치는 파일이 같은지를 확인하므로 번들 출처와 내용은 별도로 검토한다.

### 명령 인자로 초기화하기

기존 자동화에서는 `init --non-interactive`로 질문을 건너뛴다. 여러 설정을 한 번에 적용하려면
다음 예시를 `agent-rca.yaml`로 저장하고 `./agent-rca init --config agent-rca.yaml --non-interactive`를
실행한다. 명령행에서 직접 지정한 값이 YAML보다 우선한다. 선택하지 않을 연동은 해당 줄을 뺀다.

```yaml
namespace: shop
service: checkout
operation: place_order
alertname: CheckoutSlow
prometheus_url: http://localhost:9090
model: "off"
embedding: keyword
git: {path: ../checkout, service: checkout}
otel: {language: python, service: checkout}
```

아래는 별도 YAML 없이 초기화하는 예시다.

```sh
./agent-rca init --namespace shop --service checkout --operation place-order --alertname CheckoutSlow
./agent-rca discover --json
./agent-rca doctor
./agent-rca start --dry-run
./agent-rca start
```

1. `init`은 새 디렉터리 `.agent-rca`에 어댑터, 접속 정보와 로컬 실행용 자격 증명을 만든다.
   기존 디렉터리는 덮어쓰지 않는다. 여러 프로젝트를 연결할 때는 모든 명령에 같은
   `--project-dir`을 지정하고 프로젝트마다 다른 `--webhook-port`와 `--viewer-port`로 초기화한다.
   생성된 `.env`는 공유하지 않는다.
2. `discover`로 Prometheus에서 관측한 지표와 라벨을 확인한 뒤 `adapter.yaml`을 맞춘다.
   예시는 `app_operation_duration_seconds` 히스토그램을 사용한다. 여러 클러스터가 같은
   Prometheus를 쓰면 초기화할 때 `--cluster`와 `--cluster-label`을 지정한다.
   기존 Viewer API를 `--viewer-url`로 지정하면 관측한 호출 경로도 조회한다.
3. `doctor`는 호스트에서 어댑터와 계측 범위, Docker 접근 권한을 점검한다. 기본 Prometheus
   주소는 `http://localhost:9090`이다. 호스트와 컨테이너에서 주소가 다르면 초기화할 때
   `--prometheus-url`과 `--runtime-prometheus-url`을 따로 지정한다.
   CLI 조회용 `AGENT_RCA_PROMETHEUS_READ_TOKEN`과 `AGENT_RCA_VIEWER_READ_TOKEN`은
   워커에 전달되지 않는다.
4. `start --dry-run`은 사전 검사 후 실행할 명령을 보여준다. `start`는 검사에 통과하면
   로컬 Compose를 시작한다. 실제 경보를 받으려면 Alertmanager가 이 프로젝트의 Webhook으로
   요청을 보내도록 아래 절차에 따라 설정한다.

각 명령은 `--json` 출력을 지원한다. 종료 코드 0은 성공, 1은 검사 또는 실행 실패,
2는 인자 오류다.

## 무엇이 달라지는가

`INCIDENT_WORKER_KUBERNETES_ENABLED=false`가 cluster에 의존하는 수집을 모두 끈다. 기본값은
`true`이며, 이때는 기존처럼 Kubernetes, Loki와 Hubble 설정이 없으면 worker가 시작하지 않는다.

| 항목 | Kubernetes | Standalone |
|---|---|---|
| 오류율·p95 latency 비교, 호출 경로 비교 | 지원 | 지원 |
| 서비스 등록 | StateGraph reconciler | 어댑터의 `resource_names` |
| Pod, Event, 배포 이력, kernel OOM log, network flow | 수집 | 수집하지 않음 |
| 확정 원인 | 등록된 네 종류 | 없음. 모두 Kubernetes나 Hubble 근거가 필요하다 |

Report는 언제부터 얼마나 나빠졌는지, 함께 나빠진 구간, 같은 시기에 바뀐 상태 지표와 log를
보여준다. 왜 나빠졌는지는 확정하지 않는다.

`cluster_id`와 `namespace`는 이름표일 뿐이다. 어댑터, 지표 label과 Alert label에서 같은 값을 쓰면 된다.

## OpenTelemetry 호출 경로 수집

기본 구성은 어댑터에 적은 호출 관계를 사용한다. 실제 요청 경로도 수집하려면
`.env`의 `DISCOVERY_ENVIRONMENT`를 배포 환경별로 구분하고 `DISCOVERY_TOKEN`에
32자 이상의 임의 영숫자 문자열을 넣는다. 기존 어댑터의 cluster와 namespace를 그대로 쓴다.

```sh
docker compose -f compose.yaml -f compose.discovery.yaml up -d --build
```

호스트에서 실행하는 앱이나 Collector가 OTLP/HTTP trace를
`http://127.0.0.1:4318/v1/traces`로 보내도록 설정한다. 다른 컨테이너에서는
같은 Compose 네트워크의 `http://discovery:4318/v1/traces`를 쓴다.
전송할 때 `Authorization: Bearer <DISCOVERY_TOKEN>` 헤더가 필요하다.
[Collector 설정 예시와 집계 제한](../../discovery/README.md)을 참고한다.
수집기는 메모리에 데이터를 보관하므로 재시작하면 전송 전 관측과 중복 제거 이력이 사라진다.
HTTP 서버에는 `service.name`, 요청 메서드와 `http.route`를 기록하고 서비스 사이에
trace context를 전파한다. 모놀리스에서 내부 작업을 구분하려면 해당 구간의
`INTERNAL` span에 `discovery.operation=func.orders.load`처럼 고정된 이름을 붙인다.
그 함수에서 DB를 조회하면 하위 `CLIENT` span에 `db.orders.select`를 지정한다.
함수별 오류율과 지연 시간을 비교하려면 같은 작업 이름으로 Prometheus 지표도 수집한다.
요청 URL이나 사용자 식별자를 작업 이름으로 쓰지 않는다.

예를 들어 상품 조회가 결제 요청에서 실제로 호출됐는지는 trace로 확인한다.
반대로 새 버전에 상품 조회 API가 존재하는지는 배포한 명세에서 확인할 수 있다.
두 정보를 구분해야 샘플링에서 빠진 요청이나 드물게 쓰는 API를 삭제로 오인하지 않는다.

저장소 루트에서 아래 명령으로 로컬 파일을 먼저 확인한다. 기본 동작은 전송 없이
선언할 서비스와 작업 목록을 출력하는 것이다.

```sh
python tools/import_discovery.py openapi openapi.yaml --service catalog --version v2
python tools/import_discovery.py routes routes.json --service catalog --version v2
```

`routes.json`은 `[{"method":"GET","path":"/products/{id}"}]` 형식이다.
`protobuf`는 JSON FileDescriptorSet을 받는다. `compose`와 `kubernetes`는
`--service` 없이 서비스 이름만 가져온다. 모든 활성 버전의 라우트를 합친 목록에만
`routes --all-active-versions`를 사용한다. 롤링 배포 중 새 버전의 목록만으로는
이전 버전에서 여전히 제공하는 API가 빠질 수 있다.

전송할 때는 내부 API에 접근 가능한 환경에서 `DISCOVERY_BACKEND_URL`
(`http://discovery-api:8080`), `DISCOVERY_TOKEN`, `DISCOVERY_ENVIRONMENT`,
`DISCOVERY_CLUSTER_ID`, `DISCOVERY_NAMESPACE`를 설정한다. 마지막 두 값은 어댑터의
cluster와 namespace다. 명령에 `--send --observed-at <RFC3339 시각>`을 추가한다.
재시도할 때 파일 내용과 관측 시각을 유지해야 같은 배치 ID가 생성된다.

아래 명령은 특정 시점의 API와 호출 관계를 보거나 두 시점의 차이를 확인한다.
예시 시각은 실제 조사 구간에 맞게 바꾼다.

```sh
docker compose -f compose.yaml -f compose.discovery.yaml exec discovery-api \
  python -m tools.run_discovery as-of 2026-12-30T16:34:00Z
docker compose -f compose.yaml -f compose.discovery.yaml exec discovery-api \
  python -m tools.run_discovery diff 2026-12-30T15:00:00Z 2026-12-30T16:34:00Z
```

마지막 관측 후 한 시간이 지나면 `STALE`로 표시한다. 모든 활성 버전의 전체 라우트
목록에서 빠졌을 때만 `RETIRED`로 바꾼다. 장애 조사에서는 어댑터에 명시한 경로를
유지하고, 같은 환경과 조사 시간대에 관측된 경로 중 조회 한도에 들어오는 후보를
추가한다. 재시도할 때도 같은 후보를 사용한다. 호출 기록만으로 원인을 확정하지 않는다.

시점 조회를 위해 환경·클러스터·네임스페이스별로 256개 배치마다 그래프 상태를 저장한다.
이전 데이터를 마이그레이션한 뒤에는 해당 범위의 다음 배치가 들어올 때 기존 이력도 처리한다.
과거 시각의 배치가 뒤늦게 도착하면 이후 상태를 다시 계산하므로 쓰기 시간이 늘어날 수 있다.

### 요청별 지연 기여도와 재전송

백엔드 업데이트 후 `.env`에 `DISCOVERY_CRITICAL_PATH_ENABLED=1`을 설정하면
오류가 있거나 500ms 이상 걸린 요청을 우선 표본으로 남긴다. 아래 명령은 디스크에
전송 대기 배치를 보관하는 구성도 함께 사용한다.

```sh
docker compose -f compose.yaml -f compose.discovery.yaml -f compose.discovery-spool.yaml up -d --build
docker compose -f compose.yaml -f compose.discovery.yaml exec discovery-api \
  python -m tools.run_discovery critical-paths 2026-12-30T16:00:00Z 2026-12-30T16:30:00Z --service checkout
```

겹치는 시간은 가장 늦게 끝난 호출에 한 번만 배분한다. 실제로 어느 호출을 기다렸는지
계측하지 않았다면 기여 시간은 추정값이다. `incomplete` 표시도 함께 확인한다.
표본이 느린 요청에 치우치므로 전체 사용자 영향은
[기능별 SLO와 영향 요청 집계](../../config/examples/slo-checkout.md)를 사용한다.

### 호출 경로 데이터 보존

저장소 루트에서 전용 데이터베이스 연결 변수 `DISCOVERY_RETENTION_DSN`을 설정한다.
다음 명령은 지정한 범위에서 30일이 지난 중복 체크포인트를 최대 100건까지 미리 확인한다.

```bash
PYTHONPATH=src python tools/manage_retention.py --environment lab --cluster-id lab \
  --namespace shop --retention-days 30 --limit 100
```

요청별 지연 분석 상세 데이터를 점검하려면 `--prune-critical-paths`를 추가한다.
별도로 보존할 배치는 `--protect-batch-id UUID`로 지정한다. 대상과 보존 범위를 확인한 뒤
같은 명령에 `--apply`를 붙여야 실제로 삭제된다.

## 지표와 Alert 준비

요일과 시간대에 따라 부하가 크게 달라지면 어댑터의 `sli`에 `seasonal_weeks: 5`를
설정할 수 있다. 같은 UTC 요일과 시간대의 유효한 이력이 3주 이상일 때만 주간 기준을
적용한다. 과거 조회에 필요한 예산이나 표본이 부족하면 기존 직전 구간을 사용한다.
기본값은 꺼짐이다. [주간 SLI 설정과 알림 예시](../../config/examples/standalone-seasonal-sli.md)에서
분석과 알림이 서로 다른 시간 구간을 사용하는 이유와 조회 비용을 확인할 수 있다.

[standalone-adapter.yaml](../../config/examples/standalone-adapter.yaml)은 작업별 histogram 하나를
전제로 한다. 다른 지표를 쓰면 PromQL만 바꾼다.

```text
app_operation_duration_seconds_bucket{namespace="app",service="app-server",operation="handle-request",le="0.5"}
```

- 서비스가 하나면 `dependencies: []`로 둔다. 그 서비스를 자신의 평소 값과만 비교한다.
- 한 프로세스 안의 작업도 호출 관계로 적을 수 있다. `handle-request`가 기다리는 `write-file` 같은 작업을
  적으면 함께 느려진 작업이 Report에 나온다.
- 메모리, 재시작처럼 원인을 짐작하게 하는 지표는 `prometheus.signals`에, log는 `logs`에 적는다.
  쓰는 방법은 [상태 지표와 log](../../config/examples/README.md#상태-지표와-log)에 있다. log를 쓰려면
  `.env`에 `LOKI_BASE_URL`을 넣는다.
- 기준 구간이 필요하므로 지표가 최소 25분은 쌓인 뒤에 비교할 수 있다. 서버를 막 켠 뒤의 Alert는
  `INSUFFICIENT_TELEMETRY`가 된다.
- [standalone-alerts.yaml](../../config/examples/standalone-alerts.yaml)을 Prometheus의
  `rule_files`에 넣는다. label 규칙은
  [Alert 계약](../../config/examples/README.md#alert-계약)을 따른다.

Alertmanager는 `rca_enabled="true"`인 Alert를 webhook으로 보낸다. 이미 쓰는 설정이 있으면
`agent-rca` route와 receiver만 추가한다.

```yaml
route:
  receiver: default
  routes:
    - receiver: agent-rca
      matchers: ['rca_enabled="true"']
receivers:
  - name: default
  - name: agent-rca
    webhook_configs:
      - url: http://127.0.0.1:8080/v1/alertmanager/webhook
        send_resolved: true
        http_config:
          authorization:
            type: Bearer
            credentials_file: /etc/alertmanager/agent-rca-token
```

`credentials_file`에는 `.env`의 `WEBHOOK_BEARER_TOKEN` 값을 넣는다.

## 실행

Docker Compose v2와 여유 메모리 1 GiB 정도가 필요하다.

```bash
cd platform/standalone
cp .env.example .env   # 빈 값을 채운다
docker compose up --detach --build
docker compose logs --follow incident-worker agent-worker
```

Viewer는 <http://127.0.0.1:3100>에서 연다. 로그인이 없으므로 이 PC에만 공개한다.

- `ADAPTER_CLUSTER_ID`와 `ADAPTER_NAMESPACE`는 어댑터 파일의 값과 같아야 한다. 다르거나 어댑터가
  잘못되면 `incident-worker`가 `STARTUP_FAILED`를 남기고 다시 시작한다.
  [설정 검사](../../config/examples/README.md#연결-순서)로 이유를 확인한다.
- 어댑터나 `.env`를 바꾸면 `docker compose up --detach --force-recreate`를 실행한다. 데이터베이스
  비밀번호는 처음 실행할 때 정해지며, 나중에 `.env`만 바꾸면 접속하지 못한다.
- 어댑터에서 뺀 서비스의 Alert는 이전 기록이 남아 있어도 `FAILED`로 끝난다.
- Alertmanager가 다른 PC에 있으면 `WEBHOOK_BIND_ADDRESS`를 이 PC의 내부망 주소로 바꾼다. 통신은
  암호화되지 않으므로 신뢰하는 내부망에서만 쓰고 인터넷에 공개하지 않는다.
- 기본값은 규칙 기반 Report다. 모델을 쓰려면 `AGENT_RCA_MODEL_ENABLED=true`와
  `ANTHROPIC_API_KEY`를 설정한다.

Neo4j를 쓰던 이전 구성에서 올릴 때는 `docker compose up --detach --build --remove-orphans`로 남은
컨테이너를 없앤다. 이전 관계 기록은 옮기지 않으며, 필요 없으면 `docker volume rm agent-rca_neo4j-data`로
지운다.

`docker compose down`은 데이터를 남긴다. `--volumes`를 붙이면 Incident와 Report도 지워진다.

## SLI 최초 보고와 추가 조사 결과

주문 API의 지연이 늘었다면 연결 풀에 빈자리가 있었는지, 실제로 요청이 줄을 섰는지까지
확인할 수 있다. 워커는 먼저 SLI 보고서를 저장한다. 원인이 이미 확정됐거나 진입점 SLI가
정상으로 판정되면 추가 조회를 생략한다. 원인이 불분명하면 설정된 조회 범위와 예산 안에서
가설을 검증한다. 관측값이 없다는 이유로 정상이라고 판단하지 않는다.

Viewer 장애 상세와 MCP `get_incident`는 최초 보고서와 함께 최신 판정을 제공한다.
응답의 `analysis_update.report_id`는 조사에 사용한 보고서를 가리킨다.
최신 보고서와 연결할 수 없는 과거 조사 결과는 새 판정에 반영하지 않는다.

- `confirmed`는 독립적인 관측으로 확인한 장애 현상을 나타낸다. 예를 들어 DB 잠금 충돌을
  확인해도 어떤 배포나 쿼리 때문에 잠금이 생겼는지는 별도 근거가 필요하다.
- `suspected`는 추가 확인이 필요한 후보를 나타낸다.
- `inconclusive`는 조사 결과로 원인을 좁히지 못했다는 뜻이다.

직접 증거가 충분하고 확인할 경쟁 가설이나 반증이 남지 않으면 남은 조회를 생략한다.
이때 `stop_reason`은 `sufficient_evidence`다. 시간·비용·횟수 제한으로 끝난 경우에는
최신 판정을 확정으로 올리지 않는다.

조사 설정이 없거나 결과가 아직 도착하지 않으면 `analysis_update`가 없을 수 있다.
최초 보고서와 Markdown은 그대로 남으므로 추가 조사에 실패해도 당시 판단을 확인할 수 있다.
세부 관측과 조사 종료 사유는 MCP `get_incident_investigation`에서 조회한다.

1. [조회 설정 예시](../../config/examples/investigation-probes.json)를 복사해 환경, 클러스터,
   네임스페이스와 진입 서비스 이름을 맞춘다. 알림에 범위가 빠졌다면 기본적으로 조사하지 않는다.
   단일 범위만 수집하는 전용 워커에서만 JSON 최상위에 `"single_scope": true`를 지정한다.
   명시된 범위가 다르면 이 옵션을 켜도 건너뛴다.
2. Prometheus에 `rca_investigation_<signal>` 시계열을 준비한다. 라벨은 `environment`,
   `cluster_id`, `namespace`, `service`, `kind`, `subject`, `signal`과 설정한 경우 `origin`이다.
   SQL은 원문 대신 고정 식별자를 쓴다. 지표마다 정확히 한 시계열이 있어야 하며,
   원본 측정이 끊긴 경우 기록 규칙도 값을 내보내지 않아야 한다.
3. Compose의 `.env`에 `ACTIVE_INVESTIGATION_CONFIG`로 호스트의 JSON 절대 경로를 지정하고
   `PROMETHEUS_URL`에 워커에서 접근 가능한 주소를 넣는다. 기본 수집용 `PROMETHEUS_BASE_URL`과
   별도 설정이다. Compose를 다시 적용한다.

장애 당시의 컨테이너·Pod 상태와 DB 잠금 대기를 비교하려면 조사 설정 JSON의 최상위에
다음 항목을 추가한다. 예시의 `orders`는 기존 `services`에도 등록해야 한다.

```json
{
  "runtime_probes": {
    "enabled": true,
    "services": {
      "orders": [
        {"kind": "docker", "subject": "cache", "origin": "docker-exporter"},
        {"kind": "kubernetes", "subject": "profile", "origin": "kube-exporter"},
        {"kind": "postgresql", "subject": "db", "origin": "pg-exporter"}
      ]
    }
  }
}
```

워커는 Prometheus에서 장애 구간과 기준 구간을 조회한다. 이 설정으로 수집기가 설치되지는 않는다.
Docker 실행 여부와 Kubernetes 준비 여부는 `rca_investigation_unavailable`에 정상 0,
중지 또는 준비 실패 1로 기록하고, PostgreSQL 잠금 대기는 `rca_investigation_lock_wait_ms`에
밀리초로 기록한다. 위의 여덟 라벨을 정확히 맞추고 수집 실패 시에는 값을 생략한다.
현재 컨테이너 상태로 과거의 빈 구간을 채우지 않는다.

단일 범위 전용 CLI 프로젝트에서는 다음 명령으로 조사 설정을 관리할 수 있다.
이미 수집 중인 조사 지표가 있어야 한다. 수집할 지표를 직접 지정하려면
`--catalog`로 해당 서비스의 조회 설정 JSON을 제공한다.

```sh
./agent-rca connect investigation --discovery --memory-mode shadow --preview
./agent-rca connect investigation --discovery --memory-mode shadow --yes
./agent-rca doctor
```

미리보기에서 범위와 서비스를 확인한다. CLI 설정은 `single_scope`를 활성화하므로
여러 환경의 알림을 받는 워커에는 위의 수동 설정을 사용한다. `doctor`의 `verified`는 호스트에서
두 구간의 샘플을 조회했다는 뜻이다. 워커 연결과 실제 장애 판정은 별도로 확인한다.
연결을 해제하려면 `./agent-rca disconnect investigation`을 사용한다.
실행 중인 구성의 변경은 운영자가 `./agent-rca start`로 반영한다.

`ACTIVE_INVESTIGATION_MEMORY_MODE`는 추가 조사에서 과거 사례를 쓰는 방식을 정한다.

- `off`는 기본값으로 기존 조사 순서를 유지한다.
- `shadow`는 기존 조사를 유지하면서 검토된 사례의 추천 검사만 기록한다.
- `guided`는 후속 조사가 설정된 경우 최초 보고에서 과거 사례를 빼고, 복구가 검증된 승인 사례에서
  지지 또는 반증에 쓰인 검사 중 현재 서비스에서 허용된 항목만 가져온다. 정보 이득과 비용이
  같은 후보의 순서를 정할 때 참고한다. 판정에는 이번 장애에서 얻은 관측만 사용한다.

`guided`에서는 조사 도중 커넥션 풀 대기 시간처럼 원인을 좁힐 지표가 평소와 다르게
나타나고 추가 조회 여력이 있으면 과거 이력을 한 번 더 검색한다. 오류율이나 응답 시간
변화만으로는 재검색하지 않는다. 같은 지표가 같은 방향으로 변한 사례에서 아직 확인하지
않은 검사를 추천한다. 일치하는 사례가 없으면 남은 예산 안에서 기존 조사를 계속한다.

Viewer의 조사 상세와 MCP의 `get_incident_investigation`에서 추천 검사, 실제 사용한 검사,
반증 검사와 관측 누락을 구분할 수 있다. 누락은 정상 관측으로 간주하지 않는다.

워커는 장애 구간과 그 시작 90초 전에 끝나는 같은 길이의 구간에서 기본적으로 최댓값을 비교한다.
기본 조사 한도는 8개 항목과 20초다. 같은 범위·서비스·증상의 승인된 과거 장애에서
유효했던 조회 순서를 참고한다. 이전 장애의 증거는 이번 판정에 포함하지 않는다.
`ACTIVE_INVESTIGATION_MODEL_ENABLED=true`와 `ANTHROPIC_API_KEY`를 함께 설정하면
모델이 미리 등록된 항목 안에서 다음 조회를 고른다. 기본값은 규칙 기반 조사다.

**판정 해석** — `confirmed`는 해당 자원에서 직접 확인한 현상에 한정된다.
예를 들어 풀 사용률 100%에 대기 시간과 대기열이 함께 증가했다면 용량 소진과 대기를
확인할 수 있다. 연결 누수가 있었는지는 별도 증거가 필요하다. `lock_conflict`는
데이터베이스가 실제로 충돌을 반환한 경우에만 1로 기록한다. 직접 확인하려면 별도 출처의
요청 오류나 지연 상승도 필요하다. `origin`을 생략하면 모두 같은 출처로 취급한다.
동일한 측정값을 다른 이름으로 복제하면 독립성 검사가 잘못된 결과를 낼 수 있다.

[로컬 장애 평가](../../evaluation/active_investigation/README.md)에서 직접 계측한 경우와
증거가 빠진 경우를 비교할 수 있다.

### 저장된 조사 결과 평가하기

아래 예시는 7월에 저장한 조사 결과를 8월 8일 이전까지의 검토 기록으로 평가한다.
환경과 기간은 실제 데이터에 맞게 바꾼다. 조회 기간은 최대 90일이며 기본 100건,
최대 500건을 읽는다. `selection.truncated`가 참이면 조회 기간을 나눈다.

```sh
docker compose exec agent-worker python /app/tools/evaluate_investigation_history.py \
  --environment dev --cluster dev-krca --namespace online-boutique \
  --since 2026-07-01T00:00:00Z --until 2026-08-01T00:00:00Z \
  --as-of 2026-08-08T00:00:00Z --cohort experiment
```

실험은 `experiment`, 실제 장애는 `real`로 구분한다. 실험 표시가 빠진 데이터가 섞이지
않았는지 먼저 확인한다. 서비스 순위는 운영자가 확인한 서비스명과 비교한다.
공동 1위 두 곳 중 한 곳만 정답이면 1위 적중으로 세지 않는다.
원인 평가는 별도로 집계하므로 서비스 순위가 맞아도 원인이 확인됐다는 의미는 아니다.
검토자는 `confirmed_cause`에 등록 코드(예: `exhaustion` 또는 `family:exhaustion`)를
기록하거나, 미등록 가설이면 `title:` 뒤에 제목을 적는다. 자유 서술은 예측과 일치해도
`unscorable`로 분류해 채점과 보정에서 제외한다. 원본 장애나 라벨 객체가 없는 행도
이력에서 제외한다. 조회 한도를 적용한 뒤 제외하므로 실제 표본은 요청한 건수보다 적을 수 있다.

다른 분석 결과와 비교하려면 워커 안에서 읽을 수 있는 JSON 파일을 `--comparisons`로
지정한다. 분석 방법별로 장애 ID를 키로 두고 `input_as_of`와 `result`를 제공한다.
비교 대상에는 당시 볼 수 있었던 정보만 사용한다. 도구는 신고한 입력 시각이 조사 저장
시각보다 늦거나 검토 시각 이후인 사례를 제외한다. 실제 입력 내용까지 검증하지는 않는다.
소요 시간과 비용은 측정값이 있는 사례만 집계한다.

### 추가 조사를 별도 워커에서 실행하기

알림이 몰릴 때는 보고서를 생성하는 워커와 후속 조사를 실행하는 워커를 분리할 수 있다.
위의 설정 파일과 Prometheus 주소를 준비한 뒤 같은 `.env`에 다음 값을 설정한다.

```dotenv
ACTIVE_INVESTIGATION_ASYNC=true
COMPOSE_PROFILES=async-investigation
INVESTIGATION_WORKER_POLL_SECONDS=2
```

두 설정을 함께 적용해야 한다. 프로필을 켜지 않으면 새 보고서의 조사 요청은 저장되지만
소비자가 실행되지 않는다. 다음은 조사 워커 두 개를 띄우고 큐 상태를 확인하는 예다.

```sh
docker compose up -d --build --scale investigation-worker=2
docker compose exec investigation-worker python /app/tools/run_investigation_worker.py --stats
```

비동기 모드에서는 새 SLI 보고서와 조사 요청을 같은 트랜잭션에서 저장한다.
기존 보고서는 소급 조사하지 않는다. 워커는 등록 대기 중인 요청을 한 번에 최대 10개씩
큐에 전달한다. 큐는 심각도를 기준으로 처리하며 5분 이상 대기한 작업을 우선한다.
기본 동시 처리 한도는 전체 4건, 같은 범위의 알림 진입 서비스마다 1건이다.
실패한 작업은 15초, 30초 후에 재시도하며 첫 시도를 포함해 최대 3회 실행한다.
작업 점유 기한은 180초다. 기한이 지나면 다른 워커가 다시 실행할 수 있어 외부 조회가
중복될 수 있다. `--stats`는 큐에 전달된 작업을 집계한다.

### 서비스 순위와 조사 순서

기존 근거 선별과 SLI 순위 계산은 그대로 실행된다. 추가 조사 설정 JSON 최상위에
`"prefer_ranked_service": true`를 넣으면 같은 범위에 속하고 조회가 허용된 단독 1위를
조사한다. 예를 들어 주문 API에 알림이 발생하고 결제 서비스가 단독 1위라면 결제 서비스의
관측 항목과 과거 사례를 조회한다. 동점이거나 후보를 신뢰할 수 없으면 주문 API로 돌아간다.
선택한 서비스가 설정에 없으면 건너뛴다. 기본값은 진입점 조사이며 한 번에 한 서비스를 조사한다.
Viewer의 추가 조사 패널에서 알림 진입점과 실제 조사 대상을 확인할 수 있다.

여러 서비스를 함께 조사하려면 같은 JSON 최상위에 `"multi_service": {"enabled": true}`를
추가한다. 기본 조사 대상과 알림 진입점을 우선 포함하고, 조회가 허용된 SLI 상위 후보까지
최대 세 서비스에 조회 기회 8회를 나눠 배정한다. 각 서비스는 자기 관측값과 과거 사례를 쓴다.
결제 오류가 주문 오류보다 먼저 시작됐고 주문이 결제를 호출했다면 결제 쪽을 먼저 살펴볼 수 있다.
시작 시각 차이가 허용 오차 안에 있으면 시간만으로 전파 방향을 정하지 않는다.
추가 조사 순위와 전파 후보는 원래 보고서의 판정을 바꾸지 않는다.

### 조회 비용과 신뢰도 보정

다음은 조사 설정 JSON에 넣을 수 있는 예시다. 두 기능 모두 기본적으로 꺼져 있다.

```json
{
  "investigation": {
    "priority": {
      "enabled": true,
      "default_cost": 1,
      "costs": {"place-order:deep_span_p95_ms_increase": 3},
      "max_total_cost": 8,
      "max_exploration_probes": 1
    },
    "calibration": {
      "enabled": false,
      "lookback_days": 90,
      "limit": 500,
      "minimum_cases": 30,
      "required_accuracy": 0.9
    }
  }
}
```

우선순위는 조회 한 번으로 가설을 얼마나 잘 구분할 수 있을지 추정한 뒤 설정한 비용으로 나눠
계산한다. 예시에서 span 조회 하나는 일반 조회 세 번과 같은 예산을 쓴다. 이 값은 상대 비용으로,
실제 청구액이나 HTTP 요청 수와 다르다. 여러 서비스가 예산을 똑같이 나눠 쓰며 한 서비스에서
남은 예산은 다른 서비스로 넘기지 않는다. 조회 순서를 정할 때 쓰는 확률은 가정이며 원인을
확정하는 근거로 쓰지 않는다.

보정을 켜면 조사 시작 전에 검토를 마친 같은 환경·클러스터·네임스페이스·서비스의 실제 장애를
참조한다. 같은 신뢰 단계에서 비교 가능한 사례가 최소 30건이고, 정답률의 95% 윌슨 신뢰구간
상한도 목표치에 못 미칠 때만 `suspected`로 낮춘다. 이력으로 신뢰 단계를 높이지 않는다.

#### 검토 이력으로 조회 순서 조정하기

`investigation.priority.enabled`를 켠 뒤 같은 `priority` 객체 안에 다음 설정을 추가한다.

```json
{
  "learning": {
    "enabled": true,
    "minimum_cases": 5,
    "minimum_cases_per_probe": 3,
    "half_life_days": 30
  }
}
```

같은 환경과 서비스에서 같은 증상으로 조사한 이력 중 이번 조사 시작 전에 검토가 끝난
사례를 사용한다. 예를 들어 연결 풀 소진이 원인이었다면, 풀 소진을 뒷받침한 조회와
다른 가설을 기각하는 데 쓰인 조회를 우선한다. 복구 조치 후 정상화까지 확인된 사례에서는
검토한 원인을 뒷받침한 조회에 가점을 더 준다. 잘못된 가설만 뒷받침한 조회는 순서를 늦춘다.
실패하거나 결과가 없던 조회는 집계에서 뺀다.

기본 설정에서는 활용 가능한 사례가 5건 이상이고 해당 조회가 그중 최소
3건에 기여했을 때 가중치를 적용한다. 30일이 지나면 사례의 영향은 절반이 된다.
오래 걸린 조회는 정답에 기여했더라도 가점을 줄인다. 이 조정은 조회 순서에만 적용한다.

서비스를 분리하거나 저장소를 교체했다면 `learning.architecture_changed_at`에 변경 시각을
시간대와 함께 지정할 수 있다. 예를 들어 `2026-12-01T00:00:00Z`를 지정하면 그 전에
시작했거나 시작 시각을 확인할 수 없는 사례를 가중치 계산에서 제외한다.
저장된 결과의 `priority_learning`에서 활용한 사례 수와 가중치를 적용한 조회 항목 수,
실제 조회 횟수와 성공 횟수, 추정 비용과 조회 소요 시간을 확인할 수 있다.

이력은 같은 증상의 과거 사례로 제한한다. 반복적으로 잘못된 가설을 지지한 조회,
결과를 자주 수집하지 못한 신호, 복구 검증에 실패한 단일 조치를 구분해 가중치를 조정한다.
학습 전후의 순서를 비교하려면 검토 이력을 기준일 전후로 분리한다.
아래 명령은 `scope`, `training`, `holdout`이 있는 JSON 파일을 읽는다.
각 평가 사례의 `catalog`에는 당시 조회할 수 있던 항목만 넣는다.

```powershell
$env:PYTHONPATH = 'src'
python -m incident_platform.evaluate_review_priority cases.json --cutoff 2026-12-01T00:00:00Z --as-of 2026-12-31T00:00:00Z
```

### 로그와 트레이스 직접 조회

[설정 예시](../../config/examples/deep-probes.json)의 `deep_probes`를 기존 조사 JSON에
추가하고 `enabled`를 켠다. 조회 대상 서비스와 환경은 기존 설정과 일치해야 한다.
`.env`에 필요한 주소만 `RCA_DEEP_LOKI_URL`, `RCA_DEEP_TEMPO_URL`로 지정한다.
워커는 `tenant`를 `X-Scope-OrgID`로 보낸다. 이 헤더는 테넌트를 구분한다.
별도 인증이 필요하면 인증을 처리하는 내부 프록시를 사용한다. URL에 자격 증명을 넣지 않는다.

- Loki 스트림에는 `cluster_id`, `namespace`, `environment`, `service` 라벨이 필요하다.
  JSON 로그의 `path`와 `outcome`(`ok`, `error`), `exception`, `frame`을 허용 목록과 대조한다.
  로그 건수는 요청당 로그가 여러 개일 때 실제 요청 수와 다를 수 있다.
- Tempo는 리소스의 `k8s.cluster.name`, `k8s.namespace.name`, `deployment.environment.name`,
  `service.name`을 확인하고 등록한 span 이름별 지연 시간을 비교한다.
- 조사 구간은 30초부터 1시간까지다. 직전의 같은 길이 구간을 기준으로 삼는다.
  조사 결과에는 별칭과 집계값을 남긴다. 조회 한도에 걸려 자료가 불완전하면 정상으로 간주하지 않는다.

### 같은 경로에서 정상 요청과 장애 요청 비교하기

주문 API가 느려졌을 때 결제 호출을 기다린 시간과 주문 서비스 자체에서 쓴 시간을
구분하려면 `multi_service.enabled`와 `deep_probes.enabled`를 켠다.
진입 서비스의 `deep_probes.services` 설정에 `path`로 허용할 HTTP 경로 템플릿과
별칭을 등록하고 `RCA_DEEP_TEMPO_URL`을 설정한다. 기존 `investigation` 안에 다음을 추가한다.

```json
{
  "differential": {
    "enabled": true,
    "max_traces": 16,
    "latency_threshold_ms": 250,
    "cost_per_request": 0.1
  }
}
```

오류율 알림은 같은 경로의 성공 요청과 실패 요청을 비교한다. 지연 알림은 성공한 요청만
대상으로 위 예시에서는 250ms 미만과 250ms 이상을 비교한다. 서비스별로 두 집단에
각각 최소 5건이 필요하고, 각 집단에서 해당 값을 측정한 요청이 80% 이상이어야 한다.
하위 호출이 겹치는 구간은 한 번만 빼고, 같은 서비스가 반복 호출되면 가장 긴 자체 처리
시간을 사용한다. 수집한 요청 원문은 추가 조사 결과에 저장하지 않는다.

오류율 차이가 20%p 이상이거나 자체 처리 시간 중앙값 차이가 5ms 이상이면서 기준값의
25% 이상이면 순위 조정에 쓸 수 있다. 표본을 갖춘 경로끼리 방향이 다르면 그 신호로
순위를 조정하지 않는다. 이 기준은 조사 순서를 정하는 데 쓰며 원인을 확정하지 않는다.

최대 두 번 검색하고 트레이스를 최대 16건 조회한다. `priority.max_total_cost`를 적용할
때는 `cost_per_request`가 필요하다. 위 예시에서는 최대 1.8의 예산이 있어야 수집을
시작한다. 실패한 HTTP 요청도 비용에 포함하며, 남은 예산은 일반 조회에 배분한다.
수집에 실패하거나 표본이 부족하면 기존 교차 조사 순위를 유지한다.

#### 경로별 기준선과 요청 특성 비교

평소에도 오래 걸리는 경로는 과거 성공 요청의 p95를 기준으로 비교할 수 있다.
기존 `investigation.differential`에 아래 두 항목을 추가한다.

```json
{
  "route_baselines": {
    "enabled": true,
    "artifact_path": "/data/checkout-baseline.json",
    "min_samples": 20,
    "max_age_hours": 168
  },
  "segments": { "enabled": true }
}
```

이력 파일에는 요청마다 한 줄씩 아래와 같은 JSON을 넣는다. `route`에는 수집기에 등록한
경로 별칭을 쓴다. 요청 인자와 고객 식별자는 넣지 않는다.

```json
{"scope":{"environment":"lab","cluster_id":"local","namespace":"shop","service":"checkout"},"timestamp":"2026-12-07T09:05:00Z","route":"order","outcome":"ok","duration_ms":185,"status_code":200,"cache_status":"hit","spans":[{"service":"db"}]}
```

저장소 루트에서 실행하고 출력 파일을 워커의 `artifact_path`에 읽기 전용으로 연결한다.
이미 장애로 확인한 구간은 `--exclude`로 제외한다. 여러 구간을 지정할 수 있다.

```powershell
$env:PYTHONPATH = 'src'
python tools/build_route_baselines.py --input history.jsonl --output checkout-baseline.json --environment lab --cluster-id local --namespace shop --service checkout --start 2026-12-01T00:00:00Z --end 2026-12-29T00:00:00Z --exclude 2026-12-07T12:00:00Z 2026-12-07T13:00:00Z
```

조사 시작 시각과 같은 UTC 요일·시간대의 표본을 사용한다. 범위가 다르거나 오래됐거나
표본이 부족한 경로는 설정한 고정 임계값을 쓴다. 동적 기준선을 사용해도 고정 목표와의
비교는 별도로 남긴다. 표본으로 뽑은 트레이스만으로 전체 요청의 목표 달성률을 계산할 수는 없다.

주기적으로 기준선을 다시 만들려면 위 명령의 `--start`와 `--end` 대신
`--refresh-days 28`을 지정한다. 실행할 때마다 마지막 UTC 정각 전 28일을 집계한다.
실행 주기는 운영 환경의 스케줄러에서 설정한다. 과거 행의 `requests_per_second`와
현재 `route_baselines.route_rps`의 경로별 초당 요청 수가 있으면 1, 10, 100을
경계로 같은 트래픽 구간을 먼저 찾는다. 표본이 적으면 해당 시간대 전체를 사용한다.

`segments`를 켜면 같은 경로에서 버전, 리전, DB 인스턴스, 외부 의존성, 캐시 적중 여부,
DB 호출 횟수에 따라 오류나 지연이 집중되는지 비교한다. 각 집단에 최소 5건이 필요하다.
여러 특성을 동시에 검사할 때는 Fisher 정확 검정에 Holm 보정을 적용한다.
범주 이름은 한 번의 수집 안에서만 유효한 그룹 번호로 바뀐다. 연관성이 강해도
추가 조사 후보로만 사용한다.

#### 모델과 관측 근거가 다를 때

모델 플래너가 제안한 등록 가설이 엔진의 선두 가설과 다르면 기존 예산 안에서
최대 4개의 추가 조회를 시도한다. 모델 쪽으로 판단을 바꾸려면 새 증거가 모델의
가설을 지지하고 기존 선두 후보를 반박해야 한다. 충돌을 풀지 못하면
`model_crosscheck.decision`에 `hold`를 남긴다. 두 판단이 일치해도 신뢰도를 올리지 않는다.

### 배포와 함수 변경 대조

[코드 대조 예시](../../config/examples/code-correlation.json)의 `code_correlation`을
기존 설정에 추가한다. `enabled`를 켜고 관측 대상 별칭과 파일, 함수 이름을 연결한다.
`.env`의 `KRCA_CHECKOUT_GIT_DIR`에 두 배포 커밋을 모두 보유한 로컬 저장소 루트를 지정한 뒤
`docker compose -f compose.yaml -f compose.code-correlation.yaml up -d --build`로 시작한다.
두 워커에 해당 저장소가 읽기 전용으로 연결된다.

`lookback_seconds`는 조사 시작 전 배포를 얼마나 거슬러 찾을지 정한다.
기본값은 0초, 예시는 30분, 상한은 24시간이다. 관측 구간은 늘어나지 않는다.
배포 전후 SHA와 변경 줄이 관측된 함수에 겹쳐도 해당 배포를 장애 원인으로 확정하지 않는다.

실행 기록을 함께 비교하려면 서비스 설정에 `"runtime_metadata_env": "KRCA_CHECKOUT_METADATA"`를
추가하고 워커 환경변수에 UTF-8 JSON 배열 파일의 절대 경로를 지정한다.
최대 256건, 256 KiB까지 허용한다. 환경·클러스터·네임스페이스·서비스와
`at`, `evidence_id`, `subject`가 기존 관측과 일치해야 한다.
`functions`에 등록한 파일과 함수, `operations` 목록에 있는 연산만 사용한다.

```json
[{"environment":"lab","cluster_id":"local","namespace":"shop","service":"checkout","at":"2026-12-01T10:00:00Z","evidence_id":"span-1","subject":"runtime","trace_operation":"checkout.place","stack_frame":{"file":"orders.py","function":"place_order"},"sql_call_counts":{"calls":6,"requests":2,"baseline_calls":2,"baseline_requests":2}}]
```

같은 연산의 요청당 SQL 호출 수가 늘고 변경된 Python 반복문과 실행 기록이 겹치면
`n-plus-one-loop` 가설을 제시한다. 설정과 기능 플래그는 `revisions`에 등록한
키의 변경 기록과 이후 실행 버전을 대조한다. 원본 SQL이나 설정값을 넣지 말고
리비전 ID만 제공한다. GitHub와 GitLab 저장소는 로컬에 있는 커밋을 사용한다.

### 수집 가능한 증거 확인

장애 시간과 서비스 이름을 지정하면 현재 설정에서 조사 구간과 기준 구간을 모두
읽을 수 있는 Prometheus 신호를 확인할 수 있다. 아래 시간은 실제 장애 시간으로 바꾼다.

```sh
agent-rca evidence-catalog --service app-server --start 2026-01-01T00:00:00Z --end 2026-01-01T00:01:00Z --metadata-candidates --metric-prefix http_ --json
```

`--metadata-candidates`와 `--metric-prefix`를 함께 지정하면 범위에 맞는 일반 지표
이름도 조회한다. 이 목록에 나타나도 자동으로 수집을 허용하지 않는다. Loki와 Tempo는
설정에 등록한 별칭만 표시한다. 명령은 설정 파일을 변경하지 않는다.

조사 설정에 `"discovery": {"enabled": true, "signal_prefixes": ["custom_"]}`를
지정하면 워커가 조사할 때마다 해당 접두사에 맞는 새 기록 지표도 찾는다.
예를 들어 `rca_investigation_custom_jobs`는 `signal="custom_jobs"`와 범위 및
대상 레이블을 갖춰야 한다. 접두사로 허용하는 이름에는 개인정보를 넣지 않는다.
새 지표가 조사 후보에 들어가도 그 자체로 원인을 확정하지 않는다.

### 장애 증거 표본 조회

기본값은 `RCA_EVIDENCE_DETAILS=0`이다. 독립 실행 환경의 `.env`에서 값을 `1`로
바꾸고 조사 워커를 다시 생성하면 이후 조사부터 관측값별로 허용한 속성과
장애 구간 표본을 최대 3개까지 조사 이력에 함께 저장한다. 기존 이력은 바뀌지 않는다.
로그 전문, 임의 메시지와 스택은 저장하지 않는다. 표본에는 추적 ID가 포함될 수 있다.

MCP에서 `get_incident_investigation`에 `incident_id`를 전달하고, 관측값에
`raw_ref`가 있으면 같은 도구에 두 값을 함께 전달한다. 이 참조로 볼 수 있는 범위는
해당 조사에 저장한 표본까지다. 원격 MCP는 해당 도구를 허용한 정책에
`"allow_investigation_detail": true`도 지정해야 상세 정보를 제공한다.

### 미등록 원인 조사

[캐시 장애 예시](../../config/examples/open-investigation.json)처럼 `open_signals`에
서비스별로 조회할 신호와 모델에 공개할 이름(`alias`)을 적는다. `metric`, `log`, `trace`는
각각 지표, 로그 집계, 트레이스 집계를 뜻한다. 세 종류 모두 Prometheus에 미리 만든
`rca_investigation_<signal>` 시계열을 사용한다. 로그 본문이나 개별 span은 읽지 않는다.
공개 이름에는 고객명, 요청 인자, 내부 주소를 넣지 않는다.

캐시 적중률처럼 하락이 문제인 신호에는 `"aggregation": "min"`을 지정한다.
예를 들어 평소 최솟값이 95%이고 장애 중 25%까지 떨어졌다가 99%로 회복했다면,
워커는 두 구간의 최솟값 95%와 25%를 비교하고 25%가 관측된 시각을 남긴다.
지연 시간처럼 상승이 문제인 신호는 기본값 `"max"`를 사용한다.
30초 간격으로 조회하므로 표본 사이에 발생한 변화는 놓칠 수 있다.

`discovery.enabled`를 켜면 워커가 조사 구간 종료 시점에 해당 서비스의 허용된 신호를
탐색한다. `services`에 명시한 항목을 먼저 넣고 자동으로 찾은 항목을 더해 최대 12개까지
후보로 삼는다. 탐색에 실패해도 명시한 항목은 유지된다. 실제 조회 예산은 기본 8개다.

예를 들어 모델이 캐시 키 동시 만료를 의심하면 조회 전에 만료 건수 증가와 적중률 하락을
지지 조건으로, 요청량 급증을 대안 설명으로 정할 수 있다. 독립된 두 계측에서 변화가
관측되고 별도 출처에서 반증 검사까지 마쳐야 최대 `likely`가 된다. 이 예에서 요청량이
급증했다면 제안한 패턴을 기각한다. 캐시 장애 자체가 없었다는 뜻은 아니다.

모델을 끈 경우에도 이전 조사 계획을 재검사할 수 있다. 같은 범위와 증상에서 승인된
Incident Memory의 제목 또는 `confirmed_cause`가 가설명과 일치하고 결과가 `resolved`이며,
복구 검사까지 `RECOVERED`로 끝난 사례만 대상이다. 기각되거나 판단할 수 없었던 가설은
제외한다. 현재 허용된 항목으로 실행할 수 있는 계획만 다시 쓰며 판정은 새 관측값으로 계산한다.

## 복구 조치 후 SLI 확인

오류율과 p95 지연을 정의한 v1.1 서비스 어댑터에서 사용한다. 기본값은 꺼짐이다.
`.env`에 `AGENT_RCA_RECOVERY_VERIFICATION_ENABLED=true`를 설정하고
`docker compose up -d --build incident-worker`로 반영한다. pgvector 구성에서는
아래 과거 장애 검색 절에 나온 두 Compose 파일을 함께 지정한다.

이미 수행한 조치만 기록한다. `INCIDENT_ID`는 기존 장애 ID, `ACTOR`는 수행자,
`ACTED_AT`은 시간대를 포함한 실제 조치 시각(예: `2026-12-01T18:20:00+09:00`)이다.
시각은 알림 시작 이후여야 한다. 명령은 서비스를 변경하지 않는다.

```bash
docker compose exec -T incident-worker python tools/manage_recovery_actions.py record "$INCIDENT_ID" \
  --at "$ACTED_AT" --by "$ACTOR" --action "직전 버전으로 롤백"
docker compose exec -T incident-worker python tools/manage_recovery_actions.py show "$INCIDENT_ID"
```

워커는 새 장애 처리를 우선하고, 여유가 생기면 알림에 연결된 진입 API를 조회한다.
조치 직후에는 `onset_lead_seconds`와 쿼리의 가장 긴 범위 중 큰 값만큼 기다린다.
Recording rule 내부의 범위도 `onset_lead_seconds`에 반영한다.
예시 어댑터라면 5분을 제외한 뒤 10분을 관측하고 수집 지연 1분을 더 기다리므로
첫 결과는 빨라도 조치 후 약 16분 뒤에 나온다.

`show`의 `verification.checks`에 구간별 결과가 쌓인다. 최종 판정은
`verification.state`가 `COMPLETED`일 때 `verification.verdict`에서 확인한다.

| 판정 | 의미 |
|---|---|
| `RECOVERED` | 충분한 트래픽과 표본에서 오류율과 p95가 모두 기준 구간 대비 악화 임계값 미만이다. |
| `NOT_RECOVERED` | 하나 이상의 지표에서 지속적인 악화가 관측 구간 끝까지 이어졌다. |
| `INSUFFICIENT_DATA` | 트래픽 부족, 지표 누락, 불안정한 변화 등으로 판단할 수 없다. 구간별 사유 코드를 확인한다. |

기본 검사 구간은 600초(`AGENT_RCA_RECOVERY_STABLE_SECONDS`), 대기 구간을 제외한
관측 한도는 3600초(`AGENT_RCA_RECOVERY_MAX_SECONDS`)다. 다음 조치가 있으면 그 시각까지의
완전한 구간만 사용한다. 복구 판정은 해당 구간에만 유효하며 SLO 충족이나 조치의
인과관계를 보증하지 않는다. 복구 판정 이후의 재발은 이 검사에서 추적하지 않는다.

두 SLI가 정상으로 보이면 구간 종료 시점에 요청이 계속 들어왔는지 한 번 더 확인한다.
2분 평균 요청률은 요청이 끊긴 뒤에도 양수일 수 있기 때문이다. 기본 어댑터는
원본 카운터의 최근 45초를 확인한다. 표본이 부족할 때는 최근 30초 안에 표본이 있는
경우에만 60초 구간을 사용한다. 증가량이 0이면 `TRAFFIC_LOST_BEFORE_END`,
최근 요청을 확인할 수 없으면 `RECENT_TRAFFIC_UNCONFIRMED`로 기록하며 두 경우 모두
`INSUFFICIENT_DATA`로 판정한다.

수집 간격이 30초를 넘거나 `qps`에 recording rule, offset, 하위 쿼리를 사용하면
[어댑터 예시](../../config/examples/standalone-adapter.yaml)의 `prometheus.queries.recent_traffic`을
직접 지정한다. 동일한 서비스와 API의 최근 요청 증가를 확인할 수 있는 짧은 구간을 쓴다.
기존 2분 평균을 그대로 쓰면 중단을 놓칠 수 있다. 기본 설정도 수집 시각에 따라 짧은 중단을
놓치거나 드문 요청을 관측하지 못할 수 있다. Docker가 있으면 저장소 루트에서
`make test-recovery-prometheus`로 합성 데이터에 대한 판정을 재현할 수 있다.

잘못 기록한 조치는 `show`에서 확인한 `ACTION_ID`로 철회한다. `export`는 철회하지 않은
조치만 [과거 장애 사례](../../knowledge/README.md)의 `actions` 초안으로 출력한다.
운영자가 검토 후 각 `result`를 `succeeded`, `partial`, `failed` 중 하나로 채워서 등록한다.

```bash
docker compose exec -T incident-worker python tools/manage_recovery_actions.py retract "$ACTION_ID" \
  --by "$ACTOR" --reason "시각 입력 오류"
docker compose exec -T incident-worker python tools/manage_recovery_actions.py export "$INCIDENT_ID"
```

## 과거 장애 검색

`.env`에 `AGENT_RCA_INCIDENT_MEMORY_ENABLED=true`를 설정한다.
기본 키워드 검색에는 Ollama와 pgvector가 필요 없다. 하이브리드 검색에는
`AGENT_RCA_KNOWLEDGE_RETRIEVAL=hybrid`를 추가하고 아래 순서로 실행한다.
기존 DB에서 이미지를 교체할 때는 먼저 백업한다.

```bash
ollama pull qwen3-embedding:0.6b
docker compose -f compose.yaml -f compose.pgvector.yaml up -d --build --wait
docker compose exec -T agent-worker python tools/manage_incident_memory.py record - < case.json
docker compose exec -T agent-worker python tools/sync_knowledge_vectors.py --source all
```

`case.json`은 [사례 등록 안내](../../knowledge/README.md)에 따라 준비한다.
컨테이너에서 호스트의 Ollama에 연결할 수 있어야 한다. 연결에 실패하면
동기화 명령은 오류를 반환하고 워커는 키워드 검색을 사용한다. 이후에도
서비스를 다시 만들 때는 두 Compose 파일을 함께 지정한다.

## 로컬 MCP 연결

로컬에서 프로세스를 실행할 수 있는 MCP 클라이언트로 장애를 조회한다.
클라이언트가 Go 서버를 시작하고 표준 입출력(stdio)으로 통신한다.
서버는 Compose 내부의 Viewer API만 호출하며 별도 포트를 열지 않는다.
기존 Python 워커가 분석을 담당한다.

앞에서 `.env`를 설정한 뒤 `platform/standalone`에서 실행한다.

```bash
docker compose up -d --wait viewer-api
docker compose --profile mcp build mcp
```

이미 전체 서비스를 실행했다면 두 번째 명령만 필요하다. Viewer API만 시작하면 저장된
기록을 읽을 수 있다. 새 알림을 분석하려면 위 실행 절차대로 워커도 실행한다.

`mcpServers` 형식을 쓰는 클라이언트의 설정 예시다. 아래 경로를 이 저장소의
`compose.yaml` 절대 경로로 바꾼다. Windows에서도 `C:/Github/agent-RCA/platform/standalone/compose.yaml`
처럼 쓸 수 있다.

```json
{
  "mcpServers": {
    "agent-rca": {
      "command": "docker",
      "args": [
        "compose", "-f", "/path/to/agent-RCA/platform/standalone/compose.yaml",
        "--profile", "mcp", "run", "--rm", "-T", "--no-deps", "mcp"
      ]
    }
  }
}
```

클라이언트를 다시 연결하고 “최근 장애 목록을 보고 첫 번째 장애의 상세 정보와
분석 진행 상태를 확인해 줘”라고 요청한다. `list_incidents`로 받은 ID를
`get_incident`, `get_incident_work`에 사용한다. 아직 알림이 없으면 목록이 비어 있다.
분석 재실행이나 서비스 변경 도구는 제공하지 않는다.

Viewer 토큰은 Compose가 `.env`에서 읽으므로 클라이언트 설정에 복사하지 않는다.
MCP는 공백 없는 ASCII 문자 16자 이상의 `VIEWER_BEARER_TOKEN`을 요구한다.
연결한 클라이언트는 이 토큰으로 조회 가능한 장애 기록을 읽을 수 있다.
외부 모델로 장애 정보가 전송될 수 있으므로 해당 데이터를 처리해도 되는 클라이언트에만 연결한다.

상세 응답은 최대 8 MiB다. 클라이언트가 긴 결과를 생략하면 Viewer에서 해당 장애를 확인한다.
Go 모듈을 변경했다면 저장소의 `mcp` 디렉터리에서 Go 1.27로 `go vet ./...`와
`go test -race ./...`를 실행한 뒤 이미지를 다시 빌드하고 클라이언트를 재연결한다.

## MCP로 장애 조사하기

예를 들어 결제 지연 알림을 받으면 먼저 장애 시각과 영향을 받은 서비스를 확인한다.
그 시각에 관측된 호출 경로를 평소와 비교하고, 비슷한 장애가 있었는지 찾는다.
조치 이후에는 새 요청이 들어오는 상태에서 응답 시간이 정상으로 돌아왔는지 확인한다.

| 확인할 내용 | 도구 | 입력 |
|---|---|---|
| 최근 장애 목록 | `list_incidents` | 필요하면 상태, 심각도, 네임스페이스 등으로 필터 |
| 이번 장애의 증거와 보고서 | `get_incident` | `incident_id` |
| 조사 진행 상황 | `get_incident_work` | `incident_id` |
| 검토를 마친 과거 장애 | `search_incident_memory` | `cluster_id`, `namespace`, `service`, `query`, 선택 사항 `limit` |
| 특정 시점의 호출 경로 | `get_discovery_graph` | `environment`, `cluster_id`, `namespace`, `as_of`, 선택 사항 `service` |
| 두 시점 사이에 달라진 경로 | `diff_discovery_graph` | 같은 환경 정보와 `start`, `end`, 선택 사항 `service` |
| 조치 이력과 복구 판정 | `get_recovery_verification` | `incident_id` |

시각은 `2026-12-30T16:34:00Z`처럼 시간대를 포함한 RFC 3339 형식으로 전달한다.
그래프를 조회할 때는 수집기에 지정한 환경, 클러스터, 네임스페이스를 사용한다.
같은 이름의 서비스가 여러 환경에 있다면 장애가 발생한 환경을 먼저 확인한다.

과거에 비슷한 증상이 있었다는 사실만으로 이번 장애의 원인을 확정할 수 없다.
호출 기록도 샘플링이나 수집 중단으로 빠질 수 있다. 복구 결과가 비어 있으면
조치가 기록됐는지, 복구 검증을 켰는지부터 확인한다.

### 검색 비용과 복구 조치 비교

과거 장애 검색은 기본적으로 PostgreSQL GIN 인덱스로 후보를 찾고 부분 문자열을 확인한다.
흔한 단어는 여전히 많은 행을 읽을 수 있다. 기존 데이터가 많으면 015 마이그레이션의
테이블 재작성과 인덱스 생성 시간, 여유 디스크를 먼저 확인한다.
`VIEWER_MEMORY_SEARCH_MODE=ollama-pgvector`를 켜면 상위 후보 최대 15건을
로컬 Ollama로 다시 정렬한다. 벡터 검색이 불가능하면 키워드 순서를 유지한다.

아래 명령은 저장된 장애의 그룹과 과거 복구 결과를 조회한다.

```sh
docker compose exec agent-worker python tools/incident_groups.py --incident-id "$INCIDENT_ID"
docker compose exec agent-worker python tools/recommend_recovery.py "$INCIDENT_ID" --limit 10
```

복구 추천에 `--recent-days 30`을 추가하면 최근 30일에 발생한 장애만 순위에 반영한다.
`--architecture-changed-at 2026-12-01T00:00:00+09:00`도 지정하면 두 기준 중 더 늦은
시점부터 집계한다. 전체 이력의 통계는 그대로 표시하고 순위에 쓰인 통계는 `ranking`에
따로 담는다. 결과가 확인된 장애가 3건 이상이고 한 번 이상 정상화된 조치에만 순위를 매긴다.
최근 기간을 지정했을 때 실패가 두 번 이상 확인된 조치는 다른 적격 조치보다 뒤에 표시한다.
확인되지 않은 결과는 실패로 세지 않는다.

복구 추천은 같은 서비스의 승인 사례에서 조치 이후 정상화가 관측된 비율을 사용한다.
판정 가능한 독립 사례가 3건 이상이고 정상화 관측이 있어야 순위를 매긴다.
조치가 겹쳐 효과를 구분하기 어려운 사례는 미확인으로 남긴다. 명령은 조치를 실행하지 않는다.

## 팀용 MCP 연결

팀원마다 조회할 서비스나 도구가 다르면 [권한 정책 설정](../../mcp/SCOPED_HTTP.md)을 따른다.
`MCP_HTTP_AUTH_MODE=policy`에서는 토큰마다 환경·클러스터·네임스페이스와 허용할 서비스·도구를 지정한다.
환경과 클러스터 정보가 없는 장애 기록도 있으므로 접근 범위별로 전용 Viewer를 분리해야 한다.
호출 관계는 양쪽 서비스가 모두 허용될 때만 표시한다. 정책 변경과 토큰 폐기는 MCP를 재시작하면 적용된다.

### 동일한 권한으로 공유할 때

같은 장애 기록을 읽어도 되는 팀에서만 공유한다. 팀원별 토큰은 개별 폐기를 위한 것이며
모두 같은 Viewer 권한을 갖는다. 검색 범위를 지정하는 인자는 접근 권한을 제한하지 않는다.

1. 저장소 밖의 파일에 팀원마다 `openssl rand -hex 32`로 생성한 토큰을 한 줄씩 넣는다.
   중복 없이 최대 128개까지 등록한다. Viewer 토큰을 재사용하지 않는다.
2. 컨테이너 UID 65532가 읽을 수 있게 파일 권한을 설정한다. `.env`의
   `MCP_HTTP_TOKENS_FILE`에 호스트 쪽 절대 경로를 지정한다.
3. 아래 명령으로 실행한다. 기존 로컬 stdio 설정은 유지할 수 있다.

```sh
docker compose -f compose.yaml -f compose.mcp-remote.yaml up -d --build --force-recreate mcp-remote
```

기본 주소는 `http://127.0.0.1:8090/mcp`다. 팀원은 같은 포트로 사설 터널을 연결하거나,
운영자가 원래 Host를 유지하는 HTTPS 역방향 프록시를 구성한다. 프록시를 쓸 때는
`MCP_HTTP_ORIGIN=https://rca.example.org`처럼 경로와 끝 슬래시를 제외한 주소를 지정하고
서비스를 다시 생성한다. 클라이언트에서 Streamable HTTP 주소에 `/mcp`를 붙이고
`Authorization: Bearer <개인 토큰>` 헤더를 설정한다. 토큰을 폐기할 때는 해당 줄을
지우고 위 명령으로 서비스를 다시 생성한다.

## 운영자 검토를 후보 순위에 반영하기

### 기존 장애로 순위 다시 평가하기

데이터베이스 연결 환경 변수를 설정하고 저장소 루트에서 실행한다.
아래 예시는 실험 데이터만 있는 범위를 운영자가 확인한 경우다.
`--cohort`는 데이터의 성격을 직접 명시하는 값이므로 운영 장애가 섞인 구간은 따로 나눈다.

```bash
PYTHONPATH=src python tools/replay_incidents.py --cluster lab --namespace shop \
  --cohort experiment --since 2026-12-01T00:00:00Z --until 2026-12-08T00:00:00Z --limit 100
```

한 번에 최대 90일, 500건까지 조회한다. 당시 저장한 관측값으로 현재 순위를 다시 계산해
기존 보고서와 비교한다. 모델 호출이나 보고서 수정은 없다. 철회하지 않은 최신 피드백은
채점에만 쓴다. 단독 1위가 없는 사례는 판단을 유보하므로 적중률과 함께 평가 건수도 확인한다.

### 연관 알림의 모델 호출 줄이기

기본값은 각 알림을 따로 분석한다. `AGENT_RCA_SKIP_RELATED_SLI_MODEL=true`를 켜면
같은 경로에서 15초 이내에 시작된 오류율과 p95 지연 알림 한 쌍이 그룹 조건을 만족하고
첫 분석이 성공했을 때 두 번째 모델 호출을 생략할 수 있다. 두 알림의 근거와 보고서는 각각 남는다.

### 피드백 설정

원인을 확인한 운영자는 보고서 ID와 실제 원인 서비스를 기록한다. 아래는 예시다.

```sh
docker compose exec agent-worker python tools/manage_feedback.py record REPORT_ID --service catalog --by oncall --reason '롤백 후 지연 해소 확인'
```

수정할 때는 `revise`, 철회할 때는 `retract`를 사용하고 두 경우 모두
`--expected-revision`으로 현재 버전을 지정한다. 철회할 때는 `--service`를 생략한다.
MCP에서는 이 기록을 변경할 수 없다.

기본적으로 순위 보정은 꺼져 있다. `.env`에 `AGENT_RCA_FEEDBACK_ENABLED=1`을 설정하고
분석 워커를 다시 생성하면 같은 클러스터·네임스페이스·알림 서비스·알림 이름·증상·산정 방식의
이전 검토 내역을 사용한다. 최근 90일에 비교 가능한 검토가 5건 이상이고 그중 80% 이상에서
아래 후보가 원인으로 확인됐을 때 인접한 한 쌍의 순위를 한 번 바꾼다. 동점은 유지한다.
보고서에서 기존 순위와 보정 근거를 확인할 수 있다. 원인 확정에 필요한 증거 기준은 그대로다.

## 장애 전파와 배포 이력 확인

SLI 보고서에 `sli_assessment.propagation`이 있으면 호출 방향과 증상이 시작된 순서를
함께 확인한다. 예를 들어 주문 서비스가 결제 서비스를 호출하고 결제 쪽에서 90초 먼저
지연이 시작됐다면 `caller_minus_callee_seconds`는 90이다. 시차가 관측 오차 범위 안에
있으면 선후 관계를 유보한다. 경로가 분리된 후보도 공통 원인이 있을 수 있으므로
이 분석만으로 원인을 확정하지 않는다.

배포가 끝나면 CI에서 아래처럼 실제 배포 시각과 버전을 등록한다. 저장소 루트에서
`PYTHONPATH=src`와 `POSTGRES_DSN`을 설정하고 예시 값을 교체한다.
설정은 변경한 키 이름만 기록한다. 같은 배포를 재전송할 때는 ID와 내용을 유지하고,
롤백은 새 ID와 `--rollback-of`로 원래 배포를 가리킨다.

```sh
python tools/manage_deployment_changes.py register --change-id ci-123 \
  --cluster-id prod --namespace shop --service checkout \
  --deployed-at 2026-12-31T01:00:00Z --version v1.2.3 \
  --git-commit "$DEPLOYED_COMMIT_SHA" --config-key TIMEOUT
python tools/manage_deployment_changes.py correlate "$INCIDENT_ID" --related-service payments
```

조회에는 알림의 `cluster_id`와 장애의 네임스페이스가 쓰인다. 추가 서비스는
`--related-service`로 지정한다. 등록되지 않은 배포는 조회할 수 없다.
과거 시점에 알 수 있었던 변경만 확인하려면 `--as-of`에 RFC 3339 시각을 지정한다.

## 배포 전 변경 사항 검토

[변경 예시](../../contracts/examples/change-risk.example.json)의 환경, 서비스, 작업 이름과
변경 요약을 실제 배포에 맞게 채운다. 예를 들어 DB 연결 풀을 줄이기 전에 같은 서비스에서
연결 부족으로 지연이 발생한 적이 있는지, 어느 호출자가 영향을 받을 수 있는지 확인한다.
저장소 루트에서 읽기 전용으로 접근 가능한 DB의 `POSTGRES_DSN`을 환경에 설정하고 실행한다.

```sh
PYTHONPATH=src python tools/check_change_risk.py contracts/examples/change-risk.example.json
```

호출 경로는 환경·클러스터·네임스페이스별로 구분한다. 과거 장애는 클러스터·네임스페이스와
서비스가 같은 승인 기록에서 검색한다. 여러 환경의 장애 기록을 분리하려면 환경마다
다른 클러스터 ID나 네임스페이스를 사용한다.

기본 실행은 검토할 사항을 JSON으로 출력한다. `no_signal_found`는 조회한 자료에서
관련 신호를 찾지 못했다는 뜻이다. 배포 여부를 결정하기 전에 `evidence_gaps`도 확인한다.
CI에서 `--fail-on-risk`를 쓰면 검토 권장 시 종료 코드 3을, `--fail-on-incomplete`를
쓰면 근거 부족 시 4를 반환한다. 입력이나 DB 오류의 종료 코드는 2다.
