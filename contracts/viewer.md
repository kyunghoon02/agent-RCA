# Read-only RCA Viewer Query Contract

> 상태: bounded query service, private API Deployment, same-origin BFF/UI와 DB-enforced read-only role 구현 및 live 검증

## 책임

Viewer query service는 저장된 Incident와 RCA artifact를 읽기 전용으로 조합한다.
Kubernetes, cloud, StateGraph 또는 Agent를 변경하거나 새로운 Evidence를 수집하지 않는다.

```text
IncidentRepository/PostgreSQL
→ bounded ViewerRepository query
→ IncidentViewerQueryService
→ schema-valid list 또는 detail document
→ authenticated read-only HTTP API
→ same-origin server-side BFF
→ read-only operator UI
```

## Incident 목록

`viewer-incident-query.schema.json`은 status, severity, namespace, 최대 100자의 search,
1~100 page size와 opaque cursor만 허용한다. 정렬은
`updated_at DESC, incident_id DESC`이며 cursor는 이 두 key와 filter hash를 가진다.
다음 페이지에서 filter를 변경한 cursor는 거부한다. offset pagination은 사용하지 않는다.

목록 결과는 Incident 전체 payload가 아니라 다음 summary만 반환한다.

- Incident ID, lifecycle status, severity와 source
- triggered/updated timestamp와 alert name
- normalized source Entity
- partial/failed/timed-out collector 개수

## Incident 상세

상세 결과는 다음 저장 artifact를 Incident ID 하나로 묶는다.

- redaction/hash/provenance가 검증된 Evidence 최대 500개
- Frozen Context 최대 50개
- JSON/Markdown RCA Report 최대 50개
- content-free Agent Run audit 최대 50개. 새 draft schema 실패는 원본 draft, 잘못된 값과
  validation message 없이 schema 이름, instance/schema JSON Pointer, keyword와 오류 개수만 포함
- Incident lifecycle audit 최대 1,000개
- 합성 timeline 최대 2,000개

각 상한을 넘으면 조용히 완전한 결과처럼 보이지 않도록 `truncated` flag를 반환한다.
timeline은 detection/lifecycle audit, Evidence 관측, Context freeze, Agent completion과
Report generation을 시간순으로 합친다.

queue audit의 `INCIDENT_WORK_*`, `INCIDENT_LOCALIZATION_WORK_*`,
`INCIDENT_ANALYSIS_WORK_*`는 각각 COLLECTION, LOCALIZATION, ANALYSIS로 분류한다.
실패 transition도 실패한 원래 단계에 표시한다. 수집 service는 query cutoff인 `observed_at`과
수집 완료·Evidence 저장 후 transition의 실제 기록 시각을 분리한다. 과거 audit의
`occurred_at`은 재계산하거나 보정하지 않는다.

진단 요약의 missing requirements는 Evidence 객체 누락 수나 collector 실패 수가 아니다.
Report의 `cause_id`와 Entity가 일치하는 선택된 원인의 부족 근거를 대안 가설과 분리하고,
ABSTAIN은 원인을 임의로 선택하지 않은 채 전체 가설의 부족 근거를 표시한다.
`cause_id`가 없는 legacy Report 등 정확한 일치가 없으면 선택된 원인의 요구사항은
0이 아니라 unavailable이다. 이 표시는 저장된 Report outcome과 Frozen Context를 바꾸지 않는다.

RCA Report v1.3의 `symptom`과 `fault_localization`은 Report 탭의 `어디를 볼 것인가` 영역에
root cause와 분리해 표시한다. 이 영역의 문구는 한글이고 Viewer의 나머지 화면은 영어다.
순위 후보는 조사 위치이며 원인이 아니라는 문구를 함께 보여 주고, 후보가 없는 이유와 순위
자체가 없는 경우를 서로 다른 문장으로 구분한다. 설명과 점수 표기는 `method`를 따르고, 순위가
같은 후보에는 `동률`을 붙인다. v1.2 이하 Report에는 이 영역을 만들지 않는다. 후보가 인용한
Evidence는 `REPORT_GENERATED` timeline event의 인용 Evidence에 포함된다.

