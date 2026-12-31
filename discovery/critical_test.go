package main

import (
	"encoding/json"
	"strings"
	"testing"
	"time"

	trace "go.opentelemetry.io/proto/otlp/trace/v1"
)

func criticalTestSpan(id, parent byte, start, end int64, label string) observation {
	key := spanKey{traceID: [16]byte{1}, spanID: [8]byte{id}}
	parentKey := spanKey{traceID: key.traceID, spanID: [8]byte{parent}}
	return observation{key: key, parent: parentKey, api: api{"svc", label},
		kind: trace.Span_SPAN_KIND_INTERNAL, start: time.Unix(0, start*1000), end: end * 1000}
}

func TestCriticalPathExclusiveContributions(t *testing.T) {
	root := criticalTestSpan(1, 0, 100, 200, "GET /work")
	first := criticalTestSpan(2, 1, 110, 170, "work.first")
	last := criticalTestSpan(3, 1, 130, 190, "work.last")
	db := criticalTestSpan(4, 3, 150, 180, "")
	db.kind, db.database, db.failed = trace.Span_SPAN_KIND_CLIENT, true, true
	group := criticalTrace{spans: []observation{db, last, root, first}}
	got := group.estimate(root)
	if got.DurationUS != 100 || !got.Error || got.Incomplete {
		t.Fatalf("unexpected summary: %+v", got)
	}
	want := map[string]int64{"GET /work": 20, "work.first": 20, "work.last": 30, "db.wait": 30}
	for _, segment := range got.Segments {
		if want[segment.Operation] != segment.DurationUS {
			t.Fatalf("unexpected contribution: %+v", segment)
		}
		delete(want, segment.Operation)
	}
	if len(want) != 0 {
		t.Fatalf("missing contributions: %v", want)
	}
}

func TestCriticalPathClipsAndFlagsMissingSpans(t *testing.T) {
	root := criticalTestSpan(1, 0, 100, 200, "GET /work")
	skewed := criticalTestSpan(2, 1, 90, 120, "work.skewed")
	orphan := criticalTestSpan(3, 7, 110, 190, "work.missing")
	cycle := criticalTestSpan(4, 5, 120, 180, "work.cycle")
	other := criticalTestSpan(5, 4, 130, 170, "work.other")
	group := criticalTrace{spans: []observation{skewed, orphan, root, cycle, other}}
	got := group.estimate(root)
	if !got.Incomplete || len(got.Segments) != 2 || got.Segments[0].DurationUS != 80 || got.Segments[1].DurationUS != 20 {
		t.Fatalf("unexpected clipped estimate: %+v", got)
	}
}

func TestCriticalPathCollectionOptInAndBatchRoot(t *testing.T) {
	for _, setting := range []string{"0", "1"} {
		t.Setenv("DISCOVERY_CRITICAL_PATH_ENABLED", setting)
		s := newStore(time.Second)
		now := time.Now().Truncate(time.Second)
		root := criticalTestSpan(1, 0, 100, 200, "GET /work")
		root.start = now.Add(-2 * time.Second)
		root.end = root.start.Add(time.Millisecond).UnixNano()
		if got := s.ingest([]observation{root}, now); got != 0 {
			t.Fatalf("rejected %d", got)
		}
		batches, dropped := s.collect(now, scope{}, 1)
		if dropped != 0 || len(batches) != 1 || len(batches[0].APIs) != 1 || batches[0].APIs[0].api != root.api {
			t.Fatalf("unexpected batches: %+v, dropped %d", batches, dropped)
		}
		wire, err := json.Marshal(batches[0])
		if err != nil {
			t.Fatal(err)
		}
		if strings.Contains(string(wire), "critical_paths") != (setting == "1") {
			t.Fatalf("setting %s: %s", setting, wire)
		}
	}
}

func TestCriticalPathBatchPrioritizesErrors(t *testing.T) {
	part := newPartition()
	group := criticalTrace{}
	for id := byte(1); id <= 33; id++ {
		root := criticalTestSpan(id, 0, 100, 200, "GET /work")
		root.key.traceID[0] = id
		root.failed = id == 33
		part.offerCritical(&group, root, 1)
	}
	if len(part.paths) != maxCriticalPaths || !part.paths[0].path.Error {
		t.Fatalf("priority or bound violated, count %d", len(part.paths))
	}
}
