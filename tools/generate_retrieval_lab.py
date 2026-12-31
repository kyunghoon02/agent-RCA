"""Build a deterministic, synthetic HTTP operations retrieval corpus."""

import argparse
import json
import random
from pathlib import Path


# All services call a downstream HTTP dependency during the named operation.
CONTEXTS = (
    "checkout 결제 승인", "catalog 상품 상세", "search 자동완성",
    "identity 세션 갱신", "inventory 재고 예약", "shipping 배송 견적",
    "billing 청구서 조회", "profile 회원 정보 조회", "rewards 포인트 적립",
    "returns 반품 접수", "media 이미지 변환 요청", "support 상담 내역 조회",
)

# Each mechanism has five separate observations, a corrective action, and four
# independently written incident reports (exact, paraphrase, mixed, unmatched).
CASES = (
    (
        "DNS 음성 캐시",
        ("NXDOMAIN이 레코드 복구 후에도 반복됐다", "권한 서버는 A 레코드를 반환했지만 재귀 서버는 이름이 없다고 응답했다", "새 resolver는 성공하고 기존 resolver만 SOA 만료까지 실패했다", "직접 IP 연결은 됐고 이름 조회가 전송 전에 끝났다", "노드의 negative TTL이 끝나자 재시작 없이 회복됐다"),
        "재귀 서버의 음성 응답을 무효화하고 negative TTL을 줄였다",
        ("NXDOMAIN from recursive resolver although authoritative A lookup succeeds", "엔드포인트 이름을 다시 등록했는데 기존 조회 서버만 한동안 주소가 없다고 한다", "신규 resolver works, old resolver keeps saying no such name until SOA timer elapses", "권한 서버와 재귀 서버 모두 NOERROR를 반환하지만 응답에 A 대신 AAAA만 있고 클라이언트는 IPv4 전용이다"),
    ),
    (
        "DNS 검색 경로 확장",
        ("SERVFAIL 전 검색 접미사가 붙은 후보가 여러 개 조회됐다", "점 없는 호스트 이름이 여러 namespace에 질의됐다", "끝에 점을 붙인 FQDN은 한 번의 왕복으로 성공했다", "패킷 캡처에 search domain별 질의가 직렬로 보였다", "ndots 변경 후 목적지와 응답은 그대로인데 DNS 시간이 줄었다"),
        "절대 도메인 이름을 사용하고 워크로드의 ndots 설정을 조정했다",
        ("SERVFAIL after several lookups with appended search domains", "주소 끝에 마침표 하나 붙였더니 내부 도메인을 차례로 조회하는 시간이 사라졌다", "bare hostname 뒤에 namespace suffixes appear in order before the public lookup", "조회 요청 자체가 로컬 스텁의 파일 디스크립터 한도에 걸리며 절대 이름도 똑같이 실패한다"),
    ),
    (
        "TLS 중간 인증서 누락",
        ("unable to get local issuer certificate가 신규 클라이언트에서 발생했다", "서버가 leaf만 보냈고 브라우저는 저장된 intermediate로 성공했다", "검증 트레이스가 발급자와 신뢰 루트를 연결하지 못했다", "새 팟과 기존 팟의 CA 루트는 같았지만 캐시 유무에 따라 달랐다", "서버 체인에 intermediate를 추가하자 새 연결도 성공했다"),
        "서버에 leaf와 필요한 intermediate를 포함한 full chain을 배포했다",
        ("unable to get local issuer certificate; server sends leaf only", "오래 떠 있던 프로세스만 연결되고 새 인스턴스는 발급자에서 신뢰 루트까지 이어가지 못한다", "same root bundle, cached issuer가 있는 브라우저만 handshake 통과", "전체 체인이 검증되지만 클라이언트 인증서의 EKU에 clientAuth가 없어 서버가 거부한다"),
    ),
    (
        "TLS 호스트 이름 불일치",
        ("ERR_TLS_CERT_ALTNAME_INVALID가 별칭으로 접속할 때만 났다", "체인은 유효했으나 요청 이름이 SAN 목록에 없었다", "원래 도메인은 성공했고 새 CNAME으로 접속하면 검증이 실패했다", "SNI는 올바르게 전달됐지만 인증서는 이전 도메인만 포함했다", "와일드카드는 한 단계 이름만 덮고 새 다단계 별칭은 제외했다"),
        "실제로 호출하는 이름을 SAN에 넣어 인증서를 재발급했다",
        ("ERR_TLS_CERT_ALTNAME_INVALID for alias; chain verification succeeds", "서명은 믿을 수 있다고 나오는데 새 주소의 글자가 인증서에 실린 이름과 다르다", "old hostname works, 새 two-level alias가 wildcard 범위를 벗어남", "인증서에 요청 이름이 있고 체인도 맞지만 클라이언트와 서버의 TLS 버전 범위가 겹치지 않는다"),
    ),
    (
        "인증 토큰 시간 오차",
        ("JWT not active yet가 특정 노드에서만 발생했다", "동일 토큰의 nbf 직전으로 검증 노드의 시간이 뒤처졌다", "서명과 aud는 일치했으나 시간 오프셋이 허용 범위를 넘었다", "호스트 시계를 동기화하자 토큰 재발급 없이 401이 멎었다", "노드 이동 시 같은 Authorization 헤더가 즉시 통과했다"),
        "노드 시간 동기화를 복구하고 시간 오프셋 경보를 추가했다",
        ("JWT not active yet on one node; nbf is ahead of its clock", "같은 로그인 증표를 다른 팟에 보내면 되고 실패하는 쪽의 현재 시각만 몇 분 느리다", "signature and aud pass, 뒤처진 host clock에서만 401", "노드 시계는 일치하고 서명도 유효하지만 토큰 aud가 다른 서비스로 설정돼 있다"),
    ),
    (
        "서명 키 배포 지연",
        ("kid not found가 키 교체 직후 발생했다", "발행자는 새 키를 썼지만 일부 검증기는 이전 JWKS만 보유했다", "이전 토큰은 통과하고 신키 서명 토큰만 401이었다", "실패 노드의 JWKS age가 갱신 주기보다 길었다", "JWKS를 새로 읽으니 같은 토큰이 즉시 통과했다"),
        "검증기 캐시를 갱신하고 전환 기간 두 공개 키를 함께 제공했다",
        ("kid not found after rotation; old tokens still verify", "새로 발급한 증표만 튕기고 실패 노드가 들고 있는 공개키 목록이 교체 전 버전이다", "refreshing the public key set 후 Authorization 값 그대로 성공", "kid가 공개키 목록에 있고 검증 노드 모두 같은 키를 사용하지만 프록시가 Authorization 헤더를 붙이지 않는다"),
    ),
    (
        "유휴 연결 수명 불일치",
        ("ECONNRESET이 쉬고 있던 연결의 첫 재사용에서 났다", "프록시가 먼저 연결을 닫았는데 클라이언트 풀은 아직 빌려줬다", "다음 새 소켓으로 재시도하면 동일 요청이 통과했다", "트레이스의 reset 직전 idle age가 프록시 제한에 몰렸다", "지속 부하에서는 잠잠하고 요청 사이에 공백을 넣으면 재현됐다"),
        "클라이언트 연결 풀의 idle timeout을 프록시보다 짧게 맞췄다",
        ("ECONNRESET on first reuse after idle; a fresh socket works", "한동안 요청이 없다가 깨운 호출만 끊기고 다시 연결하면 곧바로 된다", "reset 직전 socket age가 proxy idle threshold를 넘은 재사용 요청만 실패", "재사용 여부와 무관하게 요청 본문이 특정 크기를 넘으면 방화벽이 연결을 끊는다"),
    ),
    (
        "클라이언트 연결 풀 포화",
        ("connection pool timeout 동안 하류 응답 시간은 정상이었다", "클라이언트 span 대부분이 lease 대기였고 전송 후 응답은 빨랐다", "active 연결이 설정 상한에 달하고 pending acquire가 쌓였다", "호출 동시성을 제한하자 연결을 받기 전 지연이 줄었다", "서버에서 못 본 요청이 클라이언트 대기열에서 만료됐다"),
        "대상 용량에 맞춰 동시성을 제한하고 풀 크기와 대기 한도를 조정했다",
        ("connection pool timeout and pending acquire grows; downstream remains fast", "받는 서버에 도착도 못 한 요청이 많고 보내는 쪽은 빈 소켓이 생기기만 기다린다", "active at cap, wait-for-lease가 p99 대부분을 차지", "소켓은 바로 할당되고 서버가 요청도 받지만 서버 내부 작업자 큐에서 만료된다"),
    ),
    (
        "재시도 트래픽 증폭",
        ("upstream request timeout 뒤 attempt 수가 원본 유입보다 빠르게 늘었다", "외부 QPS는 일정했지만 프록시와 SDK가 각각 재호출했다", "한 trace에 같은 하류 작업이 여러 번 중첩됐다", "하류가 느려질수록 요청당 네트워크 호출 수가 늘었다", "중복 시도를 끄자 원본 유입을 유지한 채 하류 QPS가 감소했다"),
        "재시도를 한 계층으로 제한하고 백오프와 요청별 시도 예산을 적용했다",
        ("upstream request timeout followed by attempt spikes at both proxy and SDK", "손님 수는 같은데 한 건이 늦으면 안쪽으로 똑같은 호출이 여러 겹 더 나간다", "steady inbound QPS, downstream QPS만 per-trace attempts와 함께 상승", "업스트림 QPS가 증가했지만 요청당 시도는 한 번이며 실제 신규 세션 유입이 같은 비율로 늘었다"),
    ),
    (
        "토큰 버킷 과도 제한",
        ("429 Too Many Requests가 짧은 동시 요청 묶음에서 발생했다", "평균 QPS는 낮아도 burst 구간에서 잔여 토큰이 바닥났다", "요청을 같은 수로 고르게 보내니 제한 응답이 사라졌다", "Retry-After를 기다린 후 응답과 하류 지연이 정상으로 돌아왔다", "거절 span은 upstream 전송 없이 limiter에서 끝났다"),
        "허용 처리량에 맞춰 burst 용량과 보충 속도를 조정했다",
        ("429 Too Many Requests during bursts; limiter tokens hit zero", "분당 건수는 그대로인데 몰아서 보내면 거절되고 고르게 나눠 보내면 전부 된다", "Retry-After observed, 하류 span 없이 순간적인 quota depletion", "429가 일별 고객별 유료 플랜 한도에 도달한 뒤 하루 종일 지속되고 일정 간격으로 보내도 계속된다"),
    ),
    (
        "배포 연결 종료 경합",
        ("upstream prematurely closed connection가 팟 종료 구간과 겹쳤다", "endpoint가 제거되기 전에 프로세스가 이미 연결을 닫았다", "실패 요청은 SIGTERM을 받은 대상에 계속 라우팅됐다", "새 버전과 이전 버전의 정상 팟은 성공했고 내려가는 팟에서만 끊겼다", "라우터 전파 시간보다 긴 drain을 주자 롤아웃 오류가 줄었다"),
        "종료 시 먼저 readiness를 내리고 라우팅 전파와 요청 완료까지 기다렸다",
        ("upstream prematurely closed connection on targets receiving SIGTERM", "내려가기 시작한 인스턴스에 한동안 새 호출이 들어가면서 연결이 잘린다", "rollout 때만 stale endpoint routing, 정상 새 팟은 문제 없음", "배포와 무관하고 노드 전원이 즉시 끊겨 SIGTERM이나 정상 종료 이벤트가 없다"),
    ),
    (
        "준비 검사 조기 통과",
        ("503 Service Unavailable이 신규 팟의 첫 요청에 집중됐다", "TCP 포트는 열렸지만 연결 초기화가 끝나지 않았다", "라우터에 등록된 시각이 warm-up 완료보다 빨랐다", "오래 동작한 팟은 같은 트래픽을 처리했고 신규 팟만 실패했다", "종속성 준비가 끝난 후에는 재시작 없이 정상 응답했다"),
        "readiness가 실제 초기화 완료를 확인하도록 바꿨다",
        ("503 Service Unavailable from freshly ready pods before warm-up ends", "포트가 열리자 요청이 들어가는데 안쪽 연결 준비를 끝낼 때까지 첫 호출이 실패한다", "fresh pod registered before dependency init, 기존 replica는 계속 정상", "신규 팟은 준비 검사를 한 번도 통과하지 못했고 실행 파일 누락으로 시작 즉시 종료된다"),
    ),
    (
        "컨테이너 CPU 할당 제한",
        ("cpu.stat의 nr_throttled 증가와 지연이 함께 나타났다", "노드 CPU 여유 중에도 컨테이너가 할당 주기 초반에 시간을 소진했다", "실행 가능한 스레드가 다음 cgroup 주기까지 기다렸다", "DB와 HTTP 호출 시간은 정상인데 로컬 처리 시간이 계단식이었다", "CPU limit 조정 후 동일 유입에서 throttled time이 줄었다"),
        "동일 트래픽에서 실측 CPU 소비에 맞게 컨테이너 할당량을 조정했다",
        ("cpu.stat nr_throttled spikes while node CPU has headroom", "호스트는 한가한데 실행할 준비가 된 작업을 컨테이너가 다음 배정 시간까지 멈춰 세운다", "downstream timings flat, CFS quota period가 대기 분포에 반복", "CPU 제한 지표는 평평하고 호스트에서 가상 CPU steal 시간이 모든 컨테이너에서 동시에 뛴다"),
    ),
    (
        "런타임 힙 회수 정지",
        ("Pause Full (Allocation Failure)와 응답 지연이 같은 시각에 났다", "힙이 상한에 접근할 때 모든 요청 스레드가 동시에 멈췄다", "GC 로그의 stop-the-world 길이가 trace의 공백과 일치했다", "요청마다 임시 객체 할당량이 늘고 minor 회수로 공간이 모자랐다", "할당량 감소 후 같은 처리량에서 긴 full pause가 줄었다"),
        "요청당 임시 객체 할당을 줄이고 관측한 live set에 맞춰 힙을 조정했다",
        ("Pause Full (Allocation Failure) aligns with gaps on all request threads", "메모리가 찰 때마다 이 프로세스의 작업이 한꺼번에 멈췄다가 같이 재개된다", "trace gaps match stop-the-world duration, 네트워크 호출은 평소와 같음", "GC 중단 기록은 없고 스레드 전체가 운영자가 보낸 SIGSTOP 이후 SIGCONT까지 멈춘다"),
    ),
    (
        "이벤트 루프 동기 차단",
        ("event loop lag 경보 직전 동기 I/O 호출이 추가됐다", "한 작업의 blocking read 동안 같은 스레드의 타이머가 실행되지 않았다", "CPU와 하류 연결 수가 낮은데 unrelated request도 함께 늦었다", "프로파일에서 이벤트 루프 스레드가 동기 파일 읽기에 머물렀다", "별도 워커로 읽기를 보낸 뒤 타이머 지연이 사라졌다"),
        "동기 I/O를 비동기 경로 또는 제한된 별도 워커로 이전했다",
        ("event loop lag while the loop thread waits in blocking read", "파일 하나 읽는 동안 그 스레드가 돌보는 다른 요청과 타이머까지 실행을 못 한다", "low CPU, sync filesystem call 때문에 unrelated handlers도 정체", "이벤트 루프 타이머는 제때 돌고 별도 워커 큐에서만 작업이 쌓인다"),
    ),
    (
        "캐시 만료 시점 집중",
        ("cache miss surge가 같은 TTL을 받은 키들의 만료 직후 발생했다", "키별 요청 분포는 일정했지만 여러 캐시 항목이 동시에 사라졌다", "원본 요청량은 만료 직후 짧게 치솟고 캐시 채움 후 회복됐다", "접근 집중 없이 서로 다른 키의 miss timestamp가 뭉쳤다", "TTL에 분산을 적용하자 같은 배치 이후 피크가 낮아졌다"),
        "만료 시간에 지터를 주고 동시 갱신 수를 제한했다",
        ("cache miss surge when a batch of different keys hits the same TTL", "여러 항목이 같은 초에 사라져 원본 호출이 한꺼번에 몰렸고 다시 채운 뒤 가라앉았다", "distinct keys expire together, origin spikes briefly without a traffic shift", "캐시 항목의 TTL이 남아 있는데 운영자가 잘못된 태그로 대량 삭제를 실행했다"),
    ),
    (
        "응답 압축 전송 불일치",
        ("incorrect header check가 gzip 응답에서만 발생했다", "Content-Encoding은 gzip인데 프록시가 이미 평문으로 풀었다", "Accept-Encoding identity로 요청하니 같은 JSON이 해석됐다", "클라이언트가 받은 바이트가 gzip 매직 대신 JSON 여는 괄호로 시작했다", "원본과 프록시 사이에서는 디코딩이 성공했으나 프록시 뒤에서 다시 풀려고 했다"),
        "압축을 해제한 계층이 Content-Encoding과 길이 헤더를 함께 갱신하도록 했다",
        ("incorrect header check; Content-Encoding gzip but wire bytes start with JSON", "본문에는 벌써 읽을 수 있는 글자가 들어 있는데 받은 쪽에서 한 번 더 압축을 풀려고 한다", "identity works, intermediary decompressed body but retained gzip metadata", "gzip 헤더와 매직 바이트가 일치하지만 네트워크에서 본문 끝이 사라져 스트림이 잘렸다"),
    ),
    (
        "프록시 헤더 크기 초과",
        ("431 Request Header Fields Too Large가 세션 정보의 누적 이후 발생했다", "Cookie 길이를 줄이니 같은 경로가 응답했다", "프록시가 요청을 넘기기 전에 큰 헤더 블록을 거절했다", "request body 길이와 무관했고 여러 쿠키가 붙을수록 실패했다", "새 세션은 정상이며 기존 사용자의 요청 헤더 바이트만 상한을 넘었다"),
        "중복 쿠키를 정리하고 세션 데이터를 서버 저장소로 옮겼다",
        ("431 Request Header Fields Too Large; dropping stale cookies restores request", "오래 쓴 브라우저에서만 실패하고 쌓인 세션 쿠키를 지우면 같은 요청이 들어간다", "body size constant, rejection starts when Cookie bytes cross proxy threshold", "쿠키 크기는 정상이며 업로드 본문만 제한을 넘겨 413이 반환된다"),
    ),
    (
        "서비스 라우팅 경로 오설정",
        ("404 route_not_found가 외부 prefix를 붙일 때만 발생했다", "프록시 access log의 upstream cluster 필드가 비어 있었다", "직접 내부 경로를 호출하면 정상 응답했고 외부 경로에만 매칭 규칙이 없었다", "GET과 POST 모두 앱에 도달하지 않았고 라우터의 매치 카운터도 움직이지 않았다", "정확한 경로 접두사를 설정하니 앱 배포 없이 복구됐다"),
        "외부 경로의 매칭과 rewrite 규칙을 실제 서비스 경로에 맞췄다",
        ("404 route_not_found, no upstream cluster for the new prefix", "안쪽 주소로 바로 부르면 되는데 바깥 주소에서는 앱 로그에 요청 흔적조차 없다", "direct call succeeds, 외부 URL prefix에서 route match counter stays flat", "라우터는 올바른 업스트림으로 보내며 앱이 조회 대상 레코드가 없어서 404를 반환한다"),
    ),
    (
        "임시 포트 범위 고갈",
        ("EADDRNOTAVAIL가 연결을 여는 호출에서 발생했다", "같은 목적지로 향하는 짧은 연결의 TIME_WAIT가 로컬 범위를 채웠다", "새 소켓을 열지 못했지만 기존 연결을 재사용한 요청은 성공했다", "하류 로그에 실패 요청이 없고 소스 포트 배정 전에 connect가 끝났다", "연결 재사용을 늘리자 새 연결 수와 TIME_WAIT가 함께 줄었다"),
        "지속 연결을 사용하고 호출 측의 포트 사용률을 모니터링했다",
        ("EADDRNOTAVAIL on connect with the local port range occupied by TIME_WAIT", "계속 쓸 수 있는 기존 연결은 되는데 새로 열 때 지정할 출발지 번호가 남아 있지 않다", "existing sockets work, 실패한 connect는 source port allocation을 못 넘김", "새 연결의 로컬 포트는 정상 배정되지만 원격 서버가 SYN에 RST로 응답한다"),
    ),
)

