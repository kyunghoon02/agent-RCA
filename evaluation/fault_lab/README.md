# Local fault lab

Run from the repository root with Python 3.12 and Docker Compose. The host runner uses the Python standard library. It manages a uniquely named Compose project with an internal network, no published ports, no Docker socket, and CPU, memory and PID limits.

```powershell
python -m evaluation.fault_lab.run --output ./fault-lab-run
```

After the images have been fetched and built, the same experiment runs offline.

```powershell
python -m evaluation.fault_lab.run --offline --output ./fault-lab-offline
```

Use a new output directory for each run. The runner prints a JSON summary to stdout and sends Docker logs to stderr. It checks the intended fault effect and three healthy recovery requests per case, then tears down its own Compose project. If the runner is forcibly killed, use the project name from its Compose output for manual cleanup.

```powershell
docker compose -f evaluation/fault_lab/compose.yaml -p <printed-project-name> down --volumes
```

## Data contract

- `cases.jsonl` contains 36 requests per case on the same `/checkout` route. Each case has a random `case_id` and `requests`. Each request has `outcome`, `route`, client-observed `duration_ms`, and `spans`. Spans carry `service`, `duration_ms`, `self_ms`, and `error`. Self time excludes measured child spans. Leaf self time equals its span duration. Requests reaching the response-building stage include the observed `cache_hit` boolean. The `app` span includes child spans.
- `truth.jsonl` contains `case_id`, root `services`, and `cause`. Keep this file separate from analyzer input. Controls have empty `services`.
- Each case starts with 12 healthy requests collected immediately before its 24 scenario requests. Both batches use two concurrent clients. The runner shuffles cases and requests and publishes only observed request fields. It checks that each healthy request takes less than 150 ms and each request in a latency scenario takes at least 150 ms, using client-observed duration. Three recovery requests per case are also checked and excluded from the evaluation input.

## Injections

| Case | Mechanism |
| --- | --- |
| Normal and unrelated deploy | Real HTTP traffic before and after recreating the independent service at a new revision. The runner verifies its container ID and reported version. |
| DB delay and lock | PostgreSQL executes `pg_sleep` or waits behind a real row lock until its lock timeout. |
| DB pool exhaustion | The app reserves both real PostgreSQL connections, so requests time out acquiring a connection. |
| Network delay and loss | The dependency delays its HTTP response or closes the connection before responding. These are application-layer simulations of network conditions. |
| DNS failure | The dependency invokes the container resolver for a reserved `.invalid` name and returns the resulting resolution failure. |
| App exception | The checkout handler raises an exception. |
| Memory growth | The app retains up to eight 1 MiB allocations and rejects further allocations with an application-level limit. No container OOM is induced. |
| Thread saturation | Two tasks occupy the app worker pool while checkout work times out in its queue. |
| Cache latency and misses | A Redis blocking read waits for an absent item, or Redis serves actual GET misses on a cold key. The app simulates response rebuilding time on a miss. |
| Version regression | A selectable checkout v2 code path rejects half the valid request IDs. This simulates a faulty version within the lab image. |
| Compound | Redis blocking read and PostgreSQL query delay occur on the same checkout request. |

The scenarios are synthetic, the timings depend on the machine, and the controls measure post-deploy traffic. An opt-in integration test runs the same Compose workflow with locally cached images.

```powershell
$env:RUN_FAULT_LAB_DOCKER = '1'
python -m unittest discover -s tests -p test_fault_lab.py
```

## Run a synthetic stress test

The matrix combines nine fault families with four call graphs and three
telemetry conditions. It produces 108 fault cases and 60 controls. These
are generated traces. Report their scores separately from Docker runs.

```powershell
$matrix = Join-Path $env:TEMP 'rca-matrix-example'
python evaluation/fault_lab/generate_matrix.py --seed 20261231 --public-dir "$matrix/public" --private-dir "$matrix/private"
$env:PYTHONPATH = 'src'
python tools/analyze_fault_lab.py "$matrix/public/observations.jsonl" --latency-threshold-ms 250 | Set-Content -Encoding ascii "$matrix/answers.jsonl"
python tools/score_fault_lab.py --truth "$matrix/private/truth.jsonl" --answers "$matrix/answers.jsonl"
```

For a blind run, choose a fresh seed. Give the analyst only the public
observations and the latency threshold. Keep the seed, generator, truth and
family manifest with the evaluator until predictions are frozen.

