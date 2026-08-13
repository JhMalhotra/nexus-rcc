"""
Evaluation harness.

Generates N synthetic incidents with known ground truth and benchmarks:

    Baseline 1: rule-based        -- pick mechanism with highest raw
                                      alarm-code overlap, no MCP tools at all
    Baseline 2: RAG-only           -- pick the root_cause_type of the single
                                      best-matching historical incident
    NEXUS (full system)             -- LangGraph orchestrator: hypothesis
                                      generation + topology/telemetry/history
                                      evidence + contradiction scoring

Metrics: top-1 accuracy, mean time-to-diagnosis, mean MCP tool-call count.
"""
import asyncio
import time
import json

from topology_sim import build_topology, inject_failure, TopologyIndex
from aggregator import aggregate
from orchestrator import run_investigation
from llm_interface import _heuristic_generate_hypotheses
from mcp_client import MCPToolHub
from run_demo import seed_telemetry_context

SCENARIOS = ["transport_link_flap", "power_domain_failure", "config_drift", "core_overload"]
SCENARIO_TO_MECHANISM = {
    "transport_link_flap": "transport_link_failure",
    "power_domain_failure": "power_domain_failure",
    "config_drift": "configuration_drift",
    "core_overload": "core_overload",
}


def baseline_rule_based(incident_signature: dict) -> str:
    """Highest raw alarm-code overlap with the mechanism catalog. No topology,
    no telemetry, no history -- purely reactive pattern matching."""
    hyps = _heuristic_generate_hypotheses(incident_signature)
    return hyps[0]["mechanism_id"]  # already sorted by overlap desc


async def baseline_rag_only(hub: MCPToolHub, incident_signature: dict) -> str:
    """Single historical-incident lookup, no evidence fusion, no topology."""
    alarm_codes = [a["code"] for a in incident_signature.get("alarms_sample", [])]
    query_text = " ".join(a["code"] for a in incident_signature.get("alarms_sample", []))
    result = await hub.call("incidents", "search_incidents",
                             {"query_text": query_text, "alarm_codes": alarm_codes, "top_k": 1})
    results = result.get("results", [])
    if not results:
        return "unknown"
    return results[0]["root_cause_type"]


async def run_eval(n_per_scenario: int = 10, noise_alarms: int = 300):
    g = build_topology()
    idx = TopologyIndex(g)

    rows = []
    async with MCPToolHub() as hub:
        for scenario in SCENARIOS:
            for seed in range(n_per_scenario):
                alarms, gt = inject_failure(g, idx, scenario, seed=seed + 100, noise_alarms=noise_alarms)
                signatures = aggregate(alarms, idx)
                if not signatures:
                    continue
                top_sig = signatures[0].to_dict()
                true_mechanism = SCENARIO_TO_MECHANISM[scenario]

                # --- Baseline 1: rule-based ---
                t0 = time.time()
                rb_pred = baseline_rule_based(top_sig)
                rb_time = time.time() - t0

                # --- Baseline 2: RAG-only ---
                t0 = time.time()
                rag_pred = await baseline_rag_only(hub, top_sig)
                rag_time = time.time() - t0

                # --- NEXUS full system ---
                seed_telemetry_context(gt, alarms)
                t0 = time.time()
                final = await run_investigation(top_sig, thread_id=f"eval-{scenario}-{seed}")
                nexus_time = time.time() - t0
                nexus_pred = final["ranked"][0]["mechanism_id"]
                nexus_rounds = final["investigation_round"] + 1

                rows.append({
                    "scenario": scenario, "seed": seed, "true_mechanism": true_mechanism,
                    "raw_alarms": len(alarms), "n_signatures": len(signatures),
                    "rb_pred": rb_pred, "rb_correct": rb_pred == true_mechanism, "rb_time": rb_time,
                    "rag_pred": rag_pred, "rag_correct": rag_pred == true_mechanism, "rag_time": rag_time,
                    "nexus_pred": nexus_pred, "nexus_correct": nexus_pred == true_mechanism,
                    "nexus_time": nexus_time, "nexus_rounds": nexus_rounds,
                    "nexus_net_score": final["ranked"][0]["net_score"],
                })
                print(f"  {scenario:22s} seed={seed:2d}  rb={'Y' if rows[-1]['rb_correct'] else 'n'}  "
                      f"rag={'Y' if rows[-1]['rag_correct'] else 'n'}  "
                      f"nexus={'Y' if rows[-1]['nexus_correct'] else 'n'} "
                      f"(net={rows[-1]['nexus_net_score']}, {nexus_time*1000:.0f}ms, {nexus_rounds}rd)")

    return rows


def summarize(rows: list[dict]):
    n = len(rows)
    print(f"\n{'='*70}\nRESULTS ({n} incidents across {len(SCENARIOS)} scenarios)\n{'='*70}")

    for name, correct_key, time_key in [
        ("Baseline 1: rule-based (alarm-code overlap only)", "rb_correct", "rb_time"),
        ("Baseline 2: RAG-only (single historical lookup)", "rag_correct", "rag_time"),
        ("NEXUS (LangGraph + MCP + evidence fusion)", "nexus_correct", "nexus_time"),
    ]:
        acc = sum(r[correct_key] for r in rows) / n
        mean_t = sum(r[time_key] for r in rows) / n
        print(f"{name}")
        print(f"    Top-1 accuracy: {acc:.1%}   Mean time: {mean_t*1000:.1f}ms")

    print("\nPer-scenario NEXUS accuracy:")
    for scenario in SCENARIOS:
        s_rows = [r for r in rows if r["scenario"] == scenario]
        acc = sum(r["nexus_correct"] for r in s_rows) / len(s_rows)
        mean_rounds = sum(r["nexus_rounds"] for r in s_rows) / len(s_rows)
        print(f"    {scenario:22s} accuracy={acc:.1%}  mean_rounds={mean_rounds:.1f}")

    # confusion: where NEXUS was wrong, what did it guess instead?
    wrong = [r for r in rows if not r["nexus_correct"]]
    if wrong:
        print(f"\nNEXUS misclassifications ({len(wrong)}):")
        for r in wrong:
            print(f"    {r['scenario']} (seed={r['seed']}) -> predicted {r['nexus_pred']} "
                  f"(net={r['nexus_net_score']})")
    else:
        print("\nNo NEXUS misclassifications.")


if __name__ == "__main__":
    import sys
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 10
    rows = asyncio.run(run_eval(n_per_scenario=n))
    summarize(rows)
    with open("eval_results.json", "w") as f:
        json.dump(rows, f, indent=2)
    print("\nRaw results written to eval_results.json")