Report 묶음은 저장된 영어 `markdown`과 함께 `markdown_ko`를 반환한다. `markdown_ko`는
저장하지 않고 조회할 때 저장된 Report JSON에서 다시 렌더링하므로 DB 변경이 없고 과거
Report에도 적용된다. 제목·항목명·고정 문장은 한글이고 ID와 enum 값은 번역하지 않는다.
분석 중 작성한 문장은 Report에 `*_ko` 필드(`summary_ko`, `missing_evidence_ko`,
`suggestions_ko`, `verification_conditions_ko`, `limitations_ko`)가 있으면 그 한글 문장을
쓰고, 없으면 저장된 원문을 쓴 뒤 문서 머리에 "한글 번역이 없는 분석 문장은 작성된 원문
그대로 표시합니다."를 넣는다. `*_ko` 필드는 RCA Report v1.3의 선택 필드다. Agent 초안
v1.3에서는 필수이지만, 영어 목록과 항목 수가 다른 한글 목록은 Report에 싣지 않는다.
platform이 덧붙이는 한계 문장은 두 언어 문구를 함께 가진다.

Report 탭은 `*_ko` 필드가 하나라도 있는 Report에만 `한국어`/`English` 선택을 보여 주고
기본값은 한국어다. 선택은 분석 문장에만 적용되며 한글 문장이 없는 항목은 원문으로
표시한다. 영어 필드가 Evidence Gate가 판정한 원본이고 한글은 그 번역이다.

`EVIDENCE_OBSERVED` event의 `occurred_at`은 Evidence `observed_at`이며 signal이 나타내는
시각이다. 수집 실행 시각이 아니므로 Incident 생성보다 앞설 수 있다. 같은 event의
`details.collected_at`은 저장된 `provenance.collected_at`을 그대로 노출하며 Provider
수집 pass를 식별한다. 두 값 모두 이미 저장된 non-secret 값이고 `claim_token`이나 lease
값은 노출하지 않는다. 이 field가 없는 과거 payload는 pass를 알 수 없는 것으로 취급하며
retry가 분리되었다고 표시하지 않는다. Evidence 원문 source로 추가 조회하거나 raw Secret,
Agent prompt/reasoning trace 또는 Ground Truth를 반환하지 않는다.

`GATE_DRAFT_CONTRACT_INVALID`인 새 Agent Run은 같은 제한된 contract failure 좌표를
상세 payload와 `AGENT_RUN_COMPLETED` timeline event에 노출한다. 이 정보는 어떤 계약 위치에서
fail-closed했는지 진단하기 위한 metadata이며 model content는 아니다. 이 필드가 없는 과거
Agent Run은 사후에 원본 field를 추정하지 않는다.

## Work 상태

`GET /api/v1/incidents/{incident_id}/work`는 collection, localization, analysis의
현재 work item을 stage별로 반환한다. stage가 아직 생성되지 않았으면 `null`이다.
state, attempt count, lease/claim/completion timestamp, worker ID, last error code와
고정된 Context ID만 노출하며 fenced write 권한인 `claim_token`은 조회하거나 반환하지 않는다.

## 추가 조사

`GET /api/v1/incidents/{incident_id}/investigation`은 기존 장애의 추가 조사 결과를 읽는다.
응답은 `schema_version`, `incident_id`, `investigation`을 포함한다. 장애가 없으면 404,
장애는 있지만 저장된 조사가 없으면 200과 `investigation: null`을 반환한다.

응답 최상위의 `status`와 `investigation.cross_service.services[].status`는 실행 상태와
관측 결과를 구분한다. 이전 응답에 이 필드가 없을 수 있다.

- `execution`은 완료, 일부 성공, 제한, 실패, 미확인을 각각 `completed`, `partial`,
  `limited`, `failed`, `unknown`으로 표시한다. `result_missing`은 저장된 결과가 없다는
  뜻이다. 대기 중인지 실행에 실패했는지는 이 값만으로 알 수 없다.
- `assessment`는 이상 관측, 정상 관측, 근거 부족을 각각 `anomaly_observed`,
  `normal_observed`, `insufficient_evidence`로 표시한다. 정상 관측에는 정상 SLI 근거가 필요하다.
- `queries`는 성공·실패·누락 건수다. 집계할 기록이 없으면 `null`이다. `reasons`에는
  조회 실패, 계측 누락, 예산 소진처럼 동시에 발생할 수 있는 사유가 담긴다.

각 서비스의 `ranking`은 점수와 가감 사유를, `differential`은 비교 집단의 표본 수와
오류율, 처리 시간 집계값을 담는다. 점수는 조사 우선순위에만 사용한다. 개별 요청과
span 원문, 경로 이름은 공개하지 않는다.

`cross_service.differential`은 요청 비교 수집 상태(`status`), HTTP 시도 수(`http_requests`),
상대 추정 비용(`cost`)을 담는다. 실패로 실제 시도 수를 알 수 없으면 상한을 사용한다.
표본 부족이나 예산 소진으로 비교를 생략해도 다른 조사 결과는 조회할 수 있다.

