"""
NEXUS end-to-end demo.

    inject failure -> deterministic aggregation -> seed telemetry context
    -> LangGraph multi-agent RCA investigation -> report

Run:
    python run_demo.py [scenario] [seed]
    scenario in: transport_link_flap, power_domain_failure, config_drift, core_overload
"""
import sys
import os
import json
import asyncio

from topology_sim import build_topology, inject_failure, TopologyIndex
from aggregator import aggregate
from orchestrator import run_investigation

_CONTEXT_PATH = os.path.join(os.path.dirname(__file__), "data", "current_incident.json")


def seed_telemetry_context(gt: dict, alarms):
    """
    Writes the 'ground truth' the telemetry MCP server uses to synthesize
    plausible PM readings -- this represents real PM data that already
    exists on disk from the live incident. The RCA agent never reads this
    file; it only ever sees numeric readings returned by MCP tool calls.
    """
    context = {
        "scenario": gt["scenario"],
        "root_cause_element": gt["root_cause_element"],
        "incident_t0": min(a.timestamp for a in alarms if a.timestamp >= 0) if any(
            a.timestamp >= 0 for a in alarms) else alarms[0].timestamp,
    }
    os.makedirs(os.path.dirname(_CONTEXT_PATH), exist_ok=True)
    with open(_CONTEXT_PATH, "w") as f:
        json.dump(context, f)


async def main(scenario: str, seed: int, noise_alarms: int = 300):
    print(f"{'='*70}\nNEXUS -- Agentic Telecom Incident RCA\n{'='*70}")
    print(f"Scenario: {scenario}  |  seed: {seed}  |  noise alarms: {noise_alarms}\n")

    g = build_topology()
    idx = TopologyIndex(g)
    alarms, gt = inject_failure(g, idx, scenario, seed=seed, noise_alarms=noise_alarms)
    print(f"[1/4] Digital twin generated {len(alarms)} raw alarms "
          f"(true root cause, held out from the agent: {gt['root_cause_element']})")

    signatures = aggregate(alarms, idx)
    top_sig = signatures[0]
    print(f"[2/4] Deterministic aggregation: {len(alarms)} raw alarms -> "
          f"{len(signatures)} incident signatures (zero LLM calls)")
    print(f"       Investigating top signature {top_sig.incident_id}: "
          f"severity={top_sig.severity_score}, candidates={top_sig.root_candidate_elements}")

    seed_telemetry_context(gt, alarms)
    print("[3/4] Telemetry context seeded (simulates real PM data already on disk)\n")

    print("[4/4] Running LangGraph RCA investigation...\n")
    final = await run_investigation(top_sig.to_dict(), thread_id=f"{scenario}-{seed}")

    print(f"\n{'-'*70}\nDECISION LOG (audit trail)\n{'-'*70}")
    for line in final["decision_log"]:
        print(f"  - {line}")

    print(f"\n{'-'*70}\nHYPOTHESIS RANKING (evidence-based, not LLM-stated confidence)\n{'-'*70}")
    for h in final["ranked"]:
        marker = "  <-- TOP" if h is final["ranked"][0] else ""
        print(f"  {h['id']} {h['text']:35s} evidence={h['evidence_score']:>3} "
              f"contradiction={h['contradiction_score']:>3}  net={h['net_score']:>3}{marker}")

    top = final["ranked"][0]
    correct = top["mechanism_id"] == gt["scenario"].replace("transport_link_flap", "transport_link_failure") \
        if gt["scenario"] != "transport_link_flap" else top["mechanism_id"] == "transport_link_failure"
    # normalize scenario name -> mechanism_id mapping
    scenario_to_mechanism = {
        "transport_link_flap": "transport_link_failure",
        "power_domain_failure": "power_domain_failure",
        "config_drift": "configuration_drift",
        "core_overload": "core_overload",
    }
    correct = top["mechanism_id"] == scenario_to_mechanism[gt["scenario"]]

    print(f"\n{'-'*70}\nGROUND TRUTH CHECK\n{'-'*70}")
    print(f"  True scenario:      {gt['scenario']}")
    print(f"  True root element:  {gt['root_cause_element']}")
    print(f"  System's top call:  {top['text']} ({top['mechanism_id']})")
    print(f"  {'CORRECT' if correct else 'INCORRECT'}")

    print(f"\n{'-'*70}\nREMEDIATION PLAN\n{'-'*70}")
    print(f"  {final['remediation_plan']}")
    print(f"  Human approval (simulated gate): {final['human_approved']}")

    print(f"\n{'-'*70}\nINCIDENT REPORT\n{'-'*70}")
    print(final["report"])

    return correct


if __name__ == "__main__":
    scenario = sys.argv[1] if len(sys.argv) > 1 else "transport_link_flap"
    seed = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    asyncio.run(main(scenario, seed))
