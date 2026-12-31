# Guided investigation lab

The lab runs nine randomized cases divided into four batches. Each case has
its own measured healthy baseline and an observed window. The standalone
faults exercise connection pool exhaustion, PostgreSQL row lock contention,
slow HTTP, CPU quota throttling, bounded memory pressure, and a local DNS
NXDOMAIN. Three additional cases cover concurrent pool and HTTP failures,
a healthy surge, and a DNS failure with resolver telemetry withheld. Some
historical records are plausible matches to the entry symptoms and describe
different causes from the current incident.

## Run locally

Use Python 3.12, the repository requirements, and a Docker engine with cgroup
v2. Ensure these images are already present locally before running:

- `postgres:17-alpine`
- `python:3.12.11-slim-bookworm`

```powershell
$env:PYTHONPATH = 'src'
py -3.12 -m evaluation.guided_lab generate --output C:/temp/guided-sample --seed 41
py -3.12 -m evaluation.guided_lab inspect --root C:/temp/guided-sample --mode monitoring --case all
py -3.12 -m evaluation.guided_lab inspect --root C:/temp/guided-sample --mode guided --batch BATCH_ID --budget 4
$env:RUN_GUIDED_DOCKER = '1'
py -3.12 -m unittest discover -s tests -p test_guided_lab.py -v
```

Use a fresh output directory for each run. The seed controls case and batch
assignment. Timestamps and measured performance depend on the host. Generation
uses two uniquely named containers and ephemeral loopback ports. The programs
contact only loopback, and the DNS server processes a single local test name.
The worker is limited to 0.25 CPUs, 64 MiB memory, and no additional swap; the
memory case touches a 40 MiB allocation under that cap. Docker removes the
containers and anonymous volumes when the run exits normally or raises.

## Blind evaluation

- `public/alerts.jsonl` contains opaque case IDs and entry SLIs.
- `public/batches.jsonl` lists the opaque batch IDs and their case IDs.
- `operator/observations.jsonl` contains the observed signal values and
  paired healthy baseline values, including empty results. HTTP measurements
  are empty when DNS prevented an HTTP attempt.
- `operator/history.jsonl` contains authored historical test records.
- `private/truth.jsonl` follows the exact truth schema in
  `tools/alert_grade.py`.

Export mode-specific CLI output to blind evaluators. Share the private truth
with graders only. Inspect prints one JSON array and never reads the truth.
Each mode exposes the same raw operator measurements. Existing and guided
call the installed investigation engine with the same catalog and probe
budget. RAG uses the existing investigation and includes the raw historical
record selected by the entry SLI. Guided passes only catalog keys from that
same record to the engine. Audit entries report history accesses, attempted
snapshot reads and measured wall time. The engine probes read captured
telemetry rather than live dependencies. The CLI requires no LLM.

For grading, put evaluator answers in `pred/<mode>.jsonl` at the dataset root.
Each answer has `case_id`, `service`, `function`, `mechanism`, `cause`,
`recovery`, `confidence`, and `evidence`. Confidence is `confirmed`,
`suspected`, or `abstain`. Use a grader configured for the four modes and
require one answer per case per mode. A memory observation measures cgroup
occupancy and request work; the experiment does not force OOM or establish
kernel reclaim behavior. The recovery fields give the grading rubric;
generation does not execute recovery.

## Expanded shadow study

Use a fresh directory. The expanded run measures 32 fault windows and four
healthy controls, each with a fresh baseline. It includes the original nine
scenarios. The additional cases combine the same fault families and vary
signal coverage. They are correlated variants, so report the original and
added subsets separately. The worker also samples anonymous memory growth
during a request because total cgroup usage includes other memory such as
the file cache.

```powershell
$env:PYTHONPATH = 'src'
$d = 'C:/temp/guided-expanded'
python -m evaluation.guided_lab generate --expanded --seed 7319 --output $d
python -m evaluation.guided_lab export-shadow-study --root $d --output "$d/blind.jsonl" --budget 4
```

The export replays each snapshot in three modes. Only guided passes history
keys to the investigation engine. Shadow records recommendations privately.
Export fails if shadow and existing (off) would show different evidence to
the evaluator. Independent model answers can still differ on identical inputs.
Keep `private/metadata.jsonl`, `private/truth.jsonl` and
`private/shadow-study-audit.jsonl` out of the diagnostic sessions.

Run `python -m evaluation.guided_lab.packets split --root $d`. Assign each
file under `packets/` to a separate evaluator. Each contains 12 distinct
cases with four rows per mode. Save answers under `answers/` with matching
filenames, using the prediction format above with `id` in place of `case_id`.

```powershell
python -m evaluation.guided_lab.packets join --root $d
python -m tools.alert_grade prepare --root $d --shadow-study
# Give only grading.jsonl to an independent grader. Save grades.jsonl under $d.
python -m tools.alert_grade summarize --root $d --shadow-study
```
