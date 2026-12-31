package main

import (
	"bytes"
	"hash/fnv"
	"os"
	"sort"
	"strings"
	"time"

	trace "go.opentelemetry.io/proto/otlp/trace/v1"
)

const (
	maxCriticalSpans     = 128
	maxCriticalPaths     = 32
	maxCriticalSegments  = 32
	slowCriticalDuration = 500 * time.Millisecond
)

type criticalPath struct {
	RootService   string            `json:"root_service"`
	RootOperation string            `json:"root_operation"`
	DurationUS    int64             `json:"duration_us"`
	Error         bool              `json:"error"`
	Incomplete    bool              `json:"incomplete"`
	Segments      []criticalSegment `json:"segments"`
}

type criticalSegment struct {
	api
	DurationUS int64 `json:"duration_us"`
}

type criticalCandidate struct {
	path criticalPath
	rank int
	hash uint64
	key  spanKey
}

type criticalTrace struct {
	spans     []observation
	truncated bool
}

func criticalEnabled() bool {
	return os.Getenv("DISCOVERY_CRITICAL_PATH_ENABLED") == "1"
}

func indexCriticalTraces(spans map[spanKey]observation) map[[16]byte]*criticalTrace {
	traces := make(map[[16]byte]*criticalTrace)
	for key, span := range spans {
		group := traces[key.traceID]
		if group == nil {
			group = &criticalTrace{}
			traces[key.traceID] = group
		}
		if len(group.spans) == maxCriticalSpans {
			group.truncated = true
			continue
		}
		group.spans = append(group.spans, span)
	}
	return traces
}

func (tr *criticalTrace) isRoot(span observation, all map[spanKey]observation) bool {
	if span.kind != trace.Span_SPAN_KIND_SERVER && span.kind != trace.Span_SPAN_KIND_INTERNAL {
		return false
	}
	parent := span.parent
	for depth := 0; depth < maxAncestorDepth; depth++ {
		ancestor, ok := all[parent]
		if !ok {
			return true
		}
		if ancestor.key == span.key {
			return false
		}
		if ancestor.kind == trace.Span_SPAN_KIND_CONSUMER || ancestor.kind == trace.Span_SPAN_KIND_PRODUCER {
			return true
		}
		if ancestor.api.Operation != "" &&
			(ancestor.kind == trace.Span_SPAN_KIND_SERVER || ancestor.kind == trace.Span_SPAN_KIND_INTERNAL) {
			return false
		}
		parent = ancestor.parent
	}
	return false
}

func (p *partition) offerCritical(tr *criticalTrace, root observation, load int) {
	start := root.start.UnixNano()
	if root.end <= start || root.end-start < int64(time.Microsecond) {
		return
	}
	normalRank := 0
	if root.end-start >= int64(slowCriticalDuration) {
		normalRank = 1
	}
	hasher := fnv.New64a()
	_, _ = hasher.Write(root.key.traceID[:])
	hash := hasher.Sum64()
	// Keep all normal candidates at low load and reduce their fraction as
	// occupancy rises. Errors and slow candidates always contend for space.
	sampled := hash%uint64(max(1, load/1000)) == 0
	candidate := criticalCandidate{rank: normalRank, hash: hash, key: root.key}
	if root.failed || tr.hasError() {
		candidate.rank = 2
	}
	if candidate.rank == 0 && !sampled {
		return
	}
	if len(p.paths) == maxCriticalPaths && !candidate.precedes(p.paths[len(p.paths)-1]) {
		return
	}
	candidate.path = tr.estimate(root)
	if !candidate.path.Error {
		// An error outside the synchronous tree does not override sampling.
		candidate.rank = normalRank
		if candidate.rank == 0 && !sampled {
			return
		}
	}
	if len(p.paths) == maxCriticalPaths {
		if !candidate.precedes(p.paths[len(p.paths)-1]) {
			return
		}
		p.paths = p.paths[:len(p.paths)-1]
	}
	p.paths = append(p.paths, candidate)
	sort.Slice(p.paths, func(i, j int) bool { return p.paths[i].precedes(p.paths[j]) })
}

func (a criticalCandidate) precedes(b criticalCandidate) bool {
	if a.rank != b.rank {
		return a.rank > b.rank
	}
	if a.hash != b.hash {
		return a.hash < b.hash
	}
	if cmp := bytes.Compare(a.key.traceID[:], b.key.traceID[:]); cmp != 0 {
		return cmp < 0
	}
	return bytes.Compare(a.key.spanID[:], b.key.spanID[:]) < 0
}

