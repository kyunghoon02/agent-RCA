package main

import (
	"context"
	"crypto/sha256"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestCollectorMetricsRoutes(t *testing.T) {
	const auth = "Bearer this-is-a-32-character-test-token"
	queue := make(chan batch, 2)
	m := &collectorMetrics{queue: queue}
	r := &receiver{
		store: newStore(time.Second), tokenHash: sha256.Sum256([]byte(auth)),
		slots: make(chan struct{}, 1), metrics: m,
	}
	mux := collectorRoutes(r, m)
	for _, tc := range []struct {
		method, path, auth, body string
		status                   int
	}{
		{"GET", "/healthz", "", "", 200},
		{"POST", "/healthz", "", "", 405},
		{"GET", "/metrics", "", "", 401},
		{"POST", "/metrics", auth, "", 405},
		{"POST", "/v1/traces", "", "", 401},
		{"POST", "/v1/traces", auth, "{broken", 400},
		{"POST", "/v1/traces", auth, "{}", 200},
		{"POST", "/v1/traces", auth, `{"resourceSpans":[{"scopeSpans":[{"spans":[{}]}]}]}`, 200},
	} {
		req := httptest.NewRequest(tc.method, tc.path, strings.NewReader(tc.body))
		req.Header.Set("Authorization", tc.auth)
		req.Header.Set("Content-Type", "application/json")
		res := httptest.NewRecorder()
		mux.ServeHTTP(res, req)
		if res.Code != tc.status {
			t.Fatalf("%s %s: got %d, want %d (%s)", tc.method, tc.path, res.Code, tc.status, res.Body)
		}
		if tc.status == 401 && strings.Contains(res.Body.String(), "discovery_") {
			t.Fatal("unauthenticated response leaked metrics")
		}
	}
	queue <- batch{}
	req := httptest.NewRequest(http.MethodGet, "/metrics", nil)
	req.Header.Set("Authorization", auth)
	res := httptest.NewRecorder()
	mux.ServeHTTP(res, req)
	if res.Code != 200 || res.Header().Get("Content-Type") != "text/plain; version=0.0.4; charset=utf-8" {
		t.Fatalf("unexpected scrape response: %d %v", res.Code, res.Header())
	}
	body := "\n" + res.Body.String()
	for _, sample := range []string{
		"accepted_requests_total 2", "rejected_requests_total 2", "accepted_spans_total 0",
		"rejected_spans_total 1", "queue_depth 1", "queue_capacity 2",
		"last_success_timestamp_seconds 0", "overflow_batches_total 0",
	} {
		if !strings.Contains(body, "\ndiscovery_"+sample+"\n") {
			t.Errorf("missing sample %q", sample)
		}
	}
}

func TestCollectorMetricsDelivery(t *testing.T) {
	m := &collectorMetrics{}
	statuses := make(chan int, 3)
	for _, status := range []int{503, 202, 400} {
		statuses <- status
	}
	close(statuses)
	backend := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		status, ok := <-statuses
		if !ok {
			t.Error("unexpected send attempt")
			status = http.StatusBadRequest
		}
		w.WriteHeader(status)
	}))
	defer backend.Close()
	s := sender{client: backend.Client(), endpoint: backend.URL, metrics: m}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	s.deliver(ctx, batch{}, time.Millisecond)
	success := m.lastSuccess.Load()
	s.deliver(ctx, batch{}, time.Millisecond)
	if m.sentBatches.Load() != 1 || m.retries.Load() != 1 || m.failedBatches.Load() != 1 {
		t.Fatalf("sent=%d retries=%d failed=%d", m.sentBatches.Load(), m.retries.Load(), m.failedBatches.Load())
	}
	if success <= 0 || m.lastSuccess.Load() != success {
		t.Fatalf("last success changed or was never recorded: %d -> %d", success, m.lastSuccess.Load())
	}
}
