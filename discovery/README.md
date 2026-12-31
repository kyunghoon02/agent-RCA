# OTLP Discovery Agent

The agent receives OTLP HTTP traces at POST /v1/traces and posts aggregated
API and dependency observations to POST /v1/discovery/batches on the configured
backend origin. Both directions use the same Bearer token.

From the repository root, build and run the container:

    docker build -t agent-rca-discovery ./discovery
    docker run --rm --env-file discovery.env -p 127.0.0.1:4318:4318 agent-rca-discovery

Provide an environment file with these values:

| Variable | Value |
| --- | --- |
| DISCOVERY_ENVIRONMENT | Required, for example production |
| DISCOVERY_CLUSTER_ID | Required, for example single-host |
| DISCOVERY_NAMESPACE | Required, for example app |
| DISCOVERY_TOKEN | Required, 32 to 4096 printable ASCII characters without spaces |
| DISCOVERY_BACKEND_URL | Required HTTP or HTTPS origin reachable from the container, for example http://host.docker.internal:8080 on Docker Desktop |
| DISCOVERY_LISTEN | Defaults to :4318 |
| DISCOVERY_FLUSH_SECONDS | Defaults to 30. Accepted range is 1 to 300 seconds. |

For a Collector on the host, configure this exporter and add discovery to the
traces pipeline exporters. For a Collector sharing a Docker network, use the
agent container's hostname in traces_endpoint.

    exporters:
      otlphttp/discovery:
        traces_endpoint: http://127.0.0.1:4318/v1/traces
        headers:
          Authorization: "Bearer ${env:DISCOVERY_TOKEN}"

Use TLS termination for ingress across hosts and an HTTPS backend origin when
the backend is across an untrusted network. Set the Collector's resource
attributes to the intended scope, especially when one Collector handles multiple
environments.

## Estimating request latency

Enable `DISCOVERY_CRITICAL_PATH_ENABLED=1` on the collector after upgrading
the backend to accept `critical_paths`. Leave it unset to send only API and
dependency counts. Sampling affects the detailed paths only.

For each sampled request, the collector attributes each interval to one
operation. A nested operation takes that time out of its parent. When siblings
overlap, the one finishing last gets the overlap. For example, if two calls
start together and finish after 40 ms and 70 ms, they account for 70 ms in
total. This estimates the synchronous path from span timing. It cannot tell
which result the application actually waited for. Instrument pool acquisition
and query execution separately to distinguish connection waits from SQL time.

Errors take priority, followed by requests lasting at least 500 ms. As the
in-memory span count grows, fewer ordinary traces qualify. A batch contains
at most 32 paths with up to 32 contributions each. Traces over 128 spans
fall back to the root duration and are marked `incomplete`. Late spans do not
revise published estimates. Use unsampled request metrics for SLO calculations.

## Monitoring

`GET /healthz` checks that the receiver responds. It does not verify backend delivery.
Scrape `GET /metrics` on the same port using the receiver's bearer token. Mount a
file containing only the token into Prometheus and restrict access to that file.

```yaml
scrape_configs:
  - job_name: discovery
    authorization:
      credentials_file: /run/secrets/discovery_token
    static_configs:
      - targets: ["discovery:4318"]
```

Use the Compose service name above only from the same network. Load the
[discovery alert rules](../config/examples/discovery-alerts.yaml) in Prometheus.
The rules cover scrape failure, dropped batches, stalled delivery and rejected
requests. Check the application's request rate alongside the receiver counters.
If the application is busy but accepted spans stop increasing, inspect sampling,
instrumentation and the exporter. A quiet receiver alone cannot distinguish
idle traffic from a broken upstream pipeline.

## Instrumentation and aggregation

- Each resource needs a stable service.name. Use ASCII letters, digits, periods,
  underscores or hyphens, starting with a letter or digit. Scope identifiers have
  the same format. Scope attributes, when supplied, must match the configured
  values. Accepted keys are deployment.environment.name, deployment.environment,
  k8s.cluster.name, k8s.namespace.name, discovery.environment,
  discovery.cluster_id and discovery.namespace.
- SERVER spans identify APIs through http.request.method (or legacy http.method)
  and http.route. An INTERNAL span can explicitly declare discovery.operation
  with the value GET /orders/{id}. For a single-process service, mark selected
  INTERNAL and CLIENT spans with stable dotted operation labels. For example,
  a SERVER span for GET /orders/{id} can have an INTERNAL child labeled
  `func.orders.load` and a CLIENT grandchild labeled `db.orders.select`.
  This records two dependencies within the same service. Use a fixed label
  such as `external.pay.authorize` for an outbound call. Never include SQL,
  customer identifiers, or request-specific values in labels.
- Supply route templates from trusted instrumentation and replace user-specific
  segments with named placeholders. The agent ignores span names, URL and path
  fields, query strings, and arbitrary attributes. It validates route shape and
  rejects common raw path forms. Static segments in http.route and
  discovery.operation are trusted instrumentation labels, so instrumentation
  must keep personal data out of those attributes and service.name.
- Cross-service dependencies use the downstream SERVER's parent CLIENT and the nearest
  qualifying source API in that client's ancestry, confined to the client
  service. Missing or ambiguous API metadata can leave an API observation
  without a dependency. Distinct downstream SERVER spans count as distinct
  attempts. Duplicate deliveries of a trace ID and span ID count once.
- observed_at is the UTC start of the observation window containing the span's
  start time. Windows close after one full additional interval. An edge belongs
  to the downstream span's window. Each batch includes both endpoints and
  counts each distinct API observation present in the batch. A source span may
  appear in multiple batches if its calls cross windows or the row limit splits
  a window. trace_count is the number of distinct trace IDs for the edge within
  that batch.
- Each batch holds up to 1,000 API rows and 1,000 edge rows. There are at most
  50,000 retained spans, expiring after the larger of five minutes and three
  flush intervals. The receiver allows four concurrent requests, 4 MiB bodies
  before and after gzip decompression, and 10,000 spans per request. Late
  observations for closed windows cannot be published.
- In the default memory mode the agent holds up to 32 queued outgoing batches and one batch being sent.
  Timeouts, HTTP 408, 429 and 5xx retry up to four times with the same body and
  batch ID. Other non-2xx responses drop the batch and log the status. Queue
  overflows and rejected spans are logged. State lives in memory and is lost
  on restart.

## Durable delivery on Linux

Set `DISCOVERY_SPOOL_DIR` to a persistent directory owned by the collector.
Only one collector can use a directory at a time. The collector writes the
aggregated request body and a checksum before delivery. A restart replays
pending batches with their original IDs. The backend deduplicates by batch ID.
Temporary failures back off from one second to one minute. A successful
response removes the file. Corrupt files and permanent failures go into
quarantine. Check the spool alerts before discarding any quarantined records.

The defaults are 128 batches and 64 MiB. Adjust `DISCOVERY_SPOOL_MAX_BATCHES`
and `DISCOVERY_SPOOL_MAX_BYTES` to cover expected outages. A full or unavailable
disk can still lose batches. Spans waiting for aggregation are held in memory.
