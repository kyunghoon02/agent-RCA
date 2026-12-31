#!/usr/bin/env python3
"""Generate a local, synthetic incident retrieval benchmark with private judgments."""

from __future__ import annotations

import argparse
import json
import random
from pathlib import Path
from typing import NamedTuple


class Case(NamedTuple):
    service: str
    histories: tuple[str, str]
    hard_negative: str
    observations: tuple[str, str, str, str]


CASES = (
    Case("catalog", (
        "GET /api/items returned 503 only on freshly started catalog replicas. Readiness passed before the product index opened. Waiting for index initialization restored successful reads.",
        "New catalog pods accepted item reads and returned HTTP 503 until their local index became available. Existing replicas stayed healthy. The startup probe was changed to check the index.",
    ), "Catalog replicas of every age returned 503 for /api/items after a bad route refresh. Reverting the route table restored access.", (
        "Fresh catalog pods pass readiness and immediately answer GET /api/items with 503; older pods still serve the same request.",
        "Item reads fail only during the first moments of a catalog replica's life. The load balancer already lists it as healthy.",
        "After scaling out, sending the same lookup to a long-running instance works, but sending it to a just-created instance fails.",
        "Catalog startup looks green while new instances give shoppers Service Unavailable on the item endpoint.",
    )),
    Case("catalog", (
        "Catalog lookups slowed within the service while gateway transit stayed flat. Requests piled up on a saturated database connection pool. Reducing concurrent export readers cleared the queue.",
        "The item handler's local timer rose sharply after bulk exports began, with flat ingress timing and a full database pool. Throttling exports freed catalog connections.",
    ), "Catalog lookup timing rose inside the app during a slow template render. PostgreSQL pool utilization stayed low.", (
        "Item lookup traces spend most of their time inside catalog, with flat ingress transit and a jump in database checkout wait.",
        "Bulk downloads coincide with rising catalog read latency and every database slot showing busy.",
        "Gateway timing is steady, but local lookup spans queue before a database connection becomes available.",
        "The item API is slow on existing pods and the catalog pool dashboard shows no idle connections.",
    )),
    Case("catalog", (
        "Catalog advertised old prices after a successful import. Regional reads hit a lagging PostgreSQL standby. Temporarily using the primary brought item prices up to date.",
        "Item writes committed and primary reads showed the new price, but regional storefronts displayed the previous amount. A delayed replay on the read replica explained the split.",
    ), "One regional storefront quoted old prices because browsers reused cached HTML. API responses already agreed with the primary.", (
        "The import succeeds and primary queries return new prices, but regional item reads show the previous amounts.",
        "A price edit appears in the write region while the same item is still cheaper through the regional read endpoint.",
        "Two database-backed catalog endpoints disagree after the price upload, and the writer has the expected amount.",
        "Catalog reports the price batch complete. Only storefronts using the regional reader keep returning old amounts.",
    )),
    Case("catalog", (
        "Catalog image URLs disappeared only for items with a blank alt field. The serializer treated absent alt text as an absent image. Correcting the field mapping restored thumbnails.",
        "Item responses omitted thumbnails for products whose images had no alt text. Source rows still contained valid image keys. A serialization fix restored the URLs.",
    ), "Catalog omitted every thumbnail when the media base URL was deleted from the release configuration.", (
        "Catalog responses omit image URLs for products with an empty alt field, though the database still has image keys.",
        "Adding alt text causes an existing product thumbnail URL to reappear without uploading a new image.",
        "Item cards with unlabeled images are blank. Products with a text description for their pictures still render them.",
        "Which past incidents resemble a missing image property limited to sources that contain an image key and an empty alt field?",
    )),
    Case("catalog", (
        "Catalog search returned CATALOG_CURSOR_SHAPE on page two when sorting by popularity. The cursor encoder dropped the score tie breaker. Including it restored pagination.",
        "Popularity ordering worked for page one. Follow-up requests failed with CATALOG_CURSOR_SHAPE because ranking scores were missing in continuation tokens.",
    ), "Catalog rejected expired cursors on all sort modes with CATALOG_CURSOR_EXPIRED after signing key rotation.", (
        "CATALOG_CURSOR_SHAPE appears when requesting the second page in popularity order.",
        "The first batch of ranked products loads; continuing that listing fails, while alphabetical pagination works.",
        "Only popularity sort breaks after the initial page of results. Other result orderings can fetch more items.",
        "A search succeeds until the shopper clicks next on the popularity-sorted list.",
    )),
    Case("policy", (
        "Policy evaluation returned 503 on requests routed to one zone. Agents in that zone could not read the policy bundle after an object ACL update. Restoring read permission recovered evaluation.",
        "One availability zone served Service Unavailable for authorization checks. Policy pod logs showed bundle-download permission denied following an ACL change.",
    ), "A zone returned policy 503 during node maintenance because it had no healthy backends. Bundle downloads were healthy.", (
        "Policy checks in one zone show 503 and the pods there log permission denied fetching their current bundle.",
        "Authorization is unavailable from one zone; adjacent zones answer normally and only the failing zone reports forbidden bundle reads.",
        "Calls routed to a particular availability zone stop receiving policy decisions, and its workers cannot read a remote bundle.",
        "Some policy replicas remain healthy while one zone rejects the bundle fetch and returns Service Unavailable.",
    )),
    Case("policy", (
        "Policy checks got slower only for accounts with thousands of grants. CPU profiles identified repeated group expansion in the evaluator. Memoizing expansion shortened the local evaluation span.",
        "Authorization tail latency rose with grant count while network spans stayed flat. The evaluator re-expanded nested groups for every rule; caching per request bounded the work.",
    ), "Policy latency rose equally across accounts when the regional identity service delayed token introspection.", (
        "Authorization checks for heavily permissioned accounts take much longer, with the extra time inside the evaluator span.",
        "Users in many nested groups wait on policy responses; accounts with small grant lists see normal latency.",
        "Policy check duration correlates with grant count and downstream network timings stay steady.",
        "The slowest entitlement decisions cluster around identities with thousands of group grants.",
    )),
    Case("policy", (
        "A retired role stayed effective after users signed in again. The role map remained stale in one policy worker pool because invalidation subscribers had disconnected. Reconnecting them applied the new map.",
        "Fresh tokens still obtained permissions from deleted roles on a subset of policy replicas. Those workers had missed the invalidation and served an old in-memory mapping.",
    ), "Deleted roles appeared valid only on existing access tokens. Newly issued tokens reflected the updated policy.", (
        "A freshly issued token can still use a deleted role when evaluated by one group of policy replicas.",
        "Role removal works through one policy node but another allows the same operation with the same newly minted credentials.",
        "Users sign in again after role removal and sometimes keep access depending on the policy worker selected.",
        "Some policy pods return allow for a retired role even when the user authenticates after the change.",
    )),
    Case("policy", (
        "Policy returned 403 only when requests included mixed-case organization slugs. The matcher compared an unnormalized slug against the lowercase grant index. Normalization restored decisions.",
        "Lowercase tenant slugs authorized correctly while equivalent mixed-case strings were denied. The policy rule matcher was missing canonicalization.",
    ), "Policy denied tenants whose grants had expired, irrespective of slug casing.", (
        "The same account is allowed for a lowercase organization slug and denied after capitalizing one letter.",
        "Policy checks for a mixed-case tenant name yield forbidden, but the lowercase spelling still passes.",
        "Authorization changes when the caller alters only the casing of the organization segment.",
        "Tenant requests with capital letters in the organization slug get 403 while the all-lowercase form succeeds.",
    )),
    Case("policy", (
        "POLICY_SCHEMA_AHEAD occurred when new bundles reached older replicas during a rollout. The previous binary could not parse a new condition type. Pausing bundle promotion recovered evaluation.",
        "Before the binary rollout finished, activating a policy package produced POLICY_SCHEMA_AHEAD on old workers. Upgraded replicas loaded the same package successfully.",
    ), "All policy workers reported POLICY_SIGNATURE_BAD when a package was signed with the wrong development key.", (
        "POLICY_SCHEMA_AHEAD shows up on the older policy replicas after switching packages.",
        "New policy nodes load the bundle, but the nodes that haven't been upgraded reject the same payload.",
        "During the rollout, the old half of the fleet cannot activate the latest rules while the new half can.",
        "Bundle activation errors are limited to policy workers still running the prior release.",
    )),
    Case("gateway", (
        "Gateway surfaced HTTP 503 for /api/items with an upstream 503 in the same traces. Local proxy timing was normal. The proxy retried no requests and forwarded a catalog failure.",
        "Item traffic failed at the edge because the upstream catalog returned Service Unavailable. Matching response codes on both sides and stable proxy spans confirmed the gateway propagated the upstream error.",
    ), "Gateway returned item 503 before initiating an upstream span. Its local connection limit was reached.", (
        "Gateway reports 503 for item reads and correlated catalog spans also end in 503, with unchanged proxy processing time.",
        "Customers see Service Unavailable at the edge. The paired item service responses have the same status and the gateway itself is responsive.",
        "Item requests fail through the proxy, and a direct call to the backend returns the same unavailable response.",
        "Edge errors track upstream item failures one-for-one in traces; gateway elapsed time outside the upstream call stays flat.",
    )),
    Case("gateway", (
        "Gateway produced late responses and occasional 504s despite fast upstream items reads. A blocked access-log sink stalled the local event loop. Restoring asynchronous log delivery cleared the delay.",
        "Traces showed a long gateway-only gap after catalog responses arrived promptly. Access-log writes blocked workers until the collector drained.",
    ), "Gateway timed out item requests while the catalog span itself consumed almost the whole deadline.", (
        "Catalog responds quickly, but the client waits much longer; most trace time is on gateway after the upstream response.",
        "Some gateway requests return 504 even though the item handler has already completed within its normal time.",
        "The proxy dominates the request timeline after the backend reply, and gateway event-loop lag is elevated.",
        "Upstream timings stay low while clients experience rising delays and the gateway worker backlog grows.",
    )),
    Case("gateway", (
        "Browser preflight returned 204 without the requested allow header after a proxy configuration change. The edge stripped the header on OPTIONS. Restoring the preflight rule fixed web clients.",
        "Direct item calls succeeded but the browser never issued GET after OPTIONS. An access-control allow header had gone missing in the gateway's preflight response.",
    ), "Browser item requests failed following a 401 on GET after a successful preflight exchange.", (
        "Direct API calls work, but the browser stops after a 204 OPTIONS response missing the allow header.",
        "The item endpoint is fine from curl. Web clients abort before GET and show missing cross-origin permission on preflight.",
        "Preflight gets a success status through the gateway without the access-control header required by the browser.",
        "After an edge config update, browser requests stop at OPTIONS even though command-line item requests still succeed.",
    )),
    Case("gateway", (
        "Gateway returned duplicate redirect locations on the old items URL. Both the legacy rewrite and the new canonicalization rule applied. Removing the legacy redirect eliminated the loop.",
        "Clients bounced between two item URLs after new routing rules landed. Two gateway rewrites disagreed about the canonical path.",
    ), "A mobile client cached one stale 301, while fresh clients received the expected canonical item URL.", (
        "Following item redirects through gateway alternates between two URLs without ever returning a page.",
        "Fresh clients hit a redirect loop on the legacy item address after the route update.",
        "A request for the old item path moves to the new one and immediately gets sent back.",
        "Gateway keeps returning redirects for the same two item paths, even with a clean browser session.",
    )),
    Case("gateway", (
        "Gateway emitted EDGE_HEADER_BUDGET for users carrying many cookies. Header limits applied before routing. Removing an obsolete cookie reduced request size and resolved the failures.",
        "Client requests with oversized cookie sets failed at the edge with EDGE_HEADER_BUDGET and never reached an upstream. Newly signed-in clients worked.",
    ), "A stale cookie caused upstream authentication to reject a request after it had already passed gateway routing.", (
        "EDGE_HEADER_BUDGET appears on item requests with a large Cookie header.",
        "Requests from established sessions fail at the proxy before an upstream span; removing old cookies makes them pass.",
        "Edge traces show an immediate rejection for clients with the longest cookie headers.",
        "A clean browser can reach the item endpoint while a browser with many stored cookies fails before routing.",
    )),
    Case("storage", (
        "Storage returned 503 during /api/items reads under compaction pressure. Disk queue depth climbed while item read timeouts rose. Reducing compaction concurrency recovered reads.",
        "Object reads for /api/items hit Service Unavailable after storage disk queues grew during background compaction. Limiting maintenance I/O restored normal lookup latency.",
    ), "Storage returned 503 on /api/items while disks were idle. A stale partition lease made the reader reject operations.", (
        "/api/items receives intermittent 503 from storage while compaction runs and disk queue depth rises.",
        "Item read failures align with a long storage disk queue during background segment merges.",
        "Object lookups time out and item requests start failing when disk wait jumps on nodes doing compaction.",
        "The window of storage errors on item traffic overlaps elevated device wait and active background compaction.",
    )),
    Case("storage", (
        "Storage latency rose inside single-key reads for /api/items even with healthy device timing. A hot partition mutex serialized lookups. Splitting the partition reduced local wait.",
        "Item object lookups accumulated time in the storage service but disks and network remained fast. Contention traces pointed at one shard lock; splitting that shard restored throughput.",
    ), "Storage read latency rose with disk service time across every partition after a device became degraded.", (
        "Storage reads for one item shard slow down and spend most of the span waiting inside the process; device timings remain normal.",
        "Repeated reads of a busy key range show high storage latency while other partitions and the disks look healthy.",
        "Local read wait rises on a single storage shard without a corresponding disk or network slowdown.",
        "One popular group of keys is slow to load through /api/items and storage profiles show a long local lock wait.",
    )),
    Case("storage", (
        "Storage returned yesterday's object for /api/items after a restore. The reader still followed an earlier generation pointer. Refreshing the generation index selected the restored objects.",
        "Restored item objects were present, yet lookups returned pre-restore values. The storage worker had retained the previous generation manifest.",
    ), "Storage served old values because the restore source itself contained an older snapshot. Generation pointers were current.", (
        "The restored object is visible under its new generation, but /api/items reads an older version.",
        "A restore completes and storage contains the expected data, yet ordinary item lookups still return the pre-restore values.",
        "Direct reads using a restored object generation work while standard storage lookups show the previous contents.",
        "After restore, storage reports success but item traffic continues to receive yesterday's object.",
    )),
    Case("storage", (
        "Item uploads stopped at exactly the multipart boundary. The storage worker rejected the final short part because it applied the minimum size rule to all parts. Correcting final-part validation recovered writes.",
        "Only uploads whose last segment was shorter than the standard part size failed. The storage service incorrectly enforced its full-part rule on the tail segment.",
    ), "Multipart uploads failed at varying offsets during a storage network outage.", (
        "Storage rejects multipart writes only when the final part is smaller than the standard chunk size.",
        "An exact multiple of the part size uploads successfully, but adding a few bytes causes the write to fail.",
        "Upload failures isolate to short tail segments while earlier full-size parts succeed.",
        "Storage accepts every full-size chunk, then errors on the final undersized piece of an item upload.",
    )),
    Case("storage", (
        "Storage produced ITEM_CHECKSUM_DRIFT on objects written during a mixed-version rollout. New writers checksummed decoded bytes and old readers checked the stored compressed bytes. Aligning the format restored reads.",
        "ITEM_CHECKSUM_DRIFT appeared only when an old worker read an object from a new writer. The checksum representation differed across versions.",
    ), "Storage detected unreadable blocks from a failing disk and reported DEVICE_READ_FAILED regardless of which app release wrote the object.", (
        "ITEM_CHECKSUM_DRIFT is reported by old readers only for objects written by new nodes.",
        "Objects created during the roll forward open on upgraded storage workers but fail integrity checks on older ones.",
        "Checksum errors appear when reads and writes cross storage releases in one direction.",
        "The same newly uploaded object passes verification on the new worker and fails it on the previous release.",
    )),
)

