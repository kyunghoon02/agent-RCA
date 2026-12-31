"""Read-only onboarding checks and explicit local standalone startup."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "platform" / "standalone" / "compose.yaml"
IMAGE_OVERRIDE = ROOT / "tools" / "agent_rca_compose.yaml"
EXAMPLES = ROOT / "config" / "examples"
CREDENTIALS = (
    "POSTGRES_PASSWORD", "VIEWER_POSTGRES_PASSWORD",
    "WEBHOOK_BEARER_TOKEN", "VIEWER_BEARER_TOKEN",
)
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")
LABEL = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
LIMIT = 500
TIMEOUT = 5
sys.path.insert(0, str(ROOT / "src"))


class CheckError(Exception):
    """A diagnostic safe to include in CLI output."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def endpoint(value):
    if not isinstance(value, str) or re.search(r"""[\s$#"'\\]""", value):
        raise CheckError("Use an HTTP(S) base URL without credentials or a query.")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise CheckError("Use a valid HTTP(S) host and port.") from None
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.query or parsed.fragment):
        raise CheckError("Use an HTTP(S) base URL without credentials or a query.")
    if port == 0:
        raise CheckError("Use a nonzero port in the base URL.")
    return value.rstrip("/")


def name(value):
    if not isinstance(value, str) or not NAME.fullmatch(value):
        raise CheckError("Use 1–63 letters, digits, periods, underscores or hyphens for scope names.")
    return value


def private_write(path, content):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                   "w", encoding="utf-8", newline="\n") as file:
        file.write(content)


def init(args, project):
    import yaml
    from incident_platform.krca_runtime import load_krca_runtime_config

    config = {
        "prometheus_url": endpoint(args.prometheus_url),
        "viewer_url": endpoint(args.viewer_url) if args.viewer_url else "",
        "environment": name(args.environment),
    }
    cluster = name(args.cluster)
    namespace = name(args.namespace)
    runtime_url = endpoint(args.runtime_prometheus_url or args.prometheus_url)
    host = urlsplit(runtime_url).hostname
    if not args.runtime_prometheus_url and host in {"localhost", "127.0.0.1", "::1"}:
        address = f"[{host}]" if ":" in host else host
        runtime_url = runtime_url.replace(f"://{address}", "://host.docker.internal", 1)
    adapter = yaml.safe_load((EXAMPLES / "standalone-adapter.yaml").read_text(encoding="utf-8"))
    adapter.update(cluster_id=cluster, namespace=namespace)
    if args.cluster_label:
        if (not LABEL.fullmatch(args.cluster_label)
                or args.cluster_label in {"namespace", "service", "operation", "le", "__name__"}):
            raise CheckError("Choose a distinct Prometheus label for the cluster.")
        prometheus_config = adapter["prometheus"]
        prometheus_config["labels"]["cluster"] = args.cluster_label
        prometheus_config["queries"] = {
            key: query.replace("by (namespace", f"by ({args.cluster_label}, namespace")
            for key, query in prometheus_config["queries"].items()
        }
    profile = adapter["profiles"][0]
    if any(not item.strip() for item in (args.service, args.operation)):
        raise CheckError("Provide a service and operation name.")
    profile["alerting_api"] = {"service": args.service, "operation": args.operation}
    profile["resource_names"] = [args.service]
    profile["alert_bindings"][0]["alertname"] = name(args.alertname)
    env = {
        "ADAPTER_CLUSTER_ID": cluster, "ADAPTER_NAMESPACE": namespace,
        "PROMETHEUS_BASE_URL": runtime_url, "WEBHOOK_BIND_ADDRESS": "127.0.0.1",
        "WEBHOOK_PORT": str(args.webhook_port), "VIEWER_PORT": str(args.viewer_port),
    }
    validate_ports(env)
    env.update({key: secrets.token_hex(32) for key in CREDENTIALS})
    files = []
    try:
        project.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        raise CheckError("Project path already exists. Choose a new --project-dir.") from None
    try:
        for filename, content in {
            "adapter.yaml": yaml.safe_dump(adapter, sort_keys=False),
            "project.json": json.dumps(config, indent=2) + "\n",
            ".env": "".join(f"{k}={v}\n" for k, v in env.items()),
        }.items():
            path = project / filename
            private_write(path, content)
            files.append(path)
        try:
            load_krca_runtime_config(project / "adapter.yaml")
        except ValueError:
            raise CheckError("Service or operation name does not fit the runtime adapter schema.") from None
    except Exception:
        for path in files:
            path.unlink()
        project.rmdir()
        raise
    return {"status": "initialized", "files": ["adapter.yaml", "project.json", ".env"]}, 0


