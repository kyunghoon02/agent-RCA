"""Opt-in instrumentation assets for an existing Agent-RCA project."""

import argparse
import hashlib
import inspect
import json
from pathlib import Path
import shutil
import stat
import tempfile

from tools import rca_otel_setup as otel_setup


MANAGED = "instrumentation"
MANIFEST = "manifest.json"
MARKERS = {
    "java": ("pom.xml", "build.gradle", "build.gradle.kts", "*.jar"),
    "python": ("pyproject.toml", "requirements.txt", "setup.py", "Pipfile"),
    "node": ("package.json",),
    "dotnet": ("*.csproj", "*.fsproj", "*.vbproj", "*.sln", "*.slnx"),
    "go": ("go.mod",),
    "rust": ("Cargo.toml",),
}
MANUAL = {
    "go": "Go SDK로 OTLP exporter와 tracer provider를 연결하세요.",
    "rust": "opentelemetry-otlp와 tracing-opentelemetry를 앱에서 연결하세요.",
}
ENV_GUIDE = {
    "java": "# RCA_JAVA_AGENT=/absolute/path/opentelemetry-javaagent.jar",
    "python": "# RCA_PYTHON_INSTRUMENT=/absolute/path/to/venv/bin/opentelemetry-instrument",
    "node": "# RCA_NODE_REGISTER=<absolute path resolved for @opentelemetry/auto-instrumentations-node/register>",
    "dotnet": (
        "# .NET 자동 계측 배포본의 환경 설정을 현재 프로세스 환경에 적용하세요.\n"
        "# CORECLR_ENABLE_PROFILING=1\n"
        "# CORECLR_PROFILER_PATH=/absolute/path/to/native-profiler\n"
        "# DOTNET_STARTUP_HOOKS=/absolute/path/to/startup-hook"
    ),
}
INSTALL_GUIDE = {
    "python": (
        "별도의 전용 가상 환경을 준비하세요. python -m venv <private-venv>",
        "<private-python> -m pip --isolated install --no-index --only-binary=:all: "
        "--find-links <reviewed-wheelhouse> --require-hashes -r <reviewed-lock-file>",
        "잠금 파일에 앱 의존성과 opentelemetry-distro, "
        "opentelemetry-exporter-otlp-proto-http 및 필요한 계측 패키지 버전과 해시를 포함하세요. "
        "RCA_PYTHON_INSTRUMENT와 실행 명령의 Python에 전용 환경의 절대 경로를 사용하세요.",
    ),
    "node": (
        "앱 디렉터리 밖의 전용 폴더에 검토한 package.json과 package-lock.json을 준비하세요. "
        "잠금 파일에 @opentelemetry/api 및 @opentelemetry/auto-instrumentations-node를 포함하세요.",
        "npm --prefix <private-dir> --cache <private-cache> ci --offline --ignore-scripts --no-audit --no-fund",
        "전용 npm 캐시를 검토한 패키지로 미리 채우고 RCA_NODE_REGISTER에 "
        "전용 설치에서 해석한 register 파일의 절대 경로를 지정하세요.",
    ),
}
LAUNCHER = '''"""Run only when ready to start an instrumented application."""
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

RUNTIME = {runtime!r}
{validation}


def fail():
    print("계측 환경 변수와 실행 명령을 확인하세요.", file=sys.stderr)
    return 2


def project_otel(env, command):
    if RUNTIME == "java":
        java_options = ("JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS", "_JAVA_OPTIONS")
        if (any(arg.startswith(("-Dotel.", "-Dhttp.proxy", "@")) for arg in command[1:])
                or any(env.get(name) for name in java_options)
                or env.get("OTEL_JAVAAGENT_CONFIGURATION_FILE")):
            raise ValueError
    project = Path(__file__).absolute().parent.parent
    settings_path = project / DIRECTORY / STATE
    for path in reversed((settings_path, *settings_path.parents)):
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4096:
        raise ValueError
    settings = _read(project)
    if settings is None or settings["language"] not in (RUNTIME, "generic"):
        raise ValueError

    # Validate inherited configuration before adding the project credential.
    base = ENDPOINT.removesuffix("/v1/traces")
    prefix = "OTEL_EXPORTER_OTLP"
    for name, value in env.items():
        if not value:
            continue
        if name.startswith(prefix) and name.endswith("_ENDPOINT"):
            allowed = (base, base + "/") if name == prefix + "_ENDPOINT" else (ENDPOINT,)
            if value not in allowed:
                raise ValueError
        if name.startswith(prefix) and name.endswith("_HEADERS"):
            raise ValueError
        if name in ("OTEL_CONFIG_FILE", "OTEL_EXPERIMENTAL_CONFIG_FILE"):
            raise ValueError

    env.update(
        OTEL_SERVICE_NAME=settings["service"],
        OTEL_EXPORTER_OTLP_ENDPOINT=base,
        OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=ENDPOINT,
        OTEL_EXPORTER_OTLP_PROTOCOL="http/protobuf",
        OTEL_EXPORTER_OTLP_TRACES_PROTOCOL="http/protobuf",
        OTEL_EXPORTER_OTLP_TRACES_HEADERS="Authorization=Bearer%20" + settings["token"],
        OTEL_TRACES_EXPORTER="otlp",
        OTEL_METRICS_EXPORTER="none",
        OTEL_LOGS_EXPORTER="none",
    )
    for name in ("NO_PROXY", "no_proxy"):
        env[name] = ",".join(filter(None, (env.get(name), "127.0.0.1")))


def main():
    command = sys.argv[1:]
    use_project_otel = command[:1] == ["--use-project-otel"]
    if use_project_otel:
        if command[1:2] != ["--"]:
            return fail()
        command = command[1:]
    if command[:1] == ["--"]:
        command = command[1:]
    env = os.environ.copy()
    if command and use_project_otel:
        try:
            project_otel(env, command)
        except (OSError, ValueError, RecursionError):
            print("프로젝트 OTLP 설정과 상속된 OTEL 환경을 확인하세요.", file=sys.stderr)
            return 2
    endpoint = env.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") or env.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    if not command or not endpoint or not env.get("OTEL_SERVICE_NAME"):
        return fail()
    if RUNTIME == "java":
        agent = Path(__file__).with_name("opentelemetry-javaagent.jar")
        if not agent.is_file():
            agent = Path(env.get("RCA_JAVA_AGENT", ""))
        if not agent.is_absolute() or not agent.is_file():
            return fail()
        command.insert(1, "-javaagent:" + str(agent))
    elif RUNTIME == "python":
        wrapper = Path(env.get("RCA_PYTHON_INSTRUMENT", ""))
        if not wrapper.is_absolute() or not wrapper.is_file():
            return fail()
        command.insert(0, str(wrapper))
    elif RUNTIME == "node":
        preload = Path(env.get("RCA_NODE_REGISTER", ""))
        if not preload.is_absolute() or not preload.is_file():
            return fail()
        command[1:1] = ["--require", str(preload)]
    elif RUNTIME == "dotnet":
        if env.get("CORECLR_ENABLE_PROFILING") != "1" or not env.get("DOTNET_STARTUP_HOOKS"):
            return fail()
    try:
        return subprocess.call(command, env=env)
    except OSError:
        return fail()


if __name__ == "__main__":
    sys.exit(main())
'''
EXPORTER = '''"""Start a locally installed PostgreSQL exporter on loopback."""
import os
from pathlib import Path
import subprocess
import sys


def main():
    binary = Path(os.environ.get("RCA_POSTGRES_EXPORTER", ""))
    if not binary.is_absolute() or not binary.is_file() or not os.environ.get("DATA_SOURCE_NAME"):
        print("RCA_POSTGRES_EXPORTER와 DATA_SOURCE_NAME 환경 변수를 확인하세요.", file=sys.stderr)
        return 2
    try:
        return subprocess.call([str(binary), "--web.listen-address=127.0.0.1:9187"])
    except OSError:
        print("PostgreSQL exporter를 시작할 수 없습니다.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
'''
SCRAPE = """scrape_configs:
  - job_name: agent-rca-postgres
    static_configs:
      - targets: ["127.0.0.1:9187"]
"""
ALLOWED = {
    "launch.py", "otel.env.example", "opentelemetry-javaagent.jar",
    "postgres-exporter.py", "postgres-prometheus.yaml", "postgres.env.example",
}


