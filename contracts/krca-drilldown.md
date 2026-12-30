# KRCA-style API Drilldown Contract

이 계약은 KRCA 논문의 API-level drilldown을 이 프로젝트의 Evidence 경계에 맞게
적용한다. 논문의 production system 전체를 재현하거나 동일 정확도를 주장하지 않는다.

## 입력

각 호출 관계는 `APIEdgeSignal` 하나로 정규화한다.

```text
parent API
child API
failure-rate correlation + p-value
latency anomaly
latency fluctuation contribution
latency correlation
supporting evidence_ids
```

시계열 정렬, dynamic window, 최대 time lag와 p-value 계산은 metric feature provider의
책임이다. Core scorer는 실제 Evidence ID가 연결된 feature만 입력받으며 fixture 값을
live Prometheus 결과로 취급하지 않는다.

## 표기와 관측 구간

| 표기 | 의미 |
|---|---|
| `P` | 장애가 관측된 upstream Parent API |
| `C` | `P`가 호출하는 downstream Child API |
| `p_t`, `c_t` | 시점 `t`에서 `P`, `C`의 failure-rate 또는 latency 값 |
| `t_e` | Alert 발생 시점 |
| `t_s` | Alert 이전에 정상 상태에서 장애 상태로 전환됐다고 판단한 변곡점 |
| `tau` | downstream 신호가 upstream으로 전파되는 시차 |
| `L` | 평가할 최대 시차 |

논문은 고정된 최근 N분 전체가 아니라 `[t_s, t_e]`를 dynamic observation window로
사용한다. `t_s`는 `t_e` 이전 failure-rate 1차 차분의 부호가 마지막으로 바뀐
시점이다. `L=5`는 5초를 뜻하지 않고 metric sample interval 5개를 뜻한다.

## API edge 점수

### 식 1: 최종 전파 점수

$$
Score(P,C)=\max\left(Score_f(P,C), Score_l(P,C)\right)
$$

장애가 error 또는 latency 중 한 형태로만 강하게 나타날 수 있으므로 두 점수를
평균하지 않고 큰 값을 사용한다. 점수가 propagation threshold 이상일 때만 `C`를
의심 경로로 유지하고 `C`의 downstream을 계속 탐색한다.

### 식 2: failure-rate 점수

$$
Score_f(P,C)=
\max_{\tau \in [0,L]}
Corr\left(p[t_s,t_e], c[t_s-\tau,t_e-\tau]\right)
$$

downstream 장애가 upstream에 늦게 나타날 수 있으므로 `C`의 failure-rate 시계열을
최대 `L` sample까지 이동시키며 가장 높은 Pearson correlation을 선택한다. 논문은
`alpha=0.05` p-value 검정을 통과하지 못한 correlation을 0으로 만든다. 이 프로젝트의
Core scorer는 음의 correlation도 장애 전파 근거로 사용하지 않고 0으로 제한한다.

### 식 3: latency 점수

$$
Score_l(P,C)=w_1 A(C)+w_2 F(P,C)+w_3 C(P,C)
$$

- `A(C)`: downstream API 자체가 정상 latency baseline에서 벗어난 정도
- `F(P,C)`: downstream latency 변동이 upstream 변동에 기여할 가능성
- `C(P,C)`: 시차를 고려한 두 latency 추세의 Pearson correlation

논문의 production weight `(w_1, w_2, w_3)`는 `(0.2, 0.5, 0.3)`이다. Latency는
network jitter와 실행시간 변화의 영향을 함께 받기 때문에 correlation 하나만으로
판단하지 않는다.

### 식 4: latency anomaly degree

$$
A(C)=
\frac{1}{t_e-t_s+1}
\sum_{t=t_s}^{t_e}
\frac{|c_t-c_{base,t}|}{c_t}
$$