Inspect control results by family. A route that normally takes over 250 ms
can cross the global cutoff. An expected rejection looks like a failure
when the input contains only a binary outcome. The control score counts
any proposed service, including an unconfirmed lead. It measures how often
the ranker suggests investigating a control, not the production alert rate.

## Compare predictions

Run from the repository root with the project dependencies installed. Set
`$lab` to the output directory from the run above. Use a new output directory
for each comparison. The runner starts an isolated PostgreSQL instance,
freezes a synthetic review history, writes predictions, then reads the labels.

```powershell
$env:PYTHONPATH = 'src'
python tools/run_fault_lab_comparison.py --cases "$lab/cases.jsonl" --truth "$lab/truth.jsonl" --output-dir "$lab/comparison" --latency-threshold-ms 150
```

The baseline counts matching symptoms per service. The request comparison
uses the same observations and compares errors and service self time within
each route. The memory variant searches prior reviews only when at least
two supported services share a rank. By default the history contains unrelated
services. Repeat with `--history-profile related` and a different output
directory to give each lab service one error and one latency example.
All candidates can match, so a lookup may leave a tie intact. Compare
the lookup counts and service matches in `scores.json` alongside accuracy.
The lab measures these ranking methods on a small controlled workload.
It does not measure the full production alert pipeline or model inference.

For a separate MCP client, launch `python tools/fault_lab_mcp.py --cases cases.jsonl`
over stdio. Give it only the observation file. Use `list_cases` and `get_case`
to produce one JSONL row per public case ID. An empty ranking records abstention.

```json
{"case_id":"<public ID>","method":"external","ranked_services":[["db","cache"],["app"]],"confirmed_services":[]}
```

Pass the original observations, private labels and predictions to the offline scorer.
Record elapsed time, tokens and charges only when measured.

```powershell
python tools/score_fault_lab.py --cases "$lab/cases.jsonl" --truth "$lab/truth.jsonl" --answers "$lab/comparison/predictions.jsonl" --mcp-answers external.jsonl --latency-threshold-ms 150
```

Top 1 requires an exact match of the leading service set. Top 3 excludes
a tied group that would extend past three services. The normal controls
have their own false-positive rate. Missing answers fail the comparison
by default. A method that never confirms a cause has no measurable false
confirmation rate.

## Compare one model with and without Agent-RCA

Use fresh sessions with the same model, task, threshold and public observations.
Keep the generator, labels, prior answers and private manifest out of both
sessions. Give the first session only the output of `get_case`. Give the
second session the same output and access to the two analysis tools below.
The client starts a benchmark-only MCP server over stdio. It reads saved
observations without querying a live cluster or historical incidents.

```powershell
$env:PYTHONPATH = 'src'
$client = @('tools/query_fault_lab.py', '--cases', "$lab/cases.jsonl", '--latency-threshold-ms', '150')
python @client --tool get_case --all
python @client --with-agent-rca --tool analyze_case --all
python @client --with-agent-rca --tool inspect_service --case-id case-000001 --service app
```

Choose a service present in the selected case. The client writes results
to stdout and an audit of tool calls to stderr. Use distinct method names,
freeze both answer files, then score them together.

```powershell
python tools/score_fault_lab.py --cases "$lab/cases.jsonl" --truth "$lab/truth.jsonl" --mcp-answers solo.jsonl --mcp-answers assisted.jsonl --latency-threshold-ms 150
```

Repeat the comparison in fresh sessions. Count disagreements on the same
cases and report normal controls separately. Repeated runs on the same
cases measure variation across sessions and do not increase the sample size.

### Keep the comparison fair

Use three independent sessions of the same model. Give all three the same
public request file, latency cutoff, mechanism vocabulary and limits on local
analysis. Keep the order and IDs identical. In the monitoring session, allow
one read of aggregate service metrics per case. In the Agent-RCA session,
allow one analysis call per case. For this comparison, disable follow-up
calls in both sessions. Keep the tool audit outside the inputs.

Score the service and the failure mechanism separately. A slow database
call can locate the affected service without distinguishing lock contention
from a slow query. Allow a missing mechanism when the model cannot tell.
Report mechanism coverage and exact matches over all labeled faults together.
Avoid using the injection script, private labels or replay order to resolve
ambiguous answers. A service prediction alone does not confirm a cause.

The same number of tool calls does not imply equal token usage. Keep
unavailable model usage, charges and elapsed time unreported. A response
containing a recovery recommendation does not establish successful recovery.
