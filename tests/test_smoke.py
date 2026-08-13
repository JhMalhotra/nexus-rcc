"""
CI smoke tests.

These wrap the sanity checks the README already documents
(`python topology_sim.py`, `python aggregator.py`, `python mcp_client.py`)
as pytest cases, plus one full end-to-end investigation, so `pytest` in CI
exercises the whole stack: digital twin -> deterministic aggregation ->
real MCP servers over stdio -> LangGraph orchestrator -> evidence-ranked
report.
"""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from topology_sim import build_topology, inject_failure, TopologyIndex
from aggregator import aggregate
from mcp_client import MCPToolHub


def test_topology_builds_and_has_three_tiers():
    g = build_topology()
    assert g.number_of_nodes() >= 50
    layers = {data.get("layer") for _, data in g.nodes(data=True)}
    assert {"core", "transport", "ran"}.issubset(layers)


@pytest.mark.parametrize(
    "scenario",
    ["transport_link_flap", "power_domain_failure", "config_drift", "core_overload"],
)
def test_aggregator_localizes_root_cause_element(scenario):
    """Deterministic layer: 100% top-1 localization is the claim in the
    README for the *element*, independent of the LLM/evidence layer."""
    g = build_topology()
    idx = TopologyIndex(g)
    alarms, gt = inject_failure(g, idx, scenario, seed=7, noise_alarms=150)
    signatures = aggregate(alarms, idx)
    assert len(signatures) >= 1
    top = signatures[0]
    assert gt["root_cause_element"] in top.root_candidate_elements


@pytest.mark.asyncio
async def test_all_three_mcp_servers_respond_over_stdio():
    async with MCPToolHub() as hub:
        topo = await hub.call("topology", "get_neighbors", {"element_id": "gnb-001"})
        assert topo is not None
        incidents = await hub.call(
            "incidents", "search_incidents",
            {"query_text": "link flap", "alarm_codes": ["LINK-FLAP"], "top_k": 1},
        )
        assert "results" in incidents


@pytest.mark.asyncio
async def test_end_to_end_investigation_returns_ranked_report(tmp_path, monkeypatch):
    """Full pipeline smoke test, forced onto the heuristic hypothesis
    generator (no API key) so it runs identically in every CI environment,
    including external-contributor PRs without repo secrets."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

    from run_demo import seed_telemetry_context
    from orchestrator import run_investigation

    g = build_topology()
    idx = TopologyIndex(g)
    alarms, gt = inject_failure(g, idx, "transport_link_flap", seed=3, noise_alarms=150)
    signatures = aggregate(alarms, idx)
    seed_telemetry_context(gt, alarms)

    final = await run_investigation(signatures[0].to_dict(), thread_id="pytest-smoke")

    assert final["ranked"], "expected at least one ranked hypothesis"
    assert final["report"]
    assert isinstance(final["decision_log"], list) and final["decision_log"]
