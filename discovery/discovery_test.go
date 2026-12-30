package main

import (
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"go.opentelemetry.io/collector/pdata/ptrace/ptraceotlp"
	collector "go.opentelemetry.io/proto/otlp/collector/trace/v1"
	common "go.opentelemetry.io/proto/otlp/common/v1"
	resource "go.opentelemetry.io/proto/otlp/resource/v1"
	trace "go.opentelemetry.io/proto/otlp/trace/v1"
	"google.golang.org/protobuf/proto"
)

func attr(key, value string) *common.KeyValue {
	return &common.KeyValue{Key: key, Value: &common.AnyValue{Value: &common.AnyValue_StringValue{StringValue: value}}}
}

func group(service string, spans ...*trace.Span) *trace.ResourceSpans {
	return &trace.ResourceSpans{
		Resource:   &resource.Resource{Attributes: []*common.KeyValue{attr("service.name", service)}},
		ScopeSpans: []*trace.ScopeSpans{{Spans: spans}},
	}
}

func span(start time.Time, traceID, id, parent byte, kind trace.Span_SpanKind, attrs ...*common.KeyValue) *trace.Span {
	s := &trace.Span{TraceId: make([]byte, 16), SpanId: make([]byte, 8),
		Kind: kind, StartTimeUnixNano: uint64(start.UnixNano()), Attributes: attrs}
	s.TraceId[15], s.SpanId[7] = traceID, id
	if parent != 0 {
		s.ParentSpanId = make([]byte, 8)
		s.ParentSpanId[7] = parent
	}
	return s
}

func httpAttrs(method, route string) []*common.KeyValue {
	return []*common.KeyValue{attr("http.request.method", method), attr("http.route", route)}
}

func ingestGroups(t *testing.T, r *receiver, now time.Time, groups ...*trace.ResourceSpans) {
	t.Helper()
	spans, invalid, err := r.extract(&collector.ExportTraceServiceRequest{ResourceSpans: groups})
	if err != nil || invalid != 0 {
		t.Fatalf("extract: invalid=%d err=%v", invalid, err)
	}
	if rejected := r.store.ingest(spans, now); rejected != 0 {
		t.Fatalf("ingest: %d rejected", rejected)
	}
}

func TestSplitReverseBatchesAndRetries(t *testing.T) {
	const server, client, internal = trace.Span_SPAN_KIND_SERVER, trace.Span_SPAN_KIND_CLIENT, trace.Span_SPAN_KIND_INTERNAL
	interval := 30 * time.Second
	now := time.Now().UTC().Truncate(interval)
	r := &receiver{store: newStore(interval), scope: scope{"production", "single-host", "app"}}

	// Two separately instrumented attempts on trace 1 and one attempt on trace 2.
	for _, attempt := range []struct{ trace, serverID, clientID byte }{{1, 3, 2}, {1, 5, 4}, {2, 3, 2}} {
		target := span(now, attempt.trace, attempt.serverID, attempt.clientID, server, httpAttrs("post", "/pay")...)
		ingestGroups(t, r, now, group("pay", target))
		ingestGroups(t, r, now, group("pay", target))
		ingestGroups(t, r, now, group("app-server", span(now, attempt.trace, attempt.clientID, 1, client)))
	}
	ingestGroups(t, r, now, group("app-server",
		span(now, 1, 1, 0, server, httpAttrs("get", "/orders")...),
		span(now, 2, 1, 0, internal, attr("discovery.operation", "GET /orders")),
	))
	if batches, _ := r.store.collect(now.Add(interval), r.scope, 32); len(batches) != 0 {
		t.Fatal("published before observation window grace elapsed")
	}
	batches, dropped := r.store.collect(now.Add(2*interval), r.scope, 32)
	if len(batches) != 1 || dropped != 0 {
		t.Fatalf("batches=%v dropped=%d", batches, dropped)
	}
	b := batches[0]
	if b.ObservedAt != now || b.scope != r.scope || len(b.APIs) != 2 || len(b.Edges) != 1 {
		t.Fatalf("unexpected batch: %+v", b)
	}
	e := b.Edges[0]
	if e.edge != (edge{"app-server", "GET /orders", "pay", "POST /pay"}) || e.Count != 3 || e.TraceCount != 2 {
		t.Fatalf("unexpected edge: %+v", e)
	}
	for _, row := range b.APIs {
		if (row.Service == "app-server" && row.Count != 2) || (row.Service == "pay" && row.Count != 3) {
			t.Fatalf("unexpected API: %+v", row)
		}
	}
	ingestGroups(t, r, now.Add(2*interval), group("app-server", span(now, 1, 1, 0, server, httpAttrs("get", "/orders")...)))
	if batches, _ := r.store.collect(now.Add(3*interval), r.scope, 32); len(batches) != 0 {
		t.Fatal("published a duplicate")
	}
}