# Each observation is deliberately outside the in-scope history. Reusing an
# observation across scopes tests abstention without changing its wording.
NOVEL_OBSERVATIONS = (
    "After the leap-second event, successive response timestamps move backwards by one second.",
    "Responses sent over IPv6 carry an empty body while the same URL and credentials work over IPv4.",
    "Only requests with a decomposed Unicode accent in a header are rejected.",
    "Exactly every 256th successful response carries the previous request's correlation value.",
    "Conditional requests return 304 on the first visit from clients that supplied no validator.",
    "After an HTTP/3 connection migrates to a second network, replies arrive on the original path.",
    "Responses under 512 bytes claim to be Brotli-compressed but contain plain text.",
    "The server returns 429 only to clients whose TLS handshake selects a particular cipher suite.",
    "When a client sends a byte range with a suffix length, the reply always starts at offset zero.",
    "Some successful requests return trailing headers before the response body finishes.",
    "Client certificates issued on the last day of the month yield 421 from this endpoint.",
    "A response body appears twice whenever the transport window is initially set to zero.",
    "The endpoint sends a response to HEAD with a body only when an Accept-Language header is absent.",
    "When the caller uses a trailing dot in the hostname, the endpoint sends two Server-Timing headers with different units.",
    "Requests dropped on the client still appear as successful responses with negative sizes in the access log.",
    "The decimal separator in a timing header changes when the caller requests a different locale.",
    "Sending a zero-length upgrade frame causes a successful status to appear twice in the client trace.",
    "A request that supplies two equal Accept priorities receives a content type absent from both alternatives.",
    "The client receives a 206 response whose reported range ends past the advertised complete length.",
    "Every response issued during the minute after midnight UTC omits its Date header.",
)

