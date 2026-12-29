# Service Adapter Onboarding

서비스 어댑터는 `INCIDENT_WORKER_KRCA_CONFIG`가 가리키는 YAML 하나다. 코드나 별도
pipeline을 추가하지 않고, 사용자가 겪는 오류율·p95 latency Alert를 해당 서비스의
Prometheus metric과 호출 경로에 연결한다. [bookstore-adapter.yaml](bookstore-adapter.yaml)과
[bookstore-alerts.yaml](bookstore-alerts.yaml)을 복사해 시작한다. 대상이 Kubernetes에 없으면
[standalone-adapter.yaml](standalone-adapter.yaml)을 복사하고
[Standalone Runtime](../../platform/standalone/README.md)의 순서를 따른다. 아래 연결 순서의
3번부터는 Kubernetes 배포에만 해당하고, Alert 계약과 판정은 양쪽이 같다.

`schema_version: "1.1.0"`만 아래 SLI 판정을 켠다. `1.0.0`인 Online Boutique profile의
동작은 바뀌지 않는다.

## 전제 조건

- Prometheus range query API가 필요하다. 다른 metric backend는 지원하지 않는다.
- worker 하나는 cluster 하나와 namespace 하나를 담당한다. 여러 namespace는 worker를 나눈다.
- 어댑터의 `service` 이름은 Prometheus service label 값이다. Kubernetes에서는 Service 이름과도 같아야 한다.
- 각 operation은 요청 수, 실패율, p95 latency를 제공해야 한다.
- Kubernetes에서는 Loki와 Hubble endpoint 설정이 worker에 여전히 필요하다. 조회가 실패하면 Report는
  `partial`이 되지만 SLI 판정은 유지된다.
- Prometheus 조회 전체가 실패하면 판정할 근거가 없으므로 Report 없이 `FAILED`로 끝난다.
  일부 시계열만 없으면 Report에 부족한 근거로 남는다.
- 호출 관계는 자동 발견하지 않는다. `dependencies`에 적지 않은 서비스는 후보가 될 수 없다.
  서비스가 하나면 `dependencies: []`로 두며, 진입점을 자신의 기준값과만 비교한다.

## 연결 순서

1. 예제의 `cluster_id`, `namespace`, label, PromQL, `profiles`를 바꾼다. `cluster_id`와
   `namespace`는 worker의 `INCIDENT_WORKER_CLUSTER_ID`, `INCIDENT_WORKER_TARGET_NAMESPACE`와
   같아야 하며, 다르면 worker가 시작하지 않는다.
2. 설정을 검사한다.

   ```bash
   PYTHONPATH=src python -c "from pathlib import Path; from incident_platform.krca_runtime import load_krca_runtime_config as load; print(load(Path('my-adapter.yaml')).profiles)"
   ```

3. 대상 namespace에 [읽기 전용 Role과 RoleBinding](../../platform/rbac/incident-platform-readonly.yaml)을
   같은 권한으로 만든다. StateGraph reconciler의 `STATEGRAPH_TARGET_NAMESPACE`와
   `STATEGRAPH_APPLICATION_SERVICES`에도 같은 대상을 지정한다. 등록되지 않은 Service는
   Entity로 해석할 수 없다.
4. ConfigMap으로 mount하고 worker가 그 경로를 읽게 한다. 이 schema가 포함된 image라면
   다시 build할 필요가 없다.

   ```bash
   kubectl -n incident-platform create configmap my-adapter --from-file=adapter.yaml=my-adapter.yaml
   ```

   ```yaml
   # incident-worker Deployment patch
   spec:
     template:
       spec:
         containers:
           - name: worker
             env:
               - {name: INCIDENT_WORKER_KRCA_CONFIG, value: /etc/agent-rca/adapter.yaml}
               - {name: INCIDENT_WORKER_CLUSTER_ID, value: bookstore-prod}
               - {name: INCIDENT_WORKER_TARGET_NAMESPACE, value: bookstore}
             volumeMounts:
               - {name: adapter, mountPath: /etc/agent-rca, readOnly: true}
         volumes:
           - name: adapter
             configMap: {name: my-adapter}
   ```

   설정은 시작할 때 한 번 읽으므로 ConfigMap을 바꾸면 worker를 재시작한다.
5. Alert rule을 배포하고 Alertmanager가 `rca_enabled="true"` Alert를 Incident webhook으로
   보내게 한다.

## Alert 계약

| Label | 조건 |
|---|---|
| `alertname` | profile의 `alert_bindings`에 등록된 이름. 어떤 SLI의 장애인지 결정한다 |
| `krca_profile` | 사용할 `profile_id` |
| `namespace`, `service` | 어댑터 namespace, `alerting_api.service`와 일치 |
| `operation` | `alerting_api.operation`과 일치 |
| `cluster_id` | 선택. 있으면 어댑터와 일치해야 한다 |
| `severity` | `info`, `warning`, `critical` 중 하나 |
| `agent_rca_enabled` | `"true"`여야 Agent worker가 Report를 만든다 |

`pod`, `deployment`, `statefulset`, `daemonset` label은 붙이지 않는다. 이 label이 있으면
Incident 대상이 Service가 아니게 된다. 등록되지 않은 `krca_profile`이거나 위 조건이 하나라도
어긋나면 telemetry를 조회하지 않고 Incident를 `FAILED`로 끝낸다. `krca_profile`이 없으면
SLI 판정 없이 기존 Service 수집만 한다.

## 판정과 Report

