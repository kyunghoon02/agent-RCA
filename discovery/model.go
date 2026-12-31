package main

import (
	"regexp"
	"strings"
	"sync"
	"time"

	common "go.opentelemetry.io/proto/otlp/common/v1"
	trace "go.opentelemetry.io/proto/otlp/trace/v1"
)

const (
	maxSpans         = 50000
	maxRows          = 1000
	maxAncestorDepth = 128
)

type scope struct {
	Environment string `json:"environment"`
	ClusterID   string `json:"cluster_id"`
	Namespace   string `json:"namespace"`
}

type api struct {
	Service   string `json:"service"`
	Operation string `json:"operation"`
}

type apiRow struct {
	api
	Count int `json:"count"`
}

type edge struct {
	SourceService   string `json:"source_service"`
	SourceOperation string `json:"source_operation"`
	TargetService   string `json:"target_service"`
	TargetOperation string `json:"target_operation"`
}

type edgeRow struct {
	edge
	Count      int `json:"count"`
	TraceCount int `json:"trace_count"`
}

type batch struct {
	ID string `json:"batch_id"`
	scope
	ObservedAt    time.Time      `json:"observed_at"`
	APIs          []apiRow       `json:"apis"`
	Edges         []edgeRow      `json:"edges"`
	CriticalPaths []criticalPath `json:"critical_paths,omitempty"`
}

type spanKey struct {
	traceID [16]byte
	spanID  [8]byte
}

type observation struct {
	key, parent spanKey
	api         api
	kind        trace.Span_SpanKind
	start       time.Time
	end         int64
	failed      bool
	database    bool
	published   bool
}

type store struct {
	mu           sync.Mutex
	spans        map[spanKey]observation
	closedBefore time.Time
	interval     time.Duration
	ttl          time.Duration
	critical     bool
}

func newStore(interval time.Duration) *store {
	return &store{
		spans:    make(map[spanKey]observation),
		interval: interval,
		ttl:      max(5*time.Minute, 3*interval),
		critical: criticalEnabled(),
	}
}

var servicePattern = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$`)
var staticSegment = regexp.MustCompile(`^[A-Za-z][A-Za-z0-9_.-]{0,63}$`)
var parameterSegment = regexp.MustCompile(`^\{[A-Za-z_][A-Za-z0-9_-]{0,63}\}$`)
var opaqueSegment = regexp.MustCompile(`(?i)^[0-9a-f]{16,}$|^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
var operationLabel = regexp.MustCompile(`^[a-z][a-z0-9_-]*(\.[a-z][a-z0-9_-]*)+$`)

func attribute(attrs []*common.KeyValue, key string) (string, bool, bool) {
	var value string
	found := false
	for _, attr := range attrs {
		if attr.GetKey() != key {
			continue
		}
		str, ok := attr.GetValue().GetValue().(*common.AnyValue_StringValue)
		if !ok || found {
			return "", true, false
		}
		value, found = str.StringValue, true
	}
	return value, found, true
}

func normalizedOperation(method, route string) string {
	method = strings.ToUpper(method)
	switch method {
	case "GET", "HEAD", "POST", "PUT", "DELETE", "CONNECT", "OPTIONS", "TRACE", "PATCH":
	default:
		return ""
	}
	if len(method)+1+len(route) > 160 || !strings.HasPrefix(route, "/") {
		return ""
	}
	if route != "/" {
		for _, segment := range strings.Split(route[1:], "/") {
			if !parameterSegment.MatchString(segment) &&
				(!staticSegment.MatchString(segment) || opaqueSegment.MatchString(segment)) {
				return ""
			}
		}
	}
	return method + " " + route
}

func operation(span *trace.Span) string {
	attrs := span.GetAttributes()
	switch span.GetKind() {
	case trace.Span_SPAN_KIND_INTERNAL, trace.Span_SPAN_KIND_CLIENT:
		value, _, ok := attribute(attrs, "discovery.operation")
		if !ok {
			return ""
		}
		if span.GetKind() == trace.Span_SPAN_KIND_INTERNAL {
			if method, route, split := strings.Cut(value, " "); split {
				return normalizedOperation(method, route)
			}
		}
		if len(value) <= 160 && operationLabel.MatchString(value) {
			for _, segment := range strings.Split(value, ".") {
				if opaqueSegment.MatchString(segment) {
					return ""
				}
			}
			return value
		}
	case trace.Span_SPAN_KIND_SERVER:
		method, found, ok := attribute(attrs, "http.request.method")
		legacy, legacyFound, legacyOK := attribute(attrs, "http.method")
		if !ok || !legacyOK || (found && legacyFound && !strings.EqualFold(method, legacy)) {
			return ""
		}
		if !found {
			method = legacy
		}
		route, _, ok := attribute(attrs, "http.route")
		if ok {
			return normalizedOperation(method, route)
		}
	}
	return ""
}

func (s *store) ingest(spans []observation, now time.Time) (rejected int) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.expire(now)
	for _, span := range spans {
		if _, exists := s.spans[span.key]; exists {
			continue
		}
		if span.start.Before(now.Add(-s.ttl)) || span.start.After(now.Add(30*time.Second)) ||
			len(s.spans) >= maxSpans {
			rejected++
			continue
		}
		span.published = span.start.Before(s.closedBefore)
		if span.published && span.api.Operation != "" {
			rejected++
		}
		s.spans[span.key] = span
	}
	return rejected
}

