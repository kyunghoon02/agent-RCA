package main

import (
	"strings"
	"testing"
	"time"

	common "go.opentelemetry.io/proto/otlp/common/v1"
	trace "go.opentelemetry.io/proto/otlp/trace/v1"
)

func TestInternalOperationDependencies(t *testing.T) {
	const server, client, internal = trace.Span_SPAN_KIND_SERVER, trace.Span_SPAN_KIND_CLIENT, trace.Span_SPAN_KIND_INTERNAL
	now := time.Now().UTC().Truncate(time.Second)
	r := &receiver{store: newStore(time.Second)}
	db := span(now, 1, 4, 3, client, attr("discovery.operation", "db.orders.select"))
	external := span(now, 1, 5, 2, client, attr("discovery.operation", "external.pay.authorize"))
	for range 2 {
		ingestGroups(t, r, now, group("pay", span(now, 1, 6, 5, server, httpAttrs("POST", "/authorize")...)))
		ingestGroups(t, r, now, group("orders", db, external))
	}
	ingestGroups(t, r, now, group("orders",
		span(now, 1, 3, 2, internal),
		span(now, 1, 2, 1, internal, attr("discovery.operation", "func.orders.load")),
		span(now, 1, 1, 0, server, httpAttrs("GET", "/orders")...),
		span(now, 1, 7, 2, internal, attr("discovery.operation", "func.orders.load")),
	))
	batches, dropped := r.store.collect(now.Add(2*time.Second), scope{}, 1)
	if len(batches) != 1 || dropped != 0 {
		t.Fatalf("batches=%d dropped=%d", len(batches), dropped)
	}
	want := map[edge]bool{
		{"orders", "GET /orders", "orders", "func.orders.load"}:            true,
		{"orders", "func.orders.load", "orders", "db.orders.select"}:       true,
		{"orders", "func.orders.load", "orders", "external.pay.authorize"}: true,
		{"orders", "func.orders.load", "pay", "POST /authorize"}:           true,
	}
	for _, row := range batches[0].Edges {
		if !want[row.edge] || row.Count != 1 || row.TraceCount != 1 {
			t.Fatalf("unexpected edge: %+v", row)
		}
		delete(want, row.edge)
	}
	if len(want) != 0 || len(batches[0].APIs) != 5 {
		t.Fatalf("missing edges=%v APIs=%+v", want, batches[0].APIs)
	}
	for _, row := range batches[0].APIs {
		expected := 1
		if row.Operation == "func.orders.load" {
			expected = 2
		}
		if row.Count != expected {
			t.Fatalf("unexpected API count: %+v", row)
		}
	}
}

func TestOperationDependenciesIgnoreParentCycles(t *testing.T) {
	const internal = trace.Span_SPAN_KIND_INTERNAL
	now := time.Now().UTC().Truncate(time.Second)
	r := &receiver{store: newStore(time.Second)}
	ingestGroups(t, r, now, group("orders",
		span(now, 1, 1, 2, internal, attr("discovery.operation", "func.orders.load")),
		span(now, 1, 2, 1, internal, attr("discovery.operation", "func.orders.save")),
	))
	batches, dropped := r.store.collect(now.Add(2*time.Second), scope{}, 1)
	if len(batches) != 1 || dropped != 0 || len(batches[0].Edges) != 0 || len(batches[0].APIs) != 2 {
		t.Fatalf("unexpected cycle result: %+v, dropped=%d", batches, dropped)
	}
}

func TestExplicitOperationRequiresSafeAttribute(t *testing.T) {
	for _, attrs := range [][]*common.KeyValue{
		{attr("db.query.text", "SELECT * FROM customers")},
		{attr("url.full", "https://example.test/customers")},
		{attr("discovery.operation", "SELECT * FROM customers")},
		{attr("discovery.operation", "https://example.test/customers")},
		{attr("discovery.operation", "db.orders.deadbeefdeadbeef")},
		{attr("discovery.operation", "db."+strings.Repeat("x", 158))},
		{attr("discovery.operation", "db.orders.select"), attr("discovery.operation", "db.orders.select")},
		{{Key: "discovery.operation", Value: &common.AnyValue{Value: &common.AnyValue_IntValue{IntValue: 42}}}},
	} {
		for _, kind := range []trace.Span_SpanKind{trace.Span_SPAN_KIND_INTERNAL, trace.Span_SPAN_KIND_CLIENT} {
			got := operation(&trace.Span{Kind: kind, Name: "db.orders.select", Attributes: attrs})
			if got != "" {
				t.Fatalf("exported %q from ambiguous or unsafe attributes", got)
			}
		}
	}
}
