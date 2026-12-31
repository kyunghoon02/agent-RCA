"""Opt-in OTLP/HTTP discovery for standalone CLI projects."""

import json
from pathlib import Path
import re
import secrets
import shutil
import tempfile


DISCOVERY = Path(__file__).resolve().parents[1] / "platform/standalone/compose.discovery.yaml"
DIRECTORY = "otel"
STATE = "settings.json"
OVERRIDE = "compose.yaml"
GUIDE = "README.md"
IGNORE = ".gitignore"
IGNORE_RULE = f"/{STATE}\n"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")
ENDPOINT = "http://127.0.0.1:4318/v1/traces"
IMAGES = """services:
  discovery:
    image: ${AGENT_RCA_LOCAL_IMAGE_PREFIX:?use the agent-rca CLI}-discovery:local
  discovery-api:
    image: ${AGENT_RCA_LOCAL_IMAGE_PREFIX:?use the agent-rca CLI}-runtime:local
"""
SETUP = {
    "python": (
        "앱 의존성이 설치된 전용 가상환경에서 실행합니다. 해당 환경에 패키지를 설치할 권한이 필요합니다.",
        "python -m pip install opentelemetry-distro opentelemetry-exporter-otlp\n"
        "opentelemetry-bootstrap -a install",
        "opentelemetry-instrument python app.py",
    ),
    "java": (
        "공식 Java 에이전트 JAR를 받아 앱 실행 계정이 읽을 수 있는 위치에 둡니다. "
        "https://opentelemetry.io/docs/zero-code/java/agent/getting-started/",
        "",
        "java -javaagent:./opentelemetry-javaagent.jar -jar app.jar",
    ),
    "node": (
        "앱 런타임에서 접근할 수 있도록 OpenTelemetry 패키지를 설치합니다. "
        "설치 시 패키지 매니페스트와 잠금 파일이 갱신될 수 있습니다. 아래 예시는 CommonJS 앱용입니다.",
        "npm install @opentelemetry/api @opentelemetry/auto-instrumentations-node",
        "node --require @opentelemetry/auto-instrumentations-node/register app.js",
    ),
    "generic": (
        "앱이나 Collector가 이미 OTLP/HTTP protobuf trace 내보내기를 지원해야 합니다. "
        "Collector를 쓴다면 trace 파이프라인에 위 주소와 인증 헤더를 갖는 OTLP/HTTP exporter를 연결합니다. "
        "환경 변수를 읽는 SDK라면 아래 변수를 설정한 셸에서 기존 실행 명령을 사용합니다.",
        "",
        "",
    ),
}


def _name(value):
    return isinstance(value, str) and NAME.fullmatch(value)


def _read(project):
    directory = project / DIRECTORY
    if directory.is_symlink() or directory.is_junction():
        raise ValueError("OTLP 설정 경로에 링크를 사용할 수 없습니다.")
    if not directory.exists():
        return None
    try:
        filenames = {item.name for item in directory.iterdir()}
        if filenames - {IGNORE} != {STATE, OVERRIDE, GUIDE}:
            raise ValueError
        if IGNORE in filenames:
            ignore = directory / IGNORE
            if ignore.is_symlink() or not ignore.is_file() or ignore.read_text(encoding="utf-8") != IGNORE_RULE:
                raise ValueError
        paths = [directory / name for name in (STATE, OVERRIDE, GUIDE)]
        if any(path.is_symlink() or not path.is_file() for path in paths):
            raise ValueError
        settings = json.loads(paths[0].read_text(encoding="utf-8"))
        if (not isinstance(settings, dict)
                or set(settings) != {"language", "service", "environment", "token"}
                or not isinstance(settings["language"], str)
                or settings["language"] not in SETUP
                or not _name(settings["service"])
                or not _name(settings["environment"])
                or not isinstance(settings["token"], str)
                or not re.fullmatch(r"[a-f0-9]{64}", settings["token"])
                or paths[1].read_text(encoding="utf-8") != IMAGES):
            raise ValueError
    except (OSError, ValueError):
        raise ValueError("OTLP 설정을 읽을 수 없습니다. 생성된 파일과 접근 권한을 확인하세요.") from None
    return settings


