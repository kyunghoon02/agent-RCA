package main

import (
	"compress/gzip"
	"crypto/sha256"
	"crypto/subtle"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"mime"
	"net/http"
	"time"

	"go.opentelemetry.io/collector/pdata/ptrace/ptraceotlp"
	collector "go.opentelemetry.io/proto/otlp/collector/trace/v1"
	trace "go.opentelemetry.io/proto/otlp/trace/v1"
	"google.golang.org/protobuf/proto"
)

const (
	maxRequestBytes = 4 << 20
	maxRequestSpans = 10000
)

type receiver struct {
	store     *store
	scope     scope
	tokenHash [32]byte
	slots     chan struct{}
	metrics   *collectorMetrics
}

func (r *receiver) ServeHTTP(w http.ResponseWriter, req *http.Request) {
	accepted := false
	if m := r.metrics; m != nil {
		defer func() {
			if !accepted {
				m.rejectedRequests.Add(1)
			}
		}()
	}
	if req.Method != http.MethodPost {
		w.Header().Set("Allow", http.MethodPost)
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		return
	}
	if !authorize(w, req, r.tokenHash) {
		return
	}
	select {
	case r.slots <- struct{}{}:
		defer func() { <-r.slots }()
	default:
		w.Header().Set("Retry-After", "1")
		http.Error(w, "receiver busy", http.StatusServiceUnavailable)
		return
	}

	contentType, _, _ := mime.ParseMediaType(req.Header.Get("Content-Type"))
	if contentType != "application/x-protobuf" && contentType != "application/json" {
		http.Error(w, "unsupported content type", http.StatusUnsupportedMediaType)
		return
	}
	req.Body = http.MaxBytesReader(w, req.Body, maxRequestBytes)
	var reader io.Reader = req.Body
	switch req.Header.Get("Content-Encoding") {
	case "", "identity":
	case "gzip":
		compressed, err := gzip.NewReader(reader)
		if err != nil {
			writeReadError(w, err)
			return
		}
		defer compressed.Close()
		reader = compressed
	default:
		http.Error(w, "unsupported content encoding", http.StatusUnsupportedMediaType)
		return
	}
	body, err := io.ReadAll(io.LimitReader(reader, maxRequestBytes+1))
	if err != nil {
		writeReadError(w, err)
		return
	}
	if len(body) > maxRequestBytes {
		http.Error(w, "request too large", http.StatusRequestEntityTooLarge)
		return
	}

	var payload collector.ExportTraceServiceRequest
	if contentType == "application/json" {
		// OTLP JSON uses hexadecimal IDs rather than protobuf JSON's base64 bytes.
		jsonRequest := ptraceotlp.NewExportRequest()
		if err = jsonRequest.UnmarshalJSON(body); err == nil {
			body, err = jsonRequest.MarshalProto()
		}
	}
	if err == nil {
		err = proto.Unmarshal(body, &payload)
	}
	if err != nil {
		http.Error(w, "invalid OTLP request", http.StatusBadRequest)
		return
	}
	spans, invalid, err := r.extract(&payload)
	if err != nil {
		slog.Warn("OTLP request rejected", "reason", err.Error())
		status := http.StatusBadRequest
		if errors.Is(err, errSpanLimit) {
			status = http.StatusRequestEntityTooLarge
		}
		http.Error(w, err.Error(), status)
		return
	}
	now := time.Now()
	rejected := invalid + r.store.ingest(spans, now)
	accepted = true
	if m := r.metrics; m != nil {
		m.acceptedRequests.Add(1)
		m.acceptedSpans.Add(uint64(len(spans) + invalid - rejected))
		m.rejectedSpans.Add(uint64(rejected))
	}
	writeExportResponse(w, contentType, rejected)
}

func authorize(w http.ResponseWriter, req *http.Request, tokenHash [32]byte) bool {
	hash := sha256.Sum256([]byte(req.Header.Get("Authorization")))
	if subtle.ConstantTimeCompare(hash[:], tokenHash[:]) == 1 {
		return true
	}
	w.Header().Set("WWW-Authenticate", "Bearer")
	http.Error(w, "unauthorized", http.StatusUnauthorized)
	return false
}

