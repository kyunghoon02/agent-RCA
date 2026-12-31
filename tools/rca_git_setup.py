"""Manage the standalone CLI's optional local Git investigation override."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import tempfile

import yaml

from incident_platform.code_correlation import _GitBudget, _blob, _function_ranges, _path
from incident_platform.investigation_probes import _identifier, build_probes
from incident_platform.krca_runtime import load_krca_runtime_config

_FILENAME = "compose.git.yaml"
_PAYLOAD = "git-investigation.json"
_HEADER = f"# Managed by agent-rca git setup. Edit {_PAYLOAD} to add mappings.\n"
_MANAGED_BY = "agent-rca git setup"
_REPOSITORY = "/run/agent-rca/git/checkout"
_REPOSITORY_ENV = "KRCA_CHECKOUT_GIT_DIR"
_CONFIG = "/run/agent-rca/git-investigation.json"
_WORKERS = ("agent-worker", "investigation-worker")
_SYMBOL = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")


def _host_path(value):
    if not isinstance(value, (str, Path)):
        raise ValueError("Provide a local checkout path.")
    raw = str(value)
    if not raw or raw.startswith(("//", "\\\\")) or re.search(r"[$\x00-\x1f\x7f]", raw):
        raise ValueError("Use a local checkout path without dollar signs or control characters.")
    return Path(value)


def _repository(value):
    try:
        root = _host_path(value).expanduser().resolve(strict=True)
        _host_path(root)
        metadata = root / ".git"
        if metadata.resolve() != metadata or not metadata.is_dir():
            raise ValueError("Use the root of a regular local Git clone.")
        if any((metadata / file).exists() or (metadata / file).is_symlink() for file in (
            "commondir", "objects/info/alternates", "objects/info/http-alternates",
        )):
            raise ValueError("Use a self-contained Git clone without shared object storage.")
        for file in ("HEAD", "config", "objects", "refs"):
            item = metadata / file
            if item.resolve() != item or not item.exists():
                raise ValueError("Use a self-contained Git metadata directory.")
        git = _GitBudget(root)
        checkout = git("rev-parse", "--show-toplevel")
        if checkout and Path(os.fsdecode(checkout.rstrip(b"\r\n"))).resolve() == root:
            if git("config", "--local", "--get", "core.worktree") is not None:
                raise ValueError("Use a clone with Git's default working tree layout.")
            if git("rev-parse", "--verify", "HEAD^{commit}"):
                return metadata, git
    except (OSError, RuntimeError):
        pass
    raise ValueError("Use the root of a readable local Git clone with a committed HEAD.")


def _project_scope(project, service):
    try:
        adapter = load_krca_runtime_config(project / "adapter.yaml")
        config = json.loads((project / "project.json").read_text(encoding="utf-8"))
        scope = {
            "cluster_id": _identifier(adapter.cluster_id),
            "namespace": _identifier(adapter.namespace),
            "environment": _identifier(config["environment"]),
        }
        _identifier(service)
    except (OSError, ValueError, TypeError, KeyError):
        raise ValueError("Use an initialized project with valid adapter, scope and service names.") from None
    operations = {
        profile.alerting_api.operation for profile in adapter.profiles
        if profile.alerting_api.service == service
    }
    if not operations:
        raise ValueError("Choose an alerting service declared by the project adapter.")
    return scope, operations


def _automatic_mapping(git, operations):
    # Only use a unique, literal symbol match. An HTTP route does not identify a function.
    subjects = {name for name in operations if len(name) <= 128 and _SYMBOL.fullmatch(name)}
    if len(subjects) != 1:
        return None
    subject = subjects.pop()
    listing = git("ls-tree", "-rz", "HEAD")
    if listing is None:
        return None
    candidates = []
    for row in listing.split(b"\0"):
        mode, _, raw = row.partition(b"\t")
        if not mode.startswith((b"100644 blob ", b"100755 blob ")) or not raw.endswith(b".py"):
            continue
        file = os.fsdecode(raw)
        if not _path(file):
            return None
        candidates.append(file)
        if len(candidates) > 50:
            return None
    matches = []
    for file in candidates:
        blob = _blob(git, "HEAD", file)
        if blob is None:
            return None
        ranges = _function_ranges(blob, file, "HEAD", [])
        if subject in ranges and ranges[subject] is None:
            return None
        if subject in ranges:
            matches.append(file)
    if len(matches) == 1:
        return {"file": matches[0], "function": subject, "subjects": [subject]}
    return None


def _override(metadata, config_path):
    worker = {
        "environment": {
            "ACTIVE_INVESTIGATION_CONFIG": _CONFIG,
            "PROMETHEUS_URL": "${PROMETHEUS_BASE_URL:?initialize the agent-rca project}",
            _REPOSITORY_ENV: _REPOSITORY,
        },
        "configs": [{"source": "agent_rca_git_investigation", "target": _CONFIG}],
        "volumes": [{
            "type": "bind",
            "source": metadata.as_posix(),
            "target": f"{_REPOSITORY}/.git",
            "read_only": True,
            "bind": {"create_host_path": False},
        }],
    }
    return {
        "services": {name: worker for name in _WORKERS},
        "configs": {"agent_rca_git_investigation": {"file": config_path.as_posix()}},
    }


def _config_path(project):
    return _host_path(project.resolve() / _PAYLOAD)


def _read_override(project):
    path = project / _FILENAME
    try:
        if path.is_symlink():
            raise ValueError("The Git override must be a regular project file.")
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError):
        raise ValueError("The project Git override could not be read.") from None
    if not content.startswith(_HEADER):
        raise ValueError("A user-managed Compose file occupies the Git override path.")
    try:
        data = yaml.safe_load(content)
        config_path = _config_path(project)
        metadata = _host_path(data["services"]["agent-worker"]["volumes"][0]["source"])
        if (not metadata.is_absolute() or metadata.name != ".git"
                or data != _override(metadata, config_path)
                or config_path.resolve() != config_path or not config_path.is_file()):
            raise ValueError
        config = json.loads(config_path.read_text(encoding="utf-8"))
        settings = config["code_correlation"]
        service, = settings["services"]
        scope = {key: config[key] for key in ("environment", "cluster_id", "namespace")}
        binding = settings["services"][service]
        if (config["managed_by"] != _MANAGED_BY or settings["enabled"] is not True
                or binding["repository_env"] != _REPOSITORY_ENV
                or any(binding[key] != value for key, value in scope.items())
                or not isinstance(binding["functions"], list) or len(binding["functions"]) > 32):
            raise ValueError
        return metadata, config, service, scope, binding["functions"]
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, IndexError, yaml.YAMLError):
        raise ValueError("The generated Git override has invalid settings.") from None


def _readiness(config, service, mappings):
    now = datetime.now(timezone.utc)
    try:
        probes = build_probes(
            config, service=service, start=now - timedelta(minutes=1), end=now,
            prometheus_url="http://localhost:9090",
        )
    except (ValueError, TypeError, KeyError):
        raise ValueError("The Git override has invalid investigation probe settings.") from None
    probe_subjects = {key.partition(":")[0] for key in probes}
    for item in mappings:
        if (not isinstance(item, dict) or not _path(item.get("file"))
                or not isinstance(item.get("function"), str) or not item["function"]
                or not isinstance(item.get("subjects"), list)
                or any(not isinstance(subject, str) for subject in item["subjects"])):
            raise ValueError("The Git override has an invalid function mapping.")
    if any(probe_subjects.intersection(item["subjects"][:32]) for item in mappings):
        return ("Git connected. Mappings and probes configured. "
                "Correlation requires matching telemetry and consecutive deployments with full commit SHAs.")
    return ("Git connected. Mapping needed. Add function mappings and matching investigation probes "
            f"in {_PAYLOAD}. Correlation requires matching telemetry and deployment commit SHAs.")


def _publish(path, content, *, mode):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                     dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
    try:
        temporary.write_text(content, encoding="utf-8", newline="\n")
        temporary.chmod(mode)
        published_stat = temporary.stat()
        # Publish a complete file without replacing a concurrent or user-owned file.
        os.link(temporary, path)
    finally:
        temporary.unlink()
    return published_stat


def configure(project: Path, options: dict) -> str:
    """Connect one service to a trusted local checkout without editing project inputs."""
    service = options.get("service")
    scope, operations = _project_scope(project, service)
    metadata, git = _repository(options.get("path"))
    existing = _read_override(project)
    if existing is not None:
        if existing[0] == metadata and existing[2:4] == (service, scope):
            return _readiness(existing[1], service, existing[4])
        raise ValueError("Disconnect the existing Git connection before changing checkout or scope.")
    mapping = _automatic_mapping(git, operations)
    mappings = [mapping] if mapping else []
    probes = [{"kind": "function", "subject": subject, "signal": "duration_ms"}
              for item in mappings for subject in item["subjects"]]
    config = {
        **scope,
        "managed_by": _MANAGED_BY,
        "single_scope": True,
        "services": {service: probes},
        "code_correlation": {
            "enabled": True,
            "lookback_seconds": 1800,
            "services": {service: {**scope, "repository_env": _REPOSITORY_ENV, "functions": mappings}},
        },
    }
    result = _readiness(config, service, mappings)
    payload = json.dumps(config, indent=2) + "\n"
    config_path = _config_path(project)
    rendered = _HEADER + yaml.safe_dump(_override(metadata, config_path), sort_keys=False)
    try:
        # Compose mounts source files with their host permissions. The worker runs as UID 65532.
        published_stat = _publish(config_path, payload, mode=0o644)
        try:
            _publish(project / _FILENAME, rendered, mode=0o600)
        except OSError:
            try:
                if os.path.samestat(published_stat, config_path.lstat()):
                    config_path.unlink()
            except FileNotFoundError:
                pass
            raise
    except FileExistsError:
        raise ValueError("A Git override already exists. Check the connection status.") from None
    except OSError:
        raise ValueError("Could not publish the Git override in the project directory.") from None
    return result


def disconnect(project: Path) -> str:
    """Remove the managed override and investigation configuration."""
    if _read_override(project) is None:
        return "Git is disconnected."
    try:
        (project / _FILENAME).unlink(missing_ok=True)
        _config_path(project).unlink(missing_ok=True)
    except OSError:
        raise ValueError("Could not remove the project Git override.") from None
    return "Git disconnected. Restart the standalone workers to apply the change."


def status(project: Path) -> str:
    existing = _read_override(project)
    if existing is None:
        return "Git is disconnected."
    _, config, service, _, mappings = existing
    compose_files(project)
    return _readiness(config, service, mappings)


def compose_files(project: Path) -> list[Path]:
    existing = _read_override(project)
    if existing is None:
        return []
    metadata, config, service, saved_scope, mappings = existing
    scope, _ = _project_scope(project, service)
    if scope != saved_scope:
        raise ValueError("Project scope changed. Disconnect Git and configure it again.")
    if _repository(metadata.parent)[0] != metadata:
        raise ValueError("The connected Git checkout moved. Disconnect Git and configure it again.")
    _readiness(config, service, mappings)
    return [project / _FILENAME]
