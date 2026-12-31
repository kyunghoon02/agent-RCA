package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	spoolBodyLimit   = 10 << 20
	spoolTemp        = ".writing"
	pendingSuffix    = ".pending"
	quarantineSuffix = ".quarantine"
)

var (
	errSpoolFull    = errors.New("discovery spool capacity exceeded")
	errCorruptSpool = errors.New("invalid discovery spool record")
	spoolName       = regexp.MustCompile(`^[0-9]{19}-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
)

type spoolConfig struct {
	dir        string
	maxBatches int
	maxBytes   int64
}

func loadSpoolConfig() (spoolConfig, error) {
	cfg := spoolConfig{dir: os.Getenv("DISCOVERY_SPOOL_DIR"), maxBatches: 128, maxBytes: 64 << 20}
	if cfg.dir == "" {
		return cfg, nil
	}
	for _, setting := range []struct {
		key string
		max int64
		set func(int64)
	}{
		{"DISCOVERY_SPOOL_MAX_BATCHES", 4096, func(value int64) { cfg.maxBatches = int(value) }},
		{"DISCOVERY_SPOOL_MAX_BYTES", 1 << 40, func(value int64) { cfg.maxBytes = value }},
	} {
		if raw := os.Getenv(setting.key); raw != "" {
			value, err := strconv.ParseInt(raw, 10, 64)
			if err != nil || value < 1 || value > setting.max {
				return spoolConfig{}, fmt.Errorf("%s must be an integer between 1 and %d", setting.key, setting.max)
			}
			setting.set(value)
		}
	}
	return cfg, nil
}

type spoolEntry struct {
	name string
	size int64
}

type diskSpool struct {
	cfg     spoolConfig
	scope   scope
	metrics *collectorMetrics
	dir     *os.File
	wake    chan struct{}

	mu                   sync.Mutex
	pending, quarantined []spoolEntry
	bytes                int64
}

func openSpool(cfg spoolConfig, sc scope, metrics *collectorMetrics) (*diskSpool, error) {
	if err := os.MkdirAll(cfg.dir, 0700); err != nil {
		return nil, err
	}
	dir, err := lockSpoolDirectory(cfg.dir)
	if err != nil {
		return nil, err
	}
	d := &diskSpool{cfg: cfg, scope: sc, metrics: metrics, dir: dir, wake: make(chan struct{}, 1)}
	if err := d.recover(); err != nil {
		d.close()
		return nil, err
	}
	return d, nil
}

func (d *diskSpool) close() {
	_ = d.dir.Close()
}

func (d *diskSpool) recover() error {
	if err := os.Remove(filepath.Join(d.cfg.dir, spoolTemp)); err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	files, err := os.ReadDir(d.cfg.dir)
	if err != nil {
		return err
	}
	for _, file := range files {
		name := file.Name()
		suffix := filepath.Ext(name)
		if (suffix != pendingSuffix && suffix != quarantineSuffix) || !spoolName.MatchString(strings.TrimSuffix(name, suffix)) {
			continue
		}
		info, err := file.Info()
		if err != nil {
			return err
		}
		if !info.Mode().IsRegular() {
			return fmt.Errorf("spool record %q must be a regular file", name)
		}
		entry := spoolEntry{name: name, size: info.Size()}
		if suffix == pendingSuffix {
			d.pending = append(d.pending, entry)
		} else {
			d.quarantined = append(d.quarantined, entry)
		}
		d.bytes += entry.size
	}
	return d.dir.Sync()
}

func (d *diskSpool) available() int {
	d.mu.Lock()
	defer d.mu.Unlock()
	return max(0, d.cfg.maxBatches-len(d.pending))
}

func (d *diskSpool) depths() (pending, quarantined, size uint64) {
	d.mu.Lock()
	defer d.mu.Unlock()
	return uint64(len(d.pending)), uint64(len(d.quarantined)), uint64(d.bytes)
}

func (d *diskSpool) put(b batch) error {
	body, err := json.Marshal(b)
	if err != nil {
		return err
	}
	sum := sha256.Sum256(body)
	size := int64(len(sum) + len(body))
	if len(body) > spoolBodyLimit || size > d.cfg.maxBytes {
		return errSpoolFull
	}
	name := fmt.Sprintf("%019d-%s%s", time.Now().UnixNano(), b.ID, pendingSuffix)

	d.mu.Lock()
	defer d.mu.Unlock()
	for len(d.pending)+len(d.quarantined) >= d.cfg.maxBatches || d.bytes > d.cfg.maxBytes-size {
		if len(d.quarantined) == 0 {
			return errSpoolFull
		}
		entry := d.quarantined[0]
		if err := d.remove(entry); err != nil {
			return err
		}
		d.quarantined = d.quarantined[1:]
		d.metrics.spoolEvicted.Add(1)
		if err := d.dir.Sync(); err != nil {
			return err
		}
	}

	temp := filepath.Join(d.cfg.dir, spoolTemp)
	f, err := os.OpenFile(temp, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if err != nil {
		return err
	}
	defer os.Remove(temp)
	_, writeErr := f.Write(sum[:])
	if writeErr == nil {
		_, writeErr = f.Write(body)
	}
	if writeErr == nil {
		writeErr = f.Sync()
	}
	if err := errors.Join(writeErr, f.Close()); err != nil {
		return err
	}
	if err := os.Rename(temp, filepath.Join(d.cfg.dir, name)); err != nil {
		return err
	}
	d.pending = append(d.pending, spoolEntry{name: name, size: size})
	if err := d.dir.Sync(); err != nil {
		d.metrics.spoolIOErrors.Add(1)
		slog.Error("cannot sync discovery spool directory", "error", err)
	}
	select {
	case d.wake <- struct{}{}:
	default:
	}
	d.bytes += size
	return nil
}

func (d *diskSpool) first() (spoolEntry, bool) {
	d.mu.Lock()
	defer d.mu.Unlock()
	if len(d.pending) == 0 {
		return spoolEntry{}, false
	}
	return d.pending[0], true
}

func (d *diskSpool) body(entry spoolEntry) ([]byte, error) {
	if err := d.dir.Sync(); err != nil {
		return nil, err
	}
	f, err := os.Open(filepath.Join(d.cfg.dir, entry.name))
	if err != nil {
		return nil, err
	}
	defer f.Close()
	record, err := io.ReadAll(io.LimitReader(f, spoolBodyLimit+sha256.Size+1))
	if err != nil {
		return nil, err
	}
	if len(record) <= sha256.Size || len(record) > spoolBodyLimit+sha256.Size {
		return nil, errCorruptSpool
	}
	body := record[sha256.Size:]
	sum := sha256.Sum256(body)
	if !bytes.Equal(record[:sha256.Size], sum[:]) {
		return nil, errCorruptSpool
	}
	var identity struct {
		ID string `json:"batch_id"`
		scope
	}
	if err := json.Unmarshal(body, &identity); err != nil ||
		identity.ID != entry.name[20:len(entry.name)-len(pendingSuffix)] || identity.scope != d.scope {
		return nil, errCorruptSpool
	}
	return body, nil
}

// remove updates the byte count only after the directory entry is gone.
func (d *diskSpool) remove(entry spoolEntry) error {
	err := os.Remove(filepath.Join(d.cfg.dir, entry.name))
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	d.bytes -= entry.size
	return nil
}

func (d *diskSpool) finish(entry spoolEntry, quarantine bool) error {
	d.mu.Lock()
	defer d.mu.Unlock()
	if quarantine {
		name := strings.TrimSuffix(entry.name, pendingSuffix) + quarantineSuffix
		err := os.Rename(filepath.Join(d.cfg.dir, entry.name), filepath.Join(d.cfg.dir, name))
		if err != nil {
			return err
		}
		d.quarantined = append(d.quarantined, spoolEntry{name: name, size: entry.size})
		d.metrics.failedBatches.Add(1)
		d.metrics.spoolQuarantined.Add(1)
	} else if err := d.remove(entry); err != nil {
		return err
	}
	d.pending = d.pending[1:]
	if err := d.dir.Sync(); err != nil {
		d.metrics.spoolIOErrors.Add(1)
		slog.Error("cannot sync discovery spool directory", "error", err)
	}
	return nil
}

func (d *diskSpool) deliver(ctx context.Context, s sender) {
	for ctx.Err() == nil {
		entry, ok := d.first()
		if !ok {
			select {
			case <-ctx.Done():
				return
			case <-d.wake:
				continue
			}
		}
		d.deliverEntry(ctx, s, entry)
	}
}

func (d *diskSpool) deliverEntry(ctx context.Context, s sender, entry spoolEntry) {
	delay := time.Second
	var body []byte
	decided, quarantine, attempted := false, false, false
	for ctx.Err() == nil {
		var err error
		if body == nil && !decided {
			body, err = d.body(entry)
			switch {
			case errors.Is(err, errCorruptSpool):
				d.metrics.spoolCorrupt.Add(1)
				slog.Error("invalid discovery spool record", "record", entry.name)
				decided, quarantine, err = true, true, nil
			case errors.Is(err, os.ErrNotExist):
				d.metrics.failedBatches.Add(1)
				d.metrics.spoolIOErrors.Add(1)
				slog.Error("discovery spool record disappeared", "record", entry.name)
				decided, err = true, nil
			case err != nil:
				d.metrics.spoolIOErrors.Add(1)
			}
		}
		if err == nil && !decided {
			if attempted {
				d.metrics.retries.Add(1)
			}
			attempted = true
			var retry bool
			retry, err = s.send(ctx, body)
			switch {
			case err == nil:
				d.metrics.lastSuccess.Store(time.Now().Unix())
				d.metrics.sentBatches.Add(1)
				decided = true
			case !retry:
				slog.Error("discovery batch permanently rejected", "record", entry.name, "error", err)
				decided, quarantine, err = true, true, nil
			}
		}
		if decided {
			err = d.finish(entry, quarantine)
			if err == nil {
				return
			}
			d.metrics.spoolIOErrors.Add(1)
		}
		if ctx.Err() != nil {
			return
		}
		slog.Warn("discovery spool will retry", "record", entry.name, "delay", delay, "error", err)
		timer := time.NewTimer(delay)
		select {
		case <-ctx.Done():
			timer.Stop()
			return
		case <-timer.C:
		}
		delay = min(delay*2, time.Minute)
	}
}
