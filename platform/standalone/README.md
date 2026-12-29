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
