//go:build linux

package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestDiskSpoolReplaysOriginalBodyAfterReopen(t *testing.T) {
	cfg := spoolConfig{dir: t.TempDir(), maxBatches: 2, maxBytes: 1 << 20}
	sc := scope{Environment: "test", ClusterID: "local", Namespace: "orders"}
	m := &collectorMetrics{}
	d, err := openSpool(cfg, sc, m)
	if err != nil {
		t.Fatal(err)
	}
	b := batch{ID: newID(), scope: sc, ObservedAt: time.Now().UTC()}
	if err := d.put(b); err != nil {
		d.close()
		t.Fatal(err)
	}
	if duplicate, err := openSpool(cfg, sc, m); err == nil {
		duplicate.close()
		d.close()
		t.Fatal("second process acquired the spool")
	}
	d.close()

	if err := os.WriteFile(filepath.Join(cfg.dir, spoolTemp), []byte("partial"), 0600); err != nil {
		t.Fatal(err)
	}
	d, err = openSpool(cfg, sc, m)
	if err != nil {
		t.Fatal(err)
	}
	defer d.close()
	if _, err := os.Stat(filepath.Join(cfg.dir, spoolTemp)); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("interrupted write still present: %v", err)
	}

	want, err := json.Marshal(b)
	if err != nil {
		t.Fatal(err)
	}
	var bodies [][]byte
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		body, err := io.ReadAll(req.Body)
		if err != nil {
			t.Error(err)
		}
		bodies = append(bodies, body)
		if len(bodies) == 1 {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		w.WriteHeader(http.StatusNoContent)
	}))
	defer server.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	entry, ok := d.first()
	if !ok {
		t.Fatal("pending record missing after reopening")
	}
	d.deliverEntry(ctx, sender{client: server.Client(), endpoint: server.URL}, entry)
	if pending, quarantine, size := d.depths(); pending != 0 || quarantine != 0 || size != 0 {
		t.Fatalf("acknowledged batch remains: %d %d %d", pending, quarantine, size)
	}
	if len(bodies) != 2 || !bytes.Equal(bodies[0], want) || !bytes.Equal(bodies[1], want) {
		t.Fatalf("replay changed the request: %q", bodies)
	}
	if m.retries.Load() != 1 || m.sentBatches.Load() != 1 {
		t.Fatal("retry and acknowledgement metrics did not advance")
	}
}

func TestDiskSpoolBoundsAndQuarantine(t *testing.T) {
	sc := scope{Environment: "test", ClusterID: "local", Namespace: "orders"}
	b := batch{ID: newID(), scope: sc}
	body, err := json.Marshal(b)
	if err != nil {
		t.Fatal(err)
	}
	cfg := spoolConfig{dir: t.TempDir(), maxBatches: 2, maxBytes: int64(len(body) + 32)}
	m := &collectorMetrics{}
	d, err := openSpool(cfg, sc, m)
	if err != nil {
		t.Fatal(err)
	}
	defer d.close()
	if err := d.put(b); err != nil {
		t.Fatal(err)
	}
	b.ID = newID()
	if err := d.put(b); !errors.Is(err, errSpoolFull) {
		t.Fatalf("byte limit not enforced: %v", err)
	}

	entry, ok := d.first()
	if !ok {
		t.Fatal("pending record missing")
	}
	if err := os.WriteFile(filepath.Join(cfg.dir, entry.name), make([]byte, entry.size), 0600); err != nil {
		t.Fatal(err)
	}
	d.deliverEntry(context.Background(), sender{}, entry)
	if m.spoolCorrupt.Load() != 1 || m.spoolQuarantined.Load() != 1 {
		t.Fatal("corrupt record was not quarantined")
	}
	if err := d.put(b); err != nil {
		t.Fatal(err)
	}
	if m.spoolEvicted.Load() != 1 {
		t.Fatal("quarantined record was not evicted under pressure")
	}

	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusBadRequest)
	}))
	defer server.Close()
	entry, ok = d.first()
	if !ok {
		t.Fatal("pending record missing")
	}
	d.deliverEntry(context.Background(), sender{client: server.Client(), endpoint: server.URL}, entry)
	if pending, quarantined, size := d.depths(); pending != 0 || quarantined != 1 || size != uint64(cfg.maxBytes) {
		t.Fatalf("permanent failure was not isolated: %d %d %d", pending, quarantined, size)
	}
}
