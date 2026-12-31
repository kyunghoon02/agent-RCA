"""Conservative, deterministic relevance checks for reviewed incident history."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class Relevance:
    decision: Literal["accept", "review", "reject"]
    reasons: tuple[str, ...]
    score: float


# A signal is a symptom or a recognizable failure pattern, not a generic
# severity word. Broad symptoms require independent corroboration.
_PATTERNS = {
    "latency": r"\blatenc(?:y|ies)\b|\bslow(?:ness)?\b|지연|느려|느림",
    "error-rate": r"\berror\s*rate\b|오류율|에러율",
    "timeout": r"\btime[ -]?outs?\b|\btimed out\b|타임\s*아웃|시간\s*초과",
    "tls": r"\b(?:certificates?|handshakes?|ssl|tls|x509)\b|인증서|핸드셰이크",
    "dns": r"\bnxdomain\b|\bdns\b|\bname resolution\b|이름\s*해석",
    "oom": r"\boom(?:killed)?\b|\bout of memory\b|메모리\s*(?:부족|초과|고갈)",
    "pool-exhaustion": r"\bpool\b.{0,24}\b(?:exhaust\w*|deplet\w*|saturat\w*)\b|(?:커넥션|연결)\s*풀\s*고갈",
    "connection-refused": r"\bconnection\s+refused\b|\beconnrefused\b|연결\s*거부",
    "deadlock": r"\bdeadlocks?\b|교착\s*상태|데드락",
    "mount-failure": r"\bfailed\s*mount\b|\bmount(?:ing)?\s+fail\w*\b|마운트\s*실패",
    "image-pull": r"\b(?:image\s*pull\s*back\s*off|err\s*image\s*pull)\b|이미지\s*풀\s*실패",
    "crash-loop": r"\bcrash\s*loop(?:\s*back\s*off)?\b|반복\s*재시작",
    "disk-full": r"\b(?:enospc|no space left on device|disk full)\b|디스크\s*공간\s*부족",
}
_SIGNALS = {name: re.compile(pattern) for name, pattern in _PATTERNS.items()}
_BROAD = {"latency", "error-rate", "timeout"}
_CODE = r"([45]\d\d|[45]xx)"
_HTTP = re.compile(
    r"(?<![\w./-])(?:http\s*(?:status\s*)?|status(?:\s+code)?\s*|"
    r"(?:응답|상태)\s*(?:코드\s*)?)[:=]?\s*" + _CODE + r"\b"
)
_HTTP_RESPONSE = re.compile(
    r"(?<![\w./-])([45]xx)\b(?=\s+(?:responses?\b|errors?\b|응답|오류))"
)
_IDENTIFIER = re.compile(
    r"(?<![\w/.-])(?:/[a-z0-9_{}-]+(?:/[a-z0-9_{}-]+)*"
    r"|[a-z][a-z0-9]*(?:[._-][a-z0-9]+)+)(?![\w/.-])"
)
_EXPLICIT_SERVICE = re.compile(r"(?im)^\s*(?:[-*]\s*)?(?:service|서비스)\s*[:=]\s*([\w.-]+)")
_SYMPTOMS = re.compile(r"(?im)^##\s+symptoms\s*$")
_HEADING = re.compile(r"(?m)^#{1,6}\s")
_NEGATED_PREFIX = re.compile(r"\b(?:no|without|never|not)\s+(?:any\s+)?$")
_NEGATED_SUFFIX = re.compile(r"^(?:은|는|이|가|도)?\s*(?:없(?:음|다|었)|미발생)")


def _normalize(value: str) -> str:
    value = unicodedata.normalize("NFKC", value)
    value = re.sub(r"(?<=[a-z0-9])(?=[A-Z][a-z])", " ", value)
    return value.casefold()


def _observations(document: str) -> str:
    # Stored memory separates observed symptoms from causes and actions. A
    # rejected mitigation or historical cause cannot supply symptom overlap.
    section = _SYMPTOMS.search(document)
    if section is None:
        return document
    title = document.splitlines()[0]
    return title + "\n" + _HEADING.split(document[section.end():], maxsplit=1)[0]


def _status_conflict(left: set[str], right: set[str]) -> bool:
    return bool(left and right) and not any(
        a == b or (a[0] == b[0] and "xx" in (a[1:], b[1:]))
        for a in left
        for b in right
    )


def _positive_matches(pattern: re.Pattern[str], value: str) -> list[re.Match[str]]:
    return [
        match for match in pattern.finditer(value)
        if not _NEGATED_PREFIX.search(value[max(0, match.start() - 20):match.start()])
        and not _NEGATED_SUFFIX.match(value[match.end():])
    ]


def _http_codes(value: str) -> set[str]:
    code = re.fullmatch(r"\s*" + _CODE + r"\s*", value)
    if code:
        return {code[1]}
    return {
        match[1] for pattern in (_HTTP, _HTTP_RESPONSE)
        for match in _positive_matches(pattern, value)
    }


def assess(
    query: str, document: str, *, service: str = "", verified: bool = False
) -> Relevance:
    """Return an eligibility decision, machine-readable reasons, and a rank score."""

    query_services = {item.casefold() for item in _EXPLICIT_SERVICE.findall(query)}
    document_services = {item.casefold() for item in _EXPLICIT_SERVICE.findall(document)}
    service = service.casefold().strip()
    if service:
        document_services.add(service)
    if query_services and document_services and not query_services & document_services:
        return Relevance("reject", ("conflicting_service",), 0.0)

    # Keep the scope/service name out of symptom and identifier extraction.
    query, observed = _normalize(query), _normalize(_observations(document))
    same_service = False
    for name in sorted(query_services | document_services):
        token = re.compile(r"(?<![\w.-])" + re.escape(_normalize(name)) + r"(?![\w.-])")
        if name in document_services and token.search(query):
            same_service = True
        query, observed = token.sub(" ", query), token.sub(" ", observed)

    query_signals = {name for name, pattern in _SIGNALS.items() if _positive_matches(pattern, query)}
    document_signals = {
        name for name, pattern in _SIGNALS.items() if _positive_matches(pattern, observed)
    }
    shared_signals = query_signals & document_signals
    query_patterns, document_patterns = query_signals - _BROAD, document_signals - _BROAD
    query_codes, document_codes = _http_codes(query), _http_codes(observed)
    if _status_conflict(query_codes, document_codes):
        return Relevance("reject", ("conflicting_http_status",), 0.0)
    if query_patterns and document_patterns and not query_patterns & document_patterns:
        return Relevance("reject", ("conflicting_failure_pattern",), 0.0)

    query_ids, document_ids = set(_IDENTIFIER.findall(query)), set(_IDENTIFIER.findall(observed))
    query_paths = {item for item in query_ids if item.startswith("/")}
    document_paths = {item for item in document_ids if item.startswith("/")}
    if query_paths and document_paths and not query_paths & document_paths:
        return Relevance("reject", ("conflicting_endpoint",), 0.0)
    identifiers = query_ids & document_ids
    identifiers -= {"error-rate", "time-out"}
    shared_codes = bool(query_codes and document_codes)
    if shared_signals - _BROAD or shared_codes:
        reasons = tuple(
            reason for matched, reason in (
                (shared_signals - _BROAD, "shared_failure_pattern"),
                (shared_codes, "compatible_http_status"),
            )
            if matched
        )
        return Relevance("accept", reasons, 0.85 + 0.05 * verified)
    if shared_signals and (identifiers or same_service) and not (query_patterns or query_codes):
        reason = "shared_identifier" if identifiers else "explicit_service_match"
        return Relevance("accept", ("shared_symptom", reason), 0.65 + 0.05 * verified)
    if shared_signals or identifiers:
        return Relevance("review", ("confirm_symptom_and_specific_signal",), 0.35)
    return Relevance("reject", ("no_shared_symptom",), 0.0)
