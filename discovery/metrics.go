package main

import (
	"fmt"
	"net/http"
	"sync/atomic"
)

type collectorMetrics struct {
	acceptedRequests, rejectedRequests atomic.Uint64
	acceptedSpans, rejectedSpans       atomic.Uint64
	sentBatches, failedBatches         atomic.Uint64
	overflowBatches, retries           atomic.Uint64
	lastSuccess                        atomic.Int64
	queue                              <-chan batch
}

func collectorRoutes(r *receiver, m *collectorMetrics) http.Handler {
	mux := http.NewServeMux()
	mux.Handle("/v1/traces", r)
	mux.HandleFunc("GET /metrics", func(w http.ResponseWriter, req *http.Request) {
		if authorize(w, req, r.tokenHash) {
			m.write(w)
		}
	})
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/plain; charset=utf-8")
		_, _ = w.Write([]byte("ok\n"))
	})
	return mux
}

func (m *collectorMetrics) write(w http.ResponseWriter) {
	w.Header().Set("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
	for _, metric := range []struct {
		name, kind, help string
		value            uint64
	}{
		{"accepted_requests_total", "counter", "OTLP trace requests processed, including partial successes.", m.acceptedRequests.Load()},
		{"rejected_requests_total", "counter", "OTLP trace requests rejected in full.", m.rejectedRequests.Load()},
		{"accepted_spans_total", "counter", "Spans acknowledged without rejection, including duplicates.", m.acceptedSpans.Load()},
		{"rejected_spans_total", "counter", "Spans rejected within processed requests.", m.rejectedSpans.Load()},
		{"sent_batches_total", "counter", "Batches acknowledged by the backend with a 2xx response.", m.sentBatches.Load()},
		{"failed_batches_total", "counter", "Batches abandoned by the sender.", m.failedBatches.Load()},
		{"overflow_batches_total", "counter", "Batches dropped before enqueueing due to insufficient queue capacity.", m.overflowBatches.Load()},
		{"retries_total", "counter", "Additional backend send attempts after a retryable failure.", m.retries.Load()},
		{"last_success_timestamp_seconds", "gauge", "Unix time of the latest backend acknowledgement, or zero before the first.", uint64(m.lastSuccess.Load())},
		{"queue_depth", "gauge", "Batches waiting to be sent, excluding the in-flight batch.", uint64(len(m.queue))},
		{"queue_capacity", "gauge", "Maximum number of batches that can wait in the queue.", uint64(cap(m.queue))},
	} {
		name := "discovery_" + metric.name
		_, _ = fmt.Fprintf(w, "# HELP %s %s\n# TYPE %s %s\n%s %d\n",
			name, metric.help, name, metric.kind, name, metric.value)
	}
}
