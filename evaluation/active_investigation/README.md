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
changes. Both groups are reported separately.

Scores match unique (family, subject, role) triples within each case:

- Confirmed precision divides correct confirmations by all confirmations.
- Confirmed coverage divides correct confirmations by all labeled causes.
- False confirmation rate divides cases with an incorrect confirmation by all
  cases. The report also gives the number of individual incorrect confirmations.
- Abstention rate divides cases without a confirmation by all cases, including controls.
- Hypothesis hit rate divides labeled causes matched at suspected, likely, or
  highly likely by all labeled causes left without a matching confirmation.
- A ratio with a zero denominator has a null value.

The unregistered cause counts toward coverage and hypothesis denominators.
Healthy and conflicting-control cases have no labeled cause. Keep the labels
fixed when running or comparing investigators.