func TestOperationRejectsRawAndAmbiguousAttributes(t *testing.T) {
	const server = trace.Span_SPAN_KIND_SERVER
	for _, attrs := range [][]*common.KeyValue{
		{attr("http.request.method", "GET"), attr("url.path", "/private"), attr("url.full", "https://example.test/private")},
		httpAttrs("GET", "/users/1234"),
		httpAttrs("GET", "/users/person@example.com"),
		httpAttrs("GET", "/users/a?token=private"),
		httpAttrs("GET", "/users/%2F"),
		append(httpAttrs("GET", "/users"), attr("http.method", "POST")),
		append(httpAttrs("GET", "/users"), attr("http.route", "/other")),
	} {
		if got := operation(&trace.Span{Kind: server, Attributes: attrs}); got != "" {
			t.Fatalf("exported %q", got)
		}
	}
	if got := normalizedOperation("get", "/users/{id}"); got != "GET /users/{id}" {
		t.Fatal(got)
	}
}

func TestReceiverEncodingsAuthAndScope(t *testing.T) {
	const auth = "Bearer this-is-a-32-character-test-token"
	now := time.Now()
	r := &receiver{store: newStore(time.Second), scope: scope{"production", "single-host", "app"},
		tokenHash: sha256.Sum256([]byte(auth)), slots: make(chan struct{}, 1)}
	valid := group("api", span(now, 1, 1, 0, trace.Span_SPAN_KIND_SERVER, httpAttrs("GET", "/items/{id}")...))
	conflict := group("other")
	conflict.Resource.Attributes = append(conflict.Resource.Attributes, attr("k8s.namespace.name", "other"))
	encode := func(groups ...*trace.ResourceSpans) []byte {
		t.Helper()
		body, err := proto.Marshal(&collector.ExportTraceServiceRequest{ResourceSpans: groups})
		if err != nil {
			t.Fatal(err)
		}
		return body
	}
	body := encode(valid)
	pdata := ptraceotlp.NewExportRequest()
	if err := pdata.UnmarshalProto(body); err != nil {
		t.Fatal(err)
	}
	jsonBody, err := pdata.MarshalJSON()
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Contains(jsonBody, []byte("00000000000000000000000000000001")) {
		t.Fatal("fixture must use hexadecimal IDs")
	}
	var zipped bytes.Buffer
	zip := gzip.NewWriter(&zipped)
	if _, err := zip.Write(body); err != nil {
		t.Fatal(err)
	}
	if err := zip.Close(); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name, contentType, authorization, encoding string
		body                                       []byte
		status                                     int
	}{
		{"missing token", "application/x-protobuf", "", "", body, 401},
		{"conflicting scope is atomic", "application/x-protobuf", auth, "", encode(valid, conflict), 400},
		{"malformed", "application/json", auth, "", []byte("{broken"), 400},
		{"unsupported", "text/plain", auth, "", nil, 415},
		{"protobuf with gzip", "application/x-protobuf", auth, "gzip", zipped.Bytes(), 200},
		{"JSON with hex IDs", "application/json", auth, "", jsonBody, 200},
		{"oversized", "application/json", auth, "", bytes.Repeat([]byte(" "), maxRequestBytes+1), 413},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := httptest.NewRequest(http.MethodPost, "/v1/traces", bytes.NewReader(tc.body))
			req.Header.Set("Authorization", tc.authorization)
			req.Header.Set("Content-Type", tc.contentType)
			req.Header.Set("Content-Encoding", tc.encoding)
			res := httptest.NewRecorder()
			r.ServeHTTP(res, req)
			if res.Code != tc.status {
				t.Fatalf("status=%d body=%q", res.Code, res.Body.String())
			}
			if tc.status != 200 && len(r.store.spans) != 0 && tc.name != "oversized" {
				t.Fatalf("rejected request mutated the store")
			}
		})
	}
	if len(r.store.spans) != 1 {
		t.Fatalf("stored %d spans after equivalent JSON and protobuf requests", len(r.store.spans))
	}
}