def validate_ports(env):
    ports = [env.get(key, "") for key in ("WEBHOOK_PORT", "VIEWER_PORT")]
    if any(not p.isascii() or not p.isdecimal() or not 1 <= int(p) <= 65535 for p in ports):
        raise CheckError("Set WEBHOOK_PORT and VIEWER_PORT to valid port numbers.")
    if int(ports[0]) == int(ports[1]):
        raise CheckError("Choose different webhook and Viewer ports.")


def load_project(project):
    from incident_platform.krca_runtime import load_krca_runtime_config

    config = json.loads((project / "project.json").read_text(encoding="utf-8"))
    adapter_file = project / "adapter.yaml"
    adapter = load_krca_runtime_config(adapter_file)
    endpoint(config["prometheus_url"])
    if config.get("viewer_url"):
        endpoint(config["viewer_url"])
    name(config["environment"])
    return config, adapter


def compose_env(project, adapter):
    env = {}
    expected = {*CREDENTIALS, "ADAPTER_CLUSTER_ID", "ADAPTER_NAMESPACE",
                "PROMETHEUS_BASE_URL", "WEBHOOK_BIND_ADDRESS", "WEBHOOK_PORT", "VIEWER_PORT"}
    for line in (project / ".env").read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or key not in expected or key in env:
            raise CheckError("Keep only the generated settings in the project .env.")
        env[key] = value
    if any(not re.fullmatch(r"[A-Za-z0-9]{16,}", env.get(key, "")) for key in CREDENTIALS):
        raise CheckError("Set each .env credential to at least 16 letters or digits.")
    if (env.get("ADAPTER_CLUSTER_ID"), env.get("ADAPTER_NAMESPACE")) != (
            adapter.cluster_id, adapter.namespace):
        raise CheckError("Match .env scope to adapter.yaml.")
    if env.get("WEBHOOK_BIND_ADDRESS") != "127.0.0.1":
        raise CheckError("Set WEBHOOK_BIND_ADDRESS=127.0.0.1 for local startup.")
    validate_ports(env)
    endpoint(env.get("PROMETHEUS_BASE_URL"))
    if adapter.logs is not None:
        raise CheckError("Use standalone Compose directly for adapters requiring Loki.")
    return env


def read_json(base, path, params, token=None):
    request = Request(f"{endpoint(base)}{path}?{urlencode(params)}")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with build_opener(NoRedirect()).open(request, timeout=TIMEOUT) as response:
            data = response.read(2_000_001)
        if len(data) > 2_000_000:
            raise CheckError("Response exceeded 2 MB. Narrow the monitored scope.")
        payload = json.loads(data)
    except HTTPError as error:
        if error.code in (401, 403):
            raise CheckError(f"HTTP {error.code}. Check read permissions and authentication.") from None
        raise CheckError(f"HTTP {error.code}. Check the endpoint and its API configuration.") from None
    except (OSError, ValueError) as error:
        raise CheckError("Endpoint unavailable or returned invalid JSON. Check URL and network.") from None
    if not isinstance(payload, dict):
        raise CheckError("Endpoint returned an invalid response object.")
    return payload


def prometheus(config, query_type, params):
    payload = read_json(config["prometheus_url"], f"/api/v1/{query_type}", params,
                        os.environ.get("AGENT_RCA_PROMETHEUS_READ_TOKEN"))
    if payload.get("status") != "success":
        raise CheckError("Prometheus rejected the request. Check scope and query configuration.")
    return payload.get("data")


