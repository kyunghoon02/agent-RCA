# Local kind lab

Run these commands from the repository root with Windows PowerShell and a local Docker engine in Linux container mode. The setup targets Windows x64 and keeps its versioned, checksum-verified tools and kubeconfig in the following directory.

```powershell
$lab = Join-Path $env:TEMP 'rca-live-lab'
powershell -NoProfile -ExecutionPolicy Bypass -File evaluation/live_lab/k8s/lab.ps1 setup
```

Setup creates the `rca-live-lab` kind cluster with a loopback API server and installs Chaos Mesh 2.8.10 in namespace `rca-live`. The controller is scoped to `rca-live` and the dashboard is disabled. The chart installs the daemon with the privileges required for network impairment inside the lab. Setup validates the experiment with a server-side dry run.

Build the app image locally, then deploy it with the observability configurations from `evaluation/live_lab/observability`.

```powershell
docker build -t agent-rca-live:local evaluation/live_lab/app
powershell -NoProfile -ExecutionPolicy Bypass -File evaluation/live_lab/k8s/lab.ps1 deploy
powershell -NoProfile -ExecutionPolicy Bypass -File evaluation/live_lab/k8s/lab.ps1 forward
```

Keep the forwarding command running while using the lab. Ctrl+C stops the forwards. Inspect `*-forward.log` and `*-forward.err.log` under the lab directory for listener status and errors.

| Service | Loopback port |
| --- | --- |
| Gateway | 18100 |
| Postgres | 18132 |
| Prometheus | 18190 |
| Loki | 18110 |
| Tempo HTTP API | 18120 |

The gateway exposes `GET /health` and `GET /checkout`. The test Postgres database, user and password are `lab`, `lab` and `isolated-lab`. In-cluster Tempo OTLP/HTTP is at `tempo:4318`.

To run the delay experiment after deployment, use the dedicated kubeconfig and context for each command. The manifest adds 650 ms of delay to traffic from profile pods to orders pods in `rca-live` for up to 120 seconds. Take a baseline before applying it and check recovery after deleting it.

```powershell
$kubectl = Join-Path $lab 'kubectl.exe'
$kube = @('--kubeconfig', (Join-Path $lab 'kubeconfig'), '--context', 'kind-rca-live-lab', '--namespace', 'rca-live')
& $kubectl @kube apply -f evaluation/live_lab/k8s/profile-delay.yaml
& $kubectl @kube describe networkchaos profile-delay
& $kubectl @kube delete -f evaluation/live_lab/k8s/profile-delay.yaml --ignore-not-found
```

Successful admission verifies the resource schema and webhook. Effective delay also requires the Docker host kernel to support `sch_netem` and the experiment controller to reconcile against running pods. Verify injection and removal in the experiment status and measure checkout during both phases.

To remove the cluster and its ephemeral data, stop port forwarding and then run:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File evaluation/live_lab/k8s/lab.ps1 delete
```

The downloaded tools and logs remain under the lab directory for reuse.
