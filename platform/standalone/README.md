# Standalone Runtime

Kubernetes 없이 Docker Compose로 Agent-RCA를 한 PC에서 실행한다. 대상 서비스도 Kubernetes에
있을 필요가 없다. PC나 VM의 프로세스처럼 Prometheus에 지표를 보내는 서비스면 된다.

```text
대상 서비스 → Prometheus → Alertmanager → incident-webhook
                  ↑                            ↓
                  └── incident-worker → agent-worker → viewer
```

Prometheus와 Alertmanager는 이 구성에 들어 있지 않다. 대상 서비스 쪽에 이미 있는 것을 쓴다.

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

## 지표와 Alert 준비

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
