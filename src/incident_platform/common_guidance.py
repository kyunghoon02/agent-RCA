"""Read-only operational checks selected from current incident signals."""

from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

_MAX_CHECKS = 3
# Keep the agent draft's verification-condition bounds when adding guidance.
_MAX_CONDITIONS = 10
_MAX_CONDITION_LENGTH = 1000
_PAST_CASE_REVIEW = (
    "Before using a possible past case, compare its symptom, affected component, and status code or error signature with current telemetry.",
    "유사할 수 있는 과거 사례를 참고하기 전에 증상, 영향받은 구성 요소, 상태 코드 또는 오류 패턴이 현재 관측값과 일치하는지 확인하세요.",
)
_CATALOG = (
    (
        r"\b(?:connection pools?|pool (?:exhaust\w*|saturat\w*|timeout|wait))\b|커넥션 풀|연결 풀",
        "Compare pool checkout wait and in-use connections with the pool limit during the alert. Spare capacity and normal wait weaken the saturation hypothesis.",
        "경보 구간의 풀 연결 대기 시간과 사용 중인 연결 수를 한도와 비교하세요. 여유 연결이 있고 대기 시간이 평소 수준이면 풀 포화 가능성이 낮습니다.",
    ),
    (
        r"\b(?:oom(?: ?kill(?:ed|er)?)?|out of memory|memory|heap)\b|메모리",
        "Compare memory usage with limits and check OOM and restart events. Stable usage and no matching events weaken the memory pressure hypothesis.",
        "메모리 사용량을 한도와 비교하고 OOM 및 재시작 이벤트 시각을 확인하세요. 사용량이 안정적이고 해당 이벤트가 없으면 메모리 압박 가능성이 낮습니다.",
    ),
    (
        r"\b(?:dns|nxdomain|servfail|name resolution|lookup failure)\b|이름 해석",
        "Compare resolver errors and lookup latency for affected and healthy callers. Normal lookups from affected callers weaken the DNS hypothesis.",
        "영향받은 호출자와 정상 호출자의 DNS 오류 및 조회 지연을 비교하세요. 영향받은 호출자의 조회가 정상이라면 DNS 문제일 가능성이 낮습니다.",
    ),
    (
        r"\b(?:auth|authentication|authorization|unauthorized|forbidden|(?:http |status )?(?:401|403)|(?:token|certificate) expir\w*)\b|인증|인가",
        "Compare 401/403 rates and sanitized rejection reasons by route and caller. Errors occurring after successful authorization point elsewhere.",
        "경로와 호출자별 401/403 비율 및 민감정보를 제거한 거부 사유를 비교하세요. 인가에 성공한 뒤 발생한 오류라면 다른 원인을 확인하세요.",
    ),
    (
        r"\b(?:http (?:errors?|[45]xx)|[45]xx|50[0-4]|error rates?|server errors?)\b|오류율|HTTP 오류",
        "Break down HTTP statuses by route and compare gateway and application telemetry. A stable status mix and volume weaken the HTTP regression hypothesis.",
        "경로별 HTTP 상태 코드 분포를 확인하고 게이트웨이와 애플리케이션 관측값을 비교하세요. 상태 코드 비중과 요청량이 평소와 같으면 HTTP 오류 증가 가능성이 낮습니다.",
    ),
    (
        r"\b(?:latenc(?:y|ies)|p(?:95|99)|slow requests?|timeouts?|response times?)\b|지연|응답 시간",
        "Compare request duration and downstream span times over the same window. Normal downstream times weaken the downstream slowdown hypothesis.",
        "같은 시간 구간의 요청 처리 시간과 하위 호출의 스팬 소요 시간을 비교하세요. 하위 호출 소요 시간이 평소 수준이면 하위 서비스 지연 가능성이 낮습니다.",
    ),
)
_RULES = tuple(
    (re.compile(pattern, re.IGNORECASE), english, korean)
    for pattern, english, korean in _CATALOG
)


def _matching_checks(signals: Sequence[str]) -> tuple[tuple[str, str], ...]:
    normalized = [
        re.sub(r"[_-]+", " ", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", signal[:2048]))
        for signal in signals
    ]
    return tuple(
        (english, korean)
        for pattern, english, korean in _RULES
        if any(pattern.search(signal) for signal in normalized)
    )


def suggest(text: str) -> tuple[str, ...]:
    """Return up to three fixed English checks without echoing the input."""
    return tuple(english for english, _ in _matching_checks((text,))[:_MAX_CHECKS])


def append_follow_up_checks(
    report: dict[str, Any],
    *,
    incident: Mapping[str, Any],
    evidence: Sequence[Mapping[str, Any]],
    has_past_incidents: bool,
    past_incident_relevance_review: bool = False,
) -> bool:
    """Add matching checks before the existing recovery verification conditions."""
    alert = incident["alert"]
    signals = [
        alert["name"],
        alert.get("annotations", {}).get("summary", ""),
        report.get("symptom", {}).get("sli", ""),
        *(item["summary"] for item in evidence),
    ]
    limit = 1 if has_past_incidents else _MAX_CHECKS
    remediation = report["remediation"]
    conditions = remediation["verification_conditions"]
    available = _MAX_CONDITIONS - len(conditions)
    if available <= 0:
        return False

    korean_conditions = remediation.get("verification_conditions_ko", conditions)
    if report["schema_version"] == "1.3.0" and len(korean_conditions) != len(conditions):
        return False

    selected = _matching_checks(signals)[:limit]
    if past_incident_relevance_review:
        selected = (*selected[: min(_MAX_CHECKS, available) - 1], _PAST_CASE_REVIEW)
    checks = [
        (english, korean)
        for english, korean in selected
        if english not in conditions
        and 0 < len(english) <= _MAX_CONDITION_LENGTH
        and 0 < len(korean) <= _MAX_CONDITION_LENGTH
    ][:available]
    if not checks:
        return False
    if report["schema_version"] == "1.3.0":
        remediation["verification_conditions_ko"] = [
            *(korean for _, korean in checks),
            *korean_conditions,
        ]
    conditions[:0] = [english for english, _ in checks]
    return True
