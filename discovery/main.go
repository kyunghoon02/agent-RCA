package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

const queueSize = 32

type config struct {
	scope                   scope
	token, endpoint, listen string
	interval                time.Duration
	spool                   spoolConfig
}

func loadConfig() (config, error) {
	cfg := config{
		scope: scope{
			Environment: os.Getenv("DISCOVERY_ENVIRONMENT"),
			ClusterID:   os.Getenv("DISCOVERY_CLUSTER_ID"),
			Namespace:   os.Getenv("DISCOVERY_NAMESPACE"),
		},
		token:    os.Getenv("DISCOVERY_TOKEN"),
		listen:   os.Getenv("DISCOVERY_LISTEN"),
		interval: 30 * time.Second,
	}
	for _, field := range []struct{ key, value string }{
		{"DISCOVERY_ENVIRONMENT", cfg.scope.Environment},
		{"DISCOVERY_CLUSTER_ID", cfg.scope.ClusterID},
		{"DISCOVERY_NAMESPACE", cfg.scope.Namespace},
	} {
		if !servicePattern.MatchString(field.value) {
			return config{}, fmt.Errorf("%s must be a 1 to 100 character scope identifier", field.key)
		}
	}
	if len(cfg.token) < 32 || len(cfg.token) > 4096 || strings.ContainsFunc(cfg.token, func(r rune) bool {
		return r < 33 || r > 126
	}) {
		return config{}, errors.New("DISCOVERY_TOKEN must be 32 to 4096 printable ASCII characters without spaces")
	}
	backend, err := url.Parse(os.Getenv("DISCOVERY_BACKEND_URL"))
	if err != nil || (backend.Scheme != "http" && backend.Scheme != "https") ||
		backend.Hostname() == "" || backend.User != nil || backend.RawQuery != "" ||
		backend.Fragment != "" || backend.ForceQuery || (backend.Path != "" && backend.Path != "/") {
		return config{}, errors.New("DISCOVERY_BACKEND_URL must be an HTTP or HTTPS origin")
	}
	backend.Path = "/v1/discovery/batches"
	backend.RawPath = ""
	cfg.endpoint = backend.String()
	if cfg.listen == "" {
		cfg.listen = ":4318"
	}
	if raw := os.Getenv("DISCOVERY_FLUSH_SECONDS"); raw != "" {
		seconds, err := strconv.Atoi(raw)
		if err != nil || seconds < 1 || seconds > 300 {
			return config{}, errors.New("DISCOVERY_FLUSH_SECONDS must be an integer between 1 and 300")
		}
		cfg.interval = time.Duration(seconds) * time.Second
	}
	cfg.spool, err = loadSpoolConfig()
	return cfg, err
}

func newID() string {
	var id [16]byte
	rand.Read(id[:])
	id[6] = (id[6] & 0x0f) | 0x40
	id[8] = (id[8] & 0x3f) | 0x80
	return fmt.Sprintf("%x-%x-%x-%x-%x", id[:4], id[4:6], id[6:8], id[8:10], id[10:])
}

type sender struct {
	client          *http.Client
	endpoint, token string
	metrics         *collectorMetrics
}

func (s sender) send(ctx context.Context, body []byte) (bool, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, s.endpoint, bytes.NewReader(body))
	if err != nil {
		return false, errors.New("could not build backend request")
	}
	req.Header.Set("Authorization", "Bearer "+s.token)
	req.Header.Set("Content-Type", "application/json")
	res, err := s.client.Do(req)
	if err != nil {
		return true, errors.New("backend connection failed")
	}
	defer res.Body.Close()
	_, _ = io.Copy(io.Discard, io.LimitReader(res.Body, 4096))
	if res.StatusCode >= 200 && res.StatusCode < 300 {
		return false, nil
	}
	retry := res.StatusCode == http.StatusTooManyRequests ||
		res.StatusCode == http.StatusRequestTimeout || res.StatusCode >= 500
	return retry, fmt.Errorf("backend HTTP status %d", res.StatusCode)
}