NOVEL_OBSERVATIONS += (
    "The response status differs between the wire capture and the access log only when the client uses a lowercase method.",
    "Each retry includes the success timestamp from an unrelated connection opened by the same client.",
    "A request split exactly between the colon and value of a header times out without reaching the handler.",
    "Responses gain an extra newline only when an item key ends in a lowercase letter z.",
    "The server answers before receiving the final request byte on streams with declared trailers.",
    "Requests signed with SHA-512 succeed when replayed immediately and fail on the first attempt.",
    "The response includes a content length one byte too small only for bodies ending in a tab.",
    "An empty Proxy-Authorization field changes the reported HTTP version in the response.",
    "The final character of an item name disappears when both query parameters have empty values.",
    "Requests using the same host with two different numeric port spellings receive different media types.",
    "Every response during a zero-traffic canary window is counted in the production region's dashboard.",
    "Error responses contain an unrelated timezone abbreviation only on the second connection in a session.",
    "Successful item reads emit two byte-identical audit records when the query string ends with an ampersand.",
    "A policy result flips when the client adds a duplicate whitespace-only metadata field.",
    "One client observes an informational response after receiving the final response status.",
    "A storage read that specifies a zero-byte range returns the whole object and logs zero bytes.",
    "The same item response includes an ETag only when requested immediately after a HEAD call.",
    "Opening two streams with consecutive odd IDs suppresses the response headers on the first stream.",
    "For requests with a user agent ending in a digit, the reported processing duration is exactly tenfold higher.",
    "The client receives a retry delay formatted as a negative number whenever the request contains an empty list.",
    "A range response sends the correct bytes but describes them with an inverted start and end offset.",
    "Policy decision timestamps advance by an hour after a diagnostics request from a different timezone.",
    "Duplicate query keys appear in reversed order in an item response only when the client disables compression.",
    "The storage service reports an existing zero-byte object as a directory when the key ends in a period.",
    "One endpoint returns the character count of a multilingual body in its Content-Length header.",
    "Gateway assigns an empty request ID to requests with exactly six forwarding addresses.",
    "A catalog search request succeeds but the observed response changes field order with each cookie addition.",
    "After following a relative link containing a semicolon, the client sees a success response with the body encoded twice.",
    "Policy response duration is missing from the log only when the caller sends two empty Accept headers.",
    "An item request returns an obsolete custom header when the client changes from CRLF to LF.",
    "Successful storage reads close the connection without a terminal frame when the requested key starts with a digit.",
    "An item search returns zero matches only when the client sends an empty fragment marker in the raw URL.",
    "The first response after a client connection pause uses the previous connection's compression setting.",
    "Status counters increase under a different response class when the status text contains a tab.",
    "An old object version remains downloadable only when the request uses a lowercase range unit.",
    "Gateway sends an unsolicited interim response while a request with no body is waiting for routing.",
    "Policy returns a numeric decision code when the request specifies a media type with an empty charset.",
    "Catalog responses display the same item twice only when the request uses an escaped tilde in a category filter.",
    "Storage replies to a suffix-range read using a response boundary absent from the body.",
    "On alternating requests, the item's version header is in the body instead of in the response header block.",
    "Requests containing an empty host list produce replies labelled with a host absent from the configuration.",
    "Trace exports report latency with a fractional number of microseconds only for requests that negotiate h2c.",
    "A request with a quoted comma in a metadata value arrives as two separate requests in the access log.",
    "Storage lists an item under two bucket names when its key contains consecutive slash characters.",
    "Requests with a negative freshness limit receive a response dated earlier than the request by exactly a day.",
    "Gateway emits response headers in UTF-16 after clients supply a zero-width joiner in a diagnostic label.",
    "A catalog response uses an uppercase currency symbol only when the request repeats the same locale.",
    "Policy logs an empty principal even though the returned decision payload echoes a nonempty principal.",
    "The endpoint returns different byte ranges for identical concurrent requests to an immutable object.",
    "Clients see a success status followed by a connection reset only for bodies composed entirely of spaces.",
    "The service responds with a JSON number where the same field usually contains an array when users request plain text.",
    "A response cache status toggles with the case of the Accept-Encoding field name on consecutive requests.",
    "The gateway sends the same HTTP/2 stream ID for requests opened on two negotiated sessions in sequence.",
    "Storage returns a different last-modified value for each part of the same ranged object response.",
    "Catalog reports a fractional page size when a query value is written in scientific notation.",
    "A policy reply omits the effect field when the resource string begins and ends with quotation marks.",
    "The item endpoint returns fields in UTF-8 except for the currency code, which changes byte order on one client.",
    "A response received after GOAWAY contains a status line with two status codes.",
    "An item read returns metadata from a sibling object when the request includes an empty If-Match header.",
    "The count of response trailers changes when the client replaces spaces in a label with nonbreaking spaces.",
)

