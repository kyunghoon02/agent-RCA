"""Bounded, authenticated, read-only HTTP transport for the RCA Viewer."""

from __future__ import annotations

import hmac
import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from http import HTTPStatus
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple
from urllib.parse import parse_qsl, unquote

from .discovery import DiscoveryScope, bounded_text
from .errors import ContractViolation
from .http_receiver import HTTPResponse
from .report_update import analysis_update, latest_sli_report_id
from .viewer import IncidentViewerQueryService
from .viewer_extensions import ViewerExtensions, encode_viewer_timestamp
from .viewer_investigation import (
    EVIDENCE_REF_PATTERN,
    investigation_evidence_detail,
    investigation_payload,
)


INCIDENTS_PATH = "/api/v1/incidents"
_MEMORY_PATH = "/api/v1/memory/search"
_GRAPH_PATH = "/api/v1/discovery/graph"
_DIFF_PATH = "/api/v1/discovery/diff"
_EXTENSION_PATHS = frozenset({_MEMORY_PATH, _GRAPH_PATH, _DIFF_PATH})
_DETAIL_PATH = re.compile(
    r"^/api/v1/incidents/(?P<incident_id>inc-[a-z0-9][a-z0-9-]{7,63})"
    r"(?:/(?P<view>work|recovery|investigation)"
    rf"|/investigation/evidence/(?P<raw_ref>{EVIDENCE_REF_PATTERN}))?$"
)
_RFC3339 = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,9})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_LIST_PARAMETERS = frozenset(
    {"status", "severity", "namespace", "search", "limit", "cursor"}
)


@dataclass(frozen=True)
class ViewerHTTPConfig:
    bearer_token: str
    default_page_size: int = 50
    max_query_string_bytes: int = 4096
    max_response_bytes: int = 8 * 1024 * 1024

    def __post_init__(self) -> None:
        if len(self.bearer_token) < 16:
            raise ValueError("Viewer bearer token must contain at least 16 characters")
        if not 1 <= self.default_page_size <= 100:
            raise ValueError("Viewer default page size must be between 1 and 100")
        if not 256 <= self.max_query_string_bytes <= 16 * 1024:
            raise ValueError("Viewer query-string limit is outside the allowed range")
        if not 1024 <= self.max_response_bytes <= 32 * 1024 * 1024:
            raise ValueError("Viewer response limit is outside the allowed range")


def _request_id(candidate: Optional[str]) -> str:
    if candidate and _REQUEST_ID_PATTERN.fullmatch(candidate):
        return candidate
    return f"req-{uuid.uuid4().hex}"


def _encoded_json(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
        default=encode_viewer_timestamp,
    ).encode("utf-8")


def _json_response(
    status: HTTPStatus,
    payload: Mapping[str, Any],
    *,
    request_id: str,
    extra_headers: Iterable[Tuple[str, str]] = (),
) -> HTTPResponse:
    body = _encoded_json(payload)
    return HTTPResponse(
        status=status,
        body=body,
        headers=(
            ("Content-Type", "application/json"),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"),
            ("Referrer-Policy", "no-referrer"),
            ("X-Request-ID", request_id),
            *tuple(extra_headers),
        ),
    )


def _error_response(
    status: HTTPStatus,
    *,
    code: str,
    message: str,
    request_id: str,
    extra_headers: Iterable[Tuple[str, str]] = (),
) -> HTTPResponse:
    return _json_response(
        status,
        {
            "error": {"code": code, "message": message},
            "request_id": request_id,
        },
        request_id=request_id,
        extra_headers=extra_headers,
    )


