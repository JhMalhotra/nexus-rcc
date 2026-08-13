package main

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func newTestGateway(t *testing.T) *Gateway {
	t.Helper()
	dir := t.TempDir()
	spool := filepath.Join(dir, "alarm_spool.jsonl")
	return NewGateway(spool, 10)
}

func TestIngestSingleAlarm(t *testing.T) {
	gw := newTestGateway(t)
	body, _ := json.Marshal(Alarm{
		ID: "a1", Element: "gnb-042", AlarmCode: "LOS", Severity: "critical", Timestamp: 1.0,
	})
	req := httptest.NewRequest(http.MethodPost, "/v1/alarms", bytes.NewReader(body))
	w := httptest.NewRecorder()

	gw.handleIngest(w, req)

	if w.Code != http.StatusAccepted {
		t.Fatalf("expected 202, got %d: %s", w.Code, w.Body.String())
	}
	if len(gw.queue) != 1 {
		t.Fatalf("expected 1 queued alarm, got %d", len(gw.queue))
	}
}

func TestIngestBatch(t *testing.T) {
	gw := newTestGateway(t)
	batch := []Alarm{
		{ID: "a1", Element: "gnb-001", AlarmCode: "LOS", Timestamp: 1},
		{ID: "a2", Element: "gnb-002", AlarmCode: "PRACH_FAIL", Timestamp: 2},
	}
	body, _ := json.Marshal(batch)
	req := httptest.NewRequest(http.MethodPost, "/v1/alarms", bytes.NewReader(body))
	w := httptest.NewRecorder()

	gw.handleIngest(w, req)

	if w.Code != http.StatusAccepted {
		t.Fatalf("expected 202, got %d", w.Code)
	}
	if len(gw.queue) != 2 {
		t.Fatalf("expected 2 queued alarms, got %d", len(gw.queue))
	}
}

func TestIngestRejectsMalformedAlarm(t *testing.T) {
	gw := newTestGateway(t)
	// missing required "element" and "alarm_code" fields
	body := []byte(`{"id": "a1", "timestamp": 1}`)
	req := httptest.NewRequest(http.MethodPost, "/v1/alarms", bytes.NewReader(body))
	w := httptest.NewRecorder()

	gw.handleIngest(w, req)

	if len(gw.queue) != 0 {
		t.Fatalf("expected malformed alarm to be rejected, queue has %d", len(gw.queue))
	}
	if gw.rejected != 1 {
		t.Fatalf("expected rejected counter = 1, got %d", gw.rejected)
	}
}

func TestIngestRejectsInvalidJSON(t *testing.T) {
	gw := newTestGateway(t)
	req := httptest.NewRequest(http.MethodPost, "/v1/alarms", bytes.NewReader([]byte("not json")))
	w := httptest.NewRecorder()

	gw.handleIngest(w, req)

	if w.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for invalid JSON, got %d", w.Code)
	}
}

func TestBackpressureDropsBeyondMaxQueue(t *testing.T) {
	gw := newTestGateway(t)
	gw.maxQueue = 2
	batch := []Alarm{
		{ID: "a1", Element: "e1", AlarmCode: "C1"},
		{ID: "a2", Element: "e2", AlarmCode: "C2"},
		{ID: "a3", Element: "e3", AlarmCode: "C3"}, // should be dropped
	}
	body, _ := json.Marshal(batch)
	req := httptest.NewRequest(http.MethodPost, "/v1/alarms", bytes.NewReader(body))
	w := httptest.NewRecorder()

	gw.handleIngest(w, req)

	if len(gw.queue) != 2 {
		t.Fatalf("expected queue capped at 2, got %d", len(gw.queue))
	}
	if gw.rejected != 1 {
		t.Fatalf("expected 1 rejection from backpressure, got %d", gw.rejected)
	}
}

func TestFlushWritesSpoolFile(t *testing.T) {
	gw := newTestGateway(t)
	gw.queue = []Alarm{{ID: "a1", Element: "e1", AlarmCode: "C1", Timestamp: 1}}

	gw.flush()

	data, err := os.ReadFile(gw.spoolPath)
	if err != nil {
		t.Fatalf("expected spool file to exist: %v", err)
	}
	if len(data) == 0 {
		t.Fatalf("expected non-empty spool file")
	}
	if len(gw.queue) != 0 {
		t.Fatalf("expected queue drained after flush, got %d remaining", len(gw.queue))
	}
	if gw.flushed != 1 {
		t.Fatalf("expected flushed counter = 1, got %d", gw.flushed)
	}
}

func TestHealthzReportsOK(t *testing.T) {
	gw := newTestGateway(t)
	req := httptest.NewRequest(http.MethodGet, "/healthz", nil)
	w := httptest.NewRecorder()

	gw.handleHealthz(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d", w.Code)
	}
	var resp map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("invalid JSON response: %v", err)
	}
	if resp["status"] != "ok" {
		t.Fatalf("expected status ok, got %v", resp["status"])
	}
}

func TestMetricsIncludesCounters(t *testing.T) {
	gw := newTestGateway(t)
	req := httptest.NewRequest(http.MethodGet, "/metrics", nil)
	w := httptest.NewRecorder()

	gw.handleMetrics(w, req)

	body := w.Body.String()
	for _, want := range []string{
		"nexus_gateway_alarms_received_total",
		"nexus_gateway_alarms_flushed_total",
		"nexus_gateway_alarms_rejected_total",
		"nexus_gateway_queue_depth",
	} {
		if !bytes.Contains([]byte(body), []byte(want)) {
			t.Fatalf("expected metrics output to contain %s, got: %s", want, body)
		}
	}
}

func TestIngestRejectsNonPost(t *testing.T) {
	gw := newTestGateway(t)
	req := httptest.NewRequest(http.MethodGet, "/v1/alarms", nil)
	w := httptest.NewRecorder()

	gw.handleIngest(w, req)

	if w.Code != http.StatusMethodNotAllowed {
		t.Fatalf("expected 405, got %d", w.Code)
	}
}

func TestFlushLoopStopsCleanly(t *testing.T) {
	gw := newTestGateway(t)
	gw.queue = []Alarm{{ID: "a1", Element: "e1", AlarmCode: "C1"}}
	stop := make(chan struct{})

	done := make(chan struct{})
	go func() {
		gw.flushLoop(10*time.Millisecond, stop)
		close(done)
	}()
	close(stop)

	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("flushLoop did not stop within timeout")
	}
}