[KRCA contract](../../contracts/krca-drilldown.md#user-facing-sli-assessment)가 계산 규칙을
정의한다. Report의 `sli_assessment`와 1순위 가설에 영향받은 진입점, 기준값과 장애값,
traffic, 표본 coverage, hop별 비교, Evidence ID, 부족한 근거가 남는다. 의심 서비스 순위는
`fault_localization`에 `sli-association` 방식으로 들어가 Viewer의 `어디를 볼 것인가`에 표시된다.

| `outcome` | 의미 |
|---|---|
| `ASSOCIATED_HOP` | 진입점 악화와 함께 움직인 가장 깊은 hop이 하나의 서비스로 모임 |
| `TIED_HOPS` | 여러 서비스가 비슷하게 연관되어 하나를 고르지 않음 |
| `NO_ASSOCIATED_HOP` | 진입점 악화는 확인됐지만 연관된 하위 hop이 없음. `dependencies`가 비어 있으면 악화 시 항상 이 결과다 |
| `NO_SLI_REGRESSION` | 수집한 telemetry에서 지속된 악화를 확인하지 못함 |
| `INSUFFICIENT_TELEMETRY` | 기준 구간, 표본 또는 traffic이 부족해 비교하지 못함 |

모든 결과는 통계적 연관성이며 `root_cause`를 설정하지 않는다. 확정 원인은 기존
OOMKilled, image pull failure, missing ConfigMap 증명 조건을 만족할 때만 기록된다.

모델 호출이 실패하거나 초안이 거부되어도 SLI Evidence가 있으면 규칙 기반 Report를 저장한다.
모델을 쓰지 않으려면 Agent worker에 `AGENT_RCA_MODEL_ENABLED=false`를 설정한다. 이때
`ANTHROPIC_API_KEY`는 필요 없고 모든 Report가 규칙 기반으로 만들어진다. Ansible로 배포할 때는
[group_vars/all.yml](../../automation/ansible/group_vars/all.yml)의
`incident_platform_agent_model_enabled`를 `false`로 바꾼다. 배포가 worker에 이 값을 설정하고
API key를 요구하지 않는다.

## 상태 지표와 log

두 항목은 선택이다. 적어 두면 장애 전 기준 구간과 비교해, 달라진 것만 Report의 `함께 바뀐 것`에
악화 시작과의 시차와 함께 나온다. 악화보다 먼저 바뀐 것부터, 가까운 순서로 적는다. 진입점 서비스와,
KRCA가 고른 하위 서비스(최대 3개)를 비교한다. 시점만 비교하므로 원인으로 확정하지 않는다.

**`prometheus.signals`** (최대 10개)는 서비스마다 시계열 하나를 돌려주는 PromQL이다. instance가
여럿이면 `max by (namespace, service)`처럼 합친다.

| 항목 | 의미 |
|---|---|
| `direction` | 나빠지는 방향. `increase` 또는 `decrease` |
| `minimum_change`, `minimum_change_ratio` | 기준값에서 이만큼 벗어나야 변화로 본다. 둘 중 큰 쪽을 쓴다 |
| `minimum_samples` | 연속으로 벗어나야 하는 표본 수. 기본 4. 재시작처럼 한 번이면 충분한 것은 1 |

**`logs`** 는 Loki에서 횟수만 센다. log 원문은 요청하지 않으므로 Evidence, Report와 모델에 들어가지
않는다.

- `labels`는 Loki stream label의 이름이다. `service` label 값은 어댑터의 서비스 이름과 같아야 한다.
- `patterns`(1~10개)의 `match`에 맞는 줄 수를 센다. log에서 뽑아낸 문자열은 남기지 않으므로, 구분해서
  보고 싶은 오류는 각각 등록한다. Evidence에는 `match` 대신 `pattern_id`가 남는다.
- `match`는 Loki가 RE2로 판정한다. `\d \w \s \b`는 ASCII만 뜻하므로 한글이 섞인 log에는 글자를 그대로
  적는다. 문자 클래스, 그룹, 수량자, 맨 앞의 `(?i)`는 쓸 수 있고, 전후방 탐색, 역참조, `\p{...}`는
  어댑터를 읽을 때 거부한다. 반복 횟수는 `{0,99}`처럼 99까지다. 글자 그대로의 `{`는 `\{`로 적는다.
  `.*`나 `\b`처럼 글자를 하나도 읽지 않고 맞을 수 있는 `match`도 거부한다.
  구조만 보고 판단하므로, `^\b$|error`처럼 한쪽이 절대 맞을 수 없는 `match`도 함께 거부한다.
- 장애 구간에 `minimum_matches`번 이상 나오고 분당 횟수가 기준의 `minimum_rate_ratio`배 이상이면
  변화로 본다. Report의 장애 값은 늘어난 뒤부터 마지막으로 나온 때까지의 분당 횟수다.
- worker에 `LOKI_BASE_URL`이 필요하다. 인증이 필요한 Loki는 지원하지 않는다.

조회하지 못했거나 비교할 표본이 없는 항목은 정상으로 보지 않는다. 근본 원인이 확정됐는지와 관계없이
`함께 바뀐 것`의 `비교하지 못했거나 자료가 부족한 항목`에 남긴다.

## 정책 조정

`sli` 값은 초기 기본값이며 실제 장애로 보정되지 않았다. `onset_lead_seconds`는 Alert의
`for`와 `rate()` window를 더한 값 이상으로 둔다. 더 짧으면 장애 표본이 기준값에 섞인다.
`baseline_seconds + onset_lead_seconds`는 1800초를 넘을 수 없다.