SERVICES = ("catalog", "policy", "gateway", "storage")
SCOPES = tuple(("shop", service) for service in SERVICES) + (
    ("inventory", "catalog"), ("identity", "policy"),
    ("billing", "gateway"), ("media", "storage"),
    ("logistics", "dispatch"), ("analytics", "ingest"),
)
CROSS_PROJECT = {service: project for project, service in SCOPES[4:8]}
FILLER_EVENTS = (
    ("Batch workers exhausted their temporary scratch quota", "removing obsolete staging files let jobs finish"),
    ("A rollout paused because the node selector matched no schedulable hosts", "correcting the placement constraint let deploys progress"),
    ("The debug metrics endpoint used an outdated port after restart", "aligning the exporter configuration restored scrapes"),
    ("An hourly reconciliation job spent its window replaying acknowledged messages", "updating the consumer checkpoint shortened later runs"),
    ("The job dashboard double-counted retries as completed work", "switching to terminal task events corrected the counters"),
    ("Audit export stalled while the archive bucket rejected new writes", "renewing the archive writer grant released the backlog"),
    ("An internal health report went stale after its scheduler lost leadership", "cycling the stranded leader restored report updates"),
    ("Scheduled reports queued behind disabled workers", "resuming the worker group cleared the report backlog"),
    ("Disk usage grew because rotated diagnostic files stayed open", "reopening the diagnostic writer released old space"),
    ("A deployment failed to pull its diagnostic sidecar image", "republishing the missing image tag unblocked affected pods"),
    ("Worker restarts accumulated after a memory limit reduction", "restoring the prior worker limit stabilized the batch"),
    ("Expired test credentials kept a background reconciliation job from completing", "replacing the credential restored that job"),
    ("Trace coverage fell when a collector's allowed batch size changed", "matching collector and sender batch limits restored coverage"),
    ("A nightly export selected the wrong reporting period", "fixing the timezone on its scheduler corrected later exports"),
    ("Container CPU rose after diagnostics enabled verbose payload logging", "returning to the normal log level lowered utilization"),
    ("An old cron definition ran maintenance twice each hour", "removing the duplicate job stopped the extra runs"),
    ("A dashboard linked alerts to the wrong environment", "updating its environment mapping restored the intended links"),
    ("The backup job completed without uploading its manifest", "restoring that step made backups discoverable"),
    ("Queue depth grew after a batch consumer reduced its fetch size", "increasing fetch size drained the work"),
    ("Log shipping stopped after a collector certificate expired", "renewing the collector certificate resumed delivery"),
    ("An index rebuild processed soft-deleted entries", "restoring the exclusion filter shortened the rebuild"),
    ("Daily audit extraction produced duplicate rows at its watermark", "using an exclusive lower bound removed the duplicates"),
    ("A retention report included objects under legal hold", "joining against current hold records corrected the report"),
    ("A shutdown hook waited indefinitely for cancelled jobs", "bounding its drain deadline let workers terminate"),
    ("A metrics rollup assigned records to the wrong hour around a clock change", "grouping by UTC boundaries corrected the rollup"),
    ("A replay job kept reacquiring completed partitions", "persisting its completion marker stopped the loop"),
    ("Thumbnail backfill workers ran out of file descriptors", "closing input streams recovered throughput"),
    ("The fleet inventory listed drained hosts as active", "refreshing cached node membership corrected the inventory"),
)
WINDOWS = (
    "after a morning deployment", "during weekend maintenance", "near the end of a routine canary",
    "during scheduled capacity checks", "after a regional restart", "during an evening shift",
    "while reviewing a weekly release", "after moving a worker group", "during a reporting cycle",
    "near the end of a quiet overnight window", "during the monthly maintenance window",
    "after an infrastructure configuration update", "during a routine rollback",
    "while validating a new base image", "during a cluster migration", "after a daytime restart",
    "throughout a scheduled handover", "while releasing a small configuration change",
)
REGIONS = ("central", "northern", "western", "eastern", "southern", "coastal", "regional", "metro")
FILLER_STYLES = (
    "{symptom} in the {region} {service} fleet {window}; {fix}.",
    "The {region} {service} team noticed this {window}: {symptom_lower}. They found that {fix}.",
    "Operators confirmed one issue in {region} {service} {window}. {symptom}, and {fix}.",
    "In the {region} {service} fleet, {fix} after an incident {window}. {symptom}.",
    "{symptom}. The {region} {service} on-call saw it {window} and confirmed that {fix}.",
)


