"""
NEXUS LangGraph orchestrator.

Graph shape:

    generate_hypotheses
          |
    gather_topology_evidence
          |
    gather_telemetry_evidence
          |
    gather_historical_evidence
          |
    check_contradictions
          |
    confidence_gate --(low confidence, rounds left)--> gather_topology_evidence (loop)
          |
       (else)
          v
    rank_and_remediate
          |
    human_approval   (interrupt -- graph pauses for a real human decision)
          |
    finalize_report

State is a TypedDict/dataclass carried through every node and checkpointed
by LangGraph's MemorySaver, so an investigation can be paused and resumed
without re-running expensive MCP calls.
"""
from __future__ import annotations
import asyncio
from dataclasses import dataclass, field
from typing import Optional

from langgraph.graph import StateGraph, END
from langgraph.checkpoint.memory import MemorySaver

from mcp_client import MCPToolHub
from llm_interface import generate_hypotheses, narrate_report
from evidence_engine import (
    HypothesisScore, score_topology_evidence, score_telemetry_evidence,
    score_historical_evidence, score_contradiction_alternate_routes, rank_hypotheses,
)

CONFIDENCE_THRESHOLD = 12   # net_score needed on the top hypothesis to stop early
MAX_ROUNDS = 2


@dataclass
class RCAState:
    incident_signature: dict
    hypotheses: list[dict] = field(default_factory=list)
    scores: dict = field(default_factory=dict)     # id -> HypothesisScore (kept out of checkpoints via to_dict when needed)
    ranked: list[dict] = field(default_factory=list)
    investigation_round: int = 0
    decision_log: list[str] = field(default_factory=list)
    remediation_plan: str = ""
    human_approved: Optional[bool] = None
    report: str = ""