`C`의 현재 latency가 historical minimum baseline에서 평균적으로 얼마나 벗어났는지
측정한다. 논문의 `c_base,t`는 1시간, 1일, 1주 multi-granularity look-back으로 계산한
historical minimum latency다.

### 식 5: latency fluctuation contribution

$$
F(P,C)=
\frac{QPS_C}{QPS_P}
\cdot
\frac{\sum_{t=t_s}^{t_e}|c_t-c_{t-1}|}
{\sum_{t=t_s}^{t_e}|p_t-p_{t-1}|}
$$

첫 항은 upstream 요청 중 downstream으로 전달된 traffic 비중이고, 두 번째 항은
downstream과 upstream latency의 누적 변동량 비율이다. `C(P,C)`는 식 2와 동일한
time-lagged Pearson correlation을 latency 시계열에 적용한다.

이 식들은 인과관계를 증명하지 않는다. 높은 점수는 `C`의 변화가 `P`에 전파된
형태와 유사하다는 의미이며, 공통 원인과 correlated noise도 높은 점수를 만들 수
있다.

## 프로젝트 적용값

```text
failure_score = p_value <= 0.05 ? max(0, failure_rate_correlation) : 0

latency_score =
    0.2 * latency_anomaly
  + 0.5 * latency_fluctuation_contribution
  + 0.3 * max(0, latency_correlation)

edge_score = max(failure_score, latency_score)
```

기본 threshold는 `0.8`, maximum time lag는 `5`, service 후보는 Top-3다. 이 값은
논문의 production 설정을 초기 fixture default로 사용한 것이며 Online Boutique
fault evaluation 전에는 운영 threshold나 SLO로 간주하지 않는다.

논문 본문만으로는 `A`와 `F`의 clipping 또는 rescaling, 0인 QPS/변동량 분모,
missing sample 처리 정책이 완전히 정의되지 않는다. 이 프로젝트의 초기 adapter는
다음 보수적 정책을 고정했다.

- 모든 필수 series의 timestamp 교집합만 사용하고 최소 4개 aligned sample을 요구한다.
- Parent failure-rate 1차 차분의 마지막 부호 변화 이후를 dynamic window로 사용한다.
  남은 표본이 4개 미만이면 reason code를 남기고 전체 bounded window로 fallback한다.
- 최대 5 sample lag에서 가장 큰 Pearson correlation을 선택한다.
- failure correlation의 양측 p-value는 Student t 분포로 계산한다.
- anomaly와 fluctuation contribution은 `[0, 1]`로 clip한다.
- Parent QPS 또는 Parent latency variation 분모가 0이면 contribution을 0으로 만들고
  reason code를 남긴다.
- 필수 series 누락, truncation 또는 aligned sample 부족이면 feature Evidence는
  `INSUFFICIENT_DATA`이며 `APIEdgeSignal`을 생성하지 않는다.

위 정책과 threshold는 Ground Truth와 분리된 fault fixture 결과로 재조정해야 한다.

## 탐색과 fallback

1. Alert API에서 시작해 threshold 이상인 downstream edge만 재귀 탐색한다.
2. 모든 평가 edge와 supporting Evidence ID를 audit record에 남긴다.
3. API 후보를 점수순으로 정렬하고 service 단위 Top-N을 StateGraph seed 후보로
   반환한다.
4. Top-N 밖 후보는 버리지 않고 `next_ranked_candidates`로 보존한다.
5. missing observability, traversal budget exhaustion, Evidence 충돌, 복수 가설 또는
   복합 원인 의심 시에만 next-ranked 후보를 adaptive fallback에 제공한다.
6. fallback resolver가 승인하지 않은 Graph Entity로는 점프할 수 없다.
7. hard cap 안에서 충분한 Evidence를 얻지 못하면 root cause를 강제하지 않고
   `ABSTAIN`한다.

Adaptive fallback은 위 수식을 대체하거나 threshold를 임의로 낮추지 않는다. KRCA가
metric 누락으로 일찍 종료되거나 여러 cascading anomaly를 분리하지 못했을 때,
StateGraph의 탐색 seed, depth와 entity budget만 제한적으로 확장한다.