func TestSenderPreservesBatchOnRetry(t *testing.T) {
	const token = "this-is-a-32-character-test-token"
	requests := make(chan string, 2)
	backend := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		if req.URL.Path != "/v1/discovery/batches" || req.Method != "POST" ||
			req.Header.Get("Authorization") != "Bearer "+token || req.Header.Get("Content-Type") != "application/json" {
			t.Error("invalid backend request")
		}
		body, err := io.ReadAll(req.Body)
		if err != nil {
			t.Error(err)
		}
		first := len(requests) == 0
		requests <- string(body)
		if first {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		w.WriteHeader(http.StatusAccepted)
	}))
	defer backend.Close()
	b := newPartition().batch(scope{"production", "single-host", "app"}, time.Now().UTC())
	s := sender{client: backend.Client(), endpoint: backend.URL + "/v1/discovery/batches", token: token}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	s.deliver(ctx, b, time.Millisecond)
	if len(requests) != 2 {
		t.Fatalf("requests=%d", len(requests))
	}
	first, second := <-requests, <-requests
	if first != second {
		t.Fatalf("retry changed body: %s vs %s", first, second)
	}
	var result map[string]json.RawMessage
	if err := json.Unmarshal([]byte(second), &result); err != nil || len(result) != 7 ||
		string(result["batch_id"]) != `"`+b.ID+`"` || !strings.Contains(second, `"edges":[]`) {
		t.Fatalf("invalid wire format: %s (%v)", second, err)
	}
}

func TestWindowPartitionLimitsAndRetention(t *testing.T) {
	now := time.Now().UTC().Truncate(time.Second)
	s := newStore(time.Second)
	spans := make([]observation, 0, maxRows+1)
	for index := 0; index <= maxRows; index++ {
		key := spanKey{traceID: [16]byte{1}, spanID: [8]byte{byte(index), byte(index >> 8), 1}}
		spans = append(spans, observation{
			key: key, api: api{fmt.Sprintf("api%d", index), "GET /orders"},
			kind: trace.Span_SPAN_KIND_SERVER, start: now,
		})
	}
	if rejected := s.ingest(spans, now); rejected != 0 {
		t.Fatalf("rejected=%d", rejected)
	}
	batches, dropped := s.collect(now.Add(2*time.Second), scope{}, 2)
	if len(batches) != 2 || dropped != 0 {
		t.Fatalf("batches=%d dropped=%d", len(batches), dropped)
	}
	rows := 0
	for _, b := range batches {
		if len(b.APIs) > maxRows {
			t.Fatalf("batch has %d API rows", len(b.APIs))
		}
		rows += len(b.APIs)
	}
	if rows != maxRows+1 {
		t.Fatalf("total API rows=%d", rows)
	}
	late := spans[0]
	late.key.traceID[0]++
	if rejected := s.ingest([]observation{late}, now.Add(2*time.Second)); rejected != 1 {
		t.Fatalf("late span rejected=%d", rejected)
	}
	s.collect(now.Add(s.ttl+time.Second), scope{}, 2)
	if len(s.spans) != 0 {
		t.Fatalf("retained %d expired spans", len(s.spans))
	}
}
