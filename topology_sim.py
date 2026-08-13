"""
NEXUS digital twin: a synthetic 5G network (Core + Transport + RAN) that
we own end-to-end, so we can inject failures with known ground truth and
generate realistic, correlated alarm cascades.

Topology:

    5G Core (AMF, SMF, UPF x2)
         |
    Transport (routers, links, power domains)
         |
    RAN (gNBs -> cells), multi-vendor tagged (ericsson / nokia)
"""
from __future__ import annotations
import random
import networkx as nx
from dataclasses import dataclass
from datetime import datetime, timezone


def build_topology(n_gnb: int = 8, cells_per_gnb: int = 6, seed: int = 42) -> nx.DiGraph:
    """
    Builds a directed dependency graph: edges point from a component to the
    things that DEPEND ON it (i.e. parent -> child, "if parent fails, child
    is affected"). This lets us do ancestor/descendant queries for RCA.
    """
    rnd = random.Random(seed)
    g = nx.DiGraph()

    # --- Core network functions ---
    g.add_node("CORE-AMF-1", type="amf", vendor="ericsson", layer="core")
    g.add_node("CORE-SMF-1", type="smf", vendor="ericsson", layer="core")
    g.add_node("CORE-UPF-1", type="upf", vendor="ericsson", layer="core")
    g.add_node("CORE-UPF-2", type="upf", vendor="ericsson", layer="core")
    g.add_edge("CORE-AMF-1", "CORE-SMF-1")
    g.add_edge("CORE-SMF-1", "CORE-UPF-1")
    g.add_edge("CORE-SMF-1", "CORE-UPF-2")

    # --- Power domains (shared infra risk) ---
    for i in range(1, 4):
        g.add_node(f"PWR-DOMAIN-{i}", type="power", layer="infra")

    # --- Transport layer: aggregation routers + links ---
    for i in range(1, 5):
        g.add_node(f"AGG-ROUTER-{i}", type="router", vendor="ciena", layer="transport")
        g.add_edge("CORE-UPF-1" if i % 2 else "CORE-UPF-2", f"AGG-ROUTER-{i}")
        # each router draws from a power domain
        g.add_edge(f"PWR-DOMAIN-{(i % 3) + 1}", f"AGG-ROUTER-{i}")

    # --- RAN layer: gNBs (multi-vendor) + cells ---
    vendors = ["ericsson", "nokia"]
    for i in range(1, n_gnb + 1):
        gnb_id = f"GNB-{i:02d}"
        vendor = vendors[i % len(vendors)]
        router = f"AGG-ROUTER-{((i - 1) % 4) + 1}"
        pwr = f"PWR-DOMAIN-{(i % 3) + 1}"

        g.add_node(gnb_id, type="gnb", vendor=vendor, layer="ran")
        g.add_edge(router, gnb_id)          # transport dependency
        g.add_edge(pwr, gnb_id)             # power dependency (some share w/ router, some don't)

        # transport link element between router and gNB (the thing that "flaps")
        link_id = f"LINK-{router}-{gnb_id}"
        g.add_node(link_id, type="transport_link", layer="transport")
        g.remove_edge(router, gnb_id)
        g.add_edge(router, link_id)
        g.add_edge(link_id, gnb_id)

        for c in range(1, cells_per_gnb + 1):
            cell_id = f"{gnb_id}-CELL-{c}"
            g.add_node(cell_id, type="cell", vendor=vendor, layer="ran")
            g.add_edge(gnb_id, cell_id)

    return g