## 현재 구현 범위

| 단계 | 상태 |
|---|---|
| 식 1의 failure/latency maximum과 threshold 판정 | Core 구현·fixture 검증 |
| 식 3의 latency weight 계산 | Core 구현·fixture 검증 |
| p-value significance gate | Core 구현·fixture 검증 |
| threshold 기반 재귀 traversal과 service Top-N | Core 구현·fixture 검증 |
| 식 2의 dynamic window, max-lag Pearson와 p-value | adapter 구현·fixture 검증 |
| 식 4의 anomaly 계산 | supplied baseline series 기반 adapter 구현·fixture 검증 |
| 식 4의 live multi-look-back baseline PromQL | query template/runtime 미검증 |
| 식 5의 QPS·latency fluctuation 계산 | adapter 구현·fixture 검증 |
| feature Evidence → Top-N → Entity seed | Incident worker 연결·contract 검증, active-traffic Provider smoke 검증 |
| Top-N 하위 서비스 Evidence 추가 수집 → 최종 Context | worker 연결·로컬 fixture 검증, GCP fault runtime 미검증 |
| feature Evidence → logical Service `CALLS` projection | Incident Context에서 profile 9개 edge live 검증 |
| Top-N 불완전 또는 무후보 시 exact source fallback | 무 recent traffic 제어 Incident에서 live 검증 |
| Frozen Context feature Evidence → Report `fault_localization` | Agent worker 연결·로컬 fixture 검증, GCP runtime 미검증 |

정상 traffic의 live smoke는 Prometheus 연결성과 feature 생성만 증명한다. Top-N 결과는
root cause가 아니며 fault-RCA 정확도는 별도 controlled-fault 평가가 필요하다.

## User-facing SLI Assessment

`krca-runtime-config` 1.1.0 어댑터에서만 실행한다. 새 collector나 Evidence 종류를 만들지
않고, 기존 `krca-api-edge-v1` Evidence의 `facts.sli_assessment`에 진입점과 child의 비교
결과, 연관성, 사용한 policy를 함께 저장한다. 추가 PromQL은 없으며 edge/query budget도 같다.

`dependencies`가 비어 있으면 edge가 없으므로 진입점 비교만 담은 `sli-entrypoint-v1` Evidence
하나를 남긴다. `SLIEntrypointEvidenceProjector`가 이를 logical Service에 연결하고, KRCA
drilldown 없이 원래 source Service를 조사 범위로 쓴다. `hops`는 빈 배열이다. 이 Evidence가 없거나
Incident·profile과 맞지 않거나 조사 구간을 벗어나면 edge Evidence와 같이 fail-closed한다. 1.0.0
profile은 여전히 edge가 하나 이상 필요하다.

1. **구간 고정.** 조회 구간은 `startsAt - onset_lead - baseline`에서 시작하고
   `window_seconds`와 Incident 종료 시각 중 빠른 쪽에서 끝난다. worker가 늦게 처리해도
   기준 구간이 사라지지 않는다. `onset_lead` 구간은 이미 장애일 수 있어 기준값에서 제외한다.