class IncidentViewerHTTPAPI:
    """Expose only bounded Viewer service reads over authenticated HTTP GET."""

    def __init__(
        self,
        service: IncidentViewerQueryService,
        config: ViewerHTTPConfig,
        *,
        extensions: ViewerExtensions | None = None,
        investigation_reader: Callable[[str], dict | None] | None = None,
    ) -> None:
        self._service = service
        self.config = config
        self._extensions = extensions
        self._investigation_reader = investigation_reader

    def handle(
        self,
        *,
        method: str,
        path: str,
        query_string: str,
        headers: Mapping[str, str],
    ) -> HTTPResponse:
        normalized_headers = {
            str(key).lower(): str(value) for key, value in headers.items()
        }
        request_id = _request_id(normalized_headers.get("x-request-id"))
        method = method.upper()

        if path == "/healthz":
            if method != "GET":
                return _error_response(
                    HTTPStatus.METHOD_NOT_ALLOWED,
                    code="METHOD_NOT_ALLOWED",
                    message="healthz only accepts GET",
                    request_id=request_id,
                    extra_headers=(("Allow", "GET"),),
                )
            return _json_response(
                HTTPStatus.OK,
                {"request_id": request_id, "status": "ok"},
                request_id=request_id,
            )

        route = _DETAIL_PATH.fullmatch(unquote(path))
        extension_route = path in _EXTENSION_PATHS or (
            route is not None and route.group("view") == "recovery"
        )
        if (path != INCIDENTS_PATH and route is None and not extension_route) or (
            extension_route and self._extensions is None
        ):
            return _error_response(
                HTTPStatus.NOT_FOUND,
                code="NOT_FOUND",
                message="route not found",
                request_id=request_id,
            )
        if method != "GET":
            return _error_response(
                HTTPStatus.METHOD_NOT_ALLOWED,
                code="METHOD_NOT_ALLOWED",
                message="Viewer API only accepts GET",
                request_id=request_id,
                extra_headers=(("Allow", "GET"),),
            )
        unauthorized = self._authorize(
            normalized_headers.get("authorization"), request_id
        )
        if unauthorized is not None:
            return unauthorized

        try:
            if len(query_string.encode("utf-8")) > self.config.max_query_string_bytes:
                raise ValueError("query string exceeds the configured limit")
            if path == INCIDENTS_PATH:
                payload = self._service.list_incidents(
                    self._parse_list_query(query_string)
                )
            elif path in _EXTENSION_PATHS:
                payload = self._read_extension(path, query_string)
            else:
                assert route is not None
                if query_string:
                    raise ValueError("detail routes do not accept query parameters")
                incident_id = route.group("incident_id")
                view = route.group("view")
                if view == "work":
                    payload = self._service.get_incident_work_state(incident_id)
                elif view == "recovery":
                    assert self._extensions is not None
                    payload = self._extensions.recovery(incident_id)
                elif view == "investigation" or route.group("raw_ref"):
                    self._service.require_incident(incident_id)
                    result = (
                        self._investigation_reader(incident_id)
                        if self._investigation_reader is not None else None
                    )
                    raw_ref = route.group("raw_ref")
                    if raw_ref is None:
                        payload = investigation_payload(incident_id, result)
                    else:
                        payload = investigation_evidence_detail(result, raw_ref)
                        if payload is None:
                            return _error_response(
                                HTTPStatus.NOT_FOUND,
                                code="EVIDENCE_NOT_FOUND",
                                message="Evidence was not found",
                                request_id=request_id,
                            )
                else:
                    payload = self._service.get_incident_detail(incident_id)
                    payload = self._with_analysis_update(incident_id, payload)
        except KeyError:
            return _error_response(
                HTTPStatus.NOT_FOUND,
                code="INCIDENT_NOT_FOUND",
                message="Incident was not found",
                request_id=request_id,
            )
        except (ContractViolation, ValueError) as error:
            return _error_response(
                HTTPStatus.BAD_REQUEST,
                code="INVALID_QUERY",
                message=str(error),
                request_id=request_id,
            )
        except Exception:
            return _error_response(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                code="INTERNAL_ERROR",
                message="Viewer query failed",
                request_id=request_id,
            )

        encoded = _encoded_json(payload)
        if len(encoded) > self.config.max_response_bytes:
            return _error_response(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                code="RESPONSE_TOO_LARGE",
                message="Viewer response exceeds the configured limit",
                request_id=request_id,
            )
        return HTTPResponse(
            status=HTTPStatus.OK,
            body=encoded,
            headers=(
                ("Content-Type", "application/json"),
                ("Content-Length", str(len(encoded))),
                ("Cache-Control", "no-store"),
                ("X-Content-Type-Options", "nosniff"),
                ("Referrer-Policy", "no-referrer"),
                ("X-Request-ID", request_id),
            ),
        )

    def _with_analysis_update(self, incident_id, detail):
        if self._investigation_reader is None:
            return detail
        report_id = latest_sli_report_id(detail)
        if report_id is None:
            return detail
        try:
            update = analysis_update(incident_id, report_id, self._investigation_reader(incident_id))
            if update is not None:
                enriched = {**detail, "analysis_update": update}
                if len(_encoded_json(enriched)) <= self.config.max_response_bytes:
                    return enriched
        except Exception:
            # An optional investigation read must not break the report route.
            pass
        return detail

    def _authorize(
        self, authorization: Optional[str], request_id: str
    ) -> Optional[HTTPResponse]:
        if authorization:
            scheme, separator, credential = authorization.partition(" ")
            if separator and scheme.lower() == "bearer" and hmac.compare_digest(
                credential.encode("utf-8"),
                self.config.bearer_token.encode("utf-8"),
            ):
                return None
        return _error_response(
            HTTPStatus.UNAUTHORIZED,
            code="UNAUTHORIZED",
            message="a valid bearer token is required",
            request_id=request_id,
            extra_headers=(("WWW-Authenticate", "Bearer"),),
        )

    def _read_extension(self, path: str, query_string: str) -> dict:
        assert self._extensions is not None
        if path == _MEMORY_PATH:
            values = _strict_query(
                query_string, {"cluster_id", "namespace", "service", "query"}, {"limit"}
            )
            limit = values.pop("limit", "5")
            if not re.fullmatch(r"[0-9]{1,2}", limit) or not 1 <= int(limit) <= 20:
                raise ValueError("limit must be an integer between 1 and 20")
            return self._extensions.search_memory(**values, limit=int(limit))

        required = {"environment", "cluster_id", "namespace"}
        required.update({"as_of"} if path == _GRAPH_PATH else {"start", "end"})
        values = _strict_query(query_string, required, {"service"})
        scope = DiscoveryScope(values["environment"], values["cluster_id"], values["namespace"])
        service = values.get("service")
        if path == _GRAPH_PATH:
            return self._extensions.discovery_graph(scope, _timestamp(values["as_of"]), service)
        start, end = _timestamp(values["start"]), _timestamp(values["end"])
        if start > end:
            raise ValueError("diff start must precede or equal end")
        return self._extensions.discovery_diff(scope, start, end, service)

    def _parse_list_query(self, query_string: str) -> Dict[str, Any]:
        try:
            pairs = parse_qsl(
                query_string,
                keep_blank_values=True,
                max_num_fields=32,
            )
        except ValueError as error:
            raise ValueError("query string contains too many parameters") from error
        unknown = sorted({name for name, _ in pairs} - _LIST_PARAMETERS)
        if unknown:
            raise ValueError(f"unsupported query parameter: {unknown[0]}")

        values: Dict[str, List[str]] = {}
        for name, value in pairs:
            values.setdefault(name, []).append(value)

        def repeated(name: str) -> List[str]:
            items = values.get(name, [])
            if any(not item.strip() for item in items):
                raise ValueError(f"{name} must not be blank")
            return [item.strip() for item in items]

        def single(name: str) -> Optional[str]:
            items = values.get(name, [])
            if len(items) > 1:
                raise ValueError(f"{name} must not be repeated")
            if not items:
                return None
            value = items[0].strip()
            if not value:
                raise ValueError(f"{name} must not be blank")
            return value

        limit_text = single("limit")
        try:
            limit = (
                self.config.default_page_size
                if limit_text is None
                else int(limit_text)
            )
        except ValueError as error:
            raise ValueError("limit must be an integer") from error
        return {
            "schema_version": "1.0.0",
            "statuses": repeated("status"),
            "severities": repeated("severity"),
            "namespace": single("namespace"),
            "search": single("search"),
            "limit": limit,
            "cursor": single("cursor"),
        }