class TopologyIndex:
    """Query helpers over the digital twin graph -- backs the topology MCP server."""

    def __init__(self, g: nx.DiGraph):
        self.g = g

    def ancestors(self, node: str) -> list[str]:
        if node not in self.g:
            return []
        return list(nx.ancestors(self.g, node))

    def descendants(self, node: str) -> list[str]:
        if node not in self.g:
            return []
        return list(nx.descendants(self.g, node))

    def depth(self, node: str) -> int:
        """Rough depth from a root (core) node -- deeper = closer to leaves/cells."""
        roots = [n for n, d in self.g.in_degree() if d == 0]
        best = 0
        for r in roots:
            if nx.has_path(self.g, r, node):
                best = max(best, nx.shortest_path_length(self.g, r, node))
        return best

    def common_ancestors(self, nodes: list[str]) -> list[str]:
        sets = [set(self.ancestors(n)) for n in nodes if n in self.g]
        if not sets:
            return []
        common = set.intersection(*sets) if sets else set()
        return sorted(common, key=lambda n: self.depth(n), reverse=True)  # deepest shared cause first

    def node_type(self, node: str) -> str:
        return self.g.nodes.get(node, {}).get("type", "unknown")

    def vendor_of(self, node: str) -> str:
        return self.g.nodes.get(node, {}).get("vendor", "unknown")

    def alternate_routes_exist(self, node: str) -> bool:
        """
        Rough proxy for redundancy: does the node's parent transport link
        have a sibling link feeding a different, currently-healthy gNB
        through the same router? (Used for contradiction evidence.)
        """
        preds = list(self.g.predecessors(node))
        for p in preds:
            if self.g.nodes.get(p, {}).get("type") == "transport_link":
                router = list(self.g.predecessors(p))
                if router:
                    siblings = [
                        s for s in self.g.successors(router[0])
                        if s != p and self.g.nodes.get(s, {}).get("type") == "transport_link"
                    ]
                    if siblings:
                        return True
        return False


# ---------------------------------------------------------------------------
# Failure injection -> realistic alarm cascade generation
# ---------------------------------------------------------------------------

ALARM_CATALOG = {
    "transport_link": [("LINK-DEGRADED", "major"), ("LINK-FLAP", "critical"), ("SYNC-LOSS", "major")],
    "cell": [("CELL-UNAVAILABLE", "critical"), ("CELL-DEGRADED", "major"), ("PRACH-FAILURE", "minor")],
    "gnb": [("GNB-UNREACHABLE", "critical"), ("GNB-CONFIG-MISMATCH", "major")],
    "power": [("PWR-DOMAIN-FAIL", "critical"), ("PWR-VOLTAGE-SAG", "major")],
    "amf": [("AMF-SIGNALING-FAILURE", "critical"), ("N2-INTERFACE-DOWN", "critical")],
    "smf": [("SMF-SESSION-FAILURE", "major")],
    "upf": [("GTP-TUNNEL-FAILURE", "critical"), ("UPF-PACKET-LOSS", "major")],
    "router": [("BGP-FLAP", "major"), ("INTERFACE-DOWN", "critical")],
}

SCENARIOS = [
    "transport_link_flap",
    "power_domain_failure",
    "config_drift",
    "core_overload",
]


@dataclass
class Alarm:
    timestamp: float           # unix seconds
    source: str
    code: str
    severity: str
    vendor: str

    def to_dict(self):
        return {
            "timestamp": self.timestamp,
            "source": self.source,
            "code": self.code,
            "severity": self.severity,
            "vendor": self.vendor,
        }