func (s sender) deliver(ctx context.Context, b batch, retryDelay time.Duration) {
	delivered := false
	if m := s.metrics; m != nil {
		defer func() {
			if !delivered {
				m.failedBatches.Add(1)
			}
		}()
	}
	body, err := json.Marshal(b)
	if err != nil {
		slog.Error("cannot encode discovery batch", "batch_id", b.ID)
		return
	}
	const attempts = 5
	for attempt := 1; attempt <= attempts; attempt++ {
		if s.metrics != nil && attempt > 1 {
			s.metrics.retries.Add(1)
		}
		retry, err := s.send(ctx, body)
		if err == nil {
			delivered = true
			if m := s.metrics; m != nil {
				m.lastSuccess.Store(time.Now().Unix())
				m.sentBatches.Add(1)
			}
			return
		}
		if !retry || attempt == attempts || ctx.Err() != nil {
			slog.Error("discovery batch dropped", "batch_id", b.ID, "attempt", attempt, "error", err)
			return
		}
		slog.Warn("discovery batch will retry", "batch_id", b.ID, "attempt", attempt, "error", err)
		timer := time.NewTimer(retryDelay)
		select {
		case <-ctx.Done():
			timer.Stop()
			slog.Warn("discovery batch dropped on shutdown", "batch_id", b.ID)
			return
		case <-timer.C:
		}
		retryDelay *= 2
	}
}

func run(ctx context.Context, cfg config) error {
	observations := newStore(cfg.interval)
	queue := make(chan batch, queueSize)
	metrics := &collectorMetrics{queue: queue}
	var disk *diskSpool
	if cfg.spool.dir != "" {
		var err error
		disk, err = openSpool(cfg.spool, cfg.scope, metrics)
		if err != nil {
			return fmt.Errorf("open discovery spool: %w", err)
		}
		defer disk.close()
		metrics.queue = nil
		metrics.spool = disk
	}
	handler := &receiver{
		store: observations, scope: cfg.scope,
		tokenHash: sha256.Sum256([]byte("Bearer " + cfg.token)),
		slots:     make(chan struct{}, 4),
		metrics:   metrics,
	}
	server := &http.Server{
		Addr: cfg.listen, Handler: collectorRoutes(handler, metrics),
		ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 10 * time.Second,
		WriteTimeout: 15 * time.Second, IdleTimeout: 30 * time.Second,
		MaxHeaderBytes: 16 << 10,
	}
	ctx, cancel := context.WithCancel(ctx)
	var workers sync.WaitGroup
	defer func() {
		cancel()
		workers.Wait()
	}()
	s := sender{
		endpoint: cfg.endpoint, token: cfg.token,
		metrics: metrics,
		client: &http.Client{
			Timeout:       5 * time.Second,
			CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
		},
	}
	workers.Go(func() {
		if disk != nil {
			disk.deliver(ctx, s)
			return
		}
		for {
			select {
			case <-ctx.Done():
				return
			case b := <-queue:
				s.deliver(ctx, b, time.Second)
			}
		}
	})
	workers.Go(func() {
		ticker := time.NewTicker(cfg.interval)
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case now := <-ticker.C:
				capacity := cap(queue) - len(queue)
				if disk != nil {
					capacity = disk.available()
				}
				batches, dropped := observations.collect(now, cfg.scope, capacity)
				for _, b := range batches {
					if disk == nil {
						queue <- b
						continue
					}
					if err := disk.put(b); errors.Is(err, errSpoolFull) {
						dropped++
					} else if err != nil {
						metrics.failedBatches.Add(1)
						metrics.spoolIOErrors.Add(1)
						slog.Error("cannot spool discovery batch", "batch_id", b.ID, "error", err)
					}
				}
				if dropped > 0 {
					metrics.overflowBatches.Add(uint64(dropped))
					slog.Error("discovery batch capacity exceeded", "dropped_batches", dropped)
				}
			}
		}
	})
	failed := make(chan error, 1)
	go func() { failed <- server.ListenAndServe() }()
	slog.Info("discovery receiver listening", "address", cfg.listen, "flush_interval", cfg.interval)
	select {
	case err := <-failed:
		return err
	case <-ctx.Done():
		shutdown, stop := context.WithTimeout(context.Background(), 5*time.Second)
		defer stop()
		return server.Shutdown(shutdown)
	}
}

func main() {
	cfg, err := loadConfig()
	if err == nil {
		ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
		defer stop()
		err = run(ctx, cfg)
	}
	if err != nil {
		slog.Error("discovery agent stopped", "error", err)
		os.Exit(1)
	}
}
