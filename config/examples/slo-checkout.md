# Feature SLO and incident impact

Run from the repository root with `src` on `PYTHONPATH` or the package importable
in the current environment.

```sh
PYTHONPATH=src python tools/check_slo_impact.py config/examples/slo-checkout.json \
  --prometheus-url http://127.0.0.1:9090 \
  --incident-start 2026-12-31T00:01:00Z --incident-end 2026-12-31T00:16:00Z \
  --as-of 2026-12-31T00:19:00Z
```

Use `PROMETHEUS_URL` to supply the endpoint through the environment.
An endpoint that requires `PROMETHEUS_BEARER_TOKEN` must use HTTPS.
The CLI emits JSON. Exit 2 means invalid input. Query or evidence gaps are
represented by `unknown` and reasons in the report. The reusable entry point
is `assess_slo_impact(slo, query, as_of=..., incident_start=..., incident_end=...)`,
where `slo` is a validated `FeatureSLO` and `query` is a callable accepting
a PromQL expression and its whole-second Unix evaluation timestamp.

## Metric contract

Choose exact labels that isolate one feature and deployment. The counters
describe the same eligible request population, partitioned across scrape series
without replica duplication.

- `requests` increments once for every eligible request.
- `errors` increments once when the request meets the configured error definition.
- `slow` increments once when the request exceeds the configured latency threshold.
- `bad` increments once if the request meets either condition, including requests
  that meet both. Export `latency_threshold_ms` on `bad` and `slow`.

Initialize every counter at zero and expose it on each scrape. Use aggregate
dimensions such as service and instance. Keep user identifiers and other
personal data out of metric labels, Prometheus samples, the config, and reports.
For optional user impact, add a `users` object to the JSON with metric names in
`active` and `affected`. Expose each as one trusted aggregate gauge per scope
and completed incident window, with exact `incident_start`, `incident_end`
(Unix seconds) and `latency_threshold_ms` labels. Publish both gauges from the
same completed calculation. Deduplicate users upstream across instances and
both failure conditions. The gauges must be available at `as_of`. Follow the
source's privacy thresholds before exporting interval aggregates.

## Reading the report

Prometheus `sum(increase(...))` handles counter resets per scrape series.
Extrapolation to window boundaries can produce fractional estimated counts.
Every observed series must provide at least 80% of expected scrapes and at
least two samples. The request volume must also meet `min_requests`. The
sample gate can miss a shard absent across the entire window. Verify source
coverage and configure retention to cover the entire rolling budget and
incident interval.

Budget is evaluated at `as_of`. Allowed bad requests equal eligible requests
times the error budget fraction. Consumed fraction can exceed 1. Remaining
counts and fractions are floored at zero, with overspend reported separately.
Incident request impact is evaluated at the incident end. User ratio uses the
deduplicated active users of that same incident interval as its denominator.

Priority requires both windows of a tier to reach the burn threshold.

| Priority | Short window | Long window | Threshold |
| --- | --- | --- | --- |
| page | 5 minutes | 1 hour | 14.4 |
| page | 30 minutes | 6 hours | 6 |
| ticket | 2 hours | 3 days | 1 |

A definite page takes precedence. If a higher tier cannot be decided, the
overall priority is unknown. The alert example emits independent tier alerts
and uses the concrete checkout selectors and thresholds from the example.
Route concurrent alerts according to priority in the consuming alert manager.

```sh
promtool check rules config/examples/slo-checkout-alerts.yaml
promtool test rules config/examples/slo-checkout-alerts.test.yaml
```