def discovery_series(config, adapter):
    spec = adapter.query_spec
    scope = {spec.namespace_label: adapter.namespace}
    if spec.cluster_label and spec.cluster_id:
        scope[spec.cluster_label] = spec.cluster_id
    match = ",".join([
        *(f"{key}={json.dumps(value)}" for key, value in scope.items()),
        f'{spec.service_label}=~".+"', f'{spec.operation_label}=~".+"',
    ])
    now = time.time()
    series = prometheus(config, "series", {
        "match[]": "{" + match + "}", "start": now - 900, "end": now, "limit": LIMIT + 1,
    })
    if not isinstance(series, list):
        raise CheckError("Prometheus series response is malformed.")
    candidates = {}
    scoped = [labels for labels in series[:LIMIT] if isinstance(labels, dict)
              and all(labels.get(key) == value for key, value in scope.items())]
    for labels in scoped:
        service = labels.get(spec.service_label)
        operation = labels.get(spec.operation_label)
        metric = labels.get("__name__")
        if all(isinstance(value, str) and value for value in (service, operation, metric)):
            candidates.setdefault((service, operation), set()).add(metric)
    return {
        "truncated": len(series) > LIMIT,
        "window_seconds": 900,
        "candidates": [
            {"service": service, "operation": operation, "metrics": sorted(metrics)}
            for (service, operation), metrics in sorted(candidates.items())
        ],
    }


def graph(config, adapter):
    payload = read_json(config["viewer_url"], "/api/v1/discovery/graph", {
        "environment": config["environment"], "namespace": adapter.namespace,
        "cluster_id": adapter.cluster_id,
        "as_of": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }, os.environ.get("AGENT_RCA_VIEWER_READ_TOKEN"))
    if not all(isinstance(payload.get(key), list) for key in ("apis", "edges")):
        raise CheckError("Viewer graph response is malformed.")
    api_keys = ("service", "operation", "state")
    edge_keys = ("source_service", "source_operation", "target_service", "target_operation", "state")
    result = {"truncated": any(len(payload[key]) > LIMIT for key in ("apis", "edges"))}
    for key, fields in (("apis", api_keys), ("edges", edge_keys)):
        result[key] = [
            {field: item[field] for field in fields if isinstance(item.get(field), str)}
            for item in payload[key][:LIMIT] if isinstance(item, dict)
        ]
    return result


def discover(config, adapter):
    result = {}
    failed = False
    sources = [("prometheus", discovery_series)]
    if config.get("viewer_url"):
        sources.append(("viewer_graph", graph))
    for key, read in sources:
        try:
            result[key] = {"status": "ok", **read(config, adapter)}
        except CheckError as error:
            result[key] = {"status": "error", "detail": str(error)}
            failed = True
    if not config.get("viewer_url"):
        result["viewer_graph"] = {"status": "skipped", "detail": "Set viewer_url in project.json."}
    return result, 1 if failed else 0


def has_sample(config, adapter, api, metric):
    spec = adapter.query_spec
    expected = spec.expected_labels(adapter.namespace, api)
    data = prometheus(config, "query", {
        "query": spec.scoped_expression(spec.template_for(metric), adapter.namespace, api),
        "limit": 2,
    })
    if not isinstance(data, dict) or data.get("resultType") != "vector":
        raise CheckError("Prometheus query did not return an instant vector.")
    rows = data.get("result")
    if not isinstance(rows, list):
        raise CheckError("Prometheus vector response is malformed.")
    if len(rows) != 1:
        return False
    try:
        row = rows[0]
        return (all(row["metric"].get(key) == value for key, value in expected.items())
                and math.isfinite(float(row["value"][1])))
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return False


def docker_call(command, env, timeout=15):
    try:
        return subprocess.run(command, env=env, timeout=timeout, check=False,
                              capture_output=True, text=True, encoding="utf-8", errors="replace")
    except FileNotFoundError:
        raise CheckError("Install Docker with the Compose v2 plugin.") from None
    except (OSError, subprocess.TimeoutExpired):
        raise CheckError("Docker command failed or timed out. Check local Docker access.") from None