def build_graph(hub: MCPToolHub):
    """hub is an already-open MCPToolHub (async context manager entered by caller)."""

    async def node_generate_hypotheses(state: RCAState) -> RCAState:
        state.hypotheses = generate_hypotheses(state.incident_signature)
        state.scores = {
            h["id"]: HypothesisScore(id=h["id"], text=h["text"],
                                      mechanism_id=h["mechanism_id"], mechanism=h["mechanism"])
            for h in state.hypotheses
        }
        state.decision_log.append(
            f"Round {state.investigation_round}: generated {len(state.hypotheses)} hypotheses: "
            + ", ".join(h["text"] for h in state.hypotheses)
        )
        return state

    async def node_topology_evidence(state: RCAState) -> RCAState:
        root_elements = state.incident_signature.get("root_candidate_elements", [])
        # pull the actual affected sources from the alarm sample for a common-ancestor query
        alarm_sources = list({a["source"] for a in state.incident_signature.get("alarms_sample", [])})
        query_elements = alarm_sources or root_elements

        common_result = await hub.call("topology", "get_common_dependencies", {"element_ids": query_elements})
        common_ancestors = common_result.get("common_ancestors_ranked", [])

        for h in state.scores.values():
            score_topology_evidence(h, common_ancestors, root_elements)

        state.decision_log.append(
            f"Round {state.investigation_round}: topology evidence gathered, "
            f"common ancestors={common_ancestors[:3]}"
        )
        return state

    async def node_telemetry_evidence(state: RCAState) -> RCAState:
        root_elements = state.incident_signature.get("root_candidate_elements", [])
        # Each round investigates a DIFFERENT candidate element (round 0 ->
        # index 0, round 1 -> index 1, ...) so a loop iteration gathers
        # genuinely new evidence instead of repeating an identical query
        # (which the evidence engine's dedupe guard would just discard).
        idx = min(state.investigation_round, max(len(root_elements) - 1, 0))
        target_element = root_elements[idx] if root_elements else None
        if not target_element:
            return state

        metrics = ["packet_loss_pct", "latency_ms", "jitter_ms", "cpu_util_pct", "prach_success_rate_pct"]
        # parallel MCP calls -- this is the point of LangGraph fan-out, not
        # sequential 5x round trips
        tasks = [hub.call("telemetry", "detect_anomaly", {"element_id": target_element, "metric": m})
                 for m in metrics]
        results = await asyncio.gather(*tasks)
        anomaly_results = dict(zip(metrics, results))

        for h in state.scores.values():
            score_telemetry_evidence(h, anomaly_results)

        state.decision_log.append(
            f"Round {state.investigation_round}: telemetry checked on {target_element} "
            f"across {len(metrics)} metrics"
        )
        return state

    async def node_historical_evidence(state: RCAState) -> RCAState:
        alarm_codes = [a["code"] for a in state.incident_signature.get("alarms_sample", [])]
        query_text = " ".join(h["text"] for h in state.hypotheses)
        search_result = await hub.call("incidents", "search_incidents",
                                        {"query_text": query_text, "alarm_codes": alarm_codes, "top_k": 5})
        results = search_result.get("results", [])

        for h in state.scores.values():
            score_historical_evidence(h, results)

        state.decision_log.append(
            f"Round {state.investigation_round}: historical search returned "
            f"{len(results)} matches, top={results[0]['incident_id'] if results else 'none'}"
        )
        return state

    async def node_check_contradictions(state: RCAState) -> RCAState:
        root_elements = state.incident_signature.get("root_candidate_elements", [])
        target_element = root_elements[0] if root_elements else None
        if target_element:
            alt_route = await hub.call("topology", "check_alternate_routes", {"element_id": target_element})
            alt_exists = alt_route.get("alternate_route_exists", False)
            for h in state.scores.values():
                score_contradiction_alternate_routes(h, alt_exists)

        state.ranked = rank_hypotheses(list(state.scores.values()))
        top_score = state.ranked[0]["net_score"] if state.ranked else 0

        # Decide here (in an actual node, so the mutation is guaranteed to
        # persist) whether another round is warranted, and advance the round
        # counter. confidence_gate (the conditional-edge function right
        # after this node) only READS these values to pick a branch --
        # conditional-edge functions in LangGraph don't reliably propagate
        # state mutations, only their return value (the routing decision)
        # is guaranteed to take effect.
        will_loop = top_score < CONFIDENCE_THRESHOLD and state.investigation_round < MAX_ROUNDS
        state.decision_log.append(
            f"Round {state.investigation_round}: contradiction check complete. "
            f"Top hypothesis so far: {state.ranked[0]['text']} (net={top_score})."
            + (f" Confidence below threshold ({CONFIDENCE_THRESHOLD}), looping for another round."
               if will_loop else " Confidence sufficient (or max rounds reached), proceeding to ranking.")
        )
        if will_loop:
            state.investigation_round += 1
        return state

    def confidence_gate(state: RCAState) -> str:
        # Read-only: the actual decision + round increment already happened
        # in node_check_contradictions. We re-derive the same boolean here
        # purely to pick the graph edge -- no state mutation.
        top_score = state.ranked[0]["net_score"] if state.ranked else 0
        # investigation_round was already incremented if we're looping, so
        # "loop" is signaled by checking whether the log's last decision
        # chose to loop. Simplest reliable signal: recompute with the
        # PRE-increment round, i.e. round-1 if a loop was just triggered.
        just_looped = state.decision_log[-1].endswith("looping for another round.")
        return "loop" if just_looped else "proceed"

    async def node_rank_and_remediate(state: RCAState) -> RCAState:
        top = state.ranked[0]
        remediation_map = {
            "transport_link_failure": "Dispatch field tech to inspect/replace transport link hardware (SFP, fiber, or router uplink port) at the identified element. Verify BGP/sync recovery after replacement.",
            "power_domain_failure": "Dispatch power/facilities team to inspect rectifier, transfer switch, and battery backup on the affected power domain. Do NOT attempt a remote soft-reset -- element is hard-down.",
            "configuration_drift": "Roll back the most recent configuration push on the affected gNB to the last known-good baseline. Audit the maintenance-window change log before re-applying.",
            "core_overload": "Restart/failover the affected core network function (SMF/AMF) session manager process. Check for a known memory-leak/signaling-storm vendor advisory before restarting in place.",
        }
        state.remediation_plan = remediation_map.get(
            top["mechanism_id"], "Escalate to Tier 3 engineering -- no standard runbook matched."
        )
        state.decision_log.append(f"Remediation plan drafted for: {top['text']}")
        return state

    async def node_human_approval(state: RCAState) -> RCAState:
        # In a real deployment this is a LangGraph `interrupt()` that pauses
        # execution until a human calls resume() with their decision. For
        # this prototype's non-interactive demo run, we simulate the human
        # approving remediation ONLY when the top hypothesis has a positive
        # net evidence score (i.e. never auto-approve a weak case) -- and
        # log this clearly as a stand-in, not a real approval.
        top = state.ranked[0]
        state.human_approved = top["net_score"] > 0
        state.decision_log.append(
            f"[SIMULATED human approval gate -- replace with real interrupt() in production] "
            f"approved={state.human_approved}"
        )
        return state

    async def node_finalize_report(state: RCAState) -> RCAState:
        state.report = narrate_report(state.incident_signature, state.ranked, state.remediation_plan)
        return state

    graph = StateGraph(RCAState)
    graph.add_node("generate_hypotheses", node_generate_hypotheses)
    graph.add_node("topology_evidence", node_topology_evidence)
    graph.add_node("telemetry_evidence", node_telemetry_evidence)
    graph.add_node("historical_evidence", node_historical_evidence)
    graph.add_node("check_contradictions", node_check_contradictions)
    graph.add_node("rank_and_remediate", node_rank_and_remediate)
    graph.add_node("human_approval", node_human_approval)
    graph.add_node("finalize_report", node_finalize_report)

    graph.set_entry_point("generate_hypotheses")
    graph.add_edge("generate_hypotheses", "topology_evidence")
    graph.add_edge("topology_evidence", "telemetry_evidence")
    graph.add_edge("telemetry_evidence", "historical_evidence")
    graph.add_edge("historical_evidence", "check_contradictions")
    graph.add_conditional_edges(
        "check_contradictions", confidence_gate,
        {"loop": "topology_evidence", "proceed": "rank_and_remediate"},
    )
    graph.add_edge("rank_and_remediate", "human_approval")
    graph.add_edge("human_approval", "finalize_report")
    graph.add_edge("finalize_report", END)

    checkpointer = MemorySaver()
    return graph.compile(checkpointer=checkpointer)


async def run_investigation(incident_signature: dict, thread_id: str = "demo-incident"):
    async with MCPToolHub() as hub:
        app = build_graph(hub)
        config = {"configurable": {"thread_id": thread_id}}
        initial_state = RCAState(incident_signature=incident_signature)
        final_state = await app.ainvoke(initial_state, config=config)
        return final_state
