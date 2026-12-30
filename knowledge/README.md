# Operational Knowledge

이 디렉터리는 Agent RCA가 bounded retrieval로 참고할 운영 문서 corpus다.
`index.yaml`이 승인 상태, 유효 기간, Entity key와 SHA-256 content hash를 고정하고,
`GitReferenceDocumentRepository`가 매 조회 시 index와 원문을 검증한다.

허용하는 문서 종류:

- architecture
- service catalog
- runbook
- SLO
- read-only tool guide

금지하는 데이터:

- evaluation Ground Truth와 fault injection 정답
- credential, token, private key와 Secret value
- raw incident telemetry dump
- 미검증 Agent 출력과 reasoning trace

문서는 `approved` review 상태, version, 유효 기간, Entity key와 content hash를 가진
index entry를 통해서만 Retriever에 노출한다. Retriever는 Frozen Context에서 파생한
localized Entity key와 metadata/time/hash 조건을 먼저 검사하고 lexical, vector 또는
RRF Hybrid 순위를 Top-K/문자/시간 budget 안에서 적용한다. 검색 결과는
`RetrievedReference`이며 `EvidenceItem`이 아니다.

운영 문서의 원본은 Git에 있고, 검토된 장애 사례의 원본은 PostgreSQL에 있다.
두 자료의 벡터 색인은 다시 만들 수 있다. 정확도 비교는 같은 corpus와 query set에서
`make evaluate-knowledge-retrieval`로 실행하며 초기 2문서 benchmark 수치는 성과로
게시하지 않는다.

문서 수정 시 `shasum -a 256 knowledge/documents/<file>` 결과를 `index.yaml`의
`sha256:<digest>`에 반영해야 한다. 상세 계약은
[`contracts/knowledge-retrieval.md`](../contracts/knowledge-retrieval.md)를 따른다.

## 검토한 장애 사례 등록

저장소 루트에서 프로젝트 의존성을 설치한 Python과 대상 DB의 `POSTGRES_DSN`을 사용한다.
[입력 예시](../contracts/examples/incident-memory.example.json)를 참고해 검토한 사례를
`case.json`으로 준비한다. 원시 로그나 인증 정보를 넣지 않는다. 예시 ID 대신 실제 ID를 쓴다.

```bash
export PYTHONPATH=src
python tools/manage_incident_memory.py record case.json
python tools/manage_incident_memory.py show "$INCIDENT_ID"
```

수정과 철회는 `show`에서 확인한 현재 revision을 사용한다. 아래 명령은 각각 별도 예시다.

```bash
python tools/manage_incident_memory.py revise case.json --expected-revision 1 --reason "복구 결과 정정"
python tools/manage_incident_memory.py retract "$INCIDENT_ID" --expected-revision 1 --by "$REVIEWER" --reason "재검토 필요"
```

워커에서 `AGENT_RCA_INCIDENT_MEMORY_ENABLED=true`를 설정한다. 기본 검색은
`lexical`이며 모델 설치가 필요 없다. 승인된 과거 사례는 같은 클러스터·네임스페이스·서비스에
한해 참고 자료로 최대 3건까지 표시된다. 자동 복구를 실행하지 않는다.

## 로컬 하이브리드 검색

pgvector를 지원하는 DB와 Ollama를 준비한다. 동기화 도구와 워커에 같은 모델을 설정한다.
기존 환경에 `text-embedding-3-small`이 남았다면 아래 모델로 변경한다.

```bash
export KNOWLEDGE_EMBEDDING_PROVIDER=ollama
export KNOWLEDGE_EMBEDDING_MODEL=qwen3-embedding:0.6b
ollama pull "$KNOWLEDGE_EMBEDDING_MODEL"
python tools/sync_knowledge_vectors.py --source all
```

워커에 `AGENT_RCA_KNOWLEDGE_RETRIEVAL=hybrid`를 설정하고 재시작한다.
`qwen3-embedding:4b`로 바꾸면 해당 모델도 내려받고 다시 동기화한다.
문서나 사례를 변경한 뒤에도 동기화한다. 변경이 없으면 `embedded_chunks`는 0이다.
검색 시 로컬 모델을 사용할 수 없으면 키워드 검색으로 대체한다.
외부 임베딩은 `KNOWLEDGE_EMBEDDING_PROVIDER=openai`를 명시하면 사용하며 문서와 검색어가
외부로 전송된다. 보고서 생성 모델의 설정은 임베딩 설정과 별개다.
