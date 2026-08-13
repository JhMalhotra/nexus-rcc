"""
MCP server: topology / network inventory tools.

Exposes the digital-twin dependency graph as MCP tools so agents query it
the same way they'd query a real CMDB (Ericsson ENM inventory, Nokia NetAct
topology export, etc.) -- the agent never touches the graph object directly.

Run standalone for a quick manual check:
    python topology_server.py
(then it just sits waiting on stdio -- normally it's spawned by the client)
"""
import sys
import os
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from mcp.server.fastmcp import FastMCP
from topology_sim import build_topology, TopologyIndex

mcp = FastMCP("nexus-topology")

_g = build_topology()
_idx = TopologyIndex(_g)


@mcp.tool()
def get_neighbors(element_id: str) -> dict:
    """
    Get the direct upstream (parents) and downstream (children) neighbors
    of a network element in the dependency graph.
    """
    if element_id not in _g:
        return {"error": f"unknown element_id: {element_id}"}
    return {
        "element_id": element_id,
        "type": _idx.node_type(element_id),
        "vendor": _idx.vendor_of(element_id),
        "upstream_parents": list(_g.predecessors(element_id)),
        "downstream_children": list(_g.successors(element_id)),
    }


@mcp.tool()
def get_dependencies(element_id: str) -> dict:
    """
    Get all upstream ancestors (things this element depends on -- transport
    links, power domains, core network functions) for a given network
    element. Useful for finding what a set of affected elements might have
    in common.
    """
    if element_id not in _g:
        return {"error": f"unknown element_id: {element_id}"}
    return {
        "element_id": element_id,
        "ancestors": _idx.ancestors(element_id),
    }


@mcp.tool()
def get_common_dependencies(element_ids: list[str]) -> dict:
    """
    Given a list of affected network elements, find the shared upstream
    dependencies (candidate single-root-cause elements), ranked from most
    specific (closest to the affected elements) to least specific.
    """
    valid = [e for e in element_ids if e in _g]
    if not valid:
        return {"error": "no valid element_ids provided"}
    common = _idx.common_ancestors(valid)
    return {
        "queried_elements": valid,
        "common_ancestors_ranked": common,
    }


@mcp.tool()
def check_alternate_routes(element_id: str) -> dict:
    """
    Check whether redundant/alternate transport paths exist for a given
    element (used as CONTRADICTING evidence for a transport-failure
    hypothesis: if a healthy alternate path exists, a single link failure is
    less likely to explain a wide-reaching outage).
    """
    if element_id not in _g:
        return {"error": f"unknown element_id: {element_id}"}
    return {
        "element_id": element_id,
        "alternate_route_exists": _idx.alternate_routes_exist(element_id),
    }


@mcp.tool()
def get_element_info(element_id: str) -> dict:
    """Get basic metadata (type, vendor, layer) about a network element."""
    if element_id not in _g:
        return {"error": f"unknown element_id: {element_id}"}
    data = dict(_g.nodes[element_id])
    data["element_id"] = element_id
    return data


if __name__ == "__main__":
    mcp.run()