def compose_command(project, values):
    # Explicit interpolation values and environment prevent loading settings from
    # the invoking shell or a .env belonging to the checkout.
    interpolation = set(re.findall(r"\$\{([A-Z_0-9]+)", COMPOSE.read_text(encoding="utf-8")))
    blocked = interpolation | {
        "DOCKER_HOST", "DOCKER_CONTEXT", "BUILDKIT_HOST", "BUILDX_BUILDER",
        "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH",
        "AGENT_RCA_PROMETHEUS_READ_TOKEN", "AGENT_RCA_VIEWER_READ_TOKEN",
    }
    env = {key: value for key, value in os.environ.items()
           if key.upper() not in blocked and not key.upper().startswith("COMPOSE_")}
    env.update(values)
    env["ADAPTER_FILE"] = str(project / "adapter.yaml")
    context = docker_call(["docker", "context", "show"], env)
    if context.returncode or not NAME.fullmatch(context.stdout.strip()):
        raise CheckError("Select a local Docker context.")
    docker = ["docker", "--context", context.stdout.strip()]
    inspected = docker_call(docker + ["context", "inspect", "--format",
                                      "{{.Endpoints.docker.Host}}"], env)
    if inspected.returncode or not inspected.stdout.strip().startswith(("unix:///", "npipe:////./pipe/")):
        raise CheckError("Select a local Docker Unix socket or Windows named-pipe context.")
    project_id = hashlib.sha256(os.path.normcase(str(project)).encode("utf-8")).hexdigest()
    project_name = f"agent-rca-{project_id[:16]}"
    env["AGENT_RCA_LOCAL_IMAGE_PREFIX"] = project_name
    command = docker + ["compose", "--project-name", project_name,
                        "--env-file", os.devnull, "-f", str(COMPOSE), "-f", str(IMAGE_OVERRIDE)]
    if docker_call(command + ["config", "--quiet"], env).returncode:
        raise CheckError("Compose rejected the project. Check Docker Compose v2 and project settings.")
    if docker_call(docker + ["info", "--format", "{{.ServerVersion}}"], env).returncode:
        raise CheckError("Start Docker and grant this user access to the local daemon.")
    return command, env


def doctor(project, config, adapter):
    checks = [{"check": "adapter", "status": "ok", "detail": "Runtime parser accepted adapter.yaml."}]
    if adapter.query_spec.cluster_label is None:
        checks.append({"check": "prometheus_scope", "status": "warning",
                       "detail": "Prometheus scope uses namespace without a cluster label. Use a distinct namespace or add cluster labeling when clusters share Prometheus."})
    command = None
    try:
        command = compose_command(project, compose_env(project, adapter))
        checks.append({"check": "compose", "status": "ok", "detail": "Local Docker and Compose config are accessible."})
    except (CheckError, OSError) as error:
        detail = str(error) if isinstance(error, CheckError) else "Read the project .env and check file permissions."
        checks.append({"check": "compose", "status": "error", "detail": detail})
    profiles = []
    try:
        for profile in adapter.profiles:
            entry = profile.alerting_api
            operations = {entry, *(edge.child for edge in profile.dependencies),
                          *(edge.parent for edge in profile.dependencies)}
            coverage = []
            for api in sorted(operations, key=lambda api: (api.service, api.operation)):
                samples = {metric: has_sample(config, adapter, api, metric)
                           for metric in ("qps", "latency", "failure_rate", "latency_baseline")}
                coverage.append({"service": api.service, "operation": api.operation, "samples": samples})
            profiles.append({
                "profile_id": profile.profile_id,
                "analysis_scope": "configured_dependencies" if profile.dependencies else "entrypoint_only",
                "operations": coverage,
            })
            missing_entry = next(item["samples"] for item in coverage
                                 if (item["service"], item["operation"]) == (entry.service, entry.operation))
            bound_metrics = {binding.sli_kind for binding in profile.alert_bindings}
            required_metrics = {"qps"} | (bound_metrics or {"latency"})
            if any(not missing_entry[metric] for metric in required_metrics):
                checks.append({"check": "entrypoint_metrics", "status": "error",
                               "profile_id": profile.profile_id,
                               "detail": "Scrape scoped request counters and the bound SLI metrics, then generate traffic."})
            if any(not all(item["samples"].values()) for item in coverage):
                checks.append({"check": "metric_coverage", "status": "warning",
                               "profile_id": profile.profile_id,
                               "detail": "Check missing query samples, label mappings, traffic and baseline retention. A zero failure-rate fallback cannot establish error instrumentation."})
        checks.append({"check": "prometheus", "status": "ok",
                       "detail": "Host-side scoped queries succeeded. Container routing and analysis windows require runtime validation."})
    except CheckError as error:
        checks.append({"check": "prometheus", "status": "error", "detail": str(error)})
    if config.get("viewer_url"):
        try:
            observed = graph(config, adapter)
            checks.append({"check": "viewer_graph", "status": "ok" if observed["edges"] else "warning",
                           "detail": "Scoped graph is readable." if observed["edges"]
                           else "No observed edges. Check trace ingestion and discovery scope."})
        except CheckError as error:
            checks.append({"check": "viewer_graph", "status": "warning", "detail": str(error)})
    failed = any(item["status"] == "error" for item in checks)
    return {"status": "blocked" if failed else "ready", "checks": checks, "profiles": profiles}, command


