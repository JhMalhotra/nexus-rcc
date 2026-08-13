// Command alarm-gateway is NEXUS's network-facing ingestion edge.
//
// In production, network elements/EMS systems push alarms far faster than a
// single Python process comfortably accepts raw HTTP traffic for. This
// service is the Go component of NEXUS: a small, dependency-free HTTP
// front door that
//
//  1. accepts alarm webhooks (JSON) from upstream EMS/alarm feeds,
//  2. validates + timestamps them,
//  3. buffers them in memory with a bounded queue (backpressure instead of
//     unbounded growth),
//  4. periodically flushes batches to a JSON-lines spool file that the
//     existing Python deterministic aggregator (aggregator.py) reads, and
//  5. exposes /healthz and /metrics for the CI/CD pipeline and any
//     orchestration platform to probe.
//
// It deliberately does NOT reimplement clustering, RCA, or evidence
// scoring — that stays in Python (aggregator.py / orchestrator.py). This
// service's only job is durable, low-latency ingestion at the edge.
package main

import (
	"bufio"
	"encoding/json"
	"flag"
	"io"
	"log"
	"net/http"
	"os"
	"strconv"
	"sync"
	"sync/atomic"
	"time"
)

// Alarm mirrors the alarm shape produced by topology_sim.py / consumed by
// aggregator.py, kept intentionally small and schema-tolerant.
type Alarm struct {
	ID         string  `json:"id"`
	Element    string  `json:"element"`
	AlarmCode  string  `json:"alarm_code"`
	Severity   string  `json:"severity"`
	Timestamp  float64 `json:"timestamp"`
	ReceivedAt string  `json:"received_at,omitempty"`
}

type Gateway struct {
	mu        sync.Mutex
	queue     []Alarm
	spoolPath string
	maxQueue  int

	received  int64
	flushed   int64
	rejected  int64
	startedAt time.Time
}

func NewGateway(spoolPath string, maxQueue int) *Gateway {
	return &Gateway{
		spoolPath: spoolPath,
		maxQueue:  maxQueue,
		startedAt: time.Now(),
	}
}

func (g *Gateway) handleIngest(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		return
	}

	raw, err := io.ReadAll(r.Body)
	r.Body.Close()
	if err != nil {
		http.Error(w, "could not read body", http.StatusBadRequest)
		atomic.AddInt64(&g.rejected, 1)
		return
	}

	// Accept either a single alarm object or a JSON array of alarms.
	var batch []Alarm
	if err := json.Unmarshal(raw, &batch); err != nil {
		var single Alarm
		if err2 := json.Unmarshal(raw, &single); err2 != nil {
			http.Error(w, "invalid alarm payload: expected alarm object or array", http.StatusBadRequest)
			atomic.AddInt64(&g.rejected, 1)
			return
		}
		batch = []Alarm{single}
	}

	now := time.Now().UTC().Format(time.RFC3339)
	g.mu.Lock()
	defer g.mu.Unlock()

	accepted := 0
	for _, a := range batch {
		if a.Element == "" || a.AlarmCode == "" {
			atomic.AddInt64(&g.rejected, 1)
			continue
		}
		if len(g.queue) >= g.maxQueue {
			atomic.AddInt64(&g.rejected, 1)
			continue // backpressure: drop with a counted rejection, never block/OOM
		}
		a.ReceivedAt = now
		g.queue = append(g.queue, a)
		accepted++
	}
	atomic.AddInt64(&g.received, int64(accepted))

	w.WriteHeader(http.StatusAccepted)
	json.NewEncoder(w).Encode(map[string]any{
		"accepted": accepted,
		"queued":   len(g.queue),
	})
}

// flushLoop periodically appends queued alarms to a JSON-lines spool file
// that aggregator.py (or any downstream consumer) tails.
func (g *Gateway) flushLoop(interval time.Duration, stop <-chan struct{}) {
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	for {
		select {
		case <-ticker.C:
			g.flush()
		case <-stop:
			g.flush()
			return
		}
	}
}

func (g *Gateway) flush() {
	g.mu.Lock()
	if len(g.queue) == 0 {
		g.mu.Unlock()
		return
	}
	batch := g.queue
	g.queue = nil
	g.mu.Unlock()

	f, err := os.OpenFile(g.spoolPath, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0644)
	if err != nil {
		log.Printf("flush: could not open spool file %s: %v", g.spoolPath, err)
		return
	}
	defer f.Close()

	w := bufio.NewWriter(f)
	for _, a := range batch {
		b, err := json.Marshal(a)
		if err != nil {
			continue
		}
		w.Write(b)
		w.WriteByte('\n')
	}
	w.Flush()
	atomic.AddInt64(&g.flushed, int64(len(batch)))
}

func (g *Gateway) handleHealthz(w http.ResponseWriter, r *http.Request) {
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(map[string]any{
		"status":      "ok",
		"uptime_s":    time.Since(g.startedAt).Seconds(),
		"queue_depth": len(g.queue),
	})
}

func (g *Gateway) handleMetrics(w http.ResponseWriter, r *http.Request) {
	g.mu.Lock()
	depth := len(g.queue)
	g.mu.Unlock()

	w.Header().Set("Content-Type", "text/plain; version=0.0.4")
	metrics := map[string]int64{
		"nexus_gateway_alarms_received_total": atomic.LoadInt64(&g.received),
		"nexus_gateway_alarms_flushed_total":  atomic.LoadInt64(&g.flushed),
		"nexus_gateway_alarms_rejected_total": atomic.LoadInt64(&g.rejected),
		"nexus_gateway_queue_depth":           int64(depth),
	}
	for name, val := range metrics {
		w.Write([]byte(name + " " + strconv.FormatInt(val, 10) + "\n"))
	}
}

func main() {
	addr := flag.String("addr", ":8090", "listen address")
	spool := flag.String("spool", "../../data/alarm_spool.jsonl", "path to the JSON-lines spool file consumed by aggregator.py")
	maxQueue := flag.Int("max-queue", 5000, "max in-memory alarm queue before backpressure kicks in")
	flushInterval := flag.Duration("flush-interval", 500*time.Millisecond, "how often to flush queued alarms to the spool file")
	flag.Parse()

	gw := NewGateway(*spool, *maxQueue)

	stop := make(chan struct{})
	go gw.flushLoop(*flushInterval, stop)

	mux := http.NewServeMux()
	mux.HandleFunc("/v1/alarms", gw.handleIngest)
	mux.HandleFunc("/healthz", gw.handleHealthz)
	mux.HandleFunc("/metrics", gw.handleMetrics)

	log.Printf("nexus alarm-gateway listening on %s, spooling to %s", *addr, *spool)
	srv := &http.Server{
		Addr:              *addr,
		Handler:           mux,
		ReadHeaderTimeout: 5 * time.Second,
	}
	if err := srv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
		log.Fatal(err)
	}
}
