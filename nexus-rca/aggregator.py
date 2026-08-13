"""
Deterministic alarm aggregation pipeline.

    raw alarms (dozens-thousands)
        -> dedup
        -> temporal clustering
        -> topology-aware correlation (shared-ancestor grouping)
        -> severity-ranked incident signatures (a handful)

This runs with ZERO LLM calls. It is unit-testable and reproducible.
The LLM only ever sees the compact output of this pipeline.
"""
from __future__ import annotations
import itertools
import networkx as nx
from dataclasses import dataclass
from topology_sim import Alarm, TopologyIndex

SEVERITY_WEIGHT = {"critical": 3, "minor": 1, "major": 2}


@dataclass
class IncidentSignature:
    incident_id: str
    root_candidate_elements: list[str]   # deepest shared ancestors (topology-derived)
    alarms: list[dict]
    cascade_depth: int
    temporal_spread_sec: float
    severity_score: int
    affected_layers: list[str]
    affected_vendors: list[str]

    def to_dict(self):
        return {
            "incident_id": self.incident_id,
            "root_candidate_elements": self.root_candidate_elements,
            "alarm_count": len(self.alarms),
            "alarms_sample": self.alarms[:12],  # cap what an LLM would ever see
            "cascade_depth": self.cascade_depth,
            "temporal_spread_sec": round(self.temporal_spread_sec, 2),
            "severity_score": self.severity_score,
            "affected_layers": self.affected_layers,
            "affected_vendors": self.affected_vendors,
        }


def dedup(alarms: list[Alarm]) -> list[Alarm]:
    """Collapse exact repeats of (source, code) within a short window."""
    seen = {}
    out = []
    for a in sorted(alarms, key=lambda x: x.timestamp):
        key = (a.source, a.code)
        if key in seen and a.timestamp - seen[key] < 5.0:
            continue  # duplicate/repeat, drop
        seen[key] = a.timestamp
        out.append(a)
    return out


def temporal_cluster(alarms: list[Alarm], window_sec: float = 5.0) -> list[list[Alarm]]:
    """Group alarms into bursts separated by gaps > window_sec."""
    alarms = sorted(alarms, key=lambda a: a.timestamp)
    clusters: list[list[Alarm]] = []
    current: list[Alarm] = []
    last_t = None
    for a in alarms:
        if last_t is None or (a.timestamp - last_t) <= window_sec:
            current.append(a)
        else:
            clusters.append(current)
            current = [a]
        last_t = a.timestamp
    if current:
        clusters.append(current)
    return clusters


class _UnionFind:
    def __init__(self, items):
        self.parent = {x: x for x in items}

    def find(self, x):
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[ra] = rb


def topology_subcluster(cluster: list[Alarm], idx: TopologyIndex,
                         max_ancestor_depth_gap: int = 1) -> list[tuple[list[Alarm], list[str]]]:
    """
    Within one temporal cluster, split into topology-coherent sub-groups.

    Two alarm sources are merged into the same incident ONLY if they share a
    common ancestor in the dependency graph (i.e. there's a plausible single
    root cause that explains both) -- not merely because they fired close in
    time. This is what prevents unrelated background noise from being
    chained onto a real cascade just because a coincidental alarm landed in
    the same time window.

    Returns list of (sub_cluster_alarms, root_candidate_elements).
    """
    sources = list({a.source for a in cluster})
    uf = _UnionFind(sources)
    g = idx.g

    # Union two sources ONLY if their deepest (nearest) shared ancestor is
    # topologically CLOSE to both -- not merely because the network root
    # (e.g. the core AMF, which is a technical "ancestor" of everything
    # downstream) happens to be a common ancestor. Without this distance
    # cap, the whole network collapses into one giant cluster, because in
    # a mostly-tree-shaped dependency graph almost any two leaves share
    # the root as *an* ancestor -- that doesn't mean they're related to
    # THIS incident.
    for s1, s2 in itertools.combinations(sources, 2):
        common = idx.common_ancestors([s1, s2])
        if not common:
            continue
        # Find the TRUE nearest common ancestor by actual graph distance to
        # both nodes (NOT by global "depth from any root" -- in a DAG with
        # multiple roots like ours, e.g. PWR-DOMAIN-1 has depth 0 same as
        # CORE-AMF-1, so a naive depth sort can pick a technically-common
        # but practically-irrelevant distant ancestor).
        best_gap = None
        for c in common:
            try:
                d1 = nx.shortest_path_length(g, c, s1)
                d2 = nx.shortest_path_length(g, c, s2)
            except nx.NetworkXNoPath:
                continue
            gap = max(d1, d2)
            if best_gap is None or gap < best_gap:
                best_gap = gap
        if best_gap is not None and best_gap <= max_ancestor_depth_gap:
            uf.union(s1, s2)

    groups: dict[str, list[str]] = {}
    for s in sources:
        groups.setdefault(uf.find(s), []).append(s)

    results = []
    for _, grp_sources in groups.items():
        grp_alarms = [a for a in cluster if a.source in grp_sources]
        root_candidates = dominating_causes(grp_sources, idx)
        results.append((grp_alarms, root_candidates))
    return results


