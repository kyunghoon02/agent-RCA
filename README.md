<h1 align="center">Agent RCA</h1>

<p align="center">
  <strong>Trace a spike in errors or latency to the services involved. See the evidence behind each diagnosis.</strong>
</p>

<p align="center">
  <a href="https://github.com/kyunghoon02/agent-RCA/actions/workflows/ci.yml"><img src="https://github.com/kyunghoon02/agent-RCA/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="platform/standalone/README.md"><img src="https://img.shields.io/badge/runtime-Docker%20Compose-2463eb" alt="Docker Compose"></a>
  <a href="discovery/README.md"><img src="https://img.shields.io/badge/traces-OpenTelemetry-805400" alt="OpenTelemetry"></a>
  <a href="mcp/SCOPED_HTTP.md"><img src="https://img.shields.io/badge/MCP-read--only-126c54" alt="Read-only MCP"></a>
</p>

**English** · [한국어](README.ko.md)　 |　 [Quick start](#quick-start) · [How it works](#how-it-decides) · [Evaluation](#evaluation) · [Operations](platform/standalone/README.md)

Agent RCA turns Prometheus alerts into incident reports for services running on Docker, VMs or Kubernetes. It follows calls across services, compares each hop with its baseline and links conclusions to the observations that support them.

![Checkout report showing the missing ConfigMap and the next recovery check](assets/viewer-rca-conclusive.png)

**Why did checkout stop serving requests?** In this local Viewer demo, revision 8 of `checkoutservice` referenced a ConfigMap named `checkout-settings` that did not exist. Kubernetes could not start the containers, leaving zero available replicas.

<details>
<summary>See the evidence behind the diagnosis and a second case where the cause remains open</summary>

In **Evidence**, select **Cited by Report** to see the five observations the report used. They connect the deployment change to the Pod’s `CreateContainerConfigError` and the missing ConfigMap.

![Five cited observations grouped by Deployment, Pod and ConfigMap](assets/viewer-evidence-traceability.png)

In a second demo, the error rate for `POST /cart/checkout` rose from 0.2% to 11%. The report shows `ABSTAIN` and identifies what to check next. The team needs traces from the incident window and frontend logs to test whether a dependency failed.

![Checkout error spike with an unresolved hypothesis and the missing trace and log evidence](assets/viewer-abstain.png)

</details>

## Quick Start

With the [standalone prerequisites](platform/standalone/README.md#cli로-연결-준비하기) installed, run `./agent-rca init` in a terminal (`.\agent-rca.cmd init` on Windows). Choose a service and skip any optional connections you want to set up later. Run `./agent-rca status` to review the settings and `./agent-rca doctor` to check connectivity before starting.

| Goal | What you need | Guide |
| --- | --- | --- |
| Try 15 controlled scenarios locally | Docker Compose and Python | [Fault lab and scoring](evaluation/fault_lab/README.md) |
| Check a project's monitoring coverage | Python and access to Prometheus | [Setup CLI](platform/standalone/README.md#cli로-연결-준비하기) |
| Connect a service running on a VM or laptop | Docker Compose, existing Prometheus and Alertmanager instances | [Standalone runtime](platform/standalone/README.md) |
| Investigate error rates or p95 latency | A YAML adapter defining the service metrics, call paths and alerts | [Service adapter examples](config/examples/README.md) |
| Discover call paths from traffic | OpenTelemetry spans and a configured service scope | [Call path discovery](platform/standalone/README.md#opentelemetry-호출-경로-수집) |
| Inspect past incidents, call paths and recovery checks | A running Viewer API and the read-only Go MCP server | [Local connection](platform/standalone/README.md#로컬-mcp-연결) · [Investigation tools](platform/standalone/README.md#mcp로-장애-조사하기) |
| Rebuild the Kubernetes reference environment | GCP, Terraform and Ansible | [Infrastructure](infra/terraform/README.md) · [Cluster deployment](automation/ansible/README.md) |

Several setup guides are in Korean. The standalone stack runs without
Kubernetes and relies on your existing monitoring infrastructure. For live
model analysis, choose Anthropic and set `ANTHROPIC_API_KEY` in the environment
that runs the CLI. Knowledge search defaults to keywords and needs no model.
For [semantic search](platform/standalone/README.md#임베딩-선택), choose local Ollama
or opt in to sending indexed content and queries to OpenAI. Keep the Viewer on a private network.

<details>
<summary>Run the checks locally · Python 3.12, Git and Make</summary>

From the repository root on Linux or WSL, use Python 3.12 with `venv`, Git
and Make. These commands install development dependencies, check documentation
links and run the core validation suite. They do not start a live deployment.

```bash
make bootstrap-dev
make validate-docs
make validate-core
```

For database integration tests, point `POSTGRES_TEST_DSN` at a disposable
PostgreSQL database. For incident memory tests, use a separate empty database
with pgvector, set `PGVECTOR_TEST_DSN` and run `make test-incident-memory`.
The optional [local retrieval checks](knowledge/README.md#로컬-하이브리드-검색)
require two Ollama models and `RUN_LOCAL_OLLAMA_TESTS=1`.

</details>

## How It Decides

An alert defines the affected service, time window and symptom. The alert
name cannot establish a cause.

1. **Collect evidence.** Read-only [providers](contracts/providers.md) query
   telemetry within the incident scope. The [evidence builder](src/incident_platform/evidence.py)
   checks provenance, redaction and the [evidence schema](contracts/schemas/evidence-item.schema.json).
2. **Locate the failure.** The [resolver](src/incident_platform/localization.py)
   follows service relationships as they existed during the incident. It
   freezes the relevant entities, paths, evidence and collection gaps so
   later changes cannot alter the investigation.
3. **Investigate.** The agent can inspect evidence and operational references
   through two read-only tools, `inspect_evidence` and `inspect_reference`.
   A runbook can suggest a hypothesis. Only incident evidence can prove it.
4. **Check the draft.** The [Evidence Gate](src/incident_platform/agent_rca.py)
   verifies cited IDs against the frozen snapshot and checks the required
   observations for each registered cause.

| Outcome | What the operator sees |
| --- | --- |
| Supported diagnosis | A report with the cause and its supporting evidence. |
| Insufficient evidence | An accepted `inconclusive` report displayed as `ABSTAIN`, with open hypotheses and missing evidence when available. |
| Invalid draft or unsupported claim | A failed investigation with an audit record. The gate rejects the draft. |

A report can rank up to three services even when the cause is unknown.
[KRCA-style drilldown](contracts/krca-drilldown.md) examines how errors or
latency propagate between APIs. Service adapters instead rank changes in
service-level indicators (SLIs) against a baseline. Both rankings guide
further investigation.

## Beyond the first alert

| Operator question | Where to look |
| --- | --- |
| Which call took the most time? | [Sampled request paths](discovery/README.md) show how much latency each hop contributed. |
| Where did errors start? | [Cross-service investigation](platform/standalone/README.md#서비스-순위와-조사-순서) compares onset times along the call path and shows possible propagation. |
| Did a recent deployment touch the affected function? | [Deployment correlation](platform/standalone/README.md#배포와-함수-변경-대조) links observations to changed lines in a local Git checkout. A match alone cannot establish cause. |
| How many requests were affected? | [Feature SLOs](config/examples/slo-checkout.md) track failed requests and error budget consumption. |
| Has this happened before? | [Incident Memory](knowledge/README.md) combines keyword and vector search with optional local embeddings. |
| Did the fix work? | [Recovery checks](platform/standalone/README.md#복구-조치-후-sli-확인) compare post-action metrics and check that traffic is still flowing. |
| Can teammates investigate from their own clients? | [Scoped MCP](mcp/SCOPED_HTTP.md) grants read-only access to selected services and tools through dedicated Viewers. |

## Architecture

PostgreSQL stores incidents, leased work items and the
[temporal graph](contracts/graph/stategraph-model.yaml). The workers collect
and validate evidence before projecting it into the graph. The
[Viewer](contracts/viewer.md) exposes the saved investigation through a
read-only API and UI. Reports can include English and Korean text.

The agent worker calls Claude through the Messages API with bounded tool
calls, tokens and runtime. The current model is `claude-fable-5-2`.
The optional knowledge vector sync tool uses `OPENAI_API_KEY` separately.

<details>
<summary>Kubernetes reference architecture and deployment</summary>

```mermaid
flowchart LR
    subgraph T[Fault target domain]
        APP[Online Boutique and Chaos Mesh]
        K[Kubernetes API and Events]
        H[Cilium and Hubble Relay]
        FW[Prometheus, Alloy and OTel forwarders]
        APP --> FW
    end

    subgraph O[Observability domain]
        P[Prometheus]
        L[Loki]
        TP[Tempo]
        AM[Alertmanager]
    end

    subgraph C[RCA control domain]
        RX[Authenticated Receiver]
        Q[(PostgreSQL Incident and Work Queue)]
        CW[Collection Worker]
        EB[EvidenceBuilder]
        PJ[Domain Projectors]
        SG[(Temporal StateGraph)]
        AO[Agent RCA and Evidence Gate]
        R[Accepted RCA Report including ABSTAIN]
        F[FAILED and rejection audit]
    end

    FW -->|remote write| P
    FW -->|logs| L
    FW -->|OTLP traces| TP
    P -->|alert rules| AM
    AM -->|private authenticated webhook| RX
    RX --> Q --> CW --> EB --> PJ --> SG --> AO
    AO -->|accepted| R
    AO -->|rejected| F
    P --> CW
    L --> CW
    K --> CW
    H -->|private bounded flow query| CW
```

## Reference Runtime

The evaluation used three single-node Kubernetes clusters on GCP, one each
for the [Online Boutique workload](platform/online-boutique/README.md),
[observability](platform/observability/README.md) and RCA control plane.
The setup used Cilium, Hubble, Prometheus, Alertmanager, Loki, Tempo and
PostgreSQL 17.6. See the [private Hubble UI guide](platform/observability/README.md#hubble-ui)
for access during a deployment.

</details>

<details>
<summary>Network fault experiment · a healthy endpoint and three failed lookups</summary>

### Network Fault Evidence: Hubble UI

In a separate experiment, a Cilium policy blocked traffic from `frontend`
to `productcatalogservice:3550/TCP`. The health endpoint still returned
HTTP 200 while all three product lookups timed out. All three succeeded
after the policy was removed.

![Hubble service map and flow details for a policy denial on port 3550](assets/hubble-policy-denied-full-map.png)

The red dashed marker and the selected flow show a policy denial. The map
combines observations across the UI session. The 18 denied flows recorded
during the test cannot be mapped one-to-one to individual requests.

The [controlled experiment](platform/observability/README.md#controlled-network-evidence-verification)
verified evidence collection. The separate [network diagnosis extension](contracts/network-policy-rca.md)
has only been tested with local fixtures and is disabled by default. Run
`make test-network-policy-rca` to check that path. It correlates policy
denials with client error counts and reports partial evidence because flow
retention and individual request attribution remain uncertain.

</details>

## Evaluation

The evaluation harness kept ground truth separate from the agent and
scored completed predictions against predefined scenarios.

| Experiment | Observed result |
| --- | --- |
| Same 20 cases before and after a revision | Expected outcomes rose from 9/20 to 20/20. Both runs abstained on all five no-fault controls. |
| Holdout variants and a later repeat | 12/12 and 11/12 matched expectations. One draft failed schema validation. |
| Structured output on previously used cases | 8/8 reports passed the gate. |
| One OOM incident detected by Prometheus | 27 seconds from incident receipt to report acceptance. |

**Scope matters.** These runs covered three Kubernetes fault types and a
no-fault control in one environment. A deterministic baseline also matched
20/20 expected outcomes on the original matrix. The results establish
neither production accuracy nor an advantage over rules.

The historical runs used `gpt-5.6-luna`. The current Claude worker passed
one separate fixture smoke test in 21.9 seconds with two model calls and
two tool calls. The full matrix has yet to be repeated with this worker.

See the [evaluation record](evaluation/REPORT.md), [original protocol](evaluation/preregistration.yaml)
and [holdout protocol](evaluation/holdout-v1-preregistration.yaml) for the
test conditions and failures.

<details>
<summary>Known limitations and deployment boundaries</summary>

## Known Limitations

- The gate recognizes a limited set of causes. Multi-factor incidents and
  unfamiliar cluster layouts have not been evaluated.
- OpenTelemetry spans support call path discovery. There is no general
  trace evidence provider. Application log comparisons use configured patterns.
- The reference deployment lacks high availability, automated credential
  rotation and scheduled database backups. The Viewer has no built-in
  session authentication or role-based access control.
- Agent RCA does not apply remediation. Operators decide what to change.

</details>

## Documentation

Start with the [runtime scope](config/project-scope.yaml) and
[collection pipeline](src/incident_platform/collectors.py). The
[contracts](contracts/) and [configuration](config/) define the rules
checked by the implementation. The [Korean README](README.ko.md) includes
the detailed walkthrough, alert thresholds and deployment notes.