def make_history(rng: random.Random) -> tuple[list[dict], list[list[str]]]:
    history: list[dict] = []
    relevant: list[list[str]] = [[] for _ in CASES]

    def append(project: str, service: str, body: str, verified: bool = True) -> str:
        doc_id = f"h{len(history) + 1:05d}"
        history.append(dict(id=doc_id, text=body, project=project, service=service, verified=verified))
        return doc_id

    anchors = [
        (index, "shop", body, True, True)
        for index, case in enumerate(CASES)
        for body in case.histories
    ]
    later_anchors = []
    for index, case in enumerate(CASES):
        anchors.append((index, "shop", case.hard_negative, True, False))
        hard_negatives = (
            (index, CROSS_PROJECT[case.service],
             f"Isolated staging cluster incident. {case.histories[0]}",
             True, False),
            (index, "shop", f"Initial report awaiting review: {case.histories[1]}", False, False),
        )
        (anchors if index % 2 == 0 else later_anchors).extend(hard_negatives)
    rng.shuffle(anchors)
    for index, project, body, verified, is_relevant in anchors:
        doc_id = append(project, CASES[index].service, body, verified)
        if is_relevant:
            relevant[index].append(doc_id)

    # Sample without replacement within each scope so different fleet names or
    # punctuation cannot turn one underlying filler combination into duplicates.
    population = [(event, window, region) for event in FILLER_EVENTS for window in WINDOWS for region in REGIONS]
    scope_counts = [850] * 4 + [250] * 4 + [250, 250]
    fillers = [
        (scope, event, window, region)
        for scope, count in zip(SCOPES, scope_counts)
        for event, window, region in rng.sample(population, count)
    ]
    early_fillers = []
    for scope in SCOPES:
        start = next(index for index, filler in enumerate(fillers) if filler[0] == scope)
        early_fillers.extend(fillers[start:start + 2])
        del fillers[start:start + 2]

    def append_filler(filler: tuple) -> None:
        (project, service), (symptom, fix), window, region = filler
        body = rng.choice(FILLER_STYLES).format(
            symptom=symptom, symptom_lower=symptom[0].lower() + symptom[1:],
            fix=fix, window=window, region=region, service=service,
        )
        if project != "shop":
            body = f"{project.title()} operations. {body}"
        append(project, service, body, verified=rng.random() >= 0.12)

    rng.shuffle(early_fillers)
    for filler in early_fillers:
        append_filler(filler)
    rng.shuffle(later_anchors)
    for index, project, body, verified, _ in later_anchors:
        append(project, CASES[index].service, body, verified)
    rng.shuffle(fillers)
    for filler in fillers:
        append_filler(filler)

    return history, relevant