KINDS = ("exact", "paraphrase", "mixed", "negative")


def build_corpus():
    rng = random.Random(20261231)
    docs = []
    queries = []
    for index, (cause, observations, action, reports) in enumerate(CASES):
        by_context = {}
        for context in CONTEXTS:
            matching = []
            for observation in observations:
                doc_id = f"d-{rng.getrandbits(128):032x}"
                docs.append({
                    "id": doc_id,
                    "text": f"{context} 중 하류 호출 장애. {observation}. 조치로 {action}.",
                    "cause": cause,
                })
                matching.append(doc_id)
            by_context[context] = matching

        for offset, (kind, report) in enumerate(zip(KINDS, reports, strict=True)):
            context = CONTEXTS[(index + 5 * offset) % len(CONTEXTS)]
            negative = kind == "negative"
            queries.append({
                "id": f"q-{rng.getrandbits(128):032x}",
                "text": f"{context} 호출: {report}",
                "kind": kind,
                "relevant": [] if negative else by_context[context],
                "cause": None if negative else cause,
            })
    rng.shuffle(docs)
    rng.shuffle(queries)
    return docs, queries


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    for name, rows in zip(("docs.jsonl", "queries.jsonl"), build_corpus(), strict=True):
        with (args.out / name).open("w", encoding="utf-8", newline="\n") as output:
            for row in rows:
                output.write(json.dumps(row, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
