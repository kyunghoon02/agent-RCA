"""Read the approved investigation catalog and scoped metadata candidates."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
from urllib.parse import urlencode

from incident_platform import deep_probes
from incident_platform.errors import ProviderError
from incident_platform.investigation_probes import _identifier, _matchers
from incident_platform.providers.http import BoundedJSONTransport
from tools import rca_git_setup, rca_investigation_setup as setup

_PREFIX = re.compile(r"[A-Za-z][A-Za-z0-9_]{2,31}")
_METRIC = re.compile(r"[A-Za-z_:][A-Za-z0-9_:]{0,127}")
_KIND_FIELDS = {"loki": ("path", "exception", "frame"), "tempo": ("span",)}
_RESULT_LIMIT = 24


class CatalogInputError(ValueError):
    """A fixed input diagnostic suitable for printing to the operator."""


def _window(start, end):
    try:
        first, last = (datetime.fromisoformat(value.replace("Z", "+00:00")) for value in (start, end))
        if first.utcoffset() is None or last.utcoffset() is None:
            raise ValueError
        first, last = first.astimezone(timezone.utc), last.astimezone(timezone.utc)
        if not 30 <= (last - first).total_seconds() <= 3600:
            raise ValueError
        return first, last
    except (ValueError, OverflowError):
        raise CatalogInputError("Use timezone-aware start and end timestamps 30 to 3600 seconds apart.") from None


def _payload(project, config, adapter, scope):
    runtime_path = os.environ.get("ACTIVE_INVESTIGATION_CONFIG", "").strip()
    if runtime_path:
        payload = json.loads(setup._read_text(Path(runtime_path)), object_pairs_hook=setup._object)
    else:
        generated = setup.runtime_env(project, config, adapter)
        if generated:
            payload = json.loads(generated[setup._PAYLOAD_ENV])
        else:
            git = rca_git_setup._read_override(project)
            payload = git[1] if git else {"services": {}, **scope}
    if not isinstance(payload, dict) or any(payload.get(k) != v for k, v in scope.items()):
        raise CatalogInputError("Investigation configuration scope differs from the project and adapter.")
    return payload


def _approved_deep(payload, service, start, end):
    # Building the probes reuses runtime validation without reading either provider.
    deep_probes.build_deep_probes(payload, service=service, start=start, end=end)
    settings = payload.get("deep_probes", {})
    entries = settings["services"].get(service, {}) if settings.get("enabled") else {}
    return {
        provider: [
            {"kind": kind, "alias": alias}
            for kind in kinds
            for alias in sorted(entries.get(kind, {}).values())
        ]
        for provider, kinds in _KIND_FIELDS.items()
    }


def _recordings(payload, service, start, end, url):
    if not url:
        return {"status": "unavailable", "reason": "Prometheus is disconnected.", "items": []}
    try:
        from incident_platform.investigation_probes import discover_catalog

        rows = discover_catalog(payload, service=service, start=start, end=end, prometheus_url=url)
    except (ProviderError, ImportError, ValueError, OSError, OverflowError):
        return {"status": "unavailable", "reason": "Recording catalog read failed.", "items": []}
    return {"status": "ok", "items": [item for row in rows if (item := _public_recording(row))]}


def _public_recording(row):
    # Copy public identifiers only. Never forward provider errors, labels or samples.
    if not isinstance(row, dict) or type(row.get("discovered")) is not bool:
        return None
    try:
        kind, subject, signal = (_identifier(row.get(field)) for field in ("kind", "subject", "signal"))
    except ValueError:
        return None
    key = f"{subject}:{signal}"
    if row.get("key") != key:
        return None
    return dict(key=key, kind=kind, subject=subject, signal=signal, discovered=row["discovered"])


def _prometheus_candidates(url, scope, start, end, prefixes):
    if not url:
        return {"status": "unavailable", "reason": "Prometheus is disconnected.", "items": []}
    # A range function proves a sample exists in (start, end]. Grouping leaves
    # only the metric name and exact scope, plus Prometheus's constant group value.
    matchers = _matchers(scope)
    prefix_pattern = "|".join(prefixes)
    duration_ms = (end - start) // timedelta(milliseconds=1)
    expression = (
        f'group by (__name__,{",".join(scope)}) '
        f'(last_over_time({{{matchers},__name__=~"({prefix_pattern}).*"}}[{duration_ms}ms]))'
    )
    params = urlencode({"query": expression, "time": end.isoformat(timespec="milliseconds"),
                        "timeout": "1s", "limit": _RESULT_LIMIT + 1})
    try:
        response = BoundedJSONTransport(max_response_bytes=32 * 1024).get_json(
            f"{url.rstrip('/')}/api/v1/query?{params}", timeout_seconds=2,
        )
        data = response["data"]
        rows = data["result"]
        if (response.get("status") != "success" or response.get("warnings") or response.get("infos")
                or data.get("resultType") != "vector" or not isinstance(rows, list)
                or len(rows) > _RESULT_LIMIT):
            raise ValueError
        names = set()
        for row in rows:
            labels = row["metric"]
            name = labels["__name__"]
            if (not isinstance(name, str) or not _METRIC.fullmatch(name)
                    or not name.startswith(prefixes) or labels != dict(scope, __name__=name)):
                raise ValueError
            names.add(name)
    except (ProviderError, OSError, ValueError, TypeError, KeyError):
        return {"status": "unavailable", "reason": "Scoped metric metadata read failed or exceeded its limits.",
                "items": []}
    return {"status": "ok", "items": [{"name": name, "approved": False} for name in sorted(names)]}


def catalog(args, project, config, adapter):
    start, end = _window(args.start, args.end)
    prefixes = tuple(dict.fromkeys(args.metric_prefix))
    if args.metadata_candidates:
        if not 1 <= len(args.metric_prefix) <= 4 or any(not _PREFIX.fullmatch(p) for p in prefixes):
            raise CatalogInputError("Supply one to four allowed metric prefixes of 3 to 32 letters, digits or underscores.")
        if any(t.microsecond % 1000 for t in (start, end)):
            raise CatalogInputError("Prometheus metadata timestamps require millisecond precision.")
    elif prefixes:
        raise CatalogInputError("Use --metadata-candidates with --metric-prefix.")
    try:
        scope = setup._scope(config, adapter, _identifier(args.service))
    except ValueError:
        raise CatalogInputError("Choose an alerting service declared by the Prometheus adapter.") from None
    payload = _payload(project, config, adapter, scope)
    approved_deep = _approved_deep(payload, args.service, start, end)
    url = config["prometheus_url"]
    recordings = _recordings(payload, args.service, start, end, url)
    scope["service"] = args.service
    candidates = {"status": "disabled"}
    if args.metadata_candidates:
        candidates = {
            "status": "requested",
            "prometheus": _prometheus_candidates(url, scope, start, end, prefixes),
            "loki": {"status": "unsupported", "items": [],
                     "reason": "No verified metadata API binds parsed field names to all scope labels and the exact time window."},
            "tempo": {"status": "unsupported", "items": [],
                      "reason": "No verified metadata API binds attribute names to all scope labels and the exact time window."},
        }
    return {"status": "ok", "scope": scope, "window": {"start": start.isoformat(), "end": end.isoformat()},
            "recording_catalog": recordings, "approved_deep_aliases": approved_deep,
            "metadata_candidates": candidates}