class InstrumentationError(Exception):
    pass


def register(subparsers):
    command = subparsers.add_parser("instrument", help="앱과 PostgreSQL 계측 준비")
    command.add_argument("--project-dir", type=Path, default=Path(".agent-rca"))
    command.add_argument("--json", action="store_true")
    actions = command.add_subparsers(dest="instrument_action", required=True)
    for action in ("plan", "apply", "status", "remove"):
        parser = actions.add_parser(action)
        parser.add_argument("--project-dir", type=Path, default=argparse.SUPPRESS)
        parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        if action in {"plan", "apply"}:
            parser.add_argument("--app-dir", type=Path, default=Path("."))
            parser.add_argument("--runtime", choices=tuple(MARKERS))
            parser.add_argument("--otel", action="store_true")
            parser.add_argument("--postgres", action="store_true")
            parser.add_argument("--java-agent", type=Path,
                                help="검토한 로컬 Java agent JAR을 관리 경로로 복사")
        if action in {"apply", "remove"}:
            parser.add_argument("--approve", action="store_true")


def file_info(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise InstrumentationError("심볼릭 링크 또는 재분석 지점은 사용할 수 없습니다.")
    return info


def checked_path(path):
    path = path.absolute()
    if ".." in path.parts:
        raise InstrumentationError("상위 경로 참조(..)를 사용할 수 없습니다.")
    for item in reversed((path, *path.parents)):
        file_info(item)
    return path


def regular_file(path):
    info = file_info(path)
    return bool(info and stat.S_ISREG(info.st_mode) and info.st_nlink == 1)


def discover(app):
    if not app.is_dir():
        raise InstrumentationError("앱 디렉터리를 찾을 수 없습니다.")
    detected = []
    for runtime, patterns in MARKERS.items():
        for pattern in patterns:
            if any(not item.is_symlink() and item.is_file() for item in app.glob(pattern)):
                detected.append(runtime)
                break
    return detected


def launcher_source(runtime):
    # Bundle the setup validator so the generated launcher stays standalone.
    constants = ("DIRECTORY", "STATE", "OVERRIDE", "GUIDE", "IGNORE", "IGNORE_RULE",
                 "IMAGES", "ENDPOINT")
    validation = [f"{name} = {getattr(otel_setup, name)!r}" for name in constants]
    validation.extend((
        f"NAME = re.compile({otel_setup.NAME.pattern!r})",
        f"SETUP = {tuple(otel_setup.SETUP)!r}",
        inspect.getsource(otel_setup._name),
        inspect.getsource(otel_setup._read),
    ))
    return LAUNCHER.format(runtime=runtime, validation="\n".join(validation))


def make_plan(args, project):
    app = checked_path(args.app_dir)
    if project == app or app.is_relative_to(project / MANAGED):
        raise InstrumentationError("앱과 별도의 Agent-RCA 관리 디렉터리를 지정하세요.")
    detected = discover(app)
    runtime = args.runtime or (detected[0] if len(detected) == 1 else None)
    if args.otel and not runtime:
        raise InstrumentationError("계측할 런타임을 --runtime으로 지정하세요.")
    source = None
    if args.java_agent:
        if not args.otel or runtime != "java":
            raise InstrumentationError("--java-agent는 Java와 --otel을 함께 지정해야 합니다.")
        source = checked_path(args.java_agent)
        managed = project / MANAGED
        if source.is_relative_to(managed) or source.suffix.lower() != ".jar" or not regular_file(source):
            raise InstrumentationError("별도의 로컬 Java agent JAR 파일을 지정하세요.")
    files = {}
    instructions = []
    if args.otel and runtime in MANUAL:
        instructions.append(MANUAL[runtime])
    elif args.otel:
        files["launch.py"] = launcher_source(runtime)
        files["otel.env.example"] = (
            "# 기존 OTLP 설정을 실행 프로세스의 환경에 설정하세요.\n"
            "# OTEL_SERVICE_NAME=my-service\n"
            "# OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318\n"
            "# OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf\n"
            "# OTLP 인증이 필요하면 OTEL_EXPORTER_OTLP_HEADERS를 외부에서 주입하세요.\n"
            + ENV_GUIDE[runtime] + "\n"
        )
        command = {"java": "java", "python": "python", "node": "node", "dotnet": "dotnet"}[runtime]
        instructions.append(
            "기존 OTLP 설정을 환경에 주입한 뒤 관리 경로의 "
            f"python launch.py -- {command} <기존 인수>를 실행하세요."
        )
        instructions.append(
            f"프로젝트 OTLP 설정을 사용하려면 python launch.py --use-project-otel -- {command} <기존 인수>를 실행하세요. "
            "기존 OTLP 헤더 환경 변수는 실행 전에 비우세요."
        )
        instructions.extend(INSTALL_GUIDE.get(runtime, ()))
        if source:
            files["opentelemetry-javaagent.jar"] = source
    if args.postgres:
        files.update({
            "postgres-exporter.py": EXPORTER,
            "postgres-prometheus.yaml": SCRAPE,
            "postgres.env.example": (
                "# RCA_POSTGRES_EXPORTER=/absolute/path/to/postgres_exporter\n"
                "# DATA_SOURCE_NAME은 실행 환경에 주입하세요.\n"
                "# 모니터링 전용 로그인 역할에 pg_monitor를 부여하고 데이터베이스 CONNECT만 허용하세요.\n"
            ),
        })
        instructions.append(
            "별도 모니터링 계정으로 postgres-exporter.py를 시작하고 같은 호스트의 "
            "Prometheus scrape_configs에 postgres-prometheus.yaml의 작업을 추가하세요."
        )
    result = {
        "detected": detected, "runtime": runtime, "otel": args.otel,
        "postgres": args.postgres, "files": sorted({MANIFEST, *files}) if files else [],
        "instructions": instructions,
    }
    return result, files


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inventory(directory):
    if not file_info(directory):
        return "absent", {}
    if not directory.is_dir():
        return "modified", {}
    manifest = directory / MANIFEST
    if not regular_file(manifest) or manifest.stat().st_size > 8192:
        return "modified", {}
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        files = data["files"]
        if data["version"] != 1 or not isinstance(files, dict) or not files or files.keys() - ALLOWED:
            return "modified", {}
    except (AttributeError, KeyError, TypeError, ValueError):
        return "modified", {}
    if {item.name for item in directory.iterdir()} != {MANIFEST, *files}:
        return "modified", {}
    for name, expected in files.items():
        path = directory / name
        if not regular_file(path) or digest(path) != expected:
            return "modified", {}
    return "applied", files


def install(project, files):
    directory = project / MANAGED
    if not project.is_dir() or not regular_file(project / "project.json"):
        raise InstrumentationError("기존 Agent-RCA 프로젝트 디렉터리를 지정하세요.")
    if file_info(directory):
        raise InstrumentationError("관리 경로가 이미 있습니다. status로 확인하세요.")
    with tempfile.TemporaryDirectory(prefix=".instrumentation-", dir=project) as temporary:
        staging = Path(temporary) / MANAGED
        staging.mkdir()
        hashes = {}
        for name, contents in files.items():
            destination = staging / name
            if isinstance(contents, Path):
                shutil.copyfile(contents, destination)
            else:
                destination.write_text(contents, encoding="utf-8")
            hashes[name] = digest(destination)
        (staging / MANIFEST).write_text(
            json.dumps({"version": 1, "files": hashes}, indent=2) + "\n", encoding="utf-8"
        )
        if file_info(directory):
            raise InstrumentationError("관리 경로가 이미 있습니다.")
        staging.rename(directory)


def execute(args):
    action = args.instrument_action
    if action in {"apply", "remove"} and not args.approve:
        raise InstrumentationError("변경을 승인하려면 --approve를 지정하세요.")
    project = checked_path(args.project_dir)
    directory = project / MANAGED
    if action in {"plan", "apply"}:
        result, files = make_plan(args, project)
        if action == "plan":
            return {"status": "planned", **result}
        if not (args.otel or args.postgres):
            raise InstrumentationError("적용할 기능을 --otel 또는 --postgres로 지정하세요.")
        if not files:
            return {"status": "manual", **result}
        install(project, files)
        return {"status": "applied", **result}
    state, files = inventory(directory)
    if action == "status" or state == "absent":
        return {"status": state, "files": sorted(files)}
    if state == "modified":
        raise InstrumentationError("관리 파일이 변경되었거나 확인할 수 없어 삭제를 중단했습니다.")
    for name in files:
        path = directory / name
        if not regular_file(path) or digest(path) != files[name]:
            raise InstrumentationError("관리 파일이 변경되어 삭제를 중단했습니다.")
        path.unlink()
    (directory / MANIFEST).unlink()
    directory.rmdir()
    return {"status": "removed", "files": sorted(files)}


def handle(args):
    code = 0
    try:
        result = execute(args)
    except KeyboardInterrupt:
        result, code = {"status": "cancelled"}, 130
    except InstrumentationError as error:
        result, code = {"status": "error", "detail": str(error)}, 1
    except (OSError, ValueError):
        result, code = {"status": "error", "detail": "계측 경로와 접근 권한을 확인하세요."}, 1
    print(json.dumps(result, ensure_ascii=args.json, indent=2))
    return code
