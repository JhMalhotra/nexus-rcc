"""
MCP server: PM counter / telemetry tools.

In production this wraps ENM/NetAct performance-management counter queries.
Here it synthesizes plausible time series consistent with whatever incident
is currently "live" in data/current_incident.json -- written by the demo
harness before an investigation starts, exactly the way real PM data would
already exist on disk before an agent ever queries it. The agent only ever
sees numeric readings through the tool interface, never the scenario label.
"""
import sys
import os
import json
import random

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from mcp.server.fastmcp import FastMCP
from topology_sim import build_topology, TopologyIndex

mcp = FastMCP("nexus-telemetry")

_g = build_topology()
_idx = TopologyIndex(_g)

_CONTEXT_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "current_incident.json")

BASELINES = {
    "packet_loss_pct": 0.1,
    "latency_ms": 12.0,
    "jitter_ms": 1.5,
    "cpu_util_pct": 35.0,
    "prach_success_rate_pct": 99.2,
}


def _load_context() -> dict:
    try:
        with open(_CONTEXT_PATH) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def _in_blast_radius(element_id: str, root_cause_element: str) -> bool:
    """Is element_id topologically downstream of (or equal to) the root cause?"""
    if element_id == root_cause_element:
        return True
    return root_cause_element in _idx.ancestors(element_id)


@mcp.tool()
def get_pm_counters(element_id: str, metric: str, start_offset_sec: float = -60,
                     end_offset_sec: float = 30, interval_sec: float = 5.0) -> dict:
    """
    Get a PM counter time series for a network element around the incident
    window. metric must be one of: packet_loss_pct, latency_ms, jitter_ms,
    cpu_util_pct, prach_success_rate_pct. Offsets are relative to the
    incident's first alarm timestamp (negative = before).
    """
    if metric not in BASELINES:
        return {"error": f"unknown metric '{metric}', choose from {list(BASELINES)}"}

    ctx = _load_context()
    root = ctx.get("root_cause_element")
    scenario = ctx.get("scenario")
    incident_t0 = ctx.get("incident_t0", 0)
    baseline = BASELINES[metric]

    rnd = random.Random(hash((element_id, metric)) % (2**31))
    points = []
    t = start_offset_sec
    affected = root and _in_blast_radius(element_id, root)

    # scenario -> which metrics actually show an anomaly (mechanism signature)
    anomaly_metric_map = {
        "transport_link_flap": {"packet_loss_pct", "latency_ms", "jitter_ms"},
        "power_domain_failure": set(),  # hard outage: no gradual PM signal, straight to no-data
        "config_drift": {"prach_success_rate_pct"},
        "core_overload": {"latency_ms", "cpu_util_pct"},
    }
    anomaly_metrics = anomaly_metric_map.get(scenario, set())

    no_data_after = None
    if affected and scenario == "power_domain_failure":
        no_data_after = 0.0  # element goes dark at t=0 (incident start)

    while t <= end_offset_sec:
        if no_data_after is not None and t >= no_data_after:
            points.append({"offset_sec": t, "value": None, "note": "no data (element unreachable)"})
        else:
            val = baseline + rnd.gauss(0, baseline * 0.05)
            if affected and metric in anomaly_metrics and t >= 0:
                if metric == "packet_loss_pct":
                    val = baseline + 35 + rnd.gauss(0, 3)
                elif metric == "latency_ms":
                    val = baseline * 6 + rnd.gauss(0, 5)
                elif metric == "jitter_ms":
                    val = baseline * 8 + rnd.gauss(0, 2)
                elif metric == "cpu_util_pct":
                    val = min(99, baseline + 55 + rnd.gauss(0, 5))
                elif metric == "prach_success_rate_pct":
                    val = max(5, baseline - 80 + rnd.gauss(0, 5))
            points.append({"offset_sec": round(t, 1), "value": round(val, 2)})
        t += interval_sec

    return {
        "element_id": element_id,
        "metric": metric,
        "baseline": baseline,
        "points": points,
    }


@mcp.tool()
def detect_anomaly(element_id: str, metric: str) -> dict:
    """
    Convenience tool: fetch PM counters for the element/metric and report
    whether a threshold breach was detected around the incident window,
    with the magnitude of deviation from baseline.
    """
    series = get_pm_counters(element_id, metric)
    if "error" in series:
        return series
    baseline = series["baseline"]
    post_incident = [p for p in series["points"] if p["offset_sec"] >= 0]
    no_data_points = [p for p in post_incident if p.get("value") is None]
    if no_data_points and len(no_data_points) == len(post_incident):
        return {"element_id": element_id, "metric": metric, "anomaly": "no_data",
                "detail": "Element stopped reporting entirely at/after incident start (hard outage signature)."}

    valid_vals = [p["value"] for p in post_incident if p.get("value") is not None]
    if not valid_vals:
        return {"element_id": element_id, "metric": metric, "anomaly": False}

    avg_post = sum(valid_vals) / len(valid_vals)
    deviation_pct = ((avg_post - baseline) / baseline) * 100 if baseline else 0
    is_anomalous = abs(deviation_pct) > 25
    return {
        "element_id": element_id,
        "metric": metric,
        "baseline": baseline,
        "avg_post_incident": round(avg_post, 2),
        "deviation_pct": round(deviation_pct, 1),
        "anomaly": is_anomalous,
    }


if __name__ == "__main__":
    mcp.run()