2. **악화 판정.** 기준값은 기준 구간의 median이다. 실패율은 절대 최소값과 증가폭을 모두,
   latency는 증가폭(ms)과 증가율을 모두 넘는 표본이 `minimum_incident_samples`개 이상
   연속해야 `DEGRADED`다. 표본이 빠진 자리는 연속 구간을 끊고, 시차도 실제 시각으로 맞춘다. 장애값은 그 표본만의 median이라 회복 후 표본이 섞이지 않는다.
   시계열 누락, 기준 표본 부족, 낮은 coverage나 traffic은 `INSUFFICIENT_DATA`다. 수집한 뒤에
   Incident 종료가 확인됐고 악화 표본이 종료 이후까지 이어지면, 진입점과 child 모두 그 비교를
   쓰지 않는다(`BREACH_AFTER_INCIDENT_END`). 저장된 요약값으로는 종료 뒤의 표본을 뺄 수 없다.
   악화가 보이지 않더라도 구간 끝까지 관측한 시계열만 `NOT_DEGRADED`다. 아래의 경우는
   `INSUFFICIENT_DATA`이고 장애값을 비운다. 이미 확인된 악화는 그대로 `DEGRADED`다.

   | reason code | 조건 |
   |---|---|
   | `SERIES_LOST_BEFORE_END` | 끝에서 2 step 이상 표본이 없다. 기준 구간에도 빈 곳이 있던 시계열은 그만큼 더 허용하지만, 지속 악화를 가릴 수 있는 `minimum_incident_samples` step부터는 허용하지 않는다 |
   | `SERIES_INTERRUPTED` | 장애 구간 중간이 `minimum_incident_samples` step 이상 비었고, 기준 구간의 가장 긴 공백보다도 길다 |
   | `TRAFFIC_LOST_BEFORE_END` | 마지막 요청률이 기준 median의 절반 이하이고 기준 구간의 어떤 표본보다도 낮다 |

   한 step 누락은 일반적인 scrape 시차로 본다. 같은 수집의 모든 시계열이 함께 늦으면 수집 지연으로
   보고 `minimum_incident_samples - 1` step까지 뺀다. `rate()`는 조회 범위만큼 이전 값을 끌고 오므로
   중단 직후에는 시계열이 남아 있고 요청률만 줄어든다. 단절은 원인도 순위 근거도 아니며, 그 hop을
   제외할 수 없다는 뜻으로 `missing_evidence`와 Evidence `summary`에 남는다.
3. **연관성.** 진입점과 child가 각각 `DEGRADED`이고, 위의 최대 시차 Pearson correlation과
   p-value 기준을 넘고, child의 시작이 진입점보다 허용 오차 이상 늦지 않아야 한다. child는
   실패율과 latency를 모두 평가하므로 하위 latency가 상위 오류로 나타난 경우도 다룬다.
4. **순위.** 연관된 edge만 기존 `KRCADrilldownLocalizer`로 탐색해 끊기지 않은 경로만
   후보로 남긴다. 다른 후보의 선택된 경로에서 앞에 있는 hop은 `PROPAGATING`으로 낮춘다. 선두와
   correlation 차이가 `association_tie_margin` 이내인 다른 서비스가 있으면 동률로 남긴다.