func (tr *criticalTrace) hasError() bool {
	for _, span := range tr.spans {
		if span.failed {
			return true
		}
	}
	return false
}

type criticalNode struct {
	start, end int64
	label      api
	children   []*criticalNode
}

func (tr *criticalTrace) estimate(root observation) criticalPath {
	start := root.start.UnixNano()
	path := criticalPath{
		RootService: root.api.Service, RootOperation: root.api.Operation,
		DurationUS: (root.end - start) / int64(time.Microsecond), Error: root.failed,
		Incomplete: tr.truncated || root.parent.spanID != [8]byte{},
		Segments:   make([]criticalSegment, 0),
	}
	points := []int64{start, root.end}
	tree := &criticalNode{start: start, end: root.end, label: root.api}

	// An oversized trace has an arbitrary subset in the index. Use just its
	// root rather than estimating from a nondeterministic selection.
	if !tr.truncated {
		children := make(map[spanKey][]observation)
		for _, span := range tr.spans {
			children[span.parent] = append(children[span.parent], span)
		}
		seen := map[spanKey]bool{root.key: true}
		var skipDescendants func(spanKey)
		skipDescendants = func(key spanKey) {
			for _, child := range children[key] {
				if !seen[child.key] {
					seen[child.key] = true
					skipDescendants(child.key)
				}
			}
		}
		var visit func(observation, *criticalNode)
		visit = func(parent observation, node *criticalNode) {
			siblings := children[parent.key]
			sort.Slice(siblings, func(i, j int) bool {
				if siblings[i].end != siblings[j].end {
					return siblings[i].end > siblings[j].end
				}
				return bytes.Compare(siblings[i].key.spanID[:], siblings[j].key.spanID[:]) < 0
			})
			for _, child := range siblings {
				if seen[child.key] {
					path.Incomplete = true
					continue
				}
				seen[child.key] = true
				if child.kind == trace.Span_SPAN_KIND_PRODUCER || child.kind == trace.Span_SPAN_KIND_CONSUMER {
					skipDescendants(child.key)
					continue
				}
				path.Error = path.Error || child.failed
				childStart := child.start.UnixNano()
				if childStart < node.start || child.end > node.end || child.end <= childStart {
					path.Incomplete = true
				}
				left, right := max(node.start, childStart), min(node.end, child.end)
				if left >= right {
					continue
				}
				label := child.api
				if label.Operation == "" {
					label = node.label
					if child.database {
						label = api{child.api.Service, "db.wait"}
					}
				}
				next := &criticalNode{start: left, end: right, label: label}
				node.children = append(node.children, next)
				points = append(points, left, right)
				visit(child, next)
			}
		}
		visit(root, tree)
		for _, span := range tr.spans {
			if !seen[span.key] && span.parent.spanID != [8]byte{} {
				path.Incomplete = true
			}
		}
	}

	// Charge each interval once. During overlap, the sibling that finishes
	// latest is the estimated blocker. Descendants replace their parents.
	sort.Slice(points, func(i, j int) bool { return points[i] < points[j] })
	contributions := make(map[api]int64)
	for i := 1; i < len(points); i++ {
		left, right := points[i-1], points[i]
		if left != right {
			contributions[tree.owner(left, right)] += right - left
		}
	}
	for label, nanos := range contributions {
		if micros := nanos / int64(time.Microsecond); micros > 0 {
			path.Segments = append(path.Segments, criticalSegment{label, micros})
		}
	}
	sort.Slice(path.Segments, func(i, j int) bool {
		a, b := path.Segments[i], path.Segments[j]
		if a.DurationUS != b.DurationUS {
			return a.DurationUS > b.DurationUS
		}
		if a.Service != b.Service {
			return strings.Compare(a.Service, b.Service) < 0
		}
		return a.Operation < b.Operation
	})
	if len(path.Segments) > maxCriticalSegments {
		path.Segments = path.Segments[:maxCriticalSegments]
		path.Incomplete = true
	}
	return path
}

func (n *criticalNode) owner(left, right int64) api {
	for _, child := range n.children {
		if child.start <= left && right <= child.end {
			return child.owner(left, right)
		}
	}
	return n.label
}
