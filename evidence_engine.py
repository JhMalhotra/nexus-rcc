"""
Evidence scoring engine.

Every hypothesis accumulates evidence points from independent MCP-backed
checks. The score is a transparent sum of named, explainable rules -- not
an LLM-stated confidence number. This is what makes "confidence: 92%"
auditable rather than a hallucination risk.
"""
from __future__ import annotations
from dataclasses import dataclass, field

# Which mechanism each check supports, and how many points it's worth.
MECHANISM_TELEMETRY_METRIC = {
    "transport_link_failure": ["packet_loss_pct", "latency_ms", "jitter_ms"],
    "power_domain_failure": [],  # checked via no_data / hard-outage signature instead
    "configuration_drift": ["prach_success_rate_pct"],
    "core_overload": ["latency_ms", "cpu_util_pct"],
}


@dataclass
class HypothesisScore:
    id: str
    text: str
    mechanism_id: str
    mechanism: str
    evidence: list[dict] = field(default_factory=list)      # [{"label":..., "points":..., "detail":...}]
    contradictions: list[dict] = field(default_factory=list)

    @property
    def evidence_score(self) -> int:
        return sum(e["points"] for e in self.evidence)

    @property
    def contradiction_score(self) -> int:
        return sum(c["points"] for c in self.contradictions)

    @property
    def net_score(self) -> int:
        return self.evidence_score - self.contradiction_score

    def to_dict(self):
        return {
            "id": self.id,
            "text": self.text,
            "mechanism_id": self.mechanism_id,
            "mechanism": self.mechanism,
            "evidence": self.evidence,
            "contradictions": self.contradictions,
            "evidence_score": self.evidence_score,
            "contradiction_score": self.contradiction_score,
            "net_score": self.net_score,
        }


def _add_evidence_once(hyp: HypothesisScore, label: str, points: int, detail: str):
    """Guard against double-scoring the same signal (e.g. if a node is ever
    invoked twice for the same round) -- evidence integrity depends on each
    named signal contributing at most once per hypothesis."""
    if any(e["label"] == label for e in hyp.evidence):
        return
    hyp.evidence.append({"label": label, "points": points, "detail": detail})


def _add_contradiction_once(hyp: HypothesisScore, label: str, points: int, detail: str):
    if any(c["label"] == label for c in hyp.contradictions):
        return
    hyp.contradictions.append({"label": label, "points": points, "detail": detail})


def score_topology_evidence(hyp: HypothesisScore, common_ancestors: list[str],
                             root_candidate_elements: list[str]):
    """
    Checks the mechanism's expected element-type signature against ALL
    ranked common ancestors (not just the single nearest one), with points
    decaying by rank. This matters because the nearest shared ancestor is
    the most SPECIFIC element, not necessarily the one whose type identifies
    the mechanism -- e.g. for a transport link failure, "GNB-03" (1 hop
    below the actual link) is more specific than "LINK-...-GNB-03" itself,
    but the LINK is the one that tells you it's a transport problem.
    """
    if not common_ancestors:
        return
    type_hint_map = {
        "transport_link_failure": ("LINK", "ROUTER"),
        "power_domain_failure": ("PWR",),
        "configuration_drift": ("GNB",),
        "core_overload": ("CORE", "SMF", "AMF", "UPF"),
    }
    hints = type_hint_map.get(hyp.mechanism_id, ())
    rank_points = [8, 5, 3]  # decaying weight by rank in the ranked candidate list

    best_match_rank = None
    for rank, candidate in enumerate(common_ancestors[:3]):
        if any(h in candidate for h in hints):
            best_match_rank = rank
            best_candidate = candidate
            break

    if best_match_rank is not None:
        _add_evidence_once(
            hyp, "topology_match", rank_points[best_match_rank],
            f"Shared ancestor '{best_candidate}' (rank {best_match_rank+1} of "
            f"{len(common_ancestors[:3])}) matches expected element type for {hyp.text}.",
        )
    else:
        _add_evidence_once(
            hyp, "topology_shared_cause", 3,
            f"A shared ancestor exists ({common_ancestors[0]}), but none of the top candidates' "
            f"types specifically match {hyp.text}.",
        )


def score_telemetry_evidence(hyp: HypothesisScore, anomaly_results: dict[str, dict]):
    """
    anomaly_results: {metric_name: detect_anomaly() result dict}
    +6 per metric that shows the expected anomaly for this mechanism.
    Special case: power_domain_failure is scored by presence of "no_data"
    (hard outage) rather than a gradual metric anomaly.
    """
    if hyp.mechanism_id == "power_domain_failure":
        for metric, result in anomaly_results.items():
            if result.get("anomaly") == "no_data":
                _add_evidence_once(
                    hyp, "hard_outage_signature", 9,
                    f"Element stopped reporting {metric} entirely -- consistent with a hard "
                    f"power outage, not a degrading fault.",
                )
                return
        _add_contradiction_once(
            hyp, "no_hard_outage_signature", 4,
            "Telemetry did not show a hard outage (no_data) signature expected of a power domain failure.",
        )
        return

    expected_metrics = set(MECHANISM_TELEMETRY_METRIC.get(hyp.mechanism_id, []))
    for metric, result in anomaly_results.items():
        if metric not in expected_metrics:
            continue
        if result.get("anomaly") is True:
            _add_evidence_once(
                hyp, f"telemetry_anomaly:{metric}", 6,
                f"{metric} deviated {result.get('deviation_pct')}% from baseline, matching {hyp.text} signature.",
            )
        elif result.get("anomaly") is False:
            _add_contradiction_once(
                hyp, f"no_anomaly:{metric}", 2,
                f"{metric} showed no significant deviation, weak evidence against {hyp.text}.",
            )


def score_historical_evidence(hyp: HypothesisScore, search_results: list[dict]):
    """+5 if a historical incident with matching root_cause_type ranks in
    the top results, scaled by match quality."""
    for r in search_results:
        if r["root_cause_type"] == hyp.mechanism_id:
            points = 5 if r["combined_score"] > 0.4 else 3
            _add_evidence_once(
                hyp, "historical_precedent", points,
                f"Matches past incident {r['incident_id']} ({r['title']}), "
                f"resolved as: {r['resolution']}",
            )
            return  # one citation is enough, avoid double counting


def score_contradiction_alternate_routes(hyp: HypothesisScore, alternate_route_exists: bool):
    """-3 for transport_link_failure if a healthy alternate route exists
    for the affected element (redundancy would have masked a single link
    failure at this scale)."""
    if hyp.mechanism_id == "transport_link_failure" and alternate_route_exists:
        _add_contradiction_once(
            hyp, "redundant_path_available", 3,
            "A healthy alternate transport route exists for the affected element, "
            "which weakens (but doesn't rule out) a single-link-failure explanation.",
        )


def rank_hypotheses(scores: list[HypothesisScore]) -> list[dict]:
    ranked = sorted(scores, key=lambda h: -h.net_score)
    return [h.to_dict() for h in ranked]
