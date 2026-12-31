# Knowledge Retrieval Evaluation

이 benchmark는 Agent RCA 전체 정확도가 아니라 Operational Knowledge Retriever의
문서 순위 품질만 비교한다. `benchmark.yaml`의 label은 evaluation Ground Truth이므로
Agent runtime과 `knowledge/` corpus에서 접근할 수 없다.

비교 variant:

- `entity-key+lexical`: 기존 deterministic baseline
- `entity-key+vector`: semantic-only ablation
- `entity-key+lexical+vector-rrf`: target Hybrid retrieval

실행 전 PostgreSQL+pgvector와 `.env`의 `POSTGRES_DSN`을 준비한다.
[로컬 모델 설정](../../knowledge/README.md#로컬-하이브리드-검색)에 따라 Ollama에서
`qwen3-embedding:0.6b`를 내려받고 동기화와 평가에 같은 모델을 사용한다.

```bash
make sync-knowledge-vectors
make evaluate-knowledge-retrieval
```

결과를 보존할 때는 benchmark/corpus/model fingerprint와 함께 새 파일로 저장한다.

```bash
PYTHONPATH=src .venv/bin/python tools/evaluate_knowledge_retrieval.py \
  --output evaluation/knowledge-retrieval/results/<run-id>.json
```

현재 2개 문서와 12개 query는 실행 경로를 검증하는 pilot이다. 다음 조건을 모두 충족한
결과만 portfolio 수치 후보로 검토한다.

- human-reviewed approved 문서 20개 이상
- incident symptom, synonym/paraphrase와 negative query를 포함한 frozen query 30개 이상
- lexical/vector/Hybrid에 동일한 Context, query, Top-K와 corpus 적용
- content hash, embedding model과 benchmark fingerprint 보존
- Hit@K, Recall@K, MRR@K, nDCG@K와 p95 latency 공개
- 실패 case와 dataset 한계를 uplift 수치와 함께 공개

## 합성 장애 기록으로 검색 방식 비교

별도 실험 도구로 PostgreSQL 텍스트 검색과 pgvector 코사인 검색, 두 순위를 합친
RRF, 조건부 RRF를 비교한다. 운영 워커의 범위 필터와 점수 계산을 그대로 재현하지 않는다.
문서는 20개 원인과 12개 서비스 맥락, 5개 관찰 문구의 조합이다. 같은 표현이 여러
서비스에 들어가므로 문서 1,200건을 독립적인 실제 장애 표본으로 해석하지 않는다.

아래 예시는 PostgreSQL에 vector 확장을 설치하고 `PGVECTOR_TEST_DSN`을 설정한 뒤 실행한다.
실험용 디렉터리 `$LAB`을 지정한다. OpenAI 실행에는 `OPENAI_API_KEY`가 필요하다.
색인과 질의에 외부 전송 및 비용이 발생하므로 합성 데이터만 사용한다.

```sh
python tools/generate_retrieval_lab.py --out "$LAB/data"
KNOWLEDGE_EMBEDDING_PROVIDER=openai KNOWLEDGE_EMBEDDING_MODEL=text-embedding-3-small \
  python tools/run_retrieval_lab.py --data "$LAB/data" --output "$LAB/runs.jsonl" --allow-openai
python tools/score_retrieval_lab.py --data "$LAB/data" --runs "$LAB/runs.jsonl" --out "$LAB/score"
```

질의마다 네 방식의 실행 순서를 섞는다. 색인과 예열 시간은 검색 지연에서 제외하고
질의 임베딩은 캐시하지 않는다. 정답이 있는 질의에서 같은 서비스와 원인의 문서가
상위 1개 또는 3개에 드는지 평가한다. 정답 없는 질의에서 후보가 나온 비율과 진단
모델이 원인을 잘못 제시한 비율은 별도로 본다.

채점기의 토큰 값은 `tiktoken`과 로컬에 캐시한 `o200k_base`를 이용한 추정치다.
진단은 각 평가자에게 해당 `blindN.jsonl`과 `choices.json`만 제공한다. 각 질의에 대해
선택한 원인 문자열 또는 `null`을 `{"id": "...", "cause": null}` 형식의 JSONL로
`predN.jsonl`에 저장한다. 네 결과가 있는 디렉터리를 채점기에 `--predictions`로 넘긴다.
