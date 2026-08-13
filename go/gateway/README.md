# alarm-gateway (Go)

NEXUS's network-facing ingestion edge. A small, dependency-free Go HTTP
service that sits in front of the Python RCA pipeline:

```
EMS / alarm feeds  --HTTP POST-->  alarm-gateway (Go)  --JSON lines-->  aggregator.py (Python)
                                        |
                                        +--> /healthz, /metrics
```

Why Go and not another Python process: at the ingestion edge, raw alarm
throughput and the need for a small, single-binary, low-memory-footprint
service that can absorb bursty traffic with bounded backpressure is a
better fit than adding another Python process to the deployment. The
Python side stays focused on what it's good at — clustering, evidence
fusion, and the agentic investigation — and never has to deal with raw,
un-deduplicated network traffic directly.

## Endpoints

- `POST /v1/alarms` — accepts a single alarm object or a JSON array of
  alarms; returns `202` with `{accepted, queued}`.
- `GET /healthz` — liveness/readiness probe.
- `GET /metrics` — Prometheus-text-format counters
  (`nexus_gateway_alarms_received_total`, `_flushed_total`,
  `_rejected_total`, `_queue_depth`).

## Run

```bash
cd go/gateway
go run . --addr :8090 --spool ../../data/alarm_spool.jsonl
```

## Test / build

```bash
go vet ./...
go test ./... -v -cover
go build -o bin/alarm-gateway .
```

## Design notes

- **Backpressure, not unbounded growth**: the in-memory queue has a hard
  cap (`--max-queue`, default 5000); alarms beyond that are dropped and
  counted in `nexus_gateway_alarms_rejected_total` rather than causing
  unbounded memory growth under an alarm storm — which is exactly the
  failure mode this service exists to survive.
- **No external dependencies**: standard library only (`net/http`,
  `encoding/json`), so there's no `go.sum` to audit or Dependabot to wire
  up beyond the toolchain itself — deliberately minimal attack surface for
  a service that terminates untrusted network input.