def _strict_query(query: str, required: set[str], optional: set[str]) -> dict[str, str]:
    if re.search(r"%(?![0-9a-fA-F]{2})", query):
        raise ValueError("malformed query encoding")
    try:
        pairs = parse_qsl(
            query, strict_parsing=True, keep_blank_values=True, errors="strict",
            max_num_fields=len(required | optional),
        )
    except ValueError as error:
        raise ValueError("malformed query parameters") from error
    values = {}
    for name, value in pairs:
        if name not in required | optional:
            raise ValueError("unsupported query parameter")
        if name in values:
            raise ValueError(f"{name} must not be repeated")
        try:
            values[name] = bounded_text(value, 256 if name == "query" else 100)
        except ValueError as error:
            raise ValueError(f"{name} is invalid") from error
    if missing := required - values.keys():
        raise ValueError(f"{min(missing)} is required")
    return values


def _timestamp(value: str) -> datetime:
    if _RFC3339.fullmatch(value):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
        except (ValueError, OverflowError):
            pass
    raise ValueError("expected an RFC3339 timestamp")


class IncidentViewerWSGI:
    def __init__(self, api: IncidentViewerHTTPAPI) -> None:
        self._api = api

    def __call__(
        self,
        environ: Mapping[str, Any],
        start_response: Any,
    ) -> List[bytes]:
        response = self._api.handle(
            method=str(environ.get("REQUEST_METHOD", "GET")),
            path=str(environ.get("PATH_INFO", "")),
            query_string=str(environ.get("QUERY_STRING", "")),
            headers={
                "authorization": str(environ.get("HTTP_AUTHORIZATION", "")),
                "x-request-id": str(environ.get("HTTP_X_REQUEST_ID", "")),
            },
        )
        start_response(
            f"{response.status.value} {response.status.phrase}",
            list(response.headers),
        )
        return [response.body]