def inject_failure(g: nx.DiGraph, idx: TopologyIndex, scenario: str, seed: int = None,
                    noise_alarms: int = 40) -> tuple[list[Alarm], dict]:
    """
    Injects a failure scenario and generates the resulting alarm cascade,
    including background noise alarms unrelated to the incident (this is
    what a real NOC alarm stream looks like -- signal buried in noise).

    Returns (alarms, ground_truth) where ground_truth records the true
    root cause element + scenario type, for evaluation.
    """
    rnd = random.Random(seed)
    t0 = datetime.now(timezone.utc).timestamp()
    alarms: list[Alarm] = []
    ground_truth = {"scenario": scenario}

    def add(source, code_sev, dt):
        code, sev = code_sev
        alarms.append(Alarm(t0 + dt, source, code, sev, idx.vendor_of(source) or "n/a"))

    if scenario == "transport_link_flap":
        links = [n for n, d in g.nodes(data=True) if d.get("type") == "transport_link"]
        target_link = rnd.choice(links)
        ground_truth["root_cause_element"] = target_link
        affected_gnb = list(g.successors(target_link))[0]
        affected_cells = list(g.successors(affected_gnb))
        router = list(g.predecessors(target_link))[0]

        add(target_link, ("LINK-FLAP", "critical"), 0.0)
        add(target_link, ("SYNC-LOSS", "major"), 0.3)
        for i, cell in enumerate(affected_cells):
            add(cell, ("CELL-UNAVAILABLE", "critical"), 1.0 + i * 0.15)
        add(affected_gnb, ("GNB-UNREACHABLE", "critical"), 1.2)
        # downstream core symptoms (this is what makes it look like a core problem)
        upf = [n for n in g.predecessors(router)][0]
        add(upf, ("GTP-TUNNEL-FAILURE", "critical"), 2.0)
        add("CORE-AMF-1", ("N2-INTERFACE-DOWN", "critical"), 2.4)

    elif scenario == "power_domain_failure":
        pwr_domains = [n for n in g.nodes if n.startswith("PWR-DOMAIN")]
        target_pwr = rnd.choice(pwr_domains)
        ground_truth["root_cause_element"] = target_pwr
        affected = list(g.successors(target_pwr))  # routers + gnbs on this domain

        add(target_pwr, ("PWR-VOLTAGE-SAG", "major"), 0.0)
        add(target_pwr, ("PWR-DOMAIN-FAIL", "critical"), 0.5)
        for i, elem in enumerate(affected):
            t = idx.node_type(elem)
            if t == "gnb":
                add(elem, ("GNB-UNREACHABLE", "critical"), 1.0 + i * 0.2)
                for cell in list(g.successors(elem)):
                    add(cell, ("CELL-UNAVAILABLE", "critical"), 1.3 + i * 0.2)
            elif t == "router":
                add(elem, ("INTERFACE-DOWN", "critical"), 1.0 + i * 0.2)

    elif scenario == "config_drift":
        gnbs = [n for n, d in g.nodes(data=True) if d.get("type") == "gnb"]
        target_gnb = rnd.choice(gnbs)
        ground_truth["root_cause_element"] = target_gnb
        add(target_gnb, ("GNB-CONFIG-MISMATCH", "major"), 0.0)
        for i, cell in enumerate(list(g.successors(target_gnb))):
            add(cell, ("PRACH-FAILURE", "minor"), 0.5 + i * 0.3)
            if i % 2 == 0:
                add(cell, ("CELL-DEGRADED", "major"), 0.8 + i * 0.3)

    elif scenario == "core_overload":
        ground_truth["root_cause_element"] = "CORE-SMF-1"
        add("CORE-SMF-1", ("SMF-SESSION-FAILURE", "major"), 0.0)
        upfs = [n for n in g.successors("CORE-SMF-1")]
        for i, upf in enumerate(upfs):
            add(upf, ("UPF-PACKET-LOSS", "major"), 0.5 + i * 0.2)
            add(upf, ("GTP-TUNNEL-FAILURE", "critical"), 0.9 + i * 0.2)
        add("CORE-AMF-1", ("AMF-SIGNALING-FAILURE", "critical"), 1.5)

    else:
        raise ValueError(f"unknown scenario {scenario}")

    # --- background noise: unrelated low-severity alarms from random elements ---
    all_nodes = list(g.nodes)
    for _ in range(noise_alarms):
        n = rnd.choice(all_nodes)
        ntype = idx.node_type(n)
        catalog = ALARM_CATALOG.get(ntype)
        if not catalog:
            continue
        code_sev = rnd.choice(catalog)
        dt = rnd.uniform(-1800, 1800)  # scattered across +/-30 min, realistic NOC background noise
        add(n, code_sev, dt)

    alarms.sort(key=lambda a: a.timestamp)
    return alarms, ground_truth


if __name__ == "__main__":
    g = build_topology()
    idx = TopologyIndex(g)
    print(f"Topology: {g.number_of_nodes()} nodes, {g.number_of_edges()} edges")
    alarms, gt = inject_failure(g, idx, "transport_link_flap", seed=1)
    print(f"Ground truth: {gt}")
    print(f"Generated {len(alarms)} raw alarms (signal + noise)")
    for a in alarms[:8]:
        print(" ", a)