def _guide(settings):
    language, service = settings["language"], settings["service"]
    note, install, launch = SETUP[language]
    variables = {
        "OTEL_SERVICE_NAME": service,
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": ENDPOINT,
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "http/protobuf",
        "OTEL_TRACES_EXPORTER": "otlp",
        "OTEL_METRICS_EXPORTER": "none",
        "OTEL_LOGS_EXPORTER": "none",
    }
    shell = "\n".join(f"export {key}='{value}'" for key, value in variables.items())
    powershell = "\n".join(f"$env:{key} = '{value}'" for key, value in variables.items())
    installation = f"\n```text\n{install}\n```\n" if install else ""
    return f"""# {service} OTLP trace 연결

먼저 `agent-rca start --project-dir <프로젝트 경로>`를 실행합니다. 로컬 Docker 접근 권한과
비어 있는 TCP 포트 4318이 필요합니다. 수신 주소는 {ENDPOINT}입니다.
이 예시는 Agent-RCA와 같은 호스트에서 직접 실행하는 앱을 대상으로 합니다.
앱이 같은 Compose 네트워크의 컨테이너라면 `http://discovery:4318/v1/traces`를 사용하고
앱 실행 환경에만 토큰을 주입하세요.

{note}
{installation}
별도 앱 실행 셸에서 `OTEL_SETTINGS`를 이 프로젝트의 `otel/settings.json` 절대 경로로 바꿉니다.
앱 실행 예시의 진입점과 인수는 평소 실행 명령에 맞게 바꿉니다. 셸 추적, 환경 변수 덤프,
파일 공유를 피하고 기존 APM 또는 OpenTelemetry 에이전트와의 중복 설정을 확인하세요.

## POSIX 셸

```sh
(
OTEL_SETTINGS='/absolute/path/to/project/otel/settings.json'
token=$(python -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["token"])' "$OTEL_SETTINGS") || exit 1
{shell}
export OTEL_EXPORTER_OTLP_TRACES_HEADERS="Authorization=Bearer%20$token"
unset token
{launch or '# 이 위치에서 기존 앱 실행 명령을 실행합니다.'}
)
```

## PowerShell

```powershell
$OTEL_SETTINGS = 'C:/path/to/project/otel/settings.json'
$settings = Get-Content -LiteralPath $OTEL_SETTINGS -Raw -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
if ($settings.token -cnotmatch '^[a-f0-9]{{64}}$') {{ throw 'OTLP 설정 파일을 확인하세요.' }}
{powershell}
$env:OTEL_EXPORTER_OTLP_TRACES_HEADERS = "Authorization=Bearer%20$($settings.token)"
Remove-Variable settings
{launch or '# 이 위치에서 기존 앱 실행 명령을 실행합니다.'}
```

지원되는 프레임워크에서 새 요청을 발생시킨 뒤 Viewer의 관측 경로를 확인합니다.
사용 가능한 경로는 앱과 계측 라이브러리가 내보낸 span에 따라 달라집니다.
종료할 때는 앱을 평소 명령으로 다시 실행하고 계측용 셸을 닫습니다.
"""


