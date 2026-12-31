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
	spool                              *diskSpool
	spoolIOErrors, spoolCorrupt        atomic.Uint64
	spoolQuarantined, spoolEvicted     atomic.Uint64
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
	depth, capacity := uint64(len(m.queue)), uint64(cap(m.queue))
	type sample struct {
		name, kind, help string
		value            uint64
	}
	var samples []sample
	if m.spool != nil {
		pending, quarantined, size := m.spool.depths()
		depth, capacity = pending, uint64(m.spool.cfg.maxBatches)
		samples = []sample{
			{"spool_pending_batches", "gauge", "Durable batches awaiting acknowledgement, including the in-flight batch.", pending},
			{"spool_quarantined_batches", "gauge", "Invalid or permanently rejected records retained on disk.", quarantined},
			{"spool_bytes", "gauge", "Bytes in pending and quarantined spool records.", size},
			{"spool_capacity_bytes", "gauge", "Configured byte limit for pending and quarantined spool records.", uint64(m.spool.cfg.maxBytes)},
			{"spool_quarantined_total", "counter", "Records moved to quarantine.", m.spoolQuarantined.Load()},
			{"spool_corrupt_total", "counter", "Invalid spool records detected, including records from another scope.", m.spoolCorrupt.Load()},
			{"spool_evicted_total", "counter", "Quarantined records removed to admit new batches.", m.spoolEvicted.Load()},
			{"spool_io_errors_total", "counter", "Spool operations that encountered an error.", m.spoolIOErrors.Load()},
		}
	}
	samples = append(samples, []sample{
		{"accepted_requests_total", "counter", "OTLP trace requests processed, including partial successes.", m.acceptedRequests.Load()},
		{"rejected_requests_total", "counter", "OTLP trace requests rejected in full.", m.rejectedRequests.Load()},
		{"accepted_spans_total", "counter", "Spans acknowledged without rejection, including duplicates.", m.acceptedSpans.Load()},
		{"rejected_spans_total", "counter", "Spans rejected within processed requests.", m.rejectedSpans.Load()},
		{"sent_batches_total", "counter", "Batches acknowledged by the backend with a 2xx response.", m.sentBatches.Load()},
		{"failed_batches_total", "counter", "Batches abandoned by the sender.", m.failedBatches.Load()},
		{"overflow_batches_total", "counter", "Batches dropped before enqueueing due to insufficient queue capacity.", m.overflowBatches.Load()},
		{"retries_total", "counter", "Additional backend send attempts after a retryable failure.", m.retries.Load()},
		{"last_success_timestamp_seconds", "gauge", "Unix time of the latest backend acknowledgement, or zero before the first.", uint64(m.lastSuccess.Load())},
		{"queue_depth", "gauge", "Queued batches. Includes the in-flight batch when disk spooling is enabled.", depth},
		{"queue_capacity", "gauge", "Configured batch limit for the delivery queue.", capacity},
	}...)
	for _, metric := range samples {
		name := "discovery_" + metric.name
		_, _ = fmt.Fprintf(w, "# HELP %s %s\n# TYPE %s %s\n%s %d\n",
			name, metric.help, name, metric.kind, name, metric.value)
	}
}