func (s *store) expire(now time.Time) {
	cutoff := now.Add(-s.ttl)
	for key, span := range s.spans {
		if span.start.Before(cutoff) {
			delete(s.spans, key)
		}
	}
}

func (s *store) source(target observation) (observation, bool) {
	parent, service := target.parent, target.api.Service
	switch target.kind {
	case trace.Span_SPAN_KIND_SERVER:
		client, ok := s.spans[parent]
		if !ok || client.kind != trace.Span_SPAN_KIND_CLIENT || client.api.Service == service {
			return observation{}, false
		}
		// Attribute the remote route to the caller even when the client
		// also has its own explicitly labeled local operation.
		parent, service = client.parent, client.api.Service
	case trace.Span_SPAN_KIND_INTERNAL, trace.Span_SPAN_KIND_CLIENT:
	default:
		return observation{}, false
	}
	for depth := 0; depth < maxAncestorDepth; depth++ {
		span, ok := s.spans[parent]
		if !ok || span.key == target.key || span.api.Service != service {
			break
		}
		if span.api.Operation != "" {
			if span.api == target.api || s.hasAncestorCycle(target) {
				break
			}
			return span, true
		}
		if span.kind == trace.Span_SPAN_KIND_SERVER {
			break
		}
		parent = span.parent
	}
	return observation{}, false
}

func (s *store) hasAncestorCycle(target observation) bool {
	seen := map[spanKey]struct{}{target.key: {}}
	parent := target.parent
	for depth := 0; depth <= maxAncestorDepth; depth++ {
		span, ok := s.spans[parent]
		if !ok {
			return false
		}
		if _, repeated := seen[parent]; repeated {
			return true
		}
		seen[parent] = struct{}{}
		parent = span.parent
	}
	return false
}

type edgeAggregate struct {
	count  int
	traces map[[16]byte]struct{}
}

type partition struct {
	apis  map[api]int
	seen  map[spanKey]struct{}
	edges map[edge]*edgeAggregate
	paths []criticalCandidate
}

func newPartition() *partition {
	return &partition{
		apis:  make(map[api]int),
		seen:  make(map[spanKey]struct{}),
		edges: make(map[edge]*edgeAggregate),
	}
}

func (p *partition) addAPI(span observation) {
	if _, seen := p.seen[span.key]; !seen {
		p.seen[span.key] = struct{}{}
		p.apis[span.api]++
	}
}

func (p *partition) fits(target, source observation, relation edge, linked bool) bool {
	needed := 0
	if _, ok := p.apis[target.api]; !ok {
		needed++
	}
	if linked {
		if _, ok := p.apis[source.api]; !ok {
			needed++
		}
		if _, ok := p.edges[relation]; !ok && len(p.edges) == maxRows {
			return false
		}
	}
	return len(p.apis)+needed <= maxRows
}

func (p *partition) add(target, source observation, relation edge, linked bool) {
	p.addAPI(target)
	if !linked {
		return
	}
	p.addAPI(source)
	row := p.edges[relation]
	if row == nil {
		row = &edgeAggregate{traces: make(map[[16]byte]struct{})}
		p.edges[relation] = row
	}
	row.count++
	row.traces[target.key.traceID] = struct{}{}
}

func (p *partition) batch(sc scope, observed time.Time) batch {
	b := batch{ID: newID(), scope: sc, ObservedAt: observed,
		APIs: make([]apiRow, 0, len(p.apis)), Edges: make([]edgeRow, 0, len(p.edges))}
	for key, count := range p.apis {
		b.APIs = append(b.APIs, apiRow{key, count})
	}
	for key, row := range p.edges {
		b.Edges = append(b.Edges, edgeRow{key, row.count, len(row.traces)})
	}
	for _, candidate := range p.paths {
		b.CriticalPaths = append(b.CriticalPaths, candidate.path)
	}
	return b
}

func (s *store) collect(now time.Time, sc scope, capacity int) (batches []batch, dropped int) {
	s.mu.Lock()
	defer s.mu.Unlock()
	cutoff := now.UTC().Truncate(s.interval).Add(-s.interval)
	if !cutoff.After(s.closedBefore) {
		return nil, 0
	}
	s.closedBefore = cutoff
	windows := make(map[time.Time]*partition)
	var traces map[[16]byte]*criticalTrace
	if s.critical {
		traces = indexCriticalTraces(s.spans)
	}
	for key, target := range s.spans {
		if target.published || target.api.Operation == "" || !target.start.Before(cutoff) {
			continue
		}
		target.published = true
		s.spans[key] = target
		window := target.start.UTC().Truncate(s.interval)
		part := windows[window]
		if part == nil {
			part = newPartition()
			windows[window] = part
		}
		source, linked := s.source(target)
		relation := edge{source.api.Service, source.api.Operation, target.api.Service, target.api.Operation}
		if !part.fits(target, source, relation, linked) {
			if len(batches) < capacity {
				batches = append(batches, part.batch(sc, window))
			} else {
				dropped++
			}
			part = newPartition()
			windows[window] = part
		}
		part.add(target, source, relation, linked)
		if tr := traces[key.traceID]; tr != nil && tr.isRoot(target, s.spans) {
			part.offerCritical(tr, target, len(s.spans))
		}
	}
	for window, part := range windows {
		if len(batches) < capacity {
			batches = append(batches, part.batch(sc, window))
		} else {
			dropped++
		}
	}
	s.expire(now)
	return batches, dropped
}