def dominating_causes(grp_sources: list[str], idx: TopologyIndex) -> list[str]:
    """
    A "candidate cause" for a group of affected sources is any element c
    (either one of the sources itself, or an ancestor of them) such that
    every source in the group is either c itself or a topological
    descendant of c. This correctly handles the case where the failing
    element IS the alarm source (e.g. a misconfigured gNB reporting its
    own config-mismatch alarm), not just cases where the root cause is a
    silent upstream ancestor. Results are ranked deepest/most-specific
    first (closer to the leaves = a more precise, actionable candidate).
    """
    pool = set(grp_sources)
    for s in grp_sources:
        pool.update(idx.ancestors(s))

    dominating = []
    for c in pool:
        c_desc = set(idx.descendants(c)) | {c}
        if all(s in c_desc for s in grp_sources):
            # "specificity" = how far this candidate is from the farthest
            # affected source. Smaller = more precise/actionable candidate
            # (true graph distance, not global depth heuristic).
            max_dist = max(
                0 if s == c else nx.shortest_path_length(idx.g, c, s)
                for s in grp_sources
            )
            dominating.append((c, max_dist))

    dominating.sort(key=lambda pair: pair[1])  # most specific (closest) first
    return [c for c, _ in dominating[:3]] if dominating else grp_sources[:3]


def aggregate(raw_alarms: list[Alarm], idx: TopologyIndex,
              min_cluster_size: int = 2,
              temporal_window_sec: float = 10.0) -> list[IncidentSignature]:
    """
    Main entry point: raw alarms -> incident signatures.

        dedup -> temporal pre-clustering (coarse) -> topology-aware
        sub-clustering (splits unrelated noise back apart) -> ranked
        incident signatures.

    Filters out groups that are just isolated noise (size < min_cluster_size
    and no critical alarm), keeping the pipeline focused on real incidents.
    """
    deduped = dedup(raw_alarms)
    temporal_clusters = temporal_cluster(deduped, window_sec=temporal_window_sec)

    signatures = []
    counter = 0
    for tcluster in temporal_clusters:
        sub_groups = topology_subcluster(tcluster, idx)
        for grp_alarms, root_candidates in sub_groups:
            sev_score = sum(SEVERITY_WEIGHT.get(a.severity, 0) for a in grp_alarms)
            has_critical = any(a.severity == "critical" for a in grp_alarms)

            if len(grp_alarms) < min_cluster_size and not has_critical:
                continue

            spread = max(a.timestamp for a in grp_alarms) - min(a.timestamp for a in grp_alarms)
            layers = sorted({idx.g.nodes.get(a.source, {}).get("layer", "unknown") for a in grp_alarms})
            vendors = sorted({a.vendor for a in grp_alarms if a.vendor and a.vendor != "n/a"})

            sig = IncidentSignature(
                incident_id=f"INC-{counter:03d}",
                root_candidate_elements=root_candidates,
                alarms=[a.to_dict() for a in sorted(grp_alarms, key=lambda x: -SEVERITY_WEIGHT.get(x.severity, 0))],
                cascade_depth=len(grp_alarms),
                temporal_spread_sec=spread,
                severity_score=sev_score,
                affected_layers=layers,
                affected_vendors=vendors,
            )
            signatures.append(sig)
            counter += 1

    # Rank by severity score descending -- most important incidents first
    signatures.sort(key=lambda s: -s.severity_score)
    return signatures


if __name__ == "__main__":
    from topology_sim import build_topology, inject_failure
    import time

    g = build_topology()
    idx = TopologyIndex(g)

    for scenario in ["transport_link_flap", "power_domain_failure", "config_drift", "core_overload"]:
        alarms, gt = inject_failure(g, idx, scenario, seed=1, noise_alarms=300)
        t0 = time.time()
        sigs = aggregate(alarms, idx)
        dt = time.time() - t0

        top = sigs[0] if sigs else None
        hit_top1 = top and gt["root_cause_element"] in top.root_candidate_elements
        top5_hit = any(gt["root_cause_element"] in s.root_candidate_elements for s in sigs[:5])
        rank_of_true = next((i for i, s in enumerate(sigs)
                              if gt["root_cause_element"] in s.root_candidate_elements), None)
        print(f"\n[{scenario}] true root = {gt['root_cause_element']}")
        print(f"  {len(alarms)} raw alarms -> {len(sigs)} incident signatures ({dt*1000:.1f}ms)")
        for s in sigs[:3]:
            print(f"    {s.incident_id} sev={s.severity_score} depth={s.cascade_depth} "
                  f"candidates={s.root_candidate_elements}")
        print(f"  top1_hit={hit_top1} top5_hit={top5_hit} true_incident_rank={rank_of_true}")
