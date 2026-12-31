# Loopback alert lab

From the repository root, generate a sample with:

```sh
uv run python -m evaluation.alert_lab.run --output DIR
```

Each run starts five disposable HTTP listeners on ephemeral ports bound to
127.0.0.1. Gateway, catalog, storage, policy, and profile exchange real HTTP
requests. Service durations are measured by handlers, and self time subtracts
elapsed downstream HTTP calls. The client independently measures end-to-end
request duration. Logs contain HTTP statuses and case-relative timing, and
metrics aggregate the recorded logs. Use a separate output directory per run.

- `public/cases.jsonl` contains the request and span observations consumed by the existing analyzer and MCP server.
- `public/alerts.jsonl` contains the item route, error count, sample count and nearest-rank p95 derived from all sampled item requests.
- `public/observations.jsonl` contains access logs, service metrics, and the applied preview-worker delay change.
- `private/truth.jsonl` contains the fault and recovery rubric. Give evaluators only the inputs appropriate for their method.
- `history.jsonl` contains separately authored synthetic incident notes for evaluating retrieval.

Use `--seed 19` to reproduce the sampling plan and opaque IDs. HTTP timings
depend on local scheduling, so output files are not byte reproducible.
Collection is serial at the client and limited to short windows and simulated
faults. The alert file includes summaries for negative controls. A low p95 can
coexist with a single slow request. The recovery fields describe expected
mitigations. The lab does not exercise those mitigations as operations. The
joint failure case does not isolate either dependency's individual effect.
The supplied notes simulate historical incidents and are not production data.

Run the lab tests with `PYTHONPATH=src uv run python -m unittest evaluation.alert_lab.test_run`
(on PowerShell, set `$env:PYTHONPATH = 'src'` first).
