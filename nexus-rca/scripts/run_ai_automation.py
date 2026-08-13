"""
AI-Driven Automation stage for the NEXUS CI/CD pipeline.

This does NOT bolt on a separate "AI automation" system -- it reuses
NEXUS's own agentic RCA engine (the LangGraph orchestrator + the pluggable
LLM hypothesis generator in llm_interface.py) as the automation itself:

  * on every pipeline run, it injects a randomized synthetic incident into
    the digital twin,
  * runs the *real* multi-agent investigation (generate_hypotheses ->
    evidence gathering over live MCP servers -> ranking -> report), and
  * fails the build if the system's top call is wrong or its confidence
    regresses in a way that would ship a bad diagnosis.

If ANTHROPIC_API_KEY is set as a CI secret, this runs Claude-backed
hypothesis generation; otherwise it automatically falls back to the
transparent heuristic generator (see llm_interface.py) and still fully
exercises the pipeline, evidence engine and MCP servers -- CI never breaks
just because a key isn't configured on a fork/PR from an external
contributor.

Usage:
    python scripts/run_ai_automation.py [--scenario NAME] [--seed N] [--min-confidence N]

Exit codes:
    0  -- top hypothesis matched ground truth and cleared the confidence bar
    1  -- top hypothesis was wrong, or confidence fell below --min-confidence
    2  -- the run itself errored (crash, not a wrong-answer)

Writes reports/ai_automation_report.json for the GitHub Actions job summary.
"""
from __future__ import annotations
import argparse
import asyncio
import json
import os
import random
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
sys.path.insert(0, _ROOT)

from topology_sim import build_topology, inject_failure, TopologyIndex  # noqa: E402
from aggregator import aggregate  # noqa: E402
from orchestrator import run_investigation  # noqa: E402

SCENARIO_TO_MECHANISM = {
    "transport_link_flap": "transport_link_failure",
    "power_domain_failure": "power_domain_failure",
    "config_drift": "configuration_drift",
    "core_overload": "core_overload",
}


def seed_telemetry_context(gt: dict, alarms):
    context = {
        "scenario": gt["scenario"],
        "root_cause_element": gt["root_cause_element"],
        "incident_t0": min((a.timestamp for a in alarms if a.timestamp >= 0), default=alarms[0].timestamp),
    }
    path = os.path.join(_ROOT, "data", "current_incident.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(context, f)


async def run_once(scenario: str, seed: int, noise_alarms: int = 300) -> dict:
    g = build_topology()
    idx = TopologyIndex(g)
    alarms, gt = inject_failure(g, idx, scenario, seed=seed, noise_alarms=noise_alarms)
    signatures = aggregate(alarms, idx)
    top_sig = signatures[0]
    seed_telemetry_context(gt, alarms)

    t0 = time.time()
    final = await run_investigation(top_sig.to_dict(), thread_id=f"ci-{scenario}-{seed}")
    latency_s = time.time() - t0

    top = final["ranked"][0]
    correct = top["mechanism_id"] == SCENARIO_TO_MECHANISM[gt["scenario"]]

    return {
        "scenario": scenario,
        "seed": seed,
        "used_llm": bool(os.environ.get("ANTHROPIC_API_KEY")),
        "true_root_element": gt["root_cause_element"],
        "top_call": top["text"],
        "top_mechanism_id": top["mechanism_id"],
        "net_score": top["net_score"],
        "correct": correct,
        "latency_s": round(latency_s, 3),
        "decision_log": final["decision_log"],
        "human_approved": final["human_approved"],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scenario", default=None,
                     help="One of transport_link_flap, power_domain_failure, config_drift, "
                          "core_overload. Default: randomly chosen (varies coverage run to run).")
    ap.add_argument("--seed", type=int, default=None, help="Random seed. Default: derived from time.")
    ap.add_argument("--min-confidence", type=int, default=4,
                     help="Fail the build if net_score of the top hypothesis is below this.")
    ap.add_argument("--out", default=os.path.join(_ROOT, "reports", "ai_automation_report.json"))
    args = ap.parse_args()

    scenario = args.scenario or random.choice(list(SCENARIO_TO_MECHANISM.keys()))
    seed = args.seed if args.seed is not None else random.randint(1, 1_000_000)

    try:
        result = asyncio.run(run_once(scenario, seed))
    except Exception as exc:  # pragma: no cover - defensive CI guard
        os.makedirs(os.path.dirname(args.out), exist_ok=True)
        with open(args.out, "w") as f:
            json.dump({"error": str(exc), "scenario": scenario, "seed": seed}, f, indent=2)
        print(f"::error::AI automation run crashed: {exc}")
        return 2

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w") as f:
        json.dump(result, f, indent=2)

    print(f"Scenario: {result['scenario']} (seed={result['seed']}, "
          f"llm={'claude' if result['used_llm'] else 'heuristic-fallback'})")
    print(f"True root element:   {result['true_root_element']}")
    print(f"System top call:     {result['top_call']} (net_score={result['net_score']})")
    print(f"Latency:             {result['latency_s']}s")
    print(f"Verdict:             {'CORRECT' if result['correct'] else 'INCORRECT'}")

    if not result["correct"]:
        print("::error::AI automation stage: top hypothesis did not match ground truth")
        return 1
    if result["net_score"] < args.min_confidence:
        print(f"::error::AI automation stage: confidence {result['net_score']} "
              f"below threshold {args.min_confidence}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