func writeReadError(w http.ResponseWriter, err error) {
	var limit *http.MaxBytesError
	if errors.As(err, &limit) {
		http.Error(w, "request too large", http.StatusRequestEntityTooLarge)
		return
	}
	http.Error(w, "invalid request body", http.StatusBadRequest)
}

func writeExportResponse(w http.ResponseWriter, contentType string, rejected int) {
	res := ptraceotlp.NewExportResponse()
	if rejected > 0 {
		slog.Warn("OTLP spans rejected", "count", rejected)
		res.PartialSuccess().SetRejectedSpans(int64(rejected))
		res.PartialSuccess().SetErrorMessage("invalid spans or outside retention or capacity limits")
	}
	encode := res.MarshalProto
	if contentType == "application/json" {
		encode = res.MarshalJSON
	}
	body, err := encode()
	if err != nil {
		http.Error(w, "could not encode response", http.StatusInternalServerError)
		return
	}
	w.Header().Set("Content-Type", contentType)
	_, _ = w.Write(body)
}

var errSpanLimit = errors.New("too many spans in request")

func (r *receiver) extract(payload *collector.ExportTraceServiceRequest) ([]observation, int, error) {
	var spans []observation
	invalid := 0
	for _, resource := range payload.GetResourceSpans() {
		attrs := resource.GetResource().GetAttributes()
		for _, expected := range []struct{ key, value string }{
			{"deployment.environment.name", r.scope.Environment},
			{"deployment.environment", r.scope.Environment},
			{"k8s.cluster.name", r.scope.ClusterID},
			{"k8s.namespace.name", r.scope.Namespace},
			{"discovery.environment", r.scope.Environment},
			{"discovery.cluster_id", r.scope.ClusterID},
			{"discovery.namespace", r.scope.Namespace},
		} {
			if actual, provided, valid := attribute(attrs, expected.key); !valid || (provided && actual != expected.value) {
				return nil, 0, fmt.Errorf("resource scope mismatch: %s", expected.key)
			}
		}
		service, _, validService := attribute(attrs, "service.name")
		validService = validService && servicePattern.MatchString(service)
		for _, instrumentation := range resource.GetScopeSpans() {
			for _, span := range instrumentation.GetSpans() {
				if len(spans)+invalid >= maxRequestSpans {
					return nil, 0, errSpanLimit
				}
				extracted, ok := extractSpan(span, service)
				if !validService || !ok {
					invalid++
					continue
				}
				spans = append(spans, extracted)
			}
		}
	}
	return spans, invalid, nil
}

func extractSpan(span *trace.Span, service string) (observation, bool) {
	var key, parent spanKey
	traceID, spanID, parentID := span.GetTraceId(), span.GetSpanId(), span.GetParentSpanId()
	start := span.GetStartTimeUnixNano()
	if len(traceID) != len(key.traceID) || len(spanID) != len(key.spanID) ||
		(len(parentID) != 0 && len(parentID) != len(parent.spanID)) ||
		start == 0 || start > uint64(1<<63-1) {
		return observation{}, false
	}
	copy(key.traceID[:], traceID)
	copy(key.spanID[:], spanID)
	parent.traceID = key.traceID
	copy(parent.spanID[:], parentID)
	if key.traceID == [16]byte{} || key.spanID == [8]byte{} || key == parent {
		return observation{}, false
	}
	result := observation{key: key, parent: parent, api: api{service, operation(span)},
		kind: span.GetKind(), start: time.Unix(0, int64(start)).UTC()}
	if end := span.GetEndTimeUnixNano(); end >= start && end <= uint64(1<<63-1) {
		result.end = int64(end)
	}
	result.failed = span.GetStatus().GetCode() == trace.Status_STATUS_CODE_ERROR
	if result.kind == trace.Span_SPAN_KIND_CLIENT {
		for _, attr := range span.GetAttributes() {
			if attr.GetKey() == "db.system.name" || attr.GetKey() == "db.system" {
				result.database = true
			}
		}
	}
	return result, true
}