def make_queries(rng: random.Random, relevant: list[list[str]]) -> tuple[list[dict], list[dict]]:
    examples = []
    for index, case in enumerate(CASES):
        # Keep each incident family in only one split, with an exact code in
        # each split. This prevents tuning against paraphrases of test cases.
        is_dev_case = index % 5 == 1 or index in (4, 9)
        split = "dev" if is_dev_case else "test"
        for variant, observation in enumerate(case.observations):
            kind = "exact_identifier" if variant == 0 and index % 5 == 4 else "paraphrase"
            examples.append((observation, case.service, relevant[index], split, kind))
    for index, observation in enumerate(NOVEL_OBSERVATIONS):
        split = "dev" if index % 5 in (0, 1) else "test"
        service = next(
            (name for name in SERVICES if name in observation.lower().split()),
            SERVICES[index % len(SERVICES)],
        )
        examples.append((observation, service, [], split, "novel"))
    rng.shuffle(examples)

    queries, labels = [], []
    for index, (observation, service, doc_ids, split, kind) in enumerate(examples, 1):
        query_id = f"q{index:03d}"
        queries.append(dict(id=query_id, text=observation, project="shop", service=service))
        labels.append(dict(id=query_id, relevant=doc_ids, split=split, kind=kind))
    return queries, labels


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=True) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="Output directory")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    rng = random.Random(args.seed)
    history, relevant = make_history(rng)
    queries, labels = make_queries(rng, relevant)
    write_jsonl(args.root / "history.jsonl", history)
    write_jsonl(args.root / "queries.jsonl", queries)
    write_jsonl(args.root / "private" / "labels.jsonl", labels)


if __name__ == "__main__":
    main()