def execute(args):
    project = args.project_dir.resolve()
    if args.command == "init":
        return init(args, project)
    config, adapter = load_project(project)
    if args.command == "discover":
        return discover(config, adapter)
    report, compose = doctor(project, config, adapter)
    if report["status"] == "blocked":
        return report, 1
    if args.command == "doctor":
        return report, 0
    command, env = compose
    up = command + ["up", "-d", "--build", "--wait", "--wait-timeout", "90"]
    if args.dry_run:
        return {**report, "status": "dry_run", "command": up}, 0
    if docker_call(up, env, timeout=900).returncode:
        raise CheckError("Compose startup failed. Inspect this project's Compose status locally.")
    return {**report, "status": "started", "project_name": command[command.index("--project-name") + 1]}, 0


def parser():
    cli = argparse.ArgumentParser(prog="agent-rca")
    commands = cli.add_subparsers(dest="command", required=True)
    for verb in ("init", "discover", "doctor", "start"):
        command = commands.add_parser(verb)
        command.add_argument("--project-dir", type=Path, default=Path(".agent-rca"))
        command.add_argument("--json", action="store_true")
        if verb == "init":
            command.add_argument("--cluster", default="single-host")
            command.add_argument("--cluster-label")
            command.add_argument("--namespace", default="app")
            command.add_argument("--environment", default="standalone")
            command.add_argument("--service", default="app-server")
            command.add_argument("--operation", default="handle-request")
            command.add_argument("--alertname", default="AppServerRequestSlow")
            command.add_argument("--prometheus-url", default="http://localhost:9090")
            command.add_argument("--runtime-prometheus-url")
            command.add_argument("--viewer-url")
            command.add_argument("--webhook-port", type=int, default=8080)
            command.add_argument("--viewer-port", type=int, default=3100)
        if verb == "start":
            command.add_argument("--dry-run", action="store_true")
    return cli


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result, code = execute(args)
    except CheckError as error:
        result, code = {"status": "error", "detail": str(error)}, 1
    except ImportError:
        result, code = {"status": "error", "detail": "Install Python dependencies from requirements.txt."}, 1
    except Exception:
        # Parser errors can contain full config values. Do not replay them.
        result, code = {"status": "error", "detail": "Check project files, adapter schema and read permissions."}, 1
    if args.json or "status" not in result:
        print(json.dumps(result, indent=2))
    else:
        print(result["status"])
        if "detail" in result:
            print(result["detail"])
        for check in result.get("checks", []):
            print(f'{check["status"]} {check["check"]} - {check["detail"]}')
        for profile in result.get("profiles", []):
            print(f'{profile["profile_id"]} - {profile["analysis_scope"]}')
            for operation in profile["operations"]:
                missing = ", ".join(key for key, present in operation["samples"].items() if not present)
                print(f'  {operation["service"]}/{operation["operation"]} - '
                      + (f"missing samples for {missing}" if missing else "all query samples available"))
        if "command" in result:
            print(subprocess.list2cmdline(result["command"]))
        if "project_name" in result:
            print(result["project_name"])
    return code


if __name__ == "__main__":
    raise SystemExit(main())