def configure(project: Path, options: dict) -> str:
    if not isinstance(options, dict):
        raise ValueError("OTLP 계측 옵션을 확인하세요.")
    language = options.get("language")
    if language is None:
        language = "generic"
    service = options.get("service")
    if not isinstance(language, str) or language not in SETUP:
        raise ValueError("계측 언어는 python, java, node, generic 중 하나여야 합니다.")
    if not _name(service):
        raise ValueError("서비스 이름은 영문자 또는 숫자로 시작하고 영문자, 숫자, 점, 밑줄, 하이픈을 최대 63자까지 사용하세요.")
    try:
        config = json.loads((project / "project.json").read_text(encoding="utf-8"))
        if not isinstance(config, dict) or not _name(config.get("environment")):
            raise ValueError
        env_lines = (project / ".env").read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        raise ValueError("먼저 agent-rca init으로 프로젝트를 초기화하고 파일 접근 권한을 확인하세요.") from None
    for line in env_lines:
        key, _, value = line.partition("=")
        if key in {"WEBHOOK_PORT", "VIEWER_PORT"} and re.fullmatch(r"0*4318", value):
            raise ValueError("TCP 포트 4318은 OTLP 수신 전용입니다. Webhook 또는 Viewer 포트를 변경하세요.")

    current = _read(project)
    if current:
        if (current["language"], current["service"], current["environment"]) != (
            language, service, config["environment"]
        ):
            raise ValueError("기존 OTLP 설정을 해제한 뒤 다른 언어, 서비스 또는 환경으로 연결하세요.")
        return status(project)

    settings = {
        "language": language,
        "service": service,
        "environment": config["environment"],
        "token": secrets.token_hex(32),
    }
    staging = None
    try:
        staging = Path(tempfile.mkdtemp(prefix=".otel-", dir=project))
        for name, content in {
            STATE: json.dumps(settings, indent=2) + "\n",
            OVERRIDE: IMAGES,
            GUIDE: _guide(settings),
            IGNORE: IGNORE_RULE,
        }.items():
            path = staging / name
            path.touch(mode=0o600, exist_ok=False)
            path.write_text(content, encoding="utf-8", newline="\n")
        staging.rename(project / DIRECTORY)
    except OSError:
        raise ValueError("OTLP 설정을 저장할 수 없습니다. 프로젝트 접근 권한과 기존 설정을 확인하세요.") from None
    finally:
        if staging is not None and staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
    return status(project)


def disconnect(project: Path) -> str:
    if _read(project) is None:
        return "OTLP 연결 설정이 없습니다."
    try:
        with tempfile.TemporaryDirectory(prefix=".otel-remove-", dir=project) as staging:
            (project / DIRECTORY).rename(Path(staging) / DIRECTORY)
    except OSError:
        raise ValueError("OTLP 설정 해제 중 파일 접근 오류가 발생했습니다. 프로젝트 상태와 파일 권한을 확인하세요.") from None
    return (
        "OTLP 연결 설정을 해제했습니다. 앱을 기존 명령으로 다시 실행하고 계측용 셸을 닫으세요. "
        "이미 실행 중인 이 프로젝트의 discovery와 discovery-api 컨테이너는 Docker에서 직접 제거한 뒤 "
        "agent-rca start로 설정을 반영하세요."
    )


def status(project: Path) -> str:
    settings = _read(project)
    if settings is None:
        return "OTLP 연결 설정이 없습니다."
    return (
        f"{settings['service']} ({settings['language']}) OTLP 설정이 준비되었습니다. 수신 주소 {ENDPOINT}\n"
        "로컬 Docker 접근 권한과 TCP 포트 4318을 확인한 뒤 agent-rca start를 실행하세요. "
        "앱 실행 방법은 프로젝트의 otel/README.md에 있습니다. 생성된 otel/settings.json은 비공개로 유지하세요. "
        "실제 trace 수신 여부는 앱에 요청을 보낸 뒤 Viewer에서 확인하세요."
    )


def compose_files(project: Path) -> list[Path]:
    if _read(project) is None:
        return []
    return [DISCOVERY, project.resolve() / DIRECTORY / OVERRIDE]


def compose_env(project: Path) -> dict[str, str]:
    settings = _read(project)
    if settings is None:
        return {}
    return {
        "DISCOVERY_ENVIRONMENT": settings["environment"],
        "DISCOVERY_TOKEN": settings["token"],
    }
