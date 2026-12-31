# Active investigation blind evaluation

From the repository root, run:

```sh
python tools/evaluate_active_investigation.py --output active-evaluation.json
python -m unittest tests.test_active_evaluation
```

The CLI collects each batch before running the investigator and opens
`ground_truth.json` after all findings have been returned. The investigator receives
only the service, time window and measurement probes. The capture timestamps
are shared fixed scenario timestamps. Wall-clock measurements vary by machine.

Local runs include a bounded semaphore acquisition under held capacity and a
SQLite write contending with a separate connection's write transaction. Each
has a healthy control using the same operation. The runner checks acquisition
and SQL outcomes before scoring. Each run uses one attempted request, so its
rates express the single request outcome. Synthetic runs cover an unregistered
fault, missing utilization, conflicting sensors, and simultaneous unrelated
changes. The original case IDs retain their `local` and `synthetic` groups.
For runs 03 and 04, `lock_conflict` is 1 when the SQLite request returns
`SQLITE_BUSY` and 0 when it succeeds. `latency_ms` is the elapsed request
time and `error_rate` is the observed request outcome.

The `extended_local` group contains runs 09 and 10. A worker holds the
single slot during run 09 and a separate worker requests it. Run 10 uses the
same request path with the slot free. Under the pool condition lock, the
request samples occupied capacity at arrival and counts outstanding waiters
when it joins the queue. The request measures elapsed time to acquisition or
timeout. One request runs per case, so its timeout outcome is the timeout
rate. The `extended_synthetic` group contains runs 11 and 12, which cover
elevated latency and errors with no observed lock conflict, and 95% pool
utilization with minimal average queue depth and near-baseline wait.

Scores match unique (family, subject, role) triples within each case:

- Confirmed precision divides correct confirmations by all confirmations.
- Confirmed coverage divides correct confirmations by all labeled causes.
- False confirmation rate divides cases with an incorrect confirmation by all
  cases. The report also gives the number of individual incorrect confirmations.
- Normal false confirmation rate divides healthy controls with an incorrect
  confirmation by healthy controls in the group. Runs 02, 04, 10, and 12
  qualify. The conflicting-sensor case remains in the all-case denominator.
- Abstention rate divides cases without a confirmation by all cases, including controls.
- Hypothesis hit rate divides labeled causes matched at suspected, likely, or
  highly likely by all labeled causes left without a matching confirmation.
- A ratio with a zero denominator has a null value.

The unregistered causes count toward coverage and hypothesis denominators.
Healthy and conflicting-control cases have no labeled cause. Keep the labels
fixed when running or comparing investigators. Compare against reports from
before the SQLite observation change by case ID. Runs 03 and 04 now supply
`lock_conflict`, so their inputs differ from earlier reports.
