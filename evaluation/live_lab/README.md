# Live checkout investigation lab

Run from the repository root with Python 3.12, the repository dependencies,
Docker Desktop and free loopback ports 18100, 18110, 18118, 18120, 18132,
18133 and 18190. Use a disposable local engine. The lab uses fixed development
credentials, recreates services and deliberately blocks a database row.
The expanded MSA run also stops and restarts the lab Redis container.
Never point it at a shared environment.

## Collect a run

Use a fresh output directory for each study. The example uses the monolith.
Repeat with the `msa` profile after stopping the monolith. Use the same output
directory to append the next environment. Keep the history database running
until all evaluations finish.

```powershell
$env:PYTHONPATH = "src;."
$env:PYTHONUTF8 = "1"
$root = Join-Path $env:TEMP 'checkout-study'
$profileName = 'mono'
$stack = @('compose','-p','rca-live','-f','evaluation/live_lab/compose.yaml','-f','evaluation/live_lab/observability.yaml')
docker build -t agent-rca-live:local evaluation/live_lab/app
python -m evaluation.live_lab.history prepare
docker @stack --profile $profileName up --wait -d
python -m evaluation.live_lab.run --environment $profileName --output $root --duration 32 --live-active
docker @stack --profile $profileName down -v
```

To vary traffic and delay, replace the collection command above with
the following while the `msa` profile is running. Use a fresh directory.
The seed fixes trial order and requested intensities. Actual response times
depend on the host. Each repeat includes normal, low and high traffic
controls, a row lock, a delayed profile request, both faults together,
and a cache outage. The monolith and Kubernetes omit the cache outage.

```powershell
python -m evaluation.live_lab.run --environment msa --output $root --expanded --repeats 2 --seed 7319 --duration 28 --live-active
```

To test a stopped profile container separately from a slow handler, add
`--scenario profile-outage` to the expanded MSA command. This runs only the
explicitly selected scenario. The lab stops the labeled container, checks
checkout failures and connection errors, and restarts it. MSA metrics include
a snapshot of container states from the local Docker CLI for all scenarios.
These live snapshots are specific to the lab. Production workers use recorded
Prometheus samples for the incident window.

For Kubernetes, follow the [kind instructions](k8s/README.md). With the
loopback forwards active, run the following command. The runner applies
and removes a scoped delay experiment itself.

```powershell
python -m evaluation.live_lab.run --environment k8s --output $root --duration 32 --live-active --chaos-file evaluation/live_lab/k8s/profile-delay.yaml
```

Check `private/checks.jsonl` for injection, cleanup and recovery before
grading. Each successful case requires three consecutive successful checkout
requests below 500 ms after cleanup. Review the observed error rate, spans,
logs and lock waits too. Injection status alone does not prove user impact.
Use `--scenario` to retry only failed cases.

## Compare diagnoses

The live investigator queries running backends. Its audit is in
`private/live-active.jsonl`. For a paired comparison, the separate study
client uses stdio MCP to retrieve observations captured during each fault.
Give diagnostic sessions only the alerts and their own inspection results.
Keep the raw files, other predictions and grading data private.

```powershell
python -m evaluation.live_lab.study --root $root alerts
python -m evaluation.live_lab.study --root $root inspect --case ID --mode gpt --tool logs
python -m evaluation.live_lab.study --root $root inspect --case ID --mode rca --tool metrics
python -m evaluation.live_lab.study --root $root inspect --case ID --mode memory --tool metrics
python -m evaluation.live_lab.study --root $root inspect --case ID --mode active
```

Each case and mode has four observation calls in total, including the
examples above. Available sources are metrics, logs, traces, locks and
Kubernetes pods. Metrics enable the RCA ranking, which uses relative
service latency as a proxy. This snapshot has no time-series correlation
or inferred call graph. A checkout alert alone returns no history.
Memory looks for specific signals such as a lock wait or a profile timeout
in observations already retrieved. It restricts results to reviewed examples
in the same environment and service. A matching signal is required even for
vector hits. Local Ollama and pgvector help rank matches when available,
with keyword search as a fallback. The synthetic signal catalog is specific
to this lab. Historical matches can suggest the next tool but cannot establish
the cause. An empty result leaves the remaining investigation budget intact.

Save one prediction per case in `pred/{mode}.jsonl` using the schema in
[alert_grade.py](../../tools/alert_grade.py). Give a separate grader only
`grading.jsonl` and follow the [grading contract](grade.py).

```powershell
python -m evaluation.live_lab.grade prepare --root $root
# After the grader returns grades.jsonl
python -m evaluation.live_lab.grade summarize --root $root
python -m evaluation.live_lab.history cleanup
```