- `findings`는 대상별 가설과 신뢰 단계, 직접 현상(`direct`) 또는 상위 가설(`upstream`),
  근거와 반증 ID, 추가로 필요한 지표를 담는다. `confirmed`는 해당 관측에만 적용된다.
- `observations`는 근거 ID별 서비스, 대상, 신호, 출처, 시각, 관측값과 기준값을 담는다.
  이 ID는 추가 조사 안에서 대조한다. 기존 보고서의 Evidence 목록을 변경하지 않는다.
- `selection`이 있으면 `entrypoint`는 알림이 발생한 서비스, `service`는 실제 조사한 서비스다.
  `reason`이 `unique_leader`이면 SLI 순위에서 단독 1위를 선택했고, `entrypoint`이면
  진입점을 조사했다. 이 필드가 없는 이전 조사 결과도 조회할 수 있다.
- `cross_service.services`에는 서비스별 최초 순위(`original_rank`), 추가 조사 순위(`rank`),
  이상 시작 시각(`onset`), 전파 또는 독립 발생 후보 여부(`role`)와 해당 서비스의 근거가 담긴다.
  `relations`는 전파 후보의 출발지(`source`), 도착지(`target`), 판단 근거(`reason`)를 담는다.
  동점인 서비스는 같은 순위를 사용한다. 근거 ID는 각 서비스 안에서 대조한다.
- `code_correlations`는 관측과 겹친 파일, 함수, 배포 전후 SHA, 변경 줄과 관측 ID를 담는다.
  최상위에는 기본 조사 대상의 결과를, 서비스별 항목에는 각 서비스의 결과를 표시한다.
  원본 코드와 diff는 반환하지 않는다. 변경과 관측의 일치만으로 원인을 확정하지 않는다.
- `family`가 `open`인 항목의 `title`은 미등록 가설의 이름이다. 기존 유형과 구분해
  상위 가설로 표시하고, 신뢰 단계는 최대 `likely`로 제한한다. 모델이 제안한 검사 계획은
  공개하지 않는다.

워커가 보고서를 저장한 뒤 추가 조사를 실행하므로 두 결과의 조회 가능 시점이 다를 수 있다.
조사 순서와 모델 입력은 이 응답에 포함하지 않는다.

## HTTP API

`IncidentViewerHTTPAPI`와 WSGI adapter의 주요 GET 경로는 다음과 같다.

- `GET /healthz`: 인증이 필요 없는 process health
- `GET /api/v1/incidents`: 반복 가능한 `status`, `severity`와 단일
  `namespace`, `search`, `limit`, `cursor` query
- `GET /api/v1/incidents/{incident_id}`: bounded artifact detail
- `GET /api/v1/incidents/{incident_id}/work`: 안전한 work-state projection
- `GET /api/v1/incidents/{incident_id}/investigation`: 추가 조사 결과와 관측값
- `GET /api/v1/incidents/{incident_id}/investigation/evidence/{raw_ref}`: 같은 장애의 조사 요약에서 받은 관측별 참조로 저장된 표본을 읽는다. 응답은 `evidence_id`, `raw_ref`, `attributes`, `samples`를 포함한다. 참조가 없거나 조사 범위를 벗어나면 404를 반환한다. 요약에는 선택적 `attributes`와 `raw_ref`만 추가되며 표본은 상세 응답에만 포함된다.

Viewer route에는 최소 16자 bearer token이 필요하다. 알 수 없는 query, 중복된 단일 query,
mutation method, query/response size 상한 초과를 거부하고 응답에는 `no-store`를 지정한다.
이 token은 브라우저 공개 환경변수에 넣지 않고, UI 연동 시 server-side BFF 또는 동등한
same-origin backend가 보관하는 것을 전제로 한다.

## 구현 경계

현재 구현은 Python service/repository contract, PostgreSQL adapter, 인증된 bounded WSGI
transport, Next.js UI와 server-side BFF를 포함한다. API는 private ClusterIP로 배포하고
별도 PostgreSQL role에 table `SELECT`만 부여하며 mutation 권한과 실제 mutation query를
모두 거부하는지 검증한다. authenticated list/detail/work request와 in-cluster BFF를 통한 live
Incident/Evidence 조회도 확인했다.

UI와 BFF도 RCA control cluster의 private ClusterIP로 배포하며 SSH port-forward로 접근한다.
Viewer API 이미지는 `incident_platform.viewer_api`로 별도 고정해 Agent runtime을 바꾸지
않고 배포할 수 있다. public ingress/domain과 사용자 session/role 기반 인증은 없다.
Grafana/Loki/Hubble deep link의 runtime allowlist와 production PostgreSQL query plan,
외부 노출을 전제로 한 rate limit도 미구현이다.
