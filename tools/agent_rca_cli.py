"""Onboard, configure and start a local standalone agent-rca project."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
from importlib import import_module
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "platform" / "standalone" / "compose.yaml"
PGVECTOR_OVERRIDE = COMPOSE.with_name("compose.pgvector.yaml")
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
sys.path.insert(0, str(ROOT))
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


INTEGRATIONS = {"git": ("path", "service"), "otel": ("language", "service")}
MODELS = ("anthropic", "off")
EMBEDDING_PROVIDERS = ("openai", "ollama")
EMBEDDING_OPTIONS = ("keyword", *EMBEDDING_PROVIDERS)
OPENAI_EMBEDDING_NOTICE = (
    "OpenAI embeddings send knowledge text and search queries to the OpenAI API "
    "and may incur charges."
)
INIT_OPTIONS = {
    "cluster": "single-host", "cluster_label": None, "namespace": "app",
    "environment": "standalone", "service": "app-server", "operation": "handle-request",
    "alertname": "AppServerRequestSlow", "prometheus_url": "http://localhost:9090",
    "runtime_prometheus_url": None, "viewer_url": None, "webhook_port": 8080,
    "viewer_port": 3100,
}


def integration(target, required=True):
    module = f"tools.rca_{target}_setup"
    try:
        return import_module(module)
    except ModuleNotFoundError as error:
        if error.name != module:
            raise
        if required:
            raise CheckError(f"{target} setup support is unavailable.") from None
        return None


def integration_options(target, options):
    fields = INTEGRATIONS[target]
    if (not isinstance(options, dict) or set(options) != set(fields)
            or any(not isinstance(value, str) or not value.strip() for value in options.values())):
        raise CheckError(f"{target} requires nonempty strings for {', '.join(fields)}.")
    return options


def change_integration(project, target, options=None):
    setup = integration(target)
    try:
        if options is None:
            return setup.disconnect(project)
        return setup.configure(project, integration_options(target, options))
    except ValueError as error:
        # Setup helpers use ValueError for diagnostics safe to show to the operator.
        raise CheckError(str(error)) from None


def investigation_options(command, *, init_command=False):
    if init_command:
        command.add_argument("--investigation", action="store_true",
                             help="Opt in to active investigation setup.")
    command.add_argument("--investigation-service" if init_command else "--service",
                         dest="investigation_service")
    command.add_argument("--investigation-catalog" if init_command else "--catalog",
                         dest="investigation_catalog", type=Path)
    command.add_argument("--investigation-discovery" if init_command else "--discovery",
                         dest="investigation_discovery", action=argparse.BooleanOptionalAction,
                         default=None)
    command.add_argument("--investigation-memory-mode" if init_command else "--memory-mode",
                         dest="investigation_memory_mode", choices=("off", "shadow", "guided"), default=None)
    consent = command.add_mutually_exclusive_group()
    consent.add_argument("--yes", "--approve", action="store_true", help="Approve the generated investigation overlay.")
    if not init_command:
        consent.add_argument("--preview", "--dry-run", action="store_true",
                             help="Preview settings without writing files.")


def investigation_plan(args, config, adapter):
    try:
        return integration("investigation").plan(
            config, adapter, service=args.investigation_service, catalog=args.investigation_catalog,
            discovery=args.investigation_discovery, memory_mode=args.investigation_memory_mode or "off",
        )
    except ValueError as error:
        raise CheckError(str(error)) from None


def show_investigation_preview(preview):
    print(json.dumps(preview, indent=2), file=sys.stderr)


def init_investigation_plan(args):
    adapter = SimpleNamespace(
        cluster_id=args.cluster, namespace=args.namespace,
        profiles=[SimpleNamespace(alerting_api=SimpleNamespace(service=args.service))],
    )
    return investigation_plan(args, {"environment": args.environment}, adapter)


def model_option(value):
    if value not in MODELS:
        raise CheckError("RCA generation supports anthropic or off. OpenAI and Ollama are available for embeddings only.")
    return value


def embedding_option(value):
    if value not in EMBEDDING_OPTIONS:
        raise CheckError("Knowledge search supports keyword, openai or ollama.")
    return value


def embedding_requirements(provider):
    if provider == "openai":
        return f"{OPENAI_EMBEDDING_NOTICE} Set OPENAI_API_KEY in the process environment."
    if provider == "ollama":
        from incident_platform.embeddings import DEFAULT_OLLAMA_MODEL

        return (f"Run local Ollama so the worker can reach host.docker.internal:11434 "
                f"and install the model with ollama pull {DEFAULT_OLLAMA_MODEL}.")
    return "Knowledge search uses keywords."


def load_init_options(args):
    import yaml

    values = {}
    if args.config:
        class UniqueLoader(yaml.SafeLoader):
            def construct_mapping(self, node, deep=False):
                mapping = super().construct_mapping(node, deep=deep)
                if len(mapping) != len(node.value):
                    raise CheckError("YAML configuration contains duplicate keys.")
                return mapping

        try:
            with args.config.open(encoding="utf-8") as file:
                source = file.read(65537)
            if len(source) > 65536:
                raise CheckError("YAML configuration exceeds 64 KiB.")
            values = yaml.load(source, Loader=UniqueLoader)
        except yaml.YAMLError:
            raise CheckError("Provide a valid YAML configuration mapping.") from None
        if not isinstance(values, dict) or set(values) - {
            *INIT_OPTIONS, *INTEGRATIONS, "model", "embedding", "project_dir"
        }:
            raise CheckError("YAML configuration contains unsupported settings.")
        for key, value in values.items():
            if key in INTEGRATIONS:
                integration_options(key, value)
            elif key == "model":
                model_option(value)
            elif key == "embedding":
                embedding_option(value)
            elif key in ("webhook_port", "viewer_port"):
                if type(value) is not int:
                    raise CheckError(f"{key} must be an integer.")
            elif value is None and key in INIT_OPTIONS and INIT_OPTIONS[key] is None:
                continue
            elif not isinstance(value, str) or not value.strip():
                raise CheckError(f"{key} must be a nonempty string.")
    for key, default in INIT_OPTIONS.items():
        setattr(args, key, getattr(args, key, values.get(key, default)))
    args.project_dir = getattr(args, "project_dir", Path(values.get("project_dir", ".agent-rca")))
    args.model = getattr(args, "model", values.get("model", "off"))
    args.embedding = getattr(args, "embedding", values.get("embedding", "keyword"))
    args.integrations = {key: values[key] for key in INTEGRATIONS if key in values}


def public_endpoint(value):
    # Endpoint paths may contain credentials.
    if value:
        parsed = urlsplit(value)
        return f"{parsed.scheme}://{parsed.netloc}" + ("/[redacted]" if parsed.path.rstrip("/") else "")
    return None


def ask(label, default="", *, display_default=None):
    shown = default if display_default is None else display_default
    print(f"{label} [{shown}]: ", end="", flush=True, file=sys.stderr)
    return input().strip() or default


def interactive_embedding():
    key_state = "감지됨" if os.environ.get("OPENAI_API_KEY", "").strip() else "감지되지 않음"
    print(
        "지식 검색은 기본적으로 키워드를 사용합니다. "
        "OpenAI 임베딩은 지식 문서와 검색 질의를 외부 API로 전송하며 요금이 발생할 수 있습니다. "
        f"OPENAI_API_KEY 환경 변수 {key_state}. Ollama 임베딩은 로컬 Ollama를 사용합니다.",
        file=sys.stderr,
    )
    provider = embedding_option(ask("지식 검색 (keyword/openai/ollama)", "keyword"))
    if provider == "openai" and ask("외부 전송과 과금 가능성을 확인했으며 OpenAI를 사용하시겠습니까? (y/N)",
                                    "n").lower() != "y":
        return "keyword"
    return provider


def interactive_init(args):
    args.project_dir = Path(ask("프로젝트 경로", str(args.project_dir)))
    args.namespace = name(ask("네임스페이스", args.namespace))
    prometheus_url = endpoint(args.prometheus_url)
    args.prometheus_url = endpoint(ask("Prometheus 주소", prometheus_url,
                                       display_default=public_endpoint(prometheus_url)))
    try:
        probe = import_module("tools.rca_setup_probe")
    except ModuleNotFoundError as error:
        if error.name != "tools.rca_setup_probe":
            raise
        detected = {}
    else:
        detected = probe.detect(args.prometheus_url, args.namespace)
    for target in ("docker", "git", "kubernetes", "otel", "prometheus"):
        print(f"{target}: {'감지됨' if detected.get(target) else '감지되지 않음'}", file=sys.stderr)
    choices = detected.get("services", [])[:20]
    for index, item in enumerate(choices, 1):
        service, operation = item["service"], item["operation"]
        print(f"{index}. {ascii(service)} / {ascii(operation)}", file=sys.stderr)
    while choices:
        selected = ask("서비스와 작업 번호를 선택하세요. 직접 입력하려면 0", "1")
        if selected == "0":
            break
        if selected in {str(index) for index in range(1, len(choices) + 1)}:
            choice = choices[int(selected) - 1]
            args.service, args.operation = choice["service"], choice["operation"]
            break
        print("목록에 있는 번호를 입력하세요.", file=sys.stderr)
    else:
        selected = "0"
    if selected == "0":
        args.service = ask("서비스 이름", args.service)
        args.operation = ask("작업 이름", args.operation)
    if integration("git", required=False):
        print("Git은 장애와 관련된 변경을 찾는 데 쓰입니다. 로컬 .git의 커밋 이력과 원격 저장소 메타데이터를 읽기 전용으로 사용합니다.",
              file=sys.stderr)
        if ask("Git 저장소를 연결할까요? (y/N)", "n").lower() == "y":
            args.integrations["git"] = {"path": ask("Git 저장소 경로", "."), "service": args.service}
    if integration("otel", required=False):
        print("OpenTelemetry는 trace로 서비스 간 호출 관계를 찾습니다. 로컬 TCP 포트 4318이 필요하며 앱 계측 및 재시작은 직접 해야 합니다.",
              file=sys.stderr)
        if ask("OpenTelemetry를 설정할까요? (y/N)", "n").lower() == "y":
            args.integrations["otel"] = {
                "language": ask("애플리케이션 언어 (python/java/node/generic)", "generic"),
                "service": args.service,
            }
    print("Anthropic은 장애 분석 보고서를 생성합니다. 분석 근거가 외부 API로 전송되고 요금이 발생할 수 있습니다. "
          "이 설정으로 임베딩은 활성화되지 않습니다.", file=sys.stderr)
    args.model = model_option(ask("RCA 모델 (anthropic/off, Anthropic은 ANTHROPIC_API_KEY 환경 변수 필요)",
                                  args.model))
    args.embedding = interactive_embedding()
    if integration("investigation", required=False):
        print("활성 조사는 Prometheus의 범위가 지정된 조사 지표를 읽습니다. "
              "agent-rca instrument plan --app-dir PATH로 계측 계획을 확인할 수 있습니다.", file=sys.stderr)
        if not args.investigation:
            args.investigation = ask("활성 조사를 설정할까요? (y/N)", "n").lower() == "y"
        if args.investigation:
            if args.investigation_catalog is None:
                catalog = ask("조사 카탈로그 JSON 경로 (선택)")
                args.investigation_catalog = Path(catalog) if catalog else None
            if args.investigation_discovery is None:
                discovery = ask("허용 목록의 Prometheus 조사 신호를 탐색할까요? (y/N/카탈로그 기본값)")
                if discovery:
                    if discovery.lower() not in {"y", "n"}:
                        raise CheckError("Use y or n for investigation signal discovery.")
                    args.investigation_discovery = discovery.lower() == "y"
            if args.investigation_memory_mode is None:
                args.investigation_memory_mode = ask("조사 메모리 (off/shadow/guided)", "off")
            args.investigation_plan = init_investigation_plan(args)
            show_investigation_preview({"file": integration("investigation").OVERLAY,
                                        "settings": args.investigation_plan})
    git = args.integrations.get("git")
    otel = args.integrations.get("otel")
    print(
        f"선택한 설정\n"
        f"  프로젝트  {str(args.project_dir)!r}\n"
        f"  범위  {args.environment!r} / {args.cluster!r} / {args.namespace!r}\n"
        f"  서비스와 작업  {args.service!r} / {args.operation!r}\n"
        f"  Prometheus  {public_endpoint(args.prometheus_url)}\n"
        f"  알림과 포트  {args.alertname!r} / Webhook {args.webhook_port} / Viewer {args.viewer_port}\n"
        f"  Git  {repr(git['path']) if git else '연결 안 함'}\n"
        f"  OpenTelemetry  {repr(otel['language']) if otel else '연결 안 함'}\n"
        f"  RCA 모델  {args.model}\n"
        f"  지식 검색  {args.embedding}",
        file=sys.stderr,
    )
    return ask("이 설정으로 초기화할까요? (y/N)", "n").lower() == "y"


def runtime_prometheus_url(host_url, override=None):
    url = endpoint(override or host_url)
    host = urlsplit(url).hostname
    if not override and host in {"localhost", "127.0.0.1", "::1"}:
        address = f"[{host}]" if ":" in host else host
        return url.replace(f"://{address}", "://host.docker.internal", 1)
    return url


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
    runtime_url = runtime_prometheus_url(args.prometheus_url, args.runtime_prometheus_url)
    if args.model != "off":
        config["model"] = args.model
    if args.embedding != "keyword":
        config.update(embedding=args.embedding, use_pgvector=True)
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
    investigation_settings = getattr(args, "investigation_plan", None)
    if args.investigation and investigation_settings is None:
        investigation_settings = init_investigation_plan(args)
        show_investigation_preview({"file": integration("investigation").OVERLAY,
                                    "settings": investigation_settings})
    try:
        project.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        raise CheckError("Project path already exists. Choose a new --project-dir.") from None
    try:
        for filename, content in {
            "adapter.yaml": yaml.safe_dump(adapter, sort_keys=False),
            "project.json": json.dumps(config, indent=2) + "\n",
            ".env": "".join(f"{k}={v}\n" for k, v in env.items()),
            ".gitignore": "/.env\n/otel/settings.json\n",
        }.items():
            path = project / filename
            private_write(path, content)
        try:
            load_krca_runtime_config(project / "adapter.yaml")
        except ValueError:
            raise CheckError("Service or operation name does not fit the runtime adapter schema.") from None
        for target, options in args.integrations.items():
            change_integration(project, target, options)
        if investigation_settings:
            try:
                integration("investigation").configure(project, investigation_settings)
            except ValueError as error:
                raise CheckError(str(error)) from None
    except BaseException:
        shutil.rmtree(project)
        raise
    result = {"status": "initialized", "files": ["adapter.yaml", "project.json", ".env"]}
    details = []
    if investigation_settings:
        setup = integration("investigation")
        result["files"].append(setup.OVERLAY)
        details.append(f"Active investigation configured. {setup.INSTRUMENT_HINT}")
    else:
        setup = integration("investigation", required=False)
        if setup:
            details.append(f"Run agent-rca connect investigation --preview. {setup.INSTRUMENT_HINT}")
    if args.model == "anthropic":
        details.append("Set ANTHROPIC_API_KEY in the process environment before starting.")
    if args.embedding != "keyword":
        details.append(embedding_requirements(args.embedding))
        details.append("After agent-rca start, run agent-rca sync-vectors to index approved sources.")
    if details:
        result["detail"] = " ".join(details)
    return result, 0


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
    if config["prometheus_url"] is not None:
        endpoint(config["prometheus_url"])
    if "runtime_prometheus_url" in config:
        endpoint(config["runtime_prometheus_url"])
    model_option(config.get("model", "off"))
    embedding_option(config.get("embedding", "keyword"))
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
    if base is None:
        raise CheckError("Configure Prometheus with connect prometheus.")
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
    files = [COMPOSE, IMAGE_OVERRIDE]
    if (values.get("AGENT_RCA_KNOWLEDGE_RETRIEVAL") == "hybrid"
            or values.get("AGENT_RCA_KEEP_PGVECTOR") == "true"):
        files.append(PGVECTOR_OVERRIDE)
    for target in INTEGRATIONS:
        setup = integration(target, required=False)
        if setup:
            files.extend(setup.compose_files(project))
    investigation = integration("investigation", required=False)
    if investigation:
        files.extend(investigation.compose_files(project))
    interpolation = {
        key for path in files
        for key in re.findall(r"\$\{([A-Z_0-9]+)", path.read_text(encoding="utf-8"))
    }
    blocked = interpolation | {
        "DOCKER_HOST", "DOCKER_CONTEXT", "BUILDKIT_HOST", "BUILDX_BUILDER",
        "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH",
        "AGENT_RCA_PROMETHEUS_READ_TOKEN", "AGENT_RCA_VIEWER_READ_TOKEN",
        "OPENAI_API_KEY", "AGENT_RCA_KEEP_PGVECTOR",
        "AGENT_RCA_INVESTIGATION_PAYLOAD",
    }
    env = {key: value for key, value in os.environ.items()
           if key.upper() not in blocked and not key.upper().startswith("COMPOSE_")}
    env.update(values)
    env.pop("AGENT_RCA_KEEP_PGVECTOR", None)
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
    command = docker + ["compose", "--project-name", project_name, "--env-file", os.devnull]
    for path in files:
        command.extend(("-f", str(path)))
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
        command = compose_command(project, runtime_env(project, config, adapter))
        checks.append({"check": "compose", "status": "ok", "detail": "Local Docker and Compose config are accessible."})
    except (CheckError, OSError, ValueError) as error:
        detail = str(error) if isinstance(error, (CheckError, ValueError)) else (
            "Read the project .env and check file permissions.")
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
    investigation = integration("investigation", required=False)
    if investigation:
        checks.extend(investigation.diagnostics(project, config, adapter, command is not None))
    failed = any(item["status"] == "error" for item in checks)
    return {"status": "blocked" if failed else "ready", "checks": checks, "profiles": profiles}, command


def runtime_env(project, config, adapter):
    values = compose_env(project, adapter)
    if config["prometheus_url"] is None:
        raise CheckError("Configure Prometheus with connect prometheus.")
    if "runtime_prometheus_url" in config:
        values["PROMETHEUS_BASE_URL"] = config["runtime_prometheus_url"]
    if config.get("model") == "anthropic":
        token = os.environ.get("ANTHROPIC_API_KEY", "")
        if not token.strip():
            raise CheckError("Set ANTHROPIC_API_KEY in the process environment before starting.")
        values.update(AGENT_RCA_MODEL_ENABLED="true", ANTHROPIC_API_KEY=token)
    provider = config.get("embedding", "keyword")
    if config.get("use_pgvector"):
        # Preserve the extension image even after switching back to keyword search.
        values["AGENT_RCA_KEEP_PGVECTOR"] = "true"
    if provider != "keyword":
        from incident_platform.embeddings import DEFAULT_OLLAMA_MODEL, DEFAULT_OPENAI_MODEL

        values.update(
            AGENT_RCA_KNOWLEDGE_RETRIEVAL="hybrid",
            AGENT_RCA_INCIDENT_MEMORY_ENABLED="true",
            KNOWLEDGE_EMBEDDING_PROVIDER=provider,
            KNOWLEDGE_EMBEDDING_MODEL=DEFAULT_OPENAI_MODEL if provider == "openai" else DEFAULT_OLLAMA_MODEL,
        )
    if provider == "openai":
        key = os.environ.get("OPENAI_API_KEY", "")
        if not key.strip():
            raise CheckError("Set OPENAI_API_KEY in the process environment for OpenAI embeddings.")
        values["OPENAI_API_KEY"] = key
    otel = integration("otel", required=False)
    if otel:
        values.update(otel.compose_env(project))
    investigation = integration("investigation", required=False)
    if investigation:
        values.update(investigation.runtime_env(project, config, adapter))
    return values


def save_project(project, config):
    # Both sides of the Prometheus connection are changed in one atomic replacement.
    with tempfile.TemporaryDirectory(dir=project) as temporary:
        pending = Path(temporary) / "project.json"
        private_write(pending, json.dumps(config, indent=2) + "\n")
        pending.replace(project / "project.json")


@contextmanager
def connection_lock(project):
    lock = project / ".connection-lock"
    try:
        lock.mkdir(mode=0o700)
    except FileExistsError:
        raise CheckError("Another connection update, start or vector sync is already in progress.") from None
    try:
        yield
    finally:
        lock.rmdir()


def update_connection(args, project, config, adapter):
    target = args.target
    connect = args.command == "connect"
    if target == "investigation":
        setup = integration(target)
        try:
            if connect:
                settings = investigation_plan(args, config, adapter)
                preview = setup.preview(project, settings)
                if not args.yes:
                    if args.preview or args.json or not (sys.stdin.isatty() and sys.stdout.isatty()):
                        return {"status": "preview", "preview": preview,
                                "detail": "Run connect investigation with the same options and --yes to apply."}, 0
                    show_investigation_preview(preview)
                    if ask("이 조사 설정을 적용할까요? (y/N)", "n").lower() != "y":
                        return {"status": "cancelled", "preview": preview}, 0
                else:
                    show_investigation_preview(preview)
                setup.configure(project, settings)
                detail = f"Run agent-rca doctor to check signals. {setup.INSTRUMENT_HINT}"
            else:
                setup.disconnect(project)
                detail = "Run agent-rca start to apply the current settings."
        except ValueError as error:
            raise CheckError(str(error)) from None
    elif target in INTEGRATIONS:
        options = {field: getattr(args, field) for field in INTEGRATIONS[target]} if connect else None
        detail = change_integration(project, target, options)
    elif target == "model":
        config["model"] = model_option(args.provider) if connect else "off"
        detail = ("Set ANTHROPIC_API_KEY in the process environment before starting."
                  if config["model"] == "anthropic" else "RCA model generation is disabled.")
        save_project(project, config)
    elif target == "embedding":
        provider = args.provider if connect else "keyword"
        if connect or config.get("embedding", "keyword") in EMBEDDING_PROVIDERS:
            config["use_pgvector"] = True
        config["embedding"] = provider
        save_project(project, config)
        detail = f"{embedding_requirements(provider)} Run agent-rca start to recreate the worker with this setting."
        if connect:
            detail += " Then run agent-rca sync-vectors to index approved sources."
    else:
        config["prometheus_url"] = endpoint(args.url) if connect else None
        if connect:
            config["runtime_prometheus_url"] = runtime_prometheus_url(
                config["prometheus_url"], args.runtime_prometheus_url)
        else:
            config.pop("runtime_prometheus_url", None)
        save_project(project, config)
        detail = "Run doctor to check the updated configuration."
    return {"status": "configured" if connect else "disconnected",
            "target": target, "detail": detail}, 0


def connection_status(project, config):
    model = config.get("model", "off")
    embedding = config.get("embedding", "keyword")
    result = {
        "prometheus": "configured" if config["prometheus_url"] else "disconnected",
        "embedding": ("openai (missing OPENAI_API_KEY)"
                      if embedding == "openai" and not os.environ.get("OPENAI_API_KEY", "").strip()
                      else embedding),
        "model": "disabled" if model == "off" else (
            "configured" if os.environ.get("ANTHROPIC_API_KEY", "").strip()
            else "missing ANTHROPIC_API_KEY"),
    }
    for target in INTEGRATIONS:
        setup = integration(target, required=False)
        result[target] = setup.status(project) if setup else "unavailable"
    investigation = integration("investigation", required=False)
    try:
        result["investigation"] = investigation.status(project) if investigation else "unavailable"
    except ValueError as error:
        raise CheckError(str(error)) from None
    return result


def config_view(project, config, adapter):
    values = compose_env(project, adapter)
    return {
        "cluster": adapter.cluster_id,
        "namespace": adapter.namespace,
        "environment": config["environment"],
        "prometheus_url": public_endpoint(config["prometheus_url"]),
        "runtime_prometheus_url": public_endpoint(
            config.get("runtime_prometheus_url", values["PROMETHEUS_BASE_URL"])
            if config["prometheus_url"] else None),
        "viewer_url": public_endpoint(config.get("viewer_url")),
        "model": config.get("model", "off"),
        "embedding": config.get("embedding", "keyword"),
        "webhook_port": int(values["WEBHOOK_PORT"]),
        "viewer_port": int(values["VIEWER_PORT"]),
        "credentials": {key: "[redacted]" for key in CREDENTIALS},
    }


def sync_vectors(project, config, adapter):
    provider = config.get("embedding", "keyword")
    if provider == "keyword":
        raise CheckError("Connect OpenAI or Ollama embeddings, then run agent-rca start before sync-vectors.")
    command, env = compose_command(project, runtime_env(project, config, adapter))
    worker = command + ["exec", "-T", "agent-worker", "python"]
    settings = ("AGENT_RCA_KNOWLEDGE_RETRIEVAL", "KNOWLEDGE_EMBEDDING_PROVIDER",
                "KNOWLEDGE_EMBEDDING_MODEL", "AGENT_RCA_INCIDENT_MEMORY_ENABLED")
    check = (
        "import os, sys; "
        "sys.exit(any(os.environ.get(key) != value for key, value in "
        "zip(sys.argv[1::2], sys.argv[2::2])))"
    )
    expected = [arg for key in settings for arg in (key, env[key])]
    if docker_call(worker + ["-c", check, *expected], env).returncode:
        raise CheckError("Run agent-rca start so the running worker uses the configured hybrid embedding settings.")
    if docker_call(worker + ["tools/sync_knowledge_vectors.py", "--source", "all"], env, timeout=900).returncode:
        raise CheckError(f"Vector sync failed. Check worker and database access. {embedding_requirements(provider)}")
    return {"status": "synced", "embedding": provider}, 0


def execute(args):
    if args.command == "init":
        load_init_options(args)
        if args.interactive and not interactive_init(args):
            return {"status": "cancelled", "detail": "초기화를 취소했습니다."}, 0
        return init(args, args.project_dir.resolve())
    project = args.project_dir.resolve()
    if args.command in {"connect", "disconnect", "start", "sync-vectors"}:
        with connection_lock(project):
            config, adapter = load_project(project)
            if args.command in {"connect", "disconnect"}:
                return update_connection(args, project, config, adapter)
            if args.command == "sync-vectors":
                return sync_vectors(project, config, adapter)
            return start_or_doctor(args, project, config, adapter)
    config, adapter = load_project(project)
    if args.command == "evidence-catalog":
        from tools.rca_evidence_catalog import CatalogInputError, catalog

        try:
            return catalog(args, project, config, adapter), 0
        except CatalogInputError as error:
            raise CheckError(str(error)) from None
    if args.command == "status":
        return connection_status(project, config), 0
    if args.command == "config":
        return config_view(project, config, adapter), 0
    if args.command == "discover":
        return discover(config, adapter)
    return start_or_doctor(args, project, config, adapter)


def start_or_doctor(args, project, config, adapter):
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
    for verb in ("init", "discover", "doctor", "start", "status", "config", "connect", "disconnect",
                 "sync-vectors", "evidence-catalog"):
        command = commands.add_parser(verb, description=(
            "Index approved sources with the configured hybrid worker after agent-rca start. "
            + OPENAI_EMBEDDING_NOTICE if verb == "sync-vectors" else None
        ))
        command.add_argument("--project-dir", type=Path,
                             default=argparse.SUPPRESS if verb == "init" else Path(".agent-rca"))
        command.add_argument("--json", action="store_true")
        if verb == "evidence-catalog":
            command.add_argument("--service", required=True)
            command.add_argument("--start", required=True, help="Timezone-aware ISO 8601 timestamp.")
            command.add_argument("--end", required=True, help="Timezone-aware ISO 8601 timestamp.")
            command.add_argument("--metadata-candidates", action="store_true",
                                 help="Look for scoped, unapproved metadata names.")
            command.add_argument("--metric-prefix", action="append", default=[],
                                 help="Allowed Prometheus metric prefix. Repeat up to four times.")
        if verb == "init":
            mode = command.add_mutually_exclusive_group()
            mode.add_argument("--interactive", action="store_true")
            mode.add_argument("--non-interactive", action="store_true")
            command.add_argument("--config", type=Path, help="YAML file for non-interactive setup")
            investigation_options(command, init_command=True)
            command.add_argument("--model", choices=MODELS, default=argparse.SUPPRESS)
            command.add_argument("--embedding", choices=EMBEDDING_OPTIONS, default=argparse.SUPPRESS,
                                 help=f"Knowledge search defaults to keyword. {OPENAI_EMBEDDING_NOTICE}")
            for key, default in INIT_OPTIONS.items():
                command.add_argument("--" + key.replace("_", "-"), default=argparse.SUPPRESS,
                                     type=int if type(default) is int else str)
        if verb == "start":
            command.add_argument("--dry-run", action="store_true")
        if verb in {"connect", "disconnect"}:
            targets = command.add_subparsers(dest="target", required=True)
            for target in (*INTEGRATIONS, "prometheus", "model", "embedding", "investigation"):
                target_parser = targets.add_parser(target)
                target_parser.add_argument("--project-dir", type=Path, default=argparse.SUPPRESS)
                target_parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
                if verb == "disconnect":
                    continue
                for field in INTEGRATIONS.get(target, ()):
                    target_parser.add_argument("--" + field, required=True)
                if target == "model":
                    target_parser.add_argument("provider", help="anthropic or off")
                elif target == "embedding":
                    target_parser.add_argument("provider", choices=EMBEDDING_PROVIDERS, help=OPENAI_EMBEDDING_NOTICE)
                elif target == "prometheus":
                    target_parser.add_argument("--url", "--prometheus-url", required=True)
                    target_parser.add_argument("--runtime-prometheus-url")
                elif target == "investigation":
                    investigation_options(target_parser)
    instrumentation = instrumentation_module()
    if instrumentation:
        instrumentation.register(commands)
    return cli


def instrumentation_module():
    try:
        import tools.rca_instrumentation as instrumentation
    except ModuleNotFoundError as error:
        if error.name != "tools.rca_instrumentation":
            raise
        return None
    return instrumentation


def print_init_completion(args):
    print("활성 조사 설정은 agent-rca connect investigation --preview로, "
          "계측 계획은 agent-rca instrument plan --app-dir PATH로 확인하세요.")
    print(f"프로젝트 초기화를 완료했습니다. {str(args.project_dir)!r}")
    print("adapter.yaml에서 서비스·작업에 맞는 Prometheus 지표와 알림 매핑을 확인하고 필요한 항목을 수정하세요.")
    if "git" in args.integrations:
        print("Git 변경 분석에는 함수 매핑과 조사 프로브가 필요합니다. git-investigation.json에서 확인하세요.")
    if "otel" in args.integrations:
        print("otel/README.md에 따라 앱을 계측하고 재시작하세요. otel/settings.json은 비공개로 유지하세요.")
    if args.model == "anthropic":
        print("실행 환경에 ANTHROPIC_API_KEY를 설정하세요.")
    if args.embedding == "openai":
        print("실행 환경에 OPENAI_API_KEY를 설정하세요.")
    elif args.embedding == "ollama":
        from incident_platform.embeddings import DEFAULT_OLLAMA_MODEL

        print(f"로컬 Ollama를 실행하고 ollama pull {DEFAULT_OLLAMA_MODEL}로 모델을 설치하세요.")
    if args.embedding != "keyword":
        print("agent-rca start를 실행한 뒤 agent-rca sync-vectors로 승인된 자료를 색인하세요.")
    print("agent-rca status로 연결 설정을 확인하고 agent-rca doctor로 실행 환경과 지표를 검사하세요. "
          "사용자 지정 경로를 썼다면 두 명령에 --project-dir을 지정하세요.")


def print_connection_status(result):
    labels = {"prometheus": "Prometheus", "model": "RCA 모델", "embedding": "지식 검색",
              "git": "Git", "otel": "OpenTelemetry", "investigation": "활성 조사"}
    states = {
        "configured": "설정됨",
        "disconnected": "연결 안 함",
        "disabled": "비활성",
        "missing ANTHROPIC_API_KEY": "ANTHROPIC_API_KEY 필요",
        "unavailable": "설정 기능을 사용할 수 없음",
        "Git is disconnected.": "연결 안 함",
    }
    for target, state in result.items():
        print(f"{labels[target]}  {states.get(state, state)}")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    args = parser().parse_args(argv)
    try:
        if args.command == "instrument":
            return instrumentation_module().handle(args)
        if args.command == "init":
            if args.config and not args.non_interactive:
                raise CheckError("Use --config with --non-interactive.")
            if argv == ["init"] and sys.stdin.isatty() and sys.stdout.isatty():
                args.interactive = True
            if args.investigation and not (args.interactive or args.yes):
                raise CheckError("Use --investigation --yes to approve noninteractive investigation setup.")
            if not (args.interactive or args.investigation) and any(option is not None for option in (
                args.investigation_service, args.investigation_catalog, args.investigation_discovery,
                args.investigation_memory_mode,
            )):
                raise CheckError("Use --investigation --yes to apply investigation options during init.")
        result, code = execute(args)
    except (EOFError, KeyboardInterrupt):
        result, code = {"status": "cancelled", "detail": "작업을 취소했습니다."}, 130
    except CheckError as error:
        result, code = {"status": "error", "detail": str(error)}, 1
    except ImportError:
        result, code = {"status": "error", "detail": "Install Python dependencies from requirements.txt."}, 1
    except Exception:
        # Parser errors can contain full config values. Do not replay them.
        result, code = {"status": "error", "detail": "Check project files, adapter schema and read permissions."}, 1
    if not args.json and args.command == "status" and code == 0:
        print_connection_status(result)
    elif not args.json and args.command == "init" and args.interactive and result["status"] == "initialized":
        print_init_completion(args)
    elif args.json or "status" not in result or (args.command == "evidence-catalog" and code == 0):
        print(json.dumps(result, indent=2, ensure_ascii=args.json))
    else:
        print(result["status"])
        if "detail" in result:
            print(result["detail"])
        if "preview" in result:
            print(json.dumps(result["preview"], indent=2))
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