Report에는 이 순위가 `fault_localization`으로 들어가고, 아래 전파 순위는 함께 싣지 않는다
([Report의 진원지 후보](#report의-진원지-후보)). `sli_assessment`에는 영향과 모든 hop의 비교
근거가 남는다.

`sli_assessment.changes`에는 어댑터가 선언한 상태 지표와 log 횟수 중 같은 기준 구간에서 달라진
것을 악화 시작과의 시차와 함께 싣는다. Incident 종료 뒤까지 이어진 변화는 위와 같은 이유로 뺀다.
순위와 `outcome`에는 쓰지 않는다.

시계열 표본은 서로 독립이 아니므로 p-value는 실제보다 작게 나올 수 있다. 결과는 조사
순서이며 원인 증명이 아니다. `causality_verified`는 항상 `false`이고, Evidence Gate와 등록된
원인별 증명 조건은 바뀌지 않는다. 확정 원인이 없는 Report에서는 모델이 `supported`로 적은
가설도 `unresolved`로 낮춘다.

Agent worker는 Frozen Context의 Evidence만으로 이 판정을 다시 구성한다. 모델 실행이
실패하거나 초안이 거부되면 등록된 규칙과 SLI 판정만으로 `path: fast` Report를 저장하고,
실패한 Agent Run audit은 그대로 남긴다. SLI Evidence가 없는 Incident는 기존처럼 fail-closed한다.

하위 서비스 상세 수집은 Report가 순위를 매길 연관 서비스를 먼저 고르고, 남은 자리를 KRCA
Top-N으로 채운다. 저장된 Evidence만으로 고르므로 재시도해도 같다. 예산을 넘겨 빠진 연관 서비스는
`incomplete_changes`에 이름을 남긴다. 모델 catalog에도 순위에 오른 서비스의 지표·log 비교를 먼저
넣는다. fixture로만 검증했으며 live 환경과 threshold 보정은 검증하지 않았다.

## 최종 Context 이전의 하위 서비스 수집

Incident worker는 profiled Incident에서 다음 순서를 사용한다.

```text
COLLECTING: source 서비스 Evidence + allowlisted API dependency feature
LOCALIZING: SLI 연관 서비스, 이어서 KRCA Top-N → exact Entity resolution
            → 선택된 하위 서비스 상세 Evidence 추가 수집
            → Evidence·수집 상태·완료 checkpoint 원자적 저장
            → Projectors → 최종 Frozen Context
ANALYZING: 기존 bounded Agent → Evidence Gate
```

- 원래 Incident source는 유지한다. Top-N은 조사 후보이지 root cause 확정 결과가 아니다.
- trusted profile 안에서 exact resolution이 모두 성공한 경우에만 추가 수집한다.
  무후보·불완전 resolution은 기존 exact source fallback을 유지한다. SLI 연관 서비스가 있으면
  Context의 `seed_source`는 `sli-associated-services`, 없으면 `krca-top-services`다.
- 원래 source를 제외한 최대 3개 service를 한 batch로 조회한다. Kubernetes,
  Prometheus service/workload metric, Loki kernel OOM, deployment history와 Hubble만
  허용한다. 어댑터가 선언하면 상태 지표와 log 횟수도 같은 서비스에서 비교한다. trace Provider는 없다.
- cluster·namespace는 worker 설정에 고정한다. Pod prefix는 선택된 service에서 파생하고,
  ConfigMap은 UID-backed Pod reference가 입증된 경우에만 허용한다. 각 Provider의 기존
  timeout·retry·item budget을 전체 후보 batch에 적용하며 service별로 예산을 곱하지 않는다.
- KRCA 점수는 최초 feature window를 사용한다. 추가 조회와 최종 scope는 Incident 조사
  window를 사용하고, Context freeze 시각은 추가 수집의 저장 이후다.
- 초기 수집과 추가 수집 중 하나라도 실패하면 해당 collector의 완전 성공으로 덮지 않는다.
  합산 상태는 Context의 `collector_failures`로 전달되어 기존 Gate 제한을 유지한다.
- PostgreSQL에서는 활성 localization claim을 잠그고 token·worker·lease를 확인한 뒤
  Evidence, 합산 상태와 `LOCALIZATION_COLLECTION_COMPLETED` audit checkpoint를 같은
  transaction에 저장한다. 저장 완료 후 worker가 재시작되면 같은 selection의 checkpoint를
  재사용한다. 같은 feature Evidence를 이전 버전이 다르게 순위 매긴 checkpoint도 다시 수집하지
  않고 쓴다. 저장 전 중단된 read-only 외부 조회까지 exactly-once를 보장하지는 않는다.
- `plan()`과 `freeze()`를 분리했으며 continuous worker가 그 사이 수집을 연결한다.
  기존 `localize()` convenience API는 이미 필요한 Evidence가 저장된 호출자를 위한 경로다.

이는 한 번의 bounded 추가 수집이다. Agent가 Provider를 호출하거나 Frozen Context를
다시 수정하는 adaptive investigation loop는 포함하지 않는다. 로컬 Agent/Gate 연결
테스트는 fake model을 사용하며 실제 LLM 정답률·native 감지 성공을 증명하지 않는다.

## Report의 진원지 후보

한 Report에는 순위가 하나만 있고, `fault_localization.method`가 계산 방식을 나타낸다.
전파 순위는 기준값에서 벗어나지 않은 서비스도 올릴 수 있어서, 두 순위를 함께 두면 서로 다른
서비스를 가리킬 수 있다.

| `method` | 사용하는 Incident | 순위에 오르는 서비스 |
|---|---|---|
| `sli-association` | SLI 판정 Evidence가 있는 서비스 어댑터 Incident | 진입점과 함께 악화된 hop만 |
| `krca-api-propagation` | 그 밖의 KRCA profile Incident | 전파 점수가 threshold 이상인 하위 서비스 |

모델 입력과 Report, 모델 없이 만드는 Report가 모두 같은 결과를 쓴다.

### `sli-association`

- 후보는 `sli_assessment.hops` 중 `ASSOCIATED`와 `PROPAGATING`이며 순서도 같다. 서비스마다
  첫 hop만 쓰고 최대 3개를 담는다. `score`는 진입점과의 상관계수다.
- `association_tie_margin` 안에 있는 선두 서비스는 모두 1위로 적는다.
- 후보가 없으면 `status`가 이유를 나타낸다. 연관된 하위 hop이 없으면
  `NO_SUSPICIOUS_DOWNSTREAM`, 진입점 악화가 확인되지 않으면 `NO_SLI_REGRESSION`, 진입점을
  비교할 수 없으면 `INSUFFICIENT_TELEMETRY`다.
- `symptom`은 Alert label이 아니라 어댑터의 `alert_bindings`에서 정한다.

### `krca-api-propagation`

Agent worker는 모델을 호출하기 전에 Frozen Context의 `evidence_ids`에 포함된 `HAS_DATA`
feature Evidence만으로 같은 scorer와 traversal을 다시 실행한다
([fault_localization.py](../src/incident_platform/fault_localization.py)). 시작점은
Incident의 원래 source Service에 속하면서 다른 edge의 child가 아닌 API다. KRCA가 좁힌
Context는 `source_entity`가 이미 하위 서비스일 수 있으므로 Context가 아니라 Incident에서
읽는다.

- 결과는 RCA Report v1.3의 `fault_localization`에 Top-N 순위 그대로 저장한다. 후보마다
  API, 최종 점수와 failure-rate·latency 점수, 전파 경로, 계산에 쓴 `evidence_ids`를 담는다.
- 후보 서비스의 Entity가 Frozen Context에 없으면 `entity`를 `null`로 두고 순위는 유지한다.
  아래 순위 후보를 위로 올리지 않는다.
- 사용할 feature가 없거나, 시작 API가 하나로 정해지지 않거나, feature가 잘못된 형식이면
  `fault_localization`은 `null`이다. 이는 "장애 없음"이 아니라 "순위를 낼 수 없음"이다.
- 알림의 `sli` label은 Report `symptom`으로 저장된다. label이 없거나 등록되지 않은 값이면
  `unspecified`다.

두 방식 모두 모델에는 같은 순위를 Evidence ID 대신 catalog의 `candidate_ref`로, Entity는
주장 가능한 `entity_id`만 전달한다. 모델은 이 순위를 인용 근거로 쓸 수 없고, 검사한 Evidence만
인용한다. `root_cause` 증명 조건과 Gate는 바뀌지 않았다.

## Runtime 미구현 경계

- runtime topology에서 API dependency를 자동 discovery하고 profile 변경을 reconcile하는 adapter
- Agent assessment와 adaptive 재수집 loop
- KRCA skeleton graph와 memory-augmented multi-agent의 전체 재현
- controlled fault에 대한 threshold calibration과 RCA 정확도 평가

## Reference

- Jiang et al., “KRCA: An Efficient Root Cause Analysis System in Hyper-Scale
  Microservice Systems via Agentic AI,” ASE 2026,
  <https://arxiv.org/abs/2607.01788>
